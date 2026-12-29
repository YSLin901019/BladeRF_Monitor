"use strict";
// IQ 錄製頁：任意頻率與取樣率的 IQ 存檔（先估大小、看硬碟夠不夠），以及錄製檔的回放。
// 錄製檔和解碼實驗室共用；解碼與疊加雜訊在那裡做，這裡只看訊號。共用工具在 app.js 與 lab.js，這個檔只定義函式與常數，先載入。

const IQREC_MAX_S = 3600;              // 和 recording.py 的 MAX_IQ_DURATION_S 相同
const iqrec = {
  recordings: [], disk: null, diskAt: 0, selected: null, meta: null, path: "", edit: null,
  view: null, image: null, zoom: null, cursor: 0, playing: false, speed: 1, loop: false, last: 0,
  frame: null, loading: false, wanted: null, drag: null, token: 0,
};

// ── 設定 ────────────────────────────────────────────────
const iqrecDefaults = () => ({ name: "", model: "", tune: "iwave", centre_mhz: 2440, sample_rate_msps: 76.8, bandwidth_mhz: 56, gain_db: 40,
  channel: 0, duration_s: 10, distance_m: null, note: "" });
const MODEL_FIELD = { key: "model", label: "機種", kind: "text", help: "iqrec_model", placeholder: "例如 DJI Mini 4 Pro" };
const IQREC_MODE = { key: "tune", label: "接收方式", kind: "select", help: "iqrec_tune", rerender: true, cls: "full",
  options: () => [["iwave", "iWaveRx（76.8 或 61.44 MS/s）", whyNot("record") ? "目前不支援" : ""], ["normal", "一般（可調低取樣率）"]],
  set: (f, tune) => { f.sample_rate_msps = tune === "iwave" ? 76.8 : Math.min(f.sample_rate_msps, 61.44); f.tune = tune; } };
const IQREC_SPECS = [
  { key: "name", label: "錄製名稱", kind: "text", help: "rec_name", placeholder: "空白時用頻率與時間", cls: "full" },
  { ...MODEL_FIELD, cls: "full" },
  IQREC_MODE,
  { key: "centre_mhz", label: "中心頻率 (MHz)", help: "iqrec_centre" },
  { key: "sample_rate_msps", label: "取樣率 (MS/s)", kind: "select", options: () => iqRateOptions(), help: "iqrec_rate", show: (f) => f.tune === "iwave" },
  { key: "sample_rate_msps", label: "取樣率 (MS/s)", help: "iqrec_rate", show: (f) => f.tune !== "iwave" },
  { key: "bandwidth_mhz", label: "頻寬 (MHz)" },
  { key: "gain_db", label: "增益 (dB)" },
  { key: "channel", label: "天線", kind: "select", options: CHANNEL_NAMES(), help: "rec_antenna" },
  { key: "duration_s", label: "錄製時間 (s)", help: "iqrec_duration" },
  DISTANCE_FIELD,
  { key: "note", label: "備註", kind: "text", help: "rec_note", placeholder: "姿態、環境、天線…", cls: "full" },
];
const IQREC_META_SPECS = [
  { key: "name", label: "名稱", kind: "text", help: "rec_name", cls: "full" }, MODEL_FIELD, DISTANCE_FIELD,
  { key: "note", label: "備註", kind: "text", help: "rec_note", cls: "full" }];

const fileSize = (bytes) => bytes >= 1e12 ? `${fx(bytes / 1e12, 2)} TB` : bytes >= 1e9 ? `${fx(bytes / 1e9, 2)} GB` : `${fx(bytes / 1e6, 1)} MB`;
const iqrecBytesPerS = (f) => f.sample_rate_msps * 1e6 * 4;   // 一支天線，I、Q 各 16 位元
const iqrecBytes = (f) => Math.floor(f.duration_s * f.sample_rate_msps * 1e6) * 4;
/** 扣掉保留空間後還能錄幾秒。 */
const iqrecRoom = (f, disk) => Math.max(0, disk.free_bytes - disk.reserve_bytes) / iqrecBytesPerS(f);

