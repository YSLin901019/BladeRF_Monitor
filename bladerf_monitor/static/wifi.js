"use strict";
// WiFi 解碼頁：DSSS / OFDM / DJI 的計數、解碼結果、速度與離線測試。
// 共用工具在 app.js，這個檔只定義函式與常數，先載入。

const BAND_NAMES = {
  "2.4": "2.4 GHz", "2.4v": "2.4 GHz（DJI 上移 15 MHz）", "5.8": "5.8 GHz（ch 149–157）", "5.8v": "5.8 GHz（ch 157–165）",
  "5.1": "5.1 GHz（ch 36–44）", "5.1v": "5.1 GHz（ch 40–48）",
  "2.4all": "2.4 GHz 雙天線（xA9）", "5.8all": "5.8 GHz 雙天線（xA9）",
};
const OFDM_RESULTS = {   // 主機解一個視窗的結果；順序是顯示順序，說明在 help.js 的 code/…
  ok: "FCS 正確", bad_fcs: "FCS 錯誤", not_mgmt: "不是管理 frame", other_rate: "不是 6 Mbit/s", skip_len: "長度不符",
  bad_signal: "SIGNAL 錯誤", no_ltf: "找不到 LTF", short: "太短",
};
const VIZ = ["#338ced", "#e76624", "#00a888"];
const WIFI_FRAME_LIMIT = 300;

const bandPlan = (band) => state.bands?.[band];
const wifiLimit = (band) => bandPlan(band)?.dual ? 3 : state.info?.iwave?.wifi_channels || 3;
const bandOptions = () => {
  const iwave = state.info?.iwave, names = Object.keys(state.bands || {});
  return (names.length ? names : ["2.4"]).map((b) => {
    const dual = bandPlan(b)?.dual;
    return [b, BAND_NAMES[b] || b, (iwave ? iwave.bands.includes(b) : !dual) ? "" : dual ? "需要 xA9 影像" : "目前不支援"];
  });
};
/** 5.1 GHz 沒有 DJI 通道；雙天線頻段的 dji_mhz 是 null，有 4 個。 */
const bandHasDji = (band) => bandPlan(band)?.dji_mhz?.length !== 0;
const antennaOptions = (o) => bandPlan(o.band)?.dual ? [...CHANNELS, [2, "RX1 + RX2"]] : CHANNELS;

function setBand(o, band) {
  const plan = bandPlan(band);
  o.band = band;
  if (!plan) return;
  const preferred = plan.wifi.length > 3 ? [1, 6, 11] : plan.wifi;
  o.wifi_channels = preferred.slice(0, wifiLimit(band));
  o.dsss = plan.dsss;
  if (!bandHasDji(band)) o.dji = false;
  o.gain_db = plan.gain_db;
  if (!plan.dual && o.channel > 1) o.channel = 0;
}

/** 補齊之前存的設定：沒有縮放的用預設值；這個頻段已經沒有的頻道（5.8v 以前是 153–161）拿掉，否則畫面上取消不掉。 */
function updateDecodeStep(o) {
  o.wifi_shift ??= WIFI_SHIFT;
  o.ofdm_shift ??= OFDM_SHIFT;
  const plan = bandPlan(o.band);
  if (!plan) return o;
  const kept = o.wifi_channels.filter((c) => plan.wifi.includes(c));
  if (kept.length < o.wifi_channels.length) o.wifi_channels = kept.length ? kept : plan.wifi.slice(0, wifiLimit(o.band));
  return o;
}

const WIFI_SHIFT = 12, OFDM_SHIFT = 10;           // 預設值，與 detector.py 相同；wifi_shift 是 DSSS
const OLD_WIFI_SHIFT = 15, OLD_OFDM_SHIFT = 12;   // 以前的預設值
const shiftOptions = (base) => [8, 9, 10, 11, 12, 13, 14, 15].map((n) => [n, n === base ? `${n}（預設）`
  : n < base ? `${n}（靈敏度 +${6 * (base - n)} dB）` : `${n}（靈敏度 −${6 * (n - base)} dB）`]);
/** 紀錄與結果當時用的值；較早的沒有存，都是以前的預設值。 */
const wifiShiftOf = (o) => o?.wifi_shift ?? OLD_WIFI_SHIFT;
const ofdmShiftOf = (o) => o?.ofdm_shift ?? OLD_OFDM_SHIFT;
const shiftNote = (o) => (o?.dsss && wifiShiftOf(o) !== WIFI_SHIFT ? ` · DSSS 縮放 ${wifiShiftOf(o)}` : "")
  + (o?.ofdm && ofdmShiftOf(o) !== OFDM_SHIFT ? ` · OFDM 縮放 ${ofdmShiftOf(o)}` : "");

