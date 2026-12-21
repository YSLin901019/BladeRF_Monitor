"""各段耗時的滑動統計（最近 N 筆的 mean / p50 / p95 / max）與吞吐量。"""

from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np

# 顯示順序與中文名稱；group 用於前端分組
STAGE_DEFS: list[tuple[str, str, str]] = [
    ("rf.setup", "串流設定（取樣率／頻寬／啟用）", "acquire"),
    ("rf.retune", "換頻（quick tune 或完整調諧）", "acquire"),
    ("rf.gain", "改增益", "acquire"),
    ("rf.drain", "Drain（丟棄舊樣本 + settle）", "acquire"),
    ("rf.capture", "sync_rx 擷取", "acquire"),
    ("rf.iwave", "iWaveRx 擷取（含換頻）", "acquire"),
    ("rf.convert", "int16 → complex64", "acquire"),
    ("rf.stft", "FPGA 時頻圖接收", "acquire"),
    ("rf.stft_db", "uint16 → dB（含內插）", "acquire"),
    ("src.wait", "來源節流等待", "acquire"),
    ("src.copy", "來源資料複製", "acquire"),
    ("acquire.total", "擷取合計", "acquire"),
    ("queue.wait", "佇列等待", "queue"),
    ("stft.frames", "分幀 (unfold)", "stft"),
    ("stft.fft", "加窗 + FFT", "stft"),
    ("stft.power", "功率 |X|²", "stft"),
    ("stft.crop", "fftshift 重排 + 頻寬裁切", "stft"),
    ("stft.db", "10·log10", "stft"),
    ("stft.total", "時頻圖轉換合計", "stft"),
    ("pre.uint8", "dB → uint8（min-max）", "pre"),
    ("pre.blur", "GaussianBlur 3×3", "pre"),
    ("pre.resize", "Resize 到模型輸入", "pre"),
    ("pre.channels", "灰階 → 3 通道", "pre"),
    ("pre.total", "前處理合計", "pre"),
    ("model.infer", "模型推論", "model"),
    ("model.ul_pre", "（ultralytics 內部前處理）", "model"),
    ("model.ul_infer", "（ultralytics 內部推論）", "model"),
    ("model.ul_post", "（ultralytics 內部 NMS）", "model"),
    ("model.post", "後處理（DFL 解碼 + NMS）", "model"),
    ("model.total", "推論 + 後處理合計", "model"),
    ("process.total", "處理合計（時頻圖→偵測）", "total"),
    ("e2e", "端到端延遲（擷取開始→偵測完成）", "total"),
]
STAGE_LABELS = {k: v for k, v, _ in STAGE_DEFS}
STAGE_GROUPS = {k: g for k, _, g in STAGE_DEFS}


class RollingStats:
    def __init__(self, window: int = 300):
        self.window = window
        self._lock = threading.Lock()
        self._data: dict[str, deque] = {}
        self._totals: dict[str, list] = {}   # 自重置以來的 [count, sum, max]
        self._events: deque = deque(maxlen=2000)   # (perf_counter, kind)
        self._counters: dict[str, int] = {}
        self.reset_at = time.time()

    def reset(self) -> None:
        with self._lock:
            self._data.clear()
            self._totals.clear()
            self._events.clear()
            self._counters.clear()
            self.reset_at = time.time()

    def observe(self, timings: dict[str, float]) -> None:
        with self._lock:
            for key, value in timings.items():
                dq = self._data.get(key)
                if dq is None:
                    dq = self._data[key] = deque(maxlen=self.window)
                    self._totals[key] = [0, 0.0, 0.0]
                dq.append(value)
                tot = self._totals[key]
                tot[0] += 1
                tot[1] += value
                tot[2] = max(tot[2], value)

    def event(self, kind: str, at: float | None = None) -> None:
        with self._lock:
            self._events.append((time.perf_counter() if at is None else at, kind))
            self._counters[kind] = self._counters.get(kind, 0) + 1

    def count(self, kind: str, n: int = 1) -> None:
        with self._lock:
            self._counters[kind] = self._counters.get(kind, 0) + n

    def rate(self, kind: str, horizon: float = 5.0) -> float:
        """最近 horizon 秒內 kind 事件的每秒次數。"""
        now = time.perf_counter()
        with self._lock:
            times = [t for t, k in self._events if k == kind and now - t <= horizon]
        if len(times) < 2:
            return 0.0
        return (len(times) - 1) / max(times[-1] - times[0], 1e-6)

    def summary(self) -> dict:
        with self._lock:
            items = {k: np.fromiter(v, dtype=np.float64) for k, v in self._data.items() if v}
            totals = {k: list(v) for k, v in self._totals.items()}
            counters = dict(self._counters)
        stages = {}
        for key, arr in items.items():
            tot = totals[key]
            stages[key] = {
                "label": STAGE_LABELS.get(key, key),
                "group": STAGE_GROUPS.get(key, "other"),
                "last_ms": arr[-1] * 1e3,
                "mean_ms": float(arr.mean()) * 1e3,
                "p50_ms": float(np.percentile(arr, 50)) * 1e3,
                "p95_ms": float(np.percentile(arr, 95)) * 1e3,
                "min_ms": float(arr.min()) * 1e3,
                "max_ms": float(arr.max()) * 1e3,
                "std_ms": float(arr.std()) * 1e3,
                "n": int(arr.size),
                "total_n": int(tot[0]),
                "total_mean_ms": tot[1] / tot[0] * 1e3 if tot[0] else 0.0,
                "total_max_ms": tot[2] * 1e3,
            }
        order = [k for k, _, _ in STAGE_DEFS if k in stages] + sorted(k for k in stages if k not in STAGE_LABELS)
        return {"stages": {k: stages[k] for k in order}, "counters": counters,
                "window": self.window, "reset_at": self.reset_at}
