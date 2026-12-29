"use strict";
// 效能監控：功能效能監控頁（單一功能）、複合效能監控頁（任務串、YOLO），以及各頁上方連到這裡的效能列。
// 先於 app.js 載入，這裡只定義；資料來自 state.live（任務）與 yolo.js 的狀態（YOLO）。

// ── 階段分類 ────────────────────────────────────────────
const CORE_STAGES = new Set(["IQ 擷取", "IQ 擷取（含換頻）", "STFT 擷取", "STFT 擷取（含換頻）", "sweep 接收", "sweep 首次接收", "解碼停留", "錄製", "發射", "收訊"]);
const EMBEDDED_STAGE = "擷取內的換頻與對時";
/** YOLO 擷取階段的分類；其餘（增益、丟棄舊樣本、轉換）算設定。 */
const YOLO_CATEGORIES = { "rf.retune": "tune", "src.wait": "wait" };
function stageCategory(stage) {
  if (YOLO_CATEGORIES[stage]) return YOLO_CATEGORIES[stage];
  if (CORE_STAGES.has(stage)) return "core";
  if (stage.startsWith("換頻") || stage === EMBEDDED_STAGE) return "tune";
  if (stage.includes("規劃") || stage.includes("預載")) return "plan";
  if (stage === "等待") return "wait";
  if (stage === "其他" || stage === "讀取裝置狀態") return "other";
  return "setup";
}
const CATEGORY_NAMES = { core: "收訊（擷取、掃描、解碼停留）或發射", tune: "換頻", plan: "規劃 / 預載", setup: "設定 / 串流 / 收尾", other: "其他", wait: "等待" };
const CATEGORIES = Object.keys(CATEGORY_NAMES);

/** 把 [{stage, ms}] 依分類加總。 */
function byCategory(parts) {
  const out = Object.fromEntries(CATEGORIES.map((key) => [key, 0]));
  for (const { stage, ms: value } of parts) out[stageCategory(stage)] += value;
  return out;
}
const partList = (parts) => Object.entries(parts).map(([stage, value]) => ({ stage, ms: value }));
const pct = (part, whole, digits = 1) => whole > 0 ? fx(part / whole * 100, digits) : "—";

function categoryLegend(used) {
  return el("div", { className: "legend" }, ...CATEGORIES.filter((key) => used.has(key))
    .map((key) => withHelp(el("span", {}, el("i", { className: `c-${key}` }), CATEGORY_NAMES[key]), `cat/${key}`)));
}

/** 內容沒變就不重畫，滑鼠提示與選取才不會被打斷。 */
function changed(node, value) {
  const key = JSON.stringify(value);
  if (node._key === key) return false;
  node._key = key;
  return true;
}

// ── 循環的時間分配 ──────────────────────────────────────
/** 一個循環各階段的耗時；沒有被階段涵蓋的時間算「其他」。 */
const cycleParts = (row) => [...row.parts, ...(row.other_ms > 0.01 ? [{ step: -1, stage: "其他", ms: row.other_ms }] : [])];

/** 平均與最近一個循環各一條，依分類分段。cycle 是 {count, average, last}，label 把階段變成顯示的名稱。 */
function renderCycle(container, cycle, label = (stage) => stage) {
  if (!changed(container, cycle)) return;
  if (!cycle) {
    container.replaceChildren(el("div", { className: "empty" }, "完成一個循環後顯示"));
    return;
  }
  const rows = [[`平均（${cycle.count} 個循環）`, cycle.average], ["最近一個循環", cycle.last]];
  const longest = Math.max(...rows.map(([, row]) => row.wall_ms), 1e-9);
  const used = new Set();
  const bars = rows.map(([name, row]) => {
    const groups = byCategory(cycleParts(row));
    const segments = CATEGORIES.filter((key) => groups[key] > 0).map((key) => {
      used.add(key);
      const width = groups[key] / longest * 100;
      const segment = el("i", { className: `c-${key}`, style: `width:${width}%` },
        width > 9 ? `${pct(groups[key], row.wall_ms, 0)}%` : "");
      const detail = cycleParts(row).filter((p) => stageCategory(p.stage) === key);
      const stages = new Map();
      for (const p of detail) stages.set(p.stage, (stages.get(p.stage) || 0) + p.ms);
      const lines = [...stages].sort((a, b) => b[1] - a[1]).slice(0, 8).map(([stage, value]) => `　${label(stage)} ${ms(value)} ms`);
      segment.onpointermove = (e) => tooltip(e, [`${CATEGORY_NAMES[key]}：${ms(groups[key])} ms（${pct(groups[key], row.wall_ms)}%）`, ...lines].join("\n"));
      segment.onpointerleave = () => tooltip(null);
      return segment;
    });
    return el("div", { className: "cyclerow" }, el("span", {}, name), el("div", { className: "cyclebar" }, ...segments),
      el("span", { className: "mono" }, `${ms(row.wall_ms)} ms`));
  });
  const { average } = cycle;
  container.replaceChildren(categoryLegend(used), ...bars, el("div", { className: "hint mt" },
    `平均每個循環：收訊 ${ms(average.receive_ms)} ms（${pct(average.receive_ms, average.wall_ms)}%）、沒在收訊的損失 ${ms(average.loss_ms)} ms（${pct(average.loss_ms, average.wall_ms)}%）`
    + (average.wait_ms > 0 ? `、安排的等待 ${ms(average.wait_ms)} ms（${pct(average.wait_ms, average.wall_ms)}%）` : "")));
}