/** 預設值由 12 改成 10 時，瀏覽器存著的 12 多半只是當時的預設，換一次；之後自己選的 12 會保留。 */
function moveOldShift(storage) {
  if (storage.getItem("blademon.ofdmShift")) return;
  const move = (o) => { if (o?.ofdm_shift === OLD_OFDM_SHIFT) o.ofdm_shift = OFDM_SHIFT; };
  for (const key of Object.keys(storage).filter((k) => /^blademon\.(wifiForm|labForm|chain\..+)$/.test(k))) {
    const saved = JSON.parse(storage.getItem(key));
    move(saved);
    saved?.chain?.steps?.forEach(move);
    storage.setItem(key, JSON.stringify(saved));
  }
  storage.setItem("blademon.ofdmShift", String(OFDM_SHIFT));
}

/** 解碼步驟的欄位，WiFi 頁與任務串共用。 */
const DECODE_FIELDS = [
  { key: "band", label: "頻段", kind: "select", options: bandOptions, set: setBand, rerender: true, cls: "wide full" },
  { key: "wifi_channels", label: "Wi-Fi 頻道", kind: "chips", cls: "wide full", rerender: true,
    options: (o) => bandPlan(o.band)?.wifi || o.wifi_channels, max: (o) => wifiLimit(o.band) },
  { key: "dsss", label: "DSSS", kind: "check", rerender: true, disabled: (o) => bandPlan(o.band)?.dsss === false },
  { key: "ofdm", label: "OFDM", kind: "check", rerender: true },
  { key: "dji", label: "同時收 DJI", kind: "check", disabled: (o) => !bandHasDji(o.band) },
  { key: "channel", label: "天線", kind: "select", options: antennaOptions, help: "antenna" },
  { key: "bandwidth_mhz", label: "頻寬 (MHz)", help: "decode_bandwidth" },
  { key: "gain_db", label: "增益 (dB)", help: "decode_gain" }, { key: "dwell_ms", label: "停留時間 (ms)" },
  { key: "wifi_shift", label: "DSSS 縮放", kind: "select", options: () => shiftOptions(WIFI_SHIFT), disabled: (o) => !o.dsss },
  { key: "ofdm_shift", label: "OFDM 縮放", kind: "select", options: () => shiftOptions(OFDM_SHIFT), disabled: (o) => !o.ofdm },
];
const WIFI_SPECS = [...DECODE_FIELDS, { key: "loops", label: "停留次數 (0 = 持續)", help: "dwells" }];

const iwaveBandwidthWarning = (f) => f.bandwidth_mhz !== 56 && state.info?.iwave?.set_bandwidth === false
  ? "\n▲ 這版 libbladeRF 的 iWaveRx 固定 56 MHz 頻寬" : "";

const WIFI_HALF_WIDTH_MHZ = 8.3;   // 802.11a/g 佔用頻寬的一半
/** 有一部分落在類比濾波器外的 Wi-Fi 頻道。 */
function channelsOutside(f, base, centre) {
  return f.wifi_channels.filter((c) => Math.abs(base + 5 * c - centre) + WIFI_HALF_WIDTH_MHZ > f.bandwidth_mhz / 2);
}

function wifiCalc(f) {
  const plan = bandPlan(f.band);
  if (!plan) return "";
  const iwave = state.info?.iwave;
  const warn = !state.info ? "" : !iwave ? "\n▲ 這版 libbladeRF 沒有 iWaveRx 介面" : !iwave.supported ? "\n▲ 目前的 FPGA 影像不支援 iWaveRx" : "";
  const base = plan.centre_mhz > 5000 ? 5000 : 2407;
  // 56 MHz 已是最寬，外側頻道的邊緣本來就會衰減一些
  const outside = f.bandwidth_mhz < 56 ? channelsOutside(f, base, plan.centre_mhz) : [];
  const narrow = outside.length ? `\n▲ 頻寬 ${f.bandwidth_mhz} MHz 蓋不滿 ch ${outside.join("、")}，這些頻道會變弱` : "";
  const dji = f.dji && plan.dji_mhz?.length ? `\nDJI ${plan.dji_mhz.join("、")} MHz` : "";
  return `中心 ${plan.centre_mhz} MHz · 最多同時 ${wifiLimit(f.band)} 個頻道\n` +
    f.wifi_channels.map((c) => `ch ${c} = ${base + 5 * c} MHz`).join(" · ") + dji + narrow + iwaveBandwidthWarning(f) + warn;
}

