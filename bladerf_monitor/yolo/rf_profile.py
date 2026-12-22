"""YOLO 的 bladeRF 擷取設定：取樣率、頻寬、擷取長度、串流參數、穩定時間與預設頻點。

這裡的常數是預設值；實際使用的是 ``RxProfile``，由 ``settings["rf"]`` 產生。

改取樣率、頻寬或長度會改變時頻圖的形狀，模型要用相同的設定訓練才有意義。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from ..receive import BUFFER_SIZES, DEFAULT_STREAM, STREAM_FIELDS

# ── RF 參數────────────────────────────────
SAMPLE_RATE_HZ = 61.44e6
BANDWIDTH_HZ = 50e6
CAPTURE_DURATION_S = 15.36e-3
DEFAULT_GAIN_DB = 60
GAIN_MIN_DB = -15
GAIN_MAX_DB = 60

# ── bladeRF sync stream ────────────────────────────────────
STREAM = {**DEFAULT_STREAM, "timeout_ms": 5000}    # 緩衝區、USB 傳輸與穩定時間，各欄位見 receive.STREAM_FIELDS
SYNC_NUM_BUFFERS = STREAM["num_buffers"]
SYNC_BUFFER_SIZE = STREAM["buffer_size"]           # 擷取長度也對齊到這個大小
RETUNE_SETTLE_MS = STREAM["settle_ms"]             # 改取樣率／頻寬、一般換頻、新建串流

IQ_SCALE = 1.0 / 2048.0        # SC16_Q11 (±2048) → ±1.0
CLIP_THRESHOLD_I16 = 1900
CLIP_STRIDE = 8

# ── 頻點────────────────────────────────────────────
YOLO_PATROL_FREQUENCIES_MHZ: tuple[float, ...] = (
    2425.0, 2475.0, 5175.0, 5225.0, 5750.0, 5800.0, 5850.0,
)
ZC_FREQUENCIES_MHZ: tuple[float, ...] = (
    2414.5, 2429.5, 2444.5, 2459.5, 5756.5, 5776.5, 5796.5, 5816.5,
)
FREQ_MIN_MHZ = 70.0
FREQ_MAX_MHZ = 6000.0

# ── quick tune 格點─────────────────────────────────
QUICK_TUNE_GRID_HZ: tuple[int, ...] = tuple(mhz * 1_000_000 for mhz in range(75, 5976, 50))
MAX_QUICK_TUNE_PROFILES = 256


def mhz_to_hz(frequency_mhz: float) -> int:
    """MHz 轉整數 Hz。"""
    return int(round(float(frequency_mhz) * 1_000_000))


def calc_num_samples(sample_rate: float, duration_s: float) -> int:
    """擷取樣本數，向下對齊 SYNC_BUFFER_SIZE（sync_rx 需整數個 buffer）。"""
    raw = int(sample_rate * duration_s)
    aligned = (raw // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE
    if aligned <= 0:
        raise ValueError(f"擷取樣本數對齊後為 0（fs={sample_rate}, duration={duration_s}）")
    return aligned


def calc_drain_num_samples(sample_rate: float, settle_ms: float = RETUNE_SETTLE_MS,
                           num_buffers: int = SYNC_NUM_BUFFERS, buffer_size: int = SYNC_BUFFER_SIZE) -> int:
    """參數變更後需丟棄的樣本數：整個 host ring backlog + settle 區間，向上對齊。"""
    sr = int(sample_rate)
    if sr <= 0:
        raise ValueError(f"sample_rate 必須為正數，收到 {sample_rate}")
    required = num_buffers * buffer_size + math.ceil(sr * float(settle_ms) / 1000.0)
    return ((required + buffer_size - 1) // buffer_size) * buffer_size


@dataclass(frozen=True)
class RxProfile:
    """一組接收設定。FPGA 時頻圖的取樣率與保留的頻寬是固定的，那個來源不看這兩項。"""

    sample_rate_hz: float
    bandwidth_hz: float
    capture_s: float
    antenna: int
    stream: dict

    @classmethod
    def from_settings(cls, rf: dict) -> RxProfile:
        return cls(rf["sample_rate_msps"] * 1e6, rf["bandwidth_mhz"] * 1e6, rf["capture_ms"] / 1e3, rf["antenna"],
                   {key: rf[key] for key in STREAM_FIELDS})

    @property
    def num_samples(self) -> int:
        return calc_num_samples(self.sample_rate_hz, self.capture_s)

    def drain_samples(self, settle_ms: float) -> int:
        return calc_drain_num_samples(self.sample_rate_hz, settle_ms, self.stream["num_buffers"], self.stream["buffer_size"])


def build_preload_frequencies_hz(mode: str, frequencies_mhz: Iterable[float]) -> list[int]:
    """組出 quick tune 預載清單。

    mode:
        "grid"：119 個 50 MHz 格點在前，其餘（不在格點上的）頻點接在後面。
        "list"：只預載本次要用的頻點（啟動較快）。
        "off"：不預載，全部走完整調諧。
    """
    wanted: list[int] = []
    seen: set[int] = set()
    for mhz in frequencies_mhz:
        hz = mhz_to_hz(mhz)
        if hz not in seen:
            seen.add(hz)
            wanted.append(hz)
    if mode == "off":
        return []
    if mode == "list":
        result = wanted
    elif mode == "grid":
        grid = set(QUICK_TUNE_GRID_HZ)
        result = list(QUICK_TUNE_GRID_HZ) + [hz for hz in wanted if hz not in grid]
    else:
        raise ValueError(f"未知的 quick tune 模式：{mode}")
    if len(result) > MAX_QUICK_TUNE_PROFILES:
        raise ValueError(f"quick tune 需要 {len(result)} 個 profile，超過上限 {MAX_QUICK_TUNE_PROFILES}")
    return result


def profile_summary() -> dict:
    """給前端顯示的預設接收參數，也就是模型訓練時的設定。"""
    n = calc_num_samples(SAMPLE_RATE_HZ, CAPTURE_DURATION_S)
    return {
        "sample_rate_hz": SAMPLE_RATE_HZ,
        "bandwidth_hz": BANDWIDTH_HZ,
        "capture_duration_s": CAPTURE_DURATION_S,
        "num_samples": n,
        "actual_duration_s": n / SAMPLE_RATE_HZ,
        "default_gain_db": DEFAULT_GAIN_DB,
        "gain_range_db": [GAIN_MIN_DB, GAIN_MAX_DB],
        "stream": dict(STREAM),
        "buffer_sizes": list(BUFFER_SIZES),
        "patrol_frequencies_mhz": list(YOLO_PATROL_FREQUENCIES_MHZ),
        "zc_frequencies_mhz": list(ZC_FREQUENCIES_MHZ),
        "quick_tune_grid_count": len(QUICK_TUNE_GRID_HZ),
    }
