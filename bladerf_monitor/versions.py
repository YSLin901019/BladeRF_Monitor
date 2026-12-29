"""版本管理：影像清單、載入／燒錄工作，以及建置缺少的 libbladeRF。同時只跑一個工作。"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import images, program

logger = logging.getLogger("bladerf_monitor.versions")

NAME = "版本管理"
CONFIRM = "FLASH"     # 寫入 flash 前要使用者輸入的字，和官方的 install.sh flash 相同


class Versions:
    """``broker`` 是 Monitor：借用裝置、切換 libbladeRF 都要經過它。"""

    def __init__(self, folder: Path, table: dict, libraries, broker, search_root: Path = images.ROOT.parent,
                 programmer=program.program):
        self.images = images.Images(folder / "images", table, search_root)
        self.records = images.Records(folder / "images.json")
        self._libraries = libraries
        self._broker = broker
        self._program = programmer
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._stop = False
        self._job: dict | None = None
        self._log: deque[str] = deque(maxlen=40)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def job(self) -> dict | None:
        with self._lock:
            if self._job is None:
                return None
            return {**self._job, "running": self.running, "log": list(self._log),
                    "seconds": (self._job["ended"] or time.time()) - self._job["started"]}

    def status(self, refresh: bool = False) -> dict:
        found = self.images.scan(refresh)
        libraries = self._libraries.status()
        # build：還沒有對應的 libbladeRF、可以建置的版本
        listed = []
        for image in found["images"]:
            library = images.pair(image, libraries["libraries"], found["releases"])
            build = None if library and library["exact"] else images.release_for(image, found["releases"])
            listed.append({k: v for k, v in image.items() if k != "sources"} | {"library": library, "build": build})
        return {"root": found["root"], "projects": found["projects"], "images": listed, "current_library": libraries["current"],
                "instance": libraries["instance"], "records": self.records.all(), "build_problem": images.docker_problem(), "job": self.job()}

    # ── 載入與寫入 ──────────────────────────────────────────
    def load(self, body: dict) -> dict:
        """載入 RAM 或寫入 flash。

        body 有 serial、image（清單內的 id）、target（ram 或 flash）、switch（之後改用配對的 libbladeRF）；
        寫入 flash 另要 confirm，可以加 also_ram（寫完也載入 RAM，不必重新上電）。

        Raises:
            ValueError: 設定錯誤，或裝置正在使用；訊息可直接顯示給使用者。
        """
        target = body.get("target")
        if target not in program.TARGETS:
            raise ValueError("目標必須是 ram 或 flash")
        if target == "flash" and body.get("confirm") != CONFIRM:
            raise ValueError(f"寫入 flash 前要輸入 {CONFIRM} 確認")
        serial = body.get("serial")
        if not isinstance(serial, str) or not serial:
            raise ValueError("請先選擇要載入的 bladeRF")
        image = self.images.get(body.get("image"))
        libraries = self._libraries.status()
        library = images.pair(image, libraries["libraries"], self.images.scan()["releases"])
        path = self.images.fetch(image["id"])
        switch = bool(body.get("switch")) and library is not None and library["id"] != libraries["current"]
        targets = [target, "ram"] if target == "flash" and body.get("also_ram") else [target]
        job = {"kind": "load", "serial": serial, "image": image["id"], "name": f"{image['name']} · x{image['size']}", "targets": targets,
               "library": library, "switch": library["id"] if switch else None}
        prefix = library["id"] if library else libraries["current"]
        self._begin(job, lambda: self._load(serial, image, path, targets, prefix, library["id"] if switch else None),
                    before=lambda: (self._broker.check_idle(), self._broker.lend_device(serial, NAME)))
        return self.job()

    def _load(self, serial: str, image: dict, path: Path, targets: list[str], prefix: str, switch: str | None) -> None:
        try:
            for target in targets:
                self._update(stage="載入 RAM" if target == "ram" else "準備寫入 flash", percent=None, target=target)
                result = self._program(serial, path, image["size"], target, prefix,
                                       lambda stage, percent: self._update(stage=stage, percent=percent))
                self.records.add(serial, target, {"image": image["id"], "name": image["name"], "time": time.time()})
                self._log.append(f"{program.TARGETS[target]} 完成，{result['seconds']} 秒")
        finally:
            self._update(stage="接回裝置", percent=None)
            try:
                self._broker.take_back_device(serial)
            except Exception as exc:       # 影像已載入，只是要重新連接；不能蓋掉前面的錯誤
                logger.warning("cannot take back %s: %s", serial, exc)
                self._log.append(str(exc))
        if switch is not None and targets[-1] == "ram":
            self._update(stage="切換 libbladeRF，重新啟動 Monitor")
            try:
                self._broker.restart_with(switch)
            except ValueError as exc:
                raise ValueError(f"影像已載入，但 libbladeRF 沒有切換：{exc}") from exc

    # ── 建置 libbladeRF ─────────────────────────────────────
    def build(self, version) -> dict:
        """建置一個發行版本的 libbladeRF，放在 ``libbladeRF/v<版本>``。"""
        release = self.images.scan()["releases"].get(version) if isinstance(version, str) else None
        if release is None:
            raise ValueError("找不到這個版本的原始碼，無法建置 libbladeRF")
        problem = images.docker_problem()
        if problem:
            raise ValueError(problem)
        self._begin({"kind": "build", "name": f"libbladeRF v{version}", "version": version},
                    lambda: self._build(version, Path(release["project"])), before=self._broker.check_idle)
        return self.job()

    def _build(self, version: str, project: Path) -> None:
        self._update(stage="建置中，約需幾分鐘")
        with subprocess.Popen(["bash", str(images.BUILD_SCRIPT), version], env=images.build_env(project), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as process:
            self._process = process
            for line in process.stdout:
                if line.strip():
                    self._log.append(line.strip()[:300])
        self._process = None
        if process.returncode:
            raise ValueError("已停止" if self._stop else f"建置失敗：{self._log[-1] if self._log else process.returncode}")

    # ── 工作 ────────────────────────────────────────────────
    def _begin(self, job: dict, run, before) -> None:
        with self._lock:
            if self.running:
                raise ValueError("已有載入、寫入或建置在進行，請等它結束")
            before()
            self._stop = False
            self._log.clear()
            self._job = {**job, "stage": "準備", "percent": None, "error": None, "started": time.time(), "ended": None}
            self._thread = threading.Thread(target=self._run, args=(run,), name="versions", daemon=True)
            self._thread.start()

    def _update(self, **values) -> None:
        with self._lock:
            self._job.update(values)

    def _run(self, run) -> None:
        error = None
        try:
            run()
        except (ValueError, RuntimeError) as exc:
            error = str(exc)
            logger.warning("%s failed: %s", self._job["kind"], exc)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.exception("%s failed", self._job["kind"])
        self._update(error=error, ended=time.time(), percent=None, stage="失敗" if error else "完成")

    def close(self) -> None:
        """Monitor 結束前呼叫：寫入 flash 一定等它做完，建置則直接停止。"""
        self._stop = True
        if self._process is not None:
            self._process.terminate()
        if self.running and self._job["kind"] == "load":
            print("正在載入或寫入 FPGA 影像，等它完成後才會結束；請不要拔掉板子", flush=True)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
