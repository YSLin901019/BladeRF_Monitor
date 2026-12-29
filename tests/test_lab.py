"""錄製、疊加雜訊、回放與 SNR 測試。不需要裝置，也不需要 libbladeRF（主機解碼用替身）。"""

import http.client
import json
import shutil
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bladerf_monitor import detector as d
from bladerf_monitor import lab, noise, recording, replay
from bladerf_monitor.chain import validate_chain
from bladerf_monitor.recording import RecordingStore, Writer
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from tests.test_detector import dji_burst, dsss_frame, place
from tests.test_monitor import FakeDevice

RATE = recording.RATE_HZ


class FakeApi:
    """主機解碼器的替身：ZC600 的正規化相關分數夠高就算解出，雜訊越強越解不開。"""

    @staticmethod
    def dji_decode_window(window):
        x = window[:, 0] + 1j * window[:, 1].astype(float)
        part, ref = x[d.DJI_PRE + 4391 - 1023:d.DJI_PRE + 4392], d.zc_symbol(600)
        score = abs(np.vdot(ref, part)) / np.linalg.norm(ref) / max(np.linalg.norm(part), 1e-9)
        return SimpleNamespace(crc24_ok=score > 0.7, crc16_ok=True, valid=score > 0.7, zc600_score=score, aircraft_id="CRYP:0011",
                               cfo_hz=float("nan"), turbo_iterations=1)

    @staticmethod
    def ofdm_window_is_short(window):
        return True

    @staticmethod
    def odid_parse_psdu(psdu):
        return {"serial": "S1"} if d._SIGNATURES[0] in psdu else None


class InlineWorkers:
    """在同一個執行緒處理，不開工作程序。"""

    def __init__(self, count, prefix):
        self.info = {"version": "test", "decode": True}

    def run(self, tasks, should_stop=lambda: False):
        for task in tasks:
            if should_stop():
                return
            yield replay.process(task, FakeApi)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


LIBRARIES = SimpleNamespace(status=lambda: {"current": "", "libraries": [
    {"id": "", "name": "系統安裝", "version": "2.6.1-git-7f4526a", "decode": True},
    {"id": "/a", "name": "a", "version": "2.6.1-iWaveRx.1.10.0", "decode": True},
    {"id": "/b", "name": "b", "version": "2.6.1-iWaveRx.1.4.0", "decode": True},
    {"id": "/c", "name": "c", "version": "2.6.1-iWaveRx.2.0.0", "decode": False}]})


def save(store, raw, centre=2437.0, name="test", distance=None, gain=30):
    writer = Writer(store, {"name": name, "note": "", "distance_m": distance, "antenna": 0, "bandwidth_mhz": 56.0, "derived": None, "device": {}})
    writer.begin(centre_mhz=centre, gain_db=gain, band="2.4")
    for at in range(0, len(raw), recording.CHUNK_SAMPLES):
        buffer = writer.take()
        part = raw[at:at + recording.CHUNK_SAMPLES]
        buffer[:len(part)] = part
        writer.put(buffer, len(part), at)
    return writer.finish(stopped=False)