/** 頻道數被影像或 libbladeRF 限制時，說明是哪一邊。 */
function wifiLimitNote(info) {
  const iwave = info?.iwave;
  if (!iwave?.supported || iwave.library_wifi === iwave.image_wifi) return "";
  if (iwave.library_wifi < iwave.image_wifi)
    return `板子上的影像可同時解 ${iwave.image_wifi} 個頻道，但目前載入的 libbladeRF 只支援 ${iwave.library_wifi} 個。`;
  const image = info.fpga_images?.length === 1 ? `（${info.fpga_images[0]}）` : "";
  return `板子目前執行的 FPGA 影像${image}一次只能解 ${iwave.image_wifi} 個頻道，更換 libbladeRF 不會增加。` +
    "如果剛把新影像寫進 flash，要拔掉板子的電源再接回才會生效。";
}

function renderWifiLimit() {
  const note = bandPlan(state.wifiForm.band)?.dual ? "" : wifiLimitNote(state.info);
  $("#wifi-limit").hidden = !note;
  $("#wifi-limit span").textContent = note;
  $("#wifi-limit button").hidden = !note || state.info.iwave.library_wifi > state.info.iwave.image_wifi;   // 只有換 libbladeRF 有用時才顯示
}

function wifiChain() {
  const { loops, ...step } = state.wifiForm;
  return {
    chain: { loops: Math.max(0, Math.round(loops)), continue_on_error: false,
      steps: [{ type: "decode", enabled: true, repeats: 1, ...step }] },
    label: `${BAND_NAMES[step.band] || step.band} · ch ${step.wifi_channels.join("/")} · ` +
      `${["dsss", "ofdm"].filter((k) => step[k]).join("+").toUpperCase() || "DJI"} · ${step.dwell_ms} ms${shiftNote(step)}`,
  };
}

// ── 解碼結果 ────────────────────────────────────────────
/** 要顯示的解碼步驟：選定的，或最近跑的那一個。 */
function wifiStep() {
  const steps = state.live?.decode?.steps || [];
  return steps.find((s) => s.step === state.wifiStep) || steps.reduce((a, b) => !a || b.seq > a.seq ? b : a, null);
}

/** 沒有量過的結果碼，用停在同一階段的結果代替。 */
const CODE_FALLBACK = { skip_len: "other_rate", short: "no_ltf" };
const benchCodeUs = (code) => {
  const codes = state.bench?.result?.codes;
  return codes?.[code]?.avg_us ?? codes?.[CODE_FALLBACK[code]]?.avg_us ?? null;
};

/** 主機解碼執行緒的負載（推算）：各結果的視窗數 × 離線測得的平均時間 ÷ 停留時間。 */
function workerLoad(entry) {
  let us = 0;
  for (const [code, count] of Object.entries(entry.results)) {
    if (!count) continue;
    const each = benchCodeUs(code);
    if (each == null) return null;
    us += count * each;
  }
  return us / 1e6 / entry.dwell_s * 100;
}

function decodeTiles(kind, big = true) {
  if (!kind) return [];
  const bad = (kind.ofdm_dropped || 0) + (kind.ofdm_overflow || 0);
  return [
    ["OFDM 視窗", fx(kind.windows_per_s, 0), "個/s", { big }],
    ["DSSS FCS 正確", fx(kind.fcs_ok_per_s, 1), "個/s"],
    ["漏接的視窗", bad, "", { bad: bad > 0 }],
    ["每次停留額外時間", ms(kind.extra_ms), "ms"],
  ];
}

