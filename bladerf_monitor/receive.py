"""複合任務的接收環境：整個任務共用的接收設定，以及較底層的串流與穩定時間（純資料，不碰硬體）。

任務串的步驟可以沿用接收環境，也可以各自設定；YOLO 辨識的接收設定放在自己的 ``rf`` 設定內，
串流與穩定時間的範圍與檢查和這裡共用。
"""

from __future__ import annotations

import math

RECEIVE_MODES = ("iwave", "quick", "normal")     # iWaveRx、quick tune、一般換頻
BUFFER_SIZES = (2048, 4096, 8192, 16384, 32768, 65536)

# 欄位: (下限, 上限, 是否為整數, 名稱)
STREAM_FIELDS: dict[str, tuple[float, float, bool, str]] = {
    "settle_ms": (0, 200, False, "一般換頻與新串流的穩定時間 (ms)"),
    "quick_settle_ms": (0, 200, False, "quick tune 的穩定時間 (ms)"),
    "gain_settle_ms": (0, 200, False, "改增益的穩定時間 (ms)"),
    "num_buffers": (4, 512, True, "緩衝區個數"),
    "buffer_size": (BUFFER_SIZES[0], BUFFER_SIZES[-1], True, "緩衝區大小（樣本）"),
    "num_transfers": (1, 32, True, "USB 同時傳輸數"),
    "timeout_ms": (100, 60_000, True, "接收逾時 (ms)"),
}
DEFAULT_STREAM = {
    "settle_ms": 10.0, "quick_settle_ms": 3.0, "gain_settle_ms": 3.0,
    "num_buffers": 16, "buffer_size": 8192, "num_transfers": 8, "timeout_ms": 3500,
}
DEFAULT_ENVIRONMENT = {
    "mode": "iwave", "channel": 0, "gain_db": 40, "sample_rate_msps": 61.44, "bandwidth_mhz": 56.0, **DEFAULT_STREAM,
}


def number(value, low: float, high: float, label: str, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必須是數字")
    if not low <= value <= high:
        raise ValueError(f"{label} 需介於 {low:g} 到 {high:g}")
    if integer and value != int(value):
        raise ValueError(f"{label} 必須是整數")
    return int(value) if integer else float(value)


def stream_field(key: str, value):
    low, high, integer, label = STREAM_FIELDS[key]
    value = number(value, low, high, label, integer)
    if key == "buffer_size" and value not in BUFFER_SIZES:
        raise ValueError(f"{label} 只能是 {'、'.join(map(str, BUFFER_SIZES))}")
    return value


def check_stream(values: dict) -> None:
    if values["num_transfers"] >= values["num_buffers"]:
        raise ValueError("USB 同時傳輸數必須小於緩衝區個數")


def validate_environment(data: object) -> dict:
    """驗證並補齊接收環境。

    Raises:
        ValueError: 訊息可直接顯示給使用者。
    """
    if not isinstance(data, dict):
        raise ValueError("接收環境格式錯誤")
    data = {**DEFAULT_ENVIRONMENT, **{k: v for k, v in data.items() if k in DEFAULT_ENVIRONMENT}}
    try:
        for key, options, label in (("mode", RECEIVE_MODES, "接收模式"), ("channel", (0, 1), "天線")):
            if isinstance(data[key], bool) or data[key] not in options:
                raise ValueError(f"{label}只能是 {'、'.join(map(str, options))}")
        iwave = data["mode"] == "iwave"
        out = {
            "mode": data["mode"], "channel": data["channel"],
            "gain_db": int(round(number(data["gain_db"], 0 if iwave else -15, 60, "增益 (dB)"))),
            "sample_rate_msps": number(data["sample_rate_msps"], 0.521, 76.8, "取樣率 (MS/s)"),
            "bandwidth_mhz": number(data["bandwidth_mhz"], 0.2, 56, "頻寬 (MHz)"),
            **{key: stream_field(key, data[key]) for key in STREAM_FIELDS},
        }
        if iwave and out["sample_rate_msps"] not in (76.8, 61.44):
            raise ValueError("iWaveRx 的取樣率只能是 76.8 或 61.44 MS/s")
        if not iwave and out["sample_rate_msps"] > 61.44:
            raise ValueError("quick tune 與一般換頻的取樣率最高 61.44 MS/s")
        check_stream(out)
    except ValueError as exc:
        raise ValueError(f"接收環境：{exc}") from exc
    return out


def stream_options(environment: dict) -> dict:
    return {key: environment[key] for key in STREAM_FIELDS}


def inherit(step: dict, environment: dict) -> dict:
    """把接收環境套用到一個步驟，只填這種步驟用得到的欄位。"""
    kind, mode = step.get("type"), environment["mode"]
    if kind not in ("iq", "stft", "sweep", "decode"):
        return step
    out = {**step, "channel": environment["channel"], "gain_db": environment["gain_db"]}
    if kind == "sweep":
        out["mode"] = "plan" if mode == "normal" else mode
        return out
    out["bandwidth_mhz"] = environment["bandwidth_mhz"]
    if kind == "decode":        # 解碼只走 iWaveRx
        return out
    out["tune"] = mode
    if kind == "iq":
        out.update(sample_rate_msps=environment["sample_rate_msps"], antenna=environment["channel"])
    return out
