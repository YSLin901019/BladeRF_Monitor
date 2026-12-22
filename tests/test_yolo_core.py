"""設定驗證、RF 參數、YOLO 解碼、檔案來源安全性。"""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from bladerf_monitor.yolo import config as cfg
from bladerf_monitor.yolo import rf_profile as rp
from bladerf_monitor.yolo.model import yolo_decode
from bladerf_monitor.yolo.sources.base import SourceError
from bladerf_monitor.yolo.sources.file_source import resolve_in

# 一個實際 HEF 的輸出
HEF_OUTPUTS = {
    "best_0427/conv51": (160, 16, 64), "best_0427/conv54": (160, 16, 8),
    "best_0427/conv62": (80, 8, 64), "best_0427/conv65": (80, 8, 8),
    "best_0427/conv77": (40, 4, 64), "best_0427/conv80": (40, 4, 8),
}
CLASSES = cfg.DEFAULT_SETTINGS["model"]["class_names"]


class RfProfileTest(unittest.TestCase):
    def test_samples_and_drain(self):
        self.assertEqual(rp.calc_num_samples(61.44e6, 15.36e-3), 942080)
        # 16×8192 backlog + 3 ms × 61.44 MS/s，向上對齊 8192
        self.assertEqual(rp.calc_drain_num_samples(61.44e6, 3.0), 319488)
        self.assertEqual(rp.calc_drain_num_samples(61.44e6, 10.0), 745472)

    def test_preload_modes(self):
        grid = rp.build_preload_frequencies_hz("grid", rp.YOLO_PATROL_FREQUENCIES_MHZ)
        self.assertEqual(len(grid), 119 + 3)  # 5750/5800/5850 不在 x25/x75 格點上
        self.assertEqual(rp.build_preload_frequencies_hz("list", [2425, 2425, 5800]), [2425_000_000, 5800_000_000])
        self.assertEqual(rp.build_preload_frequencies_hz("off", [2425]), [])


class ConfigTest(unittest.TestCase):
    def test_merge_and_restart(self):
        cur = cfg.defaults()
        new, changed = cfg.merge_settings(cur, {"spectrogram": {"fft_size": 512}, "source": {"type": "synthetic"}})
        self.assertEqual(new["spectrogram"]["fft_size"], 512)
        self.assertEqual(cur["spectrogram"]["fft_size"], 384)
        self.assertTrue(cfg.needs_restart(changed))
        _, changed = cfg.merge_settings(cur, {"spectrogram": {"overlap": 0.5}})
        self.assertFalse(cfg.needs_restart(changed))

    def test_rejects_bad_values(self):
        cur = cfg.defaults()
        bad = [
            {"spectrogram": {"fft_size": "x"}},
            {"spectrogram": {"overlap": 0.99}},
            {"spectrogram": {"window": "rainbow"}},
            {"rf": {"frequencies_mhz": []}},
            {"rf": {"frequencies_mhz": [9000]}},
            {"rf": {"gain_db": 61}},
            {"runtime": {"proc_cpus": "1;rm"}},
            {"source": {"serial": "../x"}},
            {"nope": {}},
            {"model": {"bogus": 1}},
        ]
        for patch in bad:
            with self.assertRaises(cfg.SettingsError, msg=patch):
                cfg.merge_settings(cur, patch)
        with self.assertRaises(cfg.SettingsError):
            cfg.merge_settings(cur, {"model": {"path": "/etc/passwd"}}, allowed_models={"/share/a.hef"})
        with self.assertRaises(cfg.SettingsError):
            cfg.merge_settings(cur, {"source": {"file": "../../etc/passwd"}}, allowed_files={"a.cf32"})

    def test_cpu_list(self):
        self.assertEqual(cfg.parse_cpu_list("0,2-3"), {0, 2, 3})
        self.assertIsNone(cfg.parse_cpu_list(""))

    def test_load_ignores_bad_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text('{"spectrogram": {"fft_size": -5, "window": "hann"}, "junk": 1}')
            s = cfg.load_settings(p)
            self.assertEqual(s["spectrogram"]["fft_size"], 384)
            self.assertEqual(s["spectrogram"]["window"], "hann")


