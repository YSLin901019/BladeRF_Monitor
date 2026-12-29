"use strict";
// 解碼實驗室頁：錄製解碼頻段的原始訊號、回放錄製檔、疊加背景雜訊、統計不同 SNR 的解碼率並比較。
// 共用工具在 app.js，這個檔只定義函式與常數，先載入。

const LAB_COLORS = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];
const LAB_PHY = { dji: "DJI", dsss: "DSSS", ofdm: "OFDM" };
const LAB_PHY_COLORS = { dji: "#ffffff", dsss: "#ff5dd2", ofdm: "#7dffef" };   // 疊在瀑布圖上的標記，要和色階分得開
const LAB_RATE = 76.8;                 // MS/s
const LAB_LOG_ROWS = 200;
const LAB_MAX_LEVELS = 80;             // 和 lab.py 的 MAX_LEVELS 相同
const REC_BANDS = { "2.4": 2437, "5.8": 5765, "5.8v": 5806.5, "5.1": 5200, "5.1v": 5221.5 };
/** 中心頻率 → Wi-Fi 頻道，和 replay.py 的 RECEIVERS 相同；5786.5 是 5.8v 以前的中心，舊的錄製檔會用到。 */
const LAB_WIFI = { 2437: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], 5765: [149, 153, 157], 5786.5: [153, 157, 161],
  5806.5: [157, 161, 165], 5200: [36, 40, 44], 5221.5: [40, 44, 48] };

const LAB_VIEWS = ["record", "replay", "test"];

const lab = {
  recordings: [], results: [], disk: null, decoders: null, job: null, running: false, selected: null,
  view: "replay",
  play: null, image: null, cursor: 0, playing: false, speed: 1, last: 0, preview: {}, previewKey: "",
  meta: null, checked: new Set(), cache: new Map(), colors: new Map(), kinds: new Set(["target"]), axis: "snr", timer: null,
};

// ── 錄製 ───────────────────────────────
const numberOrNull = (text) => { const v = String(text).trim(); return v === "" ? null : Number(v); };
const DISTANCE_FIELD = { key: "distance_m", label: "距離 (m)", kind: "text", help: "rec_distance", placeholder: "選填",
  get: (o) => o.distance_m ?? "", set: (o, v) => { const n = numberOrNull(v); o.distance_m = Number.isNaN(n) ? null : n; }, rerender: true };
const recBands = (f) => f.mode === "fixed" ? [f.band] : f.bands;
const REC_SPECS = [
  { key: "mode", label: "錄製方式", kind: "select", options: [["fixed", "固定頻段（連續）"], ["poll", "輪詢多個頻段"]], help: "rec_mode", rerender: true, cls: "full" },
  { key: "band", label: "頻段", kind: "select", help: "rec_band", rerender: true, cls: "full", show: (f) => f.mode === "fixed",
    options: Object.keys(REC_BANDS).map((b) => [b, BAND_NAMES[b]]) },
  { key: "bands", label: "輪詢順序", kind: "chips", help: "rec_bands", options: Object.keys(REC_BANDS), max: () => Object.keys(REC_BANDS).length, rerender: true, cls: "full",
    show: (f) => f.mode === "poll" },
  { key: "dwell_ms", label: "每段停留 (ms)", help: "rec_dwell", show: (f) => f.mode === "poll" },
  { key: "duration_s", label: "錄製時間 (s)", help: "rec_duration" },
  { key: "gain_24", label: "2.4 GHz 增益 (dB)", help: "decode_gain", show: (f) => recBands(f).includes("2.4") },
  { key: "gain_58", label: "5 GHz 增益 (dB)", help: "decode_gain", show: (f) => recBands(f).some((b) => b !== "2.4") },
  { key: "channel", label: "天線", kind: "select", options: CHANNEL_NAMES(), help: "rec_antenna" },
  DISTANCE_FIELD,
  { key: "name", label: "名稱", kind: "text", help: "rec_name", placeholder: "空白時用頻段與時間", cls: "full" },
  { key: "note", label: "備註", kind: "text", help: "rec_note", placeholder: "機型、姿態、環境…", cls: "full" },
];
function CHANNEL_NAMES() { return [[0, "RX1"], [1, "RX2"]]; }   // app.js 比這個檔晚載入
const recDefaults = () => ({ mode: "fixed", band: "2.4", bands: ["2.4", "5.8"], dwell_ms: 500, duration_s: 10, gain_24: 30, gain_58: 35,
  channel: 0, distance_m: null, name: "", note: "" });

function recCalc(f) {
  const bands = recBands(f), size = f.duration_s * LAB_RATE * 4 / 1000;
  if (!bands.length) return "▲ 至少要選一個頻段";
  const lines = [`76.8 MS/s · 12 位元 · 約 ${fx(size, 2)} GB`];
  if (f.mode === "poll" && bands.length > 1) {
    const rounds = f.duration_s * 1000 / (f.dwell_ms * bands.length);
    lines.push(`每輪 ${bands.length} 段，約 ${fx(rounds, 1)} 輪；換頻的空檔不計入時間`);
  }
  if (lab.disk) lines.push(`磁碟剩 ${fx(lab.disk.free_bytes / 1e9, 0)} GB${size * 1e9 + lab.disk.reserve_bytes > lab.disk.free_bytes ? "\n▲ 空間不足" : ""}`);
  return lines.join("\n");
}

function recordChain() {
  const f = state.recForm, bands = recBands(f);
  if (!bands.length) throw new Error("至少要選一個頻段");
  const entries = bands.map((band) => ({ band, gain_db: band === "2.4" ? f.gain_24 : f.gain_58, dwell_ms: f.dwell_ms }));
  return {
    chain: { loops: 1, continue_on_error: false, steps: [{ type: "record", enabled: true, entries, duration_s: f.duration_s,
      channel: f.channel, bandwidth_mhz: 56, name: f.name, note: f.note, distance_m: f.distance_m }] },
    label: `${bands.join(" → ")} · ${f.duration_s} s`,
  };
}

function renderRecordForm() {
  const f = state.recForm, busy = state.running;
  renderFields($("#rec-form"), REC_SPECS, f, (spec) => {
    writeStorage("recForm", f);
    if (spec.rerender) renderRecordForm(); else $("#rec-calc").textContent = recCalc(f);
  }, busy);
  $("#rec-calc").textContent = recCalc(f);
  $("#rec-start").disabled = busy || !state.serial || Boolean(lentTo()) || lab.running || !canRun("record");
}

/** 錄製中的進度，與最近一筆錄好的檔案。 */
function renderRecordStatus() {
  const status = state.status, record = status?.progress?.record;
  const recording = status?.running && status.source === "record";
  $("#rec-progress").hidden = !recording;
  if (recording) {
    $("#rec-progress i").style.width = `${record ? record.samples / record.total * 100 : 0}%`;
    $("#rec-note").textContent = record ? `${record.centre_mhz} MHz · ${fx(record.samples / LAB_RATE / 1e6, 1)} / ${fx(record.total / LAB_RATE / 1e6, 1)} s` +
      (record.gaps ? ` · ▲ 掉樣本 ${record.gaps} 次` : "") : "準備中…";
  } else if (status?.source === "record" && status.recorded) {
    const done = lab.recordings.find((r) => r.id === status.recorded);
    $("#rec-note").textContent = done ? `已存成「${done.name}」（${fx(done.duration_s, 1)} s${done.gaps ? `，▲ 掉樣本 ${done.gaps} 次` : ""}）` : "已存檔";
  } else $("#rec-note").textContent = "";
  $("#rec-open").hidden = recording || !status?.recorded || !lab.recordings.some((r) => r.id === status.recorded);
}

