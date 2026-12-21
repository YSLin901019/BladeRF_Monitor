"""系統資源取樣（背景執行緒，每秒一次）：CPU（總／每核／本行程／各執行緒）、記憶體、溫度、時脈、降頻。"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import psutil

logger = logging.getLogger("bladerf_monitor.yolo.system")

THROTTLE_BITS = {
    0: "目前電壓不足", 1: "目前 ARM 降頻", 2: "目前被限速", 3: "目前達溫度軟限制",
    16: "曾經電壓不足", 17: "曾經 ARM 降頻", 18: "曾經被限速", 19: "曾經達溫度軟限制",
}


def _read_float(path: str, scale: float = 1.0) -> float | None:
    try:
        return float(Path(path).read_text().strip()) / scale
    except (OSError, ValueError):
        return None


def cpu_temperature() -> float | None:
    t = _read_float("/sys/class/thermal/thermal_zone0/temp", 1000.0)
    if t is not None:
        return round(t, 1)
    try:
        temps = psutil.sensors_temperatures()
        for entries in temps.values():
            if entries:
                return round(entries[0].current, 1)
    except Exception:
        pass
    return None


def cpu_freqs_mhz() -> list[float | None]:
    out = []
    for i in range(psutil.cpu_count() or 0):
        f = _read_float(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq", 1000.0)
        out.append(round(f) if f is not None else None)
    return out


def throttled() -> dict | None:
    """Raspberry Pi 的 vcgencmd get_throttled（固定指令、不經 shell）。"""
    try:
        res = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2)
        value = int(res.stdout.strip().split("=")[1], 16)
    except Exception:
        return None
    return {"raw": hex(value), "flags": [msg for bit, msg in THROTTLE_BITS.items() if value & (1 << bit)]}


class SystemSampler:
    """每秒取樣一次；thread_names 由管線註冊（native id → 名稱），用來算各執行緒 CPU%。"""

    def __init__(self, interval: float = 1.0, history: int = 300):
        self.interval = interval
        self._proc = psutil.Process()
        self._lock = threading.Lock()
        self._latest: dict = {}
        self._history: deque = deque(maxlen=history)
        self._thread_names: dict[int, str] = {}
        self._prev_threads: dict[int, float] = {}
        self._prev_t = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._extra_probes: list = []
        self._slow_every = 5
        self._tick = 0
        self._throttled = None

    def register_thread(self, native_id: int, name: str) -> None:
        with self._lock:
            self._thread_names[native_id] = name

    def unregister_thread(self, native_id: int) -> None:
        with self._lock:
            self._thread_names.pop(native_id, None)

    def add_probe(self, fn) -> None:
        """額外的低頻率探針（例如 Hailo／bladeRF 溫度），回傳 dict 併入結果。"""
        self._extra_probes.append(fn)

    def start(self) -> None:
        if self._thread is not None:
            return
        psutil.cpu_percent(percpu=True)
        self._proc.cpu_percent()
        self._thread = threading.Thread(target=self._run, name="system-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def latest(self) -> dict:
        with self._lock:
            return dict(self._latest)

    def history(self) -> list:
        with self._lock:
            return list(self._history)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                sample = self._sample()
            except Exception:
                logger.exception("系統取樣失敗")
                continue
            with self._lock:
                self._latest = sample
                self._history.append({"t": sample["time"], "cpu": sample["cpu_total"],
                                      "proc": sample["proc_cpu"], "temp": sample["cpu_temp_c"]})

    def _thread_cpu(self) -> list[dict]:
        now = time.perf_counter()
        try:
            threads = self._proc.threads()
        except Exception:
            return []
        cur = {t.id: t.user_time + t.system_time for t in threads}
        dt = (now - self._prev_t) if self._prev_t else None
        with self._lock:
            names = dict(self._thread_names)
        groups: dict[str, float] = {}
        if dt:
            for tid, total in cur.items():
                delta = total - self._prev_threads.get(tid, total)
                name = names.get(tid) or ("主執行緒" if tid == self._proc.pid else "其他執行緒")
                groups[name] = groups.get(name, 0.0) + max(delta, 0.0) / dt * 100.0
        self._prev_threads, self._prev_t = cur, now
        order = list(dict.fromkeys(list(names.values()) + ["主執行緒", "其他執行緒"]))
        return [{"name": n, "cpu": round(groups[n], 1)} for n in order if n in groups]

    def _sample(self) -> dict:
        self._tick += 1
        per_core = psutil.cpu_percent(percpu=True)
        mem = psutil.virtual_memory()
        with self._proc.oneshot():
            proc_cpu = self._proc.cpu_percent()
            rss = self._proc.memory_info().rss
            nthreads = self._proc.num_threads()
        if self._tick % self._slow_every == 1:
            self._throttled = throttled()
        sample = {
            "time": time.time(),
            "cpu_total": round(sum(per_core) / max(len(per_core), 1), 1),
            "cpu_per_core": [round(x, 1) for x in per_core],
            "cpu_count": len(per_core),
            "cpu_freq_mhz": cpu_freqs_mhz(),
            "cpu_temp_c": cpu_temperature(),
            "load_avg": [round(x, 2) for x in os.getloadavg()],
            "proc_cpu": round(proc_cpu, 1),
            "proc_rss_mb": round(rss / 2 ** 20, 1),
            "proc_threads": nthreads,
            "mem_used_pct": mem.percent,
            "mem_available_mb": round(mem.available / 2 ** 20),
            "threads": self._thread_cpu(),
            "throttled": self._throttled,
        }
        if self._tick % self._slow_every == 1:
            # 每輪重建：裝置關掉後舊溫度不再顯示
            cache: dict = {}
            for probe in self._extra_probes:
                try:
                    cache.update(probe() or {})
                except Exception:
                    pass
            self._probe_cache = cache
        sample.update(getattr(self, "_probe_cache", {}))
        return sample
