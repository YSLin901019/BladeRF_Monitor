"""IQ → dB 時頻圖，與 ismartwave SpectrogramConverter 相同的演算法，但參數可調、各段分別計時。

流程（ismartwave packages/data_handler/recognize/spectrogram_converter.py）：
  unfold 分幀 (N, hop=int(N·(1−overlap))) → × 窗 → FFT → |X|²/(N·Σw²)
  → fftshift 等效重排並裁到類比頻寬 → 10·log10（下限 1e-20）
輸出 (時間幀數, 頻率 bin) float32，列 = 時間、欄 = 頻率。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np

from .windows import make_window, window_metrics

try:  # torch 為選配；主系統用 torch（PocketFFT），沒有時退回 numpy
    import torch
except Exception:  # pragma: no cover - 依環境而定
    torch = None

STAGES = ("frames", "fft", "power", "crop", "db")


@dataclass(frozen=True)
class StftParams:
    fft_size: int = 384
    overlap: float = 0.3
    window: str = "kaiser"
    kaiser_beta: float = 5.0
    engine: str = "torch"
    torch_threads: int = 1

    @classmethod
    def from_settings(cls, sp: dict) -> "StftParams":
        return cls(int(sp["fft_size"]), float(sp["overlap"]), str(sp["window"]),
                   float(sp["kaiser_beta"]), str(sp["engine"]), int(sp["torch_threads"]))

    @property
    def hop(self) -> int:
        return int(self.fft_size * (1 - self.overlap))


def crop_range(fft_size: int, sample_rate: float, bandwidth: float) -> tuple[int, int]:
    """保留類比頻寬內的 bin（fftshift 後的索引 [start, stop)）。"""
    start = math.ceil(0.5 * (1 - bandwidth / sample_rate) * fft_size)
    start = max(0, min(start, fft_size // 2))
    return start, fft_size - start


def geometry(params: StftParams, num_samples: int, sample_rate: float, bandwidth: float) -> dict:
    """依參數推算時頻圖尺寸與解析度（給前端顯示）。"""
    n = params.fft_size
    hop = params.hop
    start, stop = crop_range(n, sample_rate, bandwidth)
    frames = 0 if num_samples < n else (num_samples - n) // hop + 1
    bins = stop - start
    return {
        "fft_size": n,
        "hop": hop,
        "overlap_set": params.overlap,
        "overlap_actual": (n - hop) / n,
        "frames": frames,
        "freq_bins": bins,
        "shape": [frames, bins],
        "crop_start": start,
        "crop_stop": stop,
        "freq_res_hz": sample_rate / n,
        "time_res_s": hop / sample_rate,
        "window_len_s": n / sample_rate,
        "kept_bandwidth_hz": bins * sample_rate / n,
        "discarded_tail_samples": 0 if frames == 0 else num_samples - ((frames - 1) * hop + n),
        "num_samples": num_samples,
    }


class SpectrogramConverter:
    """可調參數的 STFT。參數變更時重建窗與 buffer；非執行緒安全（只給處理執行緒用）。"""

    def __init__(self, params: StftParams):
        self._params: StftParams | None = None
        self._key = None
        self._buffers: dict[str, object] = {}
        self.window_info: dict = {}
        self.set_params(params)

    @property
    def params(self) -> StftParams:
        return self._params

    @property
    def engine(self) -> str:
        if self._params.engine == "torch" and torch is not None:
            return "torch"
        return "numpy"

    def set_params(self, params: StftParams) -> None:
        if params == self._params:
            return
        if params.engine == "torch" and torch is not None and params.torch_threads > 0:
            torch.set_num_threads(params.torch_threads)
        self._params = params
        self._key = None
        self._buffers.clear()
        win = make_window(params.window, params.fft_size, params.kaiser_beta)
        self._window64 = win
        self._window_np = win.astype(np.float32)
        self._scale = np.float32(1.0 / (params.fft_size * float(np.square(self._window_np, dtype=np.float32).sum())))
        if torch is not None:
            self._window_t = torch.tensor(self._window_np, dtype=torch.float32)
        self.window_info = {"name": params.window, **window_metrics(win)}

    def convert(self, iq: np.ndarray, sample_rate: float, bandwidth: float) -> tuple[np.ndarray, dict]:
        """回傳 (dB 時頻圖 float32 (T, F), 各段耗時秒數)。"""
        start, stop = crop_range(self._params.fft_size, sample_rate, bandwidth)
        if self.engine == "torch":
            return self._convert_torch(iq, start, stop)
        return self._convert_numpy(iq, start, stop)

    # ── torch（與主系統相同）────────────────────────────────────────────
    def _convert_torch(self, iq: np.ndarray, start: int, stop: int):
        p = self._params
        n = p.fft_size
        perf = time.perf_counter
        timings: dict[str, float] = {}
        t0 = perf()
        iq_t = torch.from_numpy(np.ascontiguousarray(iq, dtype=np.complex64))
        if iq_t.numel() < n:
            return np.empty((0, stop - start), dtype=np.float32), {k: 0.0 for k in STAGES}
        frames = iq_t.unfold(0, n, p.hop)
        num_frames = frames.shape[0]
        t1 = perf()
        windowed = self._buffer("windowed", (num_frames, n), torch.complex64)
        torch.mul(frames, self._window_t, out=windowed)
        spec_c = torch.fft.fft(windowed, dim=1)
        t2 = perf()
        power = self._buffer("power", (num_frames, n), torch.float32)
        real, imag = spec_c.real, spec_c.imag
        torch.mul(real, real, out=power)
        power.addcmul_(imag, imag, value=1.0)
        power.mul_(float(self._scale))
        t3 = perf()
        half = n // 2
        neg = power[:, start + half:]
        pos = power[:, :half - start]
        out = self._buffer("crop", (num_frames, neg.shape[1] + pos.shape[1]), torch.float32)
        out[:, :neg.shape[1]].copy_(neg)
        out[:, neg.shape[1]:].copy_(pos)
        t4 = perf()
        out.clamp_min_(1e-20).log10_().mul_(10.0)
        # 與主系統相同：回傳重用中的 buffer（不複製），下一次 convert 前有效
        result = out.numpy()
        t5 = perf()
        timings.update(frames=t1 - t0, fft=t2 - t1, power=t3 - t2, crop=t4 - t3, db=t5 - t4)
        return result, timings

    def _buffer(self, name: str, shape: tuple, dtype):
        buf = self._buffers.get(name)
        if buf is None or tuple(buf.shape) != shape or buf.dtype != dtype:
            buf = torch.empty(shape, dtype=dtype)
            self._buffers[name] = buf
        return buf

    # ── numpy（參考實作／沒有 torch 時使用）──────────────────────────────
    def _convert_numpy(self, iq: np.ndarray, start: int, stop: int):
        p = self._params
        n = p.fft_size
        perf = time.perf_counter
        t0 = perf()
        iq = np.asarray(iq, dtype=np.complex64)
        if iq.size < n:
            return np.empty((0, stop - start), dtype=np.float32), {k: 0.0 for k in STAGES}
        frames = np.lib.stride_tricks.sliding_window_view(iq, n)[::p.hop]
        t1 = perf()
        spec_c = np.fft.fft(frames * self._window_np, axis=1).astype(np.complex64, copy=False)
        t2 = perf()
        power = (spec_c.real * spec_c.real + spec_c.imag * spec_c.imag) * self._scale
        t3 = perf()
        half = n // 2
        out = np.concatenate((power[:, start + half:], power[:, :half - start]), axis=1)
        t4 = perf()
        np.maximum(out, 1e-20, out=out)
        np.log10(out, out=out)
        out *= 10.0
        t5 = perf()
        return out.astype(np.float32, copy=False), {
            "frames": t1 - t0, "fft": t2 - t1, "power": t3 - t2, "crop": t4 - t3, "db": t5 - t4,
        }