// ── 資料 ────────────────────────────────────────────────
async function refreshLab() {
  const data = await api("/api/lab/list"), before = recording()?.name;
  Object.assign(lab, { recordings: data.recordings, results: data.results, disk: data.disk, job: data.job, running: data.running });
  if (!lab.recordings.some((r) => r.id === lab.selected)) selectRecording(lab.recordings[0]?.id ?? null, false);
  else if (lab.meta && recording().name !== before) lab.meta.name = recording().name;   // 改名後，表單才不會存回舊名稱
  for (const id of [...lab.checked]) if (!lab.results.some((r) => r.id === id)) lab.checked.delete(id);
  if (state.labForm.background && !lab.recordings.some((r) => r.id === state.labForm.background)) state.labForm.background = "";
  await loadChecked();
  if (state.page === "lab") renderLab();
}

const recording = () => lab.recordings.find((r) => r.id === lab.selected) || null;

function selectRecording(id, render = true) {
  lab.selected = id;
  const chosen = recording();
  lab.meta = chosen && { name: chosen.name, distance_m: chosen.distance_m, note: chosen.note };
  if (lab.play && lab.play.recording.id !== id) { lab.play = lab.image = null; lab.playing = false; }
  lab.cursor = 0;
  lab.preview = {};
  lab.previewKey = "";
  if (chosen) {
    const options = labChannels(), f = state.labForm;
    f.wifi_channels = f.wifi_channels.filter((c) => options.includes(c));
    if (!f.wifi_channels.length && options.length) f.wifi_channels = options.includes(6) ? [6] : options;   // 5 GHz 不知道發射源在哪個頻道，全部都收
    const latest = lab.results.find((r) => r.kind === "play" && r.recording.id === id);
    if (!lab.play && latest) guard(() => openPlay(latest.id))();
  }
  if (render) { renderLab(); updatePreview(); }
}

function labChannels() {
  const centres = recording()?.centres.map((c) => c.centre_mhz) || [2437];
  return [...new Set(centres.flatMap((c) => LAB_WIFI[c] || []))].sort((a, b) => a - b);
}

async function loadChecked() {
  for (const id of lab.checked) if (!lab.cache.has(id)) lab.cache.set(id, await api(`/api/lab/result?id=${id}`));
}

async function openPlay(id) {
  const result = await api(`/api/lab/result?id=${id}`);
  if (result.recording.id !== lab.selected) return;
  lab.play = result;
  lab.cursor = result.duration_s;   // 先顯示整段的結果；按播放從頭開始
  lab.playing = false;
  buildPlayImage();
  if (state.page === "lab") { renderLab(); updatePreview(); }
}

async function startLab(kind, body) {
  const result = await api(`/api/lab/${kind}`, { recording: lab.selected, ...body });
  Object.assign(lab, result);
  pollLab();
  renderLab();
}

/** 執行中每 0.5 秒問一次，結束後載入結果。 */
function pollLab() {
  clearTimeout(lab.timer);
  lab.timer = setTimeout(guard(async () => {
    const before = lab.job?.id;
    Object.assign(lab, await api("/api/lab/status"));
    renderLiveDots();
    if (lab.running) { pollLab(); renderLabJob(); return; }
    const job = lab.job;
    if (job?.id === before && job?.result && job.kind === "test") lab.checked.add(job.result);
    await refreshLab();
    if (job?.error) toast(job.error);
    else if (job?.result && job.kind === "play") await openPlay(job.result);
    else if (job?.result && job.kind === "export") { toast("已另存成新的錄製檔", "ok"); selectRecording(job.result); }
    renderForms();
  }), 500);
}

// ── 表單 ────────────────────────────────────────────────
const labDefaults = () => ({ dji: true, dsss: true, ofdm: true, wifi_channels: [6], wifi_shift: WIFI_SHIFT, ofdm_shift: OFDM_SHIFT, library: "auto", mode: "distance", background: "",
  drop_db: 0, seed: 1, by: "drop", from: 0, to: 30, step: 3, snr_from: 20, snr_to: -6, reference: "auto", repeats: 1, scope: "packets", name: "" });
const LAB_DECODE_SPECS = [
  { key: "dji", label: "DJI", kind: "check", help: "lab_dji" },
  { key: "dsss", label: "DSSS", kind: "check" }, { key: "ofdm", label: "OFDM", kind: "check" },
  { key: "wifi_channels", label: "Wi-Fi 頻道", kind: "chips", options: labChannels, max: () => labChannels().length, help: "lab_channels", cls: "full" },
  { key: "wifi_shift", label: "DSSS 縮放", kind: "select", cls: "full", options: () => shiftOptions(WIFI_SHIFT) },
  { key: "ofdm_shift", label: "OFDM 縮放", kind: "select", cls: "full", options: () => shiftOptions(OFDM_SHIFT) },
  { key: "library", label: "解碼用的 libbladeRF", kind: "select", help: "lab_library", cls: "full",
    options: () => [["auto", `自動${lab.decoders?.[0] ? `（${lab.decoders[0].version}）` : ""}`], ...(lab.decoders || []).map((d) => [d.id, `${d.name} · ${d.version}`])] },
];
const LAB_NOISE_SPECS = [
  { key: "mode", label: "加工方式", kind: "select", options: [["distance", "模擬距離變遠"], ["add", "提高雜訊底"]], help: "lab_mode", rerender: true, cls: "full" },
  { key: "background", label: "雜訊來源", kind: "select", help: "lab_background", cls: "full",
    options: () => [["", "依這筆錄製的雜訊底產生"], ...lab.recordings.filter((r) => r.id !== lab.selected).map((r) => [r.id, `背景錄製：${r.name}`])] },
];
const LAB_DROP_SPECS = [
  { key: "drop_db", label: "SNR 降低 (dB)", help: "lab_drop", rerender: true }, { key: "seed", label: "亂數種子", help: "lab_seed" }];
const LAB_TEST_SPECS = [
  { key: "by", label: "測試點", kind: "select", options: [["drop", "依 SNR 降低量"], ["snr", "依目標 SNR"]], help: "lab_by", rerender: true, cls: "full" },
  { key: "from", label: "最少降低 (dB)", help: "lab_range", show: (f) => f.by === "drop" }, { key: "to", label: "最多降低 (dB)", help: "lab_range", show: (f) => f.by === "drop" },
  { key: "snr_from", label: "最高 SNR (dB)", help: "lab_range", show: (f) => f.by === "snr" }, { key: "snr_to", label: "最低 SNR (dB)", help: "lab_range", show: (f) => f.by === "snr" },
  { key: "step", label: "間隔 (dB)", help: "lab_step" }, { key: "repeats", label: "重複次數", help: "lab_repeats" },
  { key: "reference", label: "基準訊號", kind: "select", help: "lab_reference", cls: "full", show: (f) => f.by === "snr",
    options: () => [["auto", "自動（封包最多的無人機）"], ...(lab.play?.groups || []).filter((g) => g.snr_db != null).map((g) => [g.key, `${groupName(g)} · ${fx(g.snr_db, 1)} dB`])] },
  { key: "scope", label: "處理範圍", kind: "select", options: [["packets", "只處理有封包的時段（快）"], ["all", "整段"]], help: "lab_scope", cls: "full" },
  { key: "name", label: "結果名稱", kind: "text", placeholder: "空白時用錄製檔名稱", help: "lab_name", cls: "full" },
];
const LAB_META_SPECS = [
  { key: "name", label: "名稱", kind: "text", help: "rec_name", cls: "full" }, DISTANCE_FIELD,
  { key: "note", label: "備註", kind: "text", help: "rec_note", cls: "full" }];

