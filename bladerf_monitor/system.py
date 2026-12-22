"""主機資訊、軟體版本與系統負載取樣（不碰硬體）。"""

from __future__ import annotations

import math
import os
import platform
import threading
import time
from collections import deque
from importlib import metadata
from pathlib import Path


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def host_info() -> dict:
    info = {
        "hostname": platform.node(),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpus": os.cpu_count(),
        "model": None,
        "os": None,
    }
    model = _read("/proc/device-tree/model")
    if model:
        info["model"] = model.split("\0")[0].strip() or None
    for line in (_read("/etc/os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            info["os"] = line.split("=", 1)[1].strip().strip('"')
    return info


def package_version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def software_versions() -> dict:
    return {
        "python": platform.python_version(),
        "numpy": package_version("numpy"),
        "bladerf_binding": package_version("bladerf"),
    }


class SysSampler:
    """CPU、溫度、記憶體與負載；CPU 使用率以兩次取樣間的差值計算。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prev = self._read_cpu()

    @staticmethod
    def _read_cpu() -> tuple[int, int] | None:
        text = _read("/proc/stat")
        if not text:
            return None
        values = [int(x) for x in text.splitlines()[0].split()[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), idle

    def sample(self) -> dict:
        out: dict = {"t": time.time(), "cpu": None, "temp": None, "mem": None, "load": None}
        now = self._read_cpu()
        with self._lock:
            prev, self._prev = self._prev, now
        if now and prev and now[0] > prev[0]:
            out["cpu"] = round(100.0 * (1 - (now[1] - prev[1]) / (now[0] - prev[0])), 1)
        try:
            out["load"] = round(os.getloadavg()[0], 2)
        except OSError:
            pass
        temp = _read("/sys/class/thermal/thermal_zone0/temp")
        if temp and temp.strip().isdigit():
            out["temp"] = int(temp) / 1000.0
        mem = {}
        for line in (_read("/proc/meminfo") or "").splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                mem[key] = int(rest.split()[0])
        if mem.get("MemTotal") and "MemAvailable" in mem:
            out["mem"] = round(100.0 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1)
        return out


class LoadRecorder:
    """在背景定時取樣主機負載，網頁沒開的時候也有紀錄。

    probe 回傳要一起記的其他數值（例如 bladeRF 的溫度）。
    """

    def __init__(self, probe=None, interval: float = 2.0, limit: int = 1800):
        self._sampler = SysSampler()
        self._probe = probe
        self._interval = interval
        self._samples: deque[dict] = deque(maxlen=limit)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="load-recorder", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            sample = self._sampler.sample()
            if self._probe is not None:
                sample.update(self._probe())
            with self._lock:
                self._samples.append(sample)

    def since(self, t: float) -> list[dict]:
        with self._lock:
            return [s for s in self._samples if s["t"] > t]

    def latest(self) -> dict:
        with self._lock:
            if self._samples:
                return self._samples[-1]
        return self._sampler.sample()

    def usage(self, start: float | None, end: float | None) -> dict | None:
        """一段時間內各項的平均與最高；沒有取樣時是 None。"""
        with self._lock:
            chosen = [s for s in self._samples if (start or 0) <= s["t"] <= (end or math.inf)]
        out = {}
        for key in ("cpu", "temp", "mem", "load", "rfic"):
            values = [s[key] for s in chosen if s.get(key) is not None]
            if values:
                out[key] = {"avg": round(sum(values) / len(values), 1), "max": round(max(values), 1)}
        return out or None

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
