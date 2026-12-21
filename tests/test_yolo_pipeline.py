"""YOLO 引擎、HTTP API，以及向 Monitor 借用裝置的整合測試（模擬來源、不推論，不需要硬體）。"""

import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np

try:
    import cv2  # noqa: F401
    import psutil  # noqa: F401
except ImportError as exc:
    raise unittest.SkipTest(f"YOLO 需要的套件沒有安裝：{exc}")

from bladerf_monitor.device import DeviceError
from bladerf_monitor.server import Monitor, NotFound, make_server
from bladerf_monitor.session import Session
from bladerf_monitor.yolo import config as cfg
from bladerf_monitor.yolo import bench, service
from bladerf_monitor.yolo.frames import Frame
from bladerf_monitor.yolo.pipeline import Engine
from bladerf_monitor.yolo.sources.base import FrameSource, SourceError
from tests.test_monitor import FakeDevice


def make_engine(tmp: Path, **patch) -> Engine:
    settings = cfg.defaults()
    settings["source"].update(type="synthetic", realtime=False)
    settings["spectrogram"]["engine"] = "numpy"
    for section, fields in patch.items():
        settings[section].update(fields)
    (tmp / "iq").mkdir(exist_ok=True)
    (tmp / "spectrogram").mkdir(exist_ok=True)
    return Engine(settings, data_dir=tmp, model_dirs=[], ismartwave_dir=None, settings_path=None)


