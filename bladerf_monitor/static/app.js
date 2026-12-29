"use strict";

const DB_FLOOR = -140, DB_STEP = 0.625;   // 與 dsp.py 一致
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);
const el = (tag, attrs = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), attrs);
  node.append(...children.filter((c) => c != null));
  return node;
};

try { moveOldShift(localStorage); } catch { /* 私密視窗，或存的內容壞了 */ }

const settings = Object.assign(
  { interval: 200, window: 300, colormap: "rainbow", dbmin: -110, dbmax: -30, ymin: -120, ymax: -10 },
  readStorage("settings"));
if (!["rainbow", "blue", "inferno", "gray"].includes(settings.colormap)) settings.colormap = "rainbow";

const SOURCE_NAMES = { chain: "任務串", sweep: "即時 Sweep", iq: "IQ 擷取", stft: "STFT 時頻圖", wifi: "WiFi 解碼", record: "解碼實驗室錄製", iqrec: "IQ 錄製", tx: "IQ 發射" };
const PALETTE = ["#3fb6ff", "#ff8a3d", "#3ccf8e", "#7c5cff", "#ffb347", "#ff5d6c", "#e879f9", "#a3e635"];

const state = {
  page: "dash", serial: null, info: null, devices: [], lib: null,
  status: null, live: null, chain: null, defaultChain: null, defaultIwaveChain: null, defaultStftChain: null, presets: {},
  bands: null, fpga: null, fpgaImage: readStorage("fpgaImage").id || "", bench: null,
  wifiStep: null, wifiFrames: [], wifiFrameSeq: 0, wifiAllFrames: false,
  cperfView: readStorage("cperfView").name === "yolo" ? "yolo" : "chain", environment: null, bufferSizes: [],
  iqSince: 0, sweepSince: 0, sweepStep: null, view: null,
  sweep: null, waterfall: [], waterfallKey: "", iqCards: new Map(),
  libraries: null, restarting: false,
  running: false, activeStep: -1, source: null, drag: null, hover: null,
  runs: [], runSeq: 0, system: null, sys: [], history: [], histSelected: new Set(), histView: null,
  sweepForm: Object.assign({ mode: "iwave", start_mhz: 2400, stop_mhz: 2500, gain_db: 40, dwell_us: 100,
    usable_bw_mhz: 44.8, channel: 0, count: 0 }, readStorage("sweepForm")),
  iqForm: Object.assign({ tune: "iwave", freqs_mhz: [2440], sample_rate_msps: 76.8, bandwidth_mhz: 56,
    gain_db: 40, duration_ms: 15, repeats: 1, channel: 0, antenna: 2, loops: 0 }, readStorage("iqForm")),
  stftForm: Object.assign({ tune: "iwave", freqs_mhz: [2440], bandwidth_mhz: 56, gain_db: 40, duration_ms: 15.33, repeats: 1,
    channel: 0, loops: 0 }, readStorage("stftForm")),
  wifiForm: Object.assign({ band: "2.4", wifi_channels: [1, 6, 11], dsss: true, ofdm: true, dji: false,
    channel: 0, bandwidth_mhz: 56, gain_db: 30, dwell_ms: 500, wifi_shift: WIFI_SHIFT, ofdm_shift: OFDM_SHIFT, loops: 0 }, readStorage("wifiForm")),
  recForm: null, labForm: null,   // lab.js
  iqrecForm: null,                // iqrec.js
  txForm: txDefaults(),           // tx.js；不存起來，每次都從最低增益、發射一次開始
};

state.recForm = Object.assign(recDefaults(), readStorage("recForm"));
state.labForm = Object.assign(labDefaults(), readStorage("labForm"));
state.iqrecForm = Object.assign(iqrecDefaults(), readStorage("iqrecForm"));

function readStorage(key) {
  try { return JSON.parse(localStorage.getItem("blademon." + key)) || {}; } catch { return {}; }
}
function writeStorage(key, value) {
  try { localStorage.setItem("blademon." + key, JSON.stringify(value)); } catch { /* 私密視窗 */ }
}

async function api(path, body) {
  const options = body === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error || response.statusText), { status: response.status });
  return data;
}
const device = (action, body = {}) => api(`/api/devices/${state.serial}/${action}`, body);

function toast(message, kind = "err") {
  if (!message) return;
  const node = el("div", { className: kind }, message);
  $("#toast").append(node);
  setTimeout(() => node.remove(), kind === "err" ? 8000 : 3500);
}
const guard = (fn) => async (...args) => {
  try { await fn(...args); } catch (error) { toast(error.message); }
};

// ── 數字格式 ────────────────────────────────────────────
const ms = (v) => v == null ? "—" : v >= 1000 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);
const fx = (v, d = 2) => v == null || !isFinite(v) ? "—" : Number(v).toFixed(d);
const clock = (t) => new Date(t * 1000).toLocaleTimeString("zh-TW", { hour12: false });
const stamp = (t) => {
  const d = new Date(t * 1000);
  return `${d.getMonth() + 1}/${d.getDate()} ${clock(t)}`;
};
const duration = (s) => s == null ? "—" : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} m`
  : s >= 60 ? `${Math.floor(s / 60)} m ${Math.floor(s % 60)} s` : `${s.toFixed(1)} s`;

// ── 色階 ────────────────────────────────────────────────
const COLORMAPS = {
  // 弱 → 強：藍、綠、黃、橙、紅
  rainbow: ["#0b1f80", "#1f63e6", "#17b04b", "#f2dc1a", "#f5891a", "#e01e1e"],
  blue: ["#070a0f", "#0d366b", "#184f95", "#256abf", "#3987e5", "#6da7ec", "#9ec5f4", "#cde2fb", "#ffffff"],
  inferno: ["#000004", "#1f0c48", "#550f6d", "#88226a", "#ba3655", "#e35933", "#f98c0a", "#f9c932", "#fcffa4"],
  gray: ["#000000", "#ffffff"],
};
let lut = null;
function buildLut() {
  const stops = COLORMAPS[settings.colormap].map((hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)));
  const colors = Array.from({ length: 256 }, (_, i) => {
    const pos = i / 255 * (stops.length - 1);
    const a = Math.min(Math.floor(pos), stops.length - 2), t = pos - a;
    return stops[a].map((c, k) => Math.round(c + (stops[a + 1][k] - c) * t));
  });
  const span = Math.max(1, settings.dbmax - settings.dbmin);
  lut = Array.from({ length: 256 }, (_, code) => {
    const db = DB_FLOOR + code * DB_STEP;
    return colors[Math.round(Math.min(1, Math.max(0, (db - settings.dbmin) / span)) * 255)];
  });
  for (const scale of $$(".scale")) {
    const [min, canvas, max] = scale.children;
    const bar = canvas.getContext("2d");
    colors.forEach((c, i) => { bar.fillStyle = `rgb(${c})`; bar.fillRect(i * 120 / 256, 0, 1, 8); });
    min.textContent = settings.dbmin;
    max.textContent = settings.dbmax + " dBFS";
  }
}
const decode = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
const toDb = (code) => DB_FLOOR + code * DB_STEP;

function paintImage(canvas, rows, cols, codes, colors = lut) {
  canvas.width = cols;
  canvas.height = rows;
  const ctx = canvas.getContext("2d");
  const image = ctx.createImageData(cols, rows);
  for (let i = 0; i < rows * cols; i++) {
    const [r, g, b] = colors[codes[i]];
    image.data.set([r, g, b, 255], i * 4);
  }
  ctx.putImageData(image, 0, 0);
}

// ── 共用的表格、清單、數字方塊 ──────────────────────────
function fillKv(selector, rows) {
  $(selector).replaceChildren(...kvRows(rows, selector));
}
function kvRows(rows, selector = "") {
  return rows.flatMap(([k, v, cls]) => {
    const name = k.replace(/^RX\d /, "");
    return [el("dt", {}, k), el("dd", { className: cls || "" }, v == null || v === "" ? "—" : String(v))]
      .map((node) => withHelp(node, `kv${selector}/${name}`, `kv/${name}`));
  });
}

/** headers：字串或 [字串, "num"]；cells：字串、節點或 {v, cls, title, help}。 */
function fillTable(table, headers, rows, empty = "尚無資料") {
  const head = el("tr", {}, ...headers.map((h) => {
    const [text, cls] = Array.isArray(h) ? h : [h, ""];
    return withHelp(el("th", { className: cls }, text), `col#${table.id}/${text}`, `col/${text}`);
  }));
  const body = rows.length ? rows.map((cells) => {
    const tr = el("tr");
    if (cells.rowClass) tr.className = cells.rowClass;
    if (cells.onclick) tr.onclick = cells.onclick;
    cells.forEach((cell, i) => {
      const cls = Array.isArray(headers[i]) ? headers[i][1] : "";
      if (cell instanceof Node) { tr.append(el("td", { className: cls }, cell)); return; }
      const obj = cell != null && typeof cell === "object" ? cell : { v: cell };
      tr.append(withHelp(el("td", { className: [cls, obj.cls].filter(Boolean).join(" "), title: obj.title || "" },
        obj.v == null ? "—" : String(obj.v)), obj.help));
    });
    return tr;
  }) : [el("tr", {}, el("td", { colSpan: headers.length, className: "empty" }, empty))];
  table.replaceChildren(el("thead", {}, head), el("tbody", {}, ...body));
}

/** items：[標籤, 值, 單位, 選項]；值為 null 的略過。說明在 help.js，以標籤對應。 */
function fillTiles(container, items, empty = "尚無資料") {
  const nodes = items.filter((t) => t && t[1] != null).map(([label, value, unit, opt = {}]) =>
    withHelp(el("div", { className: `tile${opt.big ? " big" : ""}${opt.bad ? " bad" : ""}` },
      el("div", { className: "l" }, label),
      el("div", { className: "v" }, String(value), unit ? el("small", {}, unit) : null),
      opt.sub ? el("div", { className: "s" }, opt.sub) : null), `tile/${label}`));
  container.replaceChildren(...(nodes.length ? nodes : [el("div", { className: "empty" }, empty)]));
}

function tooltip(event, text) {
  const tip = $("#tooltip");
  tip.hidden = !event;
  if (!event) return;
  tip.textContent = text;
  tip.style.left = Math.min(event.clientX + 12, innerWidth - 220) + "px";
  tip.style.top = event.clientY + 12 + "px";
}

// ── 主機與系統負載 ──────────────────────────────────────
async function refreshSystem() {
  try {
    const data = await api(`/api/system?since=${state.sys.at(-1)?.t || 0}`);   // 伺服器一直在取樣，剛開網頁也看得到之前的負載
    state.system = data;
    state.sys.push(...data.loads);
    const keep = data.load.t - 1800;
    while (state.sys.length && state.sys[0].t < keep) state.sys.shift();
    setConn(true);
  } catch {
    setConn(false);
    return;
  }
  if (state.yoloWasActive !== yoloActive()) {   // YOLO 開始或停止：裝置與切換 libbladeRF 的狀態跟著變
    state.yoloWasActive = yoloActive();
    $("#yolo-live").hidden = !yoloActive();
    renderHeader();
    refreshDevices().catch(() => {});
    renderLibrary();
  }
  if (state.system.versions_running && !ver.polling) refreshVersions().catch(() => {});   // 其他分頁開始的載入或建置
  applyFrontEnd(state.system.front_end);
  const l = state.system.load;
  $("#sys-cpu").textContent = l.cpu == null ? "-" : `${l.cpu.toFixed(0)}%`;
  $("#sys-temp").textContent = l.temp == null ? "-" : `${l.temp.toFixed(1)}°C`;
  $("#sys-mem").textContent = l.mem == null ? "-" : `${l.mem.toFixed(0)}%`;
  $("#sys-load").textContent = l.load == null ? "-" : l.load.toFixed(2);
  if (state.page === "versions" && versionView() === "device") renderVersionPage();
  renderLoad();
  renderStrip();
  renderLiveDots();
  if (state.page === "iqrec") renderIqrecStatus();   // 沒連接裝置時也要更新硬碟容量
}

/** 正在用這片 bladeRF 的其他功能（YOLO 辨識）；沒有時是空字串。 */
const lentTo = () => state.status?.lent_to || "";
const yoloActive = () => Boolean(state.system?.yolo?.active);

function setConn(ok) {
  const pill = $("#conn-pill");
  pill.className = "pill " + (ok ? "ok" : "err");
  pill.querySelector(".t").textContent = ok ? "連線" : "連線中斷";
}

function renderHost() {
  const h = state.system?.host;
  if (!h) return;
  fillKv("#host-info", [
    ["機型", h.model], ["OS", h.os], ["Kernel", h.kernel], ["架構", h.machine], ["CPU 核心", h.cpus],
    ["Python", h.python], ["主機名稱", h.hostname], ["查詢時間", stamp(state.system.time)],
  ]);
}

/** 依回報的版本與能力位元辨識出的影像名稱（分不出來時列出全部）。 */
function fpgaImageName() {
  const iwave = state.info?.iwave;
  const kinds = state.info.image_kinds || [];
  const names = (state.info.fpga_images || []).map((id) => state.fpga?.images.find((i) => i.id === id)?.name || id);
  if (kinds.includes("hosted")) names.push("原廠功能（含 TX）");
  if (kinds.includes("sweep")) names.push("Sweep 專用");
  if (!iwave) return names.join(" 或 ") || "無法辨識（這版 libbladeRF 沒有 iWaveRx 介面）";
  return `${names.join(" 或 ") || "未知"}（能力位元 0x${iwave.caps.toString(16).toUpperCase()}）`;
}

function renderVersions() {
  const sw = state.system?.software || {};
  const info = state.info;
  const need = (v) => info ? v : "（未連接裝置）";
  fillKv("#ver-info", [
    ["FX3 韌體", need(info?.firmware)], ["FPGA", need(info?.fpga)],
    ["FPGA 影像", need(fpgaImageName())], ["FPGA 載入來源", need(info?.fpga_source)],
    ["libbladeRF", sw.libbladerf || state.lib?.libbladerf],
    ["libbladeRF 檔案", sw.libbladerf_path || state.lib?.libbladerf_path || "未載入"],
    ["Python binding", sw.bladerf_binding ? `bladerf ${sw.bladerf_binding}` : null],
    ["numpy", sw.numpy], ["Python", sw.python], ["BladeRF Monitor", sw.monitor || state.lib?.version],
  ]);
  renderLibrary();
}

// ── 裝置 ────────────────────────────────────────────────
async function refreshDevices() {
  const data = await api("/api/devices");
  state.devices = data.devices;
  state.lib = { libbladerf: data.libbladerf, libbladerf_path: data.libbladerf_path, version: data.version };
  renderDevices();
  // 其他分頁或瀏覽器已連接的裝置直接接上（不會主動搶走其他程式使用中的裝置）
  if (!state.serial) {
    const connected = data.devices.find((d) => d.connected && d.present);
    if (connected) await openDevice(connected.serial);
  }
}

// ── 選擇 libbladeRF ─────────────────────────────────────
async function refreshLibraries() {
  state.libraries = await api("/api/libraries");
  const { current, selected, libraries } = state.libraries;
  $("#lib-select").replaceChildren(...libraries.map((lib) => el("option", { value: lib.id, disabled: !!lib.error },
    `${lib.error ? "不能用" : lib.version}${lib.id === current ? "（使用中）" : ""} · ` +
    `${lib.error ? "" : lib.stft ? "時頻圖版（IQ、STFT） · " : lib.wifi_channels ? `Wi-Fi 最多 ${lib.wifi_channels} 頻道 · `
      : /-S\.\d+$/.test(lib.version) ? "原廠功能與 Sweep 專用影像（沒有 iWaveRx） · " : "不支援 iWaveRx 解碼 · "}${lib.name}`)));
  $("#lib-select").value = current;
  const failed = !current && selected && libraries.find((lib) => lib.id === selected)?.error;
  if (failed) toast(`上次選的 libbladeRF 不能用，已改用系統安裝的。${failed}`);
  renderLibrary();
}

