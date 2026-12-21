"""任務鏈的設定格式與驗證（純資料，不碰硬體）。"""

from __future__ import annotations

import math

from .decode import BOTH_ANTENNAS, DECODE_BANDS, MAX_WIFI_CHANNELS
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

IWAVE_RATE_MSPS = 76.8          # iWaveRx 的 IQ 預設取樣率；舊版 libbladeRF 只有這個值
IWAVE_RATES_MSPS = (IWAVE_RATE_MSPS, 61.44)
IWAVE_USABLE_BW_MHZ = 44.8      # iWaveRx sweep 每步保留的頻譜寬度（libbladeRF 預設值）

# 全部走 iWaveRx 介面的任務串：與主系統相同的呼叫，v1.1.0 以後的 libbladeRF 才有
DEFAULT_IWAVE_CHAIN = {
    "loops": 0,
    "continue_on_error": False,
    "steps": [
        {"type": "iq", "enabled": True, "channel": 0, "antenna": BOTH_ANTENNAS, "freqs_mhz": [2440.0],
         "sample_rate_msps": IWAVE_RATE_MSPS, "bandwidth_mhz": 56.0, "gain_db": 40,
         "duration_ms": 15.0, "repeats": 3, "tune": "iwave"},
        {"type": "sweep", "enabled": True, "mode": "iwave", "channel": 0,
         "start_mhz": 2400.0, "stop_mhz": 2500.0, "gain_db": 40, "dwell_us": 100.0,
         "sweeps": 5, "usable_bw_mhz": IWAVE_USABLE_BW_MHZ},
        {"type": "decode", "enabled": True, "band": "2.4", "wifi_channels": [6], "dsss": True,
         "ofdm": True, "dji": False, "channel": 0, "bandwidth_mhz": 56.0, "gain_db": 30, "dwell_ms": 500,
         "repeats": 1},
    ],
}