const labRecipe = (f) => ({ mode: f.mode, background: f.background || null, drop_db: f.drop_db, seed: f.seed });
const labDecode = (f) => ({ dji: f.dji, dsss: f.dsss, ofdm: f.ofdm, wifi_channels: f.wifi_channels, wifi_shift: f.wifi_shift, ofdm_shift: f.ofdm_shift });

/** 測試點：從起點到終點，每隔 step 一個，含兩端。 */
function levelValues(from, to, step) {
  const size = Math.abs(step);
  if (![from, to, size].every(Number.isFinite) || !size) return [];
  const count = Math.floor(Math.abs(to - from) / size + 1e-9);
  const out = Array.from({ length: Math.min(count, 99) + 1 }, (_, i) => +(from + Math.sign(to - from) * i * size).toFixed(3));
  if (out.length < 99 && Math.abs(out.at(-1) - to) > 1e-6) out.push(to);
  return out;
}
const labLevels = (f) => f.by === "drop" ? levelValues(f.from, f.to, f.step) : levelValues(f.snr_from, f.snr_to, f.step);

/** 自由空間：每 6 dB 距離加倍。 */
const farther = (drop) => 10 ** (drop / 20);
function dropNote(drop, mode) {
  if (!drop) return "0 dB：不加工，直接用原始訊號";
  if (mode === "add") return `訊號不變，雜訊底提高 ${drop} dB`;
  const from = recording()?.distance_m;
  return `訊號衰減 ${drop} dB，雜訊底不變；自由空間約 ${fx(farther(drop), 1)} 倍距離${from ? `（${fx(from, 0)} m → ${fx(from * farther(drop), 0)} m）` : ""}`;
}

function renderLabForms() {
  const f = state.labForm, busy = lab.running;
  const changed = (spec) => {
    writeStorage("labForm", f);
    if (["mode", "background", "drop_db", "seed"].includes(spec.key)) updatePreview();
    if (spec.rerender) renderLabForms(); else renderLabCalc();
  };
  renderFields($("#lab-decode"), LAB_DECODE_SPECS, f, changed, busy);
  renderFields($("#lab-noise"), lab.view === "test" ? LAB_NOISE_SPECS : [...LAB_NOISE_SPECS, ...LAB_DROP_SPECS], f, changed, busy);
  renderFields($("#lab-test"), LAB_TEST_SPECS, f, changed, busy);
  if (lab.meta) renderFields($("#lab-meta"), LAB_META_SPECS, lab.meta, () => {}, busy);
  $("#lab-meta-panel").hidden = !lab.meta;
  renderLabCalc();
}

function renderLabCalc() {
  const f = state.labForm, ready = Boolean(recording()) && !lab.running;
  const device = state.running || yoloActive();
  $("#lab-noise-calc").textContent = lab.view === "test" ? "" : dropNote(f.drop_db, f.mode);
  const levels = labLevels(f);
  const last = levels.at(-1);
  $("#lab-test-calc").textContent = levels.length > LAB_MAX_LEVELS ? `▲ 測試點最多 ${LAB_MAX_LEVELS} 個，請加大間隔` :
    `${levels.length} 個測試點 × ${f.repeats} 次` + (f.by === "drop" && levels.length ? `\n${dropNote(last, f.mode)}` : "");
  for (const id of ["#lab-play", "#lab-start"]) $(id).disabled = !ready || device;
  $("#lab-export").disabled = !ready || device || !f.drop_db;
  $("#lab-busy").textContent = device ? "裝置任務執行中：回放會用掉大部分的 CPU，請先停止任務" : lab.decoders && !lab.decoders.length
    ? "找不到有解碼功能的 libbladeRF，請先執行 tools/build_libraries.sh 1.4.0" : "";
}

// ── 錄製檔清單 ──────────────────────────────────────────
const REC_HEADERS = ["名稱", "錄製時間", "頻段", ["長度 s", "num"], ["段數", "num"], "天線", ["強度 dBFS", "num"], ["削波 %", "num"], ["距離 m", "num"], ["大小 GB", "num"], "備註", ""];

function recordingRow(r) {
  const rename = el("button", { className: "btn sm", textContent: "改名" });
  rename.onclick = guard(async (event) => {
    event.stopPropagation();
    const name = prompt("錄製檔名稱（資料夾會一起改名）", r.name);
    if (!name || name === r.name) return;
    const saved = await api("/api/lab/recording/update", { id: r.id, name });
    await refreshLab();
    toast(`已改名，資料夾是「${saved.folder}」`, "ok");
  });
  const remove = el("button", { className: "btn sm danger", textContent: "刪除" });
  remove.onclick = guard(async (event) => {
    event.stopPropagation();
    if (!confirm(`刪除錄製檔「${r.name}」（${fx(r.bytes / 1e9, 2)} GB）？已有的測試結果會保留。`)) return;
    await api("/api/lab/recording/delete", { id: r.id });
    await refreshLab();
  });
  const clip = Math.max(...r.centres.map((c) => c.clip_pct));
  const how = r.derived ? `加工：${r.derived.from_name} −${r.derived.recipe.drop_db} dB` : "";
  const cells = [{ v: r.name, title: `資料夾：${r.folder}` }, stamp(r.created), r.centres.map((c) => `${c.centre_mhz} (${c.gain_db} dB)`).join("、"), fx(r.duration_s, 1),
    r.gaps ? { v: `${r.segment_count} ▲`, title: `掉樣本 ${r.gaps} 次`, cls: "bad" } : r.segment_count, `RX${r.antenna + 1}`,
    r.centres.map((c) => fx(c.rms_dbfs, 1)).join(" / "), { v: fx(clip, 3), cls: clip > 0.1 ? "bad" : "" }, r.distance_m, fx(r.bytes / 1e9, 2),
    [r.note, how].filter(Boolean).join(" · "), el("span", {}, rename, " ", remove)];
  cells.rowClass = "click" + (r.id === lab.selected ? " sel" : "");
  cells.onclick = () => selectRecording(r.id);
  return cells;
}

// ── 工作進度 ────────────────────────────────────────────
const JOB_NAMES = { play: "回放", test: "SNR 測試", export: "另存" };
function renderLabJob() {
  const job = lab.job;
  $("#lab-job").hidden = !lab.running;
  if (!lab.running || !job) return;
  const share = job.total ? job.done / job.total : 0, spent = Date.now() / 1000 - job.started;
  $("#lab-job i").style.width = `${share * 100}%`;
  const left = share > 0.05 ? ` · 約剩 ${duration(spent / share - spent)}` : "";
  $("#lab-job-text").textContent = `${JOB_NAMES[job.kind]}：${job.name} · ${job.stage} · ${fx(share * 100, 0)}%${left}`;
}

