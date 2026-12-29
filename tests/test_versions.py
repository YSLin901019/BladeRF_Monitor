"""版本管理：影像掃描、配對 libbladeRF、載入與燒錄的流程，以及網頁的能力判斷。全部用假的影像與板子。"""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from bladerf_monitor import fpga, images, program, versions
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from tests.test_monitor import FakeDevice

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
TABLE = fpga.load_table()
STFT = "iwave_rx_stft-v1.0.3-xA4.rbf"
V14 = "iwave_rx-v1.4.0-xA4.rbf"


def write_image(folder: Path, name: str, data: bytes, checksum: str | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    (folder / f"{name}.sha256").write_text(f"{checksum or hashlib.sha256(data).hexdigest()}  {name}\n")


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)


def library(name, version, wifi=0, stft=False, **extra):
    return {"id": name, "name": name, "version": version, "wifi_channels": wifi, "stft": stft, **extra}


class ScanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "parent"
        self.repo = self.root / "bladerf"
        self.repo.mkdir(parents=True)
        self.images = images.Images(Path(temp.name) / "cache", TABLE, self.root)

    def names(self):
        return [i["file"] for i in self.images.scan(refresh=True)["images"]]

    def test_images_in_other_branches_are_found_without_switching(self):
        git(self.repo, "init", "-q", "-b", "main")
        write_image(self.repo / "fpga/images", V14, b"v1.4.0")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "a")
        git(self.repo, "tag", "v1.4.0")
        git(self.repo, "checkout", "-q", "-b", "stft")
        git(self.repo, "rm", "-q", "-r", "fpga")
        write_image(self.repo / "fpga/images", STFT, b"stft")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "b")
        self.assertEqual(self.names(), [V14, STFT])
        newest, stft = self.images.scan()["images"]
        self.assertEqual(newest["places"], ["bladerf（git：main、v1.4.0）"])
        self.assertEqual(len(stft["places"]), 2)     # 工作目錄與 git 是同一張，只列一次
        self.assertEqual(self.images.fetch(newest["id"]).read_bytes(), b"v1.4.0")
        self.assertEqual(self.images.scan()["projects"][0]["branch"], "stft")
        self.assertFalse((self.repo / "fpga/images" / V14).exists())

    def test_only_release_names_are_listed(self):
        write_image(self.repo / "fpga/images", V14, b"a")
        write_image(self.repo / "fpga/images", "hostedxA4.rbf", b"b")
        write_image(self.repo / ".build/fpga/try1", "iwave_rx-v1.5.0-xA4.rbf", b"c")
        self.assertEqual(self.names(), [V14])

    def test_hosted_image_comes_from_git_only(self):
        """含 TX 的原廠功能影像沒有 .sha256，只認 git 紀錄裡的內容。"""
        name = "hostedxA4-0.16.0-S.2.rbf"
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "results").mkdir()
        (self.repo / "results" / name).write_bytes(b"hosted")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "a")
        (self.repo / "results" / name).write_bytes(b"changed later")
        (image,) = self.images.scan(refresh=True)["images"]
        self.assertEqual((image["kind"], image["tx"], image["features"]["sweep"], image["problem"]), ("hosted", True, False, None))
        self.assertEqual(image["reports"], ["0.16.0-S.2", "0.16.102"])      # 各版 libbladeRF 的寫法不同
        self.assertEqual(self.images.fetch(image["id"]).read_bytes(), b"hosted")
        iwave, own, stft = library("a", "2.6.1-iWaveRx.1.6.1", 3), library("b", "2.6.1-S.2"), library("c", "2.6.1-iWaveRx.1.0.4", stft=True)
        for libraries, expected in (([iwave, own, stft], ("b", True)), ([iwave, stft], ("a", False)), ([stft], None)):
            found = images.pair(image, libraries, {})
            self.assertEqual(found and (found["id"], found["exact"]), expected)

    def test_ext_images_and_their_library(self):
        """bladeRF2_sweep_ext：S.1 沒有原始碼，用 S.2 的 libbladeRF；iWaveRx 影像不能用它。"""
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "results").mkdir()
        for name in ("hostedxA4-0.16.0-S.1.rbf", "sweepxA4-0.16.0-S.2.rbf"):
            (self.repo / "results" / name).write_bytes(name.encode())
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "a")
        hosted, sweep = self.images.scan(refresh=True)["images"]
        self.assertEqual((hosted["kind"], sweep["kind"], sweep["tx"], sweep["features"]["sweep"]), ("hosted", "sweep", False, True))
        releases = {"0.16.0-S.2": {"commit": "x"}, "1.6.1": {"commit": "y"}}
        self.assertEqual([images.release_for(i, releases) for i in (hosted, sweep)], ["0.16.0-S.2"] * 2)
        self.assertTrue(images.pair(hosted, [library("b", "2.6.1-S.2")], releases)["exact"])
        self.assertIsNone(images.pair({"version": "1.6.1", "stft": False}, [library("b", "2.6.1-S.2")], releases))
        self.assertIsNone(images.release_for({"version": "9.9.9"}, releases))

    def test_renamed_stft_image_is_the_released_version(self):
        """時頻圖版 v1.0.3 在開發期間的檔名是 v1.0.2，是同一個檔案，不能去建置 v1.0.2（那不是時頻圖版）。"""
        write_image(self.repo / "fpga/images", "iwave_rx_stft-v1.0.2-xA4.rbf", b"same")
        write_image(self.root / "other/fpga/images", STFT, b"same")
        (image,) = self.images.scan(refresh=True)["images"]
        self.assertEqual((image["version"], image["file"], len(image["places"])), ("1.0.3", STFT, 2))

    def test_reported_versions(self):
        old = ["0.16.0-S.2", "0.16.102"]
        for args, expected in ((("iwave", "1.6.1", None), ["1.6.1"]), (("iwave", "1.4.0", "61ead329"), ["1.4.0"]), (("iwave", "1.4.0", "021d747ee3"), old),
                               (("iwave", "1.0.2", None), old), (("stft", "1.0.4", None), old), (("hosted", "0.16.0-S.1", None), ["0.16.0-S.1", "0.16.101"])):
            self.assertEqual(images.reports(*args), expected, args)

    def test_dual_antenna_image_needs_the_next_release(self):
        """xA9 的影像檔名是 v1.0.0，但主機程式從 v1.0.1 才有雙天線解碼。"""
        releases = {"1.0.0": {"commit": "a"}, "1.0.1": {"commit": "b"}}
        self.assertEqual([images.release_for({"version": "1.0.0", "size": size}, releases) for size in ("A4", "A9")], ["1.0.0", "1.0.1"])

    def test_damaged_or_unverifiable_image_is_refused(self):
        write_image(self.repo / "fpga/images", V14, b"broken", checksum="0" * 64)
        write_image(self.repo / "fpga/images", STFT, b"x")
        (self.repo / "fpga/images" / f"{STFT}.sha256").unlink()
        self.names()
        damaged, unknown = self.images.scan()["images"]
        with self.assertRaisesRegex(ValueError, "損壞"):
            self.images.fetch(damaged["id"])
        with self.assertRaisesRegex(ValueError, "沒有 .sha256"):
            self.images.fetch(unknown["id"])

    def test_only_listed_images_can_be_chosen(self):
        for bad in ("/etc/passwd", "../x", None, ["a"]):
            with self.assertRaisesRegex(ValueError, "不在可選"):
                self.images.fetch(bad)

    def test_features(self):
        def of(name):
            return images.features(images.NAME.match(name), TABLE)
        self.assertEqual(of(V14)["wifi"], 3)
        self.assertEqual(of("iwave_rx-v1.1.0-xA4.rbf")["fft_points"], 256)
        self.assertEqual(of("iwave_rx-v1.0.1-xA4.rbf")["wifi"], 1)
        self.assertEqual((of(STFT)["stft"], of(STFT)["sweep"]), (True, False))
        self.assertIsNone(of("iwave_rx-v9.0.0-xA4.rbf"))
        for version in ("1.0.0", "1.0.1", "1.0.2", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0", "1.6.0", "1.6.1"):
            self.assertIsNotNone(of(f"iwave_rx-v{version}-xA4.rbf"), version)       # 已發行的都要認得

    def test_pairing_prefers_same_version_and_never_mixes_kinds(self):
        image = {"version": "1.2.0", "stft": False}
        new, old = library("new", "2.6.1-iWaveRx.1.4.0", 3), library("old", "2.6.1-iWaveRx.1.1.0", 2)
        stft = library("stft", "2.6.1-iWaveRx.1.0.3", stft=True)
        broken = library("broken", "2.6.1-iWaveRx.1.2.0", 2, error="壞了")
        found = images.pair(image, [old, stft, new, broken], {})
        self.assertEqual((found["id"], found["exact"]), ("new", False))
        exact = library("git", "2.6.1-git-389911f", 2)
        found = images.pair(image, [new, exact], {"1.2.0": {"commit": "389911f0123"}})
        self.assertEqual((found["id"], found["exact"], found["version"]), ("git", True, "1.2.0"))
        self.assertEqual(images.pair({"version": "1.0.3", "stft": True}, [new, stft], {})["id"], "stft")
        self.assertIsNone(images.pair({"version": "1.0.3", "stft": True}, [new, old], {}))
        newer = library("newer", "2.6.1-iWaveRx.1.0.4", stft=True)
        self.assertIsNone(images.pair({"version": "1.0.4", "stft": True}, [stft], {}))       # 舊的時頻圖版讀不懂新影像
        self.assertEqual(images.pair({"version": "1.0.3", "stft": True}, [newer], {})["id"], "newer")


class OperateTest(unittest.TestCase):
    """子程序內實際操作板子的部分，用假的 Python binding。"""

    def setUp(self):
        class BladeRFError(Exception):
            pass

        self.handle = mock.Mock(board_name="bladerf2")
        self.handle.get_fpga_size.return_value = 49
        self.handle.get_fpga_version.return_value.describe = "0.15.3"
        self.api = types.SimpleNamespace(BladeRFError=BladeRFError, BladeRF=mock.Mock(return_value=self.handle),
                                         get_device_list=lambda: [types.SimpleNamespace(serial_str="s1")])
        self.device = types.SimpleNamespace(_bladerf=self.api, IMPORT_ERROR=None)

    def run_it(self, serial="s1", size="A4", target="ram"):
        return program._operate(self.device, serial, "/x.rbf", size, target)

    def test_ram_and_flash_call_different_functions(self):
        self.assertEqual(self.run_it()["fpga"], "0.15.3")
        self.handle.load_fpga.assert_called_once_with("/x.rbf")
        self.handle.flash_fpga.assert_not_called()
        self.run_it(target="flash")
        self.handle.flash_fpga.assert_called_once_with("/x.rbf")
        self.assertEqual(self.handle.close.call_count, 3)      # RAM 載入後會重新開啟一次

    def test_ram_load_is_confirmed_by_reopening(self):
        """載入回報成功但之後開不起來：略過 FPGA 開啟、再載入一次。"""
        dead, skipped = [], []

        def open_board(devinfo):
            skip = "BLADERF_FORCE_NO_FPGA_PRESENT" in program.os.environ
            skipped.append(skip)
            if dead and not skip:
                raise self.api.BladeRFError("timeout")
            return self.handle
        self.api.BladeRF.side_effect = open_board
        self.handle.load_fpga.side_effect = lambda path: dead.append(1) if self.handle.load_fpga.call_count == 1 else dead.clear()
        self.assertEqual(self.run_it()["fpga"], "0.15.3")
        self.assertEqual((self.handle.load_fpga.call_count, skipped), (2, [False, False, True, False]))
        self.assertEqual(self.handle.close.call_count, 3)
        self.assertNotIn("BLADERF_FORCE_NO_FPGA_PRESENT", program.os.environ)
        # 一直沒有回應：不能回報成功
        self.handle.load_fpga.side_effect = lambda path: dead.append(1)
        with self.assertRaisesRegex(program.ProgramError, "沒有回應.*拔掉"):
            self.run_it()

    def test_failed_load_is_not_success_even_if_the_old_image_still_runs(self):
        self.handle.load_fpga.side_effect = self.api.BladeRFError("io")
        with self.assertRaisesRegex(program.ProgramError, "載入失敗"):
            self.run_it()
        self.assertEqual(self.handle.load_fpga.call_count, program.LOAD_ATTEMPTS)

    def test_wrong_board_is_never_written(self):
        for kwargs, text in (({"size": "A9", "target": "flash"}, "沒有寫入"), ({"serial": "other"}, "找不到")):
            with self.assertRaisesRegex(program.ProgramError, text):
                self.run_it(**kwargs)
        self.handle.flash_fpga.assert_not_called()

    def test_failure_closes_the_board(self):
        self.handle.flash_fpga.side_effect = self.api.BladeRFError("bad")
        with self.assertRaisesRegex(program.ProgramError, "請重新寫入"):
            self.run_it(target="flash")
        self.handle.close.assert_called_once()


class ProgramTest(unittest.TestCase):
    def run_child(self, code):
        steps = []
        real = subprocess.Popen
        with mock.patch.object(program.library, "environment", return_value=None) as env, \
                mock.patch.object(program.subprocess, "Popen", lambda args, **kw: real([sys.executable, "-c", code], **{**kw, "env": None})):
            env.return_value = {}
            return steps, program.program("s", Path("/x"), "A4", "flash", "", lambda *step: steps.append(step))

    def test_progress_and_result(self):
        steps, result = self.run_child("import sys; sys.stderr.write('[INFO] Erasing block 4 (50%)...\\r[INFO] Writing page 9 (7%)...\\r"
                                       "[INFO] Reading page 9 (100%)...\\n'); print('noise'); print('{\"seconds\": 1.5}')")
        self.assertEqual(steps, [("抹除 flash", 50), ("寫入 flash", 7), ("讀回比對", 100)])
        self.assertEqual(result, {"seconds": 1.5})

    def test_errors(self):
        with self.assertRaisesRegex(program.ProgramError, "裝置不見了"):
            self.run_child("print('{\"error\": \"裝置不見了\"}')")
        with self.assertRaisesRegex(program.ProgramError, "意外結束.*最後一行"):
            self.run_child("import sys; sys.stderr.write('最後一行\\n'); sys.exit(3)")


class JobTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        write_image(folder / "parent/bladerf/fpga/images", V14, b"v1.4.0")
        write_image(folder / "parent/bladerf/fpga/images", STFT, b"stft")
        self.monitor = Monitor(folder / "data/presets.json", session_factory=lambda s: Session(s, FakeDevice),
                               list_devices=lambda: [{"serial": "fake"}])
        self.libraries = mock.Mock(instance="i1")
        self.libraries.status.return_value = {"current": "new", "selected": "new", "instance": "i1", "libraries": [
            library("new", "2.6.1-iWaveRx.1.4.0", 3), library("stft", "2.6.1-iWaveRx.1.0.3", stft=True)]}
        self.monitor.libraries = self.libraries
        self.calls, self.gate = [], threading.Event()
        self.gate.set()
        self.error = None

        def programmer(serial, path, size, target, prefix, progress):
            self.calls.append((serial, path.name, size, target, prefix))
            progress("寫入", 50)
            self.gate.wait(5)
            if self.error:
                raise program.ProgramError(self.error)
            return {"seconds": 1.0}
        self.versions = self.monitor.versions = versions.Versions(folder / "data", TABLE, self.libraries, self.monitor, folder / "parent", programmer)
        self.monitor.request_restart = mock.Mock()
        self.addCleanup(self.monitor.close)
        self.addCleanup(self.gate.set)
        self.ids = {i["file"]: i["id"] for i in self.versions.status()["images"]}

    def load(self, name=V14, target="ram", **extra):
        return self.versions.load({"serial": "fake", "image": self.ids[name], "target": target, **extra})

    def finish(self):
        self.gate.set()
        self.versions._thread.join(5)
        return self.versions.job()

    def test_connected_board_is_lent_and_taken_back(self):
        session = self.monitor.connect("fake")
        self.gate.clear()
        self.load()
        self.assertEqual(session.lent_to, "版本管理")
        self.assertEqual(self.monitor.devices()[0]["lent_to"], "版本管理")
        with self.assertRaisesRegex(ValueError, "已有載入"):
            self.load()
        for refused in (lambda: self.monitor.switch_library("new"), self.monitor.start_bench, lambda: self.monitor.start_lab("play", {}),
                        lambda: self.monitor.lend_device("fake")):
            with self.assertRaises(ValueError):
                refused()
        job = self.finish()
        self.assertEqual((job["error"], job["stage"], session.lent_to), (None, "完成", None))
        self.assertEqual(self.calls, [("fake", V14, "A4", "ram", "new")])
        self.assertEqual(self.versions.status()["records"]["fake"]["ram"]["image"], self.ids[V14])
        self.monitor.request_restart.assert_not_called()

    def test_paired_library_is_used_and_switched_after_ram(self):
        self.load(STFT, switch=True)
        self.assertIsNone(self.finish()["error"])
        self.assertEqual(self.calls[0][-1], "stft")
        self.assertEqual(self.monitor.next_library, "stft")
        self.monitor.request_restart.assert_called_once()

    def test_flash_needs_typed_confirmation(self):
        for confirm in (None, "flash", "yes"):
            with self.assertRaisesRegex(ValueError, "FLASH"):
                self.load(target="flash", confirm=confirm)
        self.assertEqual(self.calls, [])

    def test_flash_alone_does_not_switch_library(self):
        """板子還在執行舊影像，重新上電後才需要換。"""
        self.load(STFT, "flash", confirm="FLASH", switch=True)
        self.finish()
        self.monitor.request_restart.assert_not_called()
        self.load(STFT, "flash", confirm="FLASH", switch=True, also_ram=True)
        self.finish()
        self.assertEqual([c[3] for c in self.calls], ["flash", "flash", "ram"])
        self.monitor.request_restart.assert_called_once()

    def test_failure_returns_the_board(self):
        session = self.monitor.connect("fake")
        self.error = "影像是 xA9 用的"
        self.load(STFT, "flash", confirm="FLASH", switch=True, also_ram=True)
        job = self.finish()
        self.assertEqual((job["error"], len(self.calls), session.lent_to), ("影像是 xA9 用的", 1, None))
        self.assertEqual(self.versions.status()["records"], {})
        self.monitor.request_restart.assert_not_called()

    def test_refused_while_a_task_runs(self):
        session = self.monitor.connect("fake")
        with mock.patch.object(type(session), "running", True), self.assertRaisesRegex(ValueError, "請先停止"):
            self.load()
        self.assertEqual(self.calls, [])

    def test_close_waits_for_the_write(self):
        self.gate.clear()
        self.load(target="flash", confirm="FLASH")
        closing = threading.Thread(target=self.versions.close)
        closing.start()
        closing.join(.2)
        self.assertTrue(closing.is_alive())
        self.gate.set()
        closing.join(5)
        self.assertIsNone(self.versions.job()["error"])

    def test_build_only_known_versions(self):
        for bad in ("9.9.9", None, "1.4.0; rm"):
            with self.assertRaisesRegex(ValueError, "找不到這個版本"):
                self.versions.build(bad)

    def test_missing_library_can_be_built(self):
        """已有對應版本的不必建置；沒有的列出該建置哪一版，找不到原始碼就不列。"""
        def builds(releases):
            self.versions.images.scan()["releases"] = releases
            return {i["file"]: i["build"] for i in self.versions.status()["images"]}
        self.libraries.status.return_value["libraries"].pop()        # 拿掉時頻圖版的
        self.assertEqual(builds({"1.4.0": {"commit": "a"}, "1.0.3": {"commit": "b"}}), {V14: None, STFT: "1.0.3"})
        self.assertEqual(builds({}), {V14: None, STFT: None})

    def test_http(self):
        server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        def call(path, body=None):
            request = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        listed = call("/api/versions/list?refresh=1")
        self.assertEqual([i["library"]["id"] for i in listed["images"]], ["new", "stft"])
        self.assertNotIn("sources", listed["images"][0])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            call("/api/versions/load", {"serial": "fake", "image": self.ids[V14], "target": "flash"})
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(call("/api/versions/load", {"serial": "fake", "image": self.ids[V14], "target": "ram"})["job"]["serial"], "fake")
        self.finish()
        self.assertEqual(call("/api/versions/job")["job"]["stage"], "完成")
        with urllib.request.urlopen(base + "/versions.js", timeout=5) as response:
            self.assertIn(b"whyNot", response.read())


SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
    const context = vm.createContext({ state: {} });
    for (const name of ["help.js", "versions.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
    console.log(JSON.stringify(vm.runInContext(expression, context)));
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class PageTest(unittest.TestCase):
    def setUp(self):
        self.js = (STATIC / "versions.js").read_text(encoding="utf-8")
        self.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def run_js(self, expression):
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_ids_and_help_exist(self):
        used = set(re.findall(r'["`]#(ver-[\w-]+)', self.js))
        self.assertGreater(len(used), 15)
        self.assertEqual({i for i in used if f'id="{i}"' not in self.html}, set())
        keys = sorted(set(re.findall(r'data-help="(versions/[^"]+)"', self.html)))
        self.assertGreaterEqual(len(keys), 6)
        self.assertEqual(self.run_js(f"{json.dumps(keys)}.filter((key) => !HELP[key])"), [])

    def test_unsupported_features_have_a_reason(self):
        decode = {"supported": True, "iq": True, "sweep": True, "decode": True, "iq_16bit": True, "iq_antenna": True}
        stft = {"supported": True, "iq": True, "stft": True, "image_stft": True, "library_stft": True}
        cases = {"none": None, "decode": {"iwave": decode}, "stft": {"iwave": stft}, "old": {"iwave": None, "plan_sweep": True},
                 "mixed": {"iwave": {"image_stft": True, "mismatch": "不相符"}}}
        got = self.run_js(f"""Object.fromEntries(Object.entries({json.dumps(cases)}).map(([name, info]) =>
            [name, ["sweep", "iq", "stft", "wifi", "record", "lab", "versions"].filter((page) => whyNot(page, info))]))""")
        self.assertEqual(got, {"none": [], "decode": ["stft"], "stft": ["sweep", "wifi", "record"], "old": ["stft", "wifi", "record"],
                               "mixed": ["sweep", "stft", "wifi", "record"]})

    def test_nothing_is_hidden_for_lack_of_support(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertNotRegex(self.js + app, r"hidden = [^;]*(canRun|whyNot|quick_sweep)")
        self.assertEqual(set(re.findall(r'data-needs="(\w+)"', self.html)), {"sweep", "stft", "decode", "record", "tx"})

    def test_running_image_uses_records_only_when_they_fit(self):
        listed = [{"id": f"i{v}", "version": v, "size": "A4"} for v in ("1.4.0", "1.3.0", "1.2.0")]
        both = {"fpga_images": ["v1.4.0-xA4", "v1.3.0-xA4"], "fpga_source": "USB host (RAM)"}
        one = {"fpga_images": ["v1.2.0-xA4"], "fpga_source": "USB host (RAM)"}
        got = self.run_js(f"""[[{json.dumps(both)}, {{}}], [{json.dumps(both)}, {{ ram: {{ image: "i1.3.0" }} }}],
            [{json.dumps(one)}, {{ ram: {{ image: "i1.3.0" }} }}], [{json.dumps(both)}, {{ flash: {{ image: "i1.3.0" }} }}]]
            .map(([info, records]) => runningImage(info, {json.dumps(listed)}, records).id)""")
        self.assertEqual(got, ["", "i1.3.0", "i1.2.0", ""])

    def test_running_image_by_reported_version(self):
        old = ["0.16.0-S.2", "0.16.102"]
        listed = [{"id": "new", "name": "新", "version": "1.4.0", "size": "A4", "kind": "iwave", "table": "v1.4.0-xA4", "reports": ["1.4.0"]},
                  {"id": "old", "name": "舊", "version": "1.4.0", "size": "A4", "kind": "iwave", "table": "v1.4.0-xA4", "reports": old},
                  {"id": "a", "name": "甲", "version": "1.0.1", "size": "A4", "kind": "iwave", "table": "v1.0.2-xA4", "reports": old},
                  {"id": "hosted", "name": "原廠", "version": "0.16.0-S.2", "size": "A4", "kind": "hosted", "reports": old},
                  {"id": "sweep", "name": "掃頻", "version": "0.16.0-S.2", "size": "A4", "kind": "sweep", "reports": old}]
        board = {"fpga_size_kle": 49, "fpga_source": "USB host (RAM)", "iwave": {}}
        cases = [({"fpga": "1.4.0", "image_kinds": ["iwave"], "fpga_images": ["v1.4.0-xA4"]}, {}, "new"),
                 ({"fpga": "1.4.0", "image_kinds": ["iwave"], "fpga_images": ["v1.4.0-xA4"], "iwave": None}, {}, "new"),
                 ({"fpga": "0.16.0-S.2", "image_kinds": ["hosted"], "fpga_images": []}, {}, "hosted"),
                 ({"fpga": "0.16.102", "image_kinds": ["hosted"], "fpga_images": [], "iwave": None}, {"ram": {"image": "new"}}, "hosted"),
                 ({"fpga": "0.16.0-S.2", "image_kinds": ["iwave", "sweep"], "fpga_images": ["v1.0.2-xA4"]}, {}, ""),
                 ({"fpga": "0.16.0-S.2", "image_kinds": ["iwave", "sweep"], "fpga_images": ["v1.0.2-xA4"]}, {"ram": {"image": "sweep"}}, "sweep"),
                 ({"fpga": "1.9.0", "image_kinds": ["iwave"], "fpga_images": []}, {}, "")]
        got = self.run_js(f"""{json.dumps([[{**board, **info}, records] for info, records, _ in cases])}
            .map(([info, records]) => runningImage(info, {json.dumps(listed)}, records))""")
        self.assertEqual([g["id"] for g in got], [expected for *_, expected in cases])
        self.assertIn("甲、掃頻", got[4]["how"])
        self.assertIn("1.9.0", got[6]["how"])


if __name__ == "__main__":
    unittest.main()