const CYCLE_HEADERS = ["環節", ["收訊", "num"], ["換頻", "num"], ["規劃 / 預載", "num"], ["設定 / 串流", "num"], ["其他", "num"], ["等待", "num"],
  ["合計 ms", "num"], ["佔循環", "num"], ["與平均差", "num"]];
/** 每個步驟（或頻點）在平均循環裡各分類的耗時；最後一欄是最近一個循環和平均差多少。 */
function cycleRows(cycle, name) {
  if (!cycle) return [];
  const steps = [...new Set(cycleParts(cycle.average).map((p) => p.step))].sort((a, b) => (a < 0) - (b < 0) || a - b);
  const order = ["core", "tune", "plan", "setup", "other", "wait"];
  const total = (row, step) => cycleParts(row).filter((p) => p.step === step).reduce((sum, p) => sum + p.ms, 0);
  const line = (title, parts, sum, delta) => [title, ...order.map((key) => parts[key] > 0 ? ms(parts[key]) : "—"), ms(sum), `${pct(sum, cycle.average.wall_ms)} %`,
    { v: delta == null ? "—" : `${delta >= 0 ? "+" : "−"}${ms(Math.abs(delta))}`, cls: delta > sum * 0.2 && delta > 1 ? "warnv" : "" }];
  const rows = steps.map((step) => {
    const parts = cycleParts(cycle.average).filter((p) => p.step === step), sum = total(cycle.average, step);
    return line(step < 0 ? "未歸類" : name(step), byCategory(parts), sum, total(cycle.last, step) - sum);
  });
  const all = line("整個循環", byCategory(cycleParts(cycle.average)), cycle.average.wall_ms, cycle.last.wall_ms - cycle.average.wall_ms);
  return [...rows, Object.assign(all, { rowClass: "sel" })];
}

// ── 切換損失 ────────────────────────────────────────────
/** 一次切換的主要原因：分類長條加上最花時間的階段。 */
function lossBar(parts, longest, label = (stage) => stage) {
  const list = partList(parts).filter((p) => p.ms > 0).sort((a, b) => b.ms - a.ms);
  const groups = byCategory(list);
  const bar = el("div", { className: "lossbar" }, ...CATEGORIES.filter((key) => groups[key] > 0)
    .map((key) => el("i", { className: `c-${key}`, style: `width:${groups[key] / longest * 100}%` })));
  const box = el("div", { className: "losscell" }, bar, el("small", {}, list.length ? `${label(list[0].stage)} ${ms(list[0].ms)} ms` : "—"));
  box.onpointermove = (e) => tooltip(e, list.map((p) => `${label(p.stage)}：${ms(p.ms)} ms`).join("\n"));
  box.onpointerleave = () => tooltip(null);
  return box;
}

const sumLoss = (rows) => rows.reduce((sum, r) => sum + r.total_s * 1e3, 0);
const countLoss = (rows) => rows.reduce((sum, r) => sum + r.count, 0);
const averageLoss = (rows) => countLoss(rows) ? sumLoss(rows) / countLoss(rows) : null;

/** 一次切換屬於哪一種：同一步驟內、換步驟但接收模式相同、換了接收模式。 */
const SWITCH_KINDS = { hop: "同一步驟內換頻或重複", step: "換任務，接收模式相同", mode: "換接收模式" };
function switchKind(row, chain) {
  if (row.same_run) return "hop";
  const [from, to] = [row.from, row.to].map((i) => chain?.steps[i]);
  return from && to && methodOf(from) !== methodOf(to) ? "mode" : "step";
}
const methodName = (step) => METHOD_NAMES[step && methodOf(step)] || "—";

const SWITCH_HEADERS = ["切換", "接收模式", "種類", ["次數", "num"], ["平均 ms", "num"], ["首次 ms", "num"], ["之後平均 ms", "num"],
  ["p95", "num"], ["最大", "num"], ["每循環 ms", "num"], "時間花在哪"];
function switchRows(chain, switches, cycles) {
  const rows = [...(switches || [])].sort((a, b) => b.total_s - a.total_s);
  const longest = Math.max(...rows.map((r) => r.avg_ms), 1e-9);
  return rows.map((r) => {
    const from = chain?.steps[r.from], to = chain?.steps[r.to];
    return [r.same_run ? `${stepLabel(r.to, chain)}（步驟內）` : `${stepLabel(r.from, chain)} → ${stepLabel(r.to, chain)}`,
      methodName(from) === methodName(to) ? methodName(to) : `${methodName(from)} → ${methodName(to)}`,
      SWITCH_KINDS[switchKind(r, chain)], r.count, ms(r.avg_ms), ms(r.first_ms), ms(r.repeat_ms), ms(r.p95_ms), ms(r.max_ms),
      cycles ? ms(r.total_s * 1e3 / cycles) : "—", lossBar(r.parts, longest)];
  });
}