def wait_processed(engine: Engine, n: int, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = engine.status()
        if st["state"] == "error":
            raise AssertionError(st["error"])
        if st["throughput"]["processed"] >= n:
            return st
        time.sleep(0.1)
    raise AssertionError("逾時")


class EngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        (self.tmp / "iq").mkdir()
        (self.tmp / "spectrogram").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_synthetic_pipeline_reports_all_stages(self):
        for pipelined in (True, False):
            engine = make_engine(self.tmp, source={"pipelined": pipelined})
            try:
                engine.start()
                st = wait_processed(engine, 4)
                stages = st["stats"]["stages"]
                for key in ("acquire.total", "stft.fft", "stft.total", "pre.uint8", "pre.resize",
                            "model.infer", "model.post", "process.total", "e2e"):
                    self.assertIn(key, stages, key)
                self.assertEqual(st["geometry"]["shape"], [3514, 312])
                self.assertEqual(st["latest"]["spectrogram_shape"], [3514, 312])
                img = engine.image("spectrogram", rotate=True, boxes=True, colormap="turbo")
                self.assertEqual(img[:2], b"\xff\xd8")
                # 即時改 STFT 參數，下一張生效
                engine.apply_settings({"spectrogram": {"fft_size": 512, "overlap": 0.5}})
                done = st["throughput"]["processed"]
                st = wait_processed(engine, done + 3)
                self.assertEqual(st["latest"]["spectrogram_shape"], [3679, 416])
                saved = engine.save_snapshot()
                self.assertTrue((self.tmp / "iq" / saved["file"]).is_file())
            finally:
                engine.shutdown()
            self.assertEqual(engine.status()["state"], "idle")

    def test_per_frequency_slots_and_seq_images(self):
        freqs = [2425.0, 2475.0, 5800.0]
        # 不分執行緒就不會丟張，每個頻點一定輪得到
        engine = make_engine(self.tmp, source={"pipelined": False}, rf={"frequencies_mhz": freqs, "hop": True})
        try:
            engine.start()
            wait_processed(engine, 8)
            view = engine.detections_view()
            self.assertEqual(view["frequencies_mhz"], freqs)
            slots = {s["fc_mhz"]: s for s in view["slots"]}
            self.assertEqual(set(slots), set(freqs))
            for s in slots.values():
                self.assertGreaterEqual(s["count"], 1)
                self.assertEqual(s["latest"]["center_freq_mhz"], s["fc_mhz"])
                self.assertEqual(s["latest"]["input_hw"], [1280, 128])
                self.assertNotIn("u8", s["latest"])
            # 依 seq 取圖：回傳的就是那一張
            seq = slots[2425.0]["latest"]["seq"]
            out = engine.render_image("model_input", seq=seq, rotate=True, boxes=True,
                                      colormap="gray", long_side=480)
            if out is not None:   # 這張可能剛好被擠出記憶體
                self.assertEqual(out[1], seq)
                self.assertEqual(out[0][:2], b"\xff\xd8")
            self.assertIsNone(engine.render_image("spectrogram", seq=10 ** 9, rotate=False,
                                                  boxes=True, colormap="viridis"))
        finally:
            engine.shutdown()

    def test_restart_clears_history(self):
        engine = make_engine(self.tmp, source={"pipelined": False})
        try:
            engine.start()
            wait_processed(engine, 5)
            engine.stop()
            engine.start()
            wait_processed(engine, 1)
            seqs = [h["seq"] for h in engine.history()["frames"]]
            self.assertEqual(seqs, sorted(set(seqs)))   # 上一輪的序號不會混進來
            self.assertEqual(seqs[0], 1)
        finally:
            engine.shutdown()

    def test_spectrogram_source_skips_stft(self):
        np.save(self.tmp / "spectrogram" / "s.npy", np.random.default_rng(0).normal(-80, 5, (2, 500, 100)).astype(np.float32))
        engine = make_engine(self.tmp, source={"type": "spectrogram_file", "file": "s.npy"})
        try:
            engine.start()
            st = wait_processed(engine, 3)
            self.assertNotIn("stft.total", st["stats"]["stages"])
            self.assertIn("pre.total", st["stats"]["stages"])
            self.assertEqual(st["latest"]["kind"], "spectrogram")
        finally:
            engine.shutdown()

    def test_iq_file_replay_and_missing_file_error(self):
        iq = (np.random.default_rng(1).standard_normal(1_000_000) * 0.01).astype(np.float32)
        (iq.view(np.complex64)[:500_000]).tofile(self.tmp / "iq" / "short.cf32")
        engine = make_engine(self.tmp, source={"type": "iq_file", "file": "short.cf32"})
        try:
            engine.start()
            deadline = time.time() + 20
            while engine.status()["state"] not in ("error",) and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(engine.status()["state"], "error")
            self.assertIn("少於一次擷取", engine.status()["error"])
        finally:
            engine.shutdown()


class FakeBladeSource(FrameSource):
    """會開裝置的來源；記下開啟時 Monitor 是否已經放開裝置。"""

    provides = "spectrogram"
    session = None
    fail_open = False
    opened_while_held = None

    def open(self):
        cls = type(self)
        cls.opened_while_held = cls.session is not None and cls.session.device is not None
        if cls.fail_open:
            raise SourceError("開啟失敗")

    def read(self):
        time.sleep(0.005)
        return Frame(seq=self._next_seq(), source="synthetic", center_freq_hz=2.425e9, sample_rate_hz=61.44e6,
                     bandwidth_hz=50e6, captured_at=time.time(), capture_started=time.perf_counter(),
                     spectrogram_db=np.random.default_rng(0).normal(-80, 5, (200, 100)).astype(np.float32))


class MonitorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.present = [{"serial": "abc", "usb_bus": 1, "usb_addr": 2}]
        self.devices = []

        def open_device(serial):
            if not self.present:
                raise DeviceError("找不到這片 bladeRF，可能已拔除")
            self.devices.append(FakeDevice(serial))
            return self.devices[-1]

        self.monitor = Monitor(Path(self._tmp.name) / "presets.json",
                               session_factory=lambda serial: Session(serial, open_device),
                               list_devices=lambda: list(self.present))
        self.addCleanup(self.monitor.close)

    def wait_state(self, *states, timeout=20):
        engine = self.monitor.yolo()
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = engine.status()
            if status["state"] in states:
                return status
            time.sleep(0.02)
        raise AssertionError(f"逾時，目前 {status['state']}：{status['error']}")


class LendingTest(MonitorTestCase):
    """YOLO 與其他頁面共用同一片裝置。"""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("bladerf_monitor.yolo.pipeline.create_source",
                             lambda settings, data_dir, guard: FakeBladeSource(settings))
        patcher.start()
        self.addCleanup(patcher.stop)
        FakeBladeSource.session, FakeBladeSource.fail_open, FakeBladeSource.opened_while_held = None, False, None
        self.assertEqual(self.monitor.yolo().settings["source"]["type"], "bladerf")

    def connect(self):
        FakeBladeSource.session = self.monitor.connect("abc")
        return FakeBladeSource.session

    def test_connected_device_is_lent_and_taken_back(self):
        session, engine = self.connect(), self.monitor.yolo()
        engine.start()
        wait_processed(engine, 2)
        self.assertTrue(self.devices[0].closed)
        self.assertIs(FakeBladeSource.opened_while_held, False)
        self.assertEqual(session.status()["lent_to"], "YOLO 辨識")
        self.assertEqual(self.monitor.devices()[0]["lent_to"], "YOLO 辨識")
        self.assertEqual(self.monitor.yolo_state(), {"active": True, "serial": "abc"})
        session.refresh_telemetry()
        session.stop()
        for action in (lambda: session.start({"loops": 1, "steps": []}), lambda: self.monitor.disconnect("abc")):
            with self.assertRaisesRegex(ValueError, "請先停止 YOLO 辨識"):
                action()
        engine.stop()
        self.assertIsNone(session.status()["lent_to"])
        self.assertEqual(len(self.devices), 2)
        self.assertIs(session.device, self.devices[1])
        self.assertFalse(self.devices[1].closed)
        self.assertIs(self.monitor.session("abc"), session)

    def test_unconnected_device_stays_unconnected(self):
        engine = self.monitor.yolo()
        engine.start()
        wait_processed(engine, 1)
        with self.assertRaisesRegex(ValueError, "請先停止 YOLO 辨識"):
            self.monitor.connect("abc")
        engine.stop()
        self.assertEqual(self.devices, [])
        self.connect()

    def test_running_task_is_not_interrupted(self):
        session = self.connect()
        with mock.patch.object(Session, "running", True):
            self.monitor.yolo().start()
            self.assertIn("任務執行中", self.wait_state("error")["error"])
        self.assertIsNone(session.lent_to)
        self.assertFalse(self.devices[0].closed)

    def test_device_returns_after_a_failed_start(self):
        session = self.connect()
        FakeBladeSource.fail_open = True
        self.monitor.yolo().start()
        self.assertEqual(self.wait_state("error")["error"], "開啟失敗")
        self.assertIsNone(session.lent_to)
        self.assertIsNotNone(session.device)

    def test_unplugged_device_is_dropped(self):
        self.connect()
        engine = self.monitor.yolo()
        engine.start()
        wait_processed(engine, 1)
        self.present.clear()
        engine.stop()
        with self.assertRaises(NotFound):
            self.monitor.session("abc")
        self.assertIn("無法接回", engine.status()["messages"][-1]["text"])
        self.assertEqual(self.monitor.devices(), [])

    def test_yolo_blocks_library_switch_and_marks_bench(self):
        engine = self.monitor.yolo()
        engine.start()
        wait_processed(engine, 1)
        self.monitor.request_restart = lambda: None
        with self.assertRaisesRegex(ValueError, "YOLO"):
            self.monitor.switch_library("")
        self.monitor.bench = mock.Mock()
        self.monitor.start_bench()
        self.monitor.bench.start.assert_called_once_with(True)

    def test_no_device(self):
        self.present.clear()
        self.monitor.yolo().start()
        self.assertIn("找不到 bladeRF", self.wait_state("error")["error"])


class ServiceTest(unittest.TestCase):
    def test_options_and_saved_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "m.pt"
            model.write_bytes(b"x")
            args = bench.parse_args(["--model", str(model), "--source", "synthetic"])
            engine = service.create_engine(Path(folder) / "yolo", args)
            engine.shutdown()
            saved = json.loads((Path(folder) / "yolo" / "settings.json").read_text())
            self.assertEqual((saved["model"]["path"], saved["source"]["type"]), (str(model.resolve()), "synthetic"))
            engine = service.create_engine(Path(folder) / "yolo", persist=False)
            engine.shutdown()
            self.assertEqual(engine.settings["source"]["type"], "bladerf")

    def test_choose_from_the_model_folder(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(service, "ROOT", Path(folder)):
            for name in ("a.hef", "b.hef", "notes.txt"):
                (Path(folder) / "model" / name).parent.mkdir(exist_ok=True)
                (Path(folder) / "model" / name).write_bytes(b"x")
            engine = service.create_engine(Path(folder) / "yolo")
            self.addCleanup(engine.shutdown)
            options = engine.options()
            here = [m for m in options["models"] if m["dir"] == str(Path(folder) / "model")]
            self.assertEqual([m["name"] for m in here], ["a.hef", "b.hef"])
            self.assertIn("hailo", options["backends"])
            engine.apply_settings({"model": {"path": here[1]["path"]}})
            self.assertEqual(engine.settings["model"]["path"], here[1]["path"])

    def test_bench_prints_a_report(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as out:
            args = bench.parse_args(["--source", "synthetic", "--model", "none", "-n", "2", "--json",
                                     "--set", "spectrogram.engine=numpy", "--set", "source.realtime=false"])
            bench.run(args, Path(folder))
        report = json.loads(out.getvalue())
        self.assertGreaterEqual(report["throughput"]["processed"], 2)
        self.assertEqual(report["geometry"]["shape"], [3514, 312])


class ServerTest(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.server = make_server("127.0.0.1", 0, self.monitor)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _req(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_endpoints(self):
        self.assertIsNone(json.loads(self._req("/api/system")[1])["yolo"])
        code, body, _ = self._req("/api/yolo/options")
        self.assertEqual(code, 200)
        self.assertIn("windows", json.loads(body))
        for patch in ({"source": {"type": "synthetic", "realtime": False}},
                      {"spectrogram": {"window": "hann", "engine": "numpy"}}):
            self.assertEqual(self._req("/api/yolo/settings", patch)[0], 200)
        code, body, _ = self._req("/api/yolo/settings", {"spectrogram": {"fft_size": 0}})
        self.assertEqual(code, 400)
        self.assertIn("FFT size", json.loads(body)["error"])
        self.assertEqual(self._req("/api/yolo/image/spectrogram.jpg?cmap=../../x")[0], 400)
        for path in ("/../etc/passwd", "/api/yolo/", "/api/yolo/nope"):
            self.assertEqual(self._req(path)[0], 404, path)
        self.assertEqual(self._req("/api/yolo/nope", {})[0], 404)
        self.assertEqual(self._req("/api/yolo/snapshot", {})[0], 400)

        self.assertEqual(self._req("/api/yolo/start", {})[0], 200)
        wait_processed(self.monitor.yolo(), 2)
        status = json.loads(self._req("/api/yolo/status")[1])
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["settings"]["spectrogram"]["window"], "hann")
        self.assertEqual(json.loads(self._req("/api/system")[1])["yolo"], {"active": True, "serial": None})
        self.assertTrue(json.loads(self._req("/api/yolo/history?since=0")[1])["frames"])

        code, body, headers = self._req("/api/yolo/image/spectrogram.jpg?size=99999")
        self.assertEqual((code, headers["Content-Type"], body[:2]), (200, "image/jpeg", b"\xff\xd8"))
        view = json.loads(self._req("/api/yolo/detections")[1])
        seq = view["slots"][0]["latest"]["seq"]
        code, _, headers = self._req(f"/api/yolo/image/spectrogram.jpg?seq={seq}")
        self.assertTrue(code == 404 or headers["X-Frame-Seq"] == str(seq))   # 可能已被新的取代
        self.assertEqual(self._req("/api/yolo/image/spectrogram.jpg?seq=999999999")[0], 404)
        self.assertIn("attachment", self._req("/api/yolo/export")[2]["Content-Disposition"])
        self.assertEqual(self._req("/api/yolo/stop", {})[0], 200)
        for path in ("/detections", "/yolo.js", "/yolo-help.js", "/charts.js"):
            self.assertEqual(self._req(path)[0], 200, path)

    def test_missing_packages_only_affect_yolo(self):
        with mock.patch.dict(sys.modules, {"bladerf_monitor.yolo.service": None}), \
                mock.patch.object(sys.modules["bladerf_monitor.yolo"], "service", create=True):
            del sys.modules["bladerf_monitor.yolo"].service   # 已匯入過的子模組會留在套件上
            code, body, _ = self._req("/api/yolo/status")
        self.assertEqual(code, 400)
        self.assertIn("需要的套件沒有裝好", json.loads(body)["error"])
        self.assertEqual(self._req("/api/devices")[0], 200)


if __name__ == "__main__":
    unittest.main()