function renderLibrary() {
  if (!state.libraries) return;
  const id = $("#lib-select").value;
  const lib = state.libraries.libraries.find((l) => l.id === id);
  const iwave = state.info?.iwave;
  const board = iwave?.image_wifi;
  const busy = state.running || yoloActive() || state.devices.some((d) => d.running) || state.bench?.running;
  const same = id === state.libraries.current;
  $("#lib-select").disabled = state.restarting;
  $("#lib-apply").disabled = state.restarting || same || busy || !lib || !!lib.error;
  const notes = [];
  if (state.restarting) notes.push("重新啟動中…");
  else {
    if (lib?.file) notes.push(lib.file);
    if (!lib?.stft && board > lib?.wifi_channels) notes.push(`▲ 板子上的影像支援 ${board} 個 Wi-Fi 頻道，這一版只能用 ${lib.wifi_channels} 個`);
    if (iwave && lib && !lib.error && state.info.sweep_circuit !== false && iwave.image_stft !== lib.stft
      || iwave?.image_stft && lib && !lib.error && !lib.stft) {
      notes.push(lib.stft ? "▲ 這一版只能搭配 STFT 時頻圖影像，板子上不是" : "▲ 板子上是 STFT 時頻圖影像，這一版不支援");
    }
    if (!same && busy) notes.push("▲ 任務、YOLO 辨識或速度測試執行中，請先停止再切換");
  }
  $("#lib-note").textContent = notes.join("\n");
}

async function switchLibrary() {
  const { instance } = await api("/api/libraries/select", { id: $("#lib-select").value });
  await waitForRestart(instance);
}

/** 等 Monitor 以另一份 libbladeRF 重新啟動，再重新載入網頁；重新載入後接回 serial。 */
async function waitForRestart(instance, serial = state.serial) {
  state.restarting = true;
  renderLibrary();
  try {
    sessionStorage.setItem("blademon.reconnect", serial || "");
    sessionStorage.setItem("blademon.page", state.page);
  } catch { /* 私密視窗 */ }
  for (const end = Date.now() + 30000; Date.now() < end;) {
    await new Promise((resolve) => setTimeout(resolve, 500));
    const now = await api("/api/libraries").catch(() => null);
    if (now && now.instance !== instance) return location.reload();
  }
  state.restarting = false;
  renderLibrary();
  throw new Error("Monitor 沒有在 30 秒內重新啟動，請看執行它的終端機");
}

/** 切換 libbladeRF 重新載入後，接回原本的裝置。 */
async function reconnect() {
  let serial = "";
  try {
    serial = sessionStorage.getItem("blademon.reconnect") || "";
    sessionStorage.removeItem("blademon.reconnect");
  } catch { /* 私密視窗 */ }
  if (serial && !state.serial && state.devices.some((d) => d.serial === serial && d.present)) await openDevice(serial);
}

/** 重新查詢已連接的裝置：影像或能力可能變了，表單、任務串與可用的功能跟著更新。 */
async function reloadDevice() {
  await refreshDevices();
  if (!state.serial) return;
  state.info = await api(`/api/devices/${state.serial}/info`);
  fitForms();
  renderDevices();
  renderVersions();
  renderForms();
  renderChain();
  renderAvailable();
}

function devStatus(dev) {
  return !dev.present ? "已拔除" : dev.lent_to ? `${dev.lent_to}使用中` : dev.running ? "執行中" : dev.connected ? "已連接" : "未連接";
}

function renderDevices() {
  const list = state.devices;
  $("#device-list").replaceChildren(...(list.length ? list.map((dev) =>
    el("button", { onclick: guard(() => openDevice(dev.serial)) },
      `${dev.serial === state.serial ? "● " : ""}${dev.serial.slice(0, 16)}…  ` +
      `${dev.present ? `USB ${dev.usb_bus}:${dev.usb_addr}` : ""}  [${devStatus(dev)}]`))
    : [el("div", { className: "muted", style: "padding:6px" }, "沒有偵測到 bladeRF")]));
  $("#menu-release").disabled = !state.serial;
  $("#btn-release").disabled = !state.serial;

  const pill = $("#dev-pill");
  const text = pill.querySelector(".t");
  if (state.serial) {
    pill.className = "pill ok";
    text.textContent = `bladeRF ${state.serial.slice(0, 8)}… · ${state.info?.usb_speed || ""} USB`;
  } else if (list.some((d) => d.present)) {
    pill.className = "pill warn";
    text.textContent = `偵測到 ${list.filter((d) => d.present).length} 片 bladeRF · 未連接`;
  } else {
    pill.className = "pill err";
    text.textContent = "沒有偵測到 bladeRF";
  }

  $("#dev-cards").replaceChildren(...list.filter((d) => d.serial !== state.serial).map((dev) =>
    el("div", { className: "devcard" },
      el("div", {}, el("b", {}, `bladeRF · ${devStatus(dev)}`),
        el("div", { className: "serial" }, dev.serial),
        el("div", { className: "hint" }, dev.present ? `USB bus ${dev.usb_bus} addr ${dev.usb_addr}` : "")),
      el("button", { className: "btn sm primary", disabled: !dev.present, onclick: guard(() => openDevice(dev.serial)) },
        state.serial ? "切換" : "連接"))));
  if (!list.length) {
    $("#dev-cards").replaceChildren(el("div", { className: "empty" }, "沒有偵測到 bladeRF，請檢查 USB 連線。"));
  }
  renderDeviceInfo();
  $$(".need-device").forEach((n) => {
    n.textContent = lentTo() ? `bladeRF 正由 ${lentTo()}使用，停止後會自動接回。` : state.serial ? "" : "尚未連接裝置：請到「版本管理」連接一片 bladeRF。其他程式要使用前請先釋放。";
  });
}

function renderDeviceInfo() {
  const info = state.info;
  if (!info) {
    fillKv("#dev-info", [["狀態", "未連接", "muted"]]);
    for (const id of ["#range-info", "#rx-info", "#cal-info"]) fillKv(id, [["狀態", "未連接裝置", "muted"]]);
    return;
  }
  const dev = state.devices.find((d) => d.serial === state.serial);
  const t = state.status?.telemetry;
  const running = state.status?.running;
  const iwave = info.iwave;
  const weakPower = info.fpga_size_kle === 301 && t?.power_source === "USB";
  fillKv("#dev-info", [
    ["狀態", lentTo() ? `${lentTo()}使用中` : running ? `執行中（${SOURCE_NAMES[state.status.source]}）` : state.status?.error ? "錯誤停止" : "正常 · 閒置",
      running ? "good" : state.status?.error ? "bad" : "good"],
    ["型號", info.board], ["序號", info.serial],
    ["USB", `${info.usb_speed}${dev?.present ? ` · bus ${dev.usb_bus} addr ${dev.usb_addr}` : ""}`],
    ["FPGA 容量", `${info.fpga_size_kle} KLE`],
    ["Flash", `${info.flash_mbit} Mbit${info.flash_size_guessed ? "（推測值）" : ""}`],
    ["通道", `RX × ${info.rx_channels}，TX × ${info.tx_channels}${info.tx_problem === null ? "（可以發射）" : "（目前不能發射）"}`],
    ["iWaveRx", !iwave ? "libbladeRF 沒有這個介面" : iwave.supported ? `可用（${iwaveFeatures(iwave)}）`
      : iwave.mismatch || "目前的 FPGA 影像不支援", iwave?.supported ? "good" : "bad"],
    ["同時解 Wi-Fi 頻道", iwave?.decode ? `${iwave.wifi_channels}（影像 ${iwave.image_wifi}，libbladeRF ${iwave.library_wifi}）` : null],
    ["Sweep FFT", iwave?.fft_points ? `${iwave.fft_points} 點，每點 ${fx(61440 / iwave.fft_points, 0)} kHz` : null],
    ["STFT", iwave?.stft ? `${STFT.bins} 格 × ${STFT.bin_khz} kHz，每 ${fx(STFT.hop_us, 2)} µs 一個 frame` : null],
    ["RFIC 溫度", t?.rfic_temp_c == null ? null : `${t.rfic_temp_c.toFixed(1)} °C`],
    ["供電", t?.power_w == null ? null : `${fx(t.power_w)} W · ${t.power_source || "來源未知"}`
      + (weakPower ? "（▲ xA9 影像需要 5 V DC 供電）" : ""), weakPower ? "bad" : ""],
  ]);
  const range = (r, scale, unit) => r ? `${(r[0] / scale).toLocaleString()} – ${(r[1] / scale).toLocaleString()} ${unit}` : null;
  fillKv("#range-info", [
    ["頻率", range(info.ranges.rx_frequency_hz, 1e6, "MHz")],
    ["取樣率", range(info.ranges.rx_sample_rate, 1e6, "MS/s")],
    ["頻寬", range(info.ranges.rx_bandwidth_hz, 1e6, "MHz")],
    ["增益", range(info.ranges.rx_gain_db, 1, "dB")],
  ]);
  const cal = info.spur_cal;
  fillKv("#cal-info", !cal ? [["狀態", "無法讀取"]] : !cal.present ? [["狀態", "尚未校正"]] : [
    ["狀態", "已校正", "good"],
    ["校正時間", new Date(cal.timestamp * 1000).toLocaleString()],
    ["通道", [1, 2].filter((n) => cal.channel_mask & n).map((n) => "RX" + n).join(", ")],
    ["取樣率", cal.rates_hz.map((r) => `${r / 1e6} MS/s`).join(", ")],
    ["增益", cal.gains_db.join(", ") + " dB"], ["線數", cal.entries],
  ]);
  fillKv("#rx-info", !t ? [] : t.rx.flatMap((rx, i) => [
    [`RX${i + 1} 中心頻率`, `${(rx.frequency_hz / 1e6).toFixed(3)} MHz`],
    [`RX${i + 1} 取樣率／頻寬`, `${(rx.sample_rate / 1e6).toFixed(2)} MS/s ／ ${(rx.bandwidth_hz / 1e6).toFixed(2)} MHz`],
    [`RX${i + 1} 增益`, `${rx.gain_db} dB`],
  ]));
}

const iwaveFeatures = (iwave) => [["iq", "IQ"], ["stft", "STFT"], ["sweep", "Sweep"], ["decode", "解碼"]]
  .filter(([key]) => iwave[key]).map(([, name]) => name).join("、");

/** 連接的裝置能不能跑這種步驟（也是頁面）；沒連接時都當作可以。原因見 versions.js 的 whyNot()。 */
const canRun = (type) => !whyNot(type);

async function openDevice(serial) {
  $$(".menu").forEach((m) => { m.open = false; });
  const status = await api(`/api/devices/${serial}/connect`, {});
  if (state.serial !== serial) { state.runs = []; state.runSeq = 0; }
  state.serial = serial;
  state.status = status;
  state.info = await api(`/api/devices/${serial}/info`);
  const saved = status.source === "chain" && status.chain ? status.chain : readStorage("chain." + serial).chain;
  state.chain = withEnvironment(structuredClone(saved || defaultChain()));
  for (const step of state.chain.steps) if (step.type === "stft") step.tune ||= "iwave";   // 之前存的任務串沒有這個欄位
  for (const step of state.chain.steps) if (step.type === "decode") updateDecodeStep(step);
  state.running = status.running;
  resetPlots();
  fitForms();
  renderDevices();
  renderVersions();
  renderChain();
  renderForms();
  renderAvailable();
  if (state.info.iwave?.mismatch) toast(state.info.iwave.mismatch);
}

/** 新版 libbladeRF 沒有 quick tune sweep，預設改用 iWaveRx；舊版維持原本的預設。 */
const defaultChain = () => state.info?.iwave?.stft ? state.defaultStftChain : state.info?.iwave?.supported && !state.info.quick_sweep ? state.defaultIwaveChain : state.defaultChain;

/** 把表單調成這片裝置做得到的設定。 */
function fitForms() {
  const usable = (options, value) => {
    const able = usableOptions(options);
    return able.some(([v]) => v === value) || !able.length ? value : able[0][0];
  };
  const { sweepForm: sweep, iqForm: iq, wifiForm: wifi } = state;
  SWEEP_MODE.set(sweep, usable(sweepModes(), sweep.mode));
  IQ_MODE.set(iq, usable(iqModes(), iq.tune));
  if (state.iqrecForm.tune === "iwave" && !canRun("record")) IQREC_MODE.set(state.iqrecForm, "normal");
  if (iq.tune === "iwave") iq.sample_rate_msps = usable(iqRateOptions(), iq.sample_rate_msps);
  const band = usable(bandOptions(), wifi.band);
  if (band !== wifi.band) setBand(wifi, band);
  wifi.wifi_channels = wifi.wifi_channels.slice(0, wifiLimit(band));
}

function closeDevice(message) {
  state.serial = null;
  state.info = null;
  state.status = null;
  state.live = null;
  state.running = false;
  state.chain = null;
  if (message) toast(message);
  resetPlots();
  renderHeader();
  renderForms();
  renderChain();
  renderAvailable();
  renderPage(true);
  refreshDevices().catch((e) => toast(e.message));
}

function resetPlots() {
  Object.assign(state, { iqSince: 0, sweepSince: 0, sweepStep: null, view: null, sweep: null,
    waterfall: [], waterfallKey: "", wifiStep: null, wifiFrames: [], wifiFrameSeq: 0 });
  state.iqCards.clear();
  $("#iq-grid").replaceChildren(el("div", { className: "empty" }, "尚無 IQ 資料"));
  $("#stft-grid").replaceChildren(el("div", { className: "empty" }, "尚無 STFT 資料"));
  $("#sweep-step").replaceChildren();
  $("#sweep-meta").hidden = true;
  $("#peak-list").textContent = "-";
  drawSpectrum();
  drawWaterfall();
}

// ── 頁面 ────────────────────────────────────────────────
function showPage(page) {
  hideHelp();
  if (state.page !== page) $("main").scrollTop = 0;
  state.page = page;
  $$("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  $("#nav button.active").scrollIntoView({ block: "nearest", inline: "nearest" });   // 窄螢幕的選單要左右捲動
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + page));
  if (page === "history") refreshHistory().catch((e) => toast(e.message));
  if (page === "perf") refreshBench().catch((e) => toast(e.message));
  if (page === "lab") openLab().catch((e) => toast(e.message));
  if (page === "iqrec") refreshIqrec().catch((e) => toast(e.message));
  if (page === "tx") refreshTx().catch((e) => toast(e.message));
  if (page === "cperf") openCperf();
  if (page === "frontend") loadFrontEnd(true).catch((e) => toast(e.message));
  if (page === "yolo" || page === "cperf") Yolo.loop();
  if (page === "versions") refreshVersions().catch((e) => toast(e.message));
  renderPage(true);
}

function renderPage(full = false) {
  const page = state.page;
  if (page === "dash") renderDash();
  if (page === "sweep" && full) { drawSpectrum(); drawWaterfall(); }
  if (page === "wifi") renderWifiPage();
  if (page === "lab") { if (full) renderLab(); else renderRecordStatus(); }
  if (page === "iqrec") { if (full) renderIqrec(); else renderIqrecStatus(); }
  if (page === "tx") { if (full) renderTx(); else renderTxStatus(); }
  if (page === "chain") renderChainPage();
  if (page === "versions") renderVersionPage();
  if (page === "frontend") renderFrontEnd();
  if (page === "perf") renderPerfPage();
  if (page === "cperf") renderCperfPage();
  renderStrip(page);
}

// ── 欄位產生器（頁面表單與任務串步驟共用） ─────────────
const CHANNELS = [[0, "RX1"], [1, "RX2"]];

/** spec：{key, label, kind: number|text|list|select|chips|check, options, max, get, set, show, cls, hint, rerender, help}；
 *  help 是 help.js 的欄位名稱，沒給就用 key。options 的每一項是 [值, 文字, 不能選的原因]。options、hint、disabled 可以是收物件的函式，rerender 表示改了要重畫整張表單。 */
