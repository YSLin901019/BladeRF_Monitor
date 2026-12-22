"""設定結構、預設值與伺服器端驗證。

設定分五段：source（資料來源）、rf（bladeRF）、spectrogram（STFT）、model（模型與前／後處理）、
runtime（執行緒與 CPU）。前端只送要改的欄位（patch），由 ``merge_settings`` 驗證後合併。
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path

from .. import receive
from . import rf_profile
from .dsp.stft import crop_range
from .dsp.windows import WINDOW_NAMES

logger = logging.getLogger("bladerf_monitor.yolo.config")

SOURCE_TYPES = ("bladerf", "bladerf_stft", "synthetic", "iq_file", "spectrogram_file")
HARDWARE_SOURCES = ("bladerf", "bladerf_stft")   # 會自己開啟 bladeRF 的來源
RECEIVE_MODES = receive.RECEIVE_MODES
IWAVE_RATES_MSPS = (76.8, 61.44)
QUICK_TUNE_MODES = ("list", "grid")
IWAVE_GAIN_MIN_DB = 0
STFT_BINS = (312, 416)
STFT_ENGINES = ("torch", "numpy")
NO_MODEL = "none"

DEFAULT_SETTINGS: dict = {
    "source": {
        "type": "bladerf",
        "file": "",
        "serial": "",
        "pipelined": True,      # 擷取與處理分在兩個執行緒
        "queue_depth": 2,
        "realtime": True,       # 模擬／檔案來源依擷取時長節流，模擬真實擷取速度
    },
    "rf": {
        "frequencies_mhz": list(rf_profile.YOLO_PATROL_FREQUENCIES_MHZ),
        "hop": True,            # 每次擷取換下一個頻點
        "gain_db": rf_profile.DEFAULT_GAIN_DB,
        "receive_mode": "quick",  # 見 RECEIVE_MODES
        "quick_tune": "list",   # 接收模式是 quick 時預載哪些頻點
        "stft_bins": 312,       # FPGA 時頻圖的頻率 bin：312 = 內插到 160 kHz 格點，416 = FPGA 原始輸出
        # 以下是接收環境；取樣率、頻寬、擷取長度改了時頻圖的形狀會跟著變，模型要用相同的設定訓練才準
        "antenna": 0,           # 0 = RX1、1 = RX2
        "sample_rate_msps": rf_profile.SAMPLE_RATE_HZ / 1e6,
        "bandwidth_mhz": rf_profile.BANDWIDTH_HZ / 1e6,
        "capture_ms": round(rf_profile.CAPTURE_DURATION_S * 1e3, 6),
        **rf_profile.STREAM,    # 緩衝區、USB 傳輸與穩定時間；iWaveRx 自己管理，不看這些
    },
    "spectrogram": {
        "fft_size": 384,
        "overlap": 0.3,
        "window": "kaiser",
        "kaiser_beta": 5.0,
        "engine": "torch",
        "torch_threads": 1,     # 避免和其他執行緒搶 CPU
    },
    "model": {
        "path": NO_MODEL,
        "input_auto": True,     # 依模型檔的輸入尺寸（HEF 固定）
        "input_height": 1280,
        "input_width": 128,
        "blur": True,
        "conf": 0.25,
        "iou": 0.70,
        "unknown_suppress_iou": 0.35,
        "class_names": [
            "DJI", "Autel_skylink", "Autel_nonskylink", "Skydio",
            "Parrot", "Unknown", "Skydio_2", "align",
        ],
    },
    "runtime": {
        "acq_cpus": "",         # 擷取執行緒 CPU affinity，例如 "0"；空白 = 不限制
        "proc_cpus": "",        # 處理執行緒 CPU affinity，例如 "1-3"
        "max_fps": 0.0,         # 處理速率上限；0 = 不限制
    },
}

# 這些欄位改了需要重開來源或模型；其餘欄位在下一張圖即時生效。
RESTART_KEYS = {
    ("source", "type"), ("source", "file"), ("source", "serial"),
    ("source", "pipelined"), ("source", "queue_depth"), ("source", "realtime"),
    ("rf", "receive_mode"), ("rf", "quick_tune"), ("rf", "antenna"), ("rf", "sample_rate_msps"), ("rf", "bandwidth_mhz"),
    ("rf", "capture_ms"), *(("rf", key) for key in receive.STREAM_FIELDS), ("model", "path"), ("model", "class_names"),
    ("runtime", "acq_cpus"), ("runtime", "proc_cpus"),
}

_CPU_LIST = re.compile(r"^\s*(\d+(\s*-\s*\d+)?)(\s*,\s*\d+(\s*-\s*\d+)?)*\s*$")
_SERIAL = re.compile(r"^[0-9A-Fa-f]{0,64}$")


class SettingsError(ValueError):
    """設定值不合法；訊息直接顯示給使用者。"""


def parse_cpu_list(text: str) -> set[int] | None:
    """"0,2-3" → {0,2,3}；空字串 → None（不限制）。"""
    text = (text or "").strip()
    if not text:
        return None
    if not _CPU_LIST.match(text):
        raise SettingsError(f"CPU 清單格式錯誤：{text}（例：0 或 1-3 或 0,2）")
    cpus: set[int] = set()
    for part in text.split(","):
        if "-" in part:
            lo, hi = (int(x) for x in part.split("-"))
            if lo > hi:
                raise SettingsError(f"CPU 範圍錯誤：{part.strip()}")
            cpus.update(range(lo, hi + 1))
        else:
            cpus.add(int(part))
    if max(cpus) > 255:
        raise SettingsError("CPU 編號超出範圍")
    return cpus


def _number(value, low: float, high: float, label: str, integer: bool = False):
    if isinstance(value, bool):
        raise SettingsError(f"{label} 必須是數字")
    try:
        num = int(value) if integer else float(value)
    except (TypeError, ValueError):
        raise SettingsError(f"{label} 必須是數字") from None
    if integer and float(value) != num:
        raise SettingsError(f"{label} 必須是整數")
    if not (low <= num <= high):
        raise SettingsError(f"{label} 須介於 {low:g} 與 {high:g}")
    return num


def _bool(value, label: str) -> bool:
    if isinstance(value, bool):
        return value
    raise SettingsError(f"{label} 必須是 true/false")


def _choice(value, options, label: str):
    if value not in options:
        raise SettingsError(f"{label} 只能是：{'、'.join(map(str, options))}")
    return value


def _validate_field(section: str, key: str, value, allowed_models: set[str] | None,
                    allowed_files: set[str] | None):
    s = rf_profile
    if section == "source":
        if key == "type":
            return _choice(value, SOURCE_TYPES, "資料來源")
        if key == "file":
            value = str(value or "")
            if value and allowed_files is not None and value not in allowed_files:
                raise SettingsError("檔案不在 data/yolo/ 的清單中")
            return value
        if key == "serial":
            value = str(value or "").strip()
            if not _SERIAL.match(value):
                raise SettingsError("bladeRF 序號只能是 16 進位字元")
            return value
        if key in ("pipelined", "realtime"):
            return _bool(value, key)
        if key == "queue_depth":
            return _number(value, 1, 16, "佇列深度", integer=True)
    elif section == "rf":
        if key == "frequencies_mhz":
            if not isinstance(value, list) or not value:
                raise SettingsError("至少要有一個中心頻率")
            if len(value) > 64:
                raise SettingsError("中心頻率最多 64 個")
            freqs = [_number(v, s.FREQ_MIN_MHZ, s.FREQ_MAX_MHZ, "中心頻率 (MHz)") for v in value]
            return list(dict.fromkeys(round(f, 4) for f in freqs))
        if key == "hop":
            return _bool(value, "輪巡換頻")
        if key == "gain_db":
            return _number(value, s.GAIN_MIN_DB, s.GAIN_MAX_DB, "增益 (dB)", integer=True)
        if key == "receive_mode":
            return _choice(value, RECEIVE_MODES, "接收模式")
        if key == "quick_tune":
            return _choice(value, QUICK_TUNE_MODES, "quick tune 模式")
        if key == "stft_bins":
            return _choice(_number(value, 1, 4096, "頻率 bin 數", integer=True), STFT_BINS, "頻率 bin 數")
        if key == "antenna":
            return _choice(_number(value, 0, 1, "天線", integer=True), (0, 1), "天線")
        if key == "sample_rate_msps":
            return _number(value, 0.521, 76.8, "取樣率 (MS/s)")
        if key == "bandwidth_mhz":
            return _number(value, 0.2, 56, "頻寬 (MHz)")
        if key == "capture_ms":
            return _number(value, 0.5, 100, "擷取長度 (ms)")
        if key in receive.STREAM_FIELDS:
            try:
                return receive.stream_field(key, value)
            except ValueError as exc:
                raise SettingsError(str(exc)) from None
    elif section == "spectrogram":
        if key == "fft_size":
            return _number(value, 16, 16384, "FFT size", integer=True)
        if key == "overlap":
            return _number(value, 0.0, 0.95, "overlap")
        if key == "window":
            return _choice(value, WINDOW_NAMES, "窗函數")
        if key == "kaiser_beta":
            return _number(value, 0.0, 40.0, "Kaiser β")
        if key == "engine":
            return _choice(value, STFT_ENGINES, "STFT 引擎")
        if key == "torch_threads":
            return _number(value, 0, 64, "torch 執行緒數", integer=True)
    elif section == "model":
        if key == "path":
            value = str(value or NO_MODEL)
            if value != NO_MODEL and allowed_models is not None and value not in allowed_models:
                raise SettingsError("模型不在允許的模型目錄清單中")
            return value
        if key == "input_auto":
            return _bool(value, "自動輸入尺寸")
        if key == "input_height":
            return _number(value, 32, 4096, "模型輸入高度", integer=True)
        if key == "input_width":
            return _number(value, 32, 4096, "模型輸入寬度", integer=True)
        if key == "blur":
            return _bool(value, "高斯模糊")
        if key == "conf":
            return _number(value, 0.01, 0.99, "信心門檻")
        if key in ("iou", "unknown_suppress_iou"):
            return _number(value, 0.05, 0.99, "IoU 門檻")
        if key == "class_names":
            if (not isinstance(value, list) or not value or len(value) > 256
                    or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in value)):
                raise SettingsError("類別名稱需為 1–256 個非空字串")
            return list(value)
    elif section == "runtime":
        if key in ("acq_cpus", "proc_cpus"):
            value = str(value or "").strip()
            parse_cpu_list(value)
            return value
        if key == "max_fps":
            return _number(value, 0.0, 1000.0, "最大處理速率")
    raise SettingsError(f"未知的設定欄位：{section}.{key}")


def merge_settings(current: dict, patch: dict, *, allowed_models: set[str] | None = None,
                   allowed_files: set[str] | None = None) -> tuple[dict, set[tuple[str, str]]]:
    """驗證 patch 並回傳 (新設定, 有變動的欄位)。任何錯誤都不改動 current。"""
    if not isinstance(patch, dict):
        raise SettingsError("設定必須是 JSON 物件")
    merged = copy.deepcopy(current)
    changed: set[tuple[str, str]] = set()
    for section, fields in patch.items():
        if section not in DEFAULT_SETTINGS:
            raise SettingsError(f"未知的設定區塊：{section}")
        if not isinstance(fields, dict):
            raise SettingsError(f"{section} 必須是 JSON 物件")
        for key, value in fields.items():
            if key not in DEFAULT_SETTINGS[section]:
                raise SettingsError(f"未知的設定欄位：{section}.{key}")
            new_value = _validate_field(section, key, value, allowed_models, allowed_files)
            if merged[section][key] != new_value:
                merged[section][key] = new_value
                changed.add((section, key))
    _cross_check(merged)
    _check_receive_mode(merged)
    return merged, changed


def _cross_check(settings: dict) -> None:
    _check_rf(settings)
    sp = settings["spectrogram"]
    hop = int(sp["fft_size"] * (1 - sp["overlap"]))
    if hop < 1:
        raise SettingsError("overlap 太大：hop 會小於 1 個樣本")
    profile = rf_profile.RxProfile.from_settings(settings["rf"])
    if settings["source"]["type"] == "bladerf_stft":      # FPGA 固定的規格，不看下面的 STFT 設定
        return
    start, stop = crop_range(sp["fft_size"], profile.sample_rate_hz, profile.bandwidth_hz)
    bins = stop - start
    if bins < 4:
        raise SettingsError("FFT size 太小：裁切後頻率 bin 少於 4")
    if sp["fft_size"] > profile.num_samples:
        raise SettingsError("FFT size 大於單次擷取樣本數")


def _check_rf(settings: dict) -> None:
    rf = settings["rf"]
    try:
        receive.check_stream(rf)
        rf_profile.RxProfile.from_settings(rf).num_samples
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
    if settings["source"]["type"] == "bladerf_stft":      # FPGA 固定 61.44 MS/s，不看取樣率
        return
    if rf["bandwidth_mhz"] > rf["sample_rate_msps"]:
        raise SettingsError(f"頻寬 {rf['bandwidth_mhz']:g} MHz 不能大於取樣率 {rf['sample_rate_msps']:g} MS/s")
    if settings["source"]["type"] == "bladerf":
        if rf["receive_mode"] == "iwave":
            if rf["sample_rate_msps"] not in IWAVE_RATES_MSPS:
                raise SettingsError("接收模式 iWaveRx 的取樣率只能是 76.8 或 61.44 MS/s")
        elif rf["sample_rate_msps"] > 61.44:
            raise SettingsError("quick tune 與一般換頻的取樣率最高 61.44 MS/s")


def _check_receive_mode(settings: dict) -> None:
    rf = settings["rf"]
    if (settings["source"]["type"] in HARDWARE_SOURCES and rf["receive_mode"] == "iwave"
            and rf["gain_db"] < IWAVE_GAIN_MIN_DB):
        raise SettingsError(f"接收模式 iWaveRx 的增益須介於 {IWAVE_GAIN_MIN_DB} 與 {rf_profile.GAIN_MAX_DB} dB，"
                            f"目前是 {rf['gain_db']} dB")


def needs_restart(changed: set[tuple[str, str]]) -> bool:
    return any(item in RESTART_KEYS for item in changed)


def defaults() -> dict:
    return copy.deepcopy(DEFAULT_SETTINGS)


def load_settings(path: Path) -> dict:
    """讀取已儲存設定；欄位不合法時逐欄退回預設，不讓壞檔擋住啟動。"""
    settings = defaults()
    if not path.is_file():
        return settings
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("無法讀取設定檔 %s：%s，改用預設值", path, exc)
        return settings
    if not isinstance(saved, dict):
        return settings
    rf = saved.get("rf")
    if isinstance(rf, dict) and rf.get("quick_tune") == "off":   # 舊版以 off 表示每次都完整調諧
        saved["rf"] = {"receive_mode": "normal", **{k: v for k, v in rf.items() if k != "quick_tune"}}
    for section, fields in saved.items():
        if section not in settings or not isinstance(fields, dict):
            continue
        for key, value in fields.items():
            if key not in settings[section]:
                continue
            try:
                settings[section][key] = _validate_field(section, key, value, None, None)
            except SettingsError as exc:
                logger.warning("設定 %s.%s 無效（%s），改用預設值", section, key, exc)
    try:
        _check_rf(settings)
    except SettingsError as exc:
        logger.warning("已儲存的接收設定無效（%s），改用預設值", exc)
        settings["rf"].update({k: v for k, v in defaults()["rf"].items()
                               if k in receive.STREAM_FIELDS or k in ("sample_rate_msps", "bandwidth_mhz", "capture_ms")})
    try:
        _cross_check(settings)
    except SettingsError as exc:
        logger.warning("已儲存的時頻圖設定無效（%s），改用預設值", exc)
        settings["spectrogram"] = defaults()["spectrogram"]
    try:
        _check_receive_mode(settings)
    except SettingsError as exc:
        logger.warning("%s，改用預設的接收模式", exc)
        settings["rf"]["receive_mode"] = defaults()["rf"]["receive_mode"]
    return settings


def save_settings(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