const MODE_HEADERS = ["種類", "接收模式", "任務", ["次數", "num"], ["平均 ms", "num"], ["最大", "num"], ["合計 s", "num"], ["佔全部損失", "num"]];
/** 同種類、同接收模式、同任務種類的切換合併成一列，看哪一種切換最花時間。 */
function modeRows(chain, switches) {
  const groups = new Map();
  for (const r of switches || []) {
    const [from, to] = [r.from, r.to].map((i) => chain?.steps[i]);
    const kind = switchKind(r, chain);
    const pair = (get) => get(from) === get(to) ? get(to) : `${get(from)} → ${get(to)}`;
    const cells = [SWITCH_KINDS[kind], pair(methodName), pair((s) => STEP_NAMES[s?.type] || "—")];
    const key = cells.join("|");
    if (!groups.has(key)) groups.set(key, { cells, rows: [] });
    groups.get(key).rows.push(r);
  }
  const all = sumLoss(switches || []);
  return [...groups.values()].sort((a, b) => sumLoss(b.rows) - sumLoss(a.rows)).map(({ cells, rows }) => [...cells, countLoss(rows),
    ms(averageLoss(rows)), ms(Math.max(...rows.map((r) => r.max_ms))), fx(sumLoss(rows) / 1e3, 2), `${pct(sumLoss(rows), all)} %`]);
}

function switchTiles(chain, stats) {
  const switches = stats?.switches || [], average = stats?.cycle?.average;
  if (!switches.length) return [];
  const of = (kind) => averageLoss(switches.filter((r) => switchKind(r, chain) === kind));
  const worst = switches.reduce((a, b) => b.avg_ms > a.avg_ms ? b : a);
  const tile = (label, value) => [label, value == null ? null : ms(value), "ms"];
  return [
    ["每循環切換損失", average ? ms(average.loss_ms) : null, "ms", { big: true, sub: average ? `佔循環 ${pct(average.loss_ms, average.wall_ms)}%` : "" }],
    ["收訊時間比例", average ? pct(average.receive_ms, average.wall_ms) : null, "%"],
    tile("換接收模式平均", of("mode")), tile("換任務平均", of("step")), tile("步驟內換頻平均", of("hop")),
    ["最花時間的切換", ms(worst.avg_ms), "ms", { sub: worst.same_run ? `${stepLabel(worst.to, chain)}（步驟內）` : `${stepLabel(worst.from, chain)} → ${stepLabel(worst.to, chain)}` }],
  ];
}

// ── 穩定度、資源、錯誤 ──────────────────────────────────
const issueCount = (issues, level) => (issues || []).filter((i) => i.level === level).reduce((sum, i) => sum + i.count, 0);
const stepRuns = (stats) => Object.values(stats?.steps || {}).reduce((sum, s) => sum + s.runs, 0);
/** 步驟成功率：錯誤會中斷那一次步驟，所以一個錯誤算一次失敗。 */
function successRate(live) {
  const runs = stepRuns(live?.stats), failed = issueCount(live?.issues, "error");
  return runs + failed ? runs / (runs + failed) * 100 : null;
}
const lostCount = (stats) => {
  const counts = Object.values(stats?.kinds || {}).map(stepErrors).filter((n) => n != null);
  return counts.length ? counts.reduce((a, b) => a + b, 0) : null;
};
/** 目前這次任務的逐次紀錄。 */
const currentRuns = (live) => state.runs.filter((r) => !live?.started_at || r.t >= live.started_at - 1);

function healthTiles(live) {
  const stats = live?.stats, cycle = stats && cycleRow(stats);
  if (!live?.started_at) return [];
  const warnings = issueCount(live.issues, "warning"), errors = issueCount(live.issues, "error"), lost = lostCount(stats), rate = successRate(live);
  const latest = currentRuns(live).at(-1);
  const age = live.running && latest ? Math.max(0, Date.now() / 1000 - latest.t) : null;
  const stalled = age != null && cycle && age > Math.max(10, 5 * cycle.max_ms / 1e3);
  return [
    ["更新率", cycle ? fx(1000 / cycle.avg_ms, 2) : null, "循環/s", { big: true, sub: cycle ? `最近 ${fx(1000 / cycle.last_ms, 2)} 循環/s` : "" }],
    ["步驟成功率", rate == null ? null : fx(rate, rate === 100 ? 0 : 2), "%", { bad: rate < 100, sub: `完成 ${stepRuns(stats)} 次・失敗 ${errors} 次` }],
    ["錯誤", errors, "次", { bad: errors > 0 }],
    ["警告", warnings, "次", { bad: warnings > 0 }],
    ["掉資料 / 異常", lost, "", { bad: lost > 0 }],
    ["循環抖動", cycle && cycle.count > 1 ? ms(cycle.p95_ms - cycle.avg_ms) : null, "ms", { sub: cycle ? `最長一次 ${ms(cycle.max_ms)}` : "" }],
    ["距上次更新", age == null ? null : fx(age, 1), "s", { bad: stalled }],
  ];
}

