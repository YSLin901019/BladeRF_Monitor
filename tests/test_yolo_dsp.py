"""STFT 與窗函數：預設值必須與 ismartwave 的 SpectrogramConverter 輸出一致。"""

import sys
import unittest
from pathlib import Path

import numpy as np

from bladerf_monitor.yolo import rf_profile as rp
from bladerf_monitor.yolo.dsp import stft
from bladerf_monitor.yolo.dsp.windows import WINDOW_NAMES, make_window, window_metrics

ISMARTWAVE = Path(__file__).resolve().parents[2] / "ismartwave"
N = rp.calc_num_samples(rp.SAMPLE_RATE_HZ, rp.CAPTURE_DURATION_S)


def tone_iq(freq_hz=10e6, seed=0):
    rng = np.random.default_rng(seed)
    t = np.arange(N) / rp.SAMPLE_RATE_HZ
    iq = 0.5 * np.exp(2j * np.pi * freq_hz * t)
    iq += 0.01 * (rng.standard_normal(N) + 1j * rng.standard_normal(N))
    return iq.astype(np.complex64)


class GeometryTest(unittest.TestCase):
    def test_default_geometry_matches_ismartwave_doc(self):
        g = stft.geometry(stft.StftParams(), N, rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
        self.assertEqual(N, 942080)
        self.assertEqual(g["hop"], 268)
        self.assertEqual(g["shape"], [3514, 312])
        self.assertEqual((g["crop_start"], g["crop_stop"]), (36, 348))
        self.assertAlmostEqual(g["freq_res_hz"], 160e3)
        self.assertEqual(g["discarded_tail_samples"], 212)


class ConverterTest(unittest.TestCase):
    def test_shape_and_tone_column(self):
        conv = stft.SpectrogramConverter(stft.StftParams(engine="numpy"))
        spec, timings = conv.convert(tone_iq(), rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
        self.assertEqual(spec.shape, (3514, 312))
        self.assertEqual(spec.dtype, np.float32)
        self.assertEqual(int(np.argmax(spec.mean(axis=0))), 218)  # 10 MHz → 9.92 MHz 欄
        self.assertEqual(set(timings), set(stft.STAGES))

    @unittest.skipIf(stft.torch is None, "沒有 torch")
    def test_torch_equals_numpy(self):
        iq = tone_iq()
        for window in ("kaiser", "hann", "blackmanharris"):
            p = stft.StftParams(fft_size=512, overlap=0.5, window=window)
            a, _ = stft.SpectrogramConverter(p).convert(iq, rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
            b, _ = stft.SpectrogramConverter(
                stft.StftParams(512, 0.5, window, engine="numpy")).convert(iq, rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
            self.assertEqual(a.shape, b.shape)
            diff = np.abs(a - b)
            # float32 累加順序不同：深旁瓣處可差到 ~0.1 dB，整體平均應極小
            self.assertLess(float(diff.mean()), 0.005)
            self.assertLess(float(diff.max()), 0.2)

    def test_short_input_returns_time_by_freq(self):
        conv = stft.SpectrogramConverter(stft.StftParams(engine="numpy"))
        spec, _ = conv.convert(np.zeros(100, np.complex64), rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
        self.assertEqual(spec.shape, (0, 312))

    @unittest.skipIf(stft.torch is None or not ISMARTWAVE.is_dir(), "需要 torch 與 ismartwave repo")
    def test_matches_ismartwave_converter(self):
        sys.path.insert(0, str(ISMARTWAVE))
        try:
            from packages.data_handler.recognize.spectrogram_converter import SpectrogramConverter as Ref
        except Exception as exc:  # 依環境
            self.skipTest(f"無法載入 ismartwave converter：{exc}")
        finally:
            sys.path.remove(str(ISMARTWAVE))
        iq = tone_iq(seed=3)
        ref = Ref().convert(rp.BANDWIDTH_HZ, rp.SAMPLE_RATE_HZ, rp.CAPTURE_DURATION_S, iq.copy()).numpy().copy()
        ours, _ = stft.SpectrogramConverter(stft.StftParams()).convert(iq, rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)
        self.assertEqual(ours.shape, ref.shape)
        self.assertLess(float(np.max(np.abs(ours - ref))), 1e-3)


class WindowTest(unittest.TestCase):
    def test_against_scipy(self):
        try:
            from scipy.signal import get_window
        except Exception:
            self.skipTest("沒有 scipy")
        names = {"kaiser": ("kaiser", 5.0), "hann": "hann", "hamming": "hamming", "blackman": "blackman",
                 "blackmanharris": "blackmanharris", "nuttall": "nuttall", "flattop": "flattop",
                 "rectangular": "boxcar"}
        for name in WINDOW_NAMES:
            np.testing.assert_allclose(make_window(name, 384, 5.0), get_window(names[name], 384),
                                       atol=1e-9, err_msg=name)

    def test_kaiser_metrics(self):
        m = window_metrics(make_window("kaiser", 384, 5.0))
        self.assertAlmostEqual(m["enbw_bins"], 1.36, places=2)
        self.assertAlmostEqual(m["highest_sidelobe_db"], -36.7, delta=0.5)


if __name__ == "__main__":
    unittest.main()
