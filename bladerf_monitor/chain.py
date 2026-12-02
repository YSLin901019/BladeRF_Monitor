"""任務鏈的設定格式與驗證（純資料，不碰硬體）。"""

from __future__ import annotations

import math

from .device import grid_los_for

MAX_STEPS = 32
MAX_IQ_FREQS = 32

DEFAULT_CHAIN = {
    "loops": 0,
    "continue_on_error": False,
    "steps": [
        {"type": "iq", "enabled": True, "channel": 0, "freqs_mhz": [2440.0],
         "sample_rate_msps": 61.44, "bandwidth_mhz": 56.0, "gain_db": 40,
         "duration_ms": 15.0, "repeats": 3, "tune": "normal"},
        {"type": "sweep", "enabled": True, "mode": "quick", "channel": 0,
         "start_mhz": 2400.0, "stop_mhz": 2500.0, "gain_db": 40, "dwell_us": 100.0,
         "sweeps": 5, "usable_bw_mhz": 40.0},
    ],
}


GENERAL_LO_MIN_MHZ = 70  # bladeRF 2.0 RX LO 下限


def _number(step: dict, key: str, low: float, high: float, default: float, label: str) -> float:
    value = step.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必須是數字")
    if not low <= value <= high:
        raise ValueError(f"{label} 需介於 {low:g} 到 {high:g}")
    return float(value)


def _integer(step: dict, key: str, low: int, high: int, default: int, label: str) -> int:
    return int(round(_number(step, key, low, high, default, label)))


def _choice(step: dict, key: str, options: tuple, default, label: str):
    value = step.get(key, default)
    if value not in options:
        raise ValueError(f"{label} 只能是 {', '.join(map(str, options))}")
    return value


def _iq_step(step: dict) -> dict:
    freqs = step.get("freqs_mhz")
    if not isinstance(freqs, list) or not 1 <= len(freqs) <= MAX_IQ_FREQS:
        raise ValueError(f"中心頻率需為 1 到 {MAX_IQ_FREQS} 個")
    return {
        "channel": _choice(step, "channel", (0, 1), 0, "RX 通道"),
        "freqs_mhz": [_number({"f": f}, "f", 70, 6000, 0, "中心頻率 (MHz)") for f in freqs],
        "sample_rate_msps": _number(step, "sample_rate_msps", 0.521, 61.44, 61.44, "取樣率 (MS/s)"),
        "bandwidth_mhz": _number(step, "bandwidth_mhz", 0.2, 56, 56, "頻寬 (MHz)"),
        "gain_db": _integer(step, "gain_db", -15, 60, 40, "增益 (dB)"),
        "duration_ms": _number(step, "duration_ms", 0.2, 200, 15, "擷取長度 (ms)"),
        "repeats": _integer(step, "repeats", 1, 1000, 1, "重複次數"),
        "tune": _choice(step, "tune", ("normal", "quick"), "normal", "換頻方式"),
    }


def _sweep_step(step: dict) -> dict:
    mode = _choice(step, "mode", ("plan", "quick"), "plan", "sweep 方式")
    low = 50  # quick tune 格點與一般 plan 都能從 50 MHz 起（LO 最低 70 MHz，往下涵蓋半個可用頻寬）
    out = {
        "mode": mode,
        "channel": _choice(step, "channel", (0, 1), 0, "RX 通道"),
        "start_mhz": _number(step, "start_mhz", low, 6000, 400, "起始頻率 (MHz)"),
        "stop_mhz": _number(step, "stop_mhz", low, 6000, 6000, "終止頻率 (MHz)"),
        "gain_db": _integer(step, "gain_db", -15, 60, 40, "增益 (dB)"),
        "dwell_us": _number(step, "dwell_us", 17, 10000, 100, "dwell (µs)"),
        "sweeps": _integer(step, "sweeps", 1, 10000, 5, "掃描次數"),
        "usable_bw_mhz": _number(step, "usable_bw_mhz", 5, 56, 40, "每步可用頻寬 (MHz)"),
    }
    if out["start_mhz"] >= out["stop_mhz"]:
        raise ValueError("起始頻率必須小於終止頻率")
    if mode == "quick":
        grid_los_for(out["start_mhz"] * 1e6, out["stop_mhz"] * 1e6)
    else:
        # 第一個 LO 約在「起點 + 可用頻寬/2」，必須 ≥ 70 MHz（實測 50 MHz 起點需 ≥ 41 MHz）
        need = 2 * (GENERAL_LO_MIN_MHZ - out["start_mhz"]) + 1
        if out["usable_bw_mhz"] < need:
            raise ValueError(f"一般 sweep 從 {out['start_mhz']:g} MHz 起，每步可用頻寬至少需 {need:g} MHz"
                             f"（或把起始頻率提高到 {GENERAL_LO_MIN_MHZ - (out['usable_bw_mhz'] - 1) / 2:g} MHz）")
    return out


def _wait_step(step: dict) -> dict:
    return {"duration_ms": _number(step, "duration_ms", 1, 60000, 100, "等待時間 (ms)")}


_BUILDERS = {"iq": _iq_step, "sweep": _sweep_step, "wait": _wait_step}


def validate_chain(chain: object) -> dict:
    """驗證並正規化任務鏈。

    Raises:
        ValueError: 訊息可直接顯示給使用者。
    """
    if not isinstance(chain, dict):
        raise ValueError("任務鏈格式錯誤")
    steps = chain.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"任務鏈需有 1 到 {MAX_STEPS} 個步驟")
    out = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("type") not in _BUILDERS:
            raise ValueError(f"步驟 {index + 1}：類型錯誤")
        try:
            body = _BUILDERS[step["type"]](step)
        except ValueError as exc:
            raise ValueError(f"步驟 {index + 1}：{exc}") from exc
        out.append({"type": step["type"], "enabled": bool(step.get("enabled", True)), **body})
    if not any(s["enabled"] for s in out):
        raise ValueError("至少要啟用一個步驟")
    return {
        "loops": _integer(chain, "loops", 0, 1_000_000, 0, "循環次數"),
        "continue_on_error": bool(chain.get("continue_on_error", False)),
        "steps": out,
    }
