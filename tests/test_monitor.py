"""不需要硬體的測試：python3 -m unittest -v"""

import base64
import enum
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

import numpy as np

from bladerf_monitor import bench
from bladerf_monitor import device as device_module
from bladerf_monitor import dsp, fpga, library
from bladerf_monitor.chain import DEFAULT_CHAIN, DEFAULT_IWAVE_CHAIN, DEFAULT_STFT_CHAIN, validate_chain
from bladerf_monitor.decode import DECODE_BANDS, LEGACY_BANDS, DecodeCollector, DecodeLog, describe_frame
from bladerf_monitor.device import capture_samples, drain_samples, grid_los_for, stft_frames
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


# ── bladerf.iwave_rx 的替身：只有 Monitor 用到的部分 ──
class Source(enum.IntEnum):
    DJI = 0
    WIFI_DSSS = 1
    WIFI_OFDM = 2


class Phy(enum.IntEnum):
    WIFI_DSSS = 0
    WIFI_OFDM = 1


class OfdmCode(enum.IntEnum):
    OK = 0
    NO_LTF = 2


class OdidHas(enum.IntFlag):
    BASIC_ID = 1
    LOCATION = 2


@dataclass
class Status:
    source: Source
    wifi_channel: int
    a: int
    b: int
    c: int
    dji_channel: int = -1
    channel_hz: int = 0
    antenna: int = 0
    time_s: float = 0.0


@dataclass
class WifiFrame:
    phy: Phy
    wifi_channel: int
    psdu: bytes
    time_s: float = 0.0
    antenna: int = 0


@dataclass
class OdidRecord:
    present: OdidHas = OdidHas.BASIC_ID
    address: bytes = bytes(6)
    serial: str = "SN1"
    lat_deg: float = float("nan")


@dataclass
class OdidEvent:
    record: OdidRecord = field(default_factory=OdidRecord)
    time_s: float = 0.0


@dataclass
class DecodeStats:
    ofdm_windows: int = 0
    ofdm_results: dict = field(default_factory=lambda: {OfdmCode.OK: 0, OfdmCode.NO_LTF: 0})
    stream_bytes: int = 1_000_000
    resync_words: int = 0
    wifi_dsss_frames: int = 0
    ofdm_windows_incomplete: int = 0
    ofdm_windows_short: int = 0
    ofdm_windows_dropped: int = 0
    dji_packets: int = 0
    dji_decoded: int = 0
    dji_decode_dropped: int = 0
    odid_records: int = 0
    cancelled: bool = False


def beacon(ssid=b"AP"):
    return (bytes([0x80, 0, 0, 0]) + b"\xff" * 6 + bytes.fromhex("0a0b0c0d0e0f") * 2 + bytes(2) + bytes(12)
            + bytes([0, len(ssid)]) + ssid + bytes(4))


def decode_step(**changes):
    return validate_chain({"steps": [{"type": "decode", "band": "2.4", "wifi_channels": [1, 6],
                                      "dwell_ms": 100, **changes}]})["steps"][0]


class FakeIwaveDevice(FakeDevice):
    """會解碼的替身：每次停留回報一個帶 OpenDroneID 的 beacon。"""

    def __init__(self, serial):
        super().__init__(serial)
        self.cancelled = threading.Event()

    def open_iwave(self, timer):
        pass

    def decode(self, step, on_event, timer):
        on_event(WifiFrame(Phy.WIFI_DSSS, 6, beacon()))
        on_event(OdidEvent())
        on_event(Status(Source.WIFI_DSSS, 6, 30, 20, 1))
        on_event(Status(Source.WIFI_OFDM, 6, 900, 44, 0))
        cancelled = self.cancelled.wait(step["dwell_ms"] / 1e3)
        return DecodeStats(ofdm_windows=300, ofdm_results={OfdmCode.OK: 1, OfdmCode.NO_LTF: 199},
                           ofdm_windows_short=100, odid_records=1, wifi_dsss_frames=1, cancelled=cancelled)

    def capture_iq_iwave(self, freq, bandwidth_mhz, gain, count, timer, antenna=2, sample_rate=76_800_000):
        # 和 libbladeRF 一樣：只收一支是 int16（12 位元），兩支是 int8；兩種都是滿刻度的一半
        with timer("IQ 擷取（含換頻）"):
            iq = np.full((count, 2), 64, np.int8) if antenna == 2 else np.full((count, 2), 1024, np.int16)
        return (iq if antenna != 1 else None, iq if antenna != 0 else None,
                mock.Mock(num_samples=count, overrun=False, sample_bits=8 if antenna == 2 else 12))

    def cancel(self):
        self.cancelled.set()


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

    def stft_codes(self, x):
        """照 iWaveRx.h 的定義，由取樣值算出 FPGA 會送的 16 位元對數碼；db_offset 取 100。"""
        window = np.kaiser(384, 5)
        blocks = np.lib.stride_tricks.sliding_window_view(x, 384)[::268] * window
        power = np.abs(np.fft.fftshift(np.fft.fft(blocks, 512), axes=1)[:, 48:464]) ** 2
        db_value = 10 * np.log10(power / (384 * np.square(window).sum()) + 1e-30)
        return np.clip(np.round((db_value + 100) * 1024 / (10 * np.log10(2))), 0, 65535).astype(np.uint16)

    def test_stft_image_uses_the_same_scale_as_iq(self):
        bins = self.stft_codes(0.5 * np.exp(2j * np.pi * 50 / 512 * np.arange(268 * 600)))   # 中心 + 50 格
        clip = np.zeros(len(bins), np.uint16)
        clip[0] = 536
        out = dsp.stft_image(bins, clip, 100.0)
        self.assertEqual((out["rows"], out["cols"]), (256, 416))
        spectrum = db(out["spectrum"])
        self.assertEqual(int(spectrum.argmax()), 208 + 50)
        self.assertAlmostEqual(spectrum.max(), -6.0, delta=0.6)
        self.assertAlmostEqual(out["peak_dbfs"], -6.0, delta=0.1)
        self.assertAlmostEqual(out["rms_dbfs"], -6.0, delta=0.1)
        self.assertAlmostEqual(out["clip_pct"], 100 / len(bins))

    def test_stft_noise_power_and_empty_codes(self):
        rng = np.random.default_rng(1)
        x = (rng.normal(size=268 * 600) + 1j * rng.normal(size=268 * 600)) * 0.01 / np.sqrt(2)
        bins = self.stft_codes(x)
        out = dsp.stft_image(bins, np.zeros(len(bins), np.uint16), 100.0)
        self.assertAlmostEqual(out["rms_dbfs"], -40 + 10 * np.log10(416 / 512), delta=0.2)   # 只含送出的格子
        out = dsp.stft_image(np.zeros((3, 416), np.uint16), np.zeros(3, np.uint16), 100.0)   # 碼 0 是沒有功率
        self.assertEqual(db(out["image"]).max(), dsp.DB_FLOOR)
        json.dumps(out, allow_nan=False)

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


class StftChainTest(unittest.TestCase):
    def test_step(self):
        step = validate_chain({"steps": [{"type": "stft", "freqs_mhz": [2440]}]})["steps"][0]
        self.assertEqual((step["channel"], step["gain_db"], step["repeats"]), (0, 40, 1))
        self.assertEqual(stft_frames(step["duration_ms"]), 3514)   # 與 libbladeRF 的預設相同
        validate_chain(DEFAULT_STFT_CHAIN)
        for bad in ({"channel": 2}, {"gain_db": 61}, {"freqs_mhz": []}, {"freqs_mhz": [60]}, {"duration_ms": 1000}):
            with self.assertRaises(ValueError, msg=bad):
                validate_chain({"steps": [{"type": "stft", "freqs_mhz": [2440], **bad}]})


