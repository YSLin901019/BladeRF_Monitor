"use strict";
// IQ 發射頁：選一筆錄製，由 bladeRF 的 TX 發射出去。影像沒有 TX 時整頁不能用（見 versions.js 的 whyNot）。
// 增益與次數不記住，每次開啟網頁都從最低增益、發射一次開始；按下開始後要在對話框確認才會送出。
// 共用工具在 app.js 與 lab.js，這個檔只定義函式與常數，先載入。

const TX_GAIN = [-23, 66], TX_FREQ_MHZ = [47, 6000];    // 和 transmit.py 相同
const TX_FULL_SCALE_DB = 60;       // 這個增益時，滿刻度約 0 dBm（libbladeRF 的標示值，沒有逐頻校正）
const TX_WEAK_DBFS = -30;          // 8 位元時低於這個強度只剩幾個位階
const TX_REPEAT_MODES = [["once", "發射一次"], ["count", "指定次數"], ["loop", "一直重複"]];
const tx = { recordings: [], selected: null, meta: null };   // 表單在 state.txForm

const txDefaults = () => ({ only_mhz: "", centre_mhz: null, gain_db: TX_GAIN[0], digital_gain_db: 0, channel: 0, mode: "once", repeats: 2,
  start_s: 0, stop_s: null });
const txCentres = (meta) => [...new Set((meta?.segments || []).map((s) => s.centre_mhz))];
const txLength = (meta) => meta ? meta.samples / meta.rate_hz : 0;
/** 有好幾個中心頻率而且全部都要發：依錄製的頻率逐段切換，不能改頻率。 */
const txHopping = (f) => f.only_mhz === "" && txCentres(tx.meta).length > 1;
const txRepeats = (f) => f.mode === "loop" ? 0 : f.mode === "count" ? f.repeats : 1;

const TX_SPECS = [
  { key: "only_mhz", label: "要發射的頻段", kind: "select", help: "tx_only", cls: "full", rerender: true, show: () => txCentres(tx.meta).length > 1,
    options: () => [["", `全部（依錄製順序切換 ${txCentres(tx.meta).join("、")} MHz）`], ...txCentres(tx.meta).map((c) => [String(c), `只發 ${c} MHz 的段落`])],
    set: (f, v) => { f.only_mhz = v; f.centre_mhz = v === "" ? null : Number(v); } },
  { key: "centre_mhz", label: "中心頻率 (MHz)", help: "tx_centre", show: (f) => !txHopping(f) },
  { key: "gain_db", label: "TX 增益 (dB)", help: "tx_gain", hint: () => `${TX_GAIN[0]} 到 ${TX_GAIN[1]}` },
  { key: "channel", label: "TX 通道", kind: "select", options: [[0, "TX1"], [1, "TX2"]], help: "tx_channel" },
  { key: "digital_gain_db", label: "數位增益 (dB)", help: "tx_digital" },
  { key: "start_s", label: "開始 (s)", help: "tx_range" },
  { key: "stop_s", label: "結束 (s)", help: "tx_range", hint: () => `錄製長度 ${fx(txLength(tx.meta), 3)} s` },
  { key: "mode", label: "次數", kind: "select", options: TX_REPEAT_MODES, help: "tx_repeats", rerender: true },
  { key: "repeats", label: "發射幾次", help: "tx_repeats", show: (f) => f.mode === "count" },
];

/** 依目前設定會發射的段落：{samples, hops, power}；power 是平均功率（滿刻度 1）。 */
function txSelection(f, meta = tx.meta) {
  const first = Math.round(f.start_s * meta.rate_hz), last = Math.min(meta.samples, Math.round(f.stop_s * meta.rate_hz));
  let samples = 0, hops = 0, energy = 0, centre = null, clip = 0;
  for (const s of meta.segments) {
    const count = Math.min(last, s.offset + s.samples) - Math.max(first, s.offset);
    if (count <= 0 || (f.only_mhz !== "" && s.centre_mhz !== Number(f.only_mhz))) continue;
    if (s.centre_mhz !== centre) { hops++; centre = s.centre_mhz; }
    samples += count;
    energy += count * 10 ** (s.rms_dbfs / 10);
    clip = Math.max(clip, s.clip_pct);
  }
  return { samples, hops, clip, dbfs: samples ? 10 * Math.log10(energy / samples + 1e-20) : null };
}

const txWithin = (value, [low, high]) => Number.isFinite(value) && value >= low && value <= high;   // 清空的欄位是 null