const ISSUE_LEVELS = { error: "✕ 錯誤", warning: "▲ 警告" };
const ISSUE_HEADERS = ["種類", ["次數", "num"], "最近", "首次", "內容"];
const issueRows = (issues) => (issues || []).map((i) => [{ v: ISSUE_LEVELS[i.level] || i.level, cls: i.level === "error" ? "bad" : "warnv" }, i.count,
  clock(i.last_t), clock(i.first_t), { v: i.message, cls: "wrap" }]);

function renderIssues(prefix, live, ours) {
  const issues = ours ? live?.issues || [] : [];
  $(`#${prefix}-issue-count`).textContent = issues.length ? `錯誤 ${issueCount(issues, "error")} 次・警告 ${issueCount(issues, "warning")} 次` : "";
  if (changed($(`#${prefix}-issues`), issues)) fillTable($(`#${prefix}-issues`), ISSUE_HEADERS, issueRows(issues), ours ? "沒有錯誤或警告" : "尚無資料");
  const log = live?.log || [];
  if (changed($(`#${prefix}-log`), log)) {
    $(`#${prefix}-log`).replaceChildren(...log.slice().reverse().map((entry) => el("div", { className: entry.level }, `${clock(entry.t)}  ${entry.message}`)));
  }
}

/** 主機負載在一段期間的平均與最高。 */
function loadRange(key, since) {
  const values = state.sys.filter((s) => s[key] != null && (!since || s.t >= since - 2)).map((s) => s[key]);
  return values.length ? { avg: values.reduce((a, b) => a + b, 0) / values.length, max: Math.max(...values) } : null;
}
function hostTiles(since) {
  const load = state.system?.load, t = lentTo() ? null : state.status?.telemetry;
  if (!load) return [];
  const tile = (label, key, unit, digits, bad = false) => {
    const range = loadRange(key, since);
    return [label, load[key] == null ? null : fx(load[key], digits), unit, { bad, sub: range ? `平均 ${fx(range.avg, digits)}・最高 ${fx(range.max, digits)}` : "" }];
  };
  return [tile("CPU 使用率", "cpu", "%", 0), tile("記憶體使用率", "mem", "%", 0), tile("CPU 溫度", "temp", "°C", 1, load.temp >= 80),
    tile("系統負載", "load", "", 2), tile("RFIC 溫度", "rfic", "°C", 1),
    ["功耗", t?.power_w == null ? null : fx(t.power_w), "W", { sub: `供電：${t?.power_source || "未知"}` }]];
}
function drawLoad(canvas) {
  const pick = (key) => state.sys.filter((s) => s[key] != null).map((s) => [s.t, s[key]]);
  lineChart(canvas, [
    { name: "CPU %", color: PALETTE[0], points: pick("cpu") },
    { name: "記憶體 %", color: PALETTE[3], points: pick("mem") },
    { name: "CPU 溫度 °C", color: PALETTE[1], points: pick("temp") },
    { name: "RFIC 溫度 °C", color: PALETTE[2], points: pick("rfic") },
  ], { title: "CPU / 記憶體 (%)、溫度 (°C)", ymax: 100 });
}
/** 只在效能頁顯示時才畫；系統負載每 2 秒更新一次。 */
function renderLoad() {
  if (state.page === "perf") { fillTiles($("#perf-host"), hostTiles(isSingle(state.live) ? state.live.started_at : null)); drawLoad($("#ch-sys")); }
  if (state.page === "cperf" && cperfView() === "chain") {
    fillTiles($("#cperf-host"), hostTiles(isChain(state.live) ? state.live.started_at : null));
    drawLoad($("#ch-csys"));
  }
}

// ── 目前任務 ────────────────────────────────────────────
const isChain = (live) => Boolean(live?.started_at) && live.source === "chain";
const isSingle = (live) => Boolean(live?.started_at) && live.source !== "chain";
function runState(live) {
  if (!live?.started_at) return ["閒置", ""];
  return live.running ? live.stopping ? ["停止中", "warn"] : ["執行中", "run"] : live.error ? ["錯誤停止", "err"] : ["已結束", ""];
}
function setPill(selector, [text, cls]) {
  $(selector).className = `pill ${cls}`;
  $(selector).querySelector(".t").textContent = text;
}
function taskRows(live) {
  const chain = live.chain, p = live.progress, steps = chain?.steps.filter((s) => s.enabled) || [];
  const now = live.running ? p.step < 0 ? "啟動準備中" : `${stepLabel(p.step, chain)}（循環 ${p.cycle}${p.loops ? ` / ${p.loops}` : ""}）` : "—";
  const rx = chain?.rx;
  return [
    ["任務", `${SOURCE_NAMES[live.source]}${live.label ? ` · ${live.label}` : ""}`],
    ["正在進行", now],
    ["接收模式", [...new Set(steps.filter((s) => methodOf(s)).map(methodName))].join("、")],
    ...(steps.length === 1 ? [["設定", stepSummary(steps[0])]] : []),
    ...(rx ? [["接收環境", environmentText(rx)]] : []),
    ["開始", stamp(live.started_at)], ["已執行", duration(elapsed(live))],
    ["完成循環", `${live.cycles_done ?? 0}${chain?.loops ? ` / ${chain.loops}` : "（無限）"}`],
    ["結果", live.running ? "執行中" : live.error || "正常結束 / 手動停止", live.error ? "bad" : ""],
    ["FPGA", fpgaImageName()], ["libbladeRF", state.info?.libbladerf || ""],
  ];
}
const environmentText = (rx) => `${METHOD_NAMES[rx.mode]} · RX${rx.channel + 1} · ${rx.gain_db} dB · ${rx.sample_rate_msps} MS/s · BW ${rx.bandwidth_mhz} MHz`;