function buildField(spec, obj, changed, busy) {
  return withHelp(fieldNode(spec, obj, changed, busy), `field/${spec.help || spec.key}`);
}
function fieldNode(spec, obj, changed, busy) {
  const get = () => spec.get ? spec.get(obj) : obj[spec.key];
  const set = (v) => { if (spec.set) spec.set(obj, v); else obj[spec.key] = v; changed(spec); };
  const disabled = busy || Boolean(spec.disabled?.(obj));
  let options = typeof spec.options === "function" ? spec.options(obj) : spec.options;
  if (spec.kind === "check") {
    const input = el("input", { type: "checkbox", checked: get(), disabled });
    input.onchange = () => set(input.checked);
    return el("div", { className: "chkfield " + (spec.cls || "") }, el("label", { className: "chk" }, input, spec.label));
  }
  if (spec.kind === "chips") {   // 多選，點選順序就是設定的順序
    const max = spec.max(obj);
    return el("fieldset", { className: "field chips " + (spec.cls || "") },
      el("legend", {}, `${spec.label}（最多 ${max} 個）`), ...options.map((value) => {
        const checked = get().includes(value);
        const input = el("input", { type: "checkbox", checked, disabled: disabled || (!checked && get().length >= max) });
        input.onchange = () => set(input.checked ? [...get(), value] : get().filter((v) => v !== value));
        return el("label", {}, input, el("span", {}, String(value)));
      }));
  }
  let input;
  if (spec.kind === "select") {
    if (!options.some(([value]) => value === get())) options = [...options, [get(), `${METHOD_NAMES[get()] || get()}（目前不支援）`]];
    input = el("select", { disabled }, ...options.map(([value, text, why]) =>
      el("option", { value, disabled: Boolean(why), title: why || "" }, why ? `${text}（${why}）` : text)));
    input.value = get();
    input.onchange = () => set(typeof options[0][0] === "number" ? Number(input.value) : input.value);
  } else if (spec.kind === "text") {
    input = el("input", { type: "text", value: get(), placeholder: spec.placeholder || "", disabled });
    input.onchange = () => set(input.value);
  } else if (spec.kind === "list") {
    input = el("input", { type: "text", value: get().join(", "), disabled });
    input.onchange = () => set(input.value.split(/[,，\s]+/).filter(Boolean).map(Number));
  } else {
    input = el("input", { type: "number", step: "any", value: get(), disabled });
    input.onchange = () => set(Number(input.value));
  }
  return el("label", { className: "field " + (spec.cls || "") }, el("span", {}, spec.label), input,
    spec.hint ? el("small", { className: "hint" }, spec.hint(obj)) : null);
}

function renderFields(container, specs, obj, changed, disabled) {
  container.replaceChildren(...specs.filter((s) => !s.show || s.show(obj))
    .map((spec) => buildField(spec, obj, changed, disabled)));
}

// ── 即時 Sweep 頁 ───────────────────────────────────────
const METHOD_NAMES = { iwave: "iWaveRx", quick: "quick tune", plan: "sweep_plan", normal: "一般" };
const METHOD_HINTS = {
  sweep: {
    iwave: "iWaveRx 介面；第一次規劃全頻段約 2.6 s，之後重用",
    plan: "直接用 libbladeRF 的 sweep_plan；可調每步可用頻寬",
    quick: "75、125…5975 MHz 格點 + sweep_plan_profiles；第一次預載約 2.5 s",
  },
  iq: {
    iwave: "iWaveRx 介面；76.8 或 61.44 MS/s，可只收一支天線或兩支同時收；只收一支時 16 位元，兩支 8 位元",
    normal: "SC16 單天線、一般調頻（每次約 110 ms，穩定時間 10 ms）",
    quick: "SC16 單天線、換頻用預載的 quick tune（每次約 0.3 ms，穩定時間 3 ms）",
  },
  stft: {
    iwave: "iWaveRx 介面；換頻也用 quick tune，串流持續開啟（舊版 libbladeRF 每次重開）",
    quick: "串流持續開啟，換頻用預載的 quick tune（每次約 0.3 ms，穩定時間 3 ms）",
    normal: "串流持續開啟，每次換頻都完整調頻（約 110 ms，穩定時間 10 ms）",
  },
};
// 選項一律全部列出，這片裝置與這版 libbladeRF 做不到的加上原因、不能選；沒有連接裝置時都可以選
const usableOptions = (options) => options.filter(([, , why]) => !why);
const sweepModes = () => ["iwave", "plan", "quick"].map((name) => {
  const info = state.info;
  const ok = !info || (name === "iwave" ? info.iwave?.sweep : !info.iwave?.image_stft && (name === "plan" ? info.plan_sweep : info.quick_sweep));
  return [name, METHOD_NAMES[name], ok ? "" : name === "quick" && info.plan_sweep && !info.iwave?.image_stft ? "這版 libbladeRF 沒有" : "目前不支援"];
});
const iqModes = () => [["iwave", METHOD_NAMES.iwave, !state.info || state.info.iwave?.iq ? "" : "目前不支援"], ["normal", "一般換頻"], ["quick", "quick tune 換頻"]];
const SWEEP_MODE = {
  key: "mode", label: "Sweep 方式", kind: "select", cls: "full wide", options: sweepModes, rerender: true,
  hint: (f) => METHOD_HINTS.sweep[f.mode],
  set: (f, mode) => {   // 兩種方式的預設每步頻寬不同；自己改過的值不動
    if (mode === "iwave" && f.usable_bw_mhz === 40) f.usable_bw_mhz = 44.8;
    if (mode !== "iwave" && f.usable_bw_mhz === 44.8) f.usable_bw_mhz = 40;
    f.mode = mode;
  },
};
const IQ_MODE = {
  key: "tune", label: "擷取方式", kind: "select", cls: "full wide", options: iqModes, rerender: true,
  hint: (f) => METHOD_HINTS.iq[f.tune],
  set: (f, tune) => {
    if (tune === "iwave" && f.tune !== "iwave") f.sample_rate_msps = 76.8;   // 原本就是 iWaveRx 時保留選好的取樣率
    if (tune !== "iwave" && f.sample_rate_msps > 61.44) f.sample_rate_msps = 61.44;
    f.tune = tune;
  },
};
const STFT_MODE = {
  key: "tune", label: "接收模式", kind: "select", cls: "full wide", rerender: true, help: "stft_tune",
  options: [["iwave", METHOD_NAMES.iwave], ["quick", "quick tune 換頻"], ["normal", "一般換頻"]],
  hint: (f) => METHOD_HINTS.stft[f.tune],
};
const notIwaveIq = (f) => f.tune !== "iwave";
/** iWaveRx IQ 的天線；舊版 libbladeRF 不能只收一支。 */
const iqAntennaOptions = () => [[2, "RX1 + RX2"],
  ...CHANNELS.map(([v, text]) => [v, text, state.info?.iwave?.iq_antenna === false ? "這版 libbladeRF 不支援" : ""])];
const IQ_ANTENNA = { key: "antenna", label: "天線", kind: "select", options: iqAntennaOptions, show: (f) => !notIwaveIq(f),
  help: "iq_antenna" };
/** iWaveRx IQ 的取樣率；舊版 libbladeRF 只有 76.8。 */
const iqRateOptions = () => [[76.8, "76.8"], [61.44, "61.44", state.info?.iwave?.iq_rate === false ? "這版 libbladeRF 不支援" : ""]];
const IQ_RATE = { key: "sample_rate_msps", label: "取樣率 (MS/s)", kind: "select", options: iqRateOptions, show: (f) => !notIwaveIq(f),
  help: "iq_rate" };

const SWEEP_SPECS = [
  SWEEP_MODE,
  { key: "start_mhz", label: "起始頻率 (MHz)" }, { key: "stop_mhz", label: "終止頻率 (MHz)" },
  { key: "gain_db", label: "增益 (dB)" }, { key: "dwell_us", label: "dwell (µs)" },
  { key: "usable_bw_mhz", label: "每步可用頻寬 (MHz)", show: (f) => f.mode !== "quick" },
  { key: "channel", label: "RX 通道", kind: "select", options: CHANNELS },
  { key: "count", label: "Sweep 次數 (0 = 持續)" },
];
const IQ_SPECS = [
  IQ_MODE,
  { key: "freqs_mhz", label: "中心頻率 MHz（逗號分隔多個）", kind: "list", cls: "full" },
  { key: "sample_rate_msps", label: "取樣率 (MS/s)", show: notIwaveIq },
  IQ_RATE,
  { key: "bandwidth_mhz", label: "頻寬 (MHz)" },
  { key: "duration_ms", label: "擷取長度 (ms)" }, { key: "repeats", label: "每頻率重複次數" },
  { key: "gain_db", label: "增益 (dB)" },
  { key: "channel", label: "RX 通道", kind: "select", options: CHANNELS, show: notIwaveIq },
  IQ_ANTENNA,
  { key: "loops", label: "循環次數 (0 = 持續)" },
];
// 時頻圖版影像的固定規格，與 device.py 一致
const STFT = { rate_hz: 61.44e6, hop: 268, hop_us: 268 / 61.44, bins: 416, bin_khz: 120 };
const STFT_SPECS = [
  STFT_MODE,
  { key: "freqs_mhz", label: "中心頻率 MHz（逗號分隔多個）", kind: "list", cls: "full" },
  { key: "channel", label: "天線", kind: "select", options: CHANNELS, help: "stft_antenna" },
  { key: "gain_db", label: "增益 (dB)" },
  { key: "duration_ms", label: "擷取長度 (ms)", help: "stft_duration" }, { key: "repeats", label: "每頻率重複次數" },
  { key: "bandwidth_mhz", label: "頻寬 (MHz)", help: "stft_bandwidth" },
  { key: "loops", label: "循環次數 (0 = 持續)" },
];
const GRID_MHZ = Array.from({ length: 119 }, (_, i) => 75 + 50 * i);

function sweepCalc(f) {
  if (!(f.start_mhz < f.stop_mhz)) return "▲ 起始頻率必須小於終止頻率";
  const points = state.info?.iwave?.fft_points ?? 1024;
  const grid = `61.44 MS/s · ${points} 點 FFT · 每點 ${fx(61440 / points, 0)} kHz`;
  const steps = Math.ceil((f.stop_mhz - f.start_mhz) / f.usable_bw_mhz);
  if (f.mode === "iwave") {
    if (f.start_mhz < 70 || f.stop_mhz > 6000) return "▲ iWaveRx 範圍需在 70–6000 MHz";
    return `iWaveRx · 約 ${steps} 步 · 每步可用 ${f.usable_bw_mhz} MHz\n${grid}`;
  }
  if (f.mode === "quick") {
    const los = GRID_MHZ.filter((lo) => lo + 25 > f.start_mhz && lo - 25 < f.stop_mhz);
    if (f.start_mhz < 50 || f.stop_mhz > 6000 || !los.length) return "▲ quick tune 範圍需在 50–6000 MHz";
    return `quick tune · ${los.length} 個 LO（${los[0]}–${los.at(-1)} MHz）\n${grid} · RF 頻寬 50 MHz`;
  }
  const need = 2 * (70 - f.start_mhz) + 1;
  const warn = f.usable_bw_mhz < need ? `\n▲ 從 ${f.start_mhz} MHz 起，每步可用頻寬至少需 ${need} MHz` : "";
  const bw = Math.min(56, f.usable_bw_mhz * 1.25);
  return `一般 sweep_plan · 約 ${steps} 步 · 每步可用 ${f.usable_bw_mhz} MHz\n${grid} · RF 頻寬 ${fx(bw, 1)} MHz${warn}`;
}

const iqAntennaName = (antenna) => antenna === 0 || antenna === 1 ? `只有 RX${antenna + 1}` : "RX1 + RX2";
/** iWaveRx IQ 的位元數：只收一支時新版 libbladeRF 自動用 16 位元，兩支一律 8 位元（USB 頻寬不夠兩支都用 16 位元）。 */
const iqBits = (antenna) => antenna !== 2 && state.info?.iwave?.iq_16bit !== false ? 16 : 8;
const iqBitsNote = (antenna) => iqBits(antenna) === 16 ? "16 位元（ADC 12 位元全保留）"
  : antenna === 2 ? "8 位元（兩支同時收，USB 頻寬不夠 16 位元）" : "8 位元（這版 libbladeRF 不支援 16 位元）";

function iqCalc(f) {
  const iwave = f.tune === "iwave";
  const rate = f.sample_rate_msps * 1e6;
  const n = iwave ? Math.floor(rate * f.duration_ms / 1000)
    : Math.max(1, Math.floor(rate * f.duration_ms / 1000 / 8192)) * 8192;
  const k = f.freqs_mhz.length * f.repeats;
  // iWaveRx 兩支天線各 8 位元 I、Q 共 4 位元組，一支 16 位元也是 4 位元組；一般方式單天線 16 位元 4 位元組
  const bytes = iwave ? (f.antenna === 2 ? 4 : iqBits(f.antenna) / 4) : 4;
  return (iwave ? `${f.sample_rate_msps} MS/s · ${iqAntennaName(f.antenna)} · ${iqBitsNote(f.antenna)}\n` : "") + `每次 ${n.toLocaleString()} 樣本 = ${fx(n / rate * 1e3, 2)} ms · ${fx(n * bytes / 1e6, 2)} MB\n` +
    `每循環 ${f.freqs_mhz.length} 頻率 × ${f.repeats} 次 = ${k} 次擷取 · ${fx(k * n * bytes / 1e6, 1)} MB` + (iwave ? iwaveBandwidthWarning(f) : "");
}

const stftFrames = (f) => Math.max(1, Math.round(f.duration_ms * 1e3 / STFT.hop_us));
function stftCalc(f) {
  const frames = stftFrames(f), k = f.freqs_mhz.length * f.repeats, mb = frames * STFT.bins * 2 / 1e6;
  return `61.44 MS/s · ${STFT.bins} 格 × ${STFT.bin_khz} kHz = 中心 ±${fx(STFT.bins * STFT.bin_khz / 2e3, 2)} MHz\n` +
    `每次 ${frames.toLocaleString()} 個 frame = ${fx(frames * STFT.hop_us / 1e3, 2)} ms · ${fx(mb, 2)} MB\n` +
    `每循環 ${f.freqs_mhz.length} 頻率 × ${f.repeats} 次 = ${k} 次擷取 · ${fx(k * mb, 1)} MB`;
}

function renderForms() {
  const busy = state.running;
  const rerender = (key, spec) => {
    writeStorage(key, state[key]);
    if (spec.rerender) renderForms(); else updateCalc();
  };
  renderFields($("#sweep-form"), SWEEP_SPECS, state.sweepForm, (s) => rerender("sweepForm", s), busy);
  renderFields($("#iq-form"), IQ_SPECS, state.iqForm, (s) => rerender("iqForm", s), busy);
  renderFields($("#stft-form"), STFT_SPECS, state.stftForm, (s) => rerender("stftForm", s), busy);
  renderFields($("#wifi-form"), WIFI_SPECS, state.wifiForm, (s) => rerender("wifiForm", s), busy);
  renderRecordForm();
  renderIqrecForm();
  renderTxForm();
  if (state.page === "lab") renderLabCalc();
  updateCalc();
  for (const [id, type] of [["#sweep-start", "sweep"], ["#iq-start", "iq"], ["#stft-start", "stft"], ["#wifi-start", "decode"], ["#chain-start", "chain"]])
    $(id).disabled = busy || !state.serial || Boolean(lentTo()) || !canRun(type);
  renderStops();
}

function renderStops() {
  $$("[data-stop]").forEach((b) => { b.disabled = !state.running || state.status?.stopping; });
  const yolo = !state.running && yoloActive();   // 上方列的停止也管 YOLO
  $("#top-stop").hidden = !state.running && !yolo;
  if (yolo) $("#top-stop").disabled = false;
}

function updateCalc() {
  $("#sweep-calc").textContent = sweepCalc(state.sweepForm);
  $("#iq-calc").textContent = iqCalc(state.iqForm);
  $("#stft-calc").textContent = stftCalc(state.stftForm);
  $("#wifi-calc").textContent = wifiCalc(state.wifiForm);
  renderWifiLimit();
}

