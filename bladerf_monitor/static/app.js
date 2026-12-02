"use strict";

const DB_FLOOR = -140, DB_STEP = 0.625;   // 與 dsp.py 一致
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);
const el = (tag, attrs = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), attrs);
  node.append(...children);
  return node;
};

const settings = Object.assign(
  { interval: 200, colormap: "rainbow", dbmin: -110, dbmax: -30, ymin: -120, ymax: -10 },
  readStorage("settings"));
if (!["rainbow", "blue", "inferno", "gray"].includes(settings.colormap)) settings.colormap = "rainbow";

const state = {
  serial: null, info: null, chain: null, defaultChain: null,
  iqSince: 0, sweepSince: 0, sweepStep: null, view: null,
  sweep: null, waterfall: [], waterfallKey: "", iqCards: new Map(),
  running: false, activeStep: -1, drag: null, hover: null,
};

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

function showError(message) {
  const banner = $("#banner");
  banner.textContent = message;
  banner.hidden = !message;
  clearTimeout(showError.timer);
  if (message) showError.timer = setTimeout(() => { banner.hidden = true; }, 8000);
}
const guard = (fn) => async (...args) => {
  try { await fn(...args); } catch (error) { showError(error.message); }
};

// ── 色階 ────────────────────────────────────────────────
const COLORMAPS = {
  // 弱 → 強：藍、綠、黃、橙、紅
  rainbow: ["#0b1f80", "#1f63e6", "#17b04b", "#f2dc1a", "#f5891a", "#e01e1e"],
  blue: ["#0d0d0d", "#0d366b", "#184f95", "#256abf", "#3987e5", "#6da7ec", "#9ec5f4", "#cde2fb", "#ffffff"],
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
  const bar = $("#scale-bar").getContext("2d");
  colors.forEach((c, i) => { bar.fillStyle = `rgb(${c})`; bar.fillRect(i * 120 / 256, 0, 1, 8); });
  $("#scale-min").textContent = settings.dbmin;
  $("#scale-max").textContent = settings.dbmax + " dBFS";
}
const decode = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
const toDb = (code) => DB_FLOOR + code * DB_STEP;

function paintImage(canvas, rows, cols, codes) {
  canvas.width = cols;
  canvas.height = rows;
  const ctx = canvas.getContext("2d");
  const image = ctx.createImageData(cols, rows);
  for (let i = 0; i < rows * cols; i++) {
    const [r, g, b] = lut[codes[i]];
    image.data.set([r, g, b, 255], i * 4);
  }
  ctx.putImageData(image, 0, 0);
}

// ── 裝置清單與首頁 ──────────────────────────────────────
async function refreshDevices() {
  const data = await api("/api/devices");
  $("#header-status").textContent = `libbladeRF ${data.libbladerf}`;
  $("#header-status").title = data.libbladerf_path || "";
  const menu = $("#device-list"), cards = $("#cards");
  menu.replaceChildren();
  cards.replaceChildren();
  if (!data.devices.length) {
    menu.append(el("div", { className: "muted" }, "沒有偵測到 bladeRF"));
    cards.append(el("div", { className: "muted" }, "沒有偵測到 bladeRF，請檢查 USB 連線。"));
  }
  for (const dev of data.devices) {
    const status = !dev.present ? "已拔除" : dev.running ? "執行中" : dev.connected ? "已連接" : "未連接";
    const where = dev.present ? `USB ${dev.usb_bus}:${dev.usb_addr}` : "";
    menu.append(el("button", { onclick: guard(() => openDevice(dev.serial)) },
      `${dev.serial.slice(0, 12)}…  ${where}  [${status}]`));
    const info = dev.info ? `FPGA ${dev.info.fpga} · FW ${dev.info.firmware} · ${dev.info.usb_speed} USB` : "點選以連接並讀取版本資訊";
    cards.append(el("button", { className: "card", onclick: guard(() => openDevice(dev.serial)) },
      el("b", {}, `bladeRF · ${status}`),
      el("div", { className: "serial" }, dev.serial),
      el("div", { className: "muted" }, where),
      el("div", { className: "muted" }, info)));
  }
}