function wifiTiles(entry) {
  const live = state.live;
  const kind = live?.stats?.steps?.[entry.step];
  const c = entry.counts, s = entry.dwell_s;
  const load = workerLoad(entry);
  const lost = c.ofdm_dropped + c.ofdm_overflow + c.ofdm_incomplete;
  const setup = entry.setup;
  return [
    ["OFDM 視窗", setup.ofdm ? fx(c.ofdm_windows / s, 0) : null, "個/s", { big: true, sub: `累計 ${c.ofdm_windows.toLocaleString()}` }],
    ["主機解碼", setup.ofdm ? fx(c.ofdm_decoded / s, 0) : null, "個/s"],
    ["OFDM FCS 正確", setup.ofdm ? c.ofdm_ok.toLocaleString() : null, "個"],
    ["DSSS 找到 SFD", setup.dsss ? fx(c.dsss_sfd / s, 1) : null, "個/s"],
    ["DSSS FCS 正確", setup.dsss ? c.dsss_fcs_ok.toLocaleString() : null, "個", { sub: setup.dsss ? `${fx(c.dsss_fcs_ok / s, 1)} 個/s` : "" }],
    ...(setup.dji ? [
      ["DJI 封包數", c.dji_packets.toLocaleString(), "個", { sub: `${fx(c.dji_packets / s, 2)} 個/s` }],
      ["DJI 解出數", c.dji_decoded.toLocaleString(), "個"],
      ["DJI 解出比例", c.dji_packets ? fx(c.dji_decoded / c.dji_packets * 100, 1) : "—", "%"],
      ["DJI 主機丟棄", c.dji_dropped.toLocaleString(), "個", { bad: c.dji_dropped > 0 }],
    ] : []),
    ["漏接的視窗", setup.ofdm ? lost.toLocaleString() : null, "個", { bad: lost > 0 }],
    ["解碼執行緒負載（推算）", load == null || !setup.ofdm ? null : fx(load, 1), "%", { bad: load > 90 }],
    ["行程 CPU", fx(entry.cpu_s / entry.wall_s * 100, 0), "%"],
    ["偵測器串流", fx(c.stream_bytes / s / 1e6, 1), "MB/s"],
    ["每次停留額外時間", ms((entry.wall_s - s) / entry.dwells * 1e3), "ms"],
    ["停留次數", entry.dwells.toLocaleString(), "次", { sub: kind ? `收聽時間佔 ${fx(kind.listen_pct, 1)}%` : "" }],
  ];
}

/** 歷史紀錄的 DJI 計數：沒收 DJI 是 null；收了但舊紀錄沒存是「未知」，不可當成 0。 */
function djiCount(run, key) {
  const decode = run.kinds?.decode;
  if (!decode) return null;
  const enabled = run.chain?.steps?.some((s) => s.type === "decode" && s.enabled !== false && s.dji);
  return decode[key] ?? (enabled ? "未知" : null);
}

function djiRatio(run) {
  const packets = djiCount(run, "dji_packets"), decoded = djiCount(run, "dji_decoded");
  if (packets === "未知" || decoded === "未知") return "未知";
  return packets ? decoded / packets * 100 : null;
}

/** [標籤, 取值, 哪一邊較好, 格式, 單位]，任務串的數字方塊、歷史紀錄與比較共用。 */
const DJI_METRICS = [
  ["DJI 封包數", (r) => djiCount(r, "dji_packets"), null, (v) => v.toLocaleString(), "個"],
  ["DJI 解出數", (r) => djiCount(r, "dji_decoded"), null, (v) => v.toLocaleString(), "個"],
  ["DJI 解出比例", djiRatio, "high", (v) => typeof v === "number" ? fx(v, 1) : v, "%"],
  ["DJI 主機丟棄", (r) => djiCount(r, "dji_dropped"), "low", (v) => v.toLocaleString(), "個"],
];

/** 沒收 DJI 時沒有方塊。 */
function djiTiles(run) {
  if (djiCount(run, "dji_packets") == null) return [];
  return DJI_METRICS.map(([label, get, , fmt, unit]) => {
    const v = get(run), known = typeof v === "number";
    return [label, v == null ? "—" : fmt(v), known ? unit : "", { bad: label === "DJI 主機丟棄" && known && v > 0 }];
  });
}

/** 累計的計數，滑鼠停留顯示每秒。 */
const countCell = (value, seconds, opt = {}) => value == null ? { v: "—", cls: "muted" }
  : { v: `${opt.prefix || ""}${value.toLocaleString()}`, title: `${fx(value / seconds, 2)} 個/s`, cls: opt.bad && value ? "bad" : "" };