/** 表單的問題；沒有時是空字串。伺服器會再檢查一次。 */
function iqrecProblem(f, disk = iqrec.disk) {
  if (!(f.duration_s >= 0.1 && f.duration_s <= IQREC_MAX_S)) return `錄製時間需為 0.1 到 ${IQREC_MAX_S} 秒`;
  if (!(f.centre_mhz >= 70 && f.centre_mhz <= 6000)) return "中心頻率需為 70 到 6000 MHz";
  if (f.tune !== "iwave" && !(f.sample_rate_msps >= 0.521 && f.sample_rate_msps <= 61.44)) return "取樣率需為 0.521 到 61.44 MS/s";
  if (disk && iqrecBytes(f) + disk.reserve_bytes > disk.free_bytes) return `空間不足：最多只能錄 ${duration(iqrecRoom(f, disk))}`;
  return "";
}

function iqrecCalc(f, disk = iqrec.disk) {
  const half = Math.min(f.sample_rate_msps, f.bandwidth_mhz) / 2, problem = iqrecProblem(f, disk);
  return [`預估大小 ${fileSize(iqrecBytes(f))}（每秒 ${fileSize(iqrecBytesPerS(f))}）`,
    `涵蓋 ${fx(f.centre_mhz - half, 1)}–${fx(f.centre_mhz + half, 1)} MHz`,
    disk ? `錄完剩 ${fileSize(Math.max(0, disk.free_bytes - iqrecBytes(f)))} · 這個設定最多 ${duration(Math.min(IQREC_MAX_S, iqrecRoom(f, disk)))}` : "",
    problem && `▲ ${problem}`].filter(Boolean).join("\n");
}

function iqrecChain(f) {
  const problem = iqrecProblem(f);
  if (problem) throw new Error(problem);
  return {
    chain: { loops: 1, continue_on_error: false, steps: [{ type: "record", enabled: true, tune: f.tune, sample_rate_msps: f.sample_rate_msps,
      entries: [{ band: "custom", centre_mhz: f.centre_mhz, gain_db: f.gain_db }], duration_s: f.duration_s, channel: f.channel,
      bandwidth_mhz: f.bandwidth_mhz, name: f.name, model: f.model, note: f.note, distance_m: f.distance_m }] },
    label: `${f.name || f.model || "IQ"} · ${f.centre_mhz} MHz · ${f.duration_s} s`,
  };
}

function renderIqrecForm() {
  const f = state.iqrecForm, busy = state.running;
  renderFields($("#iqrec-form"), IQREC_SPECS, f, (spec) => {
    writeStorage("iqrecForm", f);
    if (spec.rerender) renderIqrecForm(); else renderIqrecCalc();
  }, busy);
  renderIqrecCalc();
}

function renderIqrecCalc() {
  const f = state.iqrecForm, unsupported = f.tune === "iwave" && !canRun("record");
  $("#iqrec-calc").textContent = iqrecCalc(f) + (unsupported ? `\n▲ ${whyNot("record")}，請改用「一般」` : "");
  $("#iqrec-start").disabled = state.running || !state.serial || Boolean(lentTo()) || lab.running || unsupported || Boolean(iqrecProblem(f));
  renderDisk();
}

/** 硬碟：其他檔案、錄製檔、這次預估與可用空間。 */
function renderDisk() {
  const d = iqrec.disk;
  if (!d) return;
  const next = state.running ? 0 : Math.min(iqrecBytes(state.iqrecForm) || 0, d.free_bytes), used = d.total_bytes - d.free_bytes;
  const parts = [["其他已用", Math.max(0, used - d.used_bytes), "var(--muted)"], ["錄製檔", d.used_bytes, "var(--accent)"], ["這次預估", next, "var(--orange)"]];
  $("#iqrec-disk-free").textContent = `可用 ${fileSize(d.free_bytes)}`;
  $("#iqrec-disk-bar").replaceChildren(...parts.filter(([, bytes]) => bytes > 0)
    .map(([label, bytes, color]) => el("i", { title: `${label} ${fileSize(bytes)}`, style: `width:${bytes / d.total_bytes * 100}%;background:${color}` })));
  $("#iqrec-disk-key").replaceChildren(...parts.flatMap(([label, bytes, color]) => [swatch(color, `${label} ${fileSize(bytes)}`), " "]));
  fillKv("#iqrec-disk", [["硬碟總容量", fileSize(d.total_bytes)], ["保留空間", fileSize(d.reserve_bytes)], ["存放資料夾", d.folder]]);
}

