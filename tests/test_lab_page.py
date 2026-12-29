"""解碼實驗室頁與錄製表單：執行 static/ 的 JavaScript，確認欄位有說明、元素存在、計算正確。"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from bladerf_monitor import detector, lab, replay
from bladerf_monitor.decode import DECODE_BANDS

STATIC = Path(__file__).resolve().parents[1] / "bladerf_monitor/static"
SCRIPT = """
    const fs = require("fs"), vm = require("vm"), [dir, expression] = process.argv.slice(1);
    const context = vm.createContext({ state: { labForm: {}, page: "" } });
    for (const name of ["help.js", "wifi.js", "lab.js"]) vm.runInContext(fs.readFileSync(`${dir}/${name}`, "utf8"), context);
    console.log(JSON.stringify(vm.runInContext(expression, context)));
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能執行網頁的程式")
class LabPageTest(unittest.TestCase):
    def setUp(self):
        self.js = (STATIC / "lab.js").read_text(encoding="utf-8")
        self.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def run_js(self, expression):
        done = subprocess.run(["node", "-e", SCRIPT, str(STATIC), expression], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_everything_has_help(self):
        marked = set(re.findall(r'data-help="(lab/[^"]+)"', self.html))
        tiles = set(re.findall(r'^    \["([^"]+)", ', self.js[self.js.index('fillTiles($("#lab-tiles")'):], re.M))
        self.assertGreaterEqual(len(marked), 15)
        self.assertGreaterEqual(len(tiles), 5)
        keys = sorted(marked | {f"tile/{t}" for t in tiles})
        self.assertEqual(self.run_js(f"""[...{json.dumps(keys, ensure_ascii=False)},
            ...[REC_SPECS, LAB_DECODE_SPECS, LAB_NOISE_SPECS, LAB_DROP_SPECS, LAB_TEST_SPECS, LAB_META_SPECS].flat()
              .map((s) => `field/${{s.help || s.key}}`)].filter((key) => !HELP[key])"""), [])

    def test_every_id_exists(self):
        used = set(re.findall(r'["`]#((?:lab|rec)-[\w-]+)', self.js))
        self.assertGreater(len(used), 40)
        self.assertEqual({i for i in used if f'id="{i}"' not in self.html}, set())

    def test_recording_lives_in_the_lab(self):
        def page(name):
            start = self.html.index(f'id="page-{name}"')
            return self.html[start:self.html.index("</section>", start)]
        ids = lambda text: set(re.findall(r'id="(rec-[\w-]+)"', text))
        self.assertEqual(ids(page("lab")), {"rec-form", "rec-calc", "rec-start", "rec-open", "rec-progress", "rec-note"})
        self.assertEqual(ids(page("wifi")), set())                    # WiFi 解碼頁只做解碼
        self.assertNotIn("錄製", page("wifi"))
        views = re.findall(r'data-view="(\w+)"', page("lab"))
        self.assertEqual(self.run_js("LAB_VIEWS"), views)

    def test_levels_include_both_ends(self):
        self.assertEqual(self.run_js("[levelValues(0, 10, 4), levelValues(6, 0, 3), levelValues(0, 0, 1), levelValues(0, 5, 0)]"),
                         [[0, 4, 8, 10], [6, 3, 0], [0], []])

    def test_threshold_interpolates(self):
        points = [{"snr_db": s, "rate": r} for s, r in ((10, 1.0), (4, 0.8), (0, 0.2), (-4, 0.0))]
        self.assertEqual(self.run_js(f"[threshold({json.dumps(points)}, 0.9), threshold({json.dumps(points)}, 0.5), "
                                     f"threshold({json.dumps(points[:1])}, 0.9)]"), [7, 2, None])

    def test_csv_quotes_text_from_the_air(self):
        text = self.run_js("""(lab.checked.add("a"), lab.cache.set("a", { name: '=1+1', recording: { name: 'x,"y"', distance_m: 5 },
            recipe: { mode: "add" }, library: { version: "v" }, groups: [{ phy: "dji", target: "dji:1", snr_db: 9, level_dbfs: -20 }], levels: [{ drop_db: 3,
            groups: [{ key: undefined, snr_db: -6, detected: 1, decoded: 1, valid: 1, total: 2, rate: .5, low: .1, high: .9 }] }] }), labCsv())""")
        self.assertEqual(text.splitlines()[1], '\'=1+1,"x,""y""",5,add,v,15,12,dji,dji:1,3,-6,-20,1,1,1,2,0.5,0.1,0.9')

    def test_level_follows_the_simulated_distance(self):
        self.assertEqual(self.run_js("""[["distance", -20], ["add", -20], ["add", undefined]].map(([mode, level_dbfs]) =>
            levelAt({ recipe: { mode } }, { level_dbfs }, 6))"""), [-26, -20, None])

    def test_strength_csv_lists_decoded_drones_only(self):
        packet = {"t": 1.5, "phy": "ofdm", "channel": 153, "mhz": 5765, "target": "odid:a", "key": "k", "decoded": True, "gain_db": 15,
                  "level_dbfs": -12, "peak_dbfs": -5, "clip_pct": 0, "snr_db": 46}
        packets = [packet, {**packet, "decoded": False}, {**packet, "target": ""}, {**packet, "level_dbfs": None}]
        play = {"recording": {"name": "r", "distance_m": 1}, "recipe": {"drop_db": 0, "mode": "distance"},
                "groups": [{"key": "k", "names": ["=S1"]}], "packets": packets}
        lines = self.run_js(f"(lab.play = {json.dumps(play)}, strengthCsv())").splitlines()
        self.assertEqual(lines[1:], ["r,1,0,distance,1.5,ofdm,153,5765,odid:a,'=S1,15,-12,-27,-5,0,46"])

    def test_shift_defaults_and_choices_match_the_server(self):
        for key, kind, default in (("wifi_shift", "dsss", detector.WIFI_SHIFT), ("ofdm_shift", "ofdm", detector.OFDM_SHIFT)):
            field = f'DECODE_FIELDS.find((f) => f.key === "{key}")'
            self.assertEqual(self.run_js(f"[{key.upper()}, {field}.options().map((o) => o[0]), updateDecodeStep({{ wifi_channels: [] }}).{key}, {field}.disabled({{ {kind}: false }})]"),
                             [default, list(detector.SHIFTS), default, True])      # 較早存的步驟沒有這一項
        self.assertEqual(self.run_js("[{ dsss: true }, { dsss: true, wifi_shift: 12 }, { dsss: false, wifi_shift: 8 }, { dsss: true, wifi_shift: 13, ofdm: true, ofdm_shift: 8 }].map(shiftNote)"),
                         [" · DSSS 縮放 15", "", "", " · DSSS 縮放 13 · OFDM 縮放 8"])   # 沒有存的舊紀錄是用 15
        self.assertEqual(self.run_js("[{}, { ofdm: true }, { ofdm: true, ofdm_shift: 10 }, { ofdm: false, ofdm_shift: 8 }, { ofdm: true, ofdm_shift: 8 }].map(shiftNote)"),
                         ["", " · OFDM 縮放 12", "", "", " · OFDM 縮放 8"])              # 沒有存的舊紀錄是用 12

    def test_saved_old_default_moves_once(self):
        moved, kept = self.run_js("""(() => {
            const s = Object.defineProperties({}, { getItem: { value: (k) => s[k] ?? null }, setItem: { value: (k, v) => { s[k] = v; } } });
            s["blademon.wifiForm"] = '{"ofdm_shift":12,"gain_db":15}'; s["blademon.labForm"] = '{"ofdm_shift":8}';
            s["blademon.chain.abc"] = '{"chain":{"steps":[{"type":"iq"},{"type":"decode","ofdm_shift":12}]}}'; s["other"] = "x";
            moveOldShift(s); const first = { ...s };
            s["blademon.wifiForm"] = '{"ofdm_shift":12}'; moveOldShift(s);
            return [first, s["blademon.wifiForm"]];
        })()""")
        self.assertEqual(json.loads(moved["blademon.wifiForm"]), {"ofdm_shift": 10, "gain_db": 15})
        self.assertEqual(json.loads(moved["blademon.labForm"]), {"ofdm_shift": 8})
        self.assertEqual(json.loads(moved["blademon.chain.abc"])["chain"]["steps"][1]["ofdm_shift"], 10)
        self.assertEqual(moved["other"], "x")
        self.assertEqual(json.loads(kept), {"ofdm_shift": 12})             # 之後自己選的不再換

    def test_bands_match_the_server(self):
        self.assertEqual({float(c): w for c, w in self.run_js("LAB_WIFI").items()}, {c: list(p["wifi"]) for c, p in replay.RECEIVERS.items()})
        self.assertEqual(self.run_js("REC_BANDS"), {b: DECODE_BANDS[b]["centre_mhz"] for b in ("2.4", "5.8", "5.8v", "5.1", "5.1v")})
        self.assertEqual(set(self.run_js("Object.keys(BAND_NAMES)")), set(DECODE_BANDS))
        for name, band in DECODE_BANDS.items():       # 每個可以錄的頻段，錄下的檔案都收得到即時解碼的頻道
            if not band["dual"]:
                plan = replay.RECEIVERS[band["centre_mhz"]]
                self.assertLessEqual(set(band["wifi"]), set(plan["wifi"]), name)
                self.assertLessEqual(set(band["dji_mhz"]), set(plan["dji"]), name)

    def test_changing_bands_keeps_the_form_valid(self):
        self.assertEqual(self.run_js(f"""(state.bands = {json.dumps(DECODE_BANDS)}, [["5.8v", [153, 157]], ["5.8v", [153]], ["5.8", [149]]]
            .map(([band, wifi_channels]) => updateDecodeStep({{ band, wifi_channels }}).wifi_channels))"""), [[157], [157, 161, 165], [149]])
        form = "{ band: '5.8', wifi_channels: [149], dji: true, dsss: false, channel: 0 }"
        self.assertEqual(self.run_js(f"""(state.bands = {json.dumps(DECODE_BANDS)}, ["5.8v", "5.1", "5.8all"]
            .map((band) => {{ const f = {form}; setBand(f, band); return [f.wifi_channels, f.dji, bandHasDji(band)]; }}))"""),
            [[[157, 161, 165], True, True], [[36, 40, 44], False, False], [[153, 157, 161], True, True]])
        self.assertIn("DJI 5796.5、5816.5、5836.5 MHz", self.run_js(f"""(state.bands = {json.dumps(DECODE_BANDS)},
            wifiCalc({{ band: "5.8v", wifi_channels: [165], dji: true, bandwidth_mhz: 56 }}))"""))

    def test_level_limit_matches_the_server(self):
        self.assertEqual(self.run_js("LAB_MAX_LEVELS"), lab.MAX_LEVELS)


if __name__ == "__main__":
    unittest.main()
