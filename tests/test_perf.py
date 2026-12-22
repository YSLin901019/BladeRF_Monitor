"""效能監控的統計：切換損失、週期的時間分配、接收環境、錯誤彙整與主機負載紀錄。"""

import time
import unittest
from unittest import mock

from bladerf_monitor import receive, stats as stats_module, system
from bladerf_monitor.chain import DEFAULT_CHAIN, validate_chain
from bladerf_monitor.device import drain_samples
from bladerf_monitor.session import Session
from bladerf_monitor.stats import EMBEDDED, Stats
from bladerf_monitor.yolo import config as cfg
from bladerf_monitor.yolo.metrics.patrol import PatrolStats
from tests.test_monitor import FakeDevice


class SwitchTest(unittest.TestCase):
    def setUp(self):
        clock = mock.patch.object(stats_module.time, "perf_counter", return_value=0.0)
        self.addCleanup(clock.stop)
        clock.start()
        self.stats = Stats()

    def cycle(self, t, number, tune=0.004):
        """步驟 0 收 10 ms（內含 2 ms 換頻），等待 50 ms，步驟 1 換頻後收 20 ms 兩次，中間空 1 ms。"""
        s = self.stats
        s.start_cycle()
        s.begin_step(0, air_s=0.008)
        s.record(0, "IQ 擷取（含換頻）", 0.010, t)
        s.begin_step(1)
        s.record(1, "等待", 0.050, t + 0.010)
        s.begin_step(2, air_s=0.020)
        s.record(2, "換頻 (一般)", tune, t + 0.060)
        s.record(2, "STFT 擷取", 0.020, t + 0.066)
        s.record(2, "STFT 擷取", 0.020, t + 0.087)
        s.add_cycle(number, 0.110)
        s.end_cycle()

    def test_losses(self):
        self.cycle(0.0, 1)
        self.cycle(0.110, 2, tune=0.002)
        rows = {(r["from"], r["to"], r["same_run"]): r for r in self.stats.snapshot()["switches"]}
        self.assertEqual(set(rows), {(0, 2, False), (2, 2, True), (2, 0, False)})
        forward = rows[(0, 2, False)]
        self.assertEqual(forward["count"], 2)
        self.assertAlmostEqual(forward["avg_ms"], 6)             # 56 ms 扣掉安排好的 50 ms 等待
        self.assertAlmostEqual(forward["wait_ms"], 50)
        self.assertAlmostEqual(forward["parts"]["換頻 (一般)"], 3)
        self.assertAlmostEqual(forward["parts"]["其他"], 3)
        self.assertAlmostEqual(sum(forward["parts"].values()), forward["avg_ms"])
        self.assertAlmostEqual(rows[(2, 2, True)]["avg_ms"], 1)
        back = rows[(2, 0, False)]                              # 上一個循環的最後一步 → 下一個循環的第一步
        self.assertAlmostEqual(back["avg_ms"], 3 + 2)           # 空檔 3 ms，加上擷取內的換頻 2 ms
        self.assertAlmostEqual(back["parts"][EMBEDDED], 2)
        self.assertIsNone(back["repeat_ms"])

    def test_cycle_adds_up(self):
        self.cycle(0.0, 1)
        self.cycle(0.110, 2)
        cycle = self.stats.snapshot()["cycle"]
        self.assertEqual(cycle["count"], 2)
        for row in (cycle["average"], cycle["last"]):
            self.assertAlmostEqual(row["wall_ms"], 110)
            self.assertAlmostEqual(row["receive_ms"], 8 + 40)
            self.assertAlmostEqual(row["wait_ms"], 50)
            self.assertAlmostEqual(row["loss_ms"], 12)
            self.assertAlmostEqual(sum(p["ms"] for p in row["parts"]) + row["other_ms"], 110)
        run = self.stats.runs_since(0)[-1]
        self.assertEqual(run["kind"], "cycle")
        self.assertAlmostEqual(run["receive_ms"] + run["wait_ms"] + run["loss_ms"], run["wall_ms"])

    def test_error_and_reset_break_the_sequence(self):
        self.cycle(0.0, 1)
        self.stats.interrupt()
        self.cycle(5.0, 2)
        self.assertNotIn((2, 0), {(r["from"], r["to"]) for r in self.stats.snapshot()["switches"]})
        self.stats.reset()
        self.assertEqual(self.stats.snapshot()["switches"], [])
        self.assertIsNone(self.stats.snapshot()["cycle"])