/** 錄製中的進度與剛錄好的檔案；硬碟容量每 5 秒重讀一次。 */
function renderIqrecStatus() {
  const status = state.status, mine = status?.source === "iqrec", active = Boolean(status?.running && mine), record = status?.progress?.record;
  $("#iqrec-progress").hidden = !active;
  if (active) {
    $("#iqrec-progress i").style.width = `${record ? record.samples / record.total * 100 : 0}%`;
    $("#iqrec-note").textContent = record ? `${fx(record.samples / record.rate_hz, 1)} / ${fx(record.total / record.rate_hz, 1)} s · 已寫 ${fileSize(record.samples * 4)}` +
      (record.gaps ? ` · ▲ 掉樣本 ${record.gaps} 次` : "") : "準備中…";
  } else if (mine && status.recorded) {
    const done = iqrec.recordings.find((r) => r.id === status.recorded);
    $("#iqrec-note").textContent = done ? `已存成「${done.name}」（${fx(done.duration_s, 1)} s，${fileSize(done.bytes)}${done.gaps ? `，▲ 掉樣本 ${done.gaps} 次` : ""}）` : "";
  } else $("#iqrec-note").textContent = "";
  if (active && iqrec.playing) toggleIqrec();     // 不和錄製搶磁碟
  if (Date.now() - iqrec.diskAt > 5000) {
    iqrec.diskAt = Date.now();
    api("/api/iq/disk").then((disk) => { iqrec.disk = disk; renderIqrecCalc(); }).catch(() => {});
  }
}

// ── 錄製檔 ──────────────────────────────────────────────
const IQREC_HEADERS = ["名稱", "機種", "錄製時間", "中心頻率 MHz", ["取樣率 MS/s", "num"], ["長度 s", "num"], ["大小", "num"], ["強度 dBFS", "num"], ["削波 %", "num"], ""];

async function refreshIqrec(select = null) {
  const data = await api("/api/iq/list");
  Object.assign(iqrec, { recordings: data.recordings, disk: data.disk, diskAt: Date.now() });
  const id = [select, iqrec.selected, data.recordings[0]?.id].find((key) => data.recordings.some((r) => r.id === key)) ?? null;
  if (id !== iqrec.selected || !iqrec.view) await selectIqrec(id);
  else if (iqrec.meta && data.recordings.find((r) => r.id === id).name !== iqrec.meta.name) await loadIqrecMeta(id);   // 在解碼實驗室改過名稱
  if (state.page === "iqrec") renderIqrec();
}

function iqrecRow(r) {
  const remove = el("button", { className: "btn sm danger", textContent: "刪除" });
  remove.onclick = guard(async (event) => {
    event.stopPropagation();
    if (!confirm(`刪除錄製檔「${r.name}」（${fileSize(r.bytes)}）？無法復原。`)) return;
    await api("/api/iq/delete", { id: r.id });
    await refreshIqrec();
  });
  const clip = Math.max(...r.centres.map((c) => c.clip_pct));
  const cells = [{ v: r.name, title: r.note }, r.model || null, stamp(r.created), r.centres.map((c) => c.centre_mhz).join("、"), +(r.rate_hz / 1e6).toFixed(3),
    r.gaps ? { v: `${fx(r.duration_s, 1)} ▲`, title: `掉樣本 ${r.gaps} 次`, cls: "bad" } : fx(r.duration_s, 1), fileSize(r.bytes),
    r.centres.map((c) => fx(c.rms_dbfs, 1)).join(" / "),
    { v: fx(clip, 3), cls: clip > 0.1 ? "bad" : "" }, remove];
  cells.rowClass = "click" + (r.id === iqrec.selected ? " sel" : "");
  cells.onclick = guard(async () => { await selectIqrec(r.id); renderIqrec(); });
  return cells;
}

async function selectIqrec(id) {
  Object.assign(iqrec, { selected: id, meta: null, path: "", edit: null, view: null, image: null, zoom: null, cursor: 0, playing: false, frame: null });
  if (!id) return;
  if (await loadIqrecMeta(id)) await loadIqrecView();
}