function wifiChannelRows(entry) {
  const count = (value, opt) => countCell(value, entry.dwell_s, opt);
  return entry.wifi.map((r) => [
    `ch ${r.channel}`, `RX${r.antenna + 1}`,
    count(r.dsss?.sfd), count(r.dsss?.fcs_ok), count(r.dsss?.odid),
    count(r.ofdm?.preambles), count(r.ofdm?.windows, { prefix: entry.wrapped ? "≥ " : "" }),
    count(r.ofdm?.overflow, { bad: true }), count(r.ofdm?.frames)]);
}
const WIFI_CHANNEL_HEADERS = ["頻道", "天線", ["DSSS SFD", "num"], ["DSSS FCS 正確", "num"], ["DSSS ODID", "num"],
  ["OFDM 前導", "num"], ["OFDM 視窗", "num"], ["OFDM 溢位", "num"], ["OFDM FCS 正確", "num"]];

function djiChannelRows(entry) {
  const count = (value, opt) => countCell(value, entry.dwell_s, opt);
  return entry.dji.map((r) => [fx(r.mhz, 1), `RX${r.antenna + 1}`, count(r.cp), count(r.zc), count(r.dropped, { bad: true })]);
}
const DJI_CHANNEL_HEADERS = [["頻率 MHz", "num"], "天線", ["CP 事件", "num"], ["ZC 確認", "num"], ["丟棄", "num"]];

function shareBar(value, total, color = VIZ[0]) {
  return el("div", { className: "share" }, el("i", { style: `width:${total ? value / total * 100 : 0}%;background:${color}` }));
}

/** OFDM 視窗從 FPGA 到解出 frame 的去向。 */
function wifiFunnelRows(entry) {
  const c = entry.counts, total = c.ofdm_windows;
  const row = (name, value, help, bad = false, us = null) => [
    { v: name, help }, shareBar(value, total), { v: value.toLocaleString(), cls: bad && value ? "bad" : "" },
    total ? `${fx(value / total * 100, 1)}%` : "—", us == null ? "—" : fx(us, 0),
    us == null ? "—" : fx(us * value / 1e3 / entry.dwells, 1)];
  return [
    Object.assign(row("收到的視窗", total, "funnel/total"), { rowClass: "sel" }),
    row("略過：太短", c.ofdm_short, "funnel/short"),
    row("略過：缺塊", c.ofdm_incomplete, "funnel/incomplete", true),
    row("丟棄：主機來不及", c.ofdm_dropped, "funnel/dropped", true),
    ...Object.entries(OFDM_RESULTS).filter(([code]) => entry.results[code] != null)
      .map(([code, name]) => row(`解碼：${name}`, entry.results[code], `code/${code}`, false, benchCodeUs(code))),
  ];
}
const WIFI_FUNNEL_HEADERS = ["去向", "比例", ["視窗數", "num"], ["佔比", "num"], ["每個 µs*", "num"], ["每次停留 ms*", "num"]];

function odidSummary(o) {
  if (!o) return "";
  // OpenDroneID 規定 0, 0 代表位置未知
  const at = (lat, lon) => lat == null || lon == null ? null : lat || lon ? `${lat.toFixed(5)}, ${lon.toFixed(5)}` : "未知";
  return [o.serial && `序號 ${o.serial}`, at(o.lat_deg, o.lon_deg) && `位置 ${at(o.lat_deg, o.lon_deg)}`,
    o.alt_geo_m != null && `高度 ${fx(o.alt_geo_m, 1)} m`, o.speed_h_mps != null && `速度 ${fx(o.speed_h_mps, 1)} m/s`,
    at(o.operator_lat_deg, o.operator_lon_deg) && `操作者 ${at(o.operator_lat_deg, o.operator_lon_deg)}`,
    o.operator_id && `操作者 ID ${o.operator_id}`, o.self_id && `說明 ${o.self_id}`].filter(Boolean).join(" · ")
    || `OpenDroneID（${o.present.join("、") || "沒有可用的訊息"}）`;
}

// ── 目標 ────────────────────────────────────────────────
/** OpenDroneID 規定 0, 0 代表位置未知。 */
const position = (lat, lon) => lat == null || lon == null ? null
  : { v: lat || lon ? `${lat.toFixed(5)}, ${lon.toFixed(5)}` : "未知", cls: lat || lon ? "fold" : "muted" };