/** 表單的問題；沒有時是空字串。伺服器會再檢查一次。 */
function txProblem(f, meta = tx.meta) {
  if (!meta) return "請先在右邊選一筆錄製檔";
  if (!txWithin(f.gain_db, TX_GAIN)) return `TX 增益需為 ${TX_GAIN[0]} 到 ${TX_GAIN[1]} dB`;
  if (!txWithin(f.digital_gain_db, [0, 60])) return "數位增益需為 0 到 60 dB";
  if (!txHopping(f) && !txWithin(f.centre_mhz, TX_FREQ_MHZ)) return `中心頻率需為 ${TX_FREQ_MHZ[0]} 到 ${TX_FREQ_MHZ[1]} MHz`;
  if (f.mode === "count" && !(Number.isInteger(f.repeats) && f.repeats >= 1 && f.repeats <= 1e6)) return "次數需為 1 到 1000000 的整數";
  if (!(txWithin(f.start_s, [0, 1e6]) && f.stop_s - f.start_s >= 0.001)) return "結束時間至少要比開始時間晚 1 ms";
  if (!txSelection(f, meta).samples) return "選的時間範圍內沒有這個頻段的樣本";
  return "";
}

/** 估計的平均輸出功率 (dBm)。 */
const txOutput = (f, meta = tx.meta) => f.gain_db - TX_FULL_SCALE_DB + txSelection(f, meta).dbfs + f.digital_gain_db;
const txFrequencyText = (f) => txHopping(f) ? `${txCentres(tx.meta).join("、")} MHz（依序切換）` : `${f.centre_mhz} MHz`;
const txRepeatText = (f) => f.mode === "loop" ? "一直重複，直到按停止" : `${txRepeats(f)} 次`;

function txCalc(f, meta = tx.meta) {
  const problem = txProblem(f, meta);
  if (problem) return `▲ ${problem}`;
  const s = txSelection(f, meta), seconds = s.samples / meta.rate_hz, eight = meta.rate_hz > 61.44e6;
  return [`每次 ${fx(seconds, 3)} s${s.hops > 1 ? `，切換頻率 ${s.hops - 1} 次` : ""}` + (f.mode === "count" ? ` · 共約 ${duration(seconds * f.repeats)}` : ""),
    `涵蓋中心頻率 ± ${fx(Math.min(meta.rate_hz / 1e6, meta.bandwidth_mhz) / 2, 1)} MHz`,
    `平均輸出約 ${fx(txOutput(f, meta), 0)} dBm（推估）`,
    eight ? "取樣率超過 61.44 MS/s，bladeRF 只能以 8 位元發射" : "",
    eight && s.dbfs + f.digital_gain_db < TX_WEAK_DBFS ? "▲ 訊號很弱，8 位元只剩幾個位階，可以提高數位增益" : "",
    s.clip > 0.1 ? `▲ 錄製時已有 ${fx(s.clip, 1)}% 的樣本削波，發射出去也會失真` : "",
    meta.gaps ? `▲ 錄製時掉過樣本 ${meta.gaps} 次，那些地方會直接接在一起` : ""].filter(Boolean).join("\n");
}

function txChain(f) {
  const problem = txProblem(f);
  if (problem) throw new Error(problem);
  const centre = f.centre_mhz, recorded = txCentres(tx.meta);
  return {
    chain: { loops: 1, steps: [{ type: "transmit", recording: tx.selected, only_mhz: f.only_mhz === "" ? null : Number(f.only_mhz),
      centre_mhz: txHopping(f) || (recorded.length === 1 && centre === recorded[0]) ? null : centre, gain_db: f.gain_db, digital_gain_db: f.digital_gain_db,
      channel: f.channel, repeats: txRepeats(f), start_s: f.start_s, stop_s: f.stop_s >= txLength(tx.meta) ? null : f.stop_s }] },
    label: `${tx.meta.name} · ${txFrequencyText(f)} · ${f.gain_db} dB`,
  };
}

// ── 錄製檔 ──────────────────────────────────────────────
const TX_HEADERS = ["名稱", "機種", "錄製時間", "中心頻率 MHz", ["取樣率 MS/s", "num"], ["長度 s", "num"], ["增益 dB", "num"], ["強度 dBFS", "num"], ["削波 %", "num"]];

async function refreshTx() {
  tx.recordings = (await api("/api/iq/list")).recordings;
  if (!tx.recordings.some((r) => r.id === tx.selected)) await selectTx(null);
  if (state.page === "tx") renderTx();
}

/** 選一筆錄製；頻率、片段與次數回到這筆的預設，增益與通道沿用。range 是 [開始, 結束] 秒。 */
async function selectTx(id, range = null) {
  tx.selected = id;
  tx.meta = null;
  if (!id) return;
  const { meta } = await api(`/api/iq/meta?id=${id}`);
  if (tx.selected !== id) return;
  const centres = txCentres(meta), { gain_db, channel } = state.txForm;
  tx.meta = meta;
  state.txForm = { ...txDefaults(), gain_db, channel, centre_mhz: centres.length === 1 ? centres[0] : null,
    start_s: range ? +range[0].toFixed(6) : 0, stop_s: +(range ? range[1] : txLength(meta)).toFixed(6) };
}