function sweepChain() {
  const f = state.sweepForm;
  const count = Math.max(0, Math.round(f.count));
  return {
    chain: { loops: count ? 1 : 0, continue_on_error: false, steps: [{
      type: "sweep", enabled: true, mode: f.mode, channel: f.channel,
      start_mhz: f.start_mhz, stop_mhz: f.stop_mhz, gain_db: f.gain_db, dwell_us: f.dwell_us,
      usable_bw_mhz: f.usable_bw_mhz, sweeps: count || 10 }] },
    label: `${f.start_mhz}–${f.stop_mhz} MHz · ${METHOD_NAMES[f.mode]}`,
  };
}

function iqChain() {
  const f = state.iqForm;
  return {
    chain: { loops: Math.max(0, Math.round(f.loops)), continue_on_error: false, steps: [{
      type: "iq", enabled: true, channel: f.channel, antenna: f.antenna, freqs_mhz: f.freqs_mhz, sample_rate_msps: f.sample_rate_msps,
      bandwidth_mhz: f.bandwidth_mhz, gain_db: f.gain_db, duration_ms: f.duration_ms, repeats: f.repeats,
      tune: f.tune }] },
    label: `${f.freqs_mhz.join(", ")} MHz · ${f.sample_rate_msps} MS/s · ${METHOD_NAMES[f.tune]}`,
  };
}

function stftChain() {
  const { loops, ...step } = state.stftForm;
  return {
    chain: { loops: Math.max(0, Math.round(loops)), continue_on_error: false, steps: [{ type: "stft", enabled: true, ...step }] },
    label: `${step.freqs_mhz.join(", ")} MHz · RX${step.channel + 1} · ${step.duration_ms} ms · ${METHOD_NAMES[step.tune]}`,
  };
}

async function start(chain, source, label, more = {}) {
  if (!state.serial) throw new Error("請先在「版本管理」連接裝置");
  const status = await device("start", { chain, source, label, ...more });
  resetPlots();
  applyStatus(status);
}

// ── 任務串編輯器 ────────────────────────────────────────
const NEW_STEP = {
  iq: { type: "iq", enabled: true, channel: 0, antenna: 2, freqs_mhz: [2440], sample_rate_msps: 61.44,
    bandwidth_mhz: 56, gain_db: 40, duration_ms: 15, repeats: 1, tune: "normal" },
  stft: { type: "stft", enabled: true, channel: 0, freqs_mhz: [2440], bandwidth_mhz: 56, gain_db: 40,
    duration_ms: 15.33, repeats: 1, tune: "iwave" },
  sweep: { type: "sweep", enabled: true, mode: "quick", channel: 0, start_mhz: 2400, stop_mhz: 2500,
    gain_db: 40, dwell_us: 100, sweeps: 5, usable_bw_mhz: 40 },
  decode: { type: "decode", enabled: true, band: "2.4", wifi_channels: [6], dsss: true, ofdm: true, dji: false,
    channel: 0, bandwidth_mhz: 56, gain_db: 30, dwell_ms: 500, wifi_shift: WIFI_SHIFT, ofdm_shift: OFDM_SHIFT, repeats: 1 },
  wait: { type: "wait", enabled: true, duration_ms: 100 },
};
/** 新步驟用這片裝置能用的第一種方式。 */
function newStep(type) {
  const step = structuredClone(NEW_STEP[type]);
  if (type === "sweep") SWEEP_MODE.set(step, (usableOptions(sweepModes())[0] || sweepModes()[0])[0]);
  if (type === "iq") IQ_MODE.set(step, usableOptions(iqModes())[0][0]);
  if (INHERITING.has(type)) step.inherit = true;
  return step;
}
const methodOf = (s) => ({ sweep: s.mode, iq: s.tune, stft: s.tune || "iwave", decode: "iwave", record: s.tune || "iwave" })[s.type] ?? null;
const isIwave = (s) => methodOf(s) === "iwave";
const isQuick = (s) => methodOf(s) === "quick";
/** 把方式套用到一個步驟；method 是 iwave、quick 或 normal。 */
function setMethod(s, method) {
  if (s.type === "sweep") SWEEP_MODE.set(s, method === "normal" ? "plan" : method);
  if (s.type === "iq") IQ_MODE.set(s, method);
  if (s.type === "stft") s.tune = method;
}
const STEP_SPECS = {
  iq: [
    { ...IQ_MODE, hint: null, cls: "" },
    { key: "freqs_mhz", label: "中心頻率 MHz（逗號分隔）", kind: "list", cls: "wide" },
    { key: "sample_rate_msps", label: "取樣率 MS/s", show: notIwaveIq },
    IQ_RATE,
    { key: "bandwidth_mhz", label: "頻寬 MHz" },
    { key: "duration_ms", label: "擷取長度 ms" }, { key: "repeats", label: "重複次數" },
    { key: "gain_db", label: "增益 dB" },
    { key: "channel", label: "通道", kind: "select", options: CHANNELS, show: notIwaveIq },
    IQ_ANTENNA,
  ],
  stft: [
    { ...STFT_MODE, hint: null, cls: "" },
    { key: "freqs_mhz", label: "中心頻率 MHz（逗號分隔）", kind: "list", cls: "wide" },
    { key: "channel", label: "天線", kind: "select", options: CHANNELS, help: "stft_antenna" },
    { key: "bandwidth_mhz", label: "頻寬 MHz", help: "stft_bandwidth" },
    { key: "duration_ms", label: "擷取長度 ms", help: "stft_duration" }, { key: "repeats", label: "重複次數" },
    { key: "gain_db", label: "增益 dB" },
  ],
  sweep: [
    { ...SWEEP_MODE, hint: null, cls: "" },
    { key: "start_mhz", label: "起始 MHz" }, { key: "stop_mhz", label: "終止 MHz" },
    { key: "sweeps", label: "掃描次數" }, { key: "dwell_us", label: "dwell µs" },
    { key: "gain_db", label: "增益 dB" }, { key: "channel", label: "通道", kind: "select", options: CHANNELS },
    { key: "usable_bw_mhz", label: "每步可用頻寬 MHz", show: (s) => s.mode !== "quick" },
  ],
  decode: [...DECODE_FIELDS.map((f) => ({ ...f, cls: f.cls ? "wide" : "" })), { key: "repeats", label: "重複次數", help: "decode_repeats" }],
  wait: [{ key: "duration_ms", label: "等待 ms", help: "wait_ms" }],
};

// ── 接收環境：複合任務共用的接收設定（欄位與 receive.py 相同） ──
const INHERITING = new Set(["iq", "stft", "sweep", "decode"]);
const INHERITED_FIELDS = new Set(["mode", "tune", "channel", "antenna", "gain_db", "sample_rate_msps", "bandwidth_mhz"]);
const environmentModes = () => {
  const iwave = state.info?.iwave;
  return [["iwave", METHOD_NAMES.iwave, state.info && !iwave?.supported ? iwave?.mismatch || "目前不支援" : ""], ["quick", "quick tune 換頻"], ["normal", "一般換頻"]];
};
const ENVIRONMENT_SPECS = [
  { key: "mode", label: "接收模式", kind: "select", cls: "full", help: "env_mode", options: environmentModes, rerender: true, set: (env, mode) => setEnvironmentMode(env, mode) },
  { key: "channel", label: "天線", kind: "select", options: CHANNELS, help: "env_channel" },
  { key: "gain_db", label: "增益 (dB)" },
  { key: "sample_rate_msps", label: "取樣率 (MS/s)", kind: "select", options: iqRateOptions, show: (env) => env.mode === "iwave", help: "env_rate" },
  { key: "sample_rate_msps", label: "取樣率 (MS/s)", show: (env) => env.mode !== "iwave", help: "env_rate" },
  { key: "bandwidth_mhz", label: "類比頻寬 (MHz)", help: "env_bandwidth" },
];
const bufferOptions = () => state.bufferSizes.map((size) => [size, size.toLocaleString()]);
const STREAM_SPECS = [
  { key: "num_buffers", label: "緩衝區個數" },
  { key: "buffer_size", label: "緩衝區大小（樣本）", kind: "select", options: bufferOptions },
  { key: "num_transfers", label: "USB 同時傳輸數" },
  { key: "timeout_ms", label: "接收逾時 (ms)" },
  { key: "settle_ms", label: "一般換頻穩定時間 (ms)" },
  { key: "quick_settle_ms", label: "quick tune 穩定時間 (ms)" },
  { key: "gain_settle_ms", label: "改增益穩定時間 (ms)" },
];
for (const spec of STREAM_SPECS) spec.help = `stream.${spec.key}`;

function setEnvironmentMode(env, mode) {
  env.mode = mode;
  if (mode === "iwave" ? ![76.8, 61.44].includes(env.sample_rate_msps) : env.sample_rate_msps > 61.44) env.sample_rate_msps = 61.44;
}
/** 把接收環境填進沿用的步驟；伺服器執行前也會照做一次，這裡讓畫面上看到的就是實際的設定。 */
function applyEnvironment(chain) {
  const env = chain.rx;
  for (const step of chain.steps) {
    if (!step.inherit || !INHERITING.has(step.type)) continue;
    Object.assign(step, { channel: env.channel, gain_db: env.gain_db });
    if (step.type === "sweep") { SWEEP_MODE.set(step, env.mode === "normal" ? "plan" : env.mode); continue; }
    step.bandwidth_mhz = env.bandwidth_mhz;
    if (step.type === "iq") Object.assign(step, { tune: env.mode, sample_rate_msps: env.sample_rate_msps, antenna: env.channel });
    if (step.type === "stft") step.tune = env.mode;
  }
}
function renderEnvironment() {
  const chain = state.chain, busy = state.running || !chain;
  const env = chain?.rx || state.environment;
  if (!env) return;
  const update = (spec) => chainChanged(spec.rerender || !STREAM_SPECS.includes(spec));
  renderFields($("#env-form"), ENVIRONMENT_SPECS, env, update, busy);
  renderFields($("#env-stream"), STREAM_SPECS, env, update, busy);
  $("#env-all").disabled = busy || !chain.steps.some((s) => INHERITING.has(s.type) && !s.inherit);
  $("#env-stream-default").disabled = busy;
  const able = chain?.steps.filter((s) => INHERITING.has(s.type)) || [], following = able.filter((s) => s.inherit).length;
  $("#env-note").textContent = able.length ? `${following} / ${able.length} 個步驟沿用` + (following ? "" : "：改這裡不會影響任何步驟，請按「全部步驟沿用」或在步驟內勾選") : "";
  $("#env-note").classList.toggle("warn", able.length > 0 && !following);
  const steps = chain?.steps.filter((s) => s.enabled && INHERITING.has(s.type)) || [];
  $("#env-stream-note").textContent = steps.length && steps.every(isIwave)
    ? "目前的步驟都用 iWaveRx，它自己管理緩衝區與穩定時間，所以這裡只有接收逾時會影響 FPGA 時頻圖，其餘不影響。"
    : "用於 quick tune 與一般換頻的步驟；iWaveRx 的步驟自己管理，不看這些。";
}
function bindEnvironment() {
  $("#env-all").onclick = () => {
    for (const step of state.chain.steps) if (INHERITING.has(step.type)) step.inherit = true;
    chainChanged(true);
  };
  $("#env-stream-default").onclick = () => {
    for (const { key } of STREAM_SPECS) state.chain.rx[key] = state.environment[key];
    chainChanged(true);
  };
}

const STEP_NAMES = { iq: "IQ 擷取", stft: "STFT 時頻圖", sweep: "Sweep", decode: "解碼", record: "錄製", transmit: "發射", wait: "等待" };

function stepSummary(s) {
  if (!s) return "";
  if (s.type === "transmit") return `${s.centre_mhz ?? s.only_mhz ?? "錄製時的頻率"}${s.centre_mhz ?? s.only_mhz ? " MHz" : ""} · TX${s.channel + 1} · ${s.gain_db} dB · ${s.repeats ? `${s.repeats} 次` : "一直重複"}`;
  const antenna = s.type === "iq" && isIwave(s) ? iqAntennaName(s.antenna) : s.channel === 2 ? "RX1 + RX2" : `RX${s.channel + 1}`;
  if (s.type === "record") return `${s.entries.map((e) => `${e.centre_mhz} MHz (${e.gain_db} dB)`).join(" → ")} · ${s.sample_rate_msps ?? 76.8} MS/s · ${s.duration_s} s · ${antenna}`;
  if (s.type === "decode") {
    const kinds = ["dsss", "ofdm", "dji"].filter((k) => s[k]).join("+").toUpperCase();
    return `${s.band} GHz · ch ${s.wifi_channels.join("/") || "—"} · ${kinds} · BW ${s.bandwidth_mhz ?? 56} MHz · ${s.dwell_ms} ms × ${s.repeats} · ${s.gain_db} dB · ${antenna}${shiftNote(s)}`;
  }
  if (s.type === "iq") {
    return `${s.freqs_mhz.join(", ")} MHz · ${s.sample_rate_msps} MS/s · BW ${s.bandwidth_mhz} MHz · ` +
      `${s.duration_ms} ms × ${s.repeats} · ${s.gain_db} dB · ${antenna}`;
  }
  if (s.type === "stft") {
    return `${s.freqs_mhz.join(", ")} MHz · BW ${s.bandwidth_mhz} MHz · ${s.duration_ms} ms × ${s.repeats} · ${s.gain_db} dB · ${antenna}`;
  }
  if (s.type === "sweep") {
    return `${s.start_mhz}–${s.stop_mhz} MHz · ×${s.sweeps} · dwell ${s.dwell_us} µs · ${s.gain_db} dB · ${antenna}` +
      (s.mode === "quick" ? "" : ` · 可用 ${s.usable_bw_mhz} MHz`);
  }
  return `${s.duration_ms} ms`;
}

const liveChain = () => state.status?.chain || state.chain;
function stepLabel(index, chain = liveChain()) {
  if (index < 0) return "整體";
  const step = chain?.steps[index];
  return step ? `${index + 1}. ${STEP_NAMES[step.type]}` : `${index + 1}`;
}

function chainChanged(rerender) {
  applyEnvironment(state.chain);
  if (state.serial) writeStorage("chain." + state.serial, { chain: state.chain });
  if (rerender) renderChain();
  else renderChainWarning();
}

// 一般 sweep_plan 會占用 fastlock profile 並清掉 quick tune；quick tune 預載又讓 plan 過期。
// 兩者混用（或有多組不同的一般 sweep），每個循環都要重做好幾秒的規劃／預載。
function chainWarning(steps) {
  const on = steps.filter((s) => s.enabled);
  const iwave = on.filter(isIwave);
  const legacy = on.filter((s) => s.type !== "wait" && !isIwave(s));
  const general = on.filter((s) => s.mode === "plan" && s.type === "sweep");
  const quick = on.filter(isQuick);
  const names = (list) => list.map((s) => steps.indexOf(s) + 1).join("、");
  const unsupported = on.filter((s) => !canRun(s.type));
  if (unsupported.length) {
    return `步驟 ${names(unsupported)}（${[...new Set(unsupported.map((s) => STEP_NAMES[s.type]))].join("、")}）` +
      "在目前的 FPGA 影像與 libbladeRF 上不能執行，請停用或刪除。";
  }
  const missing = state.info?.quick_sweep === false ? quick.filter((s) => s.type === "sweep") : [];
  if (missing.length) {
    return `步驟 ${names(missing)} 用 quick tune sweep，這版 libbladeRF 已經沒有這個呼叫，無法執行。請改成 iWaveRx 或 sweep_plan。`;
  }
  if (iwave.length && legacy.length) {
    return `步驟 ${names(iwave)} 走 iWaveRx，步驟 ${names(legacy)} 走一般 libbladeRF：每次輪替都要重新接手 RX、重設參數並重新規劃，` +
      "量到的是含切換的時間。要避免請按「全部使用 iWaveRx」。";
  }
  if (general.length && quick.length) {
    return `步驟 ${names(general)} 是一般 sweep_plan，與 quick tune 步驟 ${names(quick)} ` +
      "共用 fastlock profile：每個循環都要重新規劃 sweep 並重新預載 quick tune。" +
      (state.info?.quick_sweep === false ? "按「全部使用 iWaveRx」即可避免。"
        : "按「全部使用 quick tune」即可避免；quick sweep 只差增益時會沿用同一個 plan。");
  }
  const keys = new Set(general.map((s) => [s.channel, s.start_mhz, s.stop_mhz, s.dwell_us, s.usable_bw_mhz].join()));
  if (keys.size > 1) {
    return `一般 sweep_plan 步驟 ${names(general)} 的通道、頻率範圍、dwell 或可用頻寬不同，` +
      "每次輪到都要重新規劃。只差增益的步驟會沿用同一個 plan。";
  }
  return "";
}