// ── 回放 ────────────────────────────────────────────────
/** DJI 或 OpenDroneID 的識別碼；一般 Wi-Fi 沒有。 */
function groupName(g) {
  const phy = LAB_PHY[g.phy];
  if (g.phy === "dji") return g.target === "dji:" ? "DJI（無識別碼）" : `DJI ${g.target.slice(4)}`;
  if (!g.target) return `${phy} 一般 Wi-Fi`;
  return `${phy} RID ${g.names?.[0] ? `${g.names[0]}（${g.target.slice(5)}）` : g.target.slice(5)}`;
}

/** 依這段訊號的強弱範圍自動對應色階：回傳 [範圍文字, 代碼 → RGB]。 */
function autoColors(codes) {
  const count = new Uint32Array(256);
  for (const c of codes) count[c]++;
  const at = (share) => { let left = codes.length * share, i = 0; while (i < 255 && (left -= count[i]) > 0) i++; return i; };
  const lo = at(0.02), hi = Math.max(lo + 24, at(0.998));   // 至少 15 dB，純雜訊才不會被放大成花花一片
  const base = Math.round((settings.dbmin - DB_FLOOR) / DB_STEP), top = Math.round((settings.dbmax - DB_FLOOR) / DB_STEP);
  const colors = Array.from({ length: 256 }, (_, c) => lut[Math.round(Math.min(255, Math.max(0, base + (Math.min(1, Math.max(0, (c - lo) / (hi - lo)))) * (top - base))))]);
  return [`色階 ${fx(toDb(lo), 0)} … ${fx(toDb(hi), 0)} dBFS`, colors];
}

/** 橫軸時間、縱軸頻率（上高下低）；解碼結果的標記另外疊上去。 */
function buildPlayImage() {
  const { view, duration_s } = lab.play, codes = decode(view.image), cols = view.cols;
  const width = Math.min(2000, view.times.length), canvas = el("canvas", { width, height: cols });
  const ctx = canvas.getContext("2d"), image = ctx.createImageData(width, cols);
  const [range, colors] = autoColors(codes);
  $("#lab-range").textContent = range;
  let row = 0;
  for (let x = 0; x < width; x++) {
    const t = (x + 0.5) / width * duration_s;
    while (row + 1 < view.times.length && view.times[row + 1] <= t) row++;
    for (let k = 0; k < cols; k++) image.data.set([...colors[codes[row * cols + k]], 255], ((cols - 1 - k) * width + x) * 4);
  }
  ctx.putImageData(image, 0, 0);
  lab.image = canvas;
}

const PLAY_PAD = { l: 46, r: 8, t: 18, b: 20 };
function drawPlay() {
  const canvas = $("#lab-waterfall"), { ctx, width, height } = prepare(canvas), p = PLAY_PAD;
  const w = width - p.l - p.r, hgt = height - p.t - p.b;
  ctx.font = "10.5px ui-monospace, monospace";
  ctx.textBaseline = "middle";
  ctx.fillStyle = css("--muted");
  if (!lab.play) {
    ctx.textAlign = "center";
    ctx.fillText(recording() ? "按「回放並解碼」處理這筆錄製檔" : "尚無錄製檔，請先到「錄製」分頁錄製", width / 2, height / 2);
    return;
  }
  const total = lab.play.duration_s, x = (t) => p.l + w * t / total, y = (mhz) => p.t + hgt * (0.5 - mhz / LAB_RATE);
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(lab.image, p.l, p.t, w, hgt);
  ctx.textAlign = "right";
  for (const mhz of [-30, -15, 0, 15, 30]) ctx.fillText(mhz > 0 ? `+${mhz}` : mhz, p.l - 5, y(mhz));
  ctx.textAlign = "center";
  const step = niceStep(total, Math.max(2, w / 90));
  for (let t = 0; t <= total + 1e-9; t += step) ctx.fillText(+t.toFixed(3), Math.min(x(t), width - 14), height - 8);
  let labelled = -99;
  ctx.textAlign = "left";
  for (const s of lab.play.segments) {
    if (s.t > 0) { ctx.fillStyle = "#ffffff66"; ctx.fillRect(x(s.t), p.t, 1, hgt); }
    if (x(s.t) - labelled > 56) { labelled = x(s.t); ctx.fillStyle = css("--text"); ctx.fillText(s.centre_mhz, labelled + 2, 8); }
  }
  for (const k of lab.play.packets) {
    if (k.t > lab.cursor) break;
    const half = k.phy === "dji" ? 5 : 9, top = y(k.mhz - k.centre_mhz + half);
    ctx.strokeStyle = LAB_PHY_COLORS[k.phy];
    ctx.setLineDash(k.decoded ? [] : [2, 2]);
    ctx.strokeRect(Math.round(x(k.t)) - 1.5, top, 4, y(k.mhz - k.centre_mhz - half) - top);
  }
  ctx.setLineDash([]);
  if (lab.cursor < total) {
    ctx.fillStyle = "#070a0f99";
    ctx.fillRect(x(lab.cursor), p.t, x(total) - x(lab.cursor), hgt);
  }
  ctx.fillStyle = css("--accent");
  ctx.fillRect(x(lab.cursor) - 1, p.t, 2, hgt);
}

const PLAY_PACKET_HEADERS = [["時間 s", "num"], "訊號", ["頻率 MHz", "num"], "結果", "目標", ["強度 dBFS", "num"], ["SNR dB", "num"], "內容"];
const PLAY_GROUP_HEADERS = ["訊號", "頻道", ["解出", "num"], ["每秒", "num"], ["強度 dBFS", "num"], ["扣除增益 dB", "num"],
  ["封包削波 %", "num"], ["SNR dB", "num"]];
/** 中位數，括號內是 10–90% 的範圍。 */
const spread = (mid, low, high) => fx(mid, 1) + (low == null ? "" : ` (${fx(low, 1)} … ${fx(high, 1)})`);

/** 無人機（DJI 與 RID）解出的封包，且量過強度；較早的結果沒有強度。 */
const strengthPackets = (play) => (play?.packets || []).filter((k) => k.decoded && k.target && k.level_dbfs != null);
const median = (values) => { const v = [...values].sort((a, b) => a - b), n = v.length; return n ? (v[(n - 1) >> 1] + v[n >> 1]) / 2 : null; };