/** 沒有識別碼的 DJI 以發送時間分成「未知 DJI n」，分不出的合併成一列；說明欄分開列出認不出內容與解不開的筆數。 */
const unidentified = (t) => t.type === "dji" && !t.id;
const targetName = (t) => t.id || { v: t.unknown ? `未知 DJI ${t.unknown}` : unidentified(t) ? "無法識別" : "未提供", cls: "muted" };
const undecodedNote = (n) => `訊號解不開 ${n.toLocaleString()} 筆`;
const unidentifiedNote = (t) => [t.unknown && "內容沒有識別碼，以發送時間區分", t.intact && `內容完整但無法識別 ${t.intact.toLocaleString()} 筆`,
  t.count > (t.intact || 0) && undecodedNote(t.count - (t.intact || 0))].filter(Boolean).join(" · ");

/** 加密的 DJI：INFP 與 CRYP 各一行，沒收到的也列出，列高才不會變。 */
const kindsNote = (t) => Object.entries(t.kinds).map(([name, k]) =>
  `${name}：${k.count ? `${k.count.toLocaleString()} 筆，最後 ${clock(k.t)}` : "尚未收到"}`).join("\n");

/** 目標現在還收不收得到。停止收聽後無從判斷，不能說成消失。 */
const targetState = (t) => t.lost ? "lost" : state.running ? "live" : "idle";
const TARGET_STATES = { live: "● 收到中", lost: "○ 已消失", idle: "■ 已停止" };

function targetTiles(decode) {
  const targets = decode.targets, total = (key) => decode.steps.reduce((sum, s) => sum + s.counts[key], 0);
  const states = Object.entries(TARGET_STATES).map(([key, name]) => [name, targets.filter((t) => targetState(t) === key).length])
    .filter(([, n]) => n).map(([name, n]) => `${name} ${n}`).join(" · ");
  return [
    ["目標數", targets.length.toLocaleString(), "個", { big: true, sub: targets.length ? states : "" }],
    ["最近收到", targets.length ? clock(Math.max(...targets.map((t) => t.t))) : "—", ""],
    ["OpenDroneID", total("odid").toLocaleString(), "筆"],
    ["DJI 解出數", decode.steps.some((s) => s.setup.dji) ? total("dji_decoded").toLocaleString() : null, "個"],
  ];
}

function targetRows(targets) {
  return targets.map((t) => {
    const o = t.odid || {};
    const notes = [t.kinds && kindsNote(t), unidentified(t) ? unidentifiedNote(t) : t.undecoded && undecodedNote(t.undecoded), o.operator_id && `操作者 ID ${o.operator_id}`, o.self_id].filter(Boolean).join(" · ");
    const now = targetState(t);
    const row = [{ v: `${TARGET_STATES[now]}\n${clock(t.t)}`, cls: `state ${now}` }, targetName(t),
      { v: t.type === "dji" ? `DJI DroneID${t.encrypted ? "（加密）" : ""}` : `OpenDroneID（${t.phy.toUpperCase()}）`, cls: "fold" }, t.count.toLocaleString(), fx(t.per_s, 2),
      position(o.lat_deg, o.lon_deg), o.alt_geo_m == null ? "—" : fx(o.alt_geo_m, 1), o.speed_h_mps == null ? "—" : fx(o.speed_h_mps, 1),
      o.direction_deg == null ? "—" : fx(o.direction_deg, 0), position(o.operator_lat_deg, o.operator_lon_deg),
      `${t.type === "dji" ? `${fx(t.mhz, 1)} MHz` : `ch ${t.channel}`} · RX${t.antenna + 1}`,
      t.source, notes ? { v: notes, cls: t.kinds ? "lines" : "wrap" } : "—"];
    return Object.assign(row, { rowClass: now === "lost" ? "lost" : "" });
  });
}
const TARGET_HEADERS = ["狀態", "序號 / ID", "類型", ["次數", "num"], ["平均 筆/s", "num"], "位置", ["高度 m", "num"], ["速度 m/s", "num"], ["航向 °", "num"],
  "操作者位置", "接收", "來源位址", "說明"];

/** 一般 Wi-Fi 的管理 frame 也會解出來，不是目標。 */
const isDroneFrame = (f) => f.type === "dji" || Boolean(f.odid);