function renderChainWarning() {
  $("#chain-warning").textContent = state.chain ? chainWarning(state.chain.steps) : "";
  const steps = state.chain?.steps || [];
  const on = steps.filter((s) => s.enabled);
  $("#chain-summary").textContent = steps.length
    ? `${on.length} / ${steps.length} 個步驟啟用 · iWaveRx ${on.filter(isIwave).length} 個` : "";
}

/** 新增步驟與「全部使用…」按鈕：做不到的留著但不能按，滑鼠停留看原因。 */
function renderChainButtons() {
  const off = state.running || !state.chain, info = state.info;
  const bulk = {
    quick: info?.quick_sweep === false && !info.iwave?.stft ? "這版 libbladeRF 沒有 quick tune sweep" : "",   // 時頻圖版沒有 sweep，不受影響
    iwave: info && !info.iwave?.supported ? info.iwave?.mismatch || "目前的影像或 libbladeRF 不支援 iWaveRx" : "",
  };
  for (const button of $$("[data-add], [data-bulk]")) {
    const why = button.dataset.add ? whyNot(button.dataset.add) : bulk[button.dataset.bulk] || "";
    button.disabled = off || Boolean(why);
    button.classList.toggle("unsupported", Boolean(why));
    button.title = why ? `目前不支援：${why}` : "";
  }
}

function renderChain() {
  const chain = state.chain;
  const busy = state.running;
  renderChainButtons();
  renderEnvironment();
  $$("#chain-loops, #chain-continue, #preset-load, [data-act=load-default], [data-act=import]")
    .forEach((n) => { n.disabled = busy || !chain; });
  if (!chain) {
    $("#steps").replaceChildren(el("div", { className: "empty" }, "連接裝置後可編輯任務串"));
    renderChainWarning();
    return;
  }
  $("#chain-loops").value = chain.loops;
  $("#chain-continue").checked = chain.continue_on_error;
  const activeChain = state.running && state.source === "chain";
  $("#steps").replaceChildren(...(chain.steps.length ? chain.steps.map((step, index) => {
    const body = el("div", { className: "tb" });
    const inherits = step.inherit && INHERITING.has(step.type);
    const specs = STEP_SPECS[step.type].filter((spec) => !inherits || !INHERITED_FIELDS.has(spec.key));
    if (INHERITING.has(step.type)) specs.unshift({ key: "inherit", label: "沿用接收環境", kind: "check", help: "step_inherit", rerender: true, get: (s) => Boolean(s.inherit) });
    renderFields(body, specs, step, (spec) => chainChanged(spec.rerender), busy);
    const enabled = el("input", { type: "checkbox", checked: step.enabled, disabled: busy, ariaLabel: "啟用",
      onchange: () => { step.enabled = enabled.checked; chainChanged(true); } });
    withHelp(enabled, "chain/enabled");
    const move = (delta) => () => {
      const [item] = chain.steps.splice(index, 1);
      chain.steps.splice(index + delta, 0, item);
      chainChanged(true);
    };
    const button = (text, title, onclick, disabled = false) =>
      el("button", { className: "btn sm", title, onclick, disabled: disabled || busy }, text);
    const running = activeChain && index === state.activeStep;
    const why = whyNot(step.type);
    if (why) { body.inert = true; body.title = why; }
    return el("div", { className: `task${step.enabled ? "" : " off"}${running ? " running" : ""}${why ? " cannot" : ""}` },
      el("div", { className: "th" }, enabled,
        el("span", { className: `badge ${step.type}` }, STEP_NAMES[step.type]),
        methodOf(step) ? el("span", { className: "badge qt" }, METHOD_NAMES[methodOf(step)]) : null,
        INHERITING.has(step.type) && !inherits ? withHelp(el("span", { className: "badge own" }, "自訂接收"), "field/step_inherit") : null,
        why ? el("span", { className: "badge no", title: why }, "目前不支援") : null,
        el("b", {}, `#${index + 1}`),
        el("span", { className: "sum", title: stepSummary(step) }, stepSummary(step)),
        button("↑", "上移", move(-1), index === 0),
        button("↓", "下移", move(1), index === chain.steps.length - 1),
        button("⧉", "複製", () => { chain.steps.splice(index + 1, 0, structuredClone(step)); chainChanged(true); }),
        button("✕", "刪除", () => { chain.steps.splice(index, 1); chainChanged(true); })),
      body);
  }) : [el("div", { className: "empty" }, "尚無任務，請由左側新增步驟")]));
  renderChainWarning();
}

/** 之前存的任務串沒有接收環境：補上預設值，各步驟維持自己的設定。 */
const withEnvironment = (chain) => ({ ...chain, rx: { ...structuredClone(state.environment || {}), ...chain.rx } });

function useChain(chain) {
  if (!state.serial) throw new Error("請先連接裝置");
  if (state.running) throw new Error("任務執行中，請先停止");
  if (!chain || !Array.isArray(chain.steps) || !chain.steps.every((s) => NEW_STEP[s?.type])) {
    throw new Error("不是有效的任務串");
  }
  state.chain = withEnvironment({
    loops: Number(chain.loops) || 0,
    continue_on_error: Boolean(chain.continue_on_error),
    steps: chain.steps.map((s) => {
      const merged = { ...structuredClone(NEW_STEP[s.type]), ...structuredClone(s) };
      if ((s.type === "iq" || s.type === "stft") && !Array.isArray(merged.freqs_mhz)) merged.freqs_mhz = [];
      if (s.type === "decode" && !Array.isArray(merged.wifi_channels)) merged.wifi_channels = [];
      if (s.type === "decode") updateDecodeStep(merged);
      return merged;
    }),
    ...(chain.rx ? { rx: chain.rx } : {}),
  });
  chainChanged(true);
}

async function refreshPresets(data) {
  data = data || await api("/api/presets");
  if (data.default) Object.assign(state, { defaultChain: data.default, defaultIwaveChain: data.default_iwave,
    defaultStftChain: data.default_stft, bands: data.bands,
    environment: data.environment, bufferSizes: data.buffer_sizes });
  if (data.default) updateDecodeStep(state.wifiForm);
  state.presets = data.presets;
  const names = Object.keys(data.presets);
  const select = $("#preset-select");
  const current = select.value;
  select.replaceChildren(...(names.length ? names.map((n) => el("option", { value: n }, n))
    : [el("option", { value: "" }, "（尚未儲存）")]));
  if (names.includes(current)) select.value = current;
}

// ── 頻譜與瀑布圖 ────────────────────────────────────────
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const PAD = { left: 44, right: 10, top: 10, bottom: 20 };

function prepare(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth || 600, height = Number(canvas.dataset.height ||= canvas.getAttribute("height"));
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  canvas.style.height = height + "px";
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  return { ctx, width, height };
}

function niceStep(span, count) {
  const raw = span / count, base = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 5, 10].map((m) => m * base).find((s) => s >= raw);
}

function plotRange() {
  const s = state.sweep;
  return s ? [s.left_hz, s.left_hz + s.points * s.width_hz] : [0, 1];
}

const TRACE_COLORS = { avg: "--accent", max: "--orange", hold: "--ok" };
function drawSpectrum() {
  if (state.page !== "sweep") return;
  const { ctx, width, height } = prepare($("#spectrum"));
  const w = width - PAD.left - PAD.right, h = height - PAD.top - PAD.bottom;
  const { ymin, ymax } = settings;
  const y = (db) => PAD.top + h * (1 - (db - ymin) / (ymax - ymin));
  ctx.font = "11px ui-monospace, monospace";
  ctx.lineWidth = 1;
  ctx.fillStyle = css("--muted");
  ctx.strokeStyle = css("--grid");
  const line = (x1, y1, x2, y2) => { ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke(); };
  const ystep = niceStep(Math.max(1, ymax - ymin), 6);
  for (let db = Math.ceil(ymin / ystep) * ystep; db <= ymax; db += ystep) {
    line(PAD.left, y(db), width - PAD.right, y(db));
    ctx.textAlign = "right";
    ctx.fillText(db, PAD.left - 4, y(db) + 4);
  }
  if (!state.sweep) {
    ctx.textAlign = "center";
    ctx.fillText("尚無 sweep 資料", width / 2, height / 2);
    return;
  }
  const [lo, hi] = plotRange();
  const x = (hz) => PAD.left + w * (hz - lo) / (hi - lo);
  const xstep = niceStep((hi - lo) / 1e6, Math.max(3, w / 90)) * 1e6;
  ctx.textAlign = "center";
  for (let f = Math.ceil(lo / xstep) * xstep; f <= hi; f += xstep) {
    line(x(f), PAD.top, x(f), PAD.top + h);
    ctx.fillText(+(f / 1e6).toFixed(3), x(f), height - 5);
  }
  ctx.save();
  ctx.beginPath();
  ctx.rect(PAD.left, PAD.top, w, h);
  ctx.clip();
  for (const name of ["hold", "max", "avg"]) {
    if (!$(`[data-trace=${name}]`).checked) continue;
    ctx.strokeStyle = css(TRACE_COLORS[name]);
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    state.sweep.data[name].forEach((code, i) => {
      const px = x(state.sweep.left_hz + (i + 0.5) * state.sweep.width_hz);
      if (i) ctx.lineTo(px, y(toDb(code))); else ctx.moveTo(px, y(toDb(code)));
    });
    ctx.stroke();
  }
  if (state.drag) {
    ctx.fillStyle = "rgba(255,255,255,.12)";
    ctx.fillRect(state.drag.from, PAD.top, state.drag.to - state.drag.from, h);
  }
  if (state.hover != null) {
    ctx.strokeStyle = css("--muted");
    ctx.lineWidth = 1;
    line(state.hover, PAD.top, state.hover, PAD.top + h);
  }
  ctx.restore();
}

const WATERFALL_ROWS = 200;
function drawWaterfall() {
  if (state.page !== "sweep") return;
  const canvas = $("#waterfall");
  const rows = state.waterfall;
  const cols = rows.length ? rows[0].length : 1;
  canvas.width = cols;
  canvas.height = WATERFALL_ROWS;
  canvas.style.height = WATERFALL_ROWS + "px";
  canvas.style.paddingLeft = PAD.left + "px";
  canvas.style.paddingRight = PAD.right + "px";
  const ctx = canvas.getContext("2d");
  const image = ctx.createImageData(cols, WATERFALL_ROWS);
  rows.forEach((row, r) => row.forEach((code, c) => image.data.set([...lut[code], 255], (r * cols + c) * 4)));
  ctx.putImageData(image, 0, 0);
}

function findPeaks(codes, sweep, count = 5) {
  const order = Array.from(codes.keys()).sort((a, b) => codes[b] - codes[a]);
  const gap = Math.max(3, codes.length / 50);
  const picked = [];
  for (const i of order) {
    if (picked.every((j) => Math.abs(i - j) > gap)) picked.push(i);
    if (picked.length >= count) break;
  }
  return picked.map((i) => `${((sweep.left_hz + (i + 0.5) * sweep.width_hz) / 1e6).toFixed(2)} MHz ${toDb(codes[i]).toFixed(1)} dB`);
}

function updateSweep(sweep) {
  sweep.data = { avg: decode(sweep.avg), max: decode(sweep.max), hold: decode(sweep.hold) };
  state.sweep = sweep;
  state.sweepSince = sweep.seq;
  const key = [sweep.step, sweep.left_hz, sweep.width_hz, sweep.points].join();
  if (key !== state.waterfallKey) { state.waterfall = []; state.waterfallKey = key; }
  state.waterfall.unshift(sweep.data.avg);
  state.waterfall.length = Math.min(state.waterfall.length, WATERFALL_ROWS);
  const flag = !sweep.flags && sweep.ok ? "" : ` · ${sweep.ok ? "提示" : "▲ 資料不完整"}：${sweep.flag_names.join("、") || "步進數不足"}`;
  const meta = $("#sweep-meta");
  meta.hidden = false;
  meta.textContent = `#${sweep.seq} · ${stepLabel(sweep.step)} · RX${sweep.channel + 1} · ` +
    `${METHOD_NAMES[sweep.mode]} · ` +
    `${(sweep.left_hz / 1e6).toFixed(1)}–${((sweep.left_hz + sweep.points * sweep.width_hz) / 1e6).toFixed(1)} MHz · ` +
    `每點 ${(sweep.width_hz / 1e3).toFixed(0)} kHz${flag}`;
  $("#peak-list").textContent = findPeaks(sweep.data.max, sweep).join("  ·  ");
  drawSpectrum();
  drawWaterfall();
}

function setView(view) {
  state.view = view;
  state.sweepSince = 0;   // 停止中也要重新取得放大後的資料
  state.waterfall = [];
}

function spectrumEvents() {
  const canvas = $("#spectrum");
  const hzAt = (px) => {
    const [lo, hi] = plotRange();
    return lo + (hi - lo) * (px - PAD.left) / (canvas.clientWidth - PAD.left - PAD.right);
  };
  const clampX = (px) => Math.min(Math.max(px, PAD.left), canvas.clientWidth - PAD.right);
  canvas.onpointerdown = (e) => {
    if (!state.sweep) return;
    canvas.setPointerCapture(e.pointerId);
    state.drag = { from: clampX(e.offsetX), to: clampX(e.offsetX) };
  };
  canvas.onpointermove = (e) => {
    const s = state.sweep;
    if (!s) return;
    state.hover = clampX(e.offsetX);
    if (state.drag) state.drag.to = state.hover;
    const hz = hzAt(state.hover);
    const i = Math.min(s.points - 1, Math.max(0, Math.floor((hz - s.left_hz) / s.width_hz)));
    tooltip(e, `${(hz / 1e6).toFixed(3)} MHz\nAVG  ${toDb(s.data.avg[i]).toFixed(1)} dBFS\n` +
      `MAX  ${toDb(s.data.max[i]).toFixed(1)} dBFS\nhold ${toDb(s.data.hold[i]).toFixed(1)} dBFS`);
    drawSpectrum();
  };
  canvas.onpointerup = () => {
    const drag = state.drag;
    state.drag = null;
    if (drag && Math.abs(drag.to - drag.from) > 5) {
      setView([hzAt(Math.min(drag.from, drag.to)), hzAt(Math.max(drag.from, drag.to))]);
    }
    drawSpectrum();
  };
  canvas.onpointerleave = () => { state.hover = null; tooltip(null); drawSpectrum(); };
  canvas.ondblclick = () => setView(null);
}

// ── IQ 與 STFT 時頻圖 ───────────────────────────────────
/** 一張時頻圖的左緣與寬度（MHz）。IQ 涵蓋整個取樣率；STFT 只有 FPGA 送出的格子，由伺服器給。 */
const frameSpan = (f) => f.source === "stft" ? [f.left_hz / 1e6, f.span_hz / 1e6]
  : [f.freq_mhz - f.sample_rate / 2e6, f.sample_rate / 1e6];