/** 每個無人機封包一點：橫軸時間、縱軸強度或 SNR。 */
function drawStrength() {
  const canvas = $("#lab-strength"), { ctx, width, height } = prepare(canvas), p = { l: 46, r: 12, t: 12, b: 24 };
  const w = width - p.l - p.r, hgt = height - p.t - p.b, field = $("#lab-strength-unit").value;
  const packets = strengthPackets(lab.play);
  canvas._marks = null;
  $("#lab-strength-csv").disabled = !packets.length;
  ctx.font = "11px system-ui, sans-serif";
  ctx.textBaseline = "middle";
  ctx.fillStyle = css("--muted");
  const names = new Map(lab.play?.groups.map((g) => [g.key, groupName(g)]) || []), keys = [...new Set(packets.map((k) => k.key))];
  $("#lab-strength-legend").replaceChildren(...keys.map((key, i) => el("span", {}, swatch(LAB_COLORS[i % 8], names.get(key) || key), " ")));
  if (!packets.length) {
    ctx.textAlign = "center";
    ctx.fillText(!lab.play ? "尚未回放" : lab.play.packets.some((k) => k.target) ? "這筆結果沒有強度資料，請重新回放一次" : "沒有解出無人機的封包", width / 2, height / 2);
    return;
  }
  const values = packets.map((k) => k[field]), low = Math.min(...values), high = Math.max(...values);
  const pad = Math.max(2, (high - low) * 0.15), lo = low - pad, hi = high + pad, total = lab.play.duration_s;
  const x = (t) => p.l + w * t / total, y = (v) => p.t + hgt * (hi - v) / (hi - lo);
  const step = niceStep(hi - lo, 4);
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
    ctx.strokeStyle = css("--grid"); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(p.l, y(v)); ctx.lineTo(width - p.r, y(v)); ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(+v.toFixed(2), p.l - 6, y(v));
  }
  ctx.textAlign = "center";
  const every = niceStep(total, Math.max(2, w / 90));
  for (let t = 0; t <= total + 1e-9; t += every) ctx.fillText(`${+t.toFixed(3)} s`, Math.min(x(t), width - 16), height - 9);
  for (const k of packets) {
    ctx.globalAlpha = k.t <= lab.cursor ? 0.85 : 0.2;
    ctx.fillStyle = LAB_COLORS[keys.indexOf(k.key) % 8];
    ctx.beginPath(); ctx.arc(x(k.t), y(k[field]), 3, 0, 7); ctx.fill();
  }
  ctx.globalAlpha = 1;
  ctx.fillStyle = css("--accent");
  ctx.fillRect(x(lab.cursor) - 1, p.t, 2, hgt);
  canvas._marks = packets.map((k) => ({ px: x(k.t), py: y(k[field]), k, name: names.get(k.key) || k.key }));
}

function strengthHover(event) {
  const near = (event.target._marks || []).map((m) => ({ ...m, d: Math.hypot(m.px - event.offsetX, m.py - event.offsetY) }))
    .reduce((a, b) => !a || b.d < a.d ? b : a, null);
  if (!near || near.d > 30) { tooltip(null); return; }
  const { k } = near;
  tooltip(event, [near.name, `${fx(k.t, 4)} s · ${LAB_PHY[k.phy]} · ${k.mhz} MHz`,
    `強度 ${fx(k.level_dbfs, 1)} dBFS（增益 ${k.gain_db} dB，扣除後 ${fx(k.level_dbfs - k.gain_db, 1)} dB）`,
    `峰值 ${fx(k.peak_dbfs, 1)} dBFS · 削波 ${fx(k.clip_pct, 2)}%`, `SNR ${fx(k.snr_db, 1)} dB`].join("\n"));
}

/** 每個無人機封包一列的強度紀錄；t_s 是錄製開始後的秒數。 */
function strengthCsv() {
  const play = lab.play, from = play.recording;
  const rows = [["recording", "distance_m", "drop_db", "mode", "t_s", "signal", "channel", "mhz", "target", "serial", "gain_db", "level_dbfs", "level_minus_gain_db",
    "peak_dbfs", "clip_pct", "snr_db"]];
  const serials = new Map(play.groups.map((g) => [g.key, g.names?.[0]]));
  for (const k of strengthPackets(play)) rows.push([from.name, from.distance_m, play.recipe.drop_db, play.recipe.mode, k.t, k.phy, k.channel, k.mhz, k.target,
    serials.get(k.key), k.gain_db, k.level_dbfs, k.level_dbfs - k.gain_db, k.peak_dbfs, k.clip_pct, k.snr_db].map((v) => typeof v === "number" ? +v.toFixed(7) : v));
  return csvText(rows);
}

function packetText(k) {
  const d = k.detail;
  if (k.phy === "dji") return [d.aircraft_id || (k.decoded ? "內容不是已知格式" : ""), k.decoded && !d.valid ? "CRC16 不符" : "", `同步 ${fx(d.score, 2)}`].filter(Boolean).join(" · ");
  const o = d.odid;
  return [d.kind, d.ssid != null ? `SSID ${d.ssid || "（隱藏）"}` : "", o?.serial, o?.lat_deg != null ? `${fx(o.lat_deg, 5)}, ${fx(o.lon_deg, 5)}` : ""].filter(Boolean).join(" · ");
}
const packetTarget = (k) => !k.decoded ? "" : k.phy === "dji" ? k.target.slice(4) || "無識別碼" : k.target ? k.target.slice(5) : k.detail.source || "";

function renderPlay() {
  const play = lab.play;
  drawPlay();
  drawStrength();
  $("#lab-cursor").max = play?.duration_s || 1;
  $("#lab-cursor").value = lab.cursor;
  $("#lab-cursor").disabled = $("#lab-toggle").disabled = !play;
  $("#lab-toggle").textContent = lab.playing ? "❚❚ 暫停" : "▶ 播放";
  const at = play?.segments.findLast((s) => s.t <= lab.cursor);
  $("#lab-time").textContent = play ? `${fx(lab.cursor, 3)} / ${fx(play.duration_s, 2)} s · ${at?.centre_mhz ?? "—"} MHz` : "";
  $("#lab-play-src").textContent = play ? `${play.recipe.drop_db ? `已加工 −${play.recipe.drop_db} dB（${play.recipe.mode === "add" ? "提高雜訊底" : "模擬距離"}）` : "原始訊號"} · libbladeRF ${play.library.version}` : "";
  const seen = play ? play.packets.filter((k) => k.t <= lab.cursor) : [];
  const count = (test) => seen.filter(test).length;
  const seconds = Math.max(lab.cursor, 1e-9);
  const dji = count((k) => k.phy === "dji"), djiOk = count((k) => k.phy === "dji" && k.decoded);
  const rid = count((k) => k.target.startsWith("odid:"));
  fillTiles($("#lab-tiles"), play ? [
    ["DJI 解出", djiOk, "個", { sub: `偵測到 ${dji} · ${fx(djiOk / seconds, 2)} 個/s` }],
    ["RID 解出", rid, "個", { sub: `${fx(rid / seconds, 2)} 個/s` }],
    ["RID 強度", fx(median(strengthPackets(play).filter((k) => k.phy !== "dji" && k.t <= lab.cursor).map((k) => k.level_dbfs)), 1), "dBFS", { sub: "中位數" }],
    ["一般 Wi-Fi 解出", count((k) => k.phy !== "dji" && !k.target), "個"],
    ["目標數", new Set(seen.filter((k) => k.decoded && k.target && k.target !== "dji:").map((k) => k.target)).size, "個"],
    ["回放削波", fx(play.clip_pct, 3), "%", { bad: play.clip_pct > 0.1 }],
  ] : [], "尚未回放");
  const rows = seen.slice(-LAB_LOG_ROWS).reverse().map((k) => {
    const cells = [fx(k.t, 4), `${LAB_PHY[k.phy]}${k.phy === "dji" ? "" : ` ch ${k.channel}`}`, k.mhz,
      k.decoded ? { v: "解出", cls: "good" } : { v: "解不開", cls: "bad" }, packetTarget(k),
      { v: fx(k.level_dbfs, 1), title: k.level_dbfs == null ? "" : `峰值 ${fx(k.peak_dbfs, 1)} dBFS · 削波 ${fx(k.clip_pct, 2)}%`, cls: k.clip_pct > 0.1 ? "bad" : "" },
      fx(k.snr_db, 1), { v: packetText(k), cls: "fold" }];
    cells.rowClass = "click";
    cells.onclick = () => { lab.playing = false; lab.cursor = k.t; renderPlay(); updatePreview(); };
    return cells;
  });
  fillTable($("#lab-packets"), PLAY_PACKET_HEADERS, rows, play ? "這個時間之前沒有封包" : "尚未回放");
  $("#lab-packets-note").textContent = play && play.packets_total > play.packets.length ? `封包太多，只列出前 ${play.packets.length} 個` : "";
  fillTable($("#lab-groups"), PLAY_GROUP_HEADERS, (play?.groups || []).map((g) => [groupName(g), g.phy === "dji" ? g.channels.length + " 個頻點" : g.channels.join("、"),
    g.count, fx(g.count / play.duration_s, 2), spread(g.level_dbfs, g.level_low, g.level_high), fx(g.input_db, 1),
    { v: fx(g.clip_pct, 2), cls: g.clip_pct > 0.1 ? "bad" : "" }, spread(g.snr_db, g.snr_low, g.snr_high)]), play ? "沒有解出任何封包" : "尚未回放");
  fillTable($("#lab-phys"), ["訊號", ["偵測", "num"], ["解出", "num"], ["解出比例", "num"], "說明"], Object.entries(play?.phys || {}).map(([phy, c]) => {
    const real = c.detected - c.noise - c.short;
    return [LAB_PHY[phy], real, c.decoded, real ? `${fx(c.decoded / real * 100, 1)}%` : "—",
      [c.noise ? `另有誤觸發 ${c.noise}` : "", c.short ? `另有太短的 ${c.short}` : "", c.odid ? `含 RID ${c.odid}` : "",
        c.rid_missed ? `另有 ${c.rid_missed} 個 RID 因取樣相位沒解出` : ""].filter(Boolean).join("、")];
  }), "尚未回放");
}

