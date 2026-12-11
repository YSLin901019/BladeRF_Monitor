"""不需要硬體的測試：python3 -m unittest -v"""

import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np

from bladerf_monitor import device as device_module
from bladerf_monitor import dsp
from bladerf_monitor.chain import DEFAULT_CHAIN, validate_chain
from bladerf_monitor.device import capture_samples, drain_samples, grid_los_for
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from bladerf_monitor.stats import Stats


def db(encoded):
    return np.frombuffer(base64.b64decode(encoded), np.uint8) * dsp.DB_STEP + dsp.DB_FLOOR


class FakeDevice:
    fail = False

    def __init__(self, serial):
        self.closed = False

    def static_info(self):
        return {"serial": "abc"}

    def telemetry(self):
        return {"rfic_temp_c": 30.0, "rx": []}

    def capture_iq(self, channel, freq, rate, bw, gain, count, quick, timer):
        if self.fail:
            raise RuntimeError("boom")
        with timer("IQ 擷取"):
            time.sleep(0.002)
        return np.zeros(count * 2, np.int16)

    def sweep(self, params, timer, should_stop):
        for _ in range(params["sweeps"]):
            with timer("sweep 接收"):
                time.sleep(0.002)
            yield {"avg": np.full(5000, -90.0, np.float32), "max": np.full(5000, -80.0, np.float32),
                   "start_hz": 2.4e9, "bin_hz": 2e4, "flags": 0, "steps": 2,
                   "completed_steps": 2, "ok": True}

    def release_rx(self):
        pass

    def close(self):
        self.closed = True


def wait_until(predicate, timeout=5):
    end = time.time() + timeout
    while not predicate():
        if time.time() > end:
            raise AssertionError("timeout")
        time.sleep(0.01)


class DspTest(unittest.TestCase):
    def test_tone_lands_on_its_frequency_at_its_level(self):
        n = 1024 * 300
        tone = 0.5 * np.exp(2j * np.pi * 0.25 * np.arange(n))
        raw = np.empty(n * 2, np.int16)
        raw[0::2] = np.round(tone.real * 2048)
        raw[1::2] = np.round(tone.imag * 2048)
        out = dsp.spectrogram(raw)
        self.assertEqual((out["rows"], out["cols"]), (256, 512))
        spectrum = db(out["spectrum"])
        self.assertAlmostEqual(int(spectrum.argmax()), 384, delta=1)  # +fs/4
        self.assertAlmostEqual(float(spectrum.max()), -6.0, delta=1.0)

    def test_reduce_keeps_peak_and_view(self):
        data = np.full(10000, -100.0)
        data[7000] = -10.0
        reduced, left, width = dsp.reduce_spectrum(data, 1e9, 1e3, None, None, 500)
        self.assertEqual(len(reduced), 500)
        self.assertEqual(reduced.max(), -10.0)
        zoom, left, width = dsp.reduce_spectrum(data, 1e9, 1e3, 1.0069e9, 1.0071e9, 500)
        self.assertAlmostEqual(left + (int(zoom.argmax()) + 0.5) * width, 1.007e9, delta=1)


class ChainTest(unittest.TestCase):
    def test_default_is_valid(self):
        self.assertEqual(len(validate_chain(DEFAULT_CHAIN)["steps"]), 2)

    def test_rejects_bad_values(self):
        for step in ({"type": "iq", "freqs_mhz": []},
                     {"type": "iq", "freqs_mhz": [2440], "gain_db": float("nan")},
                     {"type": "sweep", "mode": "quick", "start_mhz": 3000, "stop_mhz": 2000},
                     {"type": "nope"},
                     {"type": "wait", "enabled": False}):
            with self.assertRaises(ValueError, msg=step):
                validate_chain({"steps": [step]})