class IqAntennaChainTest(unittest.TestCase):
    def test_saved_steps_without_antenna_keep_both(self):
        step = validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "channel": 0}]})["steps"][0]
        self.assertEqual(step["antenna"], 2)
        self.assertEqual(validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440],
                                                    "antenna": 1}]})["steps"][0]["antenna"], 1)
        with self.assertRaisesRegex(ValueError, "天線"):
            validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "antenna": 3}]})

    def test_iwave_rate_is_one_of_two(self):
        def rate(tune, **step):
            return validate_chain({"steps": [{"type": "iq", "tune": tune, "freqs_mhz": [2440], **step}]})["steps"][0]["sample_rate_msps"]

        self.assertEqual(rate("iwave"), 76.8)
        self.assertEqual(rate("iwave", sample_rate_msps=61.44), 61.44)
        self.assertEqual(rate("quick", sample_rate_msps=30.72), 30.72)
        for bad in (30.72, "61.44", None):
            with self.assertRaisesRegex(ValueError, "iWaveRx 的取樣率", msg=bad):
                rate("iwave", sample_rate_msps=bad)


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


    def test_decode_speeds(self):
        stats = Stats()
        counts = dict.fromkeys(("ofdm_ok", "ofdm_incomplete", "ofdm_overflow", "dsss_frames", "odid",
                                "resync_words"), 0)
        stats.add_step_run(0, 0.6, kind="decode", dwells=1, dwell_s=0.5, cpu_s=0.3, stream_bytes=5e6,
                           ofdm_windows=200, ofdm_decoded=150, ofdm_dropped=10, dsss_sfd=50,
                           dsss_fcs_ok=20, **counts)
        speeds = stats.snapshot()["kinds"]["decode"]
        for key, value in (("windows_per_s", 400), ("decoded_per_s", 300), ("dropped_pct", 5),
                           ("extra_ms", 100), ("cpu_pct", 50), ("stream_mb_s", 10), ("fcs_ok_per_s", 40)):
            self.assertAlmostEqual(speeds[key], value, msg=key)
        self.assertFalse([k for k in speeds if k.startswith("dji")])   # 沒收 DJI 不能寫成 0 個
        # 同類型合計只加有收 DJI 的步驟；收了但沒有封包才是 0
        amounts = dict(dwells=1, dwell_s=0.5, cpu_s=0.3, stream_bytes=5e6, ofdm_windows=0, ofdm_decoded=0,
                       ofdm_dropped=0, dsss_sfd=0, dsss_fcs_ok=0, **counts)
        stats.add_step_run(1, 0.6, kind="decode", dji_packets=5, dji_decoded=3, dji_dropped=1, **amounts)
        stats.add_step_run(1, 0.6, kind="decode", dji_packets=2, dji_decoded=1, dji_dropped=0, **amounts)
        stats.add_step_run(2, 0.6, kind="decode", dji_packets=0, dji_decoded=0, dji_dropped=0, **amounts)
        snap = stats.snapshot()
        dji = lambda row: [row.get(k) for k in ("dji_packets", "dji_decoded", "dji_dropped")]
        self.assertEqual(dji(snap["steps"]["0"]), [None] * 3)
        self.assertEqual(dji(snap["steps"]["1"]), [7, 4, 1])
        self.assertEqual(dji(snap["steps"]["2"]), [0, 0, 0])
        self.assertEqual(dji(snap["kinds"]["decode"]), [7, 4, 1])


class DecodeTest(unittest.TestCase):
    def test_step_validation(self):
        self.assertEqual(validate_chain(DEFAULT_IWAVE_CHAIN)["steps"][2]["wifi_channels"], [6])
        self.assertEqual(decode_step(wifi_channels=[11, 1])["wifi_channels"], [11, 1])  # 順序不變
        for changes in ({"band": "9"}, {"wifi_channels": []}, {"wifi_channels": [1, 1]},
                        {"wifi_channels": [1, 2, 3, 4]}, {"wifi_channels": [149]}, {"gain_db": -1},
                        {"band": "5.8", "wifi_channels": [149], "dsss": True}, {"channel": 2},
                        {"band": "5.8v", "wifi_channels": [153], "dsss": False}, {"band": "5.1", "wifi_channels": [36], "dsss": False, "dji": True},
                        {"dsss": False, "ofdm": False}, {"dwell_ms": 10_001}):
            with self.assertRaises(ValueError, msg=changes):
                decode_step(**changes)

    def test_frame_summary(self):
        out = describe_frame(beacon(b"home"))
        self.assertEqual((out["kind"], out["ssid"], out["source"]), ("Beacon", "home", "0a:0b:0c:0d:0e:0f"))
        self.assertEqual(describe_frame(beacon(bytes(4)))["ssid"], "")   # 隱藏的 SSID
        self.assertIsNone(describe_frame(b"\x80")["kind"])
        self.assertIsNone(describe_frame(beacon()[:30])["ssid"])         # 截斷的 IE 不能出錯

    def finish(self, step, statuses, **stats):
        collector = DecodeCollector(step)
        for status in statuses:
            collector.on_event(status)
        return collector.finish(DecodeStats(**stats), 0.12, 0.03)

    def test_wrapped_window_counter(self):
        rows = [Status(Source.WIFI_OFDM, channel, 900, 100, 0) for channel in (1, 6)]
        self.assertFalse(self.finish(decode_step(), rows, ofdm_windows=200)["wrapped"])
        self.assertTrue(self.finish(decode_step(), rows, ofdm_windows=456)["wrapped"])
        # 只有一個接收器時，主機收到的數字就是它的，不必標示下限
        single = self.finish(decode_step(wifi_channels=[1]), rows[:1], ofdm_windows=356)
        self.assertFalse(single["wrapped"])
        self.assertEqual(single["wifi"][0]["ofdm"]["windows"], 356)

    def test_log_accumulates_and_numbers_frames(self):
        log, step = DecodeLog(), decode_step()
        for _ in range(2):
            dwell = self.finish(step, [Status(Source.WIFI_DSSS, 1, 5, 3, 0)], ofdm_windows=0)
            log.add(0, step, dwell, [{"type": "wifi"}])
        snap = log.snapshot()
        self.assertEqual(snap["steps"][0]["wifi"][0]["dsss"]["sfd"], 10)
        self.assertEqual([f["seq"] for f in snap["frames"]], [1, 2])
        self.assertEqual(len(log.snapshot(1)["frames"]), 1)
        log.reset()
        self.assertEqual(log.snapshot(), {"steps": [], "targets": [], "frames": [], "frame_seq": 2})


