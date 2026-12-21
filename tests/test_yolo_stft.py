"""FPGA 時頻圖來源（以替身代替板子與 libbladeRF）。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from tests.test_yolo_pipeline import make_engine, wait_processed
from bladerf_monitor.yolo import config as cfg
from bladerf_monitor.yolo.sources import bladerf_source, bladerf_stft_source as fpga
from bladerf_monitor.yolo.sources.base import SourceError

DB_OFFSET = 144.0
RETUNE_DELAY = 61_440        # 換頻呼叫後 1 ms 才生效


def make_frame(number: int, freq_hz: int, clipped: int = 0) -> np.ndarray:
    """一個 frame 的 214 個字；單音的位置由頻點決定，用來看出混進別的頻點的資料。"""
    bins = np.full(416, 20480, np.uint16)
    bins[tone_bin(freq_hz)] = 40960
    stamp = number * 268
    head = np.array([0x00015354 | (0x02000000 if clipped else 0), number & 0xFFFFFFFF, stamp & 0xFFFFFFFF, stamp >> 32,
                     clipped | 208 << 16], np.uint32)
    words = np.concatenate((head, bins.view(np.uint32)))
    return np.append(words, np.bitwise_xor.reduce(words))


def tone_bin(freq_hz: int) -> int:
    return 100 if freq_hz == 2425_000_000 else 300


class Board:
    """libbladeRF 的替身：連續送出 frame，每次讀取最多 2044 個字。``drop`` 內的 frame 會遺失，``cut`` 內的只送一半。"""

    def __init__(self, supported=True):
        self.supported, self.log, self.fail_reads = supported, [], False
        self.number, self.pending = 0, np.empty(0, np.uint32)
        self.freq, self.next_freq, self.switch_at = 0, 0, 0
        self.drop, self.cut = set(), set()
        board = self

        class Channel:
            channel = 0

            def __setattr__(self, name, value):
                board.log.append((name, value))
                if name == "frequency":
                    board.tune(value, 0)

        class Device:
            board_name, fpga_version, fw_version, fpga_size, device_speed = "bladerf2", "0.16.0", "2.6.0", "A4", "Super"
            dev = [None]

            def __init__(self, devinfo=None):
                board.log.append("open")

            def Channel(self, ch):  # noqa: N802
                return Channel()

            def set_rx_mux(self, mux):
                board.log.append(("mux", mux))

            def sync_config(self, **kw):
                board.log.append("sync_config")

            def sync_rx(self, buffer, count, timeout_ms, meta):
                if board.fail_reads:
                    raise RuntimeError("Operation timed out")
                while not board.pending.size:
                    board.produce()
                n = min(count, 2044, board.pending.size)
                buffer[:n], board.pending = board.pending[:n], board.pending[n:]
                meta.actual_count = n

            def close(self):
                board.log.append("close")

        class Receiver:
            def __init__(self, *, device):
                board.log.append("attach")

            def close(self):
                board.log.append("detach")

            def capture_stft(self, centre_hz, frames=None):
                return SimpleNamespace(db_offset=DB_OFFSET)

        lib = SimpleNamespace(
            bladerf_set_frequency=lambda dev, ch, hz: board.tune(hz, 0),
            bladerf_get_quick_tune=lambda dev, ch, qt: 0,
            bladerf_schedule_retune=lambda dev, ch, when, hz, qt: board.tune(hz, RETUNE_DELAY),
            bladerf_get_timestamp=lambda dev, direction, out: out.__setitem__(0, board.number * 268) or 0,
            bladerf_get_rfic_temperature=lambda dev, out: -1)
        ffi = SimpleNamespace(new=lambda kind: SimpleNamespace() if "metadata" in kind else [0],
                              sizeof=lambda kind: 0, memmove=lambda *a: None)
        info = SimpleNamespace(serial=b"abc123", usb_bus=1, usb_addr=2)

        def check_error(code):
            if code:
                raise RuntimeError(code)

        self.bladerf = SimpleNamespace(
            BladeRF=Device, get_device_list=lambda: [info], version=lambda: "2.6.1", libbladeRF=lib, ffi=ffi,
            CHANNEL_RX=lambda i: i, GainMode=SimpleNamespace(Manual=0), ChannelLayout=SimpleNamespace(RX_X1=0),
            Format=SimpleNamespace(SC16_Q11_META=1), _check_error=check_error)
        self.iwave = SimpleNamespace(
            Receiver=Receiver, check_fpga=lambda dev: SimpleNamespace(supported=self.supported, version=(0, 16, 0)))

    def tune(self, hz, delay):
        self.next_freq, self.switch_at = hz, self.number * 268 + delay
        return 0

    def produce(self):
        words = []
        for _ in range(20):
            if self.number * 268 >= self.switch_at:
                self.freq = self.next_freq
            if self.number not in self.drop:
                frame = make_frame(self.number, self.freq, clipped=536 if self.number % 100 == 0 else 0)
                words.append(frame[:107] if self.number in self.cut else frame)
            self.number += 1
        self.pending = np.concatenate(words)

    def patch(self):
        return mock.patch.multiple(fpga, _iwave_module=lambda: self.iwave), \
            mock.patch.object(bladerf_source, "_bladerf_module", lambda: self.bladerf)


def rf_settings(**rf):
    settings = cfg.defaults()
    settings["source"]["type"] = "bladerf_stft"
    settings["rf"].update({"frequencies_mhz": [2425.0, 5800.0], **rf})
    return settings


class ConversionTest(unittest.TestCase):
    def test_codes_to_db(self):
        db = fpga.codes_to_db(np.array([[0, 1024, 10240]], np.uint16), 100.0)
        np.testing.assert_allclose(db, [[-100.0, -96.9897, -69.8970]], atol=1e-4)
        self.assertEqual(db.dtype, np.float32)

    def test_312_bins_lie_on_the_160_khz_grid(self):
        mhz_in = (np.arange(416) - 208) * 0.12
        mhz_out = (np.arange(312) - 156) * 0.16
        # Catmull-Rom 對二次函數沒有誤差；最後一個 bin 的右邊沒有資料，不比
        out = fpga.to_main_system_bins((mhz_in ** 2 + 3 * mhz_in)[None].astype(np.float32))
        self.assertEqual(out.shape, (1, 312))
        np.testing.assert_allclose(out[0, :-1], (mhz_out ** 2 + 3 * mhz_out)[:-1], atol=1e-3)

    def test_geometry(self):
        main, native = fpga.stft_geometry(312), fpga.stft_geometry(416)
        self.assertEqual((main["shape"], native["shape"]), ([3514, 312], [3514, 416]))
        self.assertEqual((main["hop"], native["hop"]), (268, 268))
        self.assertEqual((main["freq_res_hz"], native["freq_res_hz"]), (160e3, 120e3))
        for g in (main, native):
            self.assertAlmostEqual(g["kept_bandwidth_hz"], 49.92e6)
            self.assertEqual(g["discarded_tail_samples"], 0)


class FrameReaderTest(unittest.TestCase):
    def reader(self, words, piece=300):
        """每次只給 ``piece`` 個字，frame 會跨過讀取的邊界。"""
        chunks = [words[i:i + piece] for i in range(0, len(words), piece)]

        def read_words(buffer):
            n = min(len(buffer), len(chunks[0]))
            buffer[:n] = chunks[0][:n]
            chunks[0] = chunks[0][n:]
            if not len(chunks[0]):
                chunks.pop(0)
            return n

        return fpga.FrameReader(read_words)

    def numbers(self, reader, count, times):
        return [reader.read(count)[:, 1].tolist() for _ in range(times)]

    def test_consecutive_frames(self):
        words = np.concatenate([make_frame(n, 1) for n in range(8)])
        self.assertEqual(self.numbers(self.reader(words), 4, 2), [[0, 1, 2, 3], [4, 5, 6, 7]])

    def test_starts_in_the_middle_of_a_frame(self):
        words = np.concatenate([make_frame(0, 1)[50:]] + [make_frame(n, 1) for n in range(1, 8)])
        got = sum(self.numbers(self.reader(words), 3, 3), [])
        self.assertEqual(got, [1, 2, 3, 4, 5, 6])

    def test_gap_cut_and_corrupted_frames_end_the_run(self):
        bad = make_frame(6, 1)
        bad[100] ^= 1
        words = np.concatenate([make_frame(0, 1), make_frame(1, 1), make_frame(3, 1), make_frame(4, 1)[:90],
                                make_frame(5, 1), bad] + [make_frame(n, 1) for n in range(7, 30)])
        runs = [r for r in self.numbers(self.reader(words), 3, 7) if r]
        self.assertEqual(runs[:3], [[0, 1], [3], [5]])
        self.assertEqual(sum(runs[3:], [])[:3], [7, 8, 9])

    def test_number_wraps(self):
        words = np.concatenate([make_frame(n, 1) for n in (2 ** 32 - 1, 2 ** 32)])
        self.assertEqual(self.numbers(self.reader(words), 2, 1), [[2 ** 32 - 1, 0]])


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.board = Board()
        for p in self.board.patch():
            p.start()
        self.addCleanup(mock.patch.stopall)

    def open(self, **rf):
        source = fpga.BladeRFStftSource(rf_settings(stft_bins=416, **rf))
        source.open()
        return source

    def test_every_frame_belongs_to_the_new_frequency(self):
        source = self.open()
        for expected in (2425e6, 5800e6, 2425e6, 5800e6):
            frame = source.read()
            self.assertEqual(frame.center_freq_hz, expected)
            self.assertEqual(frame.spectrogram_db.shape, (3514, 416))
            self.assertEqual(set(frame.spectrogram_db.argmax(axis=1).tolist()), {tone_bin(int(expected))})
            self.assertAlmostEqual(frame.info["clip_ratio"], 0.01, places=3)
        self.assertEqual(source.describe()["counts"]["lost"], 0)

    def test_stream_stays_open(self):
        source = self.open(gain_db=-5)
        for _ in range(3):
            source.read()
        source.close()
        for once in ("sync_config", ("enable", True), ("bandwidth", 50_000_000), ("sample_rate", 61_440_000), ("gain", -5)):
            self.assertEqual(self.board.log.count(once), 1, once)
        self.assertEqual(self.board.log[-3:], [("mux", 0), ("enable", False), "close"])

    def test_312_bins_and_live_change(self):
        source = self.open()
        source.update_rf(rf_settings(stft_bins=312)["rf"])
        frame = source.read()
        self.assertEqual(frame.spectrogram_db.shape, (3514, 312))
        self.assertEqual(int(frame.spectrogram_db[0].argmax()), 75)     # 第 100 個 bin × 120 ÷ 160

    def test_lost_frames_restart_the_capture(self):
        for broken in ("drop", "cut"):
            source = self.open()
            getattr(self.board, broken).add(self.board.number + 4000)      # settle 之後、擷取途中
            frame = source.read()
            self.assertEqual(source.describe()["counts"]["lost"], 1, broken)
            self.assertEqual(set(frame.spectrogram_db.argmax(axis=1).tolist()), {100})
            source.close()

    def test_constant_loss_is_an_error(self):
        source = self.open()
        self.board.drop = range(0, 10 ** 9, 1000)
        with mock.patch.object(fpga, "RECEIVE_TIMEOUT_S", 0.2), self.assertRaisesRegex(SourceError, "遺失"):
            source.read()

    def test_reopen_after_device_error_configures_again(self):
        source = self.open()
        self.board.fail_reads = True
        with self.assertRaisesRegex(SourceError, "timed out"):
            source.read()
        self.board.fail_reads = False
        source.close()
        self.board.log.clear()
        source.open()
        source.read()
        for name in ("sample_rate", "bandwidth", "gain", "enable"):
            self.assertEqual(sum(isinstance(x, tuple) and x[0] == name for x in self.board.log), 1, name)

    def test_other_image_is_refused_and_released(self):
        self.board.supported = False
        with self.assertRaisesRegex(SourceError, "iwave_rx_stft-v1.0.3"):
            fpga.BladeRFStftSource(rf_settings()).open()
        self.assertEqual(self.board.log, ["open", "close"])

    def test_pipeline_uses_fpga_spectrogram(self):
        with tempfile.TemporaryDirectory() as d:
            engine = make_engine(Path(d), source={"type": "bladerf_stft"}, rf={"frequencies_mhz": [2425.0]})
            try:
                engine.start()
                st = wait_processed(engine, 3)
                stages = st["stats"]["stages"]
                self.assertIn("rf.stft", stages)
                self.assertNotIn("stft.total", stages)
                self.assertEqual(st["stft_engine"], "FPGA")
                self.assertEqual(st["geometry"]["shape"], [3514, 312])
                engine.apply_settings({"rf": {"stft_bins": "416"}})     # 網頁的下拉選單送字串
                st = wait_processed(engine, st["throughput"]["processed"] + 4)
                self.assertEqual(st["latest"]["spectrogram_shape"], [3514, 416])
                self.assertEqual(st["geometry"]["shape"], [3514, 416])
                saved = engine.save_snapshot()
                self.assertEqual(np.load(Path(d) / "spectrogram" / saved["file"]).shape, (3514, 416))
            finally:
                engine.shutdown()


class LibraryTest(unittest.TestCase):
    def test_library_without_stft_is_explained(self):
        module = SimpleNamespace(Receiver=type("Receiver", (), {}))
        with mock.patch.dict("sys.modules", {"bladerf": SimpleNamespace(iwave_rx=module), "bladerf.iwave_rx": module}):
            with self.assertRaisesRegex(SourceError, "--lib"):
                fpga._iwave_module()


class ConfigTest(unittest.TestCase):
    def test_limits(self):
        current = rf_settings()
        with self.assertRaises(cfg.SettingsError):
            cfg.merge_settings(current, {"rf": {"stft_bins": 384}})


if __name__ == "__main__":
    unittest.main()
