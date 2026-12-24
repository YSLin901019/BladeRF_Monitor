"""前端放大模組：以虛擬序列埠模擬 r4_lna_fw 韌體，測試協定、錯誤處理、任務紀錄、API 與網頁。不需要硬體。"""

import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import tty
import unittest
from pathlib import Path
from unittest import mock

from bladerf_monitor import frontend
from bladerf_monitor.frontend import FILTERS, FrontEnd, FrontEndError
from bladerf_monitor.server import Monitor, make_server
from bladerf_monitor.session import Session
from tests import REAL_LIST_BOARDS
from tests.test_iqrec import GeneralDevice, step
from tests.test_lab import Temporary

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"


class FakeArduino:
    """虛擬序列埠另一端的韌體；override 是 {指令: 要回的整行}，None 代表不回應。"""

    def __init__(self):
        self.master, slave = os.openpty()
        tty.setraw(slave)
        self._slave = slave               # 留著一個，關閉連線後 pty 才不會中斷
        self.port = os.ttyname(slave)
        self.iodir, self.gpio, self.commands, self.override = 0, 0xA424, [], {}
        self.write = 1
        threading.Thread(target=self._run, daemon=True).start()

    def board(self, name="A", instance="1-1"):
        return {"id": name, "name": "Nano R4", "port": self.port, "instance": instance}

    def say(self, text):
        os.write(self.master, (text + "\r\n").encode())

    def close(self):
        os.close(self._slave)      # 讓 _run 的 read 結束

    def _run(self):
        pending = b""
        while True:
            try:
                pending += os.read(self.master, 256)
            except OSError:
                os.close(self.master)
                return
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                if line.strip():
                    self._handle(line.decode())

    def _handle(self, line):
        self.commands.append(line)
        name = line.split()[0]
        if name in self.override:
            if self.override[name] is not None:
                self.say(self.override[name])
        elif name == "ID":
            self.say(f"OK ID R4_LNA fw=1 write={self.write}")
        elif name == "RAW":
            self.say(f"OK RAW addr=0x20 iodir={self.iodir:04X} gpio={self.gpio:04X} olat={self.gpio:04X} boot_applied=1")
        elif name == "SET":
            self.iodir, self.gpio = 0, int(line.split()[1], 16)
            self.say(f"OK SET addr=0x20 value={self.gpio:04X} gpio={self.gpio:04X}")
        elif name == "VOLT":
            self.say("OK VOLT sda_pct=98 scl_pct=100 sda_pu_pct=99 scl_pu_pct=100")
        elif name == "SCAN":
            self.say("OK SCAN addrs=0x20 count=1")


class Connected(Temporary):
    """接了一片（虛擬的）Arduino。"""

    def setUp(self):
        super().setUp()
        self.arduino = FakeArduino()
        self.addCleanup(self.arduino.close)
        self.boards = [self.arduino.board()]
        for patch in (mock.patch.object(frontend, "list_boards", lambda: list(self.boards)), mock.patch.object(frontend, "TIMEOUT_S", 0.3)):
            patch.start()
            self.addCleanup(patch.stop)
        self.front_end = FrontEnd(self.folder / "front_end.json")