class TargetTest(unittest.TestCase):
    """解出的 frame 併成一架一列的目標。"""

    def add(self, log, *frames):
        step = decode_step(dji=True)
        dwell = DecodeCollector(step).finish(DecodeStats(), 0.12, 0.03)
        log.add(0, step, dwell, [{"antenna": 0, **f} for f in frames])

    def wifi(self, t, source, odid, phy="dsss"):
        return {"type": "wifi", "t": t, "phy": phy, "channel": 6, "source": source, "odid": odid}

    def dji(self, t, aircraft_id, valid=True, crc24_ok=True, score=0.9):
        return {"type": "dji", "t": t, "air_s": t, "phy": "dji", "channel": 1, "mhz": 2429.5, "valid": valid,
                "crc24_ok": crc24_ok, "score": score, "aircraft_id": aircraft_id}

    def blank(self, t, **changes):
        return self.dji(t, "", valid=False, **changes)

    def test_partial_messages_are_merged(self):
        log = DecodeLog()
        self.add(log, self.wifi(1, "aa", {"serial": "SN1", "lat_deg": 24.1, "lon_deg": 120.6}),
                 self.dji(2, "1581F"), self.wifi(3, "aa", {"serial": None, "lat_deg": 24.2, "lon_deg": 120.7}, "ofdm"))
        targets = log.snapshot()["targets"]
        self.assertEqual([(t["id"], t["count"], t["t"]) for t in targets], [("SN1", 2, 3), ("1581F", 1, 2)])
        self.assertEqual((targets[0]["odid"]["lat_deg"], targets[0]["phy"]), (24.2, "ofdm"))

    def test_average_rate_counts_listening_time_since_first_seen(self):
        log = DecodeLog()
        self.add(log)                                                       # 每次停留 0.1 秒
        self.add(log, *(self.wifi(1, "aa", {"serial": "SN1"}) for _ in range(3)))
        self.assertAlmostEqual(log.snapshot()["targets"][0]["per_s"], 30)   # 出現之前的停留不算
        self.add(log)
        self.assertAlmostEqual(log.snapshot()["targets"][0]["per_s"], 15)   # 之後沒收到的停留要算

    def test_silent_target_is_lost_until_heard_again(self):
        log, lost = DecodeLog(), lambda: log.snapshot()["targets"][0]["lost"]
        self.add(log, self.wifi(1, "aa", {"serial": "SN1"}))
        for _ in range(99):     # 每次停留 0.1 秒
            self.add(log)
        self.assertFalse(lost())
        self.add(log)
        self.add(log)
        self.assertTrue(lost())
        self.add(log, self.wifi(2, "aa", {"serial": "SN1"}))
        self.assertFalse(lost())

    def test_only_drones_are_targets(self):
        log = DecodeLog()
        self.add(log, self.wifi(1, "router", None), self.dji(2, "", valid=False, crc24_ok=False, score=0.12))
        snap = log.snapshot()
        self.assertEqual((snap["targets"], len(snap["frames"])), ([], 2))

    def test_dji_without_an_id_shares_one_row(self):
        log = DecodeLog()
        self.add(log, self.dji(1, "", valid=False), self.dji(2, "INFP:c607469f"),
                 self.dji(3, "", valid=False, crc24_ok=False, score=0.3), self.dji(4, ""),
                 self.dji(5, "", valid=False, crc24_ok=False, score=0.2))   # 誤觸發不算
        self.assertEqual([(t["id"], t["count"], t.get("intact"), t["t"]) for t in log.snapshot()["targets"]],
                         [(None, 3, 2, 4), ("c607469f", 1, None, 2)])

    def test_dji_without_an_id_are_told_apart_by_transmit_time(self):
        log = DecodeLog()
        for i in range(6):      # 每架每 0.64 秒送一次；實測基準約差 4 ms
            t, jitter = 1000 + 0.64 * i, 0.004 * (-1) ** i
            self.add(log, self.blank(t + 0.170 + jitter), self.blank(t + 0.529 - jitter), self.dji(t + 0.571, "INFP:d90f32e5"))
        self.assertEqual([(t["id"], t.get("unknown"), t["count"], t.get("intact")) for t in log.snapshot()["targets"]],
                         [("d90f32e5", None, 6, None), (None, 1, 6, 6), (None, 2, 6, 6)])
        self.assertAlmostEqual(log.snapshot()["targets"][1]["per_s"], 10)      # 從第一筆算起，每次停留 0.1 秒
        log.reset()
        self.add(log, self.blank(2000), self.blank(2000.64))
        self.assertEqual([t["unknown"] for t in log.snapshot()["targets"]], [1])

    def test_transmit_time_follows_clock_drift(self):
        log = DecodeLog()
        self.add(log, *(self.blank(1000 + 0.6405 * i) for i in range(400)))     # 累計偏移 0.2 秒
        self.assertEqual([(t["unknown"], t["count"]) for t in log.snapshot()["targets"]], [(1, 400)])

    def test_transmit_time_wraps_around(self):
        log = DecodeLog()
        self.add(log, *(self.blank(0.64 * i + (0.003 if i % 2 else -0.003)) for i in range(1, 9)))
        self.assertEqual([(t["unknown"], t["count"]) for t in log.snapshot()["targets"]], [(1, 8)])

    def test_unknown_dji_needs_a_second_packet(self):
        log = DecodeLog()
        self.add(log, self.blank(10.0), self.blank(10.0), self.blank(10.1), self.blank(10.3))   # 前兩筆是兩支天線收到的同一個封包
        self.assertEqual([(t.get("unknown"), t["count"]) for t in log.snapshot()["targets"]], [(None, 4)])
        self.add(log, self.blank(10.64))
        self.assertEqual([(t.get("unknown"), t["count"], t["intact"]) for t in log.snapshot()["targets"]], [(None, 2, 2), (1, 3, 3)])

    def test_undecodable_dji_joins_the_drone_sending_at_that_time(self):
        log, weak = DecodeLog(), {"crc24_ok": False, "score": 0.3}
        self.add(log, self.dji(10, "INFP:d90f32e5"), self.blank(10.2), self.blank(10.84),
                 self.blank(10.64, **weak), self.blank(11.48, **weak), self.blank(11.6, **weak))
        named, unknown, rest = log.snapshot()["targets"]
        self.assertEqual((named["id"], named["encrypted"], named["count"], named["undecoded"]), ("d90f32e5", True, 2, 1))
        self.assertEqual((unknown["unknown"], unknown["count"], unknown["intact"]), (1, 3, 2))
        self.assertEqual((rest.get("unknown"), rest["count"], rest.get("intact", 0)), (None, 1, 0))

    def test_noise_does_not_become_an_unknown_dji(self):
        log = DecodeLog()
        self.add(log, *(self.blank(10 + 0.64 * i, score=0.2) for i in range(3)))   # 內容全 0 時 CRC24 一定通過
        self.assertEqual([t.get("unknown") for t in log.snapshot()["targets"]], [None])

    def test_transmit_time_uses_the_quickest_event(self):
        collector = DecodeCollector(decode_step(dji=True))
        def dji(time_s):
            event = type("DjiDecoded", (), {})()
            event.antenna, event.time_s, event.dji_channel, event.channel_hz = 0, time_s, 1, 2_429_500_000
            event.result = mock.Mock(valid=False, crc24_ok=True, zc600_score=0.95, aircraft_id="")
            return event
        events = ((100.250, dji(0.10)), (100.300, dji(0.25)), (100.520, Status(Source.DJI, 0, 1, 1, 0, time_s=0.5)))
        for now, event in events:
            with mock.patch("bladerf_monitor.decode.time.time", return_value=now):
                collector.on_event(event)
        collector.finish(DecodeStats(), 0.52, 0.1)
        self.assertEqual([round(f["air_s"], 6) for f in collector.frames], [100.12, 100.27])

    def test_encrypted_dji_kinds_share_one_row(self):
        log = DecodeLog()
        self.add(log, self.dji(1, "INFP:c607469f"), self.dji(2, "CRYP:c607469f"), self.dji(3, "INFP:8417d66f"),
                 self.dji(4, "1581F4AB"))
        snap = log.snapshot()
        self.assertEqual([(t["id"], t["count"], t["encrypted"]) for t in snap["targets"]],
                         [("c607469f", 2, True), ("8417d66f", 1, True), ("1581F4AB", 1, False)])
        self.assertEqual(snap["frames"][1]["aircraft_id"], "CRYP:c607469f")
        self.add(log, self.dji(5, "CRYP:c607469f"))
        self.assertEqual([t.get("kinds") for t in snap["targets"]],     # 快照不受之後收到的影響
                         [{"INFP": {"count": 1, "t": 1}, "CRYP": {"count": 1, "t": 2}},
                          {"INFP": {"count": 1, "t": 3}, "CRYP": {"count": 0, "t": None}}, None])
        self.assertEqual(log.snapshot()["targets"][0]["kinds"]["CRYP"], {"count": 2, "t": 5})

    def test_failed_dji_event_becomes_a_frame(self):
        event = type("DjiDecoded", (), {})()
        event.antenna, event.time_s, event.dji_channel, event.channel_hz = 0, 0.1, 1, 2_429_500_000
        event.result = mock.Mock(valid=False, crc24_ok=True, zc600_score=0.95, aircraft_id="")
        collector = DecodeCollector(decode_step(dji=True))
        collector.on_event(event)
        log = DecodeLog()
        self.add(log, *collector.frames)
        self.assertEqual([(t["id"], t["intact"], t["mhz"]) for t in log.snapshot()["targets"]], [(None, 1, 2429.5)])

    def test_targets_outlive_their_frames_but_are_bounded(self):
        log = DecodeLog()
        self.add(log, self.wifi(0, "first", {"serial": "A"}), *(self.wifi(1, "router", None) for _ in range(400)))
        self.assertEqual([t["id"] for t in log.snapshot()["targets"]], ["A"])   # frame 只留 300 筆
        self.add(log, *(self.wifi(2, f"m{i}", {"serial": str(i)}) for i in range(100)))
        targets = log.snapshot()["targets"]
        self.assertEqual((len(targets), targets[0]["id"], targets[-1]["id"]), (100, "0", "99"))

    def test_rows_keep_their_place(self):
        log, ids = DecodeLog(), lambda: [t["id"] for t in log.snapshot()["targets"]]
        self.add(log, self.wifi(1, "aa", {"serial": "A"}), self.wifi(2, "bb", {"serial": "B"}))
        self.add(log, self.wifi(3, "bb", {"serial": "B"}), self.wifi(4, "aa", {"serial": "A"}), self.dji(5, "C"))
        self.assertEqual(ids(), ["A", "B", "C"])
        self.add(log, *(self.wifi(6, f"m{i}", {"serial": str(i)}) for i in range(98)))
        self.assertEqual(ids()[:3], ["A", "C", "0"])    # 滿了移除最久沒收到的 B，不是最早出現的 A


