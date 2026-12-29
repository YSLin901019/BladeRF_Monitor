"""選單分類、兩個效能監控頁與接收環境：執行 static/ 的 JavaScript，確認計算正確、欄位有說明、元素存在。"""

import json
import re
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from bladerf_monitor.receive import DEFAULT_ENVIRONMENT, STREAM_FIELDS, inherit
from bladerf_monitor.stats import EMBEDDED, RECEIVING, Stats
from bladerf_monitor.yolo.metrics.patrol import PatrolStats

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
    const context = vm.createContext({ location: { pathname: "/", search: "" }, document: {}, structuredClone,
      localStorage: { getItem: () => null, setItem: () => {} } });
    for (const name of ["help", "fpga", "wifi", "lab", "iqrec", "tx", "frontend", "versions", "charts", "yolo-help", "yolo", "perf", "dash", "app"]) {
      const text = fs.readFileSync(`${dir}/${name}.js`, "utf8");
      vm.runInContext(name === "app" ? text.slice(0, text.indexOf("(async function init()")) : text, context);
    }
    console.log(JSON.stringify(vm.runInContext(expression, context)));
"""
CHAIN = {"loops": 0, "rx": DEFAULT_ENVIRONMENT, "steps": [
    {"type": "iq", "enabled": True, "tune": "iwave", "channel": 0, "antenna": 0, "freqs_mhz": [2440], "sample_rate_msps": 61.44,
     "bandwidth_mhz": 56, "gain_db": 40, "duration_ms": 15, "repeats": 1},
    {"type": "sweep", "enabled": True, "mode": "quick", "channel": 0, "start_mhz": 2400, "stop_mhz": 2500, "gain_db": 40, "dwell_us": 100,
     "sweeps": 5, "usable_bw_mhz": 40},
    {"type": "wait", "enabled": True, "duration_ms": 10}]}


def snapshot(cycles=3):
    """跑幾個循環的統計：IQ 收兩次、換頻、sweep、等待。"""
    stats, now = Stats(), time.perf_counter()

    def stage(step, name, seconds):
        nonlocal now
        stats.record(step, name, seconds, now)
        now += seconds

    for cycle in range(1, cycles + 1):
        stats.start_cycle()
        begin = now
        stats.begin_step(0, 0.015)
        for _ in range(2):
            stage(0, "換頻", 0.002)
            stage(0, "IQ 擷取（含換頻）", 0.018)
        stats.add_step_run(0, 0.04, "iq", cycle, samples=1000, air_s=0.03, bytes=4000)
        stats.begin_step(1)
        stage(1, "sweep 規劃", 0.03 if cycle == 1 else 0.001)
        stage(1, "sweep 接收", 0.01)
        stats.add_step_run(1, 0.04, "sweep", cycle, sweeps=5, bad=0, span_hz=1e8)
        stats.begin_step(2)
        stage(2, "等待", 0.01)
        stats.add_cycle(cycle, now - begin)
        stats.end_cycle()
    return stats.snapshot()


def live():
    now = time.time()
    return {"running": True, "stopping": False, "source": "chain", "label": "測試", "started_at": now - 60, "ended_at": None, "cycles_done": 3,
            "chain": CHAIN, "error": None, "progress": {"step": 0, "cycle": 3, "loops": 0}, "stats": snapshot(), "log": [], "issues": [
                {"level": "error", "message": "x", "count": 2, "first_t": now, "last_t": now},
                {"level": "warning", "message": "y", "count": 3, "first_t": now, "last_t": now}]}


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class PerfPageTest(unittest.TestCase):
    def setUp(self):
        self.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def run_js(self, expression):
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_every_id_exists(self):
        for name in ("perf.js", "app.js", "wifi.js", "yolo.js", "versions.js"):
            text = (STATIC / name).read_text(encoding="utf-8")
            used = set(re.findall(r'["`]#([a-z][\w-]+)["`]', text)) - {"yolo", "set-"}      # location.hash、設定欄位的前綴
            used = {i for i in used if not re.fullmatch(r"[0-9a-f]{6}", i)}
            self.assertGreater(len(used), 10, name)
            self.assertEqual({i for i in used if f'id="{i}"' not in self.html}, set(), name)

    def test_menu_groups_cover_every_page(self):
        nav = self.html[self.html.index('<nav id="nav"'):self.html.index("</nav>")]
        pages = re.findall(r'data-page="(\w+)"', nav)
        self.assertEqual(sorted(pages), sorted(re.findall(r'<section class="page[^"]*" id="page-(\w+)"', self.html)))
        groups = {match[1]: re.findall(r'data-page="(\w+)"', match[2])
                  for match in re.finditer(r'aria-labelledby="nav-(\w+)">(.*?)</div>\n(?:    <div|  </nav|$)', nav + "\n", re.S)}
        self.assertEqual(groups["single"], ["sweep", "iq", "stft", "wifi", "tx", "perf"])
        self.assertEqual(groups["composite"], ["chain", "yolo", "cperf"])
        strips = set(re.findall(r'data-strip="(\w+)"', self.html))
        self.assertEqual(strips, {"sweep", "iq", "stft", "wifi", "chain", "yolo"})

    def test_versions_sit_below_the_overview(self):
        nav = self.html[self.html.index('<nav id="nav"'):self.html.index("</nav>")]
        self.assertEqual(re.findall(r'data-page="(\w+)"', nav)[:2], ["dash", "versions"])

    def test_overview_only_introduces_the_program(self):
        def page(name):
            start = self.html.index(f'id="page-{name}"')
            return self.html[start:self.html.index("</section>", start)]
        moved = ["dev-info", "dev-cards", "ver-info", "lib-select", "host-info", "range-info", "rx-info", "cal-info", "fpga-panel", "btn-release"]
        for name in moved:
            self.assertNotIn(f'id="{name}"', page("dash"))
            self.assertIn(f'id="{name}"', page("versions"))
        self.assertEqual(re.findall(r'data-view="(\w+)"', page("versions")), self.run_js("VERSION_VIEWS"))

    def test_overview_content_points_to_real_pages(self):
        pages = set(re.findall(r'id="page-(\w+)"', self.html))
        features, guide, updates, links = self.run_js("[Object.keys(FEATURES), GUIDE, UPDATES, LINKS]")
        self.assertEqual(set(features), pages - {"dash", "settings"})
        targets = {row[3] for row in guide} | {target for _, items in updates for _, target in items}
        targets |= set(re.findall(r'data-goto="([^"]+)"', self.html))
        self.assertLessEqual({t.split(":")[0] for t in targets}, pages)
        views = self.run_js("({ versions: VERSION_VIEWS, lab: LAB_VIEWS })")
        for page, view in (t.split(":") for t in targets if ":" in t):
            self.assertIn(view, views[page], page)
        dates = [date for date, _ in updates]
        self.assertEqual(dates, sorted(dates, reverse=True))
        for _, items in links:
            for _, href, _ in items:
                self.assertRegex(href, r"^(https://|/detections$)")

    def test_marked_elements_have_help(self):
        keys = sorted(set(re.findall(r'data-help="([^"]+)"', self.html)))
        self.assertGreater(len(keys), 80)
        self.assertEqual(self.run_js(f"{json.dumps(keys, ensure_ascii=False)}.filter((key) => !HELP[key])"), [])

    def test_labels_have_help(self):
        missing = self.run_js(f"""(() => {{
            const live = {json.dumps(live(), ensure_ascii=False)}, name = (x) => [].concat(x)[0];
            Object.assign(state, {{ live, status: {{ telemetry: {{ power_w: 3, rfic_temp_c: 30 }} }}, info: {{ libbladerf: "2" }},
              system: {{ load: {{ cpu: 1, mem: 1, temp: 1, load: 1, rfic: 1 }} }}, sys: [], environment: live.chain.rx, bufferSizes: [8192],
              runs: [{{ t: Date.now() / 1000, kind: "iq", step: 0 }}] }});
            const keys = [
              ...[...healthTiles(live), ...hostTiles(0), ...switchTiles(live.chain, live.stats), ...speedTiles(live)].map((t) => `tile/${{t[0]}}`),
              ...stripData("chain").cells.map((c) => `tile/${{c[0]}}`),
              ...taskRows(live).map((r) => `kv/${{r[0]}}`), ...["頻點", "模型", "已處理", "主機資源"].map((k) => `kv/${{k}}`),
              ...CATEGORIES.map((k) => `cat/${{k}}`), ...ENVIRONMENT_SPECS.map((s) => `field/${{s.help || s.key}}`),
              ...STREAM_SPECS.flatMap((s) => [`field/${{s.help}}`, `field/yolo.${{s.help}}`]), "field/step_inherit",
              ...["每輪週期", "每輪損失", "收訊時間比例", "每次換頻損失", "丟棄張數"].map((k) => `tile/${{k}}`),
            ];
            const tables = {{ "perf-issues": ISSUE_HEADERS, "cperf-issues": ISSUE_HEADERS, "cperf-steps": CYCLE_HEADERS, "yolo-cycle-steps": CYCLE_HEADERS,
              "cperf-switches": SWITCH_HEADERS, "cperf-modes": MODE_HEADERS, "yolo-switches": HOP_HEADERS, "": [...SWITCH_HEADERS, ...ISSUE_HEADERS] }};
            for (const [id, headers] of Object.entries(tables)) for (const x of headers) {{
              if (!HELP[`col#${{id}}/${{name(x)}}`]) keys.push(`col/${{name(x)}}`);
            }}
            for (const id of ["ch-rate", "ch-loss", "ch-rounds", "ch-sys", "ch-csys", "ch-cycle"]) keys.push(`chart/${{id}}`);
            return keys.filter((key) => !HELP[key]);
        }})()""")
        self.assertEqual(missing, [])

    def test_stage_categories_match_the_backend(self):
        stages = sorted(RECEIVING) + [EMBEDDED, "換頻", "sweep 規劃", "等待", "其他", "rf.retune", "rf.drain"]
        found = dict(zip(stages, self.run_js(f"{json.dumps(stages, ensure_ascii=False)}.map(stageCategory)")))
        self.assertEqual({found.pop(name) for name in RECEIVING}, {"core"})
        self.assertEqual(found, {EMBEDDED: "tune", "換頻": "tune", "sweep 規劃": "plan", "等待": "wait", "其他": "other",
                                 "rf.retune": "tune", "rf.drain": "setup"})

    def test_cycle_and_switches_add_up(self):
        stats = snapshot()
        rows, kinds, modes, tiles = self.run_js(f"""(() => {{
            const stats = {json.dumps(stats, ensure_ascii=False)}, chain = {json.dumps(CHAIN)};
            return [cycleRows(stats.cycle, (i) => stepLabel(i, chain)), stats.switches.map((r) => switchKind(r, chain)),
              modeRows(chain, stats.switches), switchTiles(chain, stats)];
        }})()""")
        average = stats["cycle"]["average"]
        self.assertEqual([r[0] for r in rows], ["1. IQ 擷取", "2. Sweep", "3. 等待", "整個循環"])
        self.assertAlmostEqual(sum(float(r[7]) for r in rows[:-1]), average["wall_ms"], delta=0.2)
        self.assertAlmostEqual(float(rows[-1][1]), average["receive_ms"], delta=0.1)
        self.assertEqual(sorted(kinds), ["hop", "mode", "mode"])          # IQ 內第二次、IQ → Sweep、Sweep → IQ
        self.assertAlmostEqual(sum(float(r[-1].split()[0]) for r in modes), 100, delta=0.2)
        self.assertEqual({r[1] for r in modes if r[0] == "換接收模式"}, {"iWaveRx → quick tune", "quick tune → iWaveRx"})
        self.assertAlmostEqual(float(dict((t[0], t[1]) for t in tiles)["每循環切換損失"]), average["loss_ms"], delta=0.1)

    def test_success_rate_and_records(self):
        rate, missing = self.run_js(f"[successRate({json.dumps(live(), ensure_ascii=False)}), successRate({{ stats: {{ steps: {{}} }} }})]")
        self.assertAlmostEqual(rate, 6 / 8 * 100)
        self.assertIsNone(missing)

    def test_environment_matches_the_server(self):
        self.assertEqual(set(self.run_js("STREAM_SPECS.map((s) => s.key)")), set(STREAM_FIELDS))
        for mode in ("iwave", "quick", "normal"):
            env = {**DEFAULT_ENVIRONMENT, "mode": mode, "channel": 1, "gain_db": 20, "bandwidth_mhz": 40}
            chain = self.run_js(f"""(() => {{ const chain = {{ rx: {json.dumps(env)},
                steps: ["iq", "stft", "sweep", "decode", "wait"].map((t) => ({{ ...structuredClone(NEW_STEP[t]), inherit: true }})) }};
                applyEnvironment(chain); return chain; }})()""")
            for step in chain["steps"]:
                self.assertEqual({k: v for k, v in inherit(step, env).items() if k != "usable_bw_mhz"},
                                 {k: v for k, v in step.items() if k != "usable_bw_mhz"})
        self.assertEqual(self.run_js("""["iwave", "normal"].map((mode) => { const env = { sample_rate_msps: mode === "iwave" ? 30.72 : 76.8 };
            setEnvironmentMode(env, mode); return env.sample_rate_msps; })"""), [61.44, 61.44])

    def test_patrol_rows(self):
        patrol, now = PatrolStats(), 0.0
        for i in range(7):
            now += 0.020
            patrol.observe(i, (2425.0, 5800.0)[i % 2], now, 0.015, {"rf.retune": 0.004, "rf.capture": 0.016})
        rows = self.run_js(f"cycleRows({json.dumps(patrol.snapshot(), ensure_ascii=False)}.cycle, (fc) => fc)")
        self.assertEqual([r[0] for r in rows], [2425.0, 5800.0, "整個循環"])
        self.assertEqual((rows[-1][1], rows[-1][2], rows[-1][7]), ("30.0", "10.0", "40.0"))


if __name__ == "__main__":
    unittest.main()
