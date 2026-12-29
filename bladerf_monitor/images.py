"""找出可以載入的 FPGA 影像，並和 libbladeRF 配對（不碰硬體）。

掃描 Monitor 所在的父層資料夾，每個子資料夾都看：

- 工作目錄內的發行影像（``fpga/images/``、解開的發行套件的 ``fpga/``）；
- git 紀錄內各分支與標籤的 ``fpga/images/``。各版本分散在不同分支，不必切換分支，也不會更動那個 repo。

只認發行的檔名 ``iwave_rx[_stft]-v<版本>-x<A4|A9>.rbf``，而且旁邊要有 ``.sha256``。實驗中的合成結果（``.build/fpga``）不列入。

iWaveRx 影像都沒有 TX 電路，所以另外列出 ``hostedx<A4|A9>-<版本>.rbf`` 這種原廠功能的影像（bladeRF2_sweep_ext 的 ``results/``），給
「IQ 發射」用。它沒有 ``.sha256``，只從 git 紀錄取得，由 git 保證內容和提交時相同。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger("bladerf_monitor.images")

ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = ROOT / "tools/build_libraries.sh"
NAME = re.compile(r"^iwave_rx(?P<stft>_stft)?-v(?P<version>\d+\.\d+\.\d+)-x(?P<size>A4|A9)\.rbf$")
FILES = ("fpga/images/*.rbf", "fpga/*.rbf", ".build/package/*/fpga/*.rbf")
HOSTED = re.compile(r"^hostedx(?P<size>A4|A9)-(?P<version>\d+\.\d+\.\d+-S\.\d+)\.rbf$")     # 原廠功能，含 TX
GIT_FOLDERS = ("fpga/images/", "results/")
GIT_TIMEOUT_S = 30
KLE = {49: "A4", 301: "A9"}


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version))


def _git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=GIT_TIMEOUT_S)
    if done.returncode:
        raise OSError(done.stderr.decode(errors="replace").strip() or f"git {args[0]} 失敗")
    return done.stdout


def _sum(text: str) -> str | None:
    """``.sha256`` 檔的內容 → 校驗碼。"""
    first = (text.split() or [""])[0].lower()
    return first if re.fullmatch(r"[0-9a-f]{64}", first) else None


def _from_files(project: Path) -> list[dict]:
    out = []
    for pattern in FILES:
        for path in sorted(project.glob(pattern)):
            if not NAME.match(path.name):
                continue
            try:
                checksum = _sum(path.with_name(path.name + ".sha256").read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                checksum = None
            out.append({"file": path.name, "sha256": checksum, "bytes": path.stat().st_size, "path": str(path),
                        "where": str(path.parent.relative_to(project))})
    return out


def _from_git(project: Path) -> list[dict]:
    refs = [line.split(" ", 1) for line in _git(project, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads",
                                                "refs/tags", "refs/remotes").decode().splitlines()]
    out: dict[str, dict] = {}
    seen: dict[str, dict[str, tuple[str, int]]] = {}
    for commit, ref in refs:
        if commit not in seen:
            seen[commit] = {}
            for line in _git(project, "ls-tree", "-l", commit, *GIT_FOLDERS).decode().splitlines():
                meta, _, path = line.partition("\t")
                _, kind, blob, size = meta.split()
                if kind == "blob":
                    seen[commit][path.rsplit("/", 1)[-1]] = (blob, int(size))
        for name, (blob, size) in seen[commit].items():
            hosted = HOSTED.match(name)
            if not hosted and not NAME.match(name):
                continue
            entry = out.get(blob + name)
            if entry is None:
                side = seen[commit].get(name + ".sha256")
                checksum = _sum(_git(project, "cat-file", "blob", side[0]).decode(errors="replace")) if side else None
                if hosted and checksum is None:
                    checksum = hashlib.sha256(_git(project, "cat-file", "blob", blob)).hexdigest()
                entry = out[blob + name] = {"file": name, "sha256": checksum, "bytes": size, "repo": str(project), "blob": blob, "refs": []}
            entry["refs"].append(ref)
    for entry in out.values():
        local = [r for r in entry["refs"] if not r.startswith("origin/")] or entry["refs"]
        entry["where"] = "git：" + "、".join(local[:3]) + (f" 等 {len(local)} 處" if len(local) > 3 else "")
    return list(out.values())


def _releases(project: Path) -> dict[str, str]:
    """可以建置 libbladeRF 的版本 → commit；規則在 build_libraries.sh，這裡不重寫一份。"""
    if not (project / "fpga/build_host.sh").is_file() and not (project / "VERSION").is_file():
        return {}
    done = subprocess.run(["bash", str(BUILD_SCRIPT), "--list"], env=build_env(project), capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    return dict(line.split() for line in done.stdout.splitlines()) if done.returncode == 0 else {}


def build_env(project: Path) -> dict:
    return {**os.environ, "IWAVE_REPO": str(project)}


def _hosted_version(version: str) -> str:
    """板子回報的 FPGA 版本：0.16.0-S.2 是 0.16.102（修訂號加上 100 + n）。"""
    major, minor, patch, build = version_key(version)
    return f"{major}.{minor}.{patch + 100 + build}"


def features(name: re.Match, table: dict) -> dict | None:
    """影像有哪些功能；表內沒有的新版本是 None（載入後由能力位元判斷）。"""
    version, size = name["version"], name["size"]
    if name.re is HOSTED:
        return {"iq": True, "stft": False, "sweep": False, "wifi": 0, "dji": False, "fft_points": None}
    row = next((i for i in table["images"] if i["id"] == f"v{version}-x{size}"), None)
    if name["stft"]:
        return {"iq": True, "stft": True, "sweep": False, "wifi": 0, "dji": False, "fft_points": None}
    if row is not None:
        return {"iq": True, "stft": False, "sweep": True, "wifi": row["wifi"], "dji": True, "fft_points": row["fft_points"]}
    if version_key(version) < (1, 1, 0) and size == "A4":     # v1.0.x 的 xA4 都只有一個 Wi-Fi 頻道
        return {"iq": True, "stft": False, "sweep": True, "wifi": 1, "dji": True, "fft_points": 1024}
    return None


class Images:
    """可以載入的影像清單；``fetch()`` 取出核對過校驗碼的檔案。"""

    def __init__(self, cache: Path, table: dict, search_root: Path = ROOT.parent):
        self._cache = cache
        self._table = table
        self._root = search_root
        self._lock = threading.Lock()
        self._found: dict | None = None

    def scan(self, refresh: bool = False) -> dict:
        """掃描結果 {root, projects, images, releases}；沒要求重新掃描時沿用上次的。"""
        with self._lock:
            if self._found is None or refresh:
                self._found = self._scan()
            return self._found

    def _scan(self) -> dict:
        projects, images, releases = [], {}, {}
        for folder in sorted(p for p in self._root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            found, errors = [], []
            is_git = (folder / ".git").exists()
            for enabled, source in ((True, _from_files), (is_git, _from_git)):
                try:
                    found += source(folder) if enabled else []
                except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                    logger.warning("cannot scan %s: %s", folder, exc)
                    errors.append(str(exc))
            if not found:
                if errors and (folder / "fpga").is_dir():
                    projects.append({"name": folder.name, "path": str(folder), "branch": None, "images": 0, "error": "；".join(errors)})
                continue
            try:
                branch = _git(folder, "branch", "--show-current").decode().strip() if is_git else None
                known = _releases(folder) if is_git else {}
            except (OSError, subprocess.TimeoutExpired):
                branch, known = None, {}
            for version, commit in known.items():
                releases.setdefault(version, {"commit": commit, "project": str(folder)})
            for item in found:
                name = NAME.match(item["file"]) or HOSTED.match(item["file"])
                hosted, stft = name.re is HOSTED, name.re is NAME and bool(name["stft"])
                key = f"{item['file'].removesuffix('.rbf')}@{(item['sha256'] or 'unknown')[:12]}"
                entry = images.setdefault(key, {
                    "id": key, "file": item["file"], "version": name["version"], "size": name["size"], "stft": stft, "tx": hosted,
                    "name": f"原廠功能 v{name['version']}（含 TX）" if hosted else f"iWaveRx v{name['version']}" + ("（時頻圖版）" if stft else ""),
                    "fpga": _hosted_version(name["version"]) if hosted else None, "sha256": item["sha256"],
                    "bytes": item["bytes"], "features": features(name, self._table), "places": [], "sources": [],
                    "problem": None if item["sha256"] else "沒有 .sha256 校驗檔，無法確認檔案完整"})
                entry["places"].append(f"{folder.name}/{item['where']}" if "path" in item else f"{folder.name}（{item['where']}）")
                entry["sources"].append(item)
            projects.append({"name": folder.name, "path": str(folder), "branch": branch, "error": "；".join(errors) or None,
                             "images": len({(i["file"], i["sha256"]) for i in found}), "releases": sorted(known, key=version_key)})
        ordered = sorted(images.values(), key=lambda i: (version_key(i["version"]), i["size"] == "A4", i["stft"]), reverse=True)
        return {"root": str(self._root), "projects": projects, "images": ordered, "releases": releases}

    def get(self, key) -> dict:
        """
        Raises:
            ValueError: 不在清單內。網頁沒有登入，只能選掃描到的影像，不能指定任意檔案。
        """
        found = next((i for i in self.scan()["images"] if i["id"] == key), None)
        if found is None:
            raise ValueError("不在可選的影像清單內，請重新掃描")
        return found

    def fetch(self, key) -> Path:
        """把影像複製到自己的資料夾並核對校驗碼。之後原本的檔案變動也不影響燒錄。

        Raises:
            ValueError: 沒有校驗碼、讀不到，或內容和校驗碼不同。
        """
        image = self.get(key)
        if image["problem"]:
            raise ValueError(image["problem"])
        target = self._cache / image["sha256"][:12] / image["file"]
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == image["sha256"]:
            return target
        problems = []
        for source in image["sources"]:
            try:
                data = Path(source["path"]).read_bytes() if "path" in source else _git(Path(source["repo"]), "cat-file", "blob", source["blob"])
            except (OSError, subprocess.TimeoutExpired) as exc:
                problems.append(str(exc))
                continue
            if hashlib.sha256(data).hexdigest() != image["sha256"]:
                problems.append("內容和 .sha256 不同，檔案可能損壞")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_suffix(".tmp")
            temp.write_bytes(data)
            temp.replace(target)
            return target
        raise ValueError(f"無法取得 {image['file']}：{'；'.join(problems)}")


def library_version(library: dict, releases: dict) -> str | None:
    """這份 libbladeRF 是哪個發行版本；自編版只寫 git 雜湊，用發行版本的 commit 對照。"""
    text = library.get("version") or ""
    named = re.search(r"iWaveRx\.(\d+\.\d+\.\d+)", text)
    if named:
        return named[1]
    commit = re.search(r"git-([0-9a-f]{7,40})", text)
    return next((v for v, r in releases.items() if commit and r["commit"].startswith(commit[1])), None)


def pair(image: dict, libraries: list[dict], releases: dict) -> dict | None:
    """這張影像要用哪一份 libbladeRF：同版本優先，其次是同一種類中最新的。沒有能用的是 None。

    兩種類不能混用：時頻圖版影像只能配時頻圖版 libbladeRF，反過來也是。含 TX 的原廠功能影像沒有自己的 libbladeRF，
    任何一版 iWaveRx 的都能用，不算版本不同。
    """
    usable = []
    for library in libraries:
        if library.get("error") or not (library.get("stft") if image["stft"] else library.get("wifi_channels")):
            continue
        version = library_version(library, releases)
        usable.append((version == image["version"], version_key(version or "0.0.0"), library, version))
    if not usable:
        return None
    exact, _, library, version = max(usable, key=lambda u: u[:2])
    return {"id": library["id"], "name": library["name"], "version": version or library["version"], "exact": exact or bool(image.get("tx"))}


def docker_problem() -> str | None:
    return None if shutil.which("docker") else "建置 libbladeRF 需要 docker，這台電腦沒有安裝"


class Records:
    """每片板子上次由 Monitor 載入的影像。能力位元分不出相近的版本，所以要自己記。"""

    def __init__(self, path: Path):
        self._path = path

    def all(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def add(self, serial: str, target: str, entry: dict) -> None:
        data = self.all()
        data.setdefault(serial, {})[target] = entry
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self._path)