class FpgaTableTest(unittest.TestCase):
    def test_blocks_add_up_to_the_total(self):
        table = fpga.load_table()
        for image in table["images"]:
            size = table["devices"][image["size"]]
            for key in ("alm", "m10k", "dsp"):
                self.assertLessEqual(image["used"][key], size[key], image["id"])
                if image["blocks"]:
                    self.assertAlmostEqual(sum(b[key] for b in image["blocks"]), image["used"][key],
                                           delta=1, msg=(image["id"], key))

    def test_identification(self):
        table = fpga.load_table()

        def found(size, wifi, points):
            return fpga.candidates(table, size, {"image_wifi": wifi, "fft_points": points})
        self.assertEqual(found(49, 3, 1024), ["v1.4.0-xA4", "v1.3.0-xA4"])  # 能力位元相同
        self.assertEqual(found(49, 2, 256), ["v1.1.0-xA4"])
        self.assertEqual(found(301, 1, 1024), ["v1.0.0-xA9"])
        self.assertEqual(found(49, 4, 1024), [])      # 沒看過的影像不猜
        self.assertEqual(fpga.candidates(table, 49, None), [])
        stft = {"image_stft": True, "image_wifi": 0, "fft_points": None}
        self.assertEqual(fpga.candidates(table, 49, stft), ["v1.0.3-xA4"])
        self.assertEqual(fpga.candidates(table, 49, {**stft, "caps": 0x50128}), ["v1.0.4-xA4"])
        self.assertEqual(fpga.candidates(table, 301, stft), [])


    def test_reported_product_version_is_exact(self):
        """v1.5.0 起（與換檔後的 v1.1.0 到 v1.4.0）直接回報產品版本；沒看過的版本不猜。"""
        table = fpga.load_table()
        three = {"image_wifi": 3, "fft_points": 1024, "image_stft": False, "caps": 0xA611F}
        self.assertEqual(fpga.candidates(table, 49, three, "1.3.0"), ["v1.3.0-xA4"])
        self.assertEqual(fpga.candidates(table, 49, None, "1.6.1"), ["v1.6.1-xA4"])
        self.assertEqual(fpga.candidates(table, 49, three, "1.9.0"), [])
        for platform in ("0.16.0-S.2", "0.16.102"):
            self.assertEqual(fpga.candidates(table, 49, three, platform), ["v1.4.0-xA4", "v1.3.0-xA4"])

    def test_kinds(self):
        def iwave(caps):
            return {"caps": caps, "image_stft": caps & 9 == 8}
        for args, expected in (((iwave(0), "0.16.0-S.2", False), ["hosted"]), ((None, "0.16.0-S.2", False), ["hosted"]),
                               ((None, "0.16.0-S.2", None), []), ((iwave(0x50108), "0.16.0-S.2", False), ["stft"]),
                               ((iwave(0xA611F), "0.16.0-S.2", True), ["iwave"]), ((iwave(0x6107), "0.16.0-S.1", True), ["sweep"]),
                               ((iwave(0x6107), "0.16.0-S.2", True), ["iwave", "sweep"]), ((None, "1.6.1", True), ["iwave"])):
            self.assertEqual(fpga.kinds(*args), expected, args)


class BenchTest(unittest.TestCase):
    def test_runs_and_checks_results(self):
        with np.load(bench.VECTORS_PATH) as data:
            expected = {w.tobytes(): (c, p) for w, c, p in
                        zip(data["windows"], data["expected"].tolist(), data["psdu"].tolist())}
        api = mock.MagicMock()

        def decode(window):
            code, psdu = expected[window.tobytes()]
            result = mock.Mock(psdu=bytes.fromhex(psdu) or None)
            result.code.name = code.upper()
            return result
        api.ofdm_decode_window.side_effect = decode
        with mock.patch.object(bench, "WINDOW_PASSES", 2), mock.patch.object(bench, "REPLAY_PASSES", 2):
            result = bench.run(api)
        self.assertEqual((result["matched"], result["windows"]), (53, 53))
        self.assertEqual(sum(c["calls"] for c in result["codes"].values()), 106)
        self.assertEqual([r["frames_ok"] for r in result["replays"]], [0, 0])   # 沒解出來要看得出來
        json.dumps(result, allow_nan=False)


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