// ── 功能效能監控頁 ──────────────────────────────────────
const SOURCE_KINDS = { sweep: "sweep", iq: "iq", stft: "stft", wifi: "decode", record: "record", iqrec: "record", tx: "transmit" };
const SOURCE_PAGES = { sweep: "sweep", iq: "iq", stft: "stft", wifi: "wifi", record: "lab:record", iqrec: "iqrec", tx: "tx", chain: "chain" };
const KIND_CHARTS = {
  sweep: [["#ch-sweep", "sweeps_per_s", "Sweep 速度 (sweeps/s，每次)", "sweeps/s"]],
  iq: [["#ch-iq", "effective_msps", "IQ 有效速率 (MS/s，每次)", "MS/s"]],
  stft: [["#ch-stft", "captures_per_s", "STFT 擷取速度 (次/s，每次)", "次/s"]],
  decode: [["#ch-decode", "windows_per_s", "解碼：收到的 OFDM 視窗 (個/s，每次)", "個/s"],
    ["#ch-decode-extra", "extra_ms", "解碼：每次停留的額外時間 (ms)", "ms"]],
};

/** 某類步驟中符合條件的階段的平均耗時（毫秒文字）；沒有時是 null。 */
function stageAverage(live, kind, match) {
  const rows = live?.stats?.stages.filter((r) => r.step >= 0 && live.chain?.steps[r.step]?.type === kind && match(r.stage)) || [];
  const count = rows.reduce((a, r) => a + r.count, 0);
  return count ? ms(rows.reduce((a, r) => a + r.total_s, 0) * 1e3 / count) : null;
}
function speedTiles(live) {
  const stats = live?.stats;
  if (!stats) return [];
  const { kinds } = stats, average = (kind, start) => stageAverage(live, kind, (stage) => stage.startsWith(start));
  return [...sweepTiles(kinds.sweep), ...iqTiles(kinds.iq),
    ...(kinds.iq ? [["換頻平均", average("iq", "換頻"), "ms"], ["丟棄舊樣本平均", average("iq", "丟棄舊樣本"), "ms"], ["IQ 擷取平均", average("iq", "IQ 擷取"), "ms"]] : []),
    ...stftTiles(kinds.stft), ...(kinds.stft ? [["STFT 擷取平均", average("stft", "STFT 擷取"), "ms"]] : []),
    ...decodeTiles(kinds.decode), ...(kinds.transmit ? [["發射斷料", kinds.transmit.underruns, "次", { bad: kinds.transmit.underruns > 0 }],
      ["USB 資料量", fx(kinds.transmit.usb_mb_s, 1), "MB/s"]] : []), ...runTiles(live, stats),
    ["啟動準備", prepareMs(stats) == null ? null : ms(prepareMs(stats)), "ms"],
    ["核心時間比例", coreShare(stats) == null ? null : fx(coreShare(stats), 1), "%"]];
}

function renderPerfPage() {
  const live = state.live, ours = isSingle(live), stats = ours ? live.stats : null, from = ours ? live.started_at - 1 : null;
  setPill("#perf-pill", ours ? runState(live) : ["閒置", ""]);
  $("#perf-src").textContent = ours ? `${SOURCE_NAMES[live.source]}${live.label ? ` · ${live.label}` : ""}` : "";
  $("#perf-open").disabled = !ours;
  $("#perf-open").textContent = ours ? `回到「${SOURCE_NAMES[live.source]}」` : "回到功能頁";
  $("#perf-reset").disabled = !ours;
  const other = yoloActive() ? "YOLO 辨識正在使用這片 bladeRF" : isChain(live) ? `最近一次執行的是任務串（${runState(live)[0]}）` : "";
  setNotice("#perf-other", other && `${other}，它的效能在「複合效能監控」。`, "cperf");
  $("#perf-other").classList.toggle("warn", yoloActive() || (state.running && isChain(live)));
  if (changed($("#perf-task"), [ours, live?.running, live?.progress, live?.cycles_done, Math.floor(elapsed(live) || 0)])) {
    fillKv("#perf-task", ours ? taskRows(live) : [["任務", "尚未執行單一功能"]]);
  }
  renderIssues("perf", live, ours);
  fillTiles($("#perf-health"), ours ? healthTiles(live) : [], "開始 Sweep、IQ、STFT 或解碼後顯示");
  fillTiles($("#perf-tiles"), ours ? speedTiles(live) : [], "開始 Sweep、IQ、STFT 或解碼後顯示");
  renderCycle($("#perf-cycle"), stats?.cycle || null);
  renderGantt($("#perf-timeline"), stats?.timeline, live?.chain);
  fillTable($("#perf-stages"), STAGE_HEADERS, stats ? stageRows(stats.stages, () => true, live.chain) : []);
  const runs = ours ? currentRuns(live) : [];
  lineChart($("#ch-rate"), [{ name: "更新率", color: PALETTE[0], points: runs.filter((r) => r.kind === "cycle" && !r.partial && r.wall_ms > 0).map((r) => [r.t, 1000 / r.wall_ms, r.run]) }],
    { title: "更新率（每秒完成幾個循環）", unit: "循環/s", from });
  const kind = ours ? SOURCE_KINDS[live.source] : "";
  for (const box of $$("#perf-charts [data-kind]")) box.hidden = box.dataset.kind !== kind;
  for (const [id, field, title, unit] of KIND_CHARTS[kind] || []) lineChart($(id), seriesBy(state.runs, kind, field), { title, unit });
  fillTable($("#perf-records"), RECORD_HEADERS, recordRows(runs));
  $("#perf-decode").hidden = !live?.decode?.steps.length;
  if (!$("#perf-decode").hidden) renderWifiStatus();
  renderLoad();
}

