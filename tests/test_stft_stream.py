"""STFT 步驟的接收模式 quick 與 normal：自己開著串流接收（以替身代替板子與 libbladeRF）。"""

import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bladerf_monitor import device as device_module
from bladerf_monitor.chain import validate_chain

HOP = 268
RETUNE_DELAY = 15_360        # 換頻呼叫後 0.25 ms 才生效
SETTLE = 61_440              # 之後 1 ms 內的資料還不能用


class Handle:
    """連續送出 STFT frame 的板子。每格的值記錄當時的頻率 (MHz)，穩定之前是 0。"""

    board_name = "bladerf2"

    def __init__(self):
        self.dev = [None]
        self.log = []
        self.number, self.pending = 0, np.empty(0, np.uint32)
        self.freq, self.ready_at = 0, 0
        self.drop = set()
        self.fail_reads = False
        self.version = 1        # frame 的格式；v1.0.4 起的影像是 2

    def __getattr__(self, name):            # 沒有特別行為的呼叫只記錄
        if name.startswith("_") or name in ("sweep_plan", "sweep_plan_profiles"):   # 時頻圖版沒有 sweep
            raise AttributeError(name)
        return lambda *args, **kwargs: self.log.append((name, *args, *kwargs.values()))

    def is_fpga_configured(self):
        return True

    def names(self):
        return [entry[0] for entry in self.log]

    def tune(self, hz):
        self.freq, self.ready_at = hz, self.number * HOP + RETUNE_DELAY + SETTLE

    def set_frequency(self, ch, hz):
        self.log.append(("set_frequency", ch, hz))
        self.tune(hz)

    def get_quick_tune(self, ch):
        return self.freq

    def schedule_retune(self, ch, when, hz, profile):
        self.log.append(("schedule_retune", ch, hz))
        assert profile == hz
        self.tune(hz)

    def sync_rx(self, buffer, count, timeout_ms=None, meta=None):
        if self.fail_reads:
            raise RuntimeError("Operation timed out")
        if not self.pending.size:
            self.pending = np.concatenate([self.frame() for _ in range(40)])
        n = min(count, 2044, self.pending.size)
        buffer[:n], self.pending = self.pending[:n], self.pending[n:]
        meta.actual_count = n

    def frame(self):
        while self.number in self.drop:
            self.number += 1
        number, self.number = self.number, self.number + 1
        stamp = number * HOP
        value = self.freq // 1_000_000 if stamp >= self.ready_at else 0
        words = np.concatenate((np.array([0x5354 | self.version << 16, number, stamp & 0xFFFFFFFF, stamp >> 32, 3], np.uint32),
                                np.full(416, value, np.uint16).view(np.uint32), np.arange(7, 7 + 2 * (self.version - 1), dtype=np.uint32)))
        return np.append(words, np.bitwise_xor.reduce(words))