function renderWifiTargets(empty) {
  const decode = state.live?.decode;
  const targets = decode?.targets || [];
  fillTiles($("#wifi-target-tiles"), decode?.steps.length ? targetTiles(decode) : [], empty);
  fillTable($("#wifi-targets"), TARGET_HEADERS, targetRows(targets), decode?.steps.length ? "還沒有收到 OpenDroneID 或 DJI DroneID" : empty);
  const frames = state.wifiAllFrames ? state.wifiFrames : state.wifiFrames.filter(isDroneFrame);
  const others = state.wifiFrames.length - frames.length;
  $("#wifi-frames-note").textContent = `最近 ${WIFI_FRAME_LIMIT} 筆` + (others ? `，其中 ${others} 筆一般 Wi-Fi 未列出` : "");
  fillTable($("#wifi-frames"), WIFI_FRAME_HEADERS, wifiFrameRows(frames), "還沒有解出 frame");
}

function wifiFrameRows(frames) {
  return frames.slice().reverse().map((f) => f.type === "dji"
    ? [clock(f.t), "DJI", `${fx(f.mhz, 1)} MHz`, `RX${f.antenna + 1}`, f.valid ? "DroneID" : "DroneID（解碼失敗）", "—", "—", "—",
      { v: f.aircraft_id, cls: "wrap" }]
    : [clock(f.t), f.phy.toUpperCase(), `ch ${f.channel}`, `RX${f.antenna + 1}`,
      `${f.kind}${f.odid?.frame === "nan" ? "（NAN）" : ""}`, f.source,
      f.ssid === "" ? { v: "（隱藏）", cls: "muted" } : f.ssid, f.length, { v: odidSummary(f.odid), cls: "wrap" }]);
}
const WIFI_FRAME_HEADERS = ["時間", "類型", "頻道", "天線", "Frame", "來源位址", "SSID", ["位元組", "num"], "內容"];

function updateWifiFrames(decode, started) {
  if (started) state.wifiFrames = [];
  state.wifiFrames.push(...decode.frames);
  state.wifiFrames.splice(0, state.wifiFrames.length - WIFI_FRAME_LIMIT);
  state.wifiFrameSeq = decode.frame_seq;
}

// ── 離線速度測試 ────────────────────────────────────────
async function refreshBench() {
  state.bench = await api("/api/bench");
  if (state.page === "perf") { renderBench(); renderPerfPage(); }
  if (state.bench.running) setTimeout(() => refreshBench().catch((e) => toast(e.message)), 400);
}

function renderBench() {
  const b = state.bench;
  const r = b?.result;
  const button = $("#bench-start");
  button.disabled = !b?.available || b.running;
  button.textContent = b?.running ? `測試中 ${Math.round(b.progress * 100)}%` : "▶ 執行速度測試";
  $("#bench-note").textContent = b && !b.available ? "這版 libbladeRF 沒有 iWaveRx 介面，無法測試" : b?.error ? `測試失敗：${b.error}`
    : r?.device_busy ? "這次測試時有任務在跑，會搶 CPU，數字偏慢" : "";
  $("#bench-src").textContent = r ? `${stamp(r.t)} · libbladeRF ${r.library} · ${r.machine} ${r.cpus} 核心` : "";
  const replay = (phy) => r?.replays.find((x) => x.phy === phy);
  const wrong = r ? r.windows - r.matched : 0;
  const tiles = r ? [
    ["單執行緒解碼能力", fx(r.windows_per_s, 0), "視窗/s", { big: true }],
    ["每個視窗平均", fx(r.all.avg_us, 0), "µs"], ["p95", fx(r.all.p95_us, 0), "µs"],
    ["結果與預期相符", `${r.matched} / ${r.windows}`, "", { bad: wrong > 0 }],
    ["太短判斷", fx(r.short_check.avg_us, 0), "µs"],
    ["DSSS 串流處理", fx(replay("dsss").realtime, 0), "× 即時", { bad: replay("dsss").realtime < 1 }],
    ["OFDM 串流處理", fx(replay("ofdm").realtime, 1), "× 即時", { bad: replay("ofdm").realtime < 1 }],
  ] : [];
  fillTiles($("#bench-tiles"), tiles, b ? "尚未測試。約 1 秒，不需要裝置，可在任務停止時執行。" : "讀取中…");
  const slowest = r ? Math.max(...Object.values(r.codes).map((c) => c.avg_us)) : 0;
  const line = (code, name, t) => [{ v: name, help: `code/${code}` }, shareBar(t.avg_us, slowest), fx(t.avg_us, 0), fx(t.p50_us, 0),
    fx(t.p95_us, 0), fx(t.max_us, 0), t.calls.toLocaleString()];
  fillTable($("#bench-table"), ["OFDM 視窗的結果", "平均", ["平均 µs", "num"], ["p50 µs", "num"], ["p95 µs", "num"], ["最大 µs", "num"], ["次數", "num"]],
    r ? Object.entries(OFDM_RESULTS).filter(([code]) => r.codes[code]).map(([code, name]) => line(code, name, r.codes[code])) : [],
    "尚未測試");
}