class Temporary(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.store = RecordingStore(self.folder / "recordings")


class RecordingTest(Temporary):
    def test_gap_starts_a_new_segment(self):
        writer = Writer(self.store, {"name": "x"}, chunk=100)
        writer.begin(centre_mhz=2437.0, gain_db=30)
        for value, count, timestamp in ((1, 100, 1000), (2, 60, 1100), (3, 100, 1200)):   # 1160 到 1200 掉了 40 個
            buffer = writer.take()
            buffer[:] = value
            writer.put(buffer, count, timestamp)
        writer.begin(centre_mhz=5765.0, gain_db=35)                                       # 換頻不算掉樣本
        buffer = writer.take()
        buffer[:] = 2047
        writer.put(buffer, 10, 9000)
        meta = writer.finish(stopped=False)
        self.assertEqual([(s["offset"], s["samples"], s["centre_mhz"]) for s in meta["segments"]],
                         [(0, 160, 2437.0), (160, 100, 2437.0), (260, 10, 5765.0)])
        self.assertEqual((meta["gaps"], meta["lost_samples"]), (1, 40))
        data = np.fromfile(self.store.path(meta["id"]), np.int16).reshape(-1, 2)
        self.assertEqual(data[:, 0].tolist(), [1] * 100 + [2] * 60 + [3] * 100 + [2047] * 10)
        self.assertEqual(self.store.list()[0]["centres"][1]["clip_pct"], 100.0)

    def test_nothing_received_leaves_no_files(self):
        writer = Writer(self.store, {"name": "x"})
        self.assertIsNone(writer.finish())
        self.assertEqual(list(self.store.folder.iterdir()), [])

    def test_disk_error_is_reported(self):
        writer = Writer(self.store, {"name": "x"}, chunk=10)
        writer.begin(centre_mhz=2437.0, gain_db=30)
        writer._file.close()
        writer._file = mock.Mock(write=mock.Mock(side_effect=OSError("disk full")))
        with self.assertLogs("bladerf_monitor.recording", "ERROR"), self.assertRaisesRegex(RuntimeError, "disk full"):
            writer.put(writer.take(), 10, 0)
            writer.finish()
        self.assertEqual(self.store.list(), [])

    def test_only_generated_ids_are_paths(self):
        for key in ("../../etc", "", None, "ABCDEF012345", "0123456789ab"):
            with self.assertRaises(ValueError):
                self.store.delete(key)

    def test_update(self):
        key = save(self.store, np.ones((1000, 2), np.int16))["id"]
        self.assertEqual(self.store.update(key, {"name": " a  b ", "distance_m": 12})["distance_m"], 12.0)
        self.assertEqual(self.store.get(key)["name"], "a b")
        for bad in ({"name": " "}, {"distance_m": -1}, {"distance_m": "5"}, {"distance_m": True}):
            with self.assertRaises(ValueError):
                self.store.update(key, bad)

    def folders(self):
        return sorted(p.name for p in self.store.folder.iterdir())

    def test_folders_are_named_after_the_recording(self):
        raw = np.ones((1000, 2), np.int16)
        first, second = (save(self.store, raw, name="0集 200")["id"] for _ in range(2))
        save(self.store, raw, name="../a:b/c")
        self.assertEqual(self.folders(), ["-a-b-c", "0集 200", "0集 200_2"])
        self.assertEqual(self.store.path(second).parent.name, "0集 200_2")
        self.assertEqual(self.store.update(first, {"name": "近 1/2"})["folder"], "近 1-2")
        self.assertEqual((self.store.get(first)["name"], self.store.path(first).stat().st_size), ("近 1/2", 4000))
        self.assertEqual(self.store.update(second, {"name": "0集 200", "note": "n"})["folder"], "0集 200_2")   # 名稱沒變就不搬
        self.assertEqual(self.store.update(second, {"name": "近 1/2"})["folder"], "近 1-2_2")                 # 不會蓋掉同名的
        self.assertEqual(self.folders(), ["-a-b-c", "近 1-2", "近 1-2_2"])
        self.store.delete(first)
        self.assertEqual(self.folders(), ["-a-b-c", "近 1-2_2"])

    def test_folder_names_are_always_usable(self):
        for name, folder in (("..", "錄製"), ("a\0b", "a-b"), (" .x. ", "x"), ("2.4 12-24 13:40:55", "2.4 12-24 13-40-55")):
            self.assertEqual(recording.folder_name(name), folder)
        self.assertLessEqual(len(recording.folder_name("\U0001f681" * 80).encode()), recording.NAME_BYTES)

    def test_folder_renamed_by_hand_is_found(self):
        key = save(self.store, np.ones((1000, 2), np.int16), name="a")["id"]
        (self.store.folder / "a").rename(self.store.folder / "b")
        self.assertEqual(self.store.path(key).parent.name, "b")

    def test_failed_rename_changes_nothing(self):
        key = save(self.store, np.ones((1000, 2), np.int16), name="a")["id"]
        with mock.patch.object(Path, "rename", side_effect=OSError(13, "denied")), self.assertRaisesRegex(ValueError, "denied"):
            self.store.update(key, {"name": "b"})
        self.assertEqual((self.folders(), self.store.get(key)["name"]), (["a"], "a"))

    def test_old_folders_are_renamed_once(self):
        keys = [save(self.store, np.ones((1000, 2), np.int16), name="1-4500")["id"] for _ in range(2)]
        for key in keys:
            self.store.path(key).parent.rename(self.store.folder / key)
        unfinished = self.store.folder / "0123456789ab"          # 沒有 meta.json 的不動
        unfinished.mkdir()
        store = RecordingStore(self.store.folder)
        for _ in range(2):
            store.rename_old_folders()
            self.assertEqual([store.path(key).parent.name for key in keys], ["1-4500", "1-4500_2"])
            self.assertEqual(self.folders(), ["0123456789ab", "1-4500", "1-4500_2"])

    def test_space_is_checked(self):
        with mock.patch.object(recording.shutil, "disk_usage", return_value=SimpleNamespace(free=3 << 30)):
            self.store.check_space(1000)
            with self.assertRaisesRegex(ValueError, "磁碟空間不足"):
                self.store.check_space(10 * RATE)


class RecordChainTest(unittest.TestCase):
    def chain(self, loops=1, **step):
        return validate_chain({"loops": loops, "steps": [{"type": "record", "entries": [{"band": "2.4"}], **step}]})["steps"][0]

    def test_defaults(self):
        step = self.chain(entries=[{"band": "2.4"}, {"band": "5.8v", "gain_db": 20, "dwell_ms": 100}])
        self.assertEqual([(e["centre_mhz"], e["gain_db"], e["dwell_ms"]) for e in step["entries"]], [(2437.0, 30, 500), (5806.5, 20, 100)])
        self.assertEqual((step["channel"], step["bandwidth_mhz"], step["distance_m"]), (0, 56.0, None))

    def test_rejected(self):
        for bad in ({"entries": []}, {"entries": [{"band": "2.4all"}]}, {"duration_s": 121}, {"channel": 2}, {"distance_m": "x"},
                    {"entries": [{"band": "2.4", "dwell_ms": 5}]}, {"loops": 0}, {"loops": 2}):
            with self.assertRaises(ValueError, msg=bad):
                self.chain(**bad)


class RecordingDevice(FakeDevice):
    """每塊填上目前頻率（MHz）的樣本。"""

    def record_iq(self, frequency, bandwidth_mhz, gain, num_samples, antenna, take, put, should_stop, timer, sample_rate=RATE):
        stamp = time.monotonic_ns()
        while num_samples > 0 and not should_stop():
            buffer = take()
            count = min(num_samples, len(buffer))
            buffer[:count] = frequency // 10_000_000
            put(buffer, count, stamp)
            stamp += count
            num_samples -= count
            if self.fail:
                raise RuntimeError("unplugged")


class RecordSessionTest(Temporary):
    def setUp(self):
        super().setUp()
        self.session = Session("abc", RecordingDevice)
        self.addCleanup(self.session.close)

    def record(self, **step):
        self.session.start(validate_chain({"loops": 1, "steps": [{"type": "record", **step}]}), "record")
        self.session._thread.join(20)
        return self.session.status()

    def test_polling_until_full(self):
        self.session.recordings = self.store
        status = self.record(entries=[{"band": "2.4", "dwell_ms": 50}, {"band": "5.8", "dwell_ms": 20}], duration_s=0.15, distance_m=30, name="p")
        meta = self.store.get(status["recorded"])
        self.assertIsNone(status["error"])
        self.assertEqual([(s["centre_mhz"], round(s["samples"] / RATE * 1e3)) for s in meta["segments"]],
                         [(2437.0, 50), (5765.0, 20), (2437.0, 50), (5765.0, 20), (2437.0, 10)])
        self.assertEqual((meta["samples"], meta["gaps"], meta["stopped"], meta["distance_m"]), (int(0.15 * RATE), 0, False, 30.0))
        data = np.memmap(self.store.path(meta["id"]), np.int16, "r").reshape(-1, 2)
        for s in meta["segments"]:
            self.assertEqual(set(data[s["offset"]:s["offset"] + s["samples"]:997, 0].tolist()), {int(s["centre_mhz"]) // 10})

    def test_partial_recording_is_kept_after_an_error(self):
        self.session.recordings = self.store
        self.session.device.fail = True
        with self.assertLogs("bladerf_monitor.session", "ERROR"):
            status = self.record(entries=[{"band": "2.4"}], duration_s=1)
        self.assertIn("unplugged", status["error"])
        self.assertTrue(self.store.get(status["recorded"])["stopped"])

    def test_needs_a_store_and_space(self):
        with self.assertRaisesRegex(ValueError, "沒有設定"):
            self.record(entries=[{"band": "2.4"}])
        self.session.recordings = self.store
        with mock.patch.object(self.store, "check_space", side_effect=ValueError("磁碟空間不足")), self.assertRaises(ValueError):
            self.record(entries=[{"band": "2.4"}])


def shaped(count, seed=0):
    """不平坦的雜訊：中間強、兩側弱，加上 0.1% 時間的強脈衝。"""
    density = np.where(np.abs(np.fft.fftfreq(noise.BINS)) < 0.3, 1.0, 0.25)
    raw = noise.gaussian(density.astype(np.float32), 0, count, seed)
    raw[::1000] += 300
    return np.rint(raw).astype(np.int16), density


class NoiseTest(Temporary):
    def test_floor_ignores_bursts(self):
        raw, density = shaped(4_000_000)
        burst = np.arange(len(raw)) % 500_000 < 150_000          # 三成的時間有強訊號
        raw[burst] += (200 * np.random.default_rng(1).standard_normal((int(burst.sum()), 2))).astype(np.int16)
        raw[::1000] -= 300
        ((key, floor),) = noise.floors(self.store, save(self.store, raw)).items()
        self.assertEqual(key, (2437.0, 30))
        inside = np.abs(np.fft.fftfreq(noise.BINS)) < 0.28
        self.assertAlmostEqual(floor[inside].mean() / (density[inside].mean() + noise._ROUNDING), 1.0, delta=0.1)     # 忙碌的時間越多會略為高估，三成時約 0.3 dB

    def test_same_noise_however_it_is_split(self):
        density = np.full(noise.BINS, 0.5, np.float32)
        whole = noise.gaussian(density, 1000, 200_000, 3)
        parts = np.concatenate([noise.gaussian(density, 1000, 70_001, 3), noise.gaussian(density, 71_001, 129_999, 3)])
        self.assertTrue(np.array_equal(whole, parts))
        self.assertFalse(np.array_equal(whole, noise.gaussian(density, 1000, 200_000, 4)))

    def snr_after(self, **recipe):
        """弦波對雜訊底的比，加工前後各量一次。"""
        count = 4_000_000
        raw = noise.gaussian(np.full(noise.BINS, 200 / noise.BINS, np.float32), 0, count, 9)
        raw[:, 0] += 200 * np.cos(2 * np.pi * np.arange(count) * 50 / noise.BINS)
        raw[:, 1] += 200 * np.sin(2 * np.pi * np.arange(count) * 50 / noise.BINS)
        raw = np.rint(raw).astype(np.int16)
        meta = save(self.store, raw)
        settings = noise.plan(self.store, meta, {"mode": "distance", "background": None, "seed": 1, **recipe})
        out, clipped = noise.apply(raw, 0, (2437.0, 30), settings)

        def measure(iq):
            bins = noise.power_bins(iq)
            quiet = np.median(bins)
            return 10 * np.log10(bins[48:53].sum() / quiet), 10 * np.log10(quiet)
        return (*measure(raw), *measure(out), clipped)

    def test_distance_keeps_the_noise_floor(self):
        before, floor, after, new_floor, clipped = self.snr_after(drop_db=20.0)
        self.assertAlmostEqual(before - after, 20, delta=0.2)
        self.assertAlmostEqual(new_floor, floor, delta=0.1)
        self.assertEqual(clipped, 0)

    def test_add_raises_the_noise_floor(self):
        before, floor, after, new_floor, _ = self.snr_after(drop_db=12.0, mode="add")
        self.assertAlmostEqual(before - after, 12, delta=0.2)
        self.assertAlmostEqual(new_floor - floor, 12, delta=0.2)

    def test_recorded_background(self):
        quiet = noise.gaussian(np.full(noise.BINS, 50 / noise.BINS, np.float32), 0, 1_000_000, 5)   # 比需要的短，會重複
        background = save(self.store, np.rint(quiet).astype(np.int16), name="bg", gain=20)["id"]
        before, floor, after, new_floor, _ = self.snr_after(drop_db=10.0, background=background)
        self.assertAlmostEqual(before - after, 10, delta=0.3)
        self.assertAlmostEqual(new_floor, floor, delta=0.2)

    def test_background_must_cover_the_same_band(self):
        background = save(self.store, np.ones((1_000_000, 2), np.int16), centre=5765.0, name="bg")["id"]
        with self.assertRaisesRegex(ValueError, "沒有 2437 MHz"):
            self.snr_after(drop_db=10.0, background=background)

    def test_strong_noise_is_clipped_to_12_bits(self):
        raw = np.full((100_000, 2), 2000, np.int16)
        settings = {"scale": 1.0, "seed": 1, "background": None, "groups": {"g": {"density": np.full(noise.BINS, 1000, np.float32), "level": None}}}
        out, clipped = noise.apply(raw, 0, "g", settings)
        self.assertGreater(clipped, 30_000)
        self.assertEqual((out.min() >= -2048, out.max()), (True, 2047))


class LabTest(Temporary):
    """一筆 0.35 s 的合成錄製：DJI 封包與帶 OpenDroneID 的 DSSS frame。"""

    @classmethod
    def setUpClass(cls):
        iq = np.random.default_rng(0).normal(0, 6, (int(0.35 * RATE), 2)).astype(np.float32)
        burst = dji_burst()
        cls.dji_at = [int(t * RATE) for t in (0.01, 0.0499, 0.12, 0.2, 0.29)]
        for at in cls.dji_at:
            place(iq, burst, at, -7.5, 80)
        body = bytes(range(60)) + d._SIGNATURES[0] + bytes(range(40))
        frame = dsss_frame(body + zlib.crc32(body).to_bytes(4, "little"))
        # 開頭落在哪裡決定先鎖定的取樣相位好不好：每 384 個樣本循環一次，第一個解得開，第二個解不開
        place(iq, frame, 384 * 13_020 + 24, 0.0, 200)
        place(iq, frame, 384 * 50_000 + 120, 0.0, 200)
        cls.raw = np.rint(iq).astype(np.int16)

    def setUp(self):
        super().setUp()
        self.key = save(self.store, self.raw, distance=10)["id"]
        self.lab = lab.Lab(self.folder / "lab", self.store, LIBRARIES, InlineWorkers)

    def run_job(self, kind, **body):
        self.lab.start(kind, {"recording": self.key, "decode": {"wifi_channels": [6]}, **body})
        self.lab._thread.join(60)
        job = self.lab.status()["job"]
        self.assertIsNone(job["error"])
        self.assertEqual(job["done"], job["total"])
        return job["result"]

    def test_play(self):
        out = self.lab.result(self.run_job("play"))
        dji = [p for p in out["packets"] if p["phy"] == "dji"]
        self.assertEqual([round(p["t"] * RATE / 1000) for p in dji], [round((at - d.DJI_PRE * 5) / 1000) for at in self.dji_at])
        self.assertEqual({(p["mhz"], p["target"]) for p in dji}, {(2429.5, "dji:0011")})
        self.assertEqual([p["detail"]["odid"] for p in out["packets"] if p["phy"] == "dsss"], [{"serial": "S1"}])
        self.assertEqual([(g["phy"], g["count"]) for g in out["groups"]], [("dji", 5), ("dsss", 1)])
        self.assertEqual((out["phys"]["dsss"]["odid"], out["phys"]["dsss"]["rid_missed"]), (1, 1))
        self.assertEqual(out["library"]["id"], "/a")          # 版本最新、能解碼的
        times = out["view"]["times"]
        self.assertEqual(times, sorted(times))
        self.assertLess(times[-1], 0.35)
        self.assertEqual(self.lab.results()[0]["id"], out["id"])

    def test_packet_strength(self):
        def play(**recipe):
            out = self.lab.result(self.run_job("play", recipe=recipe))
            return next(g for g in out["groups"] if g["key"] == "dji|dji:0011"), next(p for p in out["packets"] if p["phy"] == "dji")
        group, packet = play()
        at = round(packet["t"] * RATE) + d.DJI_PRE * 5
        part = self.raw[at:at + 48_000].astype(float)          # DJI 封包長 9 個符號
        quiet = self.raw[at - 60_000:at - 20_000].astype(float)
        power = np.mean(np.sum(part ** 2, axis=1)) - np.mean(np.sum(quiet ** 2, axis=1))
        self.assertAlmostEqual(packet["level_dbfs"], 10 * np.log10(power / 2048 ** 2), delta=0.2)
        self.assertAlmostEqual(group["input_db"], group["level_dbfs"] - 30, places=6)      # 錄製的增益是 30 dB
        self.assertLessEqual(group["level_low"], group["level_dbfs"])
        self.assertEqual((packet["gain_db"], packet["clip_pct"]), (30, 0))
        self.assertGreater(packet["peak_dbfs"], packet["level_dbfs"])
        farther, _ = play(drop_db=6, mode="distance")
        self.assertAlmostEqual(farther["level_dbfs"], group["level_dbfs"] - 6, delta=0.2)
        noisier, _ = play(drop_db=6, mode="add")
        self.assertAlmostEqual(noisier["level_dbfs"], group["level_dbfs"], delta=0.2)

    def test_shifts_reach_the_detector(self):
        for key, name, default in (("wifi_shift", "DSSS", 12), ("ofdm_shift", "OFDM", 10)):
            self.assertEqual(lab.validate_decode({"wifi_channels": [6]})[key], default)
            decode = lab.validate_decode({"wifi_channels": [6], key: 9})
            self.assertEqual([getattr(r, key) for r in replay.receivers(2437.0, decode) if r.kind == "wifi"], [9])
            for bad in (7, 16, "9", True, 9.5):
                with self.assertRaisesRegex(ValueError, f"{name} 縮放"):
                    lab.validate_decode({"wifi_channels": [6], key: bad})

    def test_wifi_shift_scales_the_dsss_input(self):
        raw = np.zeros((d.ALIGN, 2), np.int16)
        used = []
        for shift in (12, 15):
            rx = d.Receiver("wifi", 6, 2437.0, 2437.0, dsss=True, wifi_shift=shift)
            with mock.patch.object(d, "downconvert", side_effect=lambda x, step, outputs: used.append(outputs) or [(None, None)]), \
                    mock.patch.object(d, "detect_dsss", return_value=[]):
                d.scan_block(raw, 0, (0, d.ALIGN), [rx])
        self.assertEqual(used, [[(5, 12)], [(5, 15)]])

    def test_clipped_packets_are_marked(self):
        raw = np.clip(self.raw.astype(np.int32) * 60, -2048, 2047).astype(np.int16)
        self.key = save(self.store, raw)["id"]
        out = self.lab.result(self.run_job("play"))
        self.assertGreater(max(p["clip_pct"] for p in out["packets"]), 1)
        self.assertGreater(max(g["clip_pct"] for g in out["groups"]), 1)

    def test_snr_levels(self):
        out = self.lab.result(self.run_job("test", levels={"by": "drop", "values": [30, 6]}, repeats=2))
        self.assertEqual([level["drop_db"] for level in out["levels"]], [0.0, 6.0, 30.0])
        rows = [next(g for g in level["groups"] if g["key"] == "dji|dji:0011") for level in out["levels"]]
        self.assertEqual([(r["decoded"], r["total"]) for r in rows[:2]], [(5, 5), (10, 10)])
        self.assertLess(rows[2]["decoded"], 5)
        self.assertAlmostEqual(rows[0]["snr_db"] - rows[2]["snr_db"], 30)

    def test_only_packet_blocks_gives_the_same_counts(self):
        results = [self.lab.result(self.run_job("test", levels={"by": "drop", "values": [18]}, scope=scope))["levels"][1]["groups"]
                   for scope in ("packets", "all")]
        self.assertEqual(results[0], results[1])

    def test_target_snr(self):
        out = self.lab.result(self.run_job("test", levels={"by": "snr", "values": [55, 10]}))
        self.assertEqual((out["reference"], out["skipped"]), ("dji|dji:0011", [55.0]))
        row = next(g for g in out["levels"][1]["groups"] if g["key"] == out["reference"])
        self.assertAlmostEqual(row["snr_db"], 10, places=2)

    def test_export_equals_processing_in_memory(self):
        key = self.run_job("export", recipe={"drop_db": 9})
        meta, original = self.store.get(key), self.store.get(self.key)
        settings = noise.plan(self.store, original, {"mode": "distance", "background": None, "seed": 1, "drop_db": 9.0})
        expected, _ = noise.apply(self.raw, 0, (2437.0, 30), settings)
        self.assertTrue(np.array_equal(np.fromfile(self.store.path(key), np.int16).reshape(-1, 2), expected))
        self.assertEqual((meta["derived"]["from"], meta["samples"]), (self.key, original["samples"]))
        self.assertEqual(self.store.path(key).parent.name, "test（−9 dB）")

    def test_recording_in_use_keeps_its_folder(self):
        with mock.patch.object(lab.Lab, "running", True):
            self.lab._job = {"recording": self.key, "background": None}
            with self.assertRaisesRegex(ValueError, "正在使用"):
                self.lab.update_recording(self.key, {"name": "new"})
            self.assertEqual(self.lab.update_recording(self.key, {"name": "test", "note": "n"})["note"], "n")
        self.assertEqual(self.lab.update_recording(self.key, {"name": "new"})["folder"], "new")

    def test_preview(self):
        before = self.lab.preview(self.key, 0.0101, 2, lab.validate_recipe({}))
        after = self.lab.preview(self.key, 0.0101, 2, lab.validate_recipe({"drop_db": 20}))
        self.assertGreater(before["rms_dbfs"] - after["rms_dbfs"], 5)
        self.assertAlmostEqual(before["span_s"], 0.002)
        self.lab.preview(self.key, 99, 5, lab.validate_recipe({}))     # 超過結尾時取最後一段

    def test_nothing_decoded_is_explained(self):
        self.key = save(self.store, self.raw[:700_000] * 0)["id"]
        with self.assertLogs("bladerf_monitor.lab", "ERROR"):
            self.lab.start("test", {"recording": self.key, "decode": {"dji": True}, "levels": {"by": "drop", "values": [3]}})
            self.lab._thread.join(30)
        self.assertIn("沒有解出任何封包", self.lab.status()["job"]["error"])

    def test_rejected(self):
        for kind, body in (("play", {"decode": {"dji": False}}), ("play", {"decode": {"dji": False, "wifi_channels": [149]}}),
                           ("play", {"decode": {"wifi_channels": [999]}}), ("play", {"library": "/c"}), ("export", {}),
                           ("test", {}), ("test", {"levels": {"by": "drop", "values": [-1]}}), ("test", {"levels": {"by": "drop", "values": []}}),
                           ("test", {"levels": {"by": "drop", "values": [1]}, "repeats": 0}), ("play", {"recipe": {"mode": "x"}}),
                           ("play", {"recipe": {"background": "../x"}}), ("x", {})):
            with self.assertRaises(ValueError, msg=(kind, body)):
                self.lab.start(kind, {"recording": self.key, **body})
        self.assertFalse(self.lab.running)

    def test_stop_keeps_no_result(self):
        with mock.patch.object(InlineWorkers, "run", lambda self, tasks, should_stop: iter(())):
            self.lab.start("play", {"recording": self.key, "decode": {"dji": True}})
            self.lab.stop(wait=10)
        self.assertEqual((self.lab.status()["job"]["stopped"], self.lab.results()), (True, []))

    def test_wilson(self):
        self.assertEqual([round(v, 3) for v in lab.wilson(0, 10) + lab.wilson(5, 10) + lab.wilson(10, 10)], [0, 0.278, 0.237, 0.763, 0.722, 1])


class WorkerTest(Temporary):
    def test_real_processes_keep_the_order(self):
        """真的開兩個工作程序；不解碼，所以沒有 libbladeRF 也能跑。"""
        raw = np.zeros((replay.BLOCK * 5 + 777, 2), np.int16)
        raw[:, 0] = np.arange(len(raw)) // replay.BLOCK
        meta = save(self.store, raw)
        tasks = replay.split(meta, self.store.path(meta["id"]))
        with replay.Workers(2, "") as workers:
            powers = [r["power"] / r["sampled"] for r in workers.run(tasks)]
            self.assertEqual(powers, [i * i for i in range(6)])
            tasks[2].path = "/nonexistent"
            with self.assertRaisesRegex(RuntimeError, "回放失敗"):
                list(workers.run(tasks))


class LabServerTest(Temporary):
    def setUp(self):
        super().setUp()
        self.monitor = Monitor(self.folder / "presets.json", session_factory=lambda s: Session(s, RecordingDevice), list_devices=lambda: [])
        self.monitor.lab._make_workers, self.monitor.lab._libraries = InlineWorkers, LIBRARIES
        self.server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.monitor.close)

    def call(self, path, body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=20)
        if body is None:
            connection.request("GET", path)
        else:
            connection.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data) if path.startswith("/api") else data

    def test_record_replay_delete(self):
        self.assertEqual(self.call("/lab.js")[0], 200)
        self.assertEqual(self.call("/api/devices/abc/connect", {})[0], 200)
        chain = {"loops": 1, "steps": [{"type": "record", "entries": [{"band": "2.4"}], "duration_s": 0.1}]}
        self.assertEqual(self.call("/api/devices/abc/start", {"chain": chain, "source": "record"})[0], 200)
        self.monitor.session("abc")._thread.join(10)
        key = self.call("/api/lab/list")[1]["recordings"][0]["id"]
        self.assertEqual(self.call("/api/lab/recording/update", {"id": key, "distance_m": 7})[1]["distance_m"], 7)
        self.assertEqual(self.call("/api/lab/recording/update", {"id": key, "name": "近距離"})[1]["folder"], "近距離")
        self.assertEqual([(r["id"], r["folder"]) for r in self.call("/api/lab/list")[1]["recordings"]], [(key, "近距離")])
        self.assertEqual(self.call(f"/api/lab/preview?id={key}&t=0.01&ms=1&drop_db=3")[0], 200)
        self.assertEqual(self.call("/api/lab/play", {"recording": key, "decode": {"dji": True}})[0], 200)
        self.monitor.lab._thread.join(20)
        result = self.call("/api/lab/status")[1]["job"]["result"]
        self.assertEqual(self.call(f"/api/lab/result?id={result}")[1]["recording"]["id"], key)
        self.assertEqual(self.call("/api/lab/result/rename", {"id": result, "name": "n"})[0], 200)
        self.assertEqual(self.call("/api/lab/list")[1]["results"][0]["name"], "n")
        self.assertEqual(self.call("/api/lab/recording/delete", {"id": key})[0], 200)
        self.assertEqual(self.call("/api/lab/result/delete", {"ids": [result]})[0], 200)
        self.assertEqual(self.call("/api/lab/result/delete", {"ids": ["../presets"]})[0], 400)
        listing = self.call("/api/lab/list")[1]
        self.assertEqual((listing["recordings"], listing["results"]), ([], []))
        self.assertEqual(self.call("/api/lab/nothing")[0], 404)

    def test_device_tasks_and_replay_do_not_overlap(self):
        self.call("/api/devices/abc/connect", {})
        with mock.patch.object(lab.Lab, "running", True):
            status, data = self.call("/api/devices/abc/start", {"chain": {"loops": 1, "steps": [{"type": "wait", "duration_ms": 1}]}})
            self.assertEqual((status, "回放" in data["error"]), (400, True))
        self.call("/api/devices/abc/start", {"chain": {"loops": 1, "steps": [{"type": "wait", "duration_ms": 500}]}})
        status, data = self.call("/api/lab/play", {})
        self.assertEqual((status, "裝置任務執行中" in data["error"]), (400, True))


if __name__ == "__main__":
    unittest.main()