async function openDevice(serial) {
  $$(".menu").forEach((m) => { m.open = false; });
  const status = await api(`/api/devices/${serial}/connect`, {});
  state.serial = serial;
  state.info = await api(`/api/devices/${serial}/info`);
  state.chain = structuredClone(status.chain || readStorage("chain." + serial).chain || state.defaultChain);
  resetPlots();
  $("#view-home").hidden = true;
  $("#view-device").hidden = false;
  $("#dev-title").textContent = `bladeRF ${serial.slice(0, 16)}…`;
  renderInfo(status.telemetry);
  renderChain();
}

function goHome() {
  state.serial = null;
  $("#view-device").hidden = true;
  $("#view-home").hidden = false;
  refreshDevices().catch((e) => showError(e.message));
}

function resetPlots() {
  Object.assign(state, { iqSince: 0, sweepSince: 0, sweepStep: null, view: null, sweep: null,
    waterfall: [], waterfallKey: "" });
  state.iqCards.clear();
  $("#iq-grid").replaceChildren();
  $("#sweep-step").replaceChildren();
  $("#sweep-meta").textContent = "";
  $("#stats tbody").replaceChildren();
  $("#speed-tiles").replaceChildren();
  $("#timeline").replaceChildren();
  drawSpectrum();
  drawWaterfall();
}

// ── 任務鏈編輯器 ────────────────────────────────────────
const NEW_STEP = {
  iq: { type: "iq", enabled: true, channel: 0, freqs_mhz: [2440], sample_rate_msps: 61.44,
    bandwidth_mhz: 56, gain_db: 40, duration_ms: 15, repeats: 1, tune: "normal" },
  sweep: { type: "sweep", enabled: true, mode: "plan", channel: 0, start_mhz: 400, stop_mhz: 6000,
    gain_db: 40, dwell_us: 100, sweeps: 5, usable_bw_mhz: 40 },
  wait: { type: "wait", enabled: true, duration_ms: 100 },
};
const CHANNELS = [[0, "RX1"], [1, "RX2"]];
const FIELDS = {
  iq: [
    ["freqs_mhz", "中心頻率 MHz（逗號分隔多個）", "list", true],
    ["sample_rate_msps", "取樣率 MS/s"], ["bandwidth_mhz", "頻寬 MHz"],
    ["duration_ms", "擷取長度 ms"], ["repeats", "重複次數"],
    ["gain_db", "增益 dB"], ["channel", "通道", CHANNELS],
    ["tune", "換頻方式", [["normal", "一般調頻"], ["quick", "quick tune"]], true],
  ],
  sweep: [
    ["mode", "方式", [["plan", "一般 sweep_plan"], ["quick", "quick tune（比照主系統）"]], true],
    ["start_mhz", "起始 MHz"], ["stop_mhz", "終止 MHz"],
    ["sweeps", "掃描次數"], ["dwell_us", "dwell µs"],
    ["gain_db", "增益 dB"], ["channel", "通道", CHANNELS],
    ["usable_bw_mhz", "每步可用頻寬 MHz"],
  ],
  wait: [["duration_ms", "等待 ms", null, true]],
};
const STEP_NAMES = { iq: "IQ 擷取", sweep: "Sweep", wait: "等待" };

function stepLabel(index) {
  const step = state.chain?.steps[index];
  return step ? `${index + 1}. ${STEP_NAMES[step.type]}` : `${index + 1}`;
}

function chainChanged(rerender) {
  writeStorage("chain." + state.serial, { chain: state.chain });
  if (rerender) renderChain();
  else renderChainWarning();
}

