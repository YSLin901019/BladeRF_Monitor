"""各階段耗時與速度統計（執行緒安全，不碰硬體）。"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager

RECENT_WINDOW = 200   # p95 取最近這麼多筆
TIMELINE_LIMIT = 400  # 單一循環最多保留的時間軸事件


class _Stage:
    __slots__ = ("count", "total", "last", "min", "max", "recent")

    def __init__(self) -> None:
        self.count = 0
        self.total = 0.0
        self.last = 0.0
        self.min = float("inf")
        self.max = 0.0
        self.recent: deque[float] = deque(maxlen=RECENT_WINDOW)

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        self.last = seconds
        self.min = min(self.min, seconds)
        self.max = max(self.max, seconds)
        self.recent.append(seconds)

    def row(self) -> dict:
        ordered = sorted(self.recent)
        p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))] if ordered else 0.0
        return {
            "count": self.count,
            "last_ms": self.last * 1e3,
            "avg_ms": self.total / self.count * 1e3 if self.count else 0.0,
            "min_ms": self.min * 1e3 if self.count else 0.0,
            "max_ms": self.max * 1e3,
            "p95_ms": p95 * 1e3,
            "total_s": self.total,
        }


class Stats:
    """以 ``(step, stage)`` 為鍵的耗時統計，加上每個任務步驟的速度累計。

    ``step`` 是任務鏈的步驟編號（0 起算）；-1 代表不屬於任何步驟。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._stages: dict[tuple[int, str], _Stage] = {}
            self._steps: dict[int, dict] = {}
            self._timeline: list[dict] = []
            self._last_timeline: list[dict] = []
            self._cycle_started = time.perf_counter()

    def record(self, step: int, stage: str, seconds: float, started: float | None = None) -> None:
        """記錄一筆耗時；``started`` (perf_counter) 有給才放進循環時間軸。"""
        with self._lock:
            self._stages.setdefault((step, stage), _Stage()).add(seconds)
            if started is not None and len(self._timeline) < TIMELINE_LIMIT:
                self._timeline.append({
                    "step": step,
                    "stage": stage,
                    "start_ms": (started - self._cycle_started) * 1e3,
                    "ms": seconds * 1e3,
                })

    @contextmanager
    def timed(self, step: int, stage: str, timeline: bool = True):
        """只記錄成功完成的區段；丟例外的呼叫不列入統計。"""
        started = time.perf_counter()
        yield
        self.record(step, stage, time.perf_counter() - started,
                    started if timeline else None)

    def add_step_run(self, step: int, wall_s: float, **amounts: float) -> None:
        """累加一次步驟執行。

        amounts 可含 ``samples``、``air_s``（樣本涵蓋的時間）、``bytes``、
        ``sweeps``、``sweep_run_s``、``span_hz``（已掃過的頻寬總和）、``bad``、
        ``stream_errors``（sweep 串流統計的錯誤計數）。
        """
        with self._lock:
            total = self._steps.setdefault(step, {"runs": 0, "wall_s": 0.0})
            total["runs"] += 1
            total["wall_s"] += wall_s
            total["last_wall_s"] = wall_s
            for key, value in amounts.items():
                total[key] = total.get(key, 0.0) + value

    def start_cycle(self) -> None:
        with self._lock:
            self._timeline = []
            self._cycle_started = time.perf_counter()

    def end_cycle(self) -> None:
        with self._lock:
            self._last_timeline = list(self._timeline)

    def snapshot(self) -> dict:
        with self._lock:
            stages = [
                {"step": step, "stage": stage, **data.row()}
                for (step, stage), data in self._stages.items()
            ]
            stages.sort(key=lambda row: row["step"])  # 穩定排序，保留步驟內的發生順序
            return {
                "stages": stages,
                "steps": {str(k): _speeds(v) for k, v in self._steps.items()},
                "timeline": list(self._last_timeline),
            }


def _speeds(total: dict) -> dict:
    wall = total["wall_s"]
    runs = total["runs"]
    out = {
        "runs": runs,
        "avg_wall_ms": wall / runs * 1e3 if runs else 0.0,
        "last_wall_ms": total.get("last_wall_s", 0.0) * 1e3,
    }
    if wall <= 0:
        return out
    if total.get("samples"):
        out["effective_msps"] = total["samples"] / wall / 1e6
        out["usb_mb_s"] = total.get("bytes", 0.0) / wall / 1e6
        out["duty_pct"] = total.get("air_s", 0.0) / wall * 100.0
    if total.get("sweeps"):
        out["sweeps_per_s"] = total["sweeps"] / wall
        if total.get("sweep_run_s"):
            out["run_sweeps_per_s"] = total["sweeps"] / total["sweep_run_s"]
        out["ghz_per_s"] = total.get("span_hz", 0.0) / wall / 1e9
        out["bad_sweeps"] = int(total.get("bad", 0))
        if "stream_errors" in total:
            out["stream_errors"] = int(total["stream_errors"])
    return out