class PatrolTest(unittest.TestCase):
    def test_rounds_and_switches(self):
        patrol = PatrolStats()
        t = 0.0
        for seq in range(1, 8):                       # 2425 → 5800 → 2425 …，每張 20 ms，其中 15 ms 在收
            t += 0.020
            patrol.observe(seq, 2425.0 if seq % 2 else 5800.0, t, 0.015,
                           {"rf.retune": 0.001, "rf.drain": 0.003, "rf.capture": 0.015, "acquire.total": 0.019})
        snap = patrol.snapshot()
        rows = {(r["from"], r["to"]): r for r in snap["switches"]}
        self.assertEqual(set(rows), {(2425.0, 5800.0), (5800.0, 2425.0)})
        row = rows[(2425.0, 5800.0)]
        self.assertEqual(row["count"], 3)
        self.assertAlmostEqual(row["avg_ms"], 5)
        self.assertAlmostEqual(row["parts"]["rf.drain"], 3)
        self.assertAlmostEqual(row["parts"]["其他"], 1)
        self.assertEqual(snap["cycle"]["count"], 2)
        average = snap["cycle"]["average"]
        self.assertAlmostEqual(average["wall_ms"], 40)
        self.assertAlmostEqual(average["receive_ms"], 30)
        self.assertAlmostEqual(average["loss_ms"], 10)
        self.assertAlmostEqual(sum(p["ms"] for p in average["parts"]), 40)
        self.assertEqual(len(patrol.rounds_since(0)), 2)

    def test_overlapping_work_never_exceeds_the_loss(self):
        patrol = PatrolStats()
        for seq in (1, 2):                            # 串流不停：轉換時背景仍在收，只漏了 1 ms
            patrol.observe(seq, 2425.0, seq * 0.016, 0.015, {"rf.capture": 0.010, "rf.convert": 0.006})
        row = patrol.snapshot()["switches"][0]
        self.assertAlmostEqual(row["avg_ms"], 1)
        self.assertAlmostEqual(sum(row["parts"].values()), 1)

    def test_interrupted_round_is_dropped(self):
        patrol = PatrolStats()
        patrol.observe(1, 2425.0, 0.02, 0.015, {})
        patrol.interrupt()
        patrol.observe(2, 5800.0, 9.0, 0.015, {})
        self.assertEqual(patrol.snapshot(), {"switches": [], "cycle": None})


class EnvironmentTest(unittest.TestCase):
    STEPS = [{"type": "iq", "inherit": True, "freqs_mhz": [2440.0], "gain_db": 5, "tune": "normal"},
             {"type": "stft", "inherit": True, "freqs_mhz": [5800.0]},
             {"type": "sweep", "inherit": True, "start_mhz": 2400.0, "stop_mhz": 2500.0},
             {"type": "decode", "inherit": True, "wifi_channels": [6]},
             {"type": "iq", "freqs_mhz": [2440.0], "gain_db": 5},
             {"type": "wait", "inherit": True}]

    def chain(self, **rx):
        return validate_chain({"steps": [dict(s) for s in self.STEPS], "rx": rx})

    def test_steps_follow_the_environment(self):
        chain = self.chain(mode="iwave", channel=1, gain_db=33, sample_rate_msps=76.8, bandwidth_mhz=40)
        iq, stft, sweep, decode, own, wait = chain["steps"]
        self.assertEqual([iq[k] for k in ("tune", "antenna", "gain_db", "sample_rate_msps", "bandwidth_mhz")],
                         ["iwave", 1, 33, 76.8, 40])
        self.assertEqual([stft[k] for k in ("tune", "channel", "gain_db", "bandwidth_mhz")], ["iwave", 1, 33, 40])
        self.assertEqual([sweep[k] for k in ("mode", "channel", "gain_db")], ["iwave", 1, 33])
        self.assertEqual([decode[k] for k in ("channel", "gain_db", "bandwidth_mhz")], [1, 33, 40])
        self.assertEqual((own["gain_db"], own["tune"]), (5, "normal"))
        self.assertNotIn("inherit", own)
        self.assertNotIn("inherit", wait)
        self.assertEqual(validate_chain(chain), chain)
        self.assertEqual(self.chain(mode="normal")["steps"][2]["mode"], "plan")

    def test_old_chains_are_unchanged(self):
        chain = validate_chain(DEFAULT_CHAIN)
        self.assertNotIn("rx", chain)
        for step, before in zip(chain["steps"], DEFAULT_CHAIN["steps"]):
            self.assertEqual({k: step[k] for k in before}, before)
            self.assertNotIn("inherit", step)

    def test_refused(self):
        for rx, text in (({"mode": "fast"}, "接收模式"), ({"sample_rate_msps": 20}, "76.8 或 61.44"),
                         ({"mode": "quick", "sample_rate_msps": 76.8}, "最高 61.44"), ({"gain_db": -5}, "增益"),
                         ({"num_transfers": 16}, "小於緩衝區個數"), ({"buffer_size": 5000}, "緩衝區大小"),
                         ({"settle_ms": -1}, "穩定時間")):
            with self.subTest(rx), self.assertRaisesRegex(ValueError, text):
                self.chain(**rx)
        with self.assertRaisesRegex(ValueError, "沒有設定接收環境"):
            validate_chain({"steps": [self.STEPS[0]]})

    def test_drain_follows_the_buffers(self):
        self.assertEqual(drain_samples(1_000_000, 0, 4, 2048), 4 * 2048)

    def test_yolo_settings(self):
        rf = cfg.defaults()["rf"]
        self.assertEqual((rf["antenna"], rf["sample_rate_msps"], rf["bandwidth_mhz"], round(rf["capture_ms"], 6), rf["settle_ms"]),
                         (0, 61.44, 50.0, 15.36, 10.0))
        new, changed = cfg.merge_settings(cfg.defaults(), {"rf": {"sample_rate_msps": 30.72, "bandwidth_mhz": 25, "antenna": 1}})
        self.assertTrue(cfg.needs_restart(changed))
        self.assertEqual(new["rf"]["antenna"], 1)
        for patch, text in (({"bandwidth_mhz": 56, "sample_rate_msps": 20}, "不能大於取樣率"), ({"sample_rate_msps": 76.8}, "最高 61.44"),
                            ({"receive_mode": "iwave", "sample_rate_msps": 60}, "只能是 76.8"), ({"num_buffers": 8}, "小於緩衝區個數"),
                            ({"sample_rate_msps": 0.521, "bandwidth_mhz": 0.5, "capture_ms": 0.5}, "樣本數")):
            with self.subTest(patch), self.assertRaisesRegex(cfg.SettingsError, text):
                cfg.merge_settings(cfg.defaults(), {"rf": patch})