// 一般 sweep_plan 會占用 fastlock profile 並清掉 quick tune；quick tune 預載又讓 plan 過期。
// 兩者混用（或有多組不同的一般 sweep），每個循環都要重做好幾秒的規劃／預載。
function chainWarning(steps) {
  const on = steps.filter((s) => s.enabled);
  const general = on.filter((s) => s.type === "sweep" && s.mode !== "quick");
  const quick = on.filter((s) => (s.type === "sweep" && s.mode === "quick") || (s.type === "iq" && s.tune === "quick"));
  const names = (list) => list.map((s) => steps.indexOf(s) + 1).join("、");
  if (general.length && quick.length) {
    return `步驟 ${names(general)} 是一般 sweep_plan，與 quick tune 步驟 ${names(quick)} ` +
      "共用 fastlock profile：每個循環都要重新規劃 sweep（約 2.5 s）並重新預載 quick tune（約 2.4 s）。" +
      "把 sweep 方式都改成 quick tune 即可避免；quick sweep 只差增益時會沿用同一個 plan。";
  }
  const keys = new Set(general.map((s) => [s.channel, s.start_mhz, s.stop_mhz, s.dwell_us, s.usable_bw_mhz].join()));
  if (keys.size > 1) {
    return `一般 sweep_plan 步驟 ${names(general)} 的通道、頻率範圍、dwell 或可用頻寬不同，` +
      "每次輪到都要重新規劃（約 2.5 s）。只差增益的步驟會沿用同一個 plan。";
  }
  return "";
}

function renderChainWarning() {
  const text = state.chain ? chainWarning(state.chain.steps) : "";
  const box = $("#chain-warning");
  box.textContent = text;
  box.hidden = !text;
}

function renderChain() {
  const chain = state.chain;
  $("#chain-loops").value = chain.loops;
  $("#chain-continue").checked = chain.continue_on_error;
  $("#steps").replaceChildren(...chain.steps.map((step, index) => {
    const fields = el("div", { className: "fields" });
    for (const [key, label, kind, wide] of FIELDS[step.type]) {
      // 每步可用頻寬只用在一般 sweep_plan；quick tune 固定 50 MHz 格點
      if (key === "usable_bw_mhz" && step.mode === "quick") continue;
      let input;
      if (Array.isArray(kind)) {
        input = el("select", {}, ...kind.map(([value, text]) => el("option", { value }, text)));
        input.value = step[key];
        input.onchange = () => {
          step[key] = key === "channel" ? Number(input.value) : input.value;
          chainChanged(key === "mode");
        };
      } else if (kind === "list") {
        input = el("input", { type: "text", value: step[key].join(", ") });
        input.onchange = () => {
          step[key] = input.value.split(/[,，\s]+/).filter(Boolean).map(Number);
          chainChanged();
        };
      } else {
        input = el("input", { type: "number", step: "any", value: step[key] });
        input.onchange = () => { step[key] = Number(input.value); chainChanged(); };
      }
      input.disabled = state.running;
      fields.append(el("label", { className: wide ? "wide" : "" }, label, input));
    }
    const enabled = el("input", { type: "checkbox", checked: step.enabled, disabled: state.running,
      onchange: () => { step.enabled = enabled.checked; chainChanged(true); } });
    const move = (delta) => () => {
      const [item] = chain.steps.splice(index, 1);
      chain.steps.splice(index + delta, 0, item);
      chainChanged(true);
    };
    const button = (text, title, onclick, disabled = false) =>
      el("button", { title, onclick, disabled: disabled || state.running }, text);
    return el("div", { className: `step${step.enabled ? "" : " off"}${index === state.activeStep ? " active" : ""}` },
      el("div", { className: "step-head" }, enabled, el("b", {}, stepLabel(index)),
        button("↑", "上移", move(-1), index === 0),
        button("↓", "下移", move(1), index === chain.steps.length - 1),
        button("⧉", "複製", () => { chain.steps.splice(index + 1, 0, structuredClone(step)); chainChanged(true); }),
        button("✕", "刪除", () => { chain.steps.splice(index, 1); chainChanged(true); })),
      fields);
  }));
  $$("[data-add], #chain-loops, #chain-continue").forEach((n) => { n.disabled = state.running; });
  renderChainWarning();
}