/** 讀說明與檔案位置；期間改選別筆時回傳 false。 */
async function loadIqrecMeta(id) {
  const { meta, path } = await api(`/api/iq/meta?id=${id}`);
  if (iqrec.selected !== id) return false;
  Object.assign(iqrec, { meta, path, edit: { name: meta.name, model: meta.model || "", distance_m: meta.distance_m, note: meta.note } });
  return true;
}

/** 錄製檔的 meta info；較早的錄製沒有的欄位顯示「—」。 */
function iqrecMetaRows(meta, path) {
  const d = meta.device || {}, first = meta.segments[0], unique = (key) => [...new Set(meta.segments.map((s) => s[key]))].join("、");
  const at = (t) => new Date(t * 1000).toLocaleString("zh-TW", { hour12: false });
  const kle = { 49: "xA4", 301: "xA9" }[d.fpga_size_kle];
  return [
    ["機種", meta.model], ["開始時間", at(first.t)], ["結束時間", at(meta.ended_at ? Date.parse(meta.ended_at) / 1000 : meta.created + meta.samples / meta.rate_hz)],
    ["長度", `${fx(meta.samples / meta.rate_hz, 3)} s（${meta.samples.toLocaleString()} 樣本）${meta.stopped ? "，提早停止" : ""}`],
    ["中心頻率", `${unique("centre_mhz")} MHz`], ["取樣率", `${+(meta.rate_hz / 1e6).toFixed(3)} MS/s`], ["頻寬", `${meta.bandwidth_mhz} MHz`],
    ["增益", `${unique("gain_db")} dB`], ["天線", `RX${meta.antenna + 1}`], ["接收方式", METHOD_NAMES[meta.tune || "iwave"]],
    ["前端放大模組", frontEndText(meta.front_end)],
    ["掉樣本", meta.gaps ? `▲ ${meta.gaps} 次，共 ${meta.lost_samples.toLocaleString()} 樣本` : "0", meta.gaps ? "bad" : ""],
    ["距離", meta.distance_m == null ? null : `${meta.distance_m} m`], ["備註", meta.note],
    ["bladeRF", [d.board === "bladerf2" ? "bladeRF 2.0 micro" : d.board, kle, d.serial].filter(Boolean).join(" · ")],
    ["FPGA / 韌體", [d.fpga, d.firmware].filter(Boolean).join(" / ")], ["libbladeRF", d.libbladerf],
    ["RFIC 溫度", meta.rfic_temp_c == null ? null : `${fx(meta.rfic_temp_c, 1)} °C`],
    ["格式", "int16 交錯的 I、Q，滿刻度 2048"], ["檔案", path],
  ];
}

// ── 回放 ────────────────────────────────────────────────
/** 載入目前時間範圍的瀑布圖；快速切換時只用最後一次的。 */
async function loadIqrecView() {
  const token = ++iqrec.token, query = new URLSearchParams({ id: iqrec.selected });
  if (iqrec.zoom) { query.set("from", iqrec.zoom[0]); query.set("to", iqrec.zoom[1]); }
  const view = await api(`/api/iq/overview?${query}`);
  if (token !== iqrec.token) return;
  iqrec.view = view;
  iqrec.cursor = Math.min(Math.max(iqrec.cursor, view.from_s), view.to_s);
  buildIqrecImage();
  if (state.page === "iqrec") { renderPlayback(); requestIqrecFrame(); }
}

function buildIqrecImage() {
  const { image, rows, cols } = iqrec.view, codes = decode(image), canvas = el("canvas", { width: rows, height: cols });
  const ctx = canvas.getContext("2d"), pixels = ctx.createImageData(rows, cols), [range, colors] = autoColors(codes);
  for (let x = 0; x < rows; x++) for (let k = 0; k < cols; k++) pixels.data.set([...colors[codes[x * cols + k]], 255], ((cols - 1 - k) * rows + x) * 4);
  ctx.putImageData(pixels, 0, 0);
  iqrec.image = canvas;
  iqrec.colors = colors;       // 游標的時頻圖用同一組色階才能對照
  $("#iqrec-range").textContent = range;
}