/** 播放：依速度推進時間，到底就停。 */
function playFrame(now) {
  if (!lab.playing || state.page !== "lab" || lab.view !== "replay" || !lab.play) { lab.playing = false; return; }
  lab.cursor = Math.min(lab.play.duration_s, lab.cursor + (now - lab.last) / 1000 * lab.speed);
  lab.last = now;
  if (lab.cursor >= lab.play.duration_s) lab.playing = false;
  renderPlay();
  if (lab.playing) requestAnimationFrame(playFrame); else updatePreview();
}
function togglePlay() {
  lab.playing = !lab.playing;
  if (lab.playing) {
    if (lab.cursor >= lab.play.duration_s) lab.cursor = 0;
    lab.last = performance.now();
    requestAnimationFrame(playFrame);
  } else updatePreview();
  renderPlay();
}

/** 游標位置前後一小段的時頻圖：原始與加工後並列。 */
let previewTimer = null;
function updatePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(guard(async () => {
    const chosen = recording();
    if (!chosen || state.page !== "lab" || lab.view !== "replay") return;
    const f = state.labForm, span = Number($("#lab-span").value);
    const t = Math.max(0, Math.min(lab.cursor, chosen.duration_s) - span / 4000);
    const base = { id: chosen.id, t, ms: span };
    const key = JSON.stringify([base, labRecipe(f)]);
    if (key === lab.previewKey) return;
    lab.previewKey = key;
    const get = (extra) => api(`/api/lab/preview?${new URLSearchParams({ ...base, ...extra })}`);
    const [before, after] = await Promise.all([get({ drop_db: 0 }), f.drop_db ? get({ drop_db: f.drop_db, mode: f.mode, seed: f.seed, ...(f.background ? { background: f.background } : {}) }) : null]);
    if (key !== lab.previewKey) return;
    lab.preview = { before, after };
    renderPreview();
  }), 200);
}

function renderPreview() {
  const [range, colors] = lab.preview.before ? autoColors(decode(lab.preview.before.image)) : ["", null];   // 兩張用同一組色階才能比較
  $("#lab-preview-range").textContent = range;
  for (const name of ["before", "after"]) {
    const data = lab.preview[name], box = $(`#lab-${name}`);
    box.hidden = !data;
    if (!data) continue;
    paintImage(box.querySelector("canvas"), data.rows, data.cols, decode(data.image), colors);
    box.querySelector(".hint").textContent = `${data.centre_mhz} MHz ± 38.4 · ${fx(data.time_s * 1e3, 1)} ms 起 ${fx(data.span_s * 1e3, 1)} ms · 強度 ${fx(data.rms_dbfs, 1)} dBFS · 峰值 ${fx(data.peak_dbfs, 1)} dBFS`;
  }
}

// ── 結果比較 ────────────────────────────────────────────
const groupKind = (g) => g.phy === "dji" || g.target ? "target" : "wifi";
const AXES = { snr: "SNR (dB)", drop: "SNR 降低 (dB)", distance: "等效距離 (m)" };

/** 這個測試點的訊號強度：模擬距離時跟著衰減，只加雜訊時不變。 */
const levelAt = (result, g, drop) => g.level_dbfs == null ? null : g.level_dbfs - (result.recipe.mode === "distance" ? drop : 0);

/** 勾選的測試 × 訊號，一組一條線；顏色跟著線走，篩選時不變。 */
function resultLines() {
  const out = [];
  for (const id of lab.checked) {
    const result = lab.cache.get(id);
    if (!result?.levels) continue;
    for (const g of result.groups) {
      const key = `${id}|${g.key}`;
      if (!lab.colors.has(key)) lab.colors.set(key, lab.colors.size);
      if (!lab.kinds.has(groupKind(g))) continue;
      const far = result.recipe.mode === "distance" && result.recording.distance_m;
      const points = result.levels.map((level) => {
        const row = level.groups.find((r) => r.key === g.key);
        const x = lab.axis === "drop" ? level.drop_db : lab.axis === "snr" ? row.snr_db : far ? far * farther(level.drop_db) : null;
        return { ...row, x, drop: level.drop_db, level: levelAt(result, g, level.drop_db), distance: far ? far * farther(level.drop_db) : null, clip: level.clip_pct };
      });
      out.push({ key, result, group: g, name: groupName(g), points });
    }
  }
  const free = LAB_COLORS.map((_, i) => i);   // 先照固定次序給色，重複的往後換
  for (const line of out) { const want = lab.colors.get(line.key) % 8, i = free.includes(want) ? want : free[0]; free.splice(free.indexOf(i), 1); line.color = LAB_COLORS[i]; }
  return out;
}

/** 解碼率降到 target 時的 SNR（相鄰兩點內插）；一直沒掉到時是 null。 */
function threshold(points, target) {
  const line = points.filter((p) => p.snr_db != null).sort((a, b) => b.snr_db - a.snr_db);
  for (let i = 0; i < line.length; i++) {
    if (line[i].rate >= target) continue;
    if (!i) return line[0].snr_db;
    const a = line[i - 1], b = line[i];
    return a.snr_db + (b.snr_db - a.snr_db) * (a.rate - target) / (a.rate - b.rate);
  }
  return null;
}