function useChain(chain) {
  if (!state.serial) throw new Error("請先選擇裝置");
  if (state.running) throw new Error("任務鏈執行中，請先停止");
  if (!chain || !Array.isArray(chain.steps) || !chain.steps.every((s) => NEW_STEP[s?.type])) {
    throw new Error("不是有效的任務鏈");
  }
  state.chain = {
    loops: Number(chain.loops) || 0,
    continue_on_error: Boolean(chain.continue_on_error),
    steps: chain.steps.map((s) => {
      const merged = { ...structuredClone(NEW_STEP[s.type]), ...structuredClone(s) };
      if (s.type === "iq" && !Array.isArray(merged.freqs_mhz)) merged.freqs_mhz = [];
      return merged;
    }),
  };
  chainChanged(true);
}

async function refreshPresets(data) {
  data = data || await api("/api/presets");
  if (data.default) state.defaultChain = data.default;
  const entries = Object.entries(data.presets);
  $("#preset-list").replaceChildren(...(entries.length ? entries.map(([name, chain]) =>
    el("div", { className: "preset" },
      el("button", { onclick: guard(async () => { useChain(chain); $("#menu-chain").open = false; }) }, name),
      el("button", { title: "刪除", onclick: guard(async () => {
        if (confirm(`刪除任務鏈「${name}」？`)) await refreshPresets(await api("/api/presets", { name, chain: null }));
      }) }, "✕"))) : [el("div", { className: "muted" }, "尚未儲存任何任務鏈")]));
}

// ── 裝置資訊 ────────────────────────────────────────────
function fillTable(selector, rows) {
  $(selector).replaceChildren(...rows.map(([k, v]) =>
    el("tr", {}, el("td", {}, k), el("td", {}, String(v ?? "—")))));
}

function renderInfo(telemetry) {
  const info = state.info;
  fillTable("#info-hw", [
    ["型號", info.board], ["序號", info.serial], ["USB 速度", info.usb_speed],
    ["FX3 韌體", info.firmware], ["FPGA 版本", info.fpga], ["FPGA 載入來源", info.fpga_source],
    ["FPGA 容量", `${info.fpga_size_kle} KLE`],
    ["Flash", `${info.flash_mbit} Mbit${info.flash_size_guessed ? "（推測值）" : ""}`],
    ["libbladeRF", info.libbladerf], ["libbladeRF 檔案", info.libbladerf_path], ["通道", `RX × ${info.rx_channels}，TX × ${info.tx_channels}`],
  ]);
  const range = (r, scale, unit) => r ? `${(r[0] / scale).toLocaleString()} – ${(r[1] / scale).toLocaleString()} ${unit}` : null;
  fillTable("#info-range", [
    ["頻率", range(info.ranges.rx_frequency_hz, 1e6, "MHz")],
    ["取樣率", range(info.ranges.rx_sample_rate, 1e6, "MS/s")],
    ["頻寬", range(info.ranges.rx_bandwidth_hz, 1e6, "MHz")],
    ["增益", range(info.ranges.rx_gain_db, 1, "dB")],
  ]);
  const cal = info.spur_cal;
  fillTable("#info-cal", !cal ? [["狀態", "無法讀取"]] : !cal.present ? [["狀態", "尚未校正"]] : [
    ["校正時間", new Date(cal.timestamp * 1000).toLocaleString()],
    ["通道", [1, 2].filter((n) => cal.channel_mask & n).map((n) => "RX" + n).join(", ")],
    ["取樣率", cal.rates_hz.map((r) => `${r / 1e6} MS/s`).join(", ")],
    ["增益", cal.gains_db.join(", ") + " dB"], ["線數", cal.entries],
  ]);
  renderTelemetry(telemetry);
}