const IQREC_PAD = { l: 46, r: 8, t: 18, b: 20 };
/** 上面是瀑布圖（橫軸時間），下面是每格的平均強度。 */
function drawIqrecView() {
  const { ctx, width, height } = prepare($("#iqrec-waterfall")), p = IQREC_PAD, view = iqrec.view;
  const levels = 60, w = width - p.l - p.r, hgt = height - p.t - p.b - levels;
  ctx.font = "10.5px ui-monospace, monospace";
  ctx.textBaseline = "middle";
  ctx.fillStyle = css("--muted");
  if (!view) {
    ctx.textAlign = "center";
    ctx.fillText(iqrec.selected ? "讀取中…" : "尚無錄製檔，在左邊設定後按「開始錄製」", width / 2, height / 2);
    return;
  }
  const span = view.to_s - view.from_s, x = (t) => p.l + w * (t - view.from_s) / span, half = view.rate_hz / 2e6;
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(iqrec.image, p.l, p.t, w, hgt);
  ctx.textAlign = "right";
  const step = niceStep(half * 2, 5);
  for (let m = -Math.floor(half / step); m * step <= half; m++) ctx.fillText(`${m > 0 ? "+" : ""}${+(m * step).toFixed(3)}`, p.l - 5, p.t + hgt * (0.5 - m * step / half / 2));
  ctx.textAlign = "center";
  const every = niceStep(span, Math.max(2, w / 90));
  for (let t = Math.ceil(view.from_s / every) * every; t <= view.to_s + 1e-9; t += every) ctx.fillText(+t.toFixed(5), Math.min(Math.max(x(t), p.l + 10), width - 18), height - 8);
  let labelled = -99;
  ctx.textAlign = "left";
  for (const s of view.segments) {
    const at = Math.max(p.l, x(s.t));
    if (s.t > view.from_s) { ctx.fillStyle = "#ffffff66"; ctx.fillRect(at, p.t, 1, hgt); }
    if (at - labelled > 110) { labelled = at; ctx.fillStyle = css("--text"); ctx.fillText(`${s.centre_mhz} MHz`, at + 2, 8); }
  }
  const base = p.t + hgt + levels - 4, low = Math.min(...view.level_dbfs), high = Math.max(...view.level_dbfs, low + 6);
  const y = (v) => base - (levels - 22) * (v - low) / (high - low);
  ctx.strokeStyle = css("--accent"); ctx.lineWidth = 1.5;
  ctx.beginPath();
  view.level_dbfs.forEach((v, i) => ctx.lineTo(p.l + w * (i + 0.5) / view.rows, y(v)));
  ctx.stroke();
  ctx.fillStyle = css("--muted"); ctx.textAlign = "right";
  ctx.fillText(fx(high, 0), p.l - 5, y(high)); ctx.fillText(fx(low, 0), p.l - 5, y(low));
  if (iqrec.drag) {
    const [a, b] = iqrec.drag.map((t) => x(t));
    ctx.fillStyle = "#ffffff33"; ctx.fillRect(Math.min(a, b), p.t, Math.abs(b - a), hgt + levels);
  }
  ctx.fillStyle = css("--accent");
  ctx.fillRect(x(iqrec.cursor) - 1, p.t, 2, hgt + levels);
}

function renderPlayback() {
  const view = iqrec.view;
  drawIqrecView();
  const slider = $("#iqrec-cursor");
  slider.min = view?.from_s ?? 0; slider.max = view?.to_s ?? 1; slider.value = iqrec.cursor;
  slider.disabled = $("#iqrec-toggle").disabled = !view;
  $("#iqrec-toggle").textContent = iqrec.playing ? "❚❚ 暫停" : "▶ 播放";
  $("#iqrec-time").textContent = view ? `${fx(iqrec.cursor, 3)} / ${fx(view.duration_s, 2)} s` : "";
  $("#iqrec-zoom").disabled = !iqrec.zoom;
  $("#iqrec-coverage").textContent = view && view.coverage < 0.95 ? `抽樣顯示 ${fx(view.coverage * 100, view.coverage < 0.01 ? 2 : 0)}% 的樣本，短脈衝可能沒畫出來，拖曳放大可看細節` : "";
}

