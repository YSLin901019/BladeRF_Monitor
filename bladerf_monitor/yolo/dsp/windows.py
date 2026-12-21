"""STFT 窗函數（periodic 版本，與 scipy.signal.get_window 預設 fftbins=True 相同），只用 numpy。"""

from __future__ import annotations

import numpy as np

# 廣義餘弦窗係數：w[n] = Σ (-1)^k a_k cos(2πkn/N)
_COSINE_SUM = {
    "hann": (0.5, 0.5),
    "hamming": (0.54, 0.46),
    "blackman": (0.42, 0.50, 0.08),
    "blackmanharris": (0.35875, 0.48829, 0.14128, 0.01168),
    "nuttall": (0.3635819, 0.4891775, 0.1365995, 0.0106411),
    "flattop": (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368),
}

WINDOW_NAMES = ("kaiser", "hann", "hamming", "blackman", "blackmanharris",
                "nuttall", "flattop", "rectangular")

WINDOW_LABELS = {
    "kaiser": "Kaiser（主系統預設，β=5）",
    "hann": "Hann",
    "hamming": "Hamming",
    "blackman": "Blackman",
    "blackmanharris": "Blackman-Harris (4-term)",
    "nuttall": "Nuttall",
    "flattop": "Flat top",
    "rectangular": "Rectangular（不加窗）",
}


def make_window(name: str, size: int, kaiser_beta: float = 5.0) -> np.ndarray:
    """產生 periodic 窗（float64）。"""
    if size < 1:
        raise ValueError("窗長度必須 >= 1")
    if name == "kaiser":
        return np.kaiser(size + 1, float(kaiser_beta))[:-1]
    if name == "rectangular":
        return np.ones(size)
    coeffs = _COSINE_SUM.get(name)
    if coeffs is None:
        raise ValueError(f"未知的窗函數：{name}")
    n = np.arange(size)
    w = np.zeros(size)
    for k, a in enumerate(coeffs):
        w += ((-1) ** k) * a * np.cos(2.0 * np.pi * k * n / size)
    return w


def window_metrics(window: np.ndarray) -> dict:
    """窗的頻域特性：ENBW、相干增益、最高旁瓣、3 dB 主瓣寬（單位：bin）。"""
    n = len(window)
    s1 = float(window.sum())
    s2 = float(np.square(window).sum())
    enbw = n * s2 / (s1 * s1) if s1 else float("nan")
    coherent_gain = s1 / n

    pad = 64
    spec = np.abs(np.fft.rfft(window, n * pad))
    spec_db = 20 * np.log10(np.maximum(spec / spec[0], 1e-12))
    # 主瓣邊界：第一個局部最小值
    diff = np.diff(spec_db)
    rising = np.where(diff > 0)[0]
    first_null = int(rising[0]) if rising.size else len(spec_db) - 1
    sidelobe = float(spec_db[first_null:].max()) if first_null < len(spec_db) - 1 else float("-inf")
    below = np.where(spec_db < -3.0103)[0]
    half_bw = (below[0] / pad) if below.size else float("nan")
    return {
        "enbw_bins": enbw,
        "coherent_gain": coherent_gain,
        "scalloping_db": float(-20 * np.log10(
            abs(np.sum(window * np.exp(-1j * np.pi * np.arange(n) / n))) / s1)) if s1 else float("nan"),
        "highest_sidelobe_db": sidelobe,
        "mainlobe_3db_bins": 2 * half_bw,
    }
