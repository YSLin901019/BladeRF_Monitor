"""IQ 發射：選段與換算、串流讀檔、斷料推估，以及不論怎麼結束都會關掉 TX（用假的 bladeRF，不碰硬體）。"""

import http.client
import json
import re
import shutil
import subprocess
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bladerf_monitor import device, transmit
from bladerf_monitor.chain import validate_chain, validate_transmit
from bladerf_monitor.recording import Writer
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from tests.test_lab import Temporary
from tests.test_monitor import FakeDevice

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
RATE = 1_000_000
HOSTED = {"supported": False, "caps": 0, "tx_removed": False, "image_stft": False}


def signal(count, seed=0):
    return np.random.default_rng(seed).integers(-2048, 2048, (count, 2), np.int16)


def save(store, parts, rate=RATE, gaps=False):
    """parts 是 [(中心頻率, 樣本)]；gaps 時相同頻率的每一段之間都掉樣本。"""
    writer = Writer(store, {"name": "test", "note": "", "antenna": 0, "bandwidth_mhz": 0.8, "rate_hz": rate, "derived": None, "device": {}},
                    chunk=max(len(raw) for _, raw in parts))
    at, last = 0, None
    for centre, raw in parts:
        if centre != last:
            writer.begin(centre_mhz=centre, gain_db=30)
        last, buffer = centre, writer.take()
        buffer[:len(raw)] = raw
        writer.put(buffer, len(raw), at)
        at += len(raw) + (100 if gaps else 0)
    return writer.finish(stopped=False)


def chain(key, **more):
    return {"steps": [{"type": "transmit", "recording": key, **more}]}


def step(key="x", **more):
    return validate_transmit(chain(key, **more))["steps"][0]


class RadioError(Exception):
    pass


class TimeoutError_(RadioError):
    pass


TimeoutError_.__name__ = "TimeoutError"
FAKE = SimpleNamespace(
    CHANNEL_TX=lambda n: f"TX{n + 1}", CHANNEL_RX=lambda n: f"RX{n + 1}", ChannelLayout=SimpleNamespace(TX_X1="TX_X1"),
    Format=SimpleNamespace(SC16_Q11="SC16", SC8_Q7="SC8"), Feature=SimpleNamespace(Default="default", Oversample="oversample"),
    BladeRFError=RadioError, TuningMode=SimpleNamespace(Host=0), _check_error=lambda _: None,
    libbladeRF=SimpleNamespace(bladerf_set_rx_mux=lambda *_: 0, BLADERF_RX_MUX_BASEBAND=0))