class HelperTest(unittest.TestCase):
    def test_sample_counts(self):
        self.assertEqual(capture_samples(61_440_000, 15) % 8192, 0)
        self.assertEqual(capture_samples(1_000_000, 0.2), 8192)
        self.assertGreaterEqual(drain_samples(61_440_000), 16 * 8192 + 614_400)

    def test_grid(self):
        self.assertEqual(grid_los_for(2.4e9, 2.5e9), [2_425_000_000, 2_475_000_000])
        self.assertEqual(len(grid_los_for(50e6, 6000e6)), 119)

    def test_stats(self):
        stats = Stats()
        for value in (0.001, 0.003):
            stats.record(0, "x", value)
        stats.add_step_run(0, 0.5, samples=1e6, bytes=4e6, air_s=0.1)
        snap = stats.snapshot()
        self.assertAlmostEqual(snap["stages"][0]["avg_ms"], 2.0)
        self.assertAlmostEqual(snap["steps"]["0"]["effective_msps"], 2.0)
        self.assertAlmostEqual(snap["steps"]["0"]["duty_pct"], 20.0)

    def test_run_log_and_kind_totals(self):
        stats = Stats()
        stats.add_step_run(0, 0.5, kind="iq", cycle=1, samples=1e6, bytes=4e6, air_s=0.1)
        stats.add_step_run(1, 0.25, kind="sweep", cycle=1, sweeps=5, span_hz=5e8)
        stats.add_step_run(2, 0.25, kind="sweep", cycle=1, sweeps=5, span_hz=5e8)
        stats.add_cycle(1, 1.0)
        runs = stats.runs_since(0)
        self.assertEqual([r["kind"] for r in runs], ["iq", "sweep", "sweep", "cycle"])
        self.assertAlmostEqual(runs[0]["effective_msps"], 2.0)
        self.assertAlmostEqual(runs[1]["sweeps_per_s"], 20.0)
        self.assertAlmostEqual(runs[3]["wall_ms"], 1000.0)
        self.assertEqual(stats.runs_since(runs[2]["seq"]), runs[3:])
        snap = stats.snapshot()
        self.assertAlmostEqual(snap["kinds"]["sweep"]["sweeps_per_s"], 20.0)
        self.assertEqual(snap["kinds"]["sweep"]["runs"], 2)
        stats.reset()  # 重置只清合計，逐次紀錄保留給趨勢圖
        self.assertEqual(stats.snapshot()["kinds"], {})
        self.assertEqual(len(stats.runs_since(0)), 4)
        # 重置後是新的一次任務（run 不同），被停止打斷的那次標記 partial
        stats.add_step_run(0, 0.9, kind="iq", cycle=1, partial=True, samples=1e5, bytes=4e5, air_s=0.01)
        last = stats.runs_since(0)[-1]
        self.assertTrue(last["partial"])
        self.assertEqual(last["run"], runs[0]["run"] + 1)
        self.assertNotIn("partial", runs[0])
        self.assertEqual(stats.snapshot()["kinds"]["iq"]["runs"], 1)   # 合計照樣累加


class SweepStartTest(unittest.TestCase):
    def sweep(self, mode, start, usable=40):
        return validate_chain({"steps": [{"type": "sweep", "mode": mode, "start_mhz": start,
                                          "stop_mhz": 300, "usable_bw_mhz": usable}]})

    def test_both_modes_can_start_at_50_mhz(self):
        self.sweep("quick", 50)
        self.sweep("plan", 50, usable=41)          # 實測 41 MHz 可以、40 MHz 不行
        self.sweep("plan", 60, usable=21)

    def test_general_plan_rejects_a_first_lo_below_70_mhz(self):
        for start, usable in ((50, 40), (60, 20), (49, 50)):
            with self.assertRaises(ValueError):
                self.sweep("plan", start, usable)


