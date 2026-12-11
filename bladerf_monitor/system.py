"""主機資訊、軟體版本與系統負載取樣（不碰硬體）。"""

from __future__ import annotations

import os
import platform
import threading
import time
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