function createIqCard(key) {
  const card = {
    title: el("span"), meta: withHelp(el("span", { className: "muted" }), "iq/meta"),
    line: el("canvas", { className: "line" }), image: el("canvas", { className: "image" }),
    left: el("span"), mid: el("span"), right: el("span"), frame: null,
  };
  card.node = el("div", { className: "iq-card" },
    el("div", { className: "title" }, card.title, card.meta), card.line, card.image,
    el("div", { className: "axis" }, card.left, card.mid, card.right));
  card.image.onpointermove = (e) => {
    const f = card.frame;
    if (!f) return;
    const col = Math.min(f.cols - 1, Math.floor(e.offsetX / card.image.clientWidth * f.cols));
    const row = Math.min(f.rows - 1, Math.floor(e.offsetY / card.image.clientHeight * f.rows));
    const [left, span] = frameSpan(f);
    const mhz = left + (col + 0.5) / f.cols * span;
    tooltip(e, `${mhz.toFixed(3)} MHz\nt = ${((row + 0.5) / f.rows * f.duration_ms).toFixed(2)} ms\n` +
      `${toDb(f.codes[row * f.cols + col]).toFixed(1)} dBFS`);
  };
  card.image.onpointerleave = () => tooltip(null);
  state.iqCards.set(key, card);
  return card;
}

function drawIqCard(card) {
  const f = card.frame;
  paintImage(card.image, f.rows, f.cols, f.codes);
  const canvas = card.line;
  canvas.width = f.cols;
  canvas.height = 60;
  const ctx = canvas.getContext("2d");
  ctx.strokeStyle = css("--accent");
  ctx.beginPath();
  const { ymin, ymax } = settings;
  f.line.forEach((code, i) => {
    const y = 60 - 60 * (toDb(code) - ymin) / (ymax - ymin);
    if (i) ctx.lineTo(i, y); else ctx.moveTo(i, y);
  });
  ctx.stroke();
}

function updateIq(frames, keys) {
  for (const [key, card] of state.iqCards) {
    if (!keys.includes(key)) { card.node.remove(); state.iqCards.delete(key); }
  }
  for (const frame of frames) {
    const card = state.iqCards.get(frame.key) || createIqCard(frame.key);
    const grid = $(frame.source === "stft" ? "#stft-grid" : "#iq-grid");
    grid.querySelector(".empty")?.remove();
    if (!card.node.isConnected) grid.append(card.node);
    card.frame = { ...frame, codes: decode(frame.image), line: decode(frame.spectrum) };
    card.title.textContent = `${stepLabel(frame.step)} · RX${frame.channel + 1} · ${frame.freq_mhz} MHz`;
    card.meta.textContent = `RMS ${frame.rms_dbfs.toFixed(1)} · ${frame.source === "stft" ? "最強一格" : "峰值"} ${frame.peak_dbfs.toFixed(1)} dBFS · 削波 ${frame.clip_pct.toFixed(2)}%`
      + (frame.bits ? ` · ${frame.bits === 12 ? 16 : 8} 位元` : "") + (frame.overrun ? " · 掉樣本" : "");
    card.meta.className = frame.clip_pct > 0.1 || frame.overrun ? "clip" : "muted";
    const [left, span] = frameSpan(frame);
    card.left.textContent = `${left.toFixed(2)} MHz`;
    card.mid.textContent = `↓ ${frame.duration_ms.toFixed(2)} ms`;
    card.right.textContent = `${(left + span).toFixed(2)} MHz`;
    drawIqCard(card);
    state.iqSince = Math.max(state.iqSince, frame.seq);
  }
}

// ── 趨勢圖（自繪折線圖） ────────────────────────────────
function lineChart(canvas, series, { title = "", unit = "", ymax = null, from = null } = {}) {
  if (!canvas._title) {   // 標題用 HTML 而不畫在圖上，才能掛說明
    canvas._title = withHelp(el("span", { className: "ct" }), `chart/${canvas.id}`);
    canvas.before(canvas._title);
  }
  canvas._title.textContent = title;
  const { ctx, width, height } = prepare(canvas);
  const pad = { l: 46, r: 10, t: 26, b: 20 };
  const w = width - pad.l - pad.r, h = height - pad.t - pad.b;
  ctx.font = "11px system-ui, sans-serif";
  ctx.textBaseline = "middle";
  let lx = width - pad.r;
  ctx.textAlign = "right";
  for (const s of [...series].reverse()) {
    ctx.fillStyle = css("--text");
    ctx.fillText(s.name, lx, 10);
    lx -= ctx.measureText(s.name).width + 5;
    ctx.fillStyle = s.color;
    ctx.fillRect(lx - 10, 5, 10, 10);
    lx -= 22;
  }
  const all = series.flatMap((s) => s.points);
  canvas._chart = null;
  if (!all.length) {
    ctx.fillStyle = css("--muted");
    ctx.textAlign = "center";
    ctx.fillText("尚無資料", width / 2, height / 2);
    return;
  }
  const t1 = Math.max(...all.map((p) => p[0]));
  let t0 = Math.max(Math.min(...all.map((p) => p[0])), t1 - settings.window, from ?? -Infinity);
  if (t1 - t0 < 10) t0 = t1 - 10;
  const shown = series.map((s) => ({ ...s, points: s.points.filter((p) => p[0] >= t0) }));
  const values = shown.flatMap((s) => s.points.map((p) => p[1])).filter((v) => v != null && isFinite(v));
  const top = ymax ?? (Math.max(1e-9, ...values) * 1.15);
  const ystep = niceStep(top, 4);
  const yTop = Math.ceil(top / ystep) * ystep;
  const x = (t) => pad.l + w * (t - t0) / (t1 - t0);
  const y = (v) => pad.t + h * (1 - v / yTop);
  ctx.strokeStyle = css("--grid");
  ctx.lineWidth = 1;
  ctx.fillStyle = css("--muted");
  ctx.font = "10.5px ui-monospace, monospace";
  for (let v = 0; v <= yTop + 1e-9; v += ystep) {
    ctx.beginPath(); ctx.moveTo(pad.l, y(v)); ctx.lineTo(width - pad.r, y(v)); ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(+v.toPrecision(4), pad.l - 4, y(v));
  }
  const tstep = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800].find((s) => (t1 - t0) / s <= Math.max(2, w / 110)) || 3600;
  ctx.textAlign = "center";
  for (let t = Math.ceil(t0 / tstep) * tstep; t <= t1; t += tstep) {
    ctx.beginPath(); ctx.moveTo(x(t), pad.t); ctx.lineTo(x(t), pad.t + h); ctx.stroke();
    ctx.fillText(clock(t), x(t), height - 8);
  }
  for (const s of shown) {
    ctx.strokeStyle = s.color;
    ctx.fillStyle = s.color;
    ctx.lineWidth = 1.5;
    // 不同次任務（第 3 欄 run 不同）不連線；同一次任務內間隔超過中位數 4 倍（至少 5 s）也斷開
    const gaps = s.points.slice(1).map((p, i) => p[0] - s.points[i][0]).sort((a, b) => a - b);
    const limit = Math.max(5, 4 * (gaps[Math.floor(gaps.length / 2)] || 0));
    ctx.beginPath();
    s.points.forEach(([t, v, run], i) => {
      const prev = s.points[i - 1];
      if (prev && prev[2] === run && t - prev[0] <= limit) ctx.lineTo(x(t), y(v)); else ctx.moveTo(x(t), y(v));
    });
    ctx.stroke();
    if (s.points.length < 80) s.points.forEach(([t, v]) => { ctx.beginPath(); ctx.arc(x(t), y(v), 2, 0, 7); ctx.fill(); });
  }
  canvas._chart = { t0, t1, l: pad.l, w, unit, series: shown };
}