function renderTelemetry(t) {
  if (!t) return;
  const temp = t.rfic_temp_c == null ? null : `${t.rfic_temp_c.toFixed(1)} °C`;
  fillTable("#info-now", [["RFIC 溫度", temp], ...t.rx.flatMap((rx, i) => [
    [`RX${i + 1} 中心頻率`, `${(rx.frequency_hz / 1e6).toFixed(3)} MHz`],
    [`RX${i + 1} 取樣率／頻寬`, `${(rx.sample_rate / 1e6).toFixed(2)} MS/s ／ ${(rx.bandwidth_hz / 1e6).toFixed(2)} MHz`],
    [`RX${i + 1} 增益`, `${rx.gain_db} dB`],
  ])]);
  if (temp) $("#header-status").textContent = `RFIC ${temp}`;
}

// ── 頻譜與瀑布圖 ────────────────────────────────────────
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const PAD = { left: 40, right: 8, top: 8, bottom: 18 };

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

function drawSpectrum() {
  const { ctx, width, height } = prepare($("#spectrum"));
  const w = width - PAD.left - PAD.right, h = height - PAD.top - PAD.bottom;
  const { ymin, ymax } = settings;
  const y = (db) => PAD.top + h * (1 - (db - ymin) / (ymax - ymin));
  ctx.font = "11px system-ui, sans-serif";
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
  const colors = { avg: "--s1", max: "--s2", hold: "--s3" };
  for (const name of ["hold", "max", "avg"]) {
    if (!$(`[data-trace=${name}]`).checked) continue;
    ctx.strokeStyle = css(colors[name]);
    ctx.lineWidth = 1.5;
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

const WATERFALL_ROWS = 160;
function drawWaterfall() {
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

function updateSweep(sweep) {
  sweep.data = { avg: decode(sweep.avg), max: decode(sweep.max), hold: decode(sweep.hold) };
  state.sweep = sweep;
  state.sweepSince = sweep.seq;
  const key = [sweep.step, sweep.left_hz, sweep.width_hz, sweep.points].join();
  if (key !== state.waterfallKey) { state.waterfall = []; state.waterfallKey = key; }
  state.waterfall.unshift(sweep.data.avg);
  state.waterfall.length = Math.min(state.waterfall.length, WATERFALL_ROWS);
  const flag = sweep.ok ? "" : ` · ▲ 異常 flags=0x${sweep.flags.toString(16)}`;
  $("#sweep-meta").textContent =
    `步驟 ${sweep.step + 1} · RX${sweep.channel + 1} · ${sweep.mode === "quick" ? "quick tune" : "sweep_plan"}` +
    ` · 每點 ${(sweep.width_hz / 1e3).toFixed(0)} kHz · dBFS/bin${flag}`;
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
    tooltip(e, `${(hz / 1e6).toFixed(3)} MHz\nAVG ${toDb(s.data.avg[i]).toFixed(1)} dBFS\n` +
      `MAX ${toDb(s.data.max[i]).toFixed(1)} dBFS\nhold ${toDb(s.data.hold[i]).toFixed(1)} dBFS`);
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

function tooltip(event, text) {
  const tip = $("#tooltip");
  tip.hidden = !event;
  if (!event) return;
  tip.textContent = text;
  tip.style.left = Math.min(event.clientX + 12, innerWidth - 170) + "px";
  tip.style.top = event.clientY + 12 + "px";
}

// ── IQ 時頻圖 ───────────────────────────────────────────
function createIqCard(key) {
  const card = {
    title: el("span"), meta: el("span", { className: "muted" }),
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
    const mhz = f.freq_mhz + ((col + 0.5) / f.cols - 0.5) * f.sample_rate / 1e6;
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
  ctx.strokeStyle = css("--s1");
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
    if (!card.node.isConnected) $("#iq-grid").append(card.node);
    card.frame = { ...frame, codes: decode(frame.image), line: decode(frame.spectrum) };
    card.title.textContent = `步驟 ${frame.step + 1} · RX${frame.channel + 1} · ${frame.freq_mhz} MHz`;
    card.meta.textContent = `RMS ${frame.rms_dbfs.toFixed(1)} · 峰值 ${frame.peak_dbfs.toFixed(1)} dBFS · 削波 ${frame.clip_pct.toFixed(2)}%`;
    card.meta.className = frame.clip_pct > 0.1 ? "clip" : "muted";
    const half = frame.sample_rate / 2e6;
    card.left.textContent = `${(frame.freq_mhz - half).toFixed(2)} MHz`;
    card.mid.textContent = `↓ ${frame.duration_ms.toFixed(2)} ms`;
    card.right.textContent = `${(frame.freq_mhz + half).toFixed(2)} MHz`;
    drawIqCard(card);
    state.iqSince = Math.max(state.iqSince, frame.seq);
  }
}

// ── 耗時與速度 ──────────────────────────────────────────
const ms = (v) => v >= 1000 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);

function updateStats(stats) {
  const name = (step) => step < 0 ? "整體" : stepLabel(step);
  $("#stats tbody").replaceChildren(...stats.stages.map((r) => el("tr", {},
    ...[name(r.step), r.stage, r.count, ms(r.last_ms), ms(r.avg_ms), ms(r.min_ms), ms(r.p95_ms), ms(r.max_ms)]
      .map((v) => el("td", {}, String(v))))));

  const tiles = [];
  // 「整體」還有「啟動準備：…」等列，要用名稱找，不能取第一筆
  const cycle = stats.stages.find((r) => r.step === -1 && r.stage === "整個循環");
  if (cycle) tiles.push(tile("整個循環（平均）", `${ms(cycle.avg_ms)} ms`,
    [["最近", `${ms(cycle.last_ms)} ms`], ["完成次數", cycle.count]]));
  for (const [step, s] of Object.entries(stats.steps)) {
    const rows = [["最近一次", `${ms(s.last_wall_ms)} ms`], ["執行次數", s.runs]];
    let headline = `${ms(s.avg_wall_ms)} ms`;
    if (s.effective_msps != null) {
      headline = `${s.effective_msps.toFixed(2)} MS/s`;
      rows.unshift(["平均耗時", `${ms(s.avg_wall_ms)} ms`], ["USB 資料量", `${s.usb_mb_s.toFixed(1)} MB/s`],
        ["有效接收比例", `${s.duty_pct.toFixed(1)} %`]);
    } else if (s.sweeps_per_s != null) {
      headline = `${s.sweeps_per_s.toFixed(2)} sweeps/s`;
      rows.unshift(["平均耗時", `${ms(s.avg_wall_ms)} ms`],
        ["穩態掃描速率", s.run_sweeps_per_s == null ? "—" : `${s.run_sweeps_per_s.toFixed(1)} /s`],
        ["掃描頻寬速率", `${s.ghz_per_s.toFixed(2)} GHz/s`], ["異常次數", s.bad_sweeps],
        ["串流錯誤", s.stream_errors ?? "—"]);
    }
    tiles.push(tile(name(Number(step)), headline, rows));
  }
  $("#speed-tiles").replaceChildren(...tiles);
  updateTimeline(stats.timeline);
}

function tile(label, value, rows) {
  return el("div", { className: "tile" }, el("div", { className: "muted" }, label),
    el("div", { className: "big" }, value),
    el("dl", {}, ...rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, String(v))])));
}