class FrontEndTest(Connected):
    def test_presets(self):
        self.assertEqual({k: v[1] for k, v in FILTERS.items()}, {      # MCP23017_GPIO_對應表_正式版.xlsx
            "840": (0xA426, 0x5C36, 0x5BD6), "1440": (0xA42A, 0x5C3A, 0x5BDA), "2400": (0xA424, 0x5C34, 0x5BD4),
            "5200": (0xA428, 0x5C38, 0x5BD8), "T1": (0xA425, 0x5C35, 0x5BD5), "T2": (0xA429, 0x5C39, 0x5BD9)})
        self.assertEqual(len(frontend.STATES), 18)

    def test_reads_once_until_asked(self):
        self.assertTrue(self.front_end.latest()["unread"])
        self.assertEqual(self.arduino.commands, [])
        state = self.front_end.status()["state"]
        self.assertEqual((state["filter"], state["stage"], state["address"], state["firmware"]), ("2400", 0, "0x20", "1"))
        self.front_end.status()
        self.front_end.latest()
        self.assertEqual(self.arduino.commands, ["ID", "RAW"])
        self.front_end.status(refresh=True)
        self.assertEqual(self.arduino.commands, ["ID", "RAW"] * 2)

    def test_every_combination(self):
        for key, (label, values) in FILTERS.items():
            for stage, value in enumerate(values):
                state = self.front_end.set(key, stage)["state"]
                self.assertEqual((state["filter"], state["stage"], self.arduino.gpio), (key, stage, value))
                self.assertEqual(self.front_end.brief(), {"filter": key, "label": label, "stage": stage, "gpio": f"{value:04X}"})

    def test_only_known_combinations(self):
        for key, stage in (("5800", 0), (None, 0), (["2400"], 0), ("2400", 3), ("2400", -1), ("2400", "1"), ("2400", True), ("2400", None)):
            with self.assertRaises(FrontEndError, msg=(key, stage)):
                self.front_end.set(key, stage)
        self.assertEqual(self.arduino.commands, [])

    def test_unknown_and_unset_outputs(self):
        self.arduino.gpio = 0x1234
        state = self.front_end.status()["state"]
        self.assertEqual((state["filter"], state["unset"]), (None, False))
        self.assertEqual(self.front_end.brief()["filter"], None)
        self.arduino.iodir, self.arduino.gpio = 0xFFFF, 0xA424                         # 高阻抗時腳位的值沒有意義
        state = self.front_end.status(refresh=True)["state"]
        self.assertEqual((state["filter"], state["unset"]), (None, True))

    def test_errors_are_explained(self):
        self.arduino.override["RAW"] = "ERR NO_BOARD"
        status = self.front_end.status()
        self.assertIsNone(status["state"])
        self.assertIn("找不到前端載板", status["error"])
        self.assertIsNone(self.front_end.brief())
        self.arduino.override["RAW"] = None
        self.assertIn("回應逾時", self.front_end.status(refresh=True)["error"])
        self.arduino.override["ID"] = "hello"
        self.assertIn("不是 r4_lna_fw", self.front_end.status(refresh=True)["error"])

    def test_failed_write_shows_the_real_state(self):
        self.arduino.override["SET"] = "ERR VERIFY addr=0x20 value=5C38 gpio=A424"
        with self.assertRaisesRegex(FrontEndError, "不一致"):
            self.front_end.set("5200", 1)
        self.assertEqual(self.front_end.latest()["state"]["filter"], "2400")
        self.arduino.override = {"SET": "ERR IO", "RAW": "ERR IO"}
        with self.assertRaisesRegex(FrontEndError, "I2C"):
            self.front_end.set("5200", 1)
        self.assertIsNone(self.front_end.latest()["state"])                            # 不知道停在哪裡，不能顯示舊值
        self.assertIn("I2C", self.front_end.latest()["error"])

    def test_late_reply_is_skipped(self):
        self.arduino.override["ID"] = "ERR NO_BOARD\r\nOK ID R4_LNA fw=1 write=1"      # 上次逾時的回應這時才到
        self.assertEqual(self.front_end.status()["state"]["filter"], "2400")

    def test_replugging_reads_again(self):
        self.front_end.set("840", 2)
        self.boards[:] = []
        self.assertEqual((self.front_end.latest()["selected"], self.front_end.latest()["state"]), (None, None))
        with self.assertRaisesRegex(FrontEndError, "找不到 Arduino"):
            self.front_end.set("840", 2)
        self.boards[:] = [self.arduino.board(instance="1-2")]
        self.arduino.gpio = 0xA424                                                     # 重新上電後韌體的預設值
        self.assertTrue(self.front_end.latest()["unread"])
        self.assertEqual(self.front_end.status()["state"]["filter"], "2400")

    def test_choosing_between_boards(self):
        other = FakeArduino()
        self.addCleanup(other.close)
        self.boards.append(other.board("B"))
        self.assertIsNone(self.front_end.status()["selected"])
        with self.assertRaisesRegex(FrontEndError, "請先選擇"):
            self.front_end.set("840", 0)
        with self.assertRaises(FrontEndError):
            self.front_end.select("C")
        self.assertEqual(self.front_end.select("B")["selected"], "B")
        self.assertEqual(FrontEnd(self.folder / "front_end.json").latest()["selected"], "B")      # 重新啟動後仍記得
        self.assertEqual((self.arduino.commands, other.commands), ([], ["ID", "RAW"]))

    def test_port_in_use(self):
        import fcntl
        fd = os.open(self.arduino.port, os.O_RDWR | os.O_NOCTTY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIn("其他程式", self.front_end.status()["error"])

    def test_diagnosis(self):
        self.assertEqual(self.front_end.diagnose()["addresses"], ["0x20"])
        self.arduino.commands.clear()
        self.arduino.override["VOLT"] = "OK VOLT sda_pct=3 scl_pct=5 sda_pu_pct=99 scl_pu_pct=99"
        result = self.front_end.diagnose()
        self.assertEqual((result["pulled_up"], result["addresses"]), (False, None))
        self.assertNotIn("SCAN", self.arduino.commands)                                # 沒有上拉時韌體會卡住好幾分鐘

    def test_finds_boards_in_sysfs(self):
        root = self.folder / "class"
        for name, vendor, product in (("ttyACM0", "2341", "0074"), ("ttyACM1", "2341", "025b"), ("ttyACM2", "2cf0", "5250")):
            usb = self.folder / f"usb-{name}"
            (usb / "if0").mkdir(parents=True)
            for key, value in (("idVendor", vendor), ("idProduct", product), ("serial", f"S{name}"), ("product", "Nano R4"), ("busnum", "5"), ("devnum", "2")):
                (usb / key).write_text(value + "\n")
            (root / name).mkdir(parents=True)
            (root / name / "device").symlink_to(usb / "if0")
        with mock.patch.object(frontend, "TTY_CLASS", root):
            self.assertEqual(REAL_LIST_BOARDS(), [{"id": "SttyACM0", "name": "Nano R4", "port": "/dev/ttyACM0", "instance": "5-2"}])


class SessionTest(Connected):
    def run_recording(self, during=lambda: None):
        session, runs = Session("abc", GeneralDevice), []
        self.addCleanup(session.close)
        session.recordings, session.front_end, session.on_finish = self.store, self.front_end, runs.append
        original = GeneralDevice.record_iq

        def record(*args):
            original(*args)
            during()
        with mock.patch.object(GeneralDevice, "record_iq", record):
            session.start(step(duration_s=0.2), "iqrec")
            session._thread.join(20)
        self.assertIsNone(session.status()["error"])
        return runs[0]["front_end"], self.store.get(session.status()["recorded"])["front_end"]

    def test_setting_is_kept_with_the_run(self):
        self.front_end.set("5200", 1)
        self.arduino.gpio = 0x5C36                                                     # 之後被其他程式改掉：任務開始前要重讀
        expected = {"filter": "840", "label": "840 MHz", "stage": 1, "gpio": "5C36", "changed": False}
        self.assertEqual(self.run_recording(), (expected, expected))

    def test_switching_during_the_run(self):
        run, meta = self.run_recording(lambda: self.front_end.set("2400", 2))
        self.assertEqual((run["stage"], run["changed"], meta["stage"], meta["changed"]), (0, True, 0, True))

    def test_problems_do_not_stop_the_run(self):
        self.arduino.override["RAW"] = "ERR NO_BOARD"
        self.assertEqual(self.run_recording(), (None, None))
        with mock.patch.object(self.front_end, "before_task", side_effect=RuntimeError):
            self.assertEqual(self.run_recording(), (None, None))
        count = len(self.arduino.commands)
        self.front_end.before_task()                                                   # 已知讀不到，不再每次重試
        self.assertEqual(len(self.arduino.commands), count)


class ServerTest(Connected):
    def setUp(self):
        super().setUp()
        self.monitor = Monitor(self.folder / "presets.json", session_factory=lambda s: Session(s, GeneralDevice), list_devices=lambda: [])
        self.server = make_server("127.0.0.1", 0, self.monitor)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.monitor.close)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        self.addCleanup(connection.close)
        connection.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def test_api(self):
        self.assertTrue(self.call("/api/system")[1]["front_end"]["unread"])            # 每 2 秒問一次的不碰硬體
        self.assertEqual(self.arduino.commands, [])
        status, data = self.call("/api/frontend/status")
        self.assertEqual((status, data["state"]["filter"], data["filters"][3]["label"], data["stages"]), (200, "2400", "5200/5800 MHz", ["直通", "1 級", "2 級"]))
        self.assertEqual(self.call("/api/frontend/set", {"filter": "5200", "stage": 2})[1]["state"]["gpio"], "5BD8")
        self.assertEqual(self.call("/api/system")[1]["front_end"]["state"]["stage"], 2)
        self.assertEqual(self.call("/api/frontend/set", {"filter": "5200", "stage": 7})[0], 400)
        self.assertEqual(self.call("/api/frontend/set", {"value": "FFFF"})[0], 400)
        self.assertEqual(self.arduino.gpio, 0x5BD8)
        self.assertEqual(self.call("/api/frontend/diagnose", {})[1]["addresses"], ["0x20"])
        self.assertEqual(self.call("/api/frontend/nothing", {})[0], 404)
        self.boards[:] = []
        self.assertEqual(self.call("/api/frontend/status")[1]["selected"], None)
        status, data = self.call("/api/frontend/set", {"filter": "840", "stage": 0})
        self.assertEqual((status, "找不到 Arduino R4" in data["error"]), (400, True))


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class PageTest(unittest.TestCase):
    SCRIPT = """
        const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
        const context = vm.createContext({ state: { page: "" } });
        for (const name of ["help.js", "frontend.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
        console.log(JSON.stringify(vm.runInContext(expression, context)));
    """

    def run_js(self, expression):
        done = subprocess.run(["node", "-e", self.SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_ids_and_help_exist(self):
        html, js = ((STATIC / name).read_text(encoding="utf-8") for name in ("index.html", "frontend.js"))
        used = set(re.findall(r'"#((?:fe|sys)-[\w-]+|page-frontend)', js))
        self.assertGreater(len(used), 8)
        self.assertEqual({i for i in used if f'id="{i}"' not in html}, set())
        helps = sorted(set(re.findall(r'data-help="(frontend/[^"]+|sys/frontend)"', html)))
        self.assertGreaterEqual(len(helps), 6)
        self.assertEqual(self.run_js(f"{json.dumps(helps)}.filter((key) => !HELP[key])"), [])

    def test_text(self):
        setting = '{ filter: "2400", label: "2400 MHz", stage: 1, gpio: "5C34" }'
        self.assertEqual(self.run_js(f"[frontEndText(null), frontEndText({setting}), frontEndText({{ ...{setting}, changed: true }}), "
                                     "frontEndText({ filter: null, stage: null, gpio: '1234' })]"),
                         [None, "2400 MHz · 1 級", "2400 MHz · 1 級（途中有切換）", "不在對應表內（0x1234）"])

    def test_status(self):
        data = {"boards": [1], "selected": "A", "error": None, "state": {"filter": "840", "stage": 0, "unset": False, "mismatch": False}}
        cases = [data, {**data, "boards": []}, {**data, "selected": None}, {**data, "error": "x"},
                 {**data, "state": {"filter": None, "unset": True}}, {**data, "state": {"filter": None, "unset": False}}]
        self.assertEqual(self.run_js(f"(frontEnd.filters = [{{ key: '840', label: '840 MHz' }}], {json.dumps(cases)}.map(frontEndStatus))"),
                         [["840 MHz · 直通", "ok"], ["未接上", ""], ["請選擇模組", "warn"], ["無法使用", "err"], ["尚未設定", "warn"], ["不在對應表內", "warn"]])


if __name__ == "__main__":
    unittest.main()