class SessionPerfTest(unittest.TestCase):
    def run_chain(self, device=FakeDevice, **extra):
        session = Session("abc", device)
        self.addCleanup(session.close)
        saved = []
        session.on_finish = saved.append
        session.host_usage = lambda start, end: {"cpu": {"avg": 1, "max": 2}}
        steps = [{"type": "iq", "enabled": True, "freqs_mhz": [2440.0], "duration_ms": 1, "repeats": 2},
                 {"type": "sweep", "enabled": True, "mode": "quick", "start_mhz": 2400.0, "stop_mhz": 2500.0, "sweeps": 2}]
        session.start(validate_chain({"loops": 3, "steps": steps, **extra}))
        session._thread.join(20)
        return session, saved

    def test_summary_has_switches_cycle_and_host(self):
        session, saved = self.run_chain()
        live = session.live(0, 0, None, None, None, 100, runs_since=0)
        pairs = {(r["from"], r["to"], r["same_run"]): r["count"] for r in live["stats"]["switches"]}
        self.assertEqual(pairs, {(0, 0, True): 3, (0, 1, False): 3, (1, 1, True): 3, (1, 0, False): 2})
        self.assertEqual(live["stats"]["cycle"]["count"], 3)
        self.assertEqual([(i["level"], i["count"]) for i in live["issues"]], [("warning", 6)])   # 替身的 IQ 全是零
        for key in ("switches", "cycle", "issues", "host"):
            self.assertIn(key, saved[0])

    def test_stream_options_reach_the_device(self):
        seen = []

        class Device(FakeDevice):
            def set_stream_options(self, options):
                seen.append(options)

        self.run_chain(Device)
        self.run_chain(Device, rx={"mode": "normal", "settle_ms": 5})
        self.assertIsNone(seen[0])
        self.assertEqual(seen[1], {**receive.DEFAULT_STREAM, "settle_ms": 5.0})

    def test_similar_problems_are_merged(self):
        session, _ = self.run_chain()
        session.log("warning", "步驟 1 掉樣本 3 次，2440 MHz")
        session.log("error", "失敗")
        session.log("warning", "步驟 1 掉樣本 12 次，5,800 MHz")
        self.assertEqual([(i["level"], i["count"], i["message"]) for i in session.issues()[:2]],
                         [("warning", 2, "步驟 1 掉樣本 12 次，5,800 MHz"), ("error", 1, "失敗")])


class LoadRecorderTest(unittest.TestCase):
    def test_background_samples(self):
        recorder = system.LoadRecorder(lambda: {"rfic": 41.0}, interval=0.02)
        self.addCleanup(recorder.close)
        start = time.time()
        time.sleep(0.2)
        samples = recorder.since(start)
        self.assertGreater(len(samples), 2)
        self.assertEqual(recorder.since(samples[-1]["t"] + 60), [])
        self.assertEqual(recorder.usage(start, None)["rfic"], {"avg": 41.0, "max": 41.0})
        self.assertIsNone(recorder.usage(start - 20, start - 10))


if __name__ == "__main__":
    unittest.main()
