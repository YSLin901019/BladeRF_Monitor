"""選擇要載入哪一份 libbladeRF。

動態連結器只在程式啟動時讀 ``LD_LIBRARY_PATH``，載入後也換不掉，所以切換的做法是：先在另一個程序試載，
可用才記下選擇，再以新的環境變數重新執行自己（同一個 PID）。這個模組不可以匯入 ``device``，否則選之前就載入了。

libbladeRF 與 Python binding 的結構定義要一致，因此以「安裝前綴」（有 ``lib/`` 與 ``python/``）為單位一起切換。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger("bladerf_monitor.library")

ROOT = Path(__file__).resolve().parent.parent
ENV = "BLADERF_MONITOR_LIB"   # 目前套用的前綴；沒有就是系統安裝的。run.sh --lib 也會設
SYSTEM = ""                   # 系統安裝版的代號
PROBE_TIMEOUT_S = 15
# tools/build_libraries.sh 建置的各發行版本；Monitor 旁邊的專案：建置後的安裝前綴，以及解開的 release 套件
SEARCH = ("*/libbladeRF/v*", "*", "*/.build/host-install", "*/.build/package/*")

_PROBE = """
import json
from bladerf_monitor import device as d
if d._bladerf is None:
    raise SystemExit(d.IMPORT_ERROR)
d.list_devices()
print(json.dumps({"version": d.library_version(), "file": d.library_path(), "binding": d._bladerf.__file__,
    "wifi_channels": d.library_wifi_channels(), "stft": d.library_stft(), "decode": hasattr(d.iwave_rx, "dji_decode_window"), "quick_sweep": hasattr(d._bladerf.BladeRF, "sweep_plan_profiles")}))
"""


def _entries(prefix: str) -> dict[str, str]:
    """一個前綴要加進環境變數的目錄。只有 libbladeRF.so 的目錄（沒有 python/）用系統的 binding。"""
    root = Path(prefix)
    out = {"LD_LIBRARY_PATH": str(root / "lib" if (root / "lib/libbladeRF.so").is_file() else root)}
    if (root / "python/bladerf").is_dir():
        out["PYTHONPATH"] = str(root / "python")
    return out


def environment(prefix: str, env: dict | None = None) -> dict:
    """改用 ``prefix`` 時的環境變數：拿掉目前套用的那一份，再放上新的；使用者原有的設定不動。"""
    env = dict(os.environ if env is None else env)
    current = env.pop(ENV, SYSTEM)
    for source, add in ((current, False), (prefix, True)):
        for name, folder in (_entries(source) if source else {}).items():
            parts = [p for p in env.get(name, "").split(":") if p and p != folder]
            if add:
                parts.insert(0, folder)
            env[name] = ":".join(parts)
            if not parts:
                del env[name]
    if prefix:
        env[ENV] = prefix
    return env


def probe(prefix: str) -> dict:
    """在另一個程序試載，不開啟裝置。回傳版本與能力；不能用時只有 ``error``。"""
    try:
        done = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT, env=environment(prefix),
                              capture_output=True, text=True, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"試載失敗：{type(exc).__name__}"}
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        return {"error": f"無法載入：{lines[-1] if lines else f'結束碼 {done.returncode}'}"}
    info = json.loads(done.stdout.splitlines()[-1])
    for key, name in (("file", "LD_LIBRARY_PATH"), ("binding", "PYTHONPATH")):
        folder = _entries(prefix).get(name) if prefix else None
        if folder and not Path(info[key] or "/").resolve().is_relative_to(Path(folder).resolve()):
            return {"error": f"實際載入的是 {info[key]}，不是這個位置的檔案"}
    return info


class Libraries:
    """可選的 libbladeRF 清單與使用者的選擇（存在 ``library.json``）。"""

    def __init__(self, path: Path, search_root: Path = ROOT.parent, probe=probe):
        self._path = path
        self._search_root = search_root
        self._probe = probe
        self._lock = threading.Lock()
        self._cache: dict[tuple, dict] = {}
        self.current = os.environ.get(ENV, SYSTEM)
        self.instance = uuid.uuid4().hex   # 瀏覽器據此知道已經重新啟動

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        paths = data.get("paths")
        selected = data.get("selected")
        return {"selected": selected if isinstance(selected, str) else SYSTEM,
                "paths": [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []}

    def prefixes(self) -> list[str]:
        """系統安裝版、目前使用的、使用者加的，以及在旁邊專案找到的。"""
        saved = self._load()
        found = [SYSTEM, self.current, saved["selected"], *saved["paths"]]
        for pattern in SEARCH:
            for folder in sorted(self._search_root.glob(pattern)):
                if (folder / "lib/libbladeRF.so").is_file() and (folder / "python/bladerf").is_dir():
                    found.append(str(folder))
        return list(dict.fromkeys(found))

    def _check(self, prefix: str) -> dict:
        try:   # 重新編譯後要重新試載
            stamp = (Path(_entries(prefix)["LD_LIBRARY_PATH"]) / "libbladeRF.so").stat().st_mtime_ns if prefix else 0
        except OSError:
            return {"error": "找不到 libbladeRF.so"}
        key = (prefix, stamp)
        if key not in self._cache:
            self._cache[key] = self._probe(prefix)
        return self._cache[key]

    def _name(self, prefix: str) -> str:
        if not prefix:
            return "系統安裝"
        path = Path(prefix)
        return str(path.relative_to(self._search_root)) if path.is_relative_to(self._search_root) else prefix

    def status(self) -> dict:
        with self._lock:
            prefixes = self.prefixes()
            with ThreadPoolExecutor(4) as pool:
                checks = list(pool.map(self._check, prefixes))
        return {"instance": self.instance, "current": self.current, "selected": self._load()["selected"],
                "libraries": [{"id": p, "name": self._name(p), **c} for p, c in zip(prefixes, checks)]}

    def select(self, prefix) -> None:
        """記下選擇。只接受清單內的項目：網頁沒有登入，不能讓人指定任意檔案來載入。"""
        with self._lock:
            if not isinstance(prefix, str) or prefix not in self.prefixes():
                raise ValueError("不在可選的 libbladeRF 清單內")
            if prefix == self.current:
                raise ValueError("目前已經在使用這一版")
            error = self._check(prefix).get("error")
            if error:
                raise ValueError(f"這一版不能用：{error}")
            saved = self._load()
            if self.current:   # 用 --lib 指定的位置不一定找得到，記下來才切得回去
                saved["paths"] = list(dict.fromkeys([*saved["paths"], self.current]))
            saved["selected"] = prefix
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            temp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self._path)

    def saved(self) -> str:
        """啟動時要改用的前綴；已用 --lib 指定、沒選過或選的那一份不能用時是空字串。"""
        prefix = self._load()["selected"]
        if self.current or not prefix:
            return SYSTEM
        error = self._check(prefix).get("error")
        if error:
            logger.warning("上次選的 libbladeRF 不能用，改用系統安裝的。%s：%s", prefix, error)
            return SYSTEM
        return prefix


def restart(prefix: str) -> None:
    """以選定的函式庫重新執行目前的程式，參數不變。不會返回。"""
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], environment(prefix))