function chartHover(event) {
  const c = event.target._chart;
  if (!c) { tooltip(null); return; }
  const t = c.t0 + (event.offsetX - c.l) / c.w * (c.t1 - c.t0);
  const lines = [clock(t)];
  for (const s of c.series) {
    let best = null;
    for (const p of s.points) if (!best || Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
    if (best && Math.abs(best[0] - t) < (c.t1 - c.t0) / 20) lines.push(`${s.name}: ${fx(best[1], 2)} ${c.unit}`);
  }
  tooltip(event, lines.join("\n"));
}

function seriesBy(runs, kind, field, from) {
  const groups = new Map();
  for (const r of runs) {
    // 被停止打斷的那次只做了一部分，速度與耗時都不具代表性，不畫
    if (r.kind !== kind || r.partial || r[field] == null || (from && r.t < from)) continue;
    if (!groups.has(r.step)) groups.set(r.step, []);
    groups.get(r.step).push([r.t, r[field], r.run]);
  }
  // 紀錄可能來自不同次的任務，名稱用紀錄本身的類型，不用目前任務串的步驟名稱
  return [...groups].sort((a, b) => a[0] - b[0]).map(([step, points], i) => ({
    name: kind === "cycle" ? "整個循環" : `#${step + 1} ${STEP_NAMES[kind]}`, color: PALETTE[i % PALETTE.length], points }));
}

// ── 統計解析 ────────────────────────────────────────────
function cycleRow(stats) {
  return stats.stages.find((r) => r.step === -1 && r.stage === "整個循環");
}
function prepareMs(stats) {
  const rows = stats.stages.filter((r) => r.step === -1 && r.stage.startsWith("啟動準備"));
  return rows.length ? rows.reduce((a, r) => a + r.total_s, 0) * 1e3 : null;
}
function coreShare(stats) {
  let core = 0, wall = 0;
  for (const [k, s] of Object.entries(stats.steps)) {
    wall += s.avg_wall_ms * s.runs / 1e3;
    core += stats.stages.filter((r) => r.step === Number(k) && CORE_STAGES.has(r.stage)).reduce((a, r) => a + r.total_s, 0);
  }
  return wall > 0 ? core / wall * 100 : null;
}
function elapsed(status) {
  if (!status?.started_at) return null;
  return (status.ended_at ?? Date.now() / 1000) - status.started_at;
}

function sweepTiles(sw, big = true) {
  if (!sw) return [];
  return [
    ["平均 sweep 速度", fx(sw.sweeps_per_s), "sweeps/s", { big }],
    ["穩態掃描速率", sw.run_sweeps_per_s == null ? null : fx(sw.run_sweeps_per_s), "sweeps/s"],
    ["掃描速度", fx(sw.ghz_per_s), "GHz/s"],
    ["每次 sweep (穩態)", sw.run_sweeps_per_s ? ms(1000 / sw.run_sweeps_per_s) : null, "ms"],
    ["累計 sweeps", sw.sweeps],
    ["異常 sweep", sw.bad_sweeps, "", { bad: sw.bad_sweeps > 0 }],
    ["串流錯誤", sw.stream_errors, "", { bad: sw.stream_errors > 0 }],
  ];
}
function iqTiles(iq, big = true) {
  if (!iq) return [];
  return [
    ["IQ 有效速率", fx(iq.effective_msps), "MS/s", { big }],
    ["USB 資料量", fx(iq.usb_mb_s, 1), "MB/s"],
    ["有效接收比例", fx(iq.duty_pct, 1), "%"],
    ["累計資料", fx(iq.mb, 1), "MB"],
    ["掉樣本", iq.overruns, "次", { bad: iq.overruns > 0 }],
  ];
}
function stftTiles(stft, big = true) {
  if (!stft) return [];
  return [
    ["STFT 擷取速度", fx(stft.captures_per_s, 1), "次/s", { big }],
    ["STFT frame 速率", fx(stft.frames_per_s / 1e3, 1), "千個/s"],
    ["STFT 有效接收比例", fx(stft.duty_pct, 1), "%"],
    ["STFT 資料量", fx(stft.stft_mb_s, 1), "MB/s"],
    ["STFT 累計擷取", stft.captures, "次"],
    ["STFT 遺失", stft.lost, "次", { bad: stft.lost > 0 }],
  ];
}
function runTiles(status, stats) {
  const cycle = cycleRow(stats);
  return [
    ["已執行", status?.started_at ? duration(elapsed(status)) : null, ""],
    ["完成循環", status?.started_at ? `${status.cycles_done ?? 0}${status.chain?.loops ? " / " + status.chain.loops : ""}` : null],
    ["平均循環", cycle ? ms(cycle.avg_ms) : null, "ms"],
  ];
}

function stageRows(stages, keep, chain) {
  return stages.filter(keep).map((r) => [stepLabel(r.step, chain),
    { v: r.stage, help: `stage/${r.stage.replace("啟動準備：", "")}` }, r.count, ms(r.last_ms), ms(r.avg_ms),
    ms(r.min_ms), ms(r.p95_ms), ms(r.max_ms), fx(r.total_s, 2)]);
}
const STAGE_HEADERS = ["步驟", "階段", ["次數", "num"], ["最近", "num"], ["平均", "num"], ["最小", "num"],
  ["p95", "num"], ["最大", "num"], ["合計 s", "num"]];

/** 一個步驟（或一類步驟）的錯誤數；這種步驟沒有錯誤計數時是 null。 */
function stepErrors(s) {
  const keys = ["bad_sweeps", "stream_errors", "overruns", "underruns", "lost", "ofdm_dropped", "ofdm_overflow", "ofdm_incomplete", "resync_words"]
    .filter((k) => s[k] != null);
  return keys.length ? keys.reduce((a, k) => a + s[k], 0) : null;
}

/** 各任務分析（即時與歷史共用）。 */
function perTaskRows(chain, stats) {
  const cycle = cycleRow(stats);
  const rows = Object.entries(stats.steps).sort((a, b) => a[0] - b[0]).map(([k, s]) => {
    const i = Number(k);
    const step = chain?.steps[i];
    const stages = stats.stages.filter((r) => r.step === i);
    const core = stages.filter((r) => CORE_STAGES.has(r.stage)).reduce((a, r) => a + r.total_s, 0);
    const wall = s.avg_wall_ms * s.runs / 1e3;
    let main = "—", second = "—", ratio = "—";
    if (s.effective_msps != null) {
      main = `${fx(s.effective_msps)} MS/s`; second = `${fx(s.usb_mb_s, 1)} MB/s`; ratio = `${fx(s.duty_pct, 1)} %`;
    } else if (s.frames_per_s != null) {
      main = `${fx(s.captures_per_s, 1)} 次/s`; second = `${fx(s.stft_mb_s, 1)} MB/s`; ratio = `${fx(s.duty_pct, 1)} %`;
    } else if (s.sweeps_per_s != null) {
      main = `${fx(s.sweeps_per_s)} sweeps/s`; second = `${fx(s.ghz_per_s)} GHz/s`;
      ratio = s.run_sweeps_per_s == null ? "—" : `穩態 ${fx(s.run_sweeps_per_s, 1)}/s`;
    } else if (s.windows_per_s != null) {
      main = `${fx(s.windows_per_s, 0)} 視窗/s`; second = `${fx(s.stream_mb_s, 1)} MB/s`; ratio = `收聽 ${fx(s.listen_pct, 1)} %`;
    }
    const errors = stepErrors(s);
    return [
      stepLabel(i, chain),
      METHOD_NAMES[step && methodOf(step)] || "—",
      { v: stepSummary(step), cls: "wrap" }, s.runs, ms(s.avg_wall_ms), ms(s.last_wall_ms),
      cycle?.avg_ms ? `${fx(s.avg_wall_ms / cycle.avg_ms * 100, 1)} %` : "—",
      main, second, ratio,
      wall > 0 && step?.type !== "wait" ? `${fx(core / wall * 100, 1)} %` : "—",
      step?.type !== "wait" && s.runs ? ms((wall - core) / s.runs * 1e3) : "—",
      errors == null ? "—" : { v: errors, cls: errors ? "bad" : "" },
    ];
  });
  if (cycle) {
    rows.push(Object.assign(["整個循環", "", "", cycle.count, ms(cycle.avg_ms), ms(cycle.last_ms), "100 %",
      `${fx(60000 / cycle.avg_ms, 1)} 循環/分`, "", "", coreShare(stats) == null ? "—" : `${fx(coreShare(stats), 1)} %`, "", ""],
    { rowClass: "sel" }));
  }
  return rows;
}
const PER_TASK_HEADERS = ["步驟", "方式", "設定", ["次數", "num"], ["平均 ms", "num"], ["最近 ms", "num"],
  ["佔循環", "num"], ["主要速度", "num"], ["傳輸 / 頻寬", "num"], ["有效比例", "num"], ["核心時間", "num"],
  ["開銷 ms/次", "num"], ["錯誤", "num"]];

function renderGantt(container, events, chain) {
  const key = JSON.stringify(events || []);   // 沒變就不重畫，滑鼠提示才不會卡住
  if (container._key === key) return;
  container._key = key;
  if (!events?.length) {
    container.replaceChildren(el("div", { className: "empty" }, "完成一個循環後顯示"));
    return;
  }
  const total = Math.max(...events.map((e) => e.start_ms + e.ms));
  const groups = new Map();
  for (const e of events) {
    if (e.stage === "步驟合計") continue;
    if (!groups.has(e.step)) groups.set(e.step, []);
    groups.get(e.step).push(e);
  }
  const pct = (v) => `${v / total * 100}%`;
  const rows = [...groups].map(([step, items]) => {
    const begin = Math.min(...items.map((e) => e.start_ms));
    const end = Math.max(...items.map((e) => e.start_ms + e.ms));
    const span = el("div", { className: "gb total", style: `left:${pct(begin)};width:${pct(end - begin)}` });
    const bars = items.map((e) => {
      const bar = el("div", { className: `gb c-${stageCategory(e.stage)}`, style: `left:${pct(e.start_ms)};width:${pct(e.ms)}` });
      bar.onpointermove = (ev) => tooltip(ev, `${stepLabel(e.step, chain)} · ${e.stage}\n起 ${ms(e.start_ms)} ms，耗時 ${ms(e.ms)} ms`);
      bar.onpointerleave = () => tooltip(null);
      return bar;
    });
    return el("div", { className: "gr" },
      el("div", { className: "gl", title: stepSummary(chain?.steps[step]) }, stepLabel(step, chain)),
      el("div", { className: "gt" }, span, ...bars),
      el("div", { className: "gv" }, `${ms(end - begin)} ms`));
  });
  const used = new Set(events.map((e) => stageCategory(e.stage)));
  container.replaceChildren(
    el("div", { className: "legend" }, ...Object.entries(CATEGORY_NAMES).filter(([k]) => used.has(k))
      .map(([k, name]) => withHelp(el("span", {}, el("i", { className: "c-" + k }), name), `cat/${k}`))),
    ...rows,
    el("div", { className: "axis" }, el("div"),
      el("div", {}, el("span", {}, "0"), el("span", {}, `${ms(total / 2)}`), el("span", {}, `${ms(total)} ms`)), el("div")));
}

function chainTiles(status, stats) {
  const cycle = cycleRow(stats);
  const { sweep: sw, iq, stft, decode: dec } = stats.kinds;
  const counted = Object.values(stats.kinds).map(stepErrors).filter((n) => n != null);
  const errors = counted.reduce((a, n) => a + n, 0);
  return [
    ...runTiles(status, stats),
    ["最近循環", cycle ? ms(cycle.last_ms) : null, "ms"],
    ["最快循環", cycle ? ms(cycle.min_ms) : null, "ms"],
    ["最慢循環", cycle ? ms(cycle.max_ms) : null, "ms"],
    ["循環 p95", cycle ? ms(cycle.p95_ms) : null, "ms"],
    ["循環速率", cycle ? fx(60000 / cycle.avg_ms, 1) : null, "循環/分"],
    ["啟動準備", prepareMs(stats) == null ? null : ms(prepareMs(stats)), "ms"],
    ["核心時間比例", coreShare(stats) == null ? null : fx(coreShare(stats), 1), "%"],
    ["Sweep 速度", sw ? fx(sw.sweeps_per_s) : null, "sweeps/s"],
    ["IQ 有效速率", iq ? fx(iq.effective_msps) : null, "MS/s"],
    ["STFT 擷取速度", stft ? fx(stft.captures_per_s, 1) : null, "次/s"],
    ["OFDM 視窗", dec ? fx(dec.windows_per_s, 0) : null, "個/s"],
    ["解碼額外時間", dec ? ms(dec.extra_ms) : null, "ms/次"],
    ...djiTiles({ kinds: stats.kinds, chain: status.chain }),
    ["錯誤 / 異常", counted.length ? errors : null, "", { bad: errors > 0 }],
  ];
}

function renderChainPage() {
  const status = state.status;
  let progress = "";
  if (status?.running && status.source !== "chain") {
    progress = `目前正在執行「${SOURCE_NAMES[status.source]}」，要執行任務串請先停止。`;
  } else if (status?.running) {
    const p = status.progress;
    progress = p.step < 0 ? "啟動準備中…" : `循環 ${p.cycle}${p.loops ? " / " + p.loops : ""} · 步驟 ${p.step + 1}`;
  }
  $("#chain-progress").textContent = progress;
}

/** 執行明細：最近 200 筆，新的在前。 */
function recordRows(runs) {
  return runs.slice(-200).reverse().map((r) => [
    clock(r.t), r.cycle, (r.kind === "cycle" ? "整個循環" : `#${r.step + 1} ${STEP_NAMES[r.kind]}`)
      + (r.partial ? "（被停止，未完成）" : ""), ms(r.wall_ms),
    r.effective_msps != null ? `${fx(r.effective_msps)} MS/s` : r.sweeps_per_s != null ? `${fx(r.sweeps_per_s)} sweeps/s`
      : r.frames_per_s != null ? `${fx(r.captures_per_s, 1)} 次/s` : r.windows_per_s != null ? `${fx(r.windows_per_s, 0)} 視窗/s` : "—",
    r.dwells != null ? `停留 ${r.dwells} 次 · DSSS FCS 正確 ${r.dsss_fcs_ok} · OFDM FCS 正確 ${r.ofdm_ok} · 丟棄 ${r.ofdm_dropped}` : r.samples != null ? `${r.samples.toLocaleString()} 樣本 · ${fx(r.usb_mb_s, 1)} MB/s`
      : r.captures != null ? `擷取 ${r.captures} 次 · ${r.stft_frames.toLocaleString()} 個 frame · ${fx(r.stft_mb_s, 1)} MB/s${r.lost ? ` · 遺失 ${r.lost}` : ""}`
      : r.sweeps != null ? `${r.sweeps} 次 · ${fx(r.ghz_per_s)} GHz/s${r.bad_sweeps ? ` · 異常 ${r.bad_sweeps}` : ""}` : "",
  ]);
}
const RECORD_HEADERS = ["時間", ["循環", "num"], "步驟", ["耗時 ms", "num"], ["速度", "num"], "內容"];

// ── 標頭狀態 ────────────────────────────────────────────
function renderHeader() {
  const s = state.status;
  const pill = $("#job-pill");
  const text = pill.querySelector(".t");
  if (!s?.running && yoloActive()) {
    pill.className = "pill run";
    text.textContent = "YOLO 辨識 · 執行中";
  } else if (!s) {
    pill.className = "pill";
    text.textContent = "閒置";
  } else if (s.running) {
    pill.className = "pill " + (s.stopping ? "warn" : "run");
    const p = s.progress;
    const where = s.source === "tx" ? p.transmit?.on ? "TX 開啟中" : "TX 未開啟" : p.step < 0 ? "啟動準備" : `循環 ${p.cycle}${p.loops ? "/" + p.loops : ""}`;
    text.textContent = `${s.stopping ? "停止中 · " : ""}${SOURCE_NAMES[s.source]}${s.label ? " · " + s.label : ""} · ${where}`;
  } else if (s.error) {
    pill.className = "pill err";
    text.textContent = `錯誤停止：${s.error}`;
  } else {
    pill.className = "pill";
    text.textContent = "閒置";
  }
  pill.title = `${text.textContent}（點選查看效能）`;
  renderStops();
  renderLiveDots();
  const t = lentTo() ? null : s?.telemetry;   // 借出期間讀不到，不顯示舊值
  $("#sys-rfic").textContent = t?.rfic_temp_c == null ? "-" : `${t.rfic_temp_c.toFixed(1)}°C`;
}

function applyStatus(status) {
  const wasRunning = state.running;
  const prevStep = state.activeStep;
  const wasLent = lentTo();
  state.status = status;
  state.running = status.running;
  state.source = status.source;
  state.activeStep = status.progress.step;
  if (status.running && status.source === "chain" && status.chain) state.chain = withEnvironment(status.chain);
  if (wasRunning !== state.running || prevStep !== state.activeStep) {
    renderChain();
    renderForms();
  }
  if (wasLent !== lentTo()) { renderForms(); renderDevices(); }
  if (wasRunning && !state.running) setTimeout(() => refreshHistory().catch(() => {}), 300);
  if (wasRunning && !state.running && status.source === "record") refreshLab().catch((e) => toast(e.message));
  if (wasRunning && !state.running && status.source === "iqrec") refreshIqrec(status.recorded).catch((e) => toast(e.message));   // 錄完直接選定，可以馬上回放
  renderHeader();
}

// ── 歷史紀錄 ────────────────────────────────────────────
async function refreshHistory() {
  const data = await api("/api/history");
  state.history = data.runs.slice().reverse();
  const ids = new Set(state.history.map((r) => r.id));
  for (const id of state.histSelected) if (!ids.has(id)) state.histSelected.delete(id);
  renderHistoryList();
}

const runCycle = (run) => cycleRow(run)?.avg_ms;
function renderHistoryList() {
  const filter = $("#hist-filter").value;
  const runs = state.history.filter((r) => !filter || r.source === filter);
  fillTable($("#hist-list"), ["", "時間", "來源", ["循環", "num"], ["平均循環", "num"]], runs.map((run) => {
    const box = el("input", { type: "checkbox", checked: state.histSelected.has(run.id) });
    box.onclick = (e) => e.stopPropagation();
    box.onchange = () => { if (box.checked) state.histSelected.add(run.id); else state.histSelected.delete(run.id); };
    const selected = state.histView?.id === run.id;
    return Object.assign([box, { v: stamp(run.started_at), title: run.label },
      { v: `${SOURCE_NAMES[run.source] || run.source}${run.label ? " · " + run.label : ""}`, title: run.label },
      run.cycles, ms(runCycle(run))],
    { rowClass: "click" + (selected ? " sel" : ""), onclick: () => { state.histView = { id: run.id }; renderHistoryList(); renderHistoryView(); } });
  }), "尚無紀錄");
  renderHistoryView();
}

function renderHistoryView() {
  const view = $("#hist-view");
  const v = state.histView;
  if (!v) return;
  if (v.compare) { renderCompare(view, v.compare.map((id) => state.history.find((r) => r.id === id)).filter(Boolean)); return; }
  const run = state.history.find((r) => r.id === v.id);
  if (!run) { view.replaceChildren(el("div", { className: "empty" }, "紀錄已刪除")); return; }
  const kv = el("dl", { className: "kv" });
  const tiles = el("div", { className: "tiles mt" });
  const perTask = el("table");
  const stages = el("table");
  const gantt = el("div", { className: "gantt" });
  const cycle = el("div"), switches = el("table"), issues = el("table");
  const titled = (text, help, ...nodes) => [el("h3", { className: "mt" }, withHelp(el("span", {}, text), help)), ...nodes];
  const scrolled = (table) => el("div", { className: "tblwrap" }, table);
  const exportBtn = el("button", { className: "btn sm", onclick: () => download(`bladerf_run_${run.id}.json`, run) }, "⇩ 匯出 JSON");
  const loadBtn = el("button", { className: "btn sm", disabled: !run.chain || run.source === "tx", onclick: guard(async () => {
    useChain(run.chain); showPage("chain"); toast("已載入到任務串", "ok");
  }) }, "載入此設定到任務串");
  view.replaceChildren(
    el("h3", {}, `${SOURCE_NAMES[run.source] || run.source}${run.label ? " · " + run.label : ""}`, el("span", { className: "sp" }), loadBtn, exportBtn),
    kv, tiles,
    ...(run.issues?.length ? titled("錯誤與警告", "perf/issues", scrolled(issues)) : []),
    ...(run.cycle ? titled("每次循環的時間分配", "perf/share", cycle) : []),
    ...(run.switches?.length ? titled("切換損失", "cperf/switches", scrolled(switches)) : []),
    el("h3", { className: "mt" }, withHelp(el("span", {}, "時間軸（最後一個完整循環）"), "panel/timeline")), gantt,
    el("h3", { className: "mt" }, withHelp(el("span", {}, "各任務分析"), "panel/per-task")), el("div", { className: "tblwrap" }, perTask),
    el("h3", { className: "mt" }, withHelp(el("span", {}, "階段耗時 (ms)"), "panel/stages")), el("div", { className: "tblwrap" }, stages));
  kv.replaceChildren(...kvRows([
    ["開始", stamp(run.started_at)], ["結束", run.ended_at ? stamp(run.ended_at) : null],
    ["時長", duration(run.ended_at - run.started_at)], ["完成循環", `${run.cycles}${run.chain?.loops ? " / " + run.chain.loops : "（無限）"}`],
    ["結果", run.error ? run.error : "正常結束 / 手動停止", run.error ? "bad" : "good"],
    ["裝置序號", run.serial], ["FPGA / 韌體", `${run.device?.fpga || "—"} / ${run.device?.firmware || "—"}`],
    ["libbladeRF", `${run.device?.libbladerf || "—"}  ${run.device?.libbladerf_path || ""}`],
    ...(run.front_end ? [["前端放大模組", frontEndText(run.front_end)]] : []),
    ...(run.chain?.rx ? [["接收環境", environmentText(run.chain.rx)]] : []),
    ...(run.host?.cpu ? [["主機資源", hostUsageText(run.host)]] : []),
  ]));
  if (run.cycle) renderCycle(cycle, run.cycle);
  if (run.issues) fillTable(issues, ISSUE_HEADERS, issueRows(run.issues));
  if (run.switches) fillTable(switches, SWITCH_HEADERS, switchRows(run.chain, run.switches, run.cycle?.count));
  const status = { started_at: run.started_at, ended_at: run.ended_at, cycles_done: run.cycles, chain: run.chain };
  fillTiles(tiles, chainTiles(status, run));
  fillTable(perTask, PER_TASK_HEADERS, perTaskRows(run.chain, run));
  fillTable(stages, STAGE_HEADERS, stageRows(run.stages, () => true, run.chain));
  renderGantt(gantt, run.timeline, run.chain);
}

/** 執行期間的主機資源：平均／最高。 */
const hostUsageText = (host) => [["cpu", "CPU", "%", 0], ["mem", "記憶體", "%", 0], ["temp", "CPU 溫度", "°C", 1], ["rfic", "RFIC", "°C", 1]]
  .filter(([key]) => host[key]).map(([key, name, unit, digits]) => `${name} ${fx(host[key].avg, digits)}／${fx(host[key].max, digits)}${unit}`).join("，") + "（平均／最高）";

/** 不同配置的比較：每欄一筆紀錄，數值列標出最佳者。 */
function renderCompare(view, runs) {
  if (runs.length < 2) { view.replaceChildren(el("div", { className: "empty" }, "請勾選至少兩筆紀錄")); return; }
  const metric = (label, get, better, fmt = (v) => fx(v, 2)) => ({ label, values: runs.map(get), better, fmt });
  const kinds = (r, kind, key) => r.kinds?.[kind]?.[key];
  const rows = [
    metric("來源", (r) => `${SOURCE_NAMES[r.source] || r.source}${r.label ? " · " + r.label : ""}`, null, String),
    metric("開始時間", (r) => stamp(r.started_at), null, String),
    metric("步驟配置", (r) => (r.chain?.steps || []).filter((s) => s.enabled)
      .map((s, i) => `${i + 1}.${STEP_NAMES[s.type]}${isQuick(s) ? "(QT)" : ["iq", "sweep", "stft"].includes(s.type) && isIwave(s) ? "(iWaveRx)" : ""}`).join(" "), null, String),
    metric("前端放大模組", (r) => frontEndText(r.front_end) || "—", null, String),
    metric("完成循環", (r) => r.cycles, null, String),
    metric("平均循環 ms", (r) => cycleRow(r)?.avg_ms, "low", ms),
    metric("循環 p95 ms", (r) => cycleRow(r)?.p95_ms, "low", ms),
    metric("循環速率 (循環/分)", (r) => cycleRow(r) ? 60000 / cycleRow(r).avg_ms : null, "high", (v) => fx(v, 1)),
    metric("啟動準備 ms", prepareMs, "low", ms),
    metric("核心時間比例 %", coreShare, "high", (v) => fx(v, 1)),
    metric("每循環切換損失 ms", (r) => r.cycle?.average.loss_ms, "low", ms),
    metric("收訊時間比例 %", (r) => r.cycle ? r.cycle.average.receive_ms / r.cycle.average.wall_ms * 100 : null, "high", (v) => fx(v, 1)),
    metric("CPU 平均 %", (r) => r.host?.cpu?.avg, "low", (v) => fx(v, 0)),
    metric("Sweep 平均 sweeps/s", (r) => kinds(r, "sweep", "sweeps_per_s"), "high"),
    metric("Sweep 穩態 sweeps/s", (r) => kinds(r, "sweep", "run_sweeps_per_s"), "high"),
    metric("掃描速度 GHz/s", (r) => kinds(r, "sweep", "ghz_per_s"), "high"),
    metric("異常 + 串流錯誤", (r) => r.kinds?.sweep ? (kinds(r, "sweep", "bad_sweeps") || 0) + (kinds(r, "sweep", "stream_errors") || 0) : null, "low", String),
    metric("IQ 有效 MS/s", (r) => kinds(r, "iq", "effective_msps"), "high"),
    metric("IQ USB MB/s", (r) => kinds(r, "iq", "usb_mb_s"), "high", (v) => fx(v, 1)),
    metric("IQ 有效接收比例 %", (r) => kinds(r, "iq", "duty_pct"), "high", (v) => fx(v, 1)),
    metric("STFT 擷取次/s", (r) => kinds(r, "stft", "captures_per_s"), "high"),
    metric("STFT 有效接收比例 %", (r) => kinds(r, "stft", "duty_pct"), "high", (v) => fx(v, 1)),
    metric("STFT 遺失", (r) => kinds(r, "stft", "lost"), "low", String),
    metric("解碼 OFDM 視窗/s", (r) => kinds(r, "decode", "windows_per_s"), null, (v) => fx(v, 0)),
    metric("解碼 DSSS FCS 正確/s", (r) => kinds(r, "decode", "fcs_ok_per_s"), null, (v) => fx(v, 1)),
    metric("解碼丟棄的視窗 %", (r) => kinds(r, "decode", "dropped_pct"), "low", (v) => fx(v, 2)),
    ...DJI_METRICS.map(([label, get, better, fmt]) => metric(label === "DJI 解出比例" ? `${label} %` : label, get, better, fmt)),
    metric("解碼額外時間 ms/次", (r) => kinds(r, "decode", "extra_ms"), "low", ms),
    metric("解碼行程 CPU %", (r) => kinds(r, "decode", "cpu_pct"), "low", (v) => fx(v, 0)),
  ];
  const maxSteps = Math.max(...runs.map((r) => r.chain?.steps.length || 0));
  for (let i = 0; i < maxSteps; i++) {
    rows.push(metric(`步驟 ${i + 1} 平均 ms`, (r) => {
      const s = r.steps?.[String(i)];
      const step = r.chain?.steps[i];
      return s && step ? `${STEP_NAMES[step.type]}${isQuick(step) ? " QT" : ""} · ${ms(s.avg_wall_ms)}` : null;
    }, null, String));
  }
  rows.push(metric("libbladeRF 檔案", (r) => r.device?.libbladerf_path || "—", null, String));
  const headers = ["項目", ...runs.map((r, i) => [`#${i + 1} ${clock(r.started_at)}`, "num"])];
  const table = el("table");
  fillTable(table, headers, rows.map((row) => {
    const nums = row.values.filter((v) => typeof v === "number" && isFinite(v));
    const best = row.better && nums.length > 1 ? (row.better === "low" ? Math.min(...nums) : Math.max(...nums)) : null;
    return [{ v: row.label, help: /^步驟 \d/.test(row.label) ? "cmp/step" : `cmp/${row.label}` }, ...row.values.map((v) => ({
      v: v == null ? "—" : row.fmt(v), cls: [best != null && v === best ? "best" : "", row.fmt === String ? "wrap" : ""].join(" "),
    }))];
  }));
  const cycles = runs.map((r) => cycleRow(r)?.avg_ms || 0);
  const top = Math.max(...cycles, 1);
  const bars = el("div", { className: "gantt" }, ...runs.map((r, i) => el("div", { className: "gr" },
    el("div", { className: "gl" }, `#${i + 1} ${SOURCE_NAMES[r.source] || r.source}`),
    el("div", { className: "gt" }, el("div", { className: "gb c-core", style: `left:0;width:${cycles[i] / top * 100}%` })),
    el("div", { className: "gv" }, `${ms(cycles[i])} ms`))));
  view.replaceChildren(el("h3", {}, `比較 ${runs.length} 筆紀錄`, el("span", { className: "sp" }),
    el("span", { className: "hint" }, "綠色 = 該列最佳")),
  el("div", { className: "tblwrap" }, table),
  el("h3", { className: "mt" }, "平均循環耗時"), bars);
}

const download = (name, data) => downloadBlob(name, JSON.stringify(data, null, 2), "application/json");
function downloadBlob(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  el("a", { href: url, download: name }).click();
  URL.revokeObjectURL(url);
}

// ── 輪詢 ────────────────────────────────────────────────
const SPECTRUM_POINTS = 1600;
let lastRender = 0;
async function poll() {
  const serial = state.serial;
  if (!serial) return;
  const query = new URLSearchParams({
    iq_since: state.iqSince, sweep_since: state.sweepSince, runs_since: state.runSeq, frames_since: state.wifiFrameSeq,
    points: SPECTRUM_POINTS,   // 固定點數，調整視窗大小時瀑布圖歷史才不會被清掉
  });
  if (state.sweepStep != null) query.set("step", state.sweepStep);
  if (state.view) { query.set("lo", state.view[0]); query.set("hi", state.view[1]); }
  const requestedView = state.view;
  const data = await api(`/api/devices/${serial}/live?${query}`);
  if (serial !== state.serial) return;
  setConn(true);

  const started = data.running && !state.running;
  applyStatus(data);
  state.live = data;
  if (started) { state.iqSince = 0; state.sweepSince = 0; state.waterfall = []; }
  updateWifiFrames(data.decode, started);
  if (data.runs?.length) {
    state.runs.push(...data.runs);
    state.runSeq = data.runs.at(-1).seq;
    if (state.runs.length > 4000) state.runs.splice(0, state.runs.length - 4000);
  }

  const select = $("#sweep-step");
  const options = ["", ...data.sweep_steps.map(String)];
  if ([...select.options].map((o) => o.value).join() !== options.join()) {
    select.replaceChildren(...options.map((v) =>
      el("option", { value: v }, v === "" ? "自動跟隨最新步驟" : stepLabel(Number(v)))));
    select.value = state.sweepStep ?? "";
  }
  if (data.sweep && requestedView === state.view) updateSweep(data.sweep);
  updateIq(data.iq, data.iq_keys);
  const now = performance.now();
  if (started || now - lastRender >= 450) {   // 表格多的頁面不必每 100 ms 重建
    lastRender = now;
    renderPage();
  }
}

async function pollLoop() {
  try {
    if (!state.restarting) await poll();
  } catch (error) {
    if (state.restarting || ver.job?.switch) { /* 切換 libbladeRF 時本來就會斷線 */ }
    else if (error.status === 404) closeDevice("裝置已釋放");
    else { setConn(false); toast(`連線中斷：${error.message}`); }
  }
  setTimeout(pollLoop, settings.interval);
}

// ── 事件 ────────────────────────────────────────────────
function redrawAll() {
  buildLut();
  drawSpectrum();
  drawWaterfall();
  state.iqCards.forEach(drawIqCard);
  if (lab.play) buildPlayImage();
  if (iqrec.view) buildIqrecImage();
  renderPage(true);
}

function bind() {
  bindHelp();
  $$("#nav button").forEach((b) => { b.onclick = () => showPage(b.dataset.page); });
  $$("[data-goto]").forEach((b) => { b.onclick = () => goTo(b.dataset.goto); });
  $$(".menu").forEach((menu) => menu.addEventListener("toggle", () => {
    if (menu.open) refreshDevices().catch((e) => toast(e.message));
  }));
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".menu") && e.target.isConnected) $$(".menu").forEach((m) => { m.open = false; });
  });

  for (const key of ["interval", "window", "colormap", "dbmin", "dbmax", "ymin", "ymax"]) {
    const input = $("#set-" + key);
    input.value = settings[key];
    input.onchange = () => {
      settings[key] = key === "colormap" ? input.value : Number(input.value);
      writeStorage("settings", settings);
      redrawAll();
    };
  }

  const release = guard(async () => {
    if (!state.serial) return;
    if (state.running && !confirm("任務執行中，停止並釋放裝置？")) return;
    await device("disconnect");
    closeDevice();
    toast("已釋放裝置，其他程式可以使用了", "ok");
  });
  $("#btn-release").onclick = release;
  $("#menu-release").onclick = release;
  $("#lib-select").onchange = renderLibrary;
  $("#lib-apply").onclick = guard(switchLibrary);
  $("#btn-refresh").onclick = guard(async () => {
    await reloadDevice();
    await refreshSystem();
  });

  const actions = {
    "save-preset": async () => {
      if (!state.chain) throw new Error("請先連接裝置");
      const name = prompt("任務串名稱", $("#preset-select").value || "");
      if (name) {
        await refreshPresets(await api("/api/presets", { name, chain: state.chain }));
        $("#preset-select").value = name.trim();
        toast("已儲存", "ok");
      }
    },
    "load-default": async () => useChain(defaultChain()),
    "export": async () => {
      if (!state.chain) throw new Error("請先連接裝置");
      download("bladerf_chain.json", state.chain);
    },
    "import": async () => $("#import-file").click(),
  };
  $$("[data-act]").forEach((button) => { button.onclick = guard(actions[button.dataset.act]); });
  $("#import-file").onchange = guard(async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (file) useChain(JSON.parse(await file.text()));
  });
  $("#preset-load").onclick = guard(async () => {
    const chain = state.presets[$("#preset-select").value];
    if (!chain) throw new Error("請先選擇已儲存的任務串");
    useChain(chain);
  });
  $("#preset-delete").onclick = guard(async () => {
    const name = $("#preset-select").value;
    if (name && confirm(`刪除任務串「${name}」？`)) await refreshPresets(await api("/api/presets", { name, chain: null }));
  });
  $$("[data-add]").forEach((button) => {
    button.onclick = () => { state.chain.steps.push(newStep(button.dataset.add)); chainChanged(true); };
  });
  $$("[data-bulk]").forEach((button) => {
    button.onclick = () => {
      state.chain.steps.forEach((s) => setMethod(s, button.dataset.bulk));
      setEnvironmentMode(state.chain.rx, button.dataset.bulk);
      chainChanged(true);
    };
  });
  $("#chain-loops").onchange = (e) => { state.chain.loops = Number(e.target.value); chainChanged(); };
  $("#chain-continue").onchange = (e) => { state.chain.continue_on_error = e.target.checked; chainChanged(); };

  $("#sweep-start").onclick = guard(async () => { const { chain, label } = sweepChain(); await start(chain, "sweep", label); });
  $("#iq-start").onclick = guard(async () => { const { chain, label } = iqChain(); await start(chain, "iq", label); });
  $("#stft-start").onclick = guard(async () => { const { chain, label } = stftChain(); await start(chain, "stft", label); });
  $("#wifi-start").onclick = guard(async () => { const { chain, label } = wifiChain(); await start(chain, "wifi", label); });
  $("#wifi-step").onchange = (e) => { state.wifiStep = e.target.value === "" ? null : Number(e.target.value); renderWifiStatus(); };
  $$("[data-wifi-reset]").forEach((b) => { b.onclick = guard(resetStats); });
  $("#wifi-all-frames").onchange = (e) => { state.wifiAllFrames = e.target.checked; renderWifiPage(); };
  $("#bench-start").onclick = guard(async () => { state.bench = await api("/api/bench/start", {}); await refreshBench(); });
  $("#fpga-image").onchange = (e) => { state.fpgaImage = e.target.value; writeStorage("fpgaImage", { id: e.target.value }); renderFpga(); };
  $("#chain-start").onclick = guard(async () => {
    const steps = state.chain.steps.filter((s) => s.enabled);
    await start(state.chain, "chain", `${steps.length} 個步驟（${steps.map((s) => STEP_NAMES[s.type]).join("、")}）`);
  });
  $$("[data-stop]").forEach((b) => { b.onclick = guard(async () => applyStatus(await device("stop"))); });
  $("#top-stop").onclick = guard(async () => { if (state.running) applyStatus(await device("stop")); else await Yolo.stop(); });
  Yolo.bind();
  bindPerf();
  bindEnvironment();
  bindLab();
  bindIqrec();
  bindTx();
  bindVersions();
  bindFrontEnd();
  bindDash();
  $("#btn-hold").onclick = guard(async () => { await device("reset_hold"); state.sweepSince = 0; });
  $("#btn-zoom").onclick = () => setView(null);
  $("#sweep-step").onchange = (e) => {
    state.sweepStep = e.target.value === "" ? null : Number(e.target.value);
    setView(null);
  };
  $$("[data-trace]").forEach((box) => { box.onchange = drawSpectrum; });

  $("#hist-filter").onchange = renderHistoryList;
  $("#hist-refresh").onclick = guard(refreshHistory);
  $("#hist-compare").onclick = () => {
    state.histView = { compare: state.history.filter((r) => state.histSelected.has(r.id)).map((r) => r.id).reverse() };
    renderHistoryView();
  };
  $("#hist-delete").onclick = guard(async () => {
    const ids = [...state.histSelected];
    if (!ids.length) throw new Error("請先勾選紀錄");
    if (!confirm(`刪除 ${ids.length} 筆紀錄？`)) return;
    await api("/api/history/delete", { ids });
    state.histSelected.clear();
    await refreshHistory();
  });

  for (const id of ["#ch-sweep", "#ch-iq", "#ch-stft", "#ch-decode", "#ch-decode-extra", "#ch-sys", "#ch-csys", "#ch-cycle",
    "#ch-rate", "#ch-loss", "#ch-rounds",
    "#ch-wifi-ofdm", "#ch-wifi-dsss", "#ch-wifi-extra", "#ch-wifi-cpu"]) {
    $(id).onpointermove = chartHover;
    $(id).onpointerleave = () => tooltip(null);
  }
  window.addEventListener("resize", () => renderPage(true));
  spectrumEvents();
}

(async function init() {
  buildLut();
  bind();
  renderForms();
  renderChain();
  renderDevices();
  await guard(async () => {
    await refreshPresets();
    state.fpga = await api("/api/fpga");
    renderForms();
    await refreshSystem();
    await refreshDevices();
    await reconnect();
    await refreshHistory();
  })();
  guard(refreshLibraries)();   // 第一次要逐一試載，不擋其他內容
  renderPage(true);
  if (Yolo.wall || location.hash === "#yolo") showPage("yolo");
  else {   // 切換 libbladeRF 重新載入後，回到原本的頁面
    const page = (() => { try { const p = sessionStorage.getItem("blademon.page"); sessionStorage.removeItem("blademon.page"); return p; } catch { return null; } })();
    if (page && $(`#page-${page}`)) showPage(page);
  }
  pollLoop();
  Yolo.loop();
  setInterval(refreshSystem, 2000);
  setInterval(() => { if (!state.serial) refreshDevices().catch(() => {}); }, 3000);
})();