class DecodeTest(unittest.TestCase):
    def test_pair_heads_by_shape(self):
        pairs = yolo_decode.pair_heads(HEF_OUTPUTS, 1280)
        self.assertEqual(pairs, [("best_0427/conv51", "best_0427/conv54", 8),
                                 ("best_0427/conv62", "best_0427/conv65", 16),
                                 ("best_0427/conv77", "best_0427/conv80", 32)])

    def _outputs(self, cells):
        out = {n: np.full(s, -10.0, np.float32) for n, s in HEF_OUTPUTS.items()}
        for (y, x, cls, logit) in cells:
            out["best_0427/conv54"][y, x, cls] = logit
            # DFL：每邊距離集中在 bin 2 → 2 個 stride
            box = out["best_0427/conv51"][y, x].reshape(4, 16)
            box[:] = -10
            box[:, 2] = 10
        return out

    def test_decode_box_and_known_priority(self):
        pairs = yolo_decode.pair_heads(HEF_OUTPUTS, 1280)
        unknown = CLASSES.index("Unknown")
        outputs = self._outputs([(50, 8, 0, 4.0), (50, 8, unknown, 3.0)])
        # 同一格同時有 DJI 與 Unknown：argmax 取 DJI
        dets = yolo_decode.postprocess(outputs, pairs, CLASSES, 0.25, 0.7, 0.35)
        self.assertEqual(len(dets), 1)
        d = dets[0]
        self.assertEqual(d.class_name, "DJI")
        np.testing.assert_allclose(d.bbox, [(8.5 - 2) * 8, (50.5 - 2) * 8, (8.5 + 2) * 8, (50.5 + 2) * 8], atol=1e-3)

    def test_unknown_suppressed_by_known(self):
        boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [100, 100, 110, 110]], np.float32)
        scores = np.array([0.9, 0.95, 0.5], np.float32)
        classes = np.array([0, 5, 5])
        keep = yolo_decode.select(boxes, scores, classes, 0.7, 5, 0.35)
        self.assertEqual(sorted(keep.tolist()), [0, 2])

    def test_below_threshold_returns_empty(self):
        pairs = yolo_decode.pair_heads(HEF_OUTPUTS, 1280)
        self.assertEqual(yolo_decode.postprocess(self._outputs([]), pairs, CLASSES, 0.25, 0.7, 0.35), [])


class FileSafetyTest(unittest.TestCase):
    def test_resolve_in_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "ok.cf32").write_bytes(b"\0" * 8)
            self.assertEqual(resolve_in(root, "ok.cf32").name, "ok.cf32")
            (root / "link.cf32").symlink_to("/etc/hostname")
            for name in ("../etc/passwd", "/etc/passwd", ".hidden", "link.cf32", "missing.cf32", ""):
                with self.assertRaises(SourceError, msg=name):
                    resolve_in(root, name)



class StandaloneTest(unittest.TestCase):
    """Monitor 是獨立的工具：不讀、不提到其他專案的主程式。"""

    def test_no_reference_to_another_application(self):
        root = Path(__file__).resolve().parents[1]
        files = [p for folder in ("bladerf_monitor", "docs", "tools") for p in (root / folder).rglob("*")
                 if p.suffix in (".py", ".js", ".html", ".md", ".sh")] + [root / n for n in ("README.md", "run.sh", "requirements.txt")]
        self.assertGreater(len(files), 50)
        word = re.compile("主" + "系統|" + "ismart" + "wave", re.I)
        self.assertEqual([str(p.relative_to(root)) for p in files if word.search(p.read_text(encoding="utf-8"))], [])

    def test_model_key_comes_from_the_environment(self):
        from bladerf_monitor.yolo.model import crypto
        from bladerf_monitor.yolo.model.base import ModelError
        key = "A" * 43 + "="
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "key.env"
            for text in (key, f"# 說明\nANY_NAME='{key}'\n", f"export K={key}"):
                path.write_text(text, encoding="utf-8")
                with mock.patch.dict(os.environ, {crypto.ENV_KEY_FILE: str(path)}):
                    self.assertEqual(crypto.load_key()[0], key.encode())
        with mock.patch.dict(os.environ, clear=True), self.assertRaisesRegex(ModelError, crypto.ENV_KEY):
            crypto.load_key()


if __name__ == "__main__":
    unittest.main()
