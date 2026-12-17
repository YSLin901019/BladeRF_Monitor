"""顯示用的訊號處理（純運算，不碰硬體）。"""

from __future__ import annotations

import base64

import numpy as np

# dB 值量化成 uint8 傳給瀏覽器：code = (dB - DB_FLOOR) / DB_STEP
DB_FLOOR = -140.0
DB_STEP = 0.625          # 涵蓋 -140 … +19 dB
FULL_SCALE = 2048.0      # SC16_Q11
CLIP_LEVEL = 1900        # 與主系統相同的削波門檻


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