function updateTimeline(events) {
  if (!events.length) {
    $("#timeline").replaceChildren(el("div", { className: "muted" }, "完成一個循環後顯示"));
    return;
  }
  const total = Math.max(...events.map((e) => e.start_ms + e.ms));
  const lanes = new Map();
  for (const e of events.filter((x) => x.stage !== "步驟合計")) {
    if (!lanes.has(e.stage)) lanes.set(e.stage, []);
    lanes.get(e.stage).push(e);
  }
  const rows = [...lanes].map(([stage, items]) => {
    const track = el("div", { className: "track" }, ...items.map((e) => {
      const bar = el("div", { className: "bar" });
      bar.style.left = `${e.start_ms / total * 100}%`;
      bar.style.width = `${e.ms / total * 100}%`;
      bar.onpointermove = (ev) => tooltip(ev, `${stepLabel(e.step)} · ${stage}\n起 ${ms(e.start_ms)} ms，耗時 ${ms(e.ms)} ms`);
      bar.onpointerleave = () => tooltip(null);
      return bar;
    }));
    return el("div", { className: "lane" }, el("span", { title: stage }, stage), track);
  });
  rows.push(el("div", { className: "muted hint" }, `全長 ${ms(total)} ms`));
  $("#timeline").replaceChildren(...rows);
}

