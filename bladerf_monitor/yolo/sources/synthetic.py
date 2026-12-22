"""模擬 IQ 來源：沒有 bladeRF（或被其他程式使用中）時測試整條管線。

訊號內容：複數高斯雜訊 + 類似無人機的寬頻週期突發（OFDM 影像鏈路）+ 窄頻跳頻遙控突發。
啟動時一次產生數張放在記憶體輪播，read 不再花時間合成；``realtime`` 開啟時依擷取時長節流。
"""

from __future__ import annotations

import time

import numpy as np

from .. import rf_profile as rp
from ..frames import KIND_IQ, Frame
from .base import FrameSource

BANK_SIZE = 6


def _band_limited_burst(rng: np.random.Generator, length: int, bw_frac: float) -> np.ndarray:
    """長度 length、相對頻寬 bw_frac（佔取樣率比例）的低通複數雜訊。"""
    spec = rng.standard_normal(length) + 1j * rng.standard_normal(length)
    freqs = np.fft.fftfreq(length)
    spec[np.abs(freqs) > bw_frac / 2] = 0
    sig = np.fft.ifft(spec)
    rms = np.sqrt(np.mean(np.abs(sig) ** 2)) or 1.0
    return sig / rms


def synthesize(num_samples: int, fs: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise_dbfs = -45.0
    sig = (rng.standard_normal(num_samples) + 1j * rng.standard_normal(num_samples))
    sig *= 10 ** (noise_dbfs / 20) / np.sqrt(2)
    t_all = np.arange(num_samples) / fs

    # 寬頻影像鏈路：10/20 MHz、每 ~2 ms 一個 ~1 ms 突發
    bw = rng.choice([10e6, 20e6])
    f0 = rng.uniform(-20e6 + bw / 2, 20e6 - bw / 2)
    period = int(fs * rng.uniform(1.6e-3, 2.4e-3))
    burst_len = int(fs * rng.uniform(0.6e-3, 1.1e-3))
    amp = 10 ** (rng.uniform(-25, -12) / 20)
    start = int(rng.integers(0, period))
    while start + burst_len < num_samples:
        burst = _band_limited_burst(rng, burst_len, bw / fs) * amp
        sl = slice(start, start + burst_len)
        sig[sl] += burst * np.exp(2j * np.pi * f0 * t_all[sl])
        start += period

    # 跳頻遙控：~1.5 MHz 寬、~0.4 ms、每次換頻
    hop_len = int(fs * 0.4e-3)
    amp = 10 ** (rng.uniform(-30, -18) / 20)
    start = int(rng.integers(0, hop_len * 4))
    while start + hop_len < num_samples:
        fh = rng.uniform(-23e6, 23e6)
        burst = _band_limited_burst(rng, hop_len, 1.5e6 / fs) * amp
        sl = slice(start, start + hop_len)
        sig[sl] += burst * np.exp(2j * np.pi * fh * t_all[sl])
        start += hop_len + int(fs * rng.uniform(0.8e-3, 2.5e-3))

    return np.clip(sig.real, -1, 1).astype(np.float32) + 1j * np.clip(sig.imag, -1, 1).astype(np.float32)


class SyntheticSource(FrameSource):
    name = "synthetic"
    label = "模擬 IQ（雜訊 + 突發訊號）"
    provides = KIND_IQ

    def __init__(self, settings: dict):
        super().__init__(settings)
        rf = settings["rf"]
        self._freqs = list(rf["frequencies_mhz"])
        self._hop = bool(rf["hop"])
        self._gain = int(rf["gain_db"])
        self._profile = rp.RxProfile.from_settings(rf)
        self._idx = 0
        self._realtime = bool(settings["source"]["realtime"])
        self._num_samples = self._profile.num_samples
        self._period = self._num_samples / self._profile.sample_rate_hz
        self._bank: list[np.ndarray] = []
        self._next_due = 0.0

    def open(self) -> None:
        self._bank = [
            synthesize(self._num_samples, self._profile.sample_rate_hz, seed).astype(np.complex64)
            for seed in range(BANK_SIZE)
        ]
        self._next_due = time.perf_counter()

    def close(self) -> None:
        self._bank = []

    def read(self) -> Frame:
        rf = self._take_pending_rf()
        if rf is not None:
            self._freqs = list(rf["frequencies_mhz"])
            self._hop = bool(rf["hop"])
            self._gain = int(rf["gain_db"])
            self._idx %= len(self._freqs)
        perf = time.perf_counter
        t_start = perf()
        timings: dict[str, float] = {}
        if self._realtime:
            # 模擬 sync_rx：至少要等一個擷取時長
            self._next_due = max(self._next_due, t_start) + self._period
            delay = self._next_due - perf()
            if delay > 0:
                time.sleep(delay)
            timings["src.wait"] = perf() - t_start
        seq = self._next_seq()
        fc = self._freqs[self._idx]
        if self._hop:
            self._idx = (self._idx + 1) % len(self._freqs)
        t0 = perf()
        iq = self._bank[seq % len(self._bank)].copy()   # 比照實機：每筆是新的 buffer
        timings["src.copy"] = perf() - t0
        return Frame(seq=seq, source=self.name, center_freq_hz=fc * 1e6,
                     sample_rate_hz=self._profile.sample_rate_hz, bandwidth_hz=self._profile.bandwidth_hz,
                     captured_at=time.time(), capture_started=t_start, iq=iq,
                     gain_db=self._gain, timings=timings)

    def describe(self) -> dict:
        info = super().describe()
        info.update({"bank_size": len(self._bank), "num_samples": self._num_samples,
                     "realtime": self._realtime, "frequencies_mhz": self._freqs})
        return info
