"""IQ 錄製頁：自訂頻率的錄製、meta info、硬碟估算與回放畫面。不需要裝置。"""

import base64
import http.client
import json
import re
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bladerf_monitor import device, dsp, playback, recording
from bladerf_monitor.chain import validate_chain
from bladerf_monitor.recording import Writer
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from tests.test_lab import RecordingDevice, Temporary, save

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
RATE = 1_000_000


def step(**values):
    entry = {"band": "custom", "centre_mhz": 915.0, "gain_db": 20, **values.pop("entry", {})}
    return validate_chain({"loops": 1, "steps": [{"type": "record", "tune": "normal", "sample_rate_msps": 1.0, "entries": [entry], **values}]})


class GeneralDevice(RecordingDevice):
    def record_iq_general(self, *args):
        self.general = args[:5]
        self.record_iq(*args)


def tone(store, seconds, segments):
    """每段一個單音：segments 是 [(中心頻率, 單音 Hz, 振幅)]。"""
    writer = Writer(store, {"name": "t", "note": "", "distance_m": None, "antenna": 0, "bandwidth_mhz": 1.0, "rate_hz": RATE, "derived": None,
                            "device": {}})
    count, stamp = int(seconds * RATE), 0
    for centre, hz, size in segments:
        writer.begin(centre_mhz=centre, gain_db=30, band="custom")
        phase = 2j * np.pi * hz / RATE * np.arange(count)
        buffer = writer.take()
        buffer[:count] = np.rint(size * np.exp(phase)).view(float).reshape(-1, 2)
        writer.put(buffer, count, stamp)
        stamp += count
    return writer.finish(stopped=False)


def image(view):
    codes = np.frombuffer(base64.b64decode(view["image"]), np.uint8).reshape(view["rows"], view["cols"])
    return codes * dsp.DB_STEP + dsp.DB_FLOOR


class ChainTest(unittest.TestCase):
    def test_custom_frequency(self):
        out = step(model="  DJI   Mini ", duration_s=3600)["steps"][0]
        self.assertEqual((out["entries"][0]["centre_mhz"], out["sample_rate_msps"], out["tune"], out["model"], out["duration_s"]),
                         (915.0, 1.0, "normal", "DJI Mini", 3600.0))
        self.assertFalse(device.uses_iwave(out))

    def test_existing_steps_keep_the_decoder_rate(self):
        out = validate_chain({"loops": 1, "steps": [{"type": "record", "entries": [{"band": "2.4"}]}]})["steps"][0]
        self.assertEqual((out["sample_rate_msps"], out["tune"]), (76.8, "iwave"))
        self.assertTrue(device.uses_iwave(out))

    def test_rejected(self):
        for bad in ({"entry": {"centre_mhz": 50}}, {"entry": {"centre_mhz": None}}, {"duration_s": 3601}, {"sample_rate_msps": 76.8},
                    {"tune": "iwave"}, {"tune": "quick"}, {"entry": {"gain_db": 61}}):
            with self.assertRaises(ValueError, msg=bad):
                step(**bad)


