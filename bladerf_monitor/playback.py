"""錄製檔的回放畫面：整筆或一段時間的瀑布圖，以及游標位置的時頻圖與頻譜（純運算，不碰硬體、不解碼）。

檔案常有好幾 GB，所以瀑布圖每一列只抽幾個 FFT 取最大值；放大到夠短的時間後就會用到全部的樣本。
"""

from __future__ import annotations

import bisect
import math
import os

import numpy as np

from . import dsp
from .recording import SAMPLE_BYTES, RecordingStore

NFFT = 1024
ROWS = 600                    # 瀑布圖的時間格數
COLS = 512
MAX_FFTS = 6_000              # 一張瀑布圖最多算幾個 FFT，約 25 MB 的樣本
BATCH = 1024
MIN_SPAN_S = 1e-3             # 最多放大到這麼短
MAX_FRAME_MS = 50.0


def _finite(value, default: float) -> float:
    return default if value is None or not math.isfinite(value) else value


def _segment(meta: dict, offsets: list[int], at: int) -> dict:
    return meta["segments"][max(0, bisect.bisect_right(offsets, at) - 1)]


def _batches(path, starts: np.ndarray):
    """逐批讀出 starts 各處的一個 FFT 長度，(第幾個起, starts 的一段, float32 (n, NFFT, 2))。"""
    size = NFFT * SAMPLE_BYTES
    with open(path, "rb", buffering=0) as file:
        if len(starts) > 1 and starts[1] - starts[0] > 4 * NFFT:    # 跳著讀：不要預讀，否則 9 GB 的檔案要等好幾秒
            os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_RANDOM)
        for at in range(0, len(starts), BATCH):
            part = starts[at:at + BATCH]
            raw = b"".join(os.pread(file.fileno(), size, int(s) * SAMPLE_BYTES) for s in part)
            yield at, part, np.frombuffer(raw, np.int16).reshape(len(part), NFFT, 2).astype(np.float32)


def overview(store: RecordingStore, key: str, start_s: float = 0.0, stop_s: float | None = None) -> dict:
    """[start_s, stop_s] 的瀑布圖。``coverage`` 是實際看過的樣本比例，小於 1 時短脈衝可能沒畫出來。

    Raises:
        ValueError: 沒有這一筆，或錄製太短。
    """
    meta = store.get(key)
    rate, samples = meta["rate_hz"], meta["samples"]
    if samples < NFFT:
        raise ValueError("錄製檔太短，無法顯示")
    span = min(samples, max(NFFT, math.ceil(MIN_SPAN_S * rate)))
    first = min(max(0, int(_finite(start_s, 0.0) * rate)), samples - span)
    last = max(min(samples, int(min(_finite(stop_s, math.inf), samples / rate) * rate)), first + span)
    available = (last - first) // NFFT
    rows = min(ROWS, available)
    each = max(1, min(available // rows, MAX_FFTS // rows))
    # 每一列平均分成 each 份，各取開頭的一個 FFT
    starts = first + (np.arange(rows * each) * (last - first) // (rows * each))
    starts = np.minimum(starts, last - NFFT)
    offsets = [s["offset"] for s in meta["segments"]]
    for i, at in enumerate(starts.tolist()):        # 不跨過換頻或掉樣本的地方
        segment = _segment(meta, offsets, at)
        starts[i] = max(segment["offset"], min(at, segment["offset"] + segment["samples"] - NFFT))
    starts = np.minimum(starts, samples - NFFT)
    window = np.hanning(NFFT).astype(np.float32)
    scale = np.float32(1 / dsp.FULL_SCALE / window.sum())
    image = np.zeros((rows, COLS), np.float32)
    level = np.zeros(rows)
    for at, part, iq in _batches(store.path(key), starts):
        lines = np.arange(at, at + len(part)) // each
        np.add.at(level, lines, np.square(iq).sum(axis=(1, 2)))
        spectrum = np.fft.fftshift(np.fft.fft(iq.reshape(len(part), -1).view(np.complex64) * window * scale, axis=1), axes=1)
        power = np.square(spectrum.real) + np.square(spectrum.imag)
        np.maximum.at(image, lines, power.reshape(len(part), COLS, NFFT // COLS).max(axis=2).astype(np.float32))
    level = 10 * np.log10(level / (each * NFFT) / dsp.FULL_SCALE ** 2 + 1e-20)
    return {
        "id": meta["id"], "from_s": first / rate, "to_s": last / rate, "duration_s": samples / rate, "rate_hz": rate,
        "rows": rows, "cols": COLS, "image": dsp.quantize_db(10 * np.log10(image + 1e-20)),
        "level_dbfs": [round(float(v), 2) for v in level], "coverage": min(1.0, rows * each * NFFT / (last - first)),
        "segments": [{"t": s["offset"] / rate, "duration_s": s["samples"] / rate, "centre_mhz": s["centre_mhz"], "gain_db": s["gain_db"]}
                     for s in meta["segments"] if s["offset"] < last and s["offset"] + s["samples"] > first][:500],
    }


def frame(store: RecordingStore, key: str, time_s: float, span_ms: float) -> dict:
    """從 time_s 起 span_ms 的時頻圖、平均頻譜與強度；不跨過換頻或掉樣本的地方。

    Raises:
        ValueError: 沒有這一筆，或這一段太短。
    """
    meta = store.get(key)
    rate = meta["rate_hz"]
    at = max(0, min(int(_finite(time_s, 0.0) * rate), meta["samples"] - 1))
    segment = _segment(meta, [s["offset"] for s in meta["segments"]], at)
    wanted = int(min(max(_finite(span_ms, 5.0), 0.1), MAX_FRAME_MS) / 1000 * rate)
    count = min(max(wanted, NFFT), segment["samples"])
    if count < NFFT:
        raise ValueError("這一段錄製太短，無法顯示")
    at = min(at, segment["offset"] + segment["samples"] - count)
    data = np.memmap(store.path(key), np.int16, "r").reshape(-1, 2)
    raw = np.array(data[at:at + count])
    return {**dsp.spectrogram(raw.reshape(-1), nfft=NFFT, max_cols=COLS), "time_s": at / rate, "span_s": count / rate, "rate_hz": rate,
            "centre_mhz": segment["centre_mhz"], "gain_db": segment["gain_db"], "clock": segment["t"] + (at - segment["offset"]) / rate}