// ── 頁面 ────────────────────────────────────────────────
function wifiSeries(fields) {
  const runs = state.runs.filter((r) => r.kind === "decode" && !r.partial);
  return fields.map(([field, name], i) => ({ name, color: VIZ[i],
    points: runs.filter((r) => r[field] != null).map((r) => [r.t, r[field], `${r.run}.${r.step}`]) }));
}

/** 有資料沒能解碼；目標頁的效能列也要顯示，因為可能因此漏掉目標。 */
const decodeLoss = (steps) => steps.reduce((sum, { counts: c }) =>
  sum + c.ofdm_dropped + c.ofdm_overflow + c.ofdm_incomplete + c.dji_dropped, 0);

const wifiEmpty = () => !state.serial ? "尚未連接裝置" : state.running ? "等待第一次停留結束…" : "尚無解碼資料，按「開始解碼」";

/** 功能效能監控頁的「解碼細節」。 */
function renderWifiStatus() {
  const empty = wifiEmpty();
  const live = state.live;
  const entry = wifiStep();
  const steps = live?.decode?.steps || [];
  const select = $("#wifi-step");
  select.hidden = steps.length < 2;
  const key = steps.map((s) => s.step).join();
  if (select._key !== key) {
    select._key = key;
    select.replaceChildren(el("option", { value: "" }, "最近的解碼步驟"),
      ...steps.map((s) => el("option", { value: s.step }, stepLabel(s.step, live.chain))));
    select.value = state.wifiStep ?? "";
  }
  fillTiles($("#wifi-tiles"), entry ? wifiTiles(entry) : [], empty);
  $("#wifi-src").textContent = entry ? `${stepSummary(entry.setup)} · 累計 ${duration(entry.dwell_s)}` : "";
  fillTable($("#wifi-channels"), WIFI_CHANNEL_HEADERS, entry ? wifiChannelRows(entry) : [], empty);
  $("#wifi-wrap").textContent = entry?.wrapped ? "FPGA 的視窗計數只有 8 位元，有的停留收到超過 255 個而回繞：標 ≥ 的是下限；上方的總數由主機計數，不受影響。縮短停留時間可避免。" : "";
  $("#wifi-dji-panel").hidden = !entry?.setup.dji;
  if (entry?.setup.dji) fillTable($("#wifi-dji"), DJI_CHANNEL_HEADERS, djiChannelRows(entry), "沒有收到 DJI 通道的計數");
  fillTable($("#wifi-funnel"), WIFI_FUNNEL_HEADERS, entry?.setup.ofdm ? wifiFunnelRows(entry) : [],
    entry && !entry.setup.ofdm ? "這個步驟沒有開 OFDM" : empty);

  const rate = { unit: "個/s" };
  lineChart($("#ch-wifi-ofdm"), wifiSeries([["windows_per_s", "收到視窗"], ["decoded_per_s", "主機解碼"]]), { title: "OFDM（個/s，每次停留）", ...rate });
  lineChart($("#ch-wifi-dsss"), wifiSeries([["sfd_per_s", "找到 SFD"], ["fcs_ok_per_s", "FCS 正確"]]), { title: "DSSS（個/s，每次停留）", ...rate });
  lineChart($("#ch-wifi-extra"), wifiSeries([["extra_ms", "額外時間"]]), { title: "每次停留的額外時間 (ms)", unit: "ms" });
  lineChart($("#ch-wifi-cpu"), wifiSeries([["cpu_pct", "行程 CPU"]]), { title: "行程 CPU（%，100 = 一個核心）", unit: "%" });

  const { image } = state.fpga ? fpgaSelection() : { image: null };
  $("#wifi-fpga-src").textContent = image ? image.name : "";
  fillTable($("#wifi-fpga"), FPGA_BLOCK_HEADERS,
    image ? fpgaBlockRows(image, (b) => ["wifi", "decode"].includes(b.group)) : [],
    image ? "這個影像只有總量，沒有分區資料" : "影像未知");
}

function renderWifiPage() {
  renderWifiTargets(wifiEmpty());
}