class Radio:
    """假的 bladeRF：記下呼叫的順序，以及 TX 開著時收到的樣本。"""

    board_name, dev = "bladerf2", [None]

    def __init__(self):
        self.calls, self.sent, self.on = [], [], set()
        self.fail = {}         # 名稱 → 例外；enable_module 用 "on"、"off"
        self.off_failures = 0
        self.after_sync = lambda: None

    def __getattr__(self, name):
        if name not in ("sync_config", "set_sample_rate", "set_frequency", "set_bandwidth", "set_gain", "enable_feature"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            self.calls.append((name, *args, *([kwargs["fmt"]] if "fmt" in kwargs else [])))
            if name in self.fail:
                raise self.fail[name]
        return call

    def is_fpga_configured(self):
        return True

    def set_tuning_mode(self, mode):
        pass

    def enable_module(self, channel, on):
        self.calls.append(("on" if on else "off", channel))
        if not on and self.off_failures:
            self.off_failures -= 1
            raise RadioError("usb")
        (self.on.add if on else self.on.discard)(channel)
        if on and "on" in self.fail:
            raise self.fail["on"]

    def sync_tx(self, data, count, timeout):
        assert self.on, "TX 沒有開"
        assert count == len(data) and data.flags.c_contiguous
        if "sync_tx" in self.fail:
            raise self.fail["sync_tx"]
        self.sent.append(data.copy())
        self.after_sync()

    def close(self):
        self.calls.append(("close",))


def blade(radio, iwave=HOSTED):
    with mock.patch.multiple(FAKE, create=True, get_device_list=lambda: [SimpleNamespace(serial_str="abc")], BladeRF=lambda devinfo: radio):
        out = device.BladeDevice("abc")
    out._iwave_info = iwave
    return out


class FakeRadioTest(Temporary):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(device, "_bladerf", FAKE)
        patch.start()
        self.addCleanup(patch.stop)
        self.radio = Radio()


class PlanTest(Temporary):
    def plan(self, meta, **more):
        size = self.store.path(meta["id"]).stat().st_size
        return transmit.plan(self.store.get(meta["id"]), step(meta["id"], **more), size)

    def test_segments_are_grouped_by_frequency(self):
        meta = save(self.store, [(2437.0, signal(5000)), (5765.0, signal(3000)), (2437.0, signal(2000))])
        out = self.plan(meta)
        self.assertEqual([(p.frequency_hz, p.spans) for p in out.parts],
                         [(2_437_000_000, [(0, 5000)]), (5_765_000_000, [(5000, 3000)]), (2_437_000_000, [(8000, 2000)])])
        self.assertEqual((out.samples, out.repeats, out.bandwidth_mhz, out.wide), (10_000, 1, 0.8, True))
        one = self.plan(meta, only_mhz=2437, centre_mhz=915, start_s=0.001, stop_s=0.009)
        self.assertEqual([(p.frequency_hz, p.spans) for p in one.parts], [(915_000_000, [(1000, 4000), (8000, 1000)])])

    def test_lost_samples_do_not_split_the_transmission(self):
        meta = save(self.store, [(2437.0, signal(5000)), (2437.0, signal(5000))], gaps=True)
        self.assertEqual(len(meta["segments"]), 2)
        self.assertEqual([p.spans for p in self.plan(meta).parts], [[(0, 10_000)]])

    def test_settings_that_do_not_fit(self):
        meta = save(self.store, [(2437.0, signal(5000)), (5765.0, signal(5000))])
        for more, message in (({"centre_mhz": 915}, "先選定其中一個"), ({"only_mhz": 5800}, "沒有 5800 MHz"),
                              ({"only_mhz": 5765, "stop_s": 0.004}, "沒有 5765 MHz"), ({"start_s": 0.0095}, "至少要"), ({"start_s": 9}, "至少要")):
            with self.assertRaisesRegex(ValueError, message):
                self.plan(meta, **more)
        with self.assertRaisesRegex(ValueError, "不完整"):
            transmit.plan(meta, step(), 100)
        for rate in (100_000, 200_000_000):
            with self.assertRaisesRegex(ValueError, "取樣率"):
                transmit.plan({**meta, "rate_hz": rate}, step(), 1 << 40)

    def test_step_defaults_and_limits(self):
        self.assertEqual(step(), {"type": "transmit", "enabled": True, "recording": "x", "centre_mhz": None, "only_mhz": None, "start_s": 0.0,
                                  "stop_s": None, "gain_db": -23, "digital_gain_db": 0.0, "channel": 0, "repeats": 1})
        for bad in ({"gain_db": 67}, {"gain_db": -24}, {"centre_mhz": 46}, {"centre_mhz": 6001}, {"channel": 2}, {"repeats": -1}, {"digital_gain_db": -1},
                    {"gain_db": float("nan")}, {"stop_s": "1"}, {"recording": ""}, {"recording": None}):
            with self.assertRaises(ValueError, msg=bad):
                validate_transmit({"steps": [{"type": "transmit", "recording": "x", **bad}]})
        for bad in (None, {}, {"steps": []}, {"steps": [{"type": "wait"}]}, {"steps": chain("x")["steps"] * 2}):
            with self.assertRaises(ValueError):
                validate_transmit(bad)
        self.assertEqual(validate_transmit({**chain("x"), "loops": 0})["loops"], 1)       # 重複由步驟決定，任務本身不循環

    def test_ordinary_chains_cannot_transmit(self):
        with self.assertRaises(ValueError):
            validate_chain({"loops": 1, **chain("x")})


class ConversionTest(unittest.TestCase):
    def convert(self, values, *args):
        table, over = transmit.conversion(*args)
        codes = np.array(values, np.int16).view(np.uint16)
        return table[codes].tolist(), over[codes].tolist()

    def test_scaling(self):
        self.assertEqual(self.convert([0, 1, -1, 2047, -2048], True)[0], [0, 1, -1, 2047, -2048])
        self.assertEqual(self.convert([0, 7, 16, -16, 1000, 2047, -2048], False)[0], [0, 0, 1, -1, 62, 127, -128])
        self.assertEqual([transmit.conversion(wide)[0].dtype for wide in (True, False)], [np.int16, np.int8])

    def test_digital_gain_clips_instead_of_wrapping(self):
        values, over = self.convert([100, -100, 1500, -1500], True, 20)
        self.assertEqual((values, over), ([1000, -1000, 2047, -2048], [False, False, True, True]))
        self.assertEqual(self.convert([4, -4, 2047], False, 40)[0], [25, -25, 127])

    def test_stream_covers_a_similar_time_at_every_rate(self):
        for rate in (521_000, 2_000_000, 20_000_000, 76_800_000):
            options = transmit.stream_options(rate)
            self.assertEqual(options["buffer_size"] % 1024, 0)
            self.assertLess(options["num_transfers"], options["num_buffers"])
            self.assertGreater(options["num_buffers"] * options["buffer_size"] / rate, 0.1)


class ReaderTest(Temporary):
    def setUp(self):
        super().setUp()
        self.raw = signal(50_000)
        self.path = self.folder / "x.iq"
        self.path.write_bytes(self.raw.tobytes())

    def read(self, spans, repeats, wide=True):
        with transmit.Reader(self.path, spans, repeats, RATE, wide) as reader:
            blocks = [(data.copy(), count) for data, count in reader]
        self.assertFalse(reader._thread.is_alive())
        self.assertTrue(all(len(data) % reader.buffer_size == 0 for data, _ in blocks))
        self.assertTrue(all(count == len(data) for data, count in blocks[:-1]))        # 只有最後一塊補零
        data, count = blocks[-1]
        self.assertFalse(data[count:].any())
        return np.concatenate([data[:count] for data, count in blocks])

    def test_spans_and_repeats_are_joined_without_gaps(self):
        got = self.read([(100, 30_000), (40_000, 777)], 3)
        once = np.concatenate([self.raw[100:30_100], self.raw[40_000:40_777]])
        np.testing.assert_array_equal(got, np.concatenate([once] * 3))
        eight = self.read([(0, 5000)], 1, wide=False)
        np.testing.assert_array_equal(eight, np.clip(np.rint(self.raw[:5000] / 16), -128, 127))
        self.assertEqual(self.path.read_bytes(), self.raw.tobytes())

    def test_endless_reading_stays_bounded_and_stops(self):
        with transmit.Reader(self.path, [(0, 50_000)], 0, RATE, True) as reader:
            reader.wait_ready(lambda: False)
            self.assertLessEqual(reader._full.qsize() * reader.chunk, RATE * transmit.QUEUE_S * 1.1)
            got = iter(reader)
            for _ in range(100):
                next(got)
        self.assertFalse(reader._thread.is_alive())

    def test_missing_data_is_reported(self):
        with transmit.Reader(self.path, [(0, 60_000)], 1, RATE, True) as reader:
            with self.assertRaisesRegex(RuntimeError, "讀取錄製檔失敗"):
                list(reader)


class PlayoutTest(unittest.TestCase):
    def test_underruns_are_estimated_from_the_clock(self):
        now = [0.0]
        playout = transmit.Playout(1000, 500, lambda: now[0])
        playout.add(200)
        now[0] = 0.1
        playout.add(200)                 # 剩 100 才送，不算
        self.assertEqual((playout.underruns, playout.played), (0, 100))
        now[0] = 0.5                     # 300 個在 0.4 s 時播完，空了 0.1 s
        playout.add(200)
        self.assertEqual((playout.underruns, round(playout.missing_s, 6), playout.played), (1, 0.1, 400))
        playout.pause()                  # 換頻率的間隔不算
        self.assertEqual(playout.played, 600)
        now[0] = 9
        playout.add(200)
        self.assertEqual(playout.underruns, 1)
        playout.add(10_000)              # sync_tx 返回時，超過佇列的部分一定已經播出
        self.assertEqual(playout.played, playout.sent - 500)


class DeviceTest(FakeRadioTest):
    def run_tx(self, parts=((915_000_000, 5000),), rate=RATE, should_stop=lambda: False, channel=0, blade_=None):
        path = self.folder / "x.iq"
        self.raw = signal(10_000)
        path.write_bytes(self.raw.tobytes())

        def runs():
            for frequency, count in parts:
                with transmit.Reader(path, [(0, count)], 1, rate, rate <= transmit.NORMAL_RATE_HZ) as reader:
                    yield frequency, reader
        source = runs()
        self.blade = blade_ or blade(self.radio)
        try:
            self.blade.transmit(channel, rate, 0.8, 10, source, should_stop, lambda _: nullcontext(), lambda count: None)
        finally:
            source.close()

    def assert_off(self):
        self.assertEqual(self.radio.on, set())
        self.assertFalse(self.blade.tx_open)
        names = [c[0] for c in self.radio.calls]
        last_off = len(names) - names[::-1].index("off")
        self.assertIn(("set_gain", "TX1", -23), self.radio.calls[last_off:])
        self.assertIn(("enable_feature", "default", True), self.radio.calls[last_off:])

    def test_normal_run(self):
        self.run_tx()
        self.assert_off()
        sent = np.concatenate(self.radio.sent)
        np.testing.assert_array_equal(sent[:5000], self.raw[:5000])
        self.assertFalse(sent[5000:].any())
        options = transmit.stream_options(RATE)
        self.assertGreaterEqual(len(sent) - 5000, options["num_buffers"] * options["buffer_size"])      # 確保樣本都播出才關
        names = [c[0] for c in self.radio.calls]
        self.assertEqual(names.index("on"), names.index("sync_config") + 1)
        self.assertEqual(self.radio.calls[0], ("set_gain", "TX1", -23))
        before = self.radio.calls[:names.index("on")]
        self.assertEqual([c for c in before if c[0] == "set_gain"][-1], ("set_gain", "TX1", 10))

    def test_oversampling_is_entered_last_and_left(self):
        self.run_tx(rate=76_800_000)
        self.assert_off()
        calls = self.radio.calls
        order = [calls.index(c) for c in (("enable_feature", "default", True), ("set_sample_rate", "TX1", 61_440_000), ("set_bandwidth", "TX1", 800_000),
                                          ("enable_feature", "oversample", True), ("set_sample_rate", "TX1", 76_800_000), ("sync_config", "SC8"), ("on", "TX1"))]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.radio.sent[0].dtype, np.int8)
        self.assertEqual(calls[-2:], [("enable_feature", "default", True), ("set_sample_rate", "TX1", 61_440_000)])

    def test_tx_is_off_while_changing_frequency(self):
        self.run_tx([(915_000_000, 2000), (2_437_000_000, 2000)])
        self.assert_off()
        kept = [c for c in self.radio.calls if c[0] in ("on", "off", "set_frequency")]
        self.assertEqual(kept, [("set_frequency", "TX1", 915_000_000), ("on", "TX1"), ("off", "TX1"),
                                ("set_frequency", "TX1", 2_437_000_000), ("on", "TX1"), ("off", "TX1")])

    def test_stop_does_not_wait_for_the_rest(self):
        self.run_tx([(915_000_000, 10_000)] * 3, should_stop=lambda: bool(self.radio.sent))
        self.assert_off()
        self.assertEqual(len(self.radio.sent), 1)
        self.radio = Radio()
        self.run_tx(should_stop=lambda: True)
        self.assertNotIn("on", [c[0] for c in self.radio.calls])

    def test_every_failure_turns_tx_off(self):
        for where in ("sync_tx", "on"):
            self.radio = Radio()
            self.radio.fail[where] = RadioError("boom")
            with self.assertRaisesRegex(RadioError, "boom"):
                self.run_tx()
            self.assert_off()
        self.radio = Radio()
        self.radio.fail["sync_tx"] = TimeoutError_("t")
        with self.assertRaisesRegex(device.DeviceError, "沒有收走樣本"):
            self.run_tx()
        self.assert_off()
        self.radio = Radio()
        with self.assertRaisesRegex(RuntimeError, "讀取錄製檔失敗"):
            self.run_tx([(915_000_000, 20_000)])
        self.assert_off()
        for where in ("sync_config", "set_frequency"):       # 還沒開 TX 就失敗
            self.radio = Radio()
            self.radio.fail[where] = RadioError("boom")
            with self.assertRaises(RadioError):
                self.run_tx()
            self.assertNotIn("on", [c[0] for c in self.radio.calls])

    def test_switching_off_is_retried_and_reported(self):
        self.radio.off_failures = 2
        self.run_tx()
        self.assert_off()
        self.radio = Radio()
        self.radio.off_failures = 100
        with self.assertRaisesRegex(device.DeviceError, "拔掉板子的電源"):
            self.run_tx()
        self.assertTrue(self.blade.tx_open)
        self.assertIn(("set_gain", "TX1", -23), self.radio.calls[-4:])      # 關不掉也要降到最低
        self.radio.off_failures = 0
        self.blade.close()                                                  # 結束程式時再關一次
        self.assertFalse(self.blade.tx_open)
        self.assertEqual((self.radio.on, self.radio.calls[-1]), (set(), ("close",)))

    def test_only_images_with_tx_are_accepted(self):
        for iwave, message in ((None, "無法確認"), ({**HOSTED, "tx_removed": True}, "沒有 TX 電路"), ({**HOSTED, "supported": True}, "沒有 TX 電路"),
                               ({**HOSTED, "image_stft": True}, "沒有 TX 電路"), ({**HOSTED, "caps": 1}, "沒有 TX 電路"), (HOSTED, None)):
            blade_ = blade(self.radio, iwave)
            if message is None:
                blade_.check_steps([step()])
                continue
            with self.assertRaisesRegex(ValueError, message):
                blade_.check_steps([step()])
        self.assertIsNotNone(device.tx_problem(object(), HOSTED))

    def test_library_without_iwave_asks_whether_there_is_a_sweep_circuit(self):
        """bladeRF2_sweep_ext 的 libbladeRF 讀不到能力位元，改看規劃 sweep 時的錯誤；只問一次，不影響之後的 plan。"""
        def error(name):
            return type(name, (device._bladerf.BladeRFError,), {})
        for raised, sweep, allowed in ((error("UnsupportedError"), False, True), (error("InvalError"), True, False), (error("IOError"), None, False)):
            blade_ = blade(self.radio, None)
            blade_._has_profile_sweep, blade_._sweep_circuit = True, None
            plan = mock.Mock(side_effect=raised)
            with mock.patch.object(device, "iwave_rx", None), mock.patch.object(blade_, "handle", mock.Mock(sweep_plan_profiles=plan)), \
                    mock.patch.object(device, "_bladerf", mock.Mock(BladeRFError=device._bladerf.BladeRFError)) as api:
                self.assertEqual([blade_._find_sweep_circuit(), blade_._find_sweep_circuit()], [sweep, sweep])
                self.assertEqual(plan.call_count, 1 if sweep is not None else 2)
                self.assertIs(api.set_verbosity.call_args.args[0], api.libbladeRF.BLADERF_LOG_LEVEL_INFO)      # 紀錄等級有還原
                self.assertEqual(device.tx_problem(blade_.handle, None, sweep) is None, allowed)

    def test_hosted_image_has_no_sweep(self):
        self.assertTrue(device.no_sweep_circuit(HOSTED))
        self.assertFalse(device.no_sweep_circuit({**HOSTED, "caps": 1}))
        self.assertFalse(device.no_sweep_circuit(None))