// ── 輪詢 ────────────────────────────────────────────────
const SPECTRUM_POINTS = 1600;
let lastLog = "";
async function poll() {
  const serial = state.serial;
  if (!serial) return;
  const query = new URLSearchParams({
    iq_since: state.iqSince, sweep_since: state.sweepSince,
    points: SPECTRUM_POINTS,   // 固定點數，調整視窗大小時瀑布圖歷史才不會被清掉
  });
  if (state.sweepStep != null) query.set("step", state.sweepStep);
  if (state.view) { query.set("lo", state.view[0]); query.set("hi", state.view[1]); }
  const requestedView = state.view;
  const data = await api(`/api/devices/${serial}/live?${query}`);
  if (serial !== state.serial) return;

  const changed = data.running !== state.running || data.progress.step !== state.activeStep;
  const started = data.running && !state.running;
  state.running = data.running;
  state.activeStep = data.progress.step;
  if (data.chain && data.running) state.chain = data.chain;
  if (changed) renderChain();
  if (started) { state.iqSince = 0; state.sweepSince = 0; state.waterfall = []; }

  const badge = $("#dev-state");
  badge.textContent = data.stopping ? "停止中" : data.running ? "● 執行中" : data.error ? "✖ 錯誤停止" : "閒置";
  badge.className = "badge" + (data.running ? " run" : data.error ? " err" : "");
  badge.title = data.error || "";
  $("#dev-progress").textContent = data.progress.cycle
    ? `循環 ${data.progress.cycle}${data.progress.loops ? " / " + data.progress.loops : ""}` : "";
  $("#btn-start").disabled = data.running;
  $("#btn-stop").disabled = !data.running || data.stopping;

  const select = $("#sweep-step");
  const options = ["", ...data.sweep_steps.map(String)];
  if ([...select.options].map((o) => o.value).join() !== options.join()) {
    select.replaceChildren(...options.map((v) =>
      el("option", { value: v }, v === "" ? "自動跟隨" : stepLabel(Number(v)))));
    select.value = state.sweepStep ?? "";
  }
  if (data.sweep && requestedView === state.view) updateSweep(data.sweep);
  updateIq(data.iq, data.iq_keys);
  updateStats(data.stats);
  renderTelemetry(data.telemetry);

  const log = JSON.stringify(data.log);
  if (log !== lastLog) {
    lastLog = log;
    $("#log").replaceChildren(...data.log.slice().reverse().map((entry) =>
      el("div", { className: entry.level }, `${new Date(entry.t * 1000).toLocaleTimeString()}  ${entry.message}`)));
  }
}

async function pollLoop() {
  try {
    await poll();
  } catch (error) {
    showError(error.status === 404 ? "裝置已釋放" : `連線中斷：${error.message}`);
    if (error.status === 404) goHome();
  }
  setTimeout(pollLoop, settings.interval);
}