/** 讀游標位置的時頻圖。同時只有一個要求，期間游標再動就等這個回來後讀最新的位置。 */
function requestIqrecFrame() {
  if (!iqrec.view || state.page !== "iqrec") return;
  iqrec.wanted = [iqrec.selected, iqrec.cursor, Number($("#iqrec-span").value)];
  if (iqrec.loading) return;
  const [id, t, ms] = iqrec.wanted;
  iqrec.wanted = null;
  iqrec.loading = true;
  api(`/api/iq/frame?${new URLSearchParams({ id, t, ms })}`).then((frame) => {
    if (id === iqrec.selected) { iqrec.frame = frame; renderIqrecFrame(); }
  }, (error) => { iqrec.playing = false; toast(error.message); renderPlayback(); }).finally(() => {
    iqrec.loading = false;
    if (iqrec.wanted) requestIqrecFrame();
  });
}

function renderIqrecFrame() {
  const f = iqrec.frame, box = $("#iqrec-frame");
  box.hidden = !f;
  if (!f) return;
  paintImage($("#iqrec-frame-image"), f.rows, f.cols, decode(f.image), iqrec.colors);
  const { ctx, width, height } = prepare($("#iqrec-spectrum")), codes = decode(f.spectrum), { ymin, ymax } = settings;
  const y = (v) => (height - 16) * (ymax - v) / (ymax - ymin), rate = f.rate_hz / 1e6;
  ctx.font = "10.5px ui-monospace, monospace";
  ctx.fillStyle = css("--muted");
  ctx.textBaseline = "middle";
  const step = niceStep(ymax - ymin, 4);
  for (let v = Math.ceil(ymin / step) * step; v < ymax; v += step) {
    ctx.strokeStyle = css("--grid"); ctx.beginPath(); ctx.moveTo(0, y(v)); ctx.lineTo(width, y(v)); ctx.stroke();
    ctx.fillText(v, 2, y(v) - 7);
  }
  ctx.textAlign = "center";
  for (const share of [0.1, 0.3, 0.5, 0.7, 0.9]) ctx.fillText(fx(f.centre_mhz + (share - 0.5) * rate, 2), width * share, height - 7);
  ctx.strokeStyle = css("--accent"); ctx.lineWidth = 1.5;
  ctx.beginPath();
  codes.forEach((code, i) => ctx.lineTo((i + 0.5) / codes.length * width, Math.min(height - 16, Math.max(0, y(toDb(code))))));
  ctx.stroke();
  $("#iqrec-frame-note").textContent = `${f.centre_mhz} MHz ± ${fx(rate / 2, 2)} · ${fx(f.time_s, 4)} s 起 ${fx(f.span_s * 1e3, 2)} ms · 強度 ${fx(f.rms_dbfs, 1)} dBFS · ` +
    `峰值 ${fx(f.peak_dbfs, 1)} dBFS · 削波 ${fx(f.clip_pct, 2)}% · 收到時間 ${new Date(f.clock * 1000).toLocaleTimeString("zh-TW", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3 })}`;
}

/** 播放：在目前顯示的時間範圍內依速度推進，到底就停，或從頭重複。 */
function iqrecPlayFrame(now) {
  if (!iqrec.playing || state.page !== "iqrec" || !iqrec.view) { iqrec.playing = false; return; }
  const { from_s, to_s } = iqrec.view;
  iqrec.cursor += (now - iqrec.last) / 1000 * iqrec.speed;
  iqrec.last = now;
  if (iqrec.cursor >= to_s) {
    if (iqrec.loop) iqrec.cursor = from_s; else { iqrec.cursor = to_s; iqrec.playing = false; }
  }
  renderPlayback();
  requestIqrecFrame();
  if (iqrec.playing) requestAnimationFrame(iqrecPlayFrame);
}
function toggleIqrec() {
  iqrec.playing = !iqrec.playing && Boolean(iqrec.view);
  if (iqrec.playing) {
    if (iqrec.cursor >= iqrec.view.to_s) iqrec.cursor = iqrec.view.from_s;
    iqrec.last = performance.now();
    requestAnimationFrame(iqrecPlayFrame);
  }
  renderPlayback();
}

