"""iSmartWave 的 bladeRF YOLO 擷取設定（比照主系統，不在本系統另行發明）。

數值來源（ismartwave repo）：
- packages/scheduler/mission_builder.py：YOLO_SAMPLE_RATE_HZ / YOLO_BANDWIDTH_HZ /
  YOLO_TIME_DURATION_SEC / DEFAULT_YOLO_GAIN
- packages/receiver/sa/bladeRF.py：SYNC_* 串流參數、settle 時間、SC16_Q11 縮放、
  calc_num_samples / calc_drain_num_samples
- packages/receiver/sa/quick_tune_plan.py：quick tune 50 MHz 格點
- packages/sweeper/frequency_plan.py：YOLO 輪巡與 ZC 頻點
"""

from __future__ import annotations

import math
from typing import Iterable

# ── YOLO 任務 RF 參數（mission_builder.py）────────────────────────────────
SAMPLE_RATE_HZ = 61.44e6
BANDWIDTH_HZ = 50e6
CAPTURE_DURATION_S = 15.36e-3
DEFAULT_GAIN_DB = 60
GAIN_MIN_DB = -15
GAIN_MAX_DB = 60

# ── bladeRF sync stream（bladeRF.py）────────────────────────────────────
SYNC_NUM_BUFFERS = 16
SYNC_BUFFER_SIZE = 8192
SYNC_NUM_TRANSFERS = 8
SYNC_STREAM_TIMEOUT_MS = 5000

RETUNE_SETTLE_MS = 10.0        # 改取樣率／頻寬、一般換頻、新建串流
QUICK_RETUNE_SETTLE_MS = 3.0   # quick tune 換頻
GAIN_SETTLE_MS = 3.0           # 只改增益

IQ_SCALE = 1.0 / 2048.0        # SC16_Q11 (±2048) → ±1.0
CLIP_THRESHOLD_I16 = 1900
CLIP_STRIDE = 8

# ── 頻點（frequency_plan.py）────────────────────────────────────────────
YOLO_PATROL_FREQUENCIES_MHZ: tuple[float, ...] = (
    2425.0, 2475.0, 5175.0, 5225.0, 5750.0, 5800.0, 5850.0,
)
ZC_FREQUENCIES_MHZ: tuple[float, ...] = (
    2414.5, 2429.5, 2444.5, 2459.5, 5756.5, 5776.5, 5796.5, 5816.5,
)
FREQ_MIN_MHZ = 70.0
FREQ_MAX_MHZ = 6000.0

# ── quick tune 格點（quick_tune_plan.py）─────────────────────────────────
QUICK_TUNE_GRID_HZ: tuple[int, ...] = tuple(mhz * 1_000_000 for mhz in range(75, 5976, 50))
MAX_QUICK_TUNE_PROFILES = 256


def mhz_to_hz(frequency_mhz: float) -> int:
    """MHz 轉整數 Hz（與主系統 int(round(mhz*1e6)) 一致）。"""
    return int(round(float(frequency_mhz) * 1_000_000))


def calc_num_samples(sample_rate: float, duration_s: float) -> int:
    """擷取樣本數，向下對齊 SYNC_BUFFER_SIZE（sync_rx 需整數個 buffer）。"""
    raw = int(sample_rate * duration_s)
    aligned = (raw // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE
    if aligned <= 0:
        raise ValueError(f"擷取樣本數對齊後為 0（fs={sample_rate}, duration={duration_s}）")
    return aligned


def calc_drain_num_samples(sample_rate: float, settle_ms: float = RETUNE_SETTLE_MS) -> int:
    """參數變更後需丟棄的樣本數：整個 host ring backlog + settle 區間，向上對齊。"""
    sr = int(sample_rate)
    if sr <= 0:
        raise ValueError(f"sample_rate 必須為正數，收到 {sample_rate}")
    required = SYNC_NUM_BUFFERS * SYNC_BUFFER_SIZE + math.ceil(sr * float(settle_ms) / 1000.0)
    return ((required + SYNC_BUFFER_SIZE - 1) // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE


def build_preload_frequencies_hz(mode: str, frequencies_mhz: Iterable[float]) -> list[int]:
    """組出 quick tune 預載清單。

    mode:
        "grid"：比照主系統，119 個 50 MHz 格點在前，其餘（不在格點上的）頻點接在後面。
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
    """給前端顯示的主系統固定 RF 參數。"""
    n = calc_num_samples(SAMPLE_RATE_HZ, CAPTURE_DURATION_S)
    return {
        "sample_rate_hz": SAMPLE_RATE_HZ,
        "bandwidth_hz": BANDWIDTH_HZ,
        "capture_duration_s": CAPTURE_DURATION_S,
        "num_samples": n,
        "actual_duration_s": n / SAMPLE_RATE_HZ,
        "default_gain_db": DEFAULT_GAIN_DB,
        "gain_range_db": [GAIN_MIN_DB, GAIN_MAX_DB],
        "sync": {
            "num_buffers": SYNC_NUM_BUFFERS,
            "buffer_size": SYNC_BUFFER_SIZE,
            "num_transfers": SYNC_NUM_TRANSFERS,
            "timeout_ms": SYNC_STREAM_TIMEOUT_MS,
            "format": "SC16_Q11",
        },
        "settle_ms": {
            "retune_full": RETUNE_SETTLE_MS,
            "retune_quick": QUICK_RETUNE_SETTLE_MS,
            "gain": GAIN_SETTLE_MS,
        },
        "patrol_frequencies_mhz": list(YOLO_PATROL_FREQUENCIES_MHZ),
        "zc_frequencies_mhz": list(ZC_FREQUENCIES_MHZ),
        "quick_tune_grid_count": len(QUICK_TUNE_GRID_HZ),
    }