function txRow(r) {
  const clip = Math.max(...r.centres.map((c) => c.clip_pct)), each = (key, digits) => r.centres.map((c) => fx(c[key], digits)).join(" / ");
  const cells = [{ v: r.name, title: r.note }, r.model || null, stamp(r.created), r.centres.map((c) => c.centre_mhz).join("、"), +(r.rate_hz / 1e6).toFixed(3),
    r.gaps ? { v: `${fx(r.duration_s, 1)} ▲`, title: `掉樣本 ${r.gaps} 次`, cls: "bad" } : fx(r.duration_s, 1), each("gain_db", 0), each("rms_dbfs", 1),
    { v: fx(clip, 3), cls: clip > 0.1 ? "bad" : "" }];
  cells.rowClass = "click" + (r.id === tx.selected ? " sel" : "");
  cells.onclick = guard(async () => { if (state.running) return; await selectTx(r.id); renderTx(); });
  return cells;
}

// ── 畫面 ────────────────────────────────────────────────
function renderTxForm() {
  renderFields($("#tx-form"), tx.meta ? TX_SPECS : [], state.txForm, (spec) => { if (spec.rerender) renderTxForm(); else renderTxCalc(); }, state.running);
  renderTxCalc();
}

function renderTxCalc() {
  $("#tx-calc").textContent = txCalc(state.txForm);
  $("#tx-start").disabled = state.running || !state.serial || Boolean(lentTo()) || lab.running || !canRun("tx") || Boolean(txProblem(state.txForm));
}

/** 發射中的狀態與進度；結束後顯示上一次的結果。 */
function renderTxStatus() {
  const status = state.status, mine = status?.source === "tx", active = Boolean(status?.running && mine);
  const now = active ? status.progress?.transmit : null, last = !active && mine ? status.transmitted : null, p = now || last;
  const stuck = !status?.running && status?.tx_open;       // 沒能確認 TX 已經關掉
  const lamp = $("#tx-lamp");
  lamp.classList.toggle("on", Boolean(now?.on || stuck));
  lamp.textContent = stuck ? "無法確認 TX 已關閉，請拔掉板子的電源" : now?.on ? `發射中 · ${now.centre_mhz} MHz` : active ? status.stopping ? "停止中…" : "準備中（TX 未開啟）" : "TX 已關閉";
  const total = p && p.repeats ? p.repeats * p.pass_samples : 0;
  $("#tx-progress").hidden = !active;
  $("#tx-progress").classList.toggle("wait", active && !total);
  $("#tx-progress i").style.width = `${total ? Math.min(100, p.played / total * 100) : 0}%`;
  fillTiles($("#tx-tiles"), p ? [
    ["發射時間", fx(p.played / p.rate_hz, 2), "s", { big: true, sub: total ? `共 ${fx(total / p.rate_hz, 2)} s` : "一直重複" }],
    ["發射遍數", Math.min(Math.floor(p.played / p.pass_samples) + (now ? 1 : 0), p.repeats || Infinity), p.repeats ? `/ ${p.repeats}` : "遍"],
    ["發射斷料", p.underruns, "次", { bad: p.underruns > 0, sub: p.underruns ? `共約 ${fx(p.missing_ms, 1)} ms` : "" }],
    ["數位削波", fx(p.over_pct, 2), "%", { bad: p.over_pct > 0.1 }]] : [], "開始發射後顯示");
  $("#tx-note").textContent = active || !mine ? "" : status.error ? `發射失敗：${status.error}`
    : last && !stuck ? `「${last.name}」${last.finished ? "發射完成" : "已停止"}，TX 已關閉。` : "";
}

function renderTx() {
  renderTxForm();
  renderTxStatus();
  fillTable($("#tx-table"), TX_HEADERS, tx.recordings.map(txRow), "尚無錄製檔，請先到「IQ 錄製」錄一筆");
  $("#tx-title").textContent = tx.meta?.name || "";
  $("#tx-meta-panel").hidden = !tx.meta;
  if (tx.meta) fillKv("#tx-meta", iqrecMetaRows(tx.meta, "").filter(([name]) => !["檔案", "格式", "結束時間", "RFIC 溫度"].includes(name)));
}

// ── 開始 ────────────────────────────────────────────────
/** 列出這次的設定與提醒，按下確認才回傳 true。 */
function confirmTx(f) {
  const dialog = $("#tx-dialog");
  fillKv("#tx-dialog-info", [["錄製檔", tx.meta.name], ["頻率", txFrequencyText(f)], ["TX 通道", `TX${f.channel + 1}`],
    ["TX 增益", `${f.gain_db} dB${f.digital_gain_db ? `，數位增益 ${f.digital_gain_db} dB` : ""}`], ["平均輸出（推估）", `${fx(txOutput(f), 0)} dBm`],
    ["片段", `${f.start_s}–${f.stop_s} s`], ["次數", txRepeatText(f), f.mode === "loop" ? "bad" : ""]]);
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => { dialog.onclose = () => resolve(dialog.returnValue === "ok"); });
}

function bindTx() {
  $("#tx-start").onclick = guard(async () => {
    const { chain, label } = txChain(state.txForm);
    if (await confirmTx(state.txForm)) await start(chain, "tx", label, { confirm: true });
  });
  $("#tx-view").onclick = guard(async () => { await refreshIqrec(tx.selected); showPage("iqrec"); });
}