const iqrecTimeAt = (event) => {
  const w = $("#iqrec-waterfall").clientWidth - IQREC_PAD.l - IQREC_PAD.r, { from_s, to_s } = iqrec.view;
  return from_s + Math.min(1, Math.max(0, (event.offsetX - IQREC_PAD.l) / w)) * (to_s - from_s);
};
function moveIqrecCursor(t) { iqrec.playing = false; iqrec.cursor = t; renderPlayback(); requestIqrecFrame(); }

// ── 整頁 ────────────────────────────────────────────────
function renderIqrec() {
  renderIqrecForm();
  renderIqrecStatus();
  fillTable($("#iqrec-table"), IQREC_HEADERS, iqrec.recordings.map(iqrecRow), "尚無錄製檔");
  const chosen = iqrec.recordings.find((r) => r.id === iqrec.selected);
  $("#iqrec-title").textContent = chosen?.name || "";
  $("#iqrec-decode").hidden = !chosen?.decodable;
  $("#iqrec-tx").hidden = !chosen;
  $("#iqrec-meta-panel").hidden = !iqrec.meta;
  if (iqrec.meta) {
    fillKv("#iqrec-meta", iqrecMetaRows(iqrec.meta, iqrec.path));
    renderFields($("#iqrec-edit"), IQREC_META_SPECS, iqrec.edit, () => {}, false);
  }
  renderPlayback();
  renderIqrecFrame();
}

function bindIqrec() {
  $("#iqrec-start").onclick = guard(async () => { const { chain, label } = iqrecChain(state.iqrecForm); await start(chain, "iqrec", label); });
  $("#iqrec-toggle").onclick = toggleIqrec;
  $("#iqrec-speed").onchange = (e) => { iqrec.speed = Number(e.target.value); };
  $("#iqrec-loop").onchange = (e) => { iqrec.loop = e.target.checked; };
  $("#iqrec-span").onchange = requestIqrecFrame;
  $("#iqrec-cursor").oninput = (e) => moveIqrecCursor(Number(e.target.value));
  $("#iqrec-zoom").onclick = guard(async () => { iqrec.zoom = null; await loadIqrecView(); });
  $("#iqrec-decode").onclick = guard(async () => { await refreshLab(); selectRecording(iqrec.selected, false); setLabView("replay"); showPage("lab"); });
  $("#iqrec-tx").onclick = guard(async () => {      // 放大時只帶目前顯示的那一段
    await selectTx(iqrec.selected, iqrec.zoom && iqrec.view && [iqrec.view.from_s, iqrec.view.to_s]);
    showPage("tx");
  });
  $("#iqrec-save").onclick = guard(async () => {
    const id = iqrec.selected;
    await api("/api/iq/update", { id, ...iqrec.edit });
    await loadIqrecMeta(id);       // 改名後檔案位置也會變
    await refreshIqrec();
    toast("已儲存", "ok");
  });
  $("#iqrec-meta-json").onclick = () => download(`${iqrec.meta.id}.meta.json`, iqrec.meta);
  const canvas = $("#iqrec-waterfall");
  canvas.onpointerdown = (e) => { if (iqrec.view) { canvas.setPointerCapture(e.pointerId); iqrec.drag = [iqrecTimeAt(e), iqrecTimeAt(e)]; } };
  canvas.onpointermove = (e) => { if (iqrec.drag) { iqrec.drag[1] = iqrecTimeAt(e); drawIqrecView(); } };
  canvas.onpointercancel = () => { iqrec.drag = null; drawIqrecView(); };
  canvas.onpointerup = guard(async (e) => {     // 點一下移動游標，拖曳放大那一段
    if (!iqrec.drag) return;
    const [a, b] = iqrec.drag, span = iqrec.view.to_s - iqrec.view.from_s;
    iqrec.drag = null;
    if (Math.abs(b - a) < span * 0.01) { moveIqrecCursor(a); return; }
    iqrec.zoom = [Math.min(a, b), Math.max(a, b)];
    iqrec.cursor = iqrec.zoom[0];
    await loadIqrecView();
  });
}