class StreamTest(unittest.TestCase):
    def setUp(self):
        handle = self.handle = Handle()
        self.selected = []
        test = self

        class Receiver:
            def __init__(self, *, device):
                handle.log.append(("attach",))

            def capture_stft(self, centre_hz, frames=None, gain_db=None, channel=None, rf_bandwidth_hz=None):
                test.selected.append(channel)
                return SimpleNamespace(db_offset=100.0 + channel)

            def close(self):
                handle.log.append(("detach",))

        def timestamp(dev, direction, out):
            out[0] = handle.number * HOP
            return 0

        lib = SimpleNamespace(BLADERF_RX=0, BLADERF_RX_MUX_BASEBAND=0, bladerf_get_timestamp=timestamp,
                              bladerf_set_rx_mux=lambda dev, mux: handle.log.append(("mux", mux)) or 0)
        fake = SimpleNamespace(
            BladeRF=lambda devinfo: handle, get_device_list=lambda: [SimpleNamespace(serial_str="abc")], libbladeRF=lib,
            ffi=SimpleNamespace(new=lambda kind: SimpleNamespace() if "metadata" in kind else [0]),
            CHANNEL_RX=lambda channel: channel, GainMode=SimpleNamespace(Manual=0), TuningMode=SimpleNamespace(Host=0),
            ChannelLayout=SimpleNamespace(RX_X1="X1", RX_X2="X2"), Format=SimpleNamespace(SC16_Q11="iq", SC16_Q11_META="meta"),
            _check_error=lambda code: None, BladeRFError=RuntimeError)
        rx = SimpleNamespace(Receiver=Receiver, IWaveRxError=type("IWaveRxError", (Exception,), {}), STFT_BINS=416)
        for name, value in (("_bladerf", fake), ("iwave_rx", rx)):
            patcher = mock.patch.object(device_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.dev = device_module.BladeDevice("abc")
        self.stages = []

    def timer(self, name):
        self.stages.append(name)
        return mock.MagicMock()

    def capture(self, mhz, tune="quick", channel=0, frames=1000, gain=40, bandwidth=56):
        return self.dev.capture_stft(mhz * 1_000_000, channel, bandwidth, gain, frames, self.timer, tune)

    def test_frames_are_consecutive_and_from_the_new_frequency(self):
        for tune, call in (("quick", "schedule_retune"), ("normal", "set_frequency")):
            self.dev.release_rx()
            self.capture(2440, tune)
            self.handle.log.clear()
            for mhz in (5800, 2440, 5800):
                got = self.capture(mhz, tune)
                self.assertEqual((got.bins.shape, got.clip_count.shape, got.db_offset), ((1000, 416), (1000,), 100.0))
                self.assertEqual(set(np.unique(got.bins)), {mhz})
                self.assertEqual(set(got.clip_count), {3})
            hops = [name for name in self.handle.names() if name in ("schedule_retune", "set_frequency")]
            self.assertEqual(hops[-1], call)
            self.assertNotIn("attach", self.handle.names())

    def test_image_with_the_newer_frame_format(self):
        """v1.0.4 的影像每個 frame 多兩個 DJI 偵測的字，頻譜不受影響。"""
        self.handle.version = 2
        self.dev._iwave_info = {"caps": 0x50128}
        for tune in ("quick", "normal"):
            got = self.capture(5800, tune)
            self.assertEqual((got.bins.shape, set(np.unique(got.bins)), set(got.clip_count)), ((1000, 416), {5800}, {3}))

    def test_stream_and_settings_are_reused(self):
        for _ in range(3):
            self.capture(2440, bandwidth=20)
        self.stages.clear()
        self.handle.log.clear()
        self.capture(2440, bandwidth=20)
        self.assertEqual(self.handle.log, [])
        self.assertEqual(self.stages, ["設定 RF 參數", "丟棄舊樣本", "STFT 擷取"])
        self.dev.release_rx()
        self.assertEqual(self.handle.log, [("mux", 0), ("enable_module", 0, False)])

    def test_preparation_covers_the_first_cycle(self):
        steps = validate_chain({"steps": [{"type": "stft", "freqs_mhz": [2440, 5800], "tune": "quick", "bandwidth_mhz": 20}]})["steps"]
        self.dev.prepare(steps, self.timer)
        self.handle.log.clear()
        self.stages.clear()
        for mhz in (2440, 5800):
            self.capture(mhz, bandwidth=20, frames=10)
        self.assertNotIn("quick tune 預載", self.stages)
        self.assertNotIn("選擇 STFT 天線", self.stages)
        self.assertFalse({"set_frequency", "set_sample_rate", "set_bandwidth"} & set(self.handle.names()))

    def test_second_antenna(self):
        self.assertEqual(self.capture(2440).db_offset, 100.0)
        self.handle.log.clear()
        got = self.capture(2440, channel=1, gain=30)
        self.assertEqual((self.selected, got.db_offset), ([0, 1], 101.0))
        self.assertIn(("set_gain", 1, 30), self.handle.log)
        self.assertEqual([e[1] for e in self.handle.log if e[0] == "sync_config"], ["X2"])
        self.handle.log.clear()
        self.dev.release_rx()
        self.assertEqual(self.handle.log, [("mux", 0), ("enable_module", 0, False), ("enable_module", 1, False)])

    def test_lost_frames(self):
        self.capture(2440)
        self.handle.drop = {self.handle.number + 600}
        self.assertIsNone(self.capture(2440))
        self.assertIsNotNone(self.capture(2440))        # 下一筆照常

    def test_failure_rebuilds_the_stream(self):
        self.capture(2440)
        self.handle.fail_reads = True
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            self.capture(2440)
        self.handle.fail_reads = False
        self.handle.log.clear()
        self.assertIsNotNone(self.capture(2440))
        self.assertIn("sync_config", self.handle.names())

    def test_switching_between_iq_and_stft_restores_the_mux(self):
        self.capture(2440)
        self.handle.log.clear()
        with mock.patch.object(self.handle, "sync_rx", lambda *args: None, create=True):
            self.dev.capture_iq(0, 2_440_000_000, 61_440_000, 56_000_000, 40, 8192, True, self.timer)
        names = [e for e in self.handle.log if e[0] in ("mux", "sync_config")]
        self.assertEqual((names[0], names[1][2]), (("mux", 0), "iq"))
        self.handle.log.clear()
        self.assertEqual(set(np.unique(self.capture(2440).bins)), {2440})
        self.assertIn(("set_rx_mux", 3), self.handle.log)


class StepTest(unittest.TestCase):
    def test_receive_mode_and_gain_range(self):
        def step(**fields):
            return validate_chain({"steps": [{"type": "stft", "freqs_mhz": [2440], **fields}]})["steps"][0]

        self.assertEqual(step()["tune"], "iwave")        # 之前存的任務串沒有這個欄位
        self.assertTrue(device_module.uses_iwave(step()))
        for tune in ("quick", "normal"):
            self.assertFalse(device_module.uses_iwave(step(tune=tune, gain_db=-15)))
        for bad in ({"tune": "plan"}, {"gain_db": -1}):
            with self.assertRaises(ValueError):
                step(**bad)


if __name__ == "__main__":
    unittest.main()