// ── 事件 ────────────────────────────────────────────────
function redrawAll() {
  buildLut();
  drawSpectrum();
  drawWaterfall();
  state.iqCards.forEach(drawIqCard);
}

function bind() {
  $("#home").onclick = goHome;
  $("#menu-device").ontoggle = () => { if ($("#menu-device").open) refreshDevices().catch((e) => showError(e.message)); };
  $$(".menu").forEach((menu) => menu.addEventListener("toggle", () => {
    if (menu.open) $$(".menu").forEach((other) => { if (other !== menu) other.open = false; });
  }));
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".menu") && e.target.isConnected) $$(".menu").forEach((m) => { m.open = false; });
  });

  for (const key of ["interval", "colormap", "dbmin", "dbmax", "ymin", "ymax"]) {
    const input = $("#set-" + key);
    input.value = settings[key];
    input.onchange = () => {
      settings[key] = key === "colormap" ? input.value : Number(input.value);
      writeStorage("settings", settings);
      redrawAll();
    };
  }

  const actions = {
    "save-preset": async () => {
      if (!state.chain) throw new Error("請先選擇裝置");
      const name = prompt("任務鏈名稱");
      if (name) await refreshPresets(await api("/api/presets", { name, chain: state.chain }));
    },
    "load-default": async () => useChain(state.defaultChain),
    "export": async () => {
      if (!state.chain) throw new Error("請先選擇裝置");
      const url = URL.createObjectURL(new Blob([JSON.stringify(state.chain, null, 2)], { type: "application/json" }));
      el("a", { href: url, download: "bladerf_chain.json" }).click();
      URL.revokeObjectURL(url);
    },
    "import": async () => $("#import-file").click(),
  };
  $$("[data-act]").forEach((button) => { button.onclick = guard(actions[button.dataset.act]); });
  $("#import-file").onchange = guard(async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (file) useChain(JSON.parse(await file.text()));
  });

  $$("[data-add]").forEach((button) => {
    button.onclick = () => { state.chain.steps.push(structuredClone(NEW_STEP[button.dataset.add])); chainChanged(true); };
  });
  $("#chain-loops").onchange = (e) => { state.chain.loops = Number(e.target.value); chainChanged(); };
  $("#chain-continue").onchange = (e) => { state.chain.continue_on_error = e.target.checked; chainChanged(); };

  const device = (action, body = {}) => api(`/api/devices/${state.serial}/${action}`, body);
  $("#btn-start").onclick = guard(async () => {
    showError("");
    await device("start", { chain: state.chain });
    resetPlots();
  });
  $("#btn-stop").onclick = guard(() => device("stop"));
  $("#btn-release").onclick = guard(async () => { await device("disconnect"); goHome(); });
  $("#btn-reset-stats").onclick = guard(() => device("reset_stats"));
  $("#btn-hold").onclick = guard(async () => { await device("reset_hold"); state.sweepSince = 0; });
  $("#btn-zoom").onclick = () => setView(null);
  $("#sweep-step").onchange = (e) => {
    state.sweepStep = e.target.value === "" ? null : Number(e.target.value);
    setView(null);
  };
  $$("[data-trace]").forEach((box) => { box.onchange = drawSpectrum; });
  $$("[data-tab]").forEach((button) => {
    button.onclick = () => {
      $$("[data-tab]").forEach((b) => b.classList.toggle("active", b === button));
      $("#tab-monitor").hidden = button.dataset.tab !== "monitor";
      $("#tab-info").hidden = button.dataset.tab !== "info";
      if (button.dataset.tab === "monitor") redrawAll();
    };
  });
  window.addEventListener("resize", drawSpectrum);
  spectrumEvents();
}

(async function init() {
  buildLut();
  bind();
  await guard(async () => { await refreshPresets(); await refreshDevices(); })();
  pollLoop();
  setInterval(() => { if (!state.serial) refreshDevices().catch(() => {}); }, 3000);
})();