class RfCacheTest(unittest.TestCase):
    """sweep 之後哪些 RF 設定需要重寫（用假的 handle，不碰硬體）。"""

    def setUp(self):
        fake = mock.MagicMock()
        for name in ("InvalError", "UnsupportedError"):
            setattr(fake, name, type(name, (Exception,), {}))
        fake.BladeRF.SWEEP_STATUS_SPUR_CAL_APPLIED = 128
        fake.CHANNEL_RX = lambda channel: channel * 2
        patcher = mock.patch.object(device_module, "_bladerf", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(fake, "get_device_list",
                               return_value=[mock.Mock(serial_str="abc")]):
            fake.BladeRF.return_value.board_name = "bladerf2"
            self.dev = device_module.BladeDevice("abc")
        self.handle = self.dev.handle
        plan = mock.Mock(output_bin_count=4, step_count=1, result_value_count=8,
                         output_start_freq_hz=2.4e9, bin_width_hz=6e4)
        result = mock.Mock(status_flags=0, completed_steps=1)
        self.handle.sweep_plan.return_value = plan
        self.handle.sweep_plan_profiles.return_value = plan
        self.handle.sweep_alloc_result.return_value = (result, bytearray(32))

    def run_sweep(self, mode, gain=40):
        params = {"mode": mode, "channel": 0, "start_mhz": 2400, "stop_mhz": 2500,
                  "gain_db": gain, "dwell_us": 100, "sweeps": 1, "usable_bw_mhz": 40}
        list(self.dev.sweep(params, lambda name: mock.MagicMock(), lambda: False))

    def writes(self):
        return (self.handle.set_sample_rate.call_count, self.handle.set_bandwidth.call_count)

    def test_repeated_quick_sweep_keeps_rate_and_bandwidth(self):
        self.run_sweep("quick")
        self.run_sweep("quick")
        self.assertEqual(self.writes(), (1, 1))
        self.assertEqual(self.handle.set_gain.call_count, 2)

    def test_general_plan_settings_are_remembered(self):
        # 可用 40 MHz 的一般 plan 留下 61.44 MS/s、50 MHz，正好是 quick sweep 要的
        self.run_sweep("quick")
        self.run_sweep("plan")
        self.run_sweep("quick")
        self.assertEqual(self.writes(), (1, 1))

    def test_first_preload_puts_grid_first_then_iq_frequencies(self):
        self.run_sweep("quick")
        tuned = [c.args[1] for c in self.handle.set_frequency.call_args_list]
        grid = list(device_module.GRID_HZ)
        self.assertEqual(tuned, grid + list(device_module.IQ_PRELOAD_HZ))

    def test_sweep_reports_stream_errors_of_this_step_only(self):
        fields = device_module.STREAM_ERROR_FIELDS
        before = mock.Mock(**{f: 5 for f in fields})
        after = mock.Mock(**{**{f: 5 for f in fields}, "resyncs": 7})
        self.handle.sweep_get_stream_stats.side_effect = [before, after]
        self.run_sweep("quick")
        self.assertEqual(self.dev.last_stream_errors,
                         {f: (2 if f == "resyncs" else 0) for f in fields})

    def chain_steps(self, sweep_mode, iq_tune="quick"):
        sweep = {"type": "sweep", "enabled": True, "mode": sweep_mode, "channel": 0,
                 "start_mhz": 2400, "stop_mhz": 2500, "gain_db": 40, "dwell_us": 100,
                 "sweeps": 1, "usable_bw_mhz": 40}
        iq = {"type": "iq", "enabled": True, "channel": 0, "freqs_mhz": [2455.0],
              "tune": iq_tune, "sample_rate_msps": 61.44, "bandwidth_mhz": 50.0}
        return [sweep, iq]

    def test_prepare_preloads_everything_the_first_cycle_needs(self):
        self.dev.prepare(self.chain_steps("quick"), lambda name: mock.MagicMock())
        tuned = [c.args[1] for c in self.handle.set_frequency.call_args_list]
        self.assertEqual(tuned, [*device_module.GRID_HZ, *device_module.IQ_PRELOAD_HZ,
                                 2_455_000_000])
        writes = self.writes()
        self.run_sweep("quick")
        self.assertEqual(self.handle.set_frequency.call_count, len(tuned))
        self.assertEqual(self.writes(), writes)  # 取樣率與頻寬已在準備時寫好
        self.assertEqual(self.handle.sweep_plan_profiles.call_count, 1)

    def test_prepare_plans_a_general_only_chain(self):
        self.dev.prepare(self.chain_steps("plan", iq_tune="normal"), lambda name: mock.MagicMock())
        self.run_sweep("plan")
        self.assertEqual(self.handle.sweep_plan.call_count, 1)

    def test_prepare_skips_mixed_chains(self):
        self.dev.prepare(self.chain_steps("plan"), lambda name: mock.MagicMock())
        self.handle.set_frequency.assert_not_called()
        self.handle.sweep_plan.assert_not_called()

    def test_quick_retune_drains_shorter_settle_than_other_changes(self):
        rate = 61_440_000

        def capture(freq, gain=40):
            self.handle.sync_rx.reset_mock()
            self.dev.capture_iq(0, freq, rate, 50_000_000, gain, 8192, True,
                                lambda name: mock.MagicMock())
            return [c.args[1] for c in self.handle.sync_rx.call_args_list][:-1]  # 最後一筆是正式擷取

        capture(2_425_000_000)  # 第一次：預載、建立串流
        self.assertEqual(capture(2_475_000_000),
                         [drain_samples(rate, device_module.QUICK_RETUNE_SETTLE_MS)])
        self.assertEqual(capture(2_425_000_000, gain=30),
                         [drain_samples(rate, device_module.GAIN_SETTLE_MS)])
        self.assertEqual(capture(2_475_000_000, gain=40),  # 換頻 + 改增益：兩者都只要 3 ms
                         [drain_samples(rate, device_module.QUICK_RETUNE_SETTLE_MS)])
        self.assertEqual(self.handle.set_gain_mode.call_count, 1)  # 只在第一次設成手動模式
        capture(2_425_000_000, gain=30)
        self.handle.sync_rx.reset_mock()
        self.dev.capture_iq(0, 2_425_000_000, rate, 40_000_000, 30, 8192, True,
                            lambda name: mock.MagicMock())  # 改頻寬仍要 10 ms
        self.assertEqual(self.handle.sync_rx.call_args_list[0].args[1], drain_samples(rate))

    def test_quick_plan_is_reused_between_steps(self):
        self.run_sweep("quick")
        self.capture(device_module.QUICK_SWEEP_BW)
        self.run_sweep("quick")
        self.assertEqual(self.handle.sweep_plan_profiles.call_count, 1)

    def test_sweeps_differing_only_in_gain_share_one_plan(self):
        for mode in ("quick", "plan"):
            with self.subTest(mode=mode):
                self.handle.reset_mock()
                self.dev._plan = self.dev._plan_key = None
                for gain in (40, 20, 40):
                    self.run_sweep(mode, gain)
                planner = self.handle.sweep_plan_profiles if mode == "quick" else self.handle.sweep_plan
                self.assertEqual(planner.call_count, 1)
                self.assertEqual([c.args[1] for c in self.handle.set_gain.call_args_list], [40, 20, 40])

    def test_stale_quick_plan_is_replanned_once(self):
        self.run_sweep("quick")
        self.handle.sweep_run.side_effect = [device_module._bladerf.InvalError("stale"), None]
        self.run_sweep("quick")
        self.assertEqual(self.handle.sweep_plan_profiles.call_count, 2)

    def capture(self, bandwidth):
        self.dev.capture_iq(0, 2_440_000_000, 61_440_000, bandwidth, 40, 8192, False,
                            lambda name: mock.MagicMock())

    def test_iq_matching_general_plan_keeps_plan_valid(self):
        self.run_sweep("plan")
        self.capture(device_module.general_sweep_bandwidth(40))
        self.run_sweep("plan")
        self.assertEqual(self.writes(), (0, 0))
        self.assertEqual(self.handle.sweep_plan.call_count, 1)

    def test_iq_with_other_bandwidth_rewrites_only_bandwidth(self):
        self.run_sweep("plan")
        self.capture(56_000_000)
        self.assertEqual(self.writes(), (0, 1))

    def test_general_sweep_bandwidth_policy(self):
        self.assertEqual(device_module.general_sweep_bandwidth(40), 50_000_000)
        self.assertEqual(device_module.general_sweep_bandwidth(50), 56_000_000)

    def test_failed_sweep_forgets_everything(self):
        self.run_sweep("quick")
        self.handle.sweep_run.side_effect = RuntimeError("usb")
        with self.assertRaises(RuntimeError):
            self.run_sweep("quick")
        self.handle.sweep_run.side_effect = None
        self.run_sweep("quick")
        self.assertEqual(self.writes(), (2, 2))


class SessionTest(unittest.TestCase):
    def test_chain_runs_and_reports(self):
        session = Session("abc", FakeDevice)
        self.addCleanup(session.close)
        chain = validate_chain({**DEFAULT_CHAIN, "loops": 2})
        session.start(chain)
        wait_until(lambda: not session.running)
        wait_until(lambda: session.live(0, 0, None, None, None, 800)["iq"])
        live = session.live(0, 0, None, None, None, 800)
        self.assertIsNone(live["error"])
        self.assertEqual(live["stats"]["steps"]["1"]["runs"], 2)
        self.assertEqual(live["sweep"]["points"], 800)
        self.assertIsNone(session.live(0, live["sweep"]["seq"], None, None, None, 800)["sweep"])
        self.assertTrue(live["stats"]["timeline"])
        self.assertNotIn("runs", live)
        json.dumps(live, allow_nan=False)

    def test_source_label_and_summary(self):
        session = Session("abc", FakeDevice)
        self.addCleanup(session.close)
        summaries = []
        session.on_finish = summaries.append
        with self.assertRaises(ValueError):
            session.start(validate_chain(DEFAULT_CHAIN), source="nope")
        session.start(validate_chain({**DEFAULT_CHAIN, "loops": 3}), source="sweep", label="測試")
        wait_until(lambda: not session.running)
        status = session.status()
        self.assertEqual((status["source"], status["label"], status["cycles_done"]), ("sweep", "測試", 3))
        self.assertLessEqual(status["started_at"], status["ended_at"])
        wait_until(lambda: summaries)
        summary = summaries[0]
        self.assertEqual(summary["cycles"], 3)
        self.assertEqual(summary["steps"]["0"]["runs"], 3)
        self.assertIn("iq", summary["kinds"])
        runs = session.live(0, 0, None, None, None, 800, runs_since=0)["runs"]
        self.assertEqual(sum(r["kind"] == "cycle" for r in runs), 3)
        json.dumps(summary, allow_nan=False)

    def test_error_stops_chain_and_stop_works(self):
        session = Session("abc", FakeDevice)
        self.addCleanup(session.close)
        session.device.fail = True
        session.start(validate_chain(DEFAULT_CHAIN))
        wait_until(lambda: not session.running)
        self.assertIn("boom", session.status()["error"])
        session.device.fail = False
        session.start(validate_chain(DEFAULT_CHAIN))  # 無限循環
        with self.assertRaises(ValueError):
            session.start(validate_chain(DEFAULT_CHAIN))
        session.stop(wait=5)
        self.assertFalse(session.running)


class ServerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.monitor = Monitor(Path(folder.name) / "presets.json",
                               lambda serial: Session(serial, FakeDevice), lambda: [{"serial": "abc"}])
        server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(self.monitor.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, path, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data, {"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_flow(self):
        for path in ("/", "/app.js", "/style.css", "/api/devices"):
            self.assertEqual(self.call(path)[0], 200, path)
        self.assertEqual(self.call("/../README.md")[0], 404)
        self.assertEqual(self.call("/api/devices/abc/live")[0], 404)
        self.assertEqual(self.call("/api/devices/abc/connect", {}, "text/plain")[0], 400)
        self.assertEqual(self.call("/api/devices/abc/connect", {})[0], 200)
        self.assertEqual(self.call("/api/devices/abc/start", {"chain": {"steps": []}})[0], 400)
        self.assertEqual(self.call("/api/devices/abc/start", {"chain": DEFAULT_CHAIN})[0], 200)
        self.assertEqual(self.call("/api/devices/abc/live?points=500")[0], 200)
        self.assertEqual(self.call("/api/devices/abc/disconnect", {})[0], 200)
        self.assertEqual(self.call("/api/presets", {"name": "a", "chain": DEFAULT_CHAIN})[0], 200)
        self.assertIn("a", json.loads(self.call("/api/presets")[1])["presets"])

    def test_system_and_history(self):
        status, body = self.call("/api/system")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("python", data["software"])
        self.assertIn("cpu", data["load"])
        self.call("/api/devices/abc/connect", {})
        chain = {**DEFAULT_CHAIN, "loops": 1}
        self.assertEqual(self.call("/api/devices/abc/start",
                                   {"chain": chain, "source": "iq", "label": "x"})[0], 200)
        wait_until(lambda: json.loads(self.call("/api/history")[1])["runs"])
        runs = json.loads(self.call("/api/history")[1])["runs"]
        self.assertEqual((runs[0]["source"], runs[0]["cycles"]), ("iq", 1))
        live = json.loads(self.call("/api/devices/abc/live?runs_since=0")[1])
        self.assertTrue(live["runs"])
        self.assertEqual(self.call("/api/devices/abc/start", {"chain": chain, "source": "x"})[0], 400)
        status, body = self.call("/api/history/delete", {"ids": [runs[0]["id"]]})
        self.assertEqual((status, json.loads(body)["runs"]), (200, []))


if __name__ == "__main__":
    unittest.main()