class SessionTest(Temporary):
    def test_meta_describes_the_recording(self):
        session = Session("abc", GeneralDevice)
        self.addCleanup(session.close)
        session.recordings = self.store
        session.start(step(name="測試", model="DJI Mini", note="n", duration_s=0.5, bandwidth_mhz=0.8, distance_m=5), "iqrec")
        session._thread.join(20)
        status = session.status()
        self.assertIsNone(status["error"])
        self.assertEqual(session.device.general, (915_000_000, 0.8, 20, 500_000, 0))
        meta = self.store.get(status["recorded"])
        self.assertEqual((meta["name"], meta["model"], meta["rate_hz"], meta["samples"], meta["bandwidth_mhz"], meta["antenna"], meta["tune"], meta["distance_m"]),
                         ("測試", "DJI Mini", RATE, 500_000, 0.8, 0, "normal", 5.0))
        self.assertEqual((meta["segments"][0]["centre_mhz"], meta["segments"][0]["gain_db"]), (915.0, 20))
        self.assertEqual((meta["format"]["type"], meta["format"]["full_scale"]), ("int16", 2048))
        for key in ("started_at", "ended_at"):
            self.assertRegex(meta[key], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")
        self.assertIn("serial", meta["device"])
        self.assertEqual(self.store.path(meta["id"]).stat().st_size, 2_000_000)
        self.assertEqual(self.store.list()[0]["duration_s"], 0.5)

    def test_space_uses_the_chosen_rate(self):
        session = Session("abc", GeneralDevice)
        self.addCleanup(session.close)
        session.recordings = self.store
        with mock.patch.object(self.store, "check_space", side_effect=ValueError("磁碟空間不足")) as check, self.assertRaises(ValueError):
            session.start(step(duration_s=10), "iqrec")
        check.assert_called_once_with(10 * RATE)


class PlaybackTest(Temporary):
    def test_tones_appear_at_their_frequency_and_time(self):
        key = tone(self.store, 0.5, [(900.0, 200e3, 1024), (950.0, -300e3, 512)])["id"]
        view = playback.overview(self.store, key)
        self.assertEqual((view["from_s"], view["to_s"], view["rows"]), (0, 1, playback.ROWS))
        self.assertEqual([(s["t"], s["centre_mhz"]) for s in view["segments"]], [(0, 900.0), (0.5, 950.0)])
        peak = (image(view).argmax(axis=1) + 0.5) / view["cols"] - 0.5
        self.assertTrue(np.allclose(peak[:299], 0.2, atol=0.004) and np.allclose(peak[301:], -0.3, atol=0.004))
        self.assertAlmostEqual(view["level_dbfs"][10], -6.02, delta=0.05)
        self.assertAlmostEqual(view["level_dbfs"][-10], -12.04, delta=0.05)

    def test_zoom_uses_every_sample_and_stays_inside(self):
        key = tone(self.store, 0.5, [(900.0, 0, 100)])["id"]
        view = playback.overview(self.store, key, 0.1, 0.2)
        self.assertGreater(view["coverage"], 0.95)
        self.assertAlmostEqual(view["to_s"] - view["from_s"], 0.1, places=5)
        for low, high in ((0.4999, 9), (-5, -1), (float("nan"), float("inf")), (0.3, 0.1)):
            view = playback.overview(self.store, key, low, high)
            self.assertTrue(0 <= view["from_s"] < view["to_s"] <= 0.5, (low, high))

    def test_frame_stays_in_its_segment(self):
        key = tone(self.store, 0.1, [(900.0, 200e3, 1024), (950.0, 200e3, 512)])["id"]
        frame = playback.frame(self.store, key, 0.0995, 5)         # 只剩 0.5 ms 就換頻，往前取滿
        self.assertEqual((frame["centre_mhz"], round(frame["time_s"], 4), frame["span_s"]), (900.0, 0.095, 0.005))
        self.assertAlmostEqual(frame["rms_dbfs"], -6.02, delta=0.05)
        self.assertEqual(playback.frame(self.store, key, 99, 5)["centre_mhz"], 950.0)

    def test_too_short(self):
        key = save(self.store, np.ones((100, 2), np.int16))["id"]
        for call in (playback.overview, lambda *a: playback.frame(*a, 0, 5)):
            with self.assertRaisesRegex(ValueError, "太短"):
                call(self.store, key)


class ServerTest(Temporary):
    def setUp(self):
        super().setUp()
        self.monitor = Monitor(self.folder / "presets.json", session_factory=lambda s: Session(s, GeneralDevice), list_devices=lambda: [])
        self.server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for cleanup in (self.server.server_close, self.server.shutdown, self.monitor.close):
            self.addCleanup(cleanup)

    def call(self, path, body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=20)
        connection.request("GET" if body is None else "POST", path, body and json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def test_record_play_edit_delete(self):
        self.call("/api/devices/abc/connect", {"x": 1})
        self.assertEqual(self.call("/api/devices/abc/start", {"chain": step(duration_s=0.2), "source": "iqrec"})[0], 200)
        self.monitor.session("abc")._thread.join(10)
        listing = self.call("/api/iq/list")[1]
        (row,), disk, key = listing["recordings"], listing["disk"], listing["recordings"][0]["id"]
        self.assertFalse(row["decodable"])
        self.assertEqual(disk["used_bytes"], 800_000)
        self.assertGreater(disk["total_bytes"], disk["free_bytes"])
        self.assertEqual(disk["folder"], str(self.store.folder.resolve()))
        self.assertEqual(self.call(f"/api/iq/overview?id={key}")[1]["duration_s"], 0.2)
        self.assertEqual(self.call(f"/api/iq/frame?id={key}&t=0.1&ms=2")[1]["centre_mhz"], 915.0)
        self.assertEqual(self.call("/api/iq/update", {"id": key, "model": " A  B "})[1]["model"], "A B")
        found = self.call(f"/api/iq/meta?id={key}")[1]
        self.assertEqual((found["meta"]["model"], Path(found["path"]).stat().st_size), ("A B", 800_000))
        self.assertEqual(self.call("/api/lab/list")[1]["recordings"], [])            # 取樣率不同，解碼實驗室不能處理
        status, data = self.call("/api/lab/play", {"recording": key})
        self.assertEqual((status, "IQ 錄製" in data["error"]), (400, True))
        self.assertEqual(self.call(f"/api/lab/preview?id={key}")[0], 400)
        for bad in ("overview?id=../../etc", "meta?id=0123456789ab", "frame"):
            self.assertEqual(self.call(f"/api/iq/{bad}")[0], 400, bad)
        self.assertEqual(self.call("/api/iq/delete", {"id": key})[1]["used_bytes"], 0)
        self.assertEqual(self.call("/api/iq/list")[1]["recordings"], [])

    def test_decoder_recordings_are_shared_with_the_lab(self):
        key = save(self.store, np.ones((5000, 2), np.int16))["id"]
        self.assertTrue(self.call("/api/iq/list")[1]["recordings"][0]["decodable"])
        self.assertEqual([r["id"] for r in self.call("/api/lab/list")[1]["recordings"]], [key])


SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
    const fx = (v, d = 2) => Number(v).toFixed(d), duration = (s) => `${s.toFixed(1)} s`;
    const context = vm.createContext({ state: { page: "" }, fx, duration, METHOD_NAMES: { iwave: "iWaveRx", normal: "一般" } });
    for (const name of ["help.js", "wifi.js", "lab.js", "iqrec.js", "frontend.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
    console.log(JSON.stringify(vm.runInContext(expression, context)));
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class PageTest(unittest.TestCase):
    DISK = {"free_bytes": 50e9, "used_bytes": 9e9, "total_bytes": 500e9, "reserve_bytes": 2e9, "folder": "/x"}

    def run_js(self, expression):
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_every_id_exists_and_fields_have_help(self):
        used = set(re.findall(r'["`]#([a-z][\w-]+)', (STATIC / "iqrec.js").read_text(encoding="utf-8")))
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        used = {i for i in used if not re.fullmatch(r"[0-9a-f]{6}|ffffff\d\d", i)}
        self.assertGreater(len(used), 25)
        self.assertEqual({i for i in used if f'id="{i}"' not in html}, set())
        self.assertEqual(self.run_js("[IQREC_SPECS, IQREC_META_SPECS].flat().map((s) => `field/${s.help || s.key}`).filter((key) => !HELP[key])"), [])

    def test_size_and_time_left(self):
        size, room, text, over = self.run_js(f"""(() => {{ const disk = {json.dumps(self.DISK)}, f = iqrecDefaults();
            return [iqrecBytes(f), iqrecRoom(f, disk), iqrecCalc(f, disk), iqrecProblem({{ ...f, duration_s: 200 }}, disk)]; }})()""")
        self.assertEqual(size, 10 * recording.RATE_HZ * recording.SAMPLE_BYTES)
        self.assertAlmostEqual(room, 48e9 / 307.2e6, places=6)
        self.assertIn("預估大小 3.07 GB（每秒 307.2 MB）", text)
        self.assertIn("空間不足", over)

    def test_form_makes_a_valid_chain(self):
        for change in ({}, {"tune": "normal", "sample_rate_msps": 10, "bandwidth_mhz": 8, "centre_mhz": 433.92}):
            made = self.run_js(f"iqrecChain({{ ...iqrecDefaults(), ...{json.dumps(change)} }})")
            out = validate_chain(made["chain"])["steps"][0]
            self.assertEqual(out["entries"][0]["centre_mhz"], change.get("centre_mhz", 2440))
        self.assertEqual(self.run_js("IQREC_MAX_S"), recording.MAX_IQ_DURATION_S)

    def test_old_recordings_have_no_model(self):
        meta = {"created": 1.0, "samples": 100, "rate_hz": 76.8e6, "bandwidth_mhz": 56, "antenna": 0, "gaps": 0, "device": {},
                "segments": [{"t": 1.0, "centre_mhz": 2437, "gain_db": 30}]}
        rows = dict(row[:2] for row in self.run_js(f"iqrecMetaRows({json.dumps(meta)}, '/a')"))
        self.assertEqual((rows.get("機種"), rows["接收方式"], rows["檔案"]), (None, "iWaveRx", "/a"))


class DeviceTest(unittest.TestCase):
    """一般 libbladeRF 的錄製：用帶時戳的串流，先丟掉穩定前的樣本，最後還原。"""

    def test_general_recording(self):
        calls = []

        class Handle:
            def __getattr__(self, name):
                return lambda *a, **k: calls.append(name)

            def sync_rx(self, buffer, count, timeout, meta):
                calls.append(count)
                meta.actual_count, meta.timestamp = count, len(calls)

        blade = device.BladeDevice.__new__(device.BladeDevice)
        blade.handle, blade._receiver, blade._stream_channel, blade._stft_reader = Handle(), None, None, None
        blade._stream, blade._manual_gain = dict(device.DEFAULT_STREAM), set()
        blade._forget_rf_state()
        fake = SimpleNamespace(CHANNEL_RX=lambda c: c, GainMode=SimpleNamespace(Manual=1), ChannelLayout=SimpleNamespace(RX_X1=0),
                               Format=SimpleNamespace(SC16_Q11_META=1), ffi=SimpleNamespace(new=lambda _: SimpleNamespace()))
        got = []
        from contextlib import nullcontext
        with mock.patch.object(device, "_bladerf", fake):
            blade.record_iq_general(915_000_000, 0.8, 20, 120_000, 1, lambda: np.zeros((1 << 20, 2), np.int16),
                                    lambda buffer, count, stamp: got.append(count), lambda: False, lambda stage: nullcontext(), RATE)
        self.assertEqual(got, [0, 50_000, 50_000, 20_000])       # 10 ms 的穩定時間（10,000 點）不存，之後每次最多 50 ms
        self.assertEqual(calls[-1], "enable_module")
        self.assertIsNone(blade._stream_channel)
        self.assertTrue(blade._needs_drain)


if __name__ == "__main__":
    unittest.main()
