"""YOLO 頁：執行 static/ 的 JavaScript，確認畫面上的欄位、階段與標籤都有說明。不需要 opencv。"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from bladerf_monitor.yolo.metrics.stats import STAGE_LABELS

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, keys] = process.argv.slice(1);
    const context = vm.createContext({ location: { pathname: "/", search: "" } });
    for (const name of ["help.js", "charts.js", "yolo-help.js", "yolo.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
    context.keys = JSON.parse(keys);
    console.log(JSON.stringify(vm.runInContext("keys.filter((key) => !HELP[key])", context)));
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class YoloPageTest(unittest.TestCase):
    def setUp(self):
        self.js = (STATIC / "yolo.js").read_text(encoding="utf-8")
        self.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def assertHelp(self, keys, at_least):
        self.assertGreaterEqual(len(keys), at_least)   # 樣式改了抓不到標籤時要發現
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), json.dumps(sorted(keys))],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [])

    def test_marked_elements(self):
        self.assertHelp(set(re.findall(r'data-help="(yolo/[^"]+)"', self.html)), 30)

    def test_settings_fields(self):
        forms = self.js[self.js.index("const FORMS = {"):self.js.index("for (const [section, specs] of entries(FORMS))")]
        keys, section = set(), None
        for line in forms.splitlines():
            if match := re.match(r"    (\w+): \[$", line):
                section = match[1]
            elif match := re.search(r'\{ key: "([\w-]+)"(, target)?', line):
                keys.add(f"field/yolo.{match[1]}" if match[2] else f"field/yolo.{section}.{match[1]}")
        self.assertHelp(keys, 28)

    def test_stages_and_tiles(self):
        tiles = self.js[self.js.index("function renderTiles"):self.js.index("const GROUPS")]
        labels = set(re.findall(r'^      \["([^"]+)",', tiles, re.M))
        self.assertHelp({f"yolo/{key}" for key in STAGE_LABELS} | {f"tile/{label}" for label in labels}, len(STAGE_LABELS) + 8)

    def test_every_id_exists(self):
        used = set(re.findall(r'#(yolo-[\w-]+)(?![\w$-])', self.js))
        self.assertGreater(len(used), 40)
        self.assertEqual({i for i in used if f'id="{i}"' not in self.html}, set())