function drawRates(lines) {
  const canvas = $("#lab-chart"), { ctx, width, height } = prepare(canvas), p = { l: 46, r: 16, t: 12, b: 36 };
  const w = width - p.l - p.r, hgt = height - p.t - p.b;
  canvas._lines = null;
  ctx.font = "11px system-ui, sans-serif";
  ctx.textBaseline = "middle";
  const shown = lines.filter((l) => l.color).map((l) => ({ ...l, points: l.points.filter((q) => q.x != null).sort((a, b) => a.x - b.x) })).filter((l) => l.points.length);
  if (!shown.length) {
    ctx.fillStyle = css("--muted");
    ctx.textAlign = "center";
    ctx.fillText(!lines.length ? "勾選左邊或上方的 SNR 測試結果" : lab.axis === "distance" ? "等效距離需要錄製檔填了距離，且加工方式是「模擬距離變遠」" : "尚無資料", width / 2, height / 2);
    return;
  }
  const xs = shown.flatMap((l) => l.points.map((q) => q.x)), log = lab.axis === "distance";
  const scale = (v) => log ? Math.log10(Math.max(v, 0.01)) : v;
  let lo = scale(Math.min(...xs)), hi = scale(Math.max(...xs));
  const margin = (hi - lo || 2) * 0.03;
  lo -= margin; hi += margin;
  const x = (v) => p.l + w * (scale(v) - lo) / (hi - lo), y = (v) => p.t + hgt * (1 - v);
  ctx.lineWidth = 1;
  for (const v of [0, 0.25, 0.5, 0.75, 1]) {
    ctx.strokeStyle = css("--grid");
    ctx.beginPath(); ctx.moveTo(p.l, y(v)); ctx.lineTo(width - p.r, y(v)); ctx.stroke();
    ctx.fillStyle = css("--muted"); ctx.textAlign = "right";
    ctx.fillText(`${v * 100}%`, p.l - 6, y(v));
  }
  ctx.textAlign = "center";
  const step = log ? 0 : niceStep(hi - lo, Math.max(3, w / 80));
  const ticks = log ? [1, 2, 5].flatMap((m) => [0.1, 1, 10, 100, 1000, 10000, 1e5].map((d) => m * d)).filter((v) => scale(v) >= lo && scale(v) <= hi)
    : Array.from({ length: Math.floor(hi / step) - Math.ceil(lo / step) + 1 }, (_, i) => (Math.ceil(lo / step) + i) * step);
  for (const v of ticks) ctx.fillText(+v.toFixed(2), x(v), height - p.b + 12);
  ctx.fillText(AXES[lab.axis], p.l + w / 2, height - 7);
  for (const line of shown) {
    ctx.strokeStyle = ctx.fillStyle = line.color;
    ctx.globalAlpha = 0.5; ctx.lineWidth = 1;
    for (const q of line.points) { ctx.beginPath(); ctx.moveTo(x(q.x), y(q.low)); ctx.lineTo(x(q.x), y(q.high)); ctx.stroke(); }
    ctx.globalAlpha = 1; ctx.lineWidth = 2;
    ctx.beginPath(); line.points.forEach((q, i) => i ? ctx.lineTo(x(q.x), y(q.rate)) : ctx.moveTo(x(q.x), y(q.rate))); ctx.stroke();
    for (const q of line.points) {
      ctx.beginPath(); ctx.arc(x(q.x), y(q.rate), 4, 0, 7); ctx.fill();
      ctx.strokeStyle = css("--panel"); ctx.lineWidth = 1.5; ctx.stroke(); ctx.strokeStyle = line.color;
    }
  }
  canvas._lines = shown.flatMap((l) => l.points.map((q) => ({ px: x(q.x), py: y(q.rate), q, line: l })));
}

function rateHover(event) {
  const marks = event.target._lines;
  if (!marks) { tooltip(null); return; }
  const near = marks.map((m) => ({ ...m, d: Math.hypot(m.px - event.offsetX, m.py - event.offsetY) })).sort((a, b) => a.d - b.d)[0];
  if (!near || near.d > 40) { tooltip(null); return; }
  const { q, line } = near;
  tooltip(event, [`${line.result.name}`, line.name, `SNR ${fx(q.snr_db, 1)} dB（降低 ${q.drop} dB）${q.distance ? ` · 約 ${fx(q.distance, 0)} m` : ""}`,
    `解出 ${q.decoded}/${q.total} = ${fx(q.rate * 100, 1)}%`, `95% 信賴區間 ${fx(q.low * 100, 0)}–${fx(q.high * 100, 0)}%`, `偵測到 ${fx(q.detect_rate * 100, 1)}%`].join("\n"));
}

const RESULT_HEADERS = ["", "名稱", "種類", "執行時間", "錄製檔", ["距離 m", "num"], "加工", "解出的封包", "libbladeRF", ""];
const COMPARE_HEADERS = ["結果", "訊號", ["距離 m", "num"], ["原始解出", "num"], ["每秒", "num"], ["原始 SNR", "num"], ["90% SNR", "num"], ["50% SNR", "num"], ["90% 等效距離 m", "num"]];
const LEVEL_HEADERS = ["結果", "訊號", ["SNR 降低", "num"], ["SNR dB", "num"], ["強度 dBFS", "num"], ["偵測", "num"], ["解出", "num"], ["總數", "num"], ["解碼率", "num"], ["95% 區間", "num"], ["削波 %", "num"]];

function resultRow(r) {
  const box = el("input", { type: "checkbox", checked: lab.checked.has(r.id), ariaLabel: `比較 ${r.name}` });
  box.onchange = guard(async () => {
    if (box.checked) lab.checked.add(r.id); else lab.checked.delete(r.id);
    await loadChecked();
    renderCompareLab();
  });
  const rename = el("button", { className: "btn sm", textContent: "改名" });
  rename.onclick = guard(async () => {
    const name = prompt("結果名稱", r.name);
    if (!name) return;
    await api("/api/lab/result/rename", { id: r.id, name });
    lab.cache.delete(r.id);
    await refreshLab();
  });
  const counts = Object.entries(r.phys).map(([phy, c]) => `${LAB_PHY[phy]} ${c.decoded}`).join(" · ");
  const how = r.kind === "test" ? `${r.recipe.mode === "add" ? "提高雜訊底" : "模擬距離"} · ${r.levels} 點` : r.recipe.drop_db ? `−${r.recipe.drop_db} dB` : "原始";
  return [box, r.name, JOB_NAMES[r.kind], stamp(r.created), r.recording.name, r.recording.distance_m, how + shiftNote(r.decode), counts || "—", r.library.version, rename];
}

const swatch = (color, text) => el("span", {}, el("i", { className: "swatch", style: `background:${color || "transparent"}` }), text);

function compareRows(lines) {
  const plays = [...lab.checked].map((id) => lab.cache.get(id)).filter((r) => r && !r.levels).flatMap((result) =>
    result.groups.filter((g) => lab.kinds.has(groupKind(g))).map((group) => ({ result, group, name: groupName(group), points: null })));
  return [...lines, ...plays].map((line) => {
    const { result: r, group: g, points } = line;
    const limit = (target) => {
      if (!points) return null;
      const v = threshold(points, target);
      if (v != null) return fx(v, 1);
      const lowest = Math.min(...points.map((p) => p.snr_db).filter((s) => s != null));
      return isFinite(lowest) ? { v: `< ${fx(lowest, 1)}`, title: "測到最低的 SNR 仍高於這個解碼率" } : null;
    };
    const at90 = points && threshold(points, 0.9), far = r.recipe.mode === "distance" && r.recording.distance_m;
    return [swatch(line.color, r.name), line.name, r.recording.distance_m, g.count, fx(g.count / r.duration_s, 2), fx(g.snr_db, 1), limit(0.9), limit(0.5),
      at90 != null && far ? fx(far * farther(g.snr_db - at90), 0) : null];
  });
}