# 時頻圖版的影像與 libbladeRF：只有 iWaveRx 的 IQ 與 STFT
DEFAULT_STFT_CHAIN = {
    "loops": 0,
    "continue_on_error": False,
    "steps": [
        {"type": "stft", "enabled": True, "channel": 0, "freqs_mhz": [2440.0], "bandwidth_mhz": 56.0,
         "gain_db": 40, "duration_ms": 15.33, "repeats": 3, "tune": "iwave"},
        {"type": "iq", "enabled": True, "channel": 0, "antenna": BOTH_ANTENNAS, "freqs_mhz": [2440.0],
         "sample_rate_msps": IWAVE_RATE_MSPS, "bandwidth_mhz": 56.0, "gain_db": 40,
         "duration_ms": 15.0, "repeats": 3, "tune": "iwave"},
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


def _frequencies(step: dict) -> list[float]:
    freqs = step.get("freqs_mhz")
    if not isinstance(freqs, list) or not 1 <= len(freqs) <= MAX_IQ_FREQS:
        raise ValueError(f"中心頻率需為 1 到 {MAX_IQ_FREQS} 個")
    return [_number({"f": f}, "f", 70, 6000, 0, "中心頻率 (MHz)") for f in freqs]


def _iq_step(step: dict) -> dict:
    freqs = _frequencies(step)
    tune = _choice(step, "tune", ("normal", "quick", "iwave"), "normal", "擷取方式")
    iwave = tune == "iwave"
    return {
        "channel": _choice(step, "channel", (0, 1), 0, "RX 通道"),
        # iWaveRx 的天線；預設兩支，所以加這個欄位之前存的任務串照舊收兩支
        "antenna": _choice(step, "antenna", (0, 1, BOTH_ANTENNAS), BOTH_ANTENNAS, "天線"),
        "freqs_mhz": freqs,
        "sample_rate_msps": _choice(step, "sample_rate_msps", IWAVE_RATES_MSPS, IWAVE_RATE_MSPS, "iWaveRx 的取樣率 (MS/s)")
        if iwave else
        _number(step, "sample_rate_msps", 0.521, 61.44, 61.44, "取樣率 (MS/s)"),
        "bandwidth_mhz": _number(step, "bandwidth_mhz", 0.2, 56, 56, "頻寬 (MHz)"),
        "gain_db": _integer(step, "gain_db", 0 if iwave else -15, 60, 40, "增益 (dB)"),
        "duration_ms": _number(step, "duration_ms", 0.2, 200, 15, "擷取長度 (ms)"),
        "repeats": _integer(step, "repeats", 1, 1000, 1, "重複次數"),
        "tune": tune,
    }


def _stft_step(step: dict) -> dict:
    tune = _choice(step, "tune", ("iwave", "quick", "normal"), "iwave", "接收模式")   # 沒有這個欄位的舊任務串都是 iWaveRx
    return {
        "channel": _choice(step, "channel", (0, 1), 0, "天線"),
        "freqs_mhz": _frequencies(step),
        "bandwidth_mhz": _number(step, "bandwidth_mhz", 0.2, 56, 56, "頻寬 (MHz)"),
        "gain_db": _integer(step, "gain_db", 0 if tune == "iwave" else -15, 60, 40, "增益 (dB)"),
        "duration_ms": _number(step, "duration_ms", 0.2, 200, 15.33, "擷取長度 (ms)"),
        "repeats": _integer(step, "repeats", 1, 1000, 1, "重複次數"),
        "tune": tune,
    }


def _sweep_step(step: dict) -> dict:
    mode = _choice(step, "mode", ("plan", "quick", "iwave"), "plan", "sweep 方式")
    iwave = mode == "iwave"
    low = GENERAL_LO_MIN_MHZ if iwave else 50  # quick tune 格點與一般 plan 都能從 50 MHz 起（LO 最低 70 MHz，往下涵蓋半個可用頻寬）
    out = {
        "mode": mode,
        "channel": _choice(step, "channel", (0, 1), 0, "RX 通道"),
        "start_mhz": _number(step, "start_mhz", low, 6000, 400, "起始頻率 (MHz)"),
        "stop_mhz": _number(step, "stop_mhz", low, 6000, 6000, "終止頻率 (MHz)"),
        "gain_db": _integer(step, "gain_db", 0 if iwave else -15, 60, 40, "增益 (dB)"),
        "dwell_us": _number(step, "dwell_us", 17, 10000, 100, "dwell (µs)"),
        "sweeps": _integer(step, "sweeps", 1, 10000, 5, "掃描次數"),
        "usable_bw_mhz": _number(step, "usable_bw_mhz", 5, 56,
                                 IWAVE_USABLE_BW_MHZ if iwave else 40, "每步可用頻寬 (MHz)"),
    }
    if out["start_mhz"] >= out["stop_mhz"]:
        raise ValueError("起始頻率必須小於終止頻率")
    if mode == "quick":
        grid_los_for(out["start_mhz"] * 1e6, out["stop_mhz"] * 1e6)
    elif not iwave:
        # 第一個 LO 約在「起點 + 可用頻寬/2」，必須 ≥ 70 MHz（實測 50 MHz 起點需 ≥ 41 MHz）
        need = 2 * (GENERAL_LO_MIN_MHZ - out["start_mhz"]) + 1
        if out["usable_bw_mhz"] < need:
            raise ValueError(f"一般 sweep 從 {out['start_mhz']:g} MHz 起，每步可用頻寬至少需 {need:g} MHz"
                             f"（或把起始頻率提高到 {GENERAL_LO_MIN_MHZ - (out['usable_bw_mhz'] - 1) / 2:g} MHz）")
    return out


def _decode_step(step: dict) -> dict:
    band = _choice(step, "band", tuple(DECODE_BANDS), "2.4", "頻段")
    plan = DECODE_BANDS[band]
    dsss, ofdm, dji = (bool(step.get(k, d)) for k, d in (("dsss", plan["dsss"]), ("ofdm", True), ("dji", False)))
    if dsss and not plan["dsss"]:
        raise ValueError("5 GHz 頻道沒有 DSSS，只能開 OFDM")
    if not (dsss or ofdm or dji):
        raise ValueError("DSSS、OFDM、DJI 至少要開一個")
    channels = step.get("wifi_channels", [])
    if not isinstance(channels, list) or any(c not in plan["wifi"] or isinstance(c, bool) for c in channels):
        raise ValueError(f"這個頻段的 Wi-Fi 頻道只能是 {', '.join(map(str, plan['wifi']))}")
    if len(set(channels)) != len(channels) or len(channels) > MAX_WIFI_CHANNELS:
        raise ValueError(f"Wi-Fi 頻道最多 {MAX_WIFI_CHANNELS} 個，且不可重複")
    if (dsss or ofdm) and not channels:
        raise ValueError("至少要選一個 Wi-Fi 頻道")
    antennas = (0, 1, BOTH_ANTENNAS) if plan["dual"] else (0, 1)
    return {
        "band": band,
        "wifi_channels": [int(c) for c in channels],
        "dsss": dsss, "ofdm": ofdm, "dji": dji,
        "channel": _choice(step, "channel", antennas, 0, "天線"),
        "bandwidth_mhz": _number(step, "bandwidth_mhz", 0.2, 56, 56, "頻寬 (MHz)"),
        "gain_db": _integer(step, "gain_db", 0, 60, plan["gain_db"], "增益 (dB)"),
        # 上限 10 秒：停止要等這次停留結束的最壞情況
        "dwell_ms": _integer(step, "dwell_ms", 1, 10_000, 500, "停留時間 (ms)"),
        "repeats": _integer(step, "repeats", 1, 10_000, 1, "重複次數"),
    }


def _wait_step(step: dict) -> dict:
    return {"duration_ms": _number(step, "duration_ms", 1, 60000, 100, "等待時間 (ms)")}


_BUILDERS = {"iq": _iq_step, "stft": _stft_step, "sweep": _sweep_step, "decode": _decode_step, "wait": _wait_step}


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
