"""顯示用的訊號處理（純運算，不碰硬體）。"""

from __future__ import annotations

import base64
from functools import lru_cache

import numpy as np

# dB 值量化成 uint8 傳給瀏覽器：code = (dB - DB_FLOOR) / DB_STEP
DB_FLOOR = -140.0
DB_STEP = 0.625          # 涵蓋 -140 … +19 dB
FULL_SCALE = 2048.0      # SC16_Q11
CLIP_LEVEL = 1900        # 接近滿刻度 2047 就算削波


def quantize_db(db: np.ndarray) -> str:
    """dB 陣列 → base64(uint8)；非有限值落在最低碼。"""
    finite = np.nan_to_num(db, nan=DB_FLOOR, neginf=DB_FLOOR, posinf=-DB_FLOOR)
    codes = np.clip((finite - DB_FLOOR) / DB_STEP, 0, 255).astype(np.uint8)
    return base64.b64encode(codes.tobytes()).decode("ascii")


def _group_max(data: np.ndarray, groups: int, axis: int) -> np.ndarray:
    """沿 axis 分成最多 groups 組取最大值。"""
    length = data.shape[axis]
    if length <= groups:
        return data
    edges = (np.arange(groups) * length) // groups
    return np.maximum.reduceat(data, edges, axis=axis)


def spectrogram(raw: np.ndarray, nfft: int = 1024, max_rows: int = 256,
                max_cols: int = 512, full_scale: float = FULL_SCALE) -> dict:
    """交錯 I/Q（SC16_Q11 的 int16，或 iWaveRx 的 int8 配 full_scale=128）→ 時頻圖與整體指標。

    影像列是時間（上到下），欄是頻率（-fs/2 到 +fs/2），每格取區內最大功率，
    短脈衝不會在縮圖時消失。0 dBFS 為滿刻度單音。

    Raises:
        ValueError: 樣本數少於一個 FFT。
    """
    frames = len(raw) // 2 // nfft
    if frames < 1:
        raise ValueError("capture is shorter than one FFT frame")
    used = raw[: frames * nfft * 2]
    iq = used.astype(np.float32).view(np.complex64).reshape(frames, nfft)
    iq = iq * np.float32(1.0 / full_scale)

    window = np.hanning(nfft).astype(np.float32)
    spectra = np.fft.fft(iq * window, axis=1)
    power = np.square(np.abs(spectra)) / np.float32(window.sum() ** 2)
    power = np.fft.fftshift(power, axes=1)

    mean_spectrum = power.mean(axis=0)
    image = _group_max(_group_max(power, max_rows, 0), max_cols, 1)
    sample_power = np.mean(np.square(np.abs(iq)))
    return {
        "rows": int(image.shape[0]),
        "cols": int(image.shape[1]),
        "image": quantize_db(10.0 * np.log10(image + 1e-20)),
        "spectrum": quantize_db(10.0 * np.log10(_group_max(mean_spectrum, max_cols, 0) + 1e-20)),
        "rms_dbfs": float(10.0 * np.log10(sample_power + 1e-20)),
        "peak_dbfs": float(20.0 * np.log10(max(int(np.abs(used.astype(np.int32)).max()), 1) / full_scale)),
        "clip_pct": float(np.count_nonzero(np.abs(used[::8].astype(np.int32))
                                           > CLIP_LEVEL * full_scale / FULL_SCALE)
                          / max(1, used[::8].size) * 100.0),
    }


# STFT 影像的視窗。它的 0 dB 以視窗能量為準，加上這個值就和 spectrogram() 一樣，滿刻度單音是 0 dBFS
_STFT_WINDOW = np.kaiser(384, 5)
STFT_TONE_DB = float(10.0 * np.log10(_STFT_WINDOW.size * np.square(_STFT_WINDOW).sum() / _STFT_WINDOW.sum() ** 2))
STFT_FFT = 512              # 補零到 512 點，功率加總時要扣掉這個倍數
STFT_CLIP_COMPONENTS = 536  # 每個 frame 檢查削波的 I、Q 個數（268 個新樣本）


@lru_cache(maxsize=4)
def _stft_tables(db_offset: float) -> tuple[np.ndarray, np.ndarray]:
    """16 位元對數碼 → (dB, 線性功率)；碼 0 代表沒有功率。"""
    db = np.arange(65536) * (10.0 * np.log10(2.0) / 1024.0) - db_offset
    db[0] = -np.inf
    return db, np.power(10.0, db / 10.0).astype(np.float32)


def stft_image(bins: np.ndarray, clip_count: np.ndarray, db_offset: float, max_rows: int = 256) -> dict:
    """FPGA 算好的時頻圖 (frames, bins) → 與 ``spectrogram()`` 相同欄位的影像與指標。

    ``rms_dbfs`` 是 FPGA 送出的頻率範圍內的功率，``peak_dbfs`` 是最強的一格（不是取樣值）。
    """
    db, linear = _stft_tables(db_offset)
    mean = linear[bins].mean(axis=0, dtype=np.float64)
    image = _group_max(bins, max_rows, 0)
    band = mean.sum() * _STFT_WINDOW.size / STFT_FFT
    return {
        "rows": int(image.shape[0]),
        "cols": int(image.shape[1]),
        "image": quantize_db(db[image] + STFT_TONE_DB),
        "spectrum": quantize_db(10.0 * np.log10(mean + 1e-20) + STFT_TONE_DB),
        "rms_dbfs": float(10.0 * np.log10(band + 1e-20)),
        "peak_dbfs": float(max(db[int(bins.max())] + STFT_TONE_DB, -200.0)),
        "clip_pct": float(clip_count.sum(dtype=np.int64) / (len(bins) * STFT_CLIP_COMPONENTS) * 100.0),
    }


def reduce_spectrum(power_db: np.ndarray, start_hz: float, bin_hz: float,
                    view_lo: float | None, view_hi: float | None,
                    points: int) -> tuple[np.ndarray, float, float]:
    """取 [view_lo, view_hi] 範圍並縮到最多 points 點（每格取最大值）。

    Returns:
        (dB 陣列, 第一格左緣 Hz, 每格寬度 Hz)
    """
    count = len(power_db)
    first = 0 if view_lo is None else int(np.floor((view_lo - start_hz) / bin_hz))
    last = count if view_hi is None else int(np.ceil((view_hi - start_hz) / bin_hz)) + 1
    first = min(max(first, 0), count - 1)
    last = min(max(last, first + 1), count)
    section = power_db[first:last]
    reduced = _group_max(section, points, 0)
    left = start_hz + (first - 0.5) * bin_hz
    return reduced, float(left), float(bin_hz * len(section) / len(reduced))