class IwaveDeviceTest(unittest.TestCase):
    """iWaveRx 與一般 libbladeRF 之間的切換（假的 handle 與 iwave_rx）。"""

    def setUp(self):
        RfCacheTest.setUp(self)
        self.rx = mock.MagicMock()
        self.rx.IWaveRxError = type("IWaveRxError", (Exception,), {"code": None})
        self.rx.check_fpga.return_value = mock.Mock(sweep_caps=0xA611F, supported=True, has_sweep=True,
                                                    tx_removed=True)
        patcher = mock.patch.object(device_module, "iwave_rx", self.rx)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handle.get_fpga_size.return_value = 49
        self.dev._iwave_info = self.dev.iwave_info()
        self.timer = lambda name: mock.MagicMock()

    def test_capabilities(self):
        info = self.dev.iwave_info()
        self.assertEqual((info["image_wifi"], info["library_wifi"], info["fft_points"]), (3, 3, 1024))
        self.assertNotIn("2.4all", info["bands"])
        self.rx.check_fpga.return_value.sweep_caps = 0x8410F
        self.assertEqual((self.dev.iwave_info()["image_wifi"], self.dev.iwave_info()["fft_points"]), (2, 256))
        self.rx.check_fpga.return_value.sweep_caps = 0x6107
        self.assertEqual((self.dev.iwave_info()["image_wifi"], self.dev.iwave_info()["fft_points"]), (1, 1024))

    def test_unsupported_steps_are_rejected_before_start(self):
        self.dev.check_steps([decode_step(wifi_channels=[1, 6, 11])])
        self.dev._iwave_info["wifi_channels"] = 2
        with self.assertRaisesRegex(ValueError, "2 個 Wi-Fi"):
            self.dev.check_steps([decode_step(wifi_channels=[1, 6, 11])])
        with self.assertRaisesRegex(ValueError, "xA9"):
            self.dev.check_steps([decode_step(band="2.4all")])
        self.dev.check_steps(DEFAULT_CHAIN["steps"])
        self.dev._has_profile_sweep = False
        with self.assertRaisesRegex(ValueError, "quick tune sweep"):
            self.dev.check_steps(DEFAULT_CHAIN["steps"])
        self.dev._iwave_info = None
        with self.assertRaisesRegex(ValueError, "iWaveRx 介面"):
            self.dev.check_steps([decode_step()])

    def test_switching_drops_the_other_sides_state(self):
        RfCacheTest.run_sweep(self, "plan")
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.assertIsNone(self.dev._plan)
        receiver = self.rx.Receiver.return_value
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.assertEqual((self.rx.Receiver.call_count, receiver.begin_iq.call_count), (1, 1))
        RfCacheTest.run_sweep(self, "plan")
        receiver.close.assert_called_once()
        self.assertEqual(self.handle.sweep_plan.call_count, 2)

    def test_iq_and_decode_use_their_own_bandwidth(self):
        receiver = self.rx.Receiver.return_value
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.dev.decode(decode_step(bandwidth_mhz=18), None, self.timer)
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        calls = [(name, *args) for name, args, _ in receiver.method_calls if name in ("set_bandwidth", "begin_iq", "decode")]
        self.assertEqual([c[:2] if c[0] == "set_bandwidth" else c[0] for c in calls],
                         [("set_bandwidth", 56_000_000), "begin_iq", ("set_bandwidth", 18_000_000), "decode",
                          ("set_bandwidth", 56_000_000), "begin_iq"])

    def test_bandwidths_are_calibrated_before_the_first_loop(self):
        receiver = self.rx.Receiver.return_value
        steps = validate_chain({"steps": [
            {"type": "iq", "tune": "iwave", "freqs_mhz": [2440]},
            {"type": "decode", "band": "2.4", "wifi_channels": [6], "bandwidth_mhz": 18},
            {"type": "decode", "band": "2.4", "wifi_channels": [6], "bandwidth_mhz": 18}]})["steps"]
        self.dev.prepare(steps, self.timer)
        receiver.set_bandwidth.assert_called_once_with(18_000_000)   # 56 MHz 是預設值，不用另外校正
        receiver.end_iq.assert_called_once()

    def test_library_without_bandwidth_control(self):
        self.rx.Receiver = mock.Mock(spec=["return_value"])
        receiver = self.rx.Receiver.return_value = mock.MagicMock()
        self.dev._iwave_info = self.dev.iwave_info()
        self.dev.check_steps([decode_step()])
        with self.assertRaisesRegex(ValueError, "不能改 iWaveRx 的頻寬"):
            self.dev.check_steps([decode_step(bandwidth_mhz=18)])
        self.dev.decode(decode_step(), None, self.timer)
        receiver.set_bandwidth.assert_not_called()

    def test_iq_antenna_reaches_the_library(self):
        receiver = self.rx.Receiver.return_value
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.assertNotIn("antenna", receiver.capture_iq.call_args.kwargs)   # 舊版 binding 沒有這個參數
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer, 1)
        self.assertEqual(receiver.capture_iq.call_args.kwargs["antenna"], self.rx.Antenna.return_value)
        self.rx.Antenna.assert_called_with(1)

    def test_library_without_iq_antenna(self):
        def old_capture_iq(self, centre_hz, gain_db=None, num_samples=None, timeout_ms=None):
            pass

        def new_capture_iq(self, centre_hz, gain_db=None, num_samples=None, timeout_ms=None, antenna=None):
            pass

        one = validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "antenna": 0}]})["steps"]
        both = validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440]}]})["steps"]
        self.rx.Receiver = type("Receiver", (), {"capture_iq": old_capture_iq, "set_bandwidth": None})
        self.dev._iwave_info = self.dev.iwave_info()
        self.assertFalse(self.dev._iwave_info["iq_antenna"])
        self.dev.check_steps(both)
        with self.assertRaisesRegex(ValueError, "只能兩支天線"):
            self.dev.check_steps(one)
        self.rx.Receiver = type("Receiver", (), {"capture_iq": new_capture_iq, "set_bandwidth": None})
        self.dev._iwave_info = self.dev.iwave_info()
        self.dev.check_steps(one)

    def test_iq_rate_reaches_the_library(self):
        receiver = self.rx.Receiver.return_value
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.assertNotIn("sample_rate_hz", receiver.capture_iq.call_args.kwargs)   # 舊版 binding 沒有這個參數
        self.assertEqual(self.dev._iwave_rate, 76_800_000)
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer, sample_rate=61_440_000)
        self.assertEqual(receiver.capture_iq.call_args.kwargs, {"sample_rate_hz": 61_440_000})
        self.assertEqual(self.dev._iwave_rate, 61_440_000)
        receiver.begin_iq.assert_called_once()

    def test_library_without_iq_rate(self):
        def old_capture_iq(self, centre_hz, antenna=None):
            pass

        def new_capture_iq(self, centre_hz, antenna=None, sample_rate_hz=None):
            pass

        def steps(rate):
            return validate_chain({"steps": [{"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "sample_rate_msps": rate}]})["steps"]

        self.rx.Receiver = type("Receiver", (), {"capture_iq": old_capture_iq, "set_bandwidth": None})
        self.dev._iwave_info = self.dev.iwave_info()
        self.dev.check_steps(steps(76.8))
        with self.assertRaisesRegex(ValueError, "只有 76.8 MS/s"):
            self.dev.check_steps(steps(61.44))
        self.dev.check_steps(validate_chain({"steps": [{"type": "iq", "tune": "normal", "freqs_mhz": [2440]}]})["steps"])
        self.rx.Receiver = type("Receiver", (), {"capture_iq": new_capture_iq, "set_bandwidth": None})
        self.dev._iwave_info = self.dev.iwave_info()
        self.dev.check_steps(steps(61.44))

    def test_failed_call_releases_the_receiver(self):
        receiver = self.rx.Receiver.return_value
        receiver.capture_iq.side_effect = RuntimeError("usb")
        with self.assertRaises(RuntimeError):
            self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        receiver.close.assert_called_once()
        self.dev.cancel()   # Receiver 已關閉，不能再碰它
        receiver.cancel.assert_not_called()

    def test_decode_options(self):
        self.dev.decode(decode_step(wifi_channels=[6, 11], channel=1), None, self.timer)
        options = self.rx.decode_config.call_args.kwargs
        self.assertEqual((options["wifi_channel"], options["wifi_channel2"]), (6, 11))
        self.assertNotIn("wifi_channel3", options)   # 舊版 binding 沒有這個欄位
        self.assertEqual((options["dji_mask"], options["wifi_shift"], options["ofdm_shift"]), (0, 12, 10))
        self.dev.decode(decode_step(band="2.4all", wifi_channels=[1, 11], dji=True), None, self.timer)
        options = self.rx.decode_config.call_args.kwargs
        self.assertEqual(options["wifi_mask"], 0b101)
        self.assertNotIn("dji_mask", options)
        self.dev.decode(decode_step(wifi_shift=13, ofdm_shift=8), None, self.timer)
        options = self.rx.decode_config.call_args.kwargs
        self.assertEqual((options["wifi_shift"], options["ofdm_shift"]), (13, 8))
        for bad in (7, 16, "8", True, None):
            with self.assertRaisesRegex(ValueError, "OFDM 縮放"):
                decode_step(ofdm_shift=bad)
            with self.assertRaisesRegex(ValueError, "DSSS 縮放"):
                decode_step(wifi_shift=bad)

    def test_channels_above_161_and_at_5g1(self):
        cases = (("5.8v", [165, 157], True, 3, [161, 153], 5_806_500_000), ("5.1", [36, 44], False, 2, [149, 157], 5_200_000_000),
                 ("5.1v", [48], False, 3, [161], 5_221_500_000))
        for band, channels, dji, legacy_id, legacy_channels, centre in cases:
            step = decode_step(band=band, wifi_channels=channels, dsss=False, dji=dji)
            self.rx.Band = mock.Mock(side_effect=int)                   # 有 B5G1 的版本：頻道編號照用
            self.dev.decode(step, None, self.timer)
            options = self.rx.decode_config.call_args.kwargs
            self.assertEqual(([options.get(k) for k in ("wifi_channel", "wifi_channel2")], "centre_hz" in options),
                             ((channels + [None])[:2], False))
            self.assertEqual(self.rx.Band.call_args.args, (DECODE_BANDS[band]["id"],))
            self.rx.Band = mock.Mock(side_effect=int, spec=["B5G8_VARIANT"])   # 較舊的版本：同樣排列的配置，改中心頻率
            events = []
            self.dev.decode(step, events.append, self.timer)
            options = self.rx.decode_config.call_args.kwargs
            self.assertEqual(([options.get(k) for k in ("wifi_channel", "wifi_channel2")], options["centre_hz"]),
                             ((legacy_channels + [None])[:2], centre))
            self.assertEqual(self.rx.Band.call_args.args, (legacy_id,))
            forward = self.rx.Receiver.return_value.decode.call_args.args[1]
            for number in legacy_channels:
                forward(Status(Source.WIFI_OFDM, number, 1, 2, 0))
            forward(Status(Source.DJI, 0, 1, 1, 0, dji_channel=1, channel_hz=5_816_500_000))
            self.assertEqual([e.wifi_channel for e in events], [*(DECODE_BANDS[band]["wifi"][LEGACY_BANDS[band][1].index(n)] for n in legacy_channels), 0])

    def test_legacy_bands_have_the_same_layout(self):
        old = {2: 5765.0, 3: 5786.5}
        for name, (band_id, numbers) in LEGACY_BANDS.items():
            band = DECODE_BANDS[name]
            self.assertEqual([5000 + 5 * c - band["centre_mhz"] for c in band["wifi"]], [5000 + 5 * c - old[band_id] for c in numbers], name)

    def test_sweep_timing_flags_are_not_errors(self):
        trace = mock.Mock(mean_dbfs=np.zeros((2, 4)), max_dbfs=np.ones((2, 4)), first_bin_hz=2.4e9, bin_width_hz=6e4)
        step = validate_chain({"steps": [{"type": "sweep", "mode": "iwave", "start_mhz": 2400,
                                          "stop_mhz": 2500, "sweeps": 1}]})["steps"][0]
        for flags, ok in ((0x80, True), (0x42, True), (0x08, False)):
            self.rx.Receiver.return_value.sweep.return_value = mock.Mock(
                segments=[trace], status_flags=flags, step_count=3)
            self.assertEqual([r["ok"] for r in self.dev.sweep(step, self.timer, lambda: False)], [ok], flags)


class StftDeviceTest(unittest.TestCase):
    """時頻圖版（v1.0.3）的 bladerf.iwave_rx：沒有 sweep、解碼與 cancel()，能力欄位改名。"""

    def setUp(self):
        RfCacheTest.setUp(self)
        self.error = type("IWaveRxError", (Exception,), {"code": None})
        self.receiver = mock.Mock(spec=["capture_iq", "capture_stft", "begin_iq", "end_iq", "close"])

        class Receiver:
            def capture_iq(self, centre_hz, gain_db=None, num_samples=None, timeout_ms=None):
                pass

            def __new__(cls, **_):
                return self.receiver
        self.rx = types.SimpleNamespace(
            IWaveRxError=self.error, ErrorCode=types.SimpleNamespace(LOST=-9), Receiver=Receiver,
            STFT_BINS=416, RATE_IQ_HZ=76_800_000, check_fpga=lambda handle: self.found)
        self.found = types.SimpleNamespace(caps=0x50108, supported=True, tx_removed=True)
        patcher = mock.patch.object(device_module, "iwave_rx", self.rx)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handle.get_fpga_size.return_value = 49
        self.dev._has_sweep_plan = self.dev._has_profile_sweep = False
        self.dev._iwave_info = self.dev.iwave_info()
        self.timer = lambda name: mock.MagicMock()

    def check(self, *steps):
        self.dev.check_steps(validate_chain({"steps": list(steps)})["steps"])

    def test_capabilities(self):
        info = self.dev.iwave_info()
        self.assertEqual({k: info[k] for k in ("iq", "stft", "sweep", "decode", "mismatch")},
                         {"iq": True, "stft": True, "sweep": False, "decode": False, "mismatch": None})
        self.assertEqual((info["image_wifi"], info["wifi_channels"], info["fft_points"], info["bands"]), (0, 0, None, []))

    def test_other_images_are_not_taken_for_stft(self):
        self.found = types.SimpleNamespace(caps=0xA611F, supported=False, tx_removed=True)   # bit 3 在這裡是第 2 個 Wi-Fi 頻道
        info = self.dev._iwave_info = self.dev.iwave_info()
        self.assertFalse(info["image_stft"] or info["stft"])
        self.assertIn("板子上不是 STFT 時頻圖影像", info["mismatch"])
        with self.assertRaisesRegex(ValueError, "板子上不是 STFT"):
            self.check({"type": "stft", "freqs_mhz": [2440]})

    def test_hosted_image_works_with_any_library(self):
        self.found = types.SimpleNamespace(caps=0, supported=False, tx_removed=False)
        self.assertIsNone(self.dev.iwave_info()["mismatch"])

    def test_newer_stft_image_needs_the_newer_library(self):
        """v1.0.4 的影像換了 frame 格式，v1.0.3 的 libbladeRF 讀不懂。"""
        self.found = types.SimpleNamespace(caps=0x50128, supported=True, tx_removed=True)
        info = self.dev.iwave_info()
        self.assertFalse(info["stft"])
        self.assertIn("改用同版本的 libbladeRF", info["mismatch"])
        self.rx.CAP_ZC = 0x20
        info = self.dev.iwave_info()
        self.assertEqual((info["stft"], info["mismatch"]), (True, None))
        self.found = types.SimpleNamespace(caps=0x50108, supported=True, tx_removed=True)
        self.assertTrue(self.dev.iwave_info()["stft"])        # 新的 libbladeRF 可以用舊影像

    def test_sweep_library_on_the_stft_image(self):
        del self.rx.STFT_BINS
        self.rx.decode_config = self.rx.sweep_config = None
        self.found = types.SimpleNamespace(sweep_caps=0x50108, supported=False, has_sweep=False, tx_removed=True)
        info = self.dev._iwave_info = self.dev.iwave_info()
        self.assertTrue(info["image_stft"])
        self.assertIn("目前的 libbladeRF 不支援", info["mismatch"])
        self.dev._has_sweep_plan = True
        with self.assertRaisesRegex(ValueError, "沒有 sweep 功能"):
            self.check({"type": "sweep", "mode": "plan", "start_mhz": 2400, "stop_mhz": 2500})

    def test_steps_this_version_cannot_run(self):
        self.check(*DEFAULT_STFT_CHAIN["steps"], {"type": "iq", "tune": "normal", "freqs_mhz": [2440]})
        self.check({"type": "stft", "freqs_mhz": [2440], "bandwidth_mhz": 20})
        for mode in ("plan", "quick", "iwave"):
            with self.assertRaisesRegex(ValueError, "沒有 ?sweep"):
                self.check({"type": "sweep", "mode": mode, "start_mhz": 2400, "stop_mhz": 2500})
        with self.assertRaisesRegex(ValueError, "沒有解碼功能"):
            self.dev.check_steps([decode_step()])

    def test_capture(self):
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.receiver.capture_stft.return_value = "frames"
        self.assertEqual(self.dev.capture_stft(2_440_000_000, 1, 20, 35, 100, self.timer), "frames")
        self.receiver.capture_stft.assert_called_once_with(2_440_000_000, frames=100, gain_db=35, channel=1,
                                                           rf_bandwidth_hz=20_000_000)
        self.dev.capture_iq_iwave(2_440_000_000, 56, 40, 1000, self.timer)
        self.assertEqual(self.receiver.begin_iq.call_count, 2)   # STFT 會結束 IQ 串流
        self.dev.cancel()   # 這版沒有 cancel()

    def test_stream_is_kept_when_the_library_can(self):
        self.assertFalse(self.dev.iwave_info()["stft_stream"])
        self.receiver.mock_add_spec(["capture_iq", "capture_stft", "begin_iq", "begin_stft", "end_iq", "close"])
        self.rx.Receiver.begin_stft = None
        self.assertTrue(self.dev.iwave_info()["stft_stream"])
        for _ in range(2):
            self.dev.capture_stft(2_440_000_000, 0, 56, 40, 100, self.timer)
        self.assertEqual([c[0] for c in self.receiver.method_calls], ["begin_stft", "capture_stft"] * 2)

    def test_lost_frames_do_not_stop_the_task_but_errors_do(self):
        lost, usb = self.error("lost"), self.error("usb")
        lost.code, usb.code = -9, -1
        self.receiver.capture_stft.side_effect = [lost, usb]
        self.assertIsNone(self.dev.capture_stft(2_440_000_000, 0, 56, 40, 100, self.timer))
        self.receiver.close.assert_not_called()
        with self.assertRaises(self.error):
            self.dev.capture_stft(2_440_000_000, 0, 56, 40, 100, self.timer)
        self.receiver.close.assert_called_once()


class SessionTest(unittest.TestCase):
    def test_stft_chain_reports_frames_losses_and_axis(self):
        class StftDevice(FakeDevice):
            calls = 0

            def capture_stft(self, frequency, channel, bandwidth_mhz, gain, frames, timer, tune):
                StftDevice.calls += 1
                with timer("STFT 擷取（含換頻）"):
                    time.sleep(0.002)
                return None if StftDevice.calls == 2 else types.SimpleNamespace(
                    bins=np.full((frames, 416), 20000, np.uint16), clip_count=np.zeros(frames, np.uint16), db_offset=100.0)

        session = Session("abc", StftDevice)
        self.addCleanup(session.close)
        chain = validate_chain({"loops": 1, "steps": [{"type": "stft", "freqs_mhz": [2440, 5800], "duration_ms": 1,
                                                       "channel": 1, "repeats": 2}]})
        session.start(chain, source="stft")
        wait_until(lambda: not session.running)
        wait_until(lambda: session.live(0, 0, None, None, None, 800)["iq"])
        live = session.live(0, 0, None, None, None, 800)
        self.assertIsNone(live["error"])
        frame = next(f for f in live["iq"] if f["freq_mhz"] == 2440)
        self.assertEqual((frame["source"], frame["channel"], frame["cols"]), ("stft", 1, 416))
        self.assertAlmostEqual(frame["left_hz"] + 208.5 * 120_000, 2440e6)   # 第 208 格的中心就是中心頻率
        totals = live["stats"]["kinds"]["stft"]
        self.assertEqual((totals["captures"], totals["lost"], totals["stft_frames"]), (4, 1, 3 * 229))
        self.assertAlmostEqual(totals["mb"], 3 * 229 * 832 / 1e6)
        self.assertTrue(any("遺失" in entry["message"] for entry in live["log"]))
        json.dumps(live, allow_nan=False)

    def test_decode_chain_reports_counts_frames_and_speed(self):
        session = Session("abc", FakeIwaveDevice)
        self.addCleanup(session.close)
        chain = validate_chain({"loops": 2, "steps": [
            {"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "duration_ms": 1},
            decode_step(wifi_channels=[6], dwell_ms=20)]})
        session.start(chain, source="wifi")
        wait_until(lambda: not session.running)
        wait_until(lambda: len(session.live(0, 0, None, None, None, 800)["iq"]) == 2)  # 兩支天線各一張
        live = session.live(0, 0, None, None, None, 800)
        self.assertIsNone(live["error"])
        entry = live["decode"]["steps"][0]
        self.assertEqual((entry["dwells"], entry["counts"]["ofdm_windows"]), (2, 600))
        self.assertEqual(entry["results"], {"ok": 2, "no_ltf": 398})
        frame = live["decode"]["frames"][0]
        self.assertEqual((frame["ssid"], frame["odid"]["serial"], frame["odid"]["lat_deg"]), ("AP", "SN1", None))
        self.assertEqual(live["stats"]["kinds"]["decode"]["dwells"], 2)
        self.assertEqual(live["stats"]["kinds"]["iq"]["overruns"], 0)
        self.assertAlmostEqual(live["iq"][0]["peak_dbfs"], -6.0, delta=0.1)   # int8 滿刻度 128
        self.assertEqual({f["bits"] for f in live["iq"]}, {8})
        self.assertAlmostEqual(live["stats"]["kinds"]["iq"]["mb"], 2 * 76_800 * 2 * 2 / 1e6)   # 2 筆 × 兩支 × 2 位元組
        json.dumps(live, allow_nan=False)

    def test_iq_with_one_antenna_shows_only_that_antenna(self):
        session = Session("abc", FakeIwaveDevice)
        self.addCleanup(session.close)
        chain = validate_chain({"loops": 1, "steps": [
            {"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "duration_ms": 1, "antenna": 1}]})
        session.start(chain, source="iq")
        wait_until(lambda: not session.running)
        wait_until(lambda: len(session.live(0, 0, None, None, None, 800)["iq"]) == 1)
        live = session.live(0, 0, None, None, None, 800)
        self.assertIsNone(live["error"])
        self.assertEqual([f["channel"] for f in live["iq"]], [1])
        self.assertEqual(live["iq"][0]["bits"], 12)
        self.assertAlmostEqual(live["iq"][0]["peak_dbfs"], -6.0, delta=0.1)   # int16 滿刻度 2048
        self.assertAlmostEqual(live["stats"]["kinds"]["iq"]["mb"], 76_800 * 4 / 1e6)   # 一支天線 16 位元每點 4 位元組

    def test_iq_at_the_other_rate(self):
        session = Session("abc", FakeIwaveDevice)
        self.addCleanup(session.close)
        session.start(validate_chain({"loops": 1, "steps": [
            {"type": "iq", "tune": "iwave", "freqs_mhz": [2440], "duration_ms": 1, "antenna": 0, "sample_rate_msps": 61.44}]}), source="iq")
        wait_until(lambda: not session.running)
        wait_until(lambda: len(session.live(0, 0, None, None, None, 800)["iq"]) == 1)
        live = session.live(0, 0, None, None, None, 800)
        self.assertIsNone(live["error"])
        self.assertAlmostEqual(live["iq"][0]["duration_ms"], 1)
        self.assertAlmostEqual(live["iq"][0]["sample_rate"], 61.44e6)
        self.assertAlmostEqual(live["stats"]["kinds"]["iq"]["mb"], 61_440 * 4 / 1e6)

    def test_dji_counts_reach_the_summary_only_when_enabled(self):
        class DjiDevice(FakeIwaveDevice):
            def decode(self, step, on_event, timer):
                on_event(Status(Source.DJI, 0, 40, 5, 1, dji_channel=1, channel_hz=2_429_500_000))
                stats = super().decode(step, on_event, timer)
                stats.dji_packets, stats.dji_decoded, stats.dji_decode_dropped = 5, 3, 1
                return stats

        session = Session("abc", DjiDevice)
        self.addCleanup(session.close)
        summaries = []
        session.on_finish = summaries.append
        session.start(validate_chain({"loops": 2, "steps": [
            decode_step(dwell_ms=20, dji=True), decode_step(dwell_ms=20)]}), source="chain")
        wait_until(lambda: summaries)
        summary = json.loads(json.dumps(summaries[0], allow_nan=False))   # 與存進 history.json 的相同
        for row in (summary["steps"]["0"], summary["kinds"]["decode"]):
            self.assertEqual([row.get(k) for k in ("dji_packets", "dji_decoded", "dji_dropped")], [10, 6, 2])
        self.assertNotIn("dji_packets", summary["steps"]["1"])
        steps = session.live(0, 0, None, None, None, 800)["decode"]["steps"]
        self.assertEqual(steps[0]["dji"], [{"channel": 1, "mhz": 2429.5, "antenna": 0, "cp": 80, "zc": 10, "dropped": 2}])
        self.assertEqual(steps[1]["dji"], [])

    def test_stop_cancels_a_long_dwell(self):
        session = Session("abc", FakeIwaveDevice)
        self.addCleanup(session.close)
        session.start(validate_chain({"steps": [decode_step(dwell_ms=10_000)]}), source="wifi")
        time.sleep(0.05)
        started = time.time()
        session.stop(wait=5)
        self.assertLess(time.time() - started, 1)
        self.assertTrue(session.live(0, 0, None, None, None, 800, runs_since=0)["runs"][-1]["partial"])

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

    def test_running_chain_reads_device_status_at_most_once_per_interval(self):
        chain = validate_chain({"steps": [{"type": "iq", "freqs_mhz": [2440], "duration_ms": 1}] * 3, "loops": 4})
        for interval, expected in ((3600.0, 1), (0.0, 12)):
            session = Session("abc", device_factory=FakeDevice)
            read = mock.Mock(return_value={"rfic_temp_c": 31.0, "rx": []})
            session.device.telemetry = read
            session._telemetry_at = -7200.0     # 開機不久時 monotonic() 可能小於間隔
            with mock.patch("bladerf_monitor.session.RUN_TELEMETRY_INTERVAL_S", interval):
                session.start(chain)
                session._thread.join(10)
            self.assertEqual(read.call_count, expected)
            self.assertEqual(session.telemetry["rfic_temp_c"], 31.0)
            session.close()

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


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class DjiPageTest(unittest.TestCase):
    """直接執行 static/ 的 JavaScript，確認 DJI 的數字怎麼顯示。"""

    def run_js(self, expression):
        static = Path(device_module.__file__).with_name("static")
        script = """
            const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
            const context = vm.createContext({});
            vm.runInContext(`const state = {}, CHANNELS = [];
              const fx = (v, d = 2) => v == null || !isFinite(v) ? "—" : Number(v).toFixed(d);
              const ms = (v) => fx(v, 1);`, context);
            for (const name of ["help.js", "wifi.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
            console.log(JSON.stringify(vm.runInContext(expression, context)));
        """
        done = subprocess.run(["node", "-e", script, str(static), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def entry(self, dji):
        counts = dict.fromkeys(("ofdm_windows", "ofdm_decoded", "ofdm_ok", "ofdm_dropped", "ofdm_overflow",
                                "ofdm_incomplete", "dsss_sfd", "dsss_fcs_ok", "odid", "stream_bytes"), 0)
        rows = [{"channel": 1, "mhz": 2429.5, "antenna": 0, "cp": 80, "zc": 10, "dropped": 2}] if dji else []
        return {"step": 0, "setup": decode_step(dji=dji), "dwells": 1, "dwell_s": 2.0, "wall_s": 2.1, "cpu_s": 1.0,
                "results": {}, "wifi": [], "dji": rows,
                "counts": {**counts, "dji_packets": 8, "dji_decoded": 6, "dji_dropped": 1}}

    def tiles(self, entry):
        tiles = self.run_js(f"wifiTiles({json.dumps(entry)})")
        return {t[0]: t[1:] for t in tiles if t[0].startswith("DJI") and t[1] is not None}

    def test_tiles_and_channels(self):
        tiles = self.tiles(self.entry(True))
        self.assertEqual({k: v[0] for k, v in tiles.items()},
                         {"DJI 封包數": "8", "DJI 解出數": "6", "DJI 解出比例": "75.0", "DJI 主機丟棄": "1"})
        self.assertTrue(tiles["DJI 主機丟棄"][2]["bad"])
        quiet = self.entry(True)
        quiet["counts"].update(dji_packets=0, dji_decoded=0, dji_dropped=0)
        self.assertEqual(self.tiles(quiet)["DJI 解出比例"][0], "—")   # 沒有封包就沒有比例
        row = self.run_js(f"djiChannelRows({json.dumps(self.entry(True))})")[0]
        self.assertEqual([c["v"] if isinstance(c, dict) else c for c in row], ["2429.5", "RX1", "80", "10", "2"])
        self.assertEqual(self.tiles(self.entry(False)), {})

    def test_old_records_are_unknown_not_zero(self):
        def shown(dji, decode):
            run = {"chain": {"steps": [decode_step(dji=dji)]}, "kinds": {"decode": decode} if decode else {}}
            return self.run_js(f"DJI_METRICS.map(([, get, , fmt]) => {{ const v = get({json.dumps(run)}); "
                               "return v == null ? '—' : fmt(v); })")

        self.assertEqual(shown(True, {"dji_packets": 8, "dji_decoded": 6, "dji_dropped": 0}), ["8", "6", "75.0", "0"])
        self.assertEqual(shown(True, {"dji_packets": 0, "dji_decoded": 0, "dji_dropped": 0}), ["0", "0", "—", "0"])
        self.assertEqual(shown(True, {"dwells": 3}), ["未知"] * 4)     # 開了 DJI 的舊紀錄
        self.assertEqual(shown(False, {"dwells": 3}), ["—"] * 4)       # 沒開 DJI
        self.assertEqual(shown(True, None), ["—"] * 4)                 # 沒有完成任何停留

    def test_channel_limit_names_the_side_to_change(self):
        note = lambda image, library: self.run_js(f"""wifiLimitNote({{ fpga_images: ["v1.0.2-xA4"],
            iwave: {{ supported: true, image_wifi: {image}, library_wifi: {library} }} }})""")
        self.assertEqual(note(3, 3), "")
        self.assertIn("libbladeRF 只支援 1 個", note(3, 1))
        self.assertIn("FPGA 影像（v1.0.2-xA4）一次只能解 1 個頻道", note(1, 3))

    def test_target_rows(self):
        base = {"t": 1, "phy": "dsss", "channel": 6, "antenna": 0, "count": 2, "per_s": 1.5, "lost": False}
        targets = [{**base, "type": "wifi", "id": None, "source": "aa", "odid": {"lat_deg": 0, "lon_deg": 0, "speed_h_mps": 0}},
                   {**base, "type": "dji", "id": "1581F", "mhz": 2429.5},
                   {**base, "type": "dji", "id": None, "mhz": 2429.5, "count": 5, "intact": 3},
                   {**base, "type": "dji", "id": None, "mhz": 2429.5, "count": 5, "intact": 0},
                   {**base, "type": "dji", "id": None, "mhz": 2429.5, "count": 5, "intact": 4, "unknown": 2},
                   {**base, "type": "dji", "id": "1581F", "mhz": 2429.5, "undecoded": 3}]
        rows = self.run_js(f"(globalThis.clock = String, targetRows({json.dumps(targets)}))")
        wifi, dji, mixed, weak, unknown, faded = ([c["v"] if isinstance(c, dict) else c for c in row] for row in rows)
        self.assertEqual(wifi[1:10], ["未提供", "OpenDroneID（DSSS）", "2", "1.50", "未知", "—", "0.0", "—", None])   # 0 是數值，不是沒收到
        self.assertEqual((dji[1:6], dji[10]), (["1581F", "DJI DroneID", "2", "1.50", None], "2429.5 MHz · RX1"))
        encrypted = self.run_js(f"(globalThis.clock = String, targetRows([{json.dumps({**targets[1], 'encrypted': True, 'kinds': {'INFP': {'count': 1200, 't': 7}, 'CRYP': {'count': 0, 't': None}}})}]))")
        self.assertEqual((encrypted[0][2]["v"], encrypted[0][-1]["v"]), ("DJI DroneID（加密）", "INFP：1,200 筆，最後 7\nCRYP：尚未收到"))
        self.assertEqual((mixed[1], mixed[-1]), ("無法識別", "內容完整但無法識別 3 筆 · 訊號解不開 2 筆"))
        self.assertEqual((dji[-1], weak[-1]), ("—", "訊號解不開 5 筆"))
        self.assertEqual((unknown[1], unknown[-1]), ("未知 DJI 2", "內容沒有識別碼，以發送時間區分 · 內容完整但無法識別 4 筆 · 訊號解不開 1 筆"))
        self.assertEqual(faded[-1], "訊號解不開 3 筆")
        tiles = self.run_js("""(globalThis.clock = String, targetTiles({ steps: [], targets: [{ t: 1 }, { t: 3 }, { t: 2 }] }))""")
        self.assertEqual(tiles[1][:2], ["最近收到", "3"])
        states = self.run_js("""[[true, false], [true, true], [false, false], [false, true]].map(([running, lost]) =>
            (state.running = running, targetState({ lost })))""")
        self.assertEqual(states, ["live", "lost", "idle", "lost"])
        missing = self.run_js("""[...TARGET_HEADERS.map((x) => [].concat(x)[0]).map((t) => HELP[`col#wifi-targets/${t}`] ? "" : `col/${t}`),
            "tile/目標數", "tile/最近收到", "tile/OpenDroneID", "wifi/targets", "wifi/all-frames"]
            .filter((key) => key && !HELP[key])""")
        self.assertEqual(missing, [])

    def test_stft_labels_have_help(self):
        static = Path(device_module.__file__).with_name("static")
        source = "".join((static / name).read_text(encoding="utf-8") for name in ("app.js", "perf.js"))
        labels = set(re.findall(r'\["(STFT [^"]+)",', source))
        self.assertGreaterEqual(len(labels), 7)
        keys = [f"tile/{label}" for label in labels] + [f"cmp/{label}" for label in re.findall(r'metric\("(STFT [^"]+)"', source)]
        keys += ["kv/STFT", "stft/plot", "fpga/stft", "chart/ch-stft", "stage/STFT 擷取（含換頻）", "stage/STFT 擷取",
                 "stage/選擇 STFT 天線", "field/stft_tune", "field/stft_antenna",
                 "field/stft_bandwidth", "field/stft_duration"]
        self.assertEqual(self.run_js(f"{json.dumps(keys, ensure_ascii=False)}.filter((key) => !HELP[key])"), [])

    def test_labels_have_help(self):
        missing = self.run_js("""[...DJI_METRICS.flatMap(([label]) => [`tile/${label}`, `cmp/${label}${label === "DJI 解出比例" ? " %" : ""}`]), "wifi/dji",
            ...DJI_CHANNEL_HEADERS.map((x) => [].concat(x)[0]).map((t) => HELP[`col#wifi-dji/${t}`] ? `col#wifi-dji/${t}` : `col/${t}`),
            ].filter((key) => !HELP[key])""")
        self.assertEqual(missing, [])


class LibraryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.new = self.prefix("new/.build/host-install")
        self.bad = self.prefix("bad/.build/package/bad-1.0")
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(library.ENV, None)

    def prefix(self, name):
        root = self.root / name
        (root / "lib").mkdir(parents=True)
        (root / "lib/libbladeRF.so").touch()
        (root / "python/bladerf").mkdir(parents=True)
        return str(root)

    def probe(self, prefix):
        return {"error": "壞的"} if prefix == self.bad else {"version": "v"}

    def libraries(self):
        return library.Libraries(self.root / "data/library.json", self.root, self.probe)

    def test_environment_swaps_only_its_own_entries(self):
        base = {"LD_LIBRARY_PATH": "/mine", "HOME": "/h"}
        env = library.environment(self.new, base)
        self.assertEqual(env["LD_LIBRARY_PATH"], f"{self.new}/lib:/mine")
        self.assertEqual(env["PYTHONPATH"], f"{self.new}/python")
        other = library.environment(self.bad, env)
        self.assertEqual(other["LD_LIBRARY_PATH"], f"{self.bad}/lib:/mine")
        self.assertEqual(library.environment("", other), base)

    def test_select(self):
        libs = self.libraries()
        self.assertEqual([lib["id"] for lib in libs.status()["libraries"]], ["", self.new, self.bad])
        for wrong in ("/etc", None, self.bad, ""):   # 清單外、格式錯誤、不能用、使用中
            with self.assertRaises(ValueError):
                libs.select(wrong)
        libs.select(self.new)
        self.assertEqual(self.libraries().saved(), self.new)
        with mock.patch.dict(os.environ, {library.ENV: "/given"}):   # --lib 優先
            self.assertEqual(self.libraries().saved(), "")

    def test_built_releases_are_listed(self):
        release = self.prefix("BladeRF_Monitor/libbladeRF/v1.2.0")
        self.prefix("BladeRF_Monitor/libbladeRF/.build-v1.3.0")   # 建置到一半的不列
        names = [lib["name"] for lib in self.libraries().status()["libraries"] if "libbladeRF" in lib["id"]]
        self.assertEqual(names, ["BladeRF_Monitor/libbladeRF/v1.2.0"])
        self.libraries().select(release)
        self.assertEqual(self.libraries().saved(), release)

    def test_saved_falls_back(self):
        self.libraries().select(self.new)
        (Path(self.new) / "lib/libbladeRF.so").unlink()
        with self.assertLogs("bladerf_monitor.library", "WARNING"):
            self.assertEqual(self.libraries().saved(), "")

    def test_given_library_stays_selectable(self):
        given = self.prefix("elsewhere/deep/er/x")
        with mock.patch.dict(os.environ, {library.ENV: given}):
            self.libraries().select("")
        self.assertIn(given, self.libraries().prefixes())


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
        for path in ("/", "/app.js", "/wifi.js", "/fpga.js", "/help.js", "/style.css", "/api/devices", "/api/fpga", "/api/bench"):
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

    def test_switch_library(self):
        restarted = threading.Event()
        self.monitor.libraries = mock.Mock(instance="x")
        post = lambda: self.call("/api/libraries/select", {"id": "/lib"})[0]
        self.assertEqual(post(), 400)   # 不是由 __main__ 啟動
        self.monitor.request_restart = restarted.set
        self.call("/api/devices/abc/connect", {})
        self.call("/api/devices/abc/start", {"chain": {**DEFAULT_CHAIN, "loops": 0}})
        self.assertEqual(post(), 400)   # 任務執行中
        self.monitor.libraries.select.assert_not_called()
        self.call("/api/devices/abc/disconnect", {})
        self.assertEqual(post(), 200)
        self.assertTrue(restarted.wait(2))
        self.assertEqual(self.monitor.next_library, "/lib")
        self.assertEqual(post(), 400)   # 已在重新啟動

    def test_old_history_is_served_unchanged(self):
        old = {"id": "old", "chain": {"steps": [decode_step(dji=True)]}, "kinds": {"decode": {"dwells": 3}}}
        self.monitor._history_path.write_text(json.dumps([old]), encoding="utf-8")
        self.assertEqual(json.loads(self.call("/api/history")[1])["runs"], [old])   # 不補 0
        self.monitor.add_history({"kinds": {"decode": {"dwells": 1, "dji_packets": 4}}})
        runs = json.loads(self.call("/api/history")[1])["runs"]
        self.assertEqual([r["kinds"]["decode"].get("dji_packets") for r in runs], [None, 4])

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