function renderCompareLab() {
  fillTable($("#lab-results"), RESULT_HEADERS, lab.results.map(resultRow), "尚無結果；回放或測試完成後會自動存在這裡");
  const lines = resultLines();
  drawRates(lines);
  $("#lab-chart-note").textContent = lines.length > LAB_COLORS.length ? `一次最多畫 ${LAB_COLORS.length} 條線，其餘只列在表格` : "";
  fillTable($("#lab-compare"), COMPARE_HEADERS, compareRows(lines), "勾選上方的結果");
  fillTable($("#lab-levels"), LEVEL_HEADERS, lines.flatMap((l) => l.points.map((p) => [swatch(l.color, l.result.name), l.name, p.drop, fx(p.snr_db, 1), fx(p.level, 1), p.detected, p.decoded, p.total,
    `${fx(p.rate * 100, 1)}%`, `${fx(p.low * 100, 0)}–${fx(p.high * 100, 0)}%`, fx(p.clip, 3)])), "勾選 SNR 測試的結果");
  $("#lab-csv").disabled = $("#lab-json").disabled = $("#lab-remove").disabled = !lab.checked.size;
}

/** 勾選的結果匯出成 CSV：每個訊號、每個測試點一列。 */
function labCsv() {
  const rows = [["result", "recording", "distance_m", "mode", "library", "wifi_shift", "ofdm_shift", "signal", "target", "drop_db", "snr_db", "level_dbfs", "detected", "decoded", "valid", "total", "rate", "ci_low", "ci_high"]];
  for (const id of lab.checked) {
    const r = lab.cache.get(id);
    const about = [r.name, r.recording.name, r.recording.distance_m, r.recipe.mode, r.library.version, wifiShiftOf(r.decode), ofdmShiftOf(r.decode)];
    for (const g of r.groups) {
      if (!r.levels) { rows.push([...about, g.phy, g.target, r.recipe.drop_db, g.snr_db, g.level_dbfs, "", g.count, "", "", "", "", ""]); continue; }
      for (const level of r.levels) {
        const p = level.groups.find((q) => q.key === g.key);
        rows.push([...about, g.phy, g.target, level.drop_db, p.snr_db, levelAt(r, g, level.drop_db), p.detected, p.decoded, p.valid, p.total, p.rate, p.low, p.high]);
      }
    }
  }
  return csvText(rows);
}

function csvText(rows) {
  const cell = (v) => {
    let text = v == null ? "" : String(v);
    if (typeof v === "string" && /^[=+\-@\t\r]/.test(text)) text = `'${text}`;   // 空中收到的內容不能被試算表當成公式
    return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
  };
  return "\ufeff" + rows.map((row) => row.map(cell).join(",")).join("\r\n");
}

// ── 整頁 ────────────────────────────────────────────────
function renderLab() {
  $("#page-lab").dataset.view = lab.view;
  $$("#lab-view button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.view === lab.view));
  fillTable($("#lab-recordings"), REC_HEADERS, lab.recordings.map(recordingRow), "尚無錄製檔，請先到「錄製」分頁錄製");
  $("#lab-disk").textContent = lab.disk ? `已用 ${fx(lab.disk.used_bytes / 1e9, 1)} GB · 磁碟剩 ${fx(lab.disk.free_bytes / 1e9, 0)} GB` : "";
  renderLiveDots();
  renderLabForms();
  renderLabJob();
  if (lab.view === "record") { renderRecordForm(); renderRecordStatus(); }
  else if (lab.view === "replay") { renderPlay(); renderPreview(); }
  else renderCompareLab();
}

function setLabView(view) {
  lab.view = view;
  writeStorage("labView", { name: view });
}

async function openLab() {
  await refreshLab();
  if (lab.running) pollLab();
  updatePreview();
  if (!lab.decoders) {   // 第一次要逐一試載，較慢
    lab.decoders = (await api("/api/lab/decoders")).decoders;
    renderLabForms();
  }
}

function bindLab() {
  const saved = readStorage("labView").name;
  if (LAB_VIEWS.includes(saved)) lab.view = saved;
  $("#rec-start").onclick = guard(async () => { const { chain, label } = recordChain(); await start(chain, "record", label); });
  $("#rec-open").onclick = () => { setLabView("replay"); selectRecording(state.status.recorded); };
  $$("#lab-view button").forEach((b) => { b.onclick = () => { setLabView(b.dataset.view); renderLab(); updatePreview(); }; });
  $("#lab-play").onclick = guard(() => startLab("play", { decode: labDecode(state.labForm), library: state.labForm.library, recipe: labRecipe(state.labForm) }));
  $("#lab-export").onclick = guard(() => startLab("export", { recipe: labRecipe(state.labForm) }));
  $("#lab-start").onclick = guard(async () => {
    const f = state.labForm;
    await startLab("test", { decode: labDecode(f), library: f.library, recipe: labRecipe(f), repeats: f.repeats, scope: f.scope, name: f.name,
      levels: { by: f.by, reference: f.reference, values: labLevels(f) } });
  });
  $("#lab-stop").onclick = guard(async () => { await api("/api/lab/stop", {}); });
  $("#lab-save").onclick = guard(async () => { await api("/api/lab/recording/update", { id: lab.selected, ...lab.meta }); await refreshLab(); toast("已儲存", "ok"); });
  $("#lab-toggle").onclick = togglePlay;
  $("#lab-speed").onchange = (e) => { lab.speed = Number(e.target.value); };
  $("#lab-span").onchange = updatePreview;
  $("#lab-cursor").oninput = (e) => { lab.playing = false; lab.cursor = Number(e.target.value); renderPlay(); updatePreview(); };
  $("#lab-waterfall").onclick = (e) => {
    if (!lab.play) return;
    const w = e.target.clientWidth - PLAY_PAD.l - PLAY_PAD.r;
    lab.cursor = Math.min(1, Math.max(0, (e.offsetX - PLAY_PAD.l) / w)) * lab.play.duration_s;
    renderPlay();
    updatePreview();
  };
  $("#lab-strength-unit").onchange = drawStrength;
  $("#lab-strength").onpointermove = strengthHover;
  $("#lab-strength").onpointerleave = () => tooltip(null);
  $("#lab-strength-csv").onclick = () => downloadBlob("bladerf_strength.csv", strengthCsv(), "text/csv");
  $("#lab-axis").onchange = (e) => { lab.axis = e.target.value; renderCompareLab(); };
  for (const box of $$("[data-lab-kind]")) box.onchange = () => { if (box.checked) lab.kinds.add(box.dataset.labKind); else lab.kinds.delete(box.dataset.labKind); renderCompareLab(); };
  $("#lab-chart").onpointermove = rateHover;
  $("#lab-chart").onpointerleave = () => tooltip(null);
  $("#lab-csv").onclick = () => downloadBlob("bladerf_snr.csv", labCsv(), "text/csv");
  $("#lab-json").onclick = () => download("bladerf_snr.json", [...lab.checked].map((id) => lab.cache.get(id)));
  $("#lab-remove").onclick = guard(async () => {
    if (!confirm(`刪除 ${lab.checked.size} 筆結果？`)) return;
    await api("/api/lab/result/delete", { ids: [...lab.checked] });
    lab.checked.clear();
    await refreshLab();
  });
}