class SessionTest(FakeRadioTest):
    def setUp(self):
        super().setUp()
        test = self

        class Device(FakeDevice, device.BladeDevice):
            def __init__(self, serial):
                self.__dict__.update(blade(test.radio).__dict__)

            release_rx, close = device.BladeDevice.release_rx, device.BladeDevice.close

        self.monitor = Monitor(self.folder / "presets.json", session_factory=lambda s: Session(s, Device), list_devices=lambda: [])
        self.server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for cleanup in (self.server.server_close, self.server.shutdown, self.monitor.close):
            self.addCleanup(cleanup)
        self.call("/api/devices/abc/connect", {"x": 1})
        self.session = self.monitor.session("abc")

    def call(self, path, body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=20)
        connection.request("GET" if body is None else "POST", path, body and json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def start(self, key, confirm=True, source="tx", **more):
        return self.call("/api/devices/abc/start", {"chain": chain(key, **more), "source": source, "confirm": confirm})

    def wait_sending(self):
        for _ in range(500):
            if self.radio.sent:
                return
            time.sleep(0.01)
        self.fail("沒有開始發射")

    def test_whole_run(self):
        raw = signal(30_000)
        meta = save(self.store, [(2437.0, raw[:20_000]), (5765.0, raw[20_000:])])
        before = self.store.path(meta["id"]).read_bytes()
        self.assertEqual(self.start(meta["id"], repeats=2)[0], 200)
        self.session._thread.join(20)
        status = self.session.status()
        self.assertEqual((status["error"], status["cycles_done"], status["tx_open"]), (None, 1, False))
        done = status["transmitted"]
        self.assertEqual((done["finished"], done["on"], done["played"], done["pass_samples"], done["repeats"]), (True, False, 60_000, 30_000, 2))
        frequencies = [c[2] for c in self.radio.calls if c[0] == "set_frequency"]
        self.assertEqual(frequencies, [2_437_000_000, 5_765_000_000] * 2)
        self.assertEqual(self.radio.on, set())
        self.assertEqual(self.store.path(meta["id"]).read_bytes(), before)
        self.assertNotIn("transmit", status["progress"])
        (run,) = self.session.stats.snapshot()["steps"].values()
        self.assertEqual((run["samples"], run["underruns"]), (60_000, done["underruns"]))

    def test_endless_run_until_stopped(self):
        key = save(self.store, [(2437.0, signal(5000))])["id"]
        self.radio.after_sync = lambda: time.sleep(0.002)
        self.assertEqual(self.start(key, repeats=0)[0], 200)
        self.wait_sending()
        self.assertEqual(self.session.status()["progress"]["transmit"]["repeats"], 0)
        for path, body in (("/api/iq/delete", {"id": key}), ("/api/iq/update", {"id": key, "name": "other"})):
            self.assertEqual(self.call(path, body)[0], 400)
        self.assertEqual(self.start(key)[0], 400)            # 已經在發射
        self.call("/api/devices/abc/stop", {"x": 1})
        self.session._thread.join(5)
        self.assertFalse(self.session.running)
        self.assertEqual((self.radio.on, self.session.status()["transmitted"]["finished"]), (set(), False))
        self.assertEqual(self.call("/api/iq/delete", {"id": key})[0], 200)

    def test_closing_the_server_turns_tx_off(self):
        key = save(self.store, [(2437.0, signal(5000))])["id"]
        self.radio.after_sync = lambda: time.sleep(0.002)
        self.start(key, repeats=0)
        self.wait_sending()
        self.monitor.close()
        self.assertEqual((self.radio.on, self.radio.calls[-1]), (set(), ("close",)))

    def test_failure_is_shown_and_tx_is_off(self):
        key = save(self.store, [(2437.0, signal(5000))])["id"]
        self.radio.fail["sync_tx"] = RadioError("boom")
        with self.assertLogs("bladerf_monitor", "ERROR"):
            self.start(key)
            self.session._thread.join(5)
        status = self.session.status()
        self.assertIn("boom", status["error"])
        self.assertEqual((self.radio.on, status["tx_open"], status["transmitted"]["finished"]), (set(), False, False))

    def test_needs_confirmation_and_the_right_page(self):
        key = save(self.store, [(2437.0, signal(5000))])["id"]
        for more in ({"confirm": False}, {"confirm": "yes"}, {"source": "chain"}, {"source": "iqrec"}):
            self.assertEqual(self.start(key, **more)[0], 400, more)
        self.assertEqual(self.start("0123456789ab")[0], 400)
        self.assertEqual(self.start("../../etc")[0], 400)
        self.assertEqual(self.start(key, start_s=5)[0], 400)
        with self.assertRaisesRegex(ValueError, "只能從"):
            self.session.start(validate_transmit(chain(key)), "chain")
        self.assertEqual(self.radio.calls, [])


SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
    const fx = (v, d = 2) => Number(v).toFixed(d), duration = (s) => `${s.toFixed(1)} s`;
    const context = vm.createContext({ state: {}, fx, duration });
    for (const name of ["help.js", "versions.js", "tx.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
    console.log(JSON.stringify(vm.runInContext(expression, context)));
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class PageTest(Temporary):
    def run_js(self, expression):
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_every_id_exists_and_fields_have_help(self):
        script, html = ((STATIC / name).read_text(encoding="utf-8") for name in ("tx.js", "index.html"))
        used = set(re.findall(r'["`]#([a-z][\w-]+)', script))
        self.assertGreater(len(used), 12)
        self.assertEqual({i for i in used if f'id="{i}"' not in html}, set())
        keys = re.findall(r'data-help="(tx/[^"]+|iqrec/tx)"', html)
        self.assertGreaterEqual(len(keys), 4)
        self.assertEqual(self.run_js(f"[...TX_SPECS.map((s) => `field/${{s.help}}`), ...{json.dumps(keys)}].filter((key) => !HELP[key])"), [])

    def test_safe_defaults_match_the_server(self):
        form = self.run_js("txDefaults()")
        self.assertEqual((form["gain_db"], form["mode"], form["digital_gain_db"]), (step()["gain_db"], "once", 0))
        self.assertEqual(self.run_js("[TX_GAIN, TX_FREQ_MHZ]"), [list(transmit.GAIN_RANGE_DB), list(transmit.FREQ_RANGE_MHZ)])
        self.assertNotIn("txForm\"", (STATIC / "app.js").read_text(encoding="utf-8"))          # 不存進瀏覽器

    def test_form_matches_the_plan(self):
        meta = save(self.store, [(2437.0, signal(5000)), (5765.0, signal(3000)), (2437.0, signal(2000))])
        for change, hops in (({}, 3), ({"only_mhz": "2437", "centre_mhz": 915}, 1), ({"mode": "loop"}, 3),
                             ({"mode": "count", "repeats": 7, "start_s": 0.002, "stop_s": 0.006}, 2)):
            made, picked, text = self.run_js(f"""(() => {{ tx.meta = {json.dumps(meta)}; tx.selected = tx.meta.id;
                const form = {{ ...txDefaults(), stop_s: 0.01, ...{json.dumps(change)} }};
                return [txChain(form), txSelection(form), txCalc(form)]; }})()""")
            setting = validate_transmit(made["chain"])["steps"][0]
            plan = transmit.plan(meta, setting, 1 << 40)
            self.assertEqual((plan.samples, plan.repeats), (picked["samples"], {"loop": 0, "count": 7}.get(change.get("mode"), 1)))
            self.assertEqual(plan.parts[0].frequency_hz, change.get("centre_mhz", 2437) * 1_000_000)
            self.assertEqual(picked["hops"], hops)
            self.assertIn("dBm", text)

    def test_problems_are_explained(self):
        meta = save(self.store, [(2437.0, signal(5000))])
        for change in ({"gain_db": 70}, {"gain_db": None}, {"centre_mhz": 40}, {"mode": "count", "repeats": 0}, {"stop_s": 0}, {"digital_gain_db": -1}):
            self.assertNotEqual(self.run_js(f"txProblem({{ ...txDefaults(), centre_mhz: 2437, stop_s: 0.005, ...{json.dumps(change)} }}, {json.dumps(meta)})"), "", change)
        self.assertNotEqual(self.run_js("txProblem(txDefaults(), null)"), "")

    def test_page_is_closed_without_a_tx_circuit(self):
        got = self.run_js("""[{ tx_problem: null }, { tx_problem: "沒有 TX" }, {}].map((info) => Boolean(whyNot("tx", info)))""")
        self.assertEqual(got, [False, True, True])


if __name__ == "__main__":
    unittest.main()