/** 頁面上方的提示，後面接一個到別頁的連結。 */
function setNotice(selector, text, page = "") {
  if (!changed($(selector), [text, page])) return;
  $(selector).replaceChildren(...(text ? [text, page ? el("button", { className: "link", onclick: () => showPage(page) }, "前往") : ""] : []));
}

// ── 複合效能監控頁 ──────────────────────────────────────
const cperfView = () => state.cperfView;
function setCperfView(view, remember = true) {
  state.cperfView = view;
  if (remember) writeStorage("cperfView", { name: view });
  if (state.page === "cperf") { Yolo.loop(); renderPage(true); }
}
/** 打開複合效能監控；沒指定時跟著正在跑的那一種。 */
function openCperf(view) {
  const running = yoloActive() ? "yolo" : state.running && state.source === "chain" ? "chain" : "";
  if (view || running) setCperfView(view || running, false);
}

function renderCperfPage() {
  const view = cperfView();
  $("#page-cperf").dataset.view = view;
  $$("#cperf-view button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
  if (view === "yolo") { renderYoloHead(); return; }
  const live = state.live, ours = isChain(live), stats = ours ? live.stats : null, chain = ours ? live.chain : null;
  setPill("#cperf-pill", ours ? runState(live) : ["閒置", ""]);
  $("#cperf-src").textContent = ours ? live.label || "" : "";
  $("#cperf-open").textContent = "回到「任務串」";
  $("#cperf-stop").disabled = !(state.running && state.source === "chain") || state.status?.stopping;
  $("#btn-reset-stats").disabled = !ours;
  const decoding = ours && live.decode?.steps.length;
  if (yoloActive()) setNotice("#cperf-other", "YOLO 辨識正在使用這片 bladeRF，請按上面的「YOLO 辨識」查看。");
  else if (isSingle(live)) setNotice("#cperf-other", `最近一次執行的是單一功能「${SOURCE_NAMES[live.source]}」，它的效能在「功能效能監控」。`, "perf");
  else setNotice("#cperf-other", decoding ? "各頻道與 OFDM 視窗的解碼細節在「功能效能監控」。" : "", "perf");
  $("#cperf-other").classList.toggle("warn", !decoding);
  if (changed($("#cperf-task"), [ours, live?.running, live?.progress, live?.cycles_done, Math.floor(elapsed(live) || 0)])) {
    fillKv("#cperf-task", ours ? taskRows(live) : [["任務", "尚未執行任務串"]]);
  }
  renderIssues("cperf", live, ours);
  fillTiles($("#chain-tiles"), stats ? [...healthTiles(live), ...chainTiles(live, stats).filter(([label]) => label !== "錯誤 / 異常")] : [], "尚未執行任務串");
  renderCycle($("#cperf-cycle"), stats?.cycle || null);
  const cycle = stats?.cycle || null, switches = stats?.switches || [];
  if (changed($("#cperf-steps"), cycle)) fillTable($("#cperf-steps"), CYCLE_HEADERS, cycleRows(cycle, (i) => stepLabel(i, chain)), "完成一個循環後顯示");
  if (changed($("#cperf-switches"), [switches, cycle?.count])) {
    fillTiles($("#cperf-switch-tiles"), switchTiles(chain, stats), "收過兩次訊號後顯示");
    fillTable($("#cperf-modes"), MODE_HEADERS, modeRows(chain, switches), "收過兩次訊號後顯示");
    fillTable($("#cperf-switches"), SWITCH_HEADERS, switchRows(chain, switches, cycle?.count), "收過兩次訊號後顯示");
  }
  const from = ours ? live.started_at - 1 : null, runs = ours ? currentRuns(live) : [];
  const cycles = runs.filter((r) => r.kind === "cycle" && !r.partial && r.loss_ms != null);
  lineChart($("#ch-loss"), [["收訊", "receive_ms", 0], ["切換與其他損失", "loss_ms", 1], ["等待", "wait_ms", 3]]
    .filter(([, key]) => key !== "wait_ms" || cycles.some((r) => r.wait_ms > 0))
    .map(([name, key, color]) => ({ name, color: PALETTE[color], points: cycles.map((r) => [r.t, r[key], r.run]) })),
  { title: "每個循環的收訊與損失 (ms)", unit: "ms", from });
  lineChart($("#ch-cycle"), ["cycle", "iq", "stft", "sweep", "decode", "wait"].flatMap((kind) => seriesBy(runs, kind, "wall_ms", from))
    .map((s, i) => ({ ...s, color: PALETTE[i % PALETTE.length] })), { title: "循環與步驟耗時 (ms)", unit: "ms", from });
  renderGantt($("#timeline"), stats?.timeline, chain);
  fillTable($("#per-task"), PER_TASK_HEADERS, stats ? perTaskRows(chain, stats) : []);
  fillTable($("#stats"), STAGE_HEADERS, stats ? stageRows(stats.stages, () => true, chain) : []);
  fillTable($("#run-records"), RECORD_HEADERS, recordRows(runs));
  renderLoad();
}

// ── YOLO 的巡頻週期與換頻損失（狀態由 yolo.js 取得） ────
const HOP_HEADERS = ["換頻", ["次數", "num"], ["平均 ms", "num"], ["首次 ms", "num"], ["之後平均 ms", "num"], ["p95", "num"], ["最大", "num"],
  ["每輪 ms", "num"], "時間花在哪"];
let rounds = [];
function resetRounds() { rounds = []; }
function addRounds(more) { if (more?.length) rounds = rounds.concat(more).slice(-600); }
function renderPatrol(patrol, label) {
  const { switches = [], cycle = null } = patrol || {};
  const mhz = (fc) => `${fx(fc, 1)} MHz`;
  renderCycle($("#yolo-cycle"), cycle, label);
  if (changed($("#yolo-cycle-steps"), cycle)) fillTable($("#yolo-cycle-steps"), CYCLE_HEADERS, cycleRows(cycle, mhz), "巡完一輪後顯示");
  if (changed($("#yolo-switches"), [switches, cycle?.count])) {
    const longest = Math.max(...switches.map((r) => r.avg_ms), 1e-9), average = cycle?.average;
    fillTiles($("#yolo-switch-tiles"), switches.length ? [
      ["每輪週期", average ? ms(average.wall_ms) : null, "ms", { big: true, sub: average ? `每頻點每秒更新 ${fx(1000 / average.wall_ms, 2)} 次` : "" }],
      ["每輪損失", average ? ms(average.loss_ms) : null, "ms", { sub: average ? `佔一輪 ${pct(average.loss_ms, average.wall_ms)}%` : "" }],
      ["收訊時間比例", average ? pct(average.receive_ms, average.wall_ms) : null, "%"],
      ["每次換頻損失", ms(averageLoss(switches)), "ms", { sub: `最大 ${ms(Math.max(...switches.map((r) => r.max_ms)))} ms` }],
    ] : [], "收過兩張後顯示");
    fillTable($("#yolo-switches"), HOP_HEADERS, [...switches].sort((a, b) => b.total_s - a.total_s).map((r) => [
      r.from === r.to ? `${mhz(r.to)}（同頻點連續）` : `${mhz(r.from)} → ${mhz(r.to)}`, r.count, ms(r.avg_ms), ms(r.first_ms), ms(r.repeat_ms), ms(r.p95_ms),
      ms(r.max_ms), cycle ? ms(r.total_s * 1e3 / cycle.count) : "—", lossBar(r.parts, longest, label)]), "收過兩張後顯示");
  }
  lineChart($("#ch-rounds"), [["整輪", "wall_ms", 0], ["收訊", "receive_ms", 2], ["損失", "loss_ms", 1]]
    .map(([name, key, color]) => ({ name, color: PALETTE[color], points: rounds.map((r) => [r.t, r[key]]) })), { title: "每輪巡頻的時間 (ms)", unit: "ms" });
}
function renderYoloHead() {
  const { text, cls, summary, busy, problem } = Yolo.head();
  setPill("#cperf-pill", [text, cls]);
  $("#cperf-src").textContent = summary;
  $("#cperf-open").textContent = "回到「YOLO 辨識」";
  $("#cperf-stop").disabled = !busy;
  setNotice("#cperf-other", problem || (state.running ? `目前正在執行「${SOURCE_NAMES[state.source]}」，不是 YOLO 辨識。` : ""));
  $("#cperf-other").classList.add("warn");
}

// ── 各頁上方的效能列 ────────────────────────────────────
/** 這一頁的任務最近的速度：[標籤, 文字]。 */
function headline(live) {
  const k = live?.stats?.kinds || {};
  if (live?.source === "chain") return ["循環速率", cycleRow(live.stats) ? `${fx(60000 / cycleRow(live.stats).avg_ms, 1)} 循環/分` : "—"];
  if (k.sweep) return ["Sweep 速度", `${fx(k.sweep.sweeps_per_s, 1)} sweeps/s`];
  if (k.iq) return ["IQ 有效速率", `${fx(k.iq.effective_msps, 1)} MS/s`];
  if (k.stft) return ["STFT 擷取速度", `${fx(k.stft.captures_per_s, 1)} 次/s`];
  if (k.decode) return ["OFDM 視窗", `${fx(k.decode.windows_per_s, 0)} 個/s`];
  return ["更新率", "—"];
}
/** 一頁的效能列要顯示什麼。cells 是 [標籤, 文字, 樣式]。 */
function stripData(page) {
  const live = state.live, active = Boolean(live?.started_at);
  const mine = active && SOURCE_PAGES[live.source] === page;
  const cpu = ["CPU 使用率", state.system?.load.cpu == null ? "—" : `${fx(state.system.load.cpu, 0)}%`];
  if (page === "yolo") {
    const { text, cls, cells } = Yolo.head();
    return { pill: [text, cls], cells: [...cells, cpu], target: "cperf", view: "yolo" };
  }
  const composite = page === "chain";
  const target = { target: composite ? "cperf" : "perf", view: composite ? "chain" : "" };
  if (!mine) {
    const busy = yoloActive() ? "YOLO 辨識" : state.running ? SOURCE_NAMES[state.source] : "";
    return { pill: busy ? [`正在執行「${busy}」`, "warn"] : ["閒置", ""], cells: [cpu], ...target };
  }
  const [text, cls] = runState(live), rate = successRate(live), cycle = live.stats && cycleRow(live.stats);
  const errors = issueCount(live.issues, "error"), warnings = issueCount(live.issues, "warning");
  return { pill: [text, cls], cells: [
    ...(live.stats ? [headline(live)] : []),
    ["平均循環", cycle ? `${ms(cycle.avg_ms)} ms` : "—"],
    ["步驟成功率", rate == null ? "—" : `${fx(rate, rate === 100 ? 0 : 1)}%`, rate < 100 ? "bad" : ""],
    ...(page === "wifi" && live.decode ? [["漏接的視窗", ...((n) => [n ? `▲ ${n}` : "0", n ? "warnv" : ""])(decodeLoss(live.decode.steps))]] : []),
    ["錯誤", errors ? `✕ ${errors}` : "0", errors ? "bad" : ""], ["警告", warnings ? `▲ ${warnings}` : "0", warnings ? "warnv" : ""], cpu], ...target };
}
/** 按鈕只建一次：每次更新都換掉的話，按下與放開之間節點不同就按不到。 */
function renderStrip(page = state.page) {
  const strip = $(`[data-strip="${page}"]`);
  if (!strip) return;
  if (!strip._open) {
    strip._open = el("button", { className: "btn sm", onclick: () => { const { target, view } = stripData(page); if (view) setCperfView(view); showPage(target); } }, "效能監控 →");
    strip._pill = el("span", { className: "pill" }, el("span", { className: "dot" }), el("span", { className: "t" }));
    strip._cells = el("div", { className: "cells" });
    strip.append(strip._pill, strip._cells, withHelp(strip._open, "perf/strip"));
  }
  const { pill, cells } = stripData(page);
  if (!changed(strip, [pill, cells])) return;
  strip._pill.className = `pill ${pill[1]}`;
  strip._pill.querySelector(".t").textContent = pill[0];
  strip._cells.replaceChildren(...cells.map(([label, value, cls]) => withHelp(el("span", {}, label, " ", el("b", { className: cls || "" }, value)), `tile/${label}`)));
}

/** 上方列的任務狀態：點下去到對應的效能頁。 */
function openRunning() {
  if (yoloActive()) setCperfView("yolo", false);
  else if (state.source === "chain") setCperfView("chain", false);
  showPage(yoloActive() || state.source === "chain" ? "cperf" : "perf");
}
function renderLiveDots() {
  $("#lab-live").hidden = !(lab.running || (state.running && state.source === "record"));
  $("#iqrec-live").hidden = !(state.running && state.source === "iqrec");
  $("#tx-live").hidden = !(state.running && state.source === "tx");
  $("#perf-live").hidden = !(state.running && state.source !== "chain");
  $("#cperf-live").hidden = !(yoloActive() || (state.running && state.source === "chain"));
}

function bindPerf() {
  $("#job-pill").onclick = openRunning;
  $("#perf-open").onclick = () => goTo(SOURCE_PAGES[state.live?.source] || "sweep");
  $("#perf-reset").onclick = guard(resetStats);
  $("#btn-reset-stats").onclick = guard(resetStats);
  $$("#cperf-view button").forEach((b) => { b.onclick = () => setCperfView(b.dataset.view); });
  $("#cperf-open").onclick = () => showPage(cperfView() === "yolo" ? "yolo" : "chain");
  $("#cperf-stop").onclick = guard(async () => { if (cperfView() === "yolo") await Yolo.stop(); else applyStatus(await device("stop")); });
}
async function resetStats() {
  await device("reset_stats");
  state.wifiFrames = [];
}
