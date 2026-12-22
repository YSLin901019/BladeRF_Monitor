"use strict";
// 「YOLO 辨識」頁：設定與最新影像、多頻點偵測兩個檢視，以及「複合效能監控」頁的 YOLO 部分。共用 app.js 的元件，只在這一頁顯示時才向伺服器要資料。
// 說明文字在 yolo-help.js，鍵是 yolo/<名稱>。

const Yolo = (() => {
  const wall = location.pathname === "/detections";   // 多頻點偵測的全螢幕版面：不顯示選單與上方列
  const fmt = (v) => ChartKit.fmt(v);
  const path = (name) => `/api/yolo/${name}`;
  const helped = (node, key) => withHelp(node, `yolo/${key}`);
  const helpSpan = (text, key) => helped(el("span", {}, text), key);

  const STATES = { idle: ["待機", ""], starting: ["啟動中", "warn"], running: ["辨識中", "run"], stopping: ["停止中", "warn"], error: ["錯誤", "err"] };
  const MAX_POINTS = 300;
  let options = null, status = null, unavailable = "", timer = 0, optionsAt = 0, ticking = false;
  let view = "monitor";
  let frames = [], lastSeq = 0, chartRun = null, shownImage = "", formKey = "";
  let charts = null;

  // ── 設定表單 ────────────────────────────────────────────
  const source = () => status.settings.source.type;
  const fpgaStft = () => source() === "bladerf_stft";
  const usesBoard = () => source() === "bladerf" || fpgaStft();
  const receiveMode = () => status.settings.rf.receive_mode;
  const iwave = () => receiveMode() === "iwave";
  const iwaveIq = () => source() === "bladerf" && iwave();      // iWaveRx 的 IQ 只有兩種取樣率
  const ownStream = () => iwave() || fpgaStft();               // 緩衝區由 iWaveRx 或 FPGA 時頻圖的串流自己決定
  const SECTIONS = { stream: "rf" };                           // 表單區塊對應的設定區塊，沒列的同名
  const isFile = () => ["iq_file", "spectrogram_file"].includes(source());
  const entries = (object) => Object.entries(object);

  function fileOptions() {
    const spectrogram = source() === "spectrogram_file";
    const files = spectrogram ? options.spectrogram_files : options.iq_files;
    return [["", files.length ? "（請選擇）" : `（data/yolo/${spectrogram ? "spectrogram" : "iq"} 沒有檔案）`],
      ...files.map((f) => [f.name, `${f.name}（${(f.size / 1048576).toFixed(1)} MB）`])];
  }

  /** 來源全部列出；目前連接的裝置做不到的不能選。 */
  const sourceOptions = () => entries(options.sources).map(([key, label]) =>
    [key, label, key === "bladerf_stft" && whyNot("stft") ? "目前的影像或 libbladeRF 不支援" : ""]);

  function modelOptions() {
    const names = { hailo: "HailoRT", ultralytics: "Ultralytics" };
    return [["none", "不推論（只量測前段）"], ...options.models.map((m) =>
      [m.path, `${m.name}  [${options.backends[m.backend] ? m.backend : `本機未安裝 ${names[m.backend]}`}]  ${m.dir}`])];
  }

  const FORMS = {
    source: [
      { key: "type", label: "來源", kind: "select", options: sourceOptions, cls: "full" },
      { key: "file", label: "檔案", kind: "select", options: fileOptions, show: isFile, cls: "full" },
      { key: "serial", label: "bladeRF", kind: "select", show: usesBoard, cls: "full",
        options: () => [["", "目前連接的裝置"], ...state.devices.map((d) => [d.serial, `${d.serial.slice(0, 16)}…`])] },
      { key: "queue_depth", label: "佇列深度" },
      { key: "pipelined", label: "擷取與處理分執行緒", kind: "check" },
      { key: "realtime", label: "依擷取時長節流", kind: "check", show: () => !usesBoard(), cls: "full" },
    ],
    rf: [
      { key: "receive_mode", label: "接收模式", kind: "select", show: usesBoard, cls: "full",
        options: () => [["iwave", "iWaveRx", !fpgaStft() && state.info && !state.info.iwave?.iq ? "目前不支援" : ""], ["quick", "quick tune 換頻"], ["normal", "一般換頻"]] },
      { key: "antenna", label: "天線", kind: "select", show: usesBoard, options: () => CHANNELS },
      { key: "frequencies_mhz", label: "中心頻率 (MHz，逗號分隔)", kind: "list", cls: "full" },
      { key: "gain_db", label: "增益 (dB)" },
      { key: "sample_rate_msps", label: "取樣率 (MS/s)", kind: "select", show: iwaveIq, options: () => iqRateOptions() },
      { key: "sample_rate_msps", label: "取樣率 (MS/s)", show: () => !iwaveIq(), disabled: fpgaStft },
      { key: "bandwidth_mhz", label: "類比頻寬 (MHz)" },
      { key: "capture_ms", label: "擷取長度 (ms)" },
      { key: "hop", label: "每次擷取換下一個頻點", kind: "check" },
      { key: "stft_bins", label: "頻率 bin 數", kind: "select", show: fpgaStft, cls: "full",
        options: [[312, "312（內插到 160 kHz 格點）"], [416, "416（FPGA 原始輸出）"]] },
      { key: "quick_tune", label: "Quick tune 預載", kind: "select", show: () => usesBoard() && receiveMode() === "quick", cls: "full",
        options: [["list", "只預載上面的頻點"], ["grid", "119 格點 + 上面的頻點"]] },
    ],
    stream: [
      { key: "num_buffers", label: "緩衝區個數", disabled: ownStream },
      { key: "buffer_size", label: "緩衝區大小（樣本）", kind: "select", disabled: ownStream, options: () => options.profile.buffer_sizes.map((n) => [n, n.toLocaleString()]) },
      { key: "num_transfers", label: "USB 同時傳輸數", disabled: ownStream },
      { key: "timeout_ms", label: "接收逾時 (ms)", disabled: () => iwaveIq() },
      { key: "settle_ms", label: "一般換頻穩定時間 (ms)", disabled: iwave },
      { key: "quick_settle_ms", label: "quick tune 穩定時間 (ms)", disabled: iwave },
      { key: "gain_settle_ms", label: "改增益穩定時間 (ms)", disabled: iwave },
    ],
    spectrogram: [
      { key: "fft_size", label: "FFT size" },
      { key: "fft-preset", target: "fft_size", label: "常用 FFT size", kind: "select", get: () => 0,
        options: [[0, "選擇…"], ...[256, 320, 384, 512, 768, 1024].map((n) => [n, String(n)])] },
      { key: "overlap", label: "Overlap（0–0.95）" },
      { key: "window", label: "窗函數", kind: "select", options: () => entries(options.windows) },
      { key: "kaiser_beta", label: "Kaiser β", show: () => status.settings.spectrogram.window === "kaiser" },
      { key: "torch_threads", label: "torch 執行緒（0＝預設）" },
      { key: "engine", label: "引擎", kind: "select", cls: "full",
        options: () => [["torch", options.engines.torch ? "torch" : "torch（未安裝，改用 numpy）"], ["numpy", "numpy"]] },
    ],
    model: [
      { key: "path", label: "模型檔", kind: "select", cls: "full",
        options: modelOptions },
      { key: "input_auto", label: "輸入尺寸依模型檔", kind: "check" },
      { key: "blur", label: "GaussianBlur 3×3", kind: "check" },
      { key: "input_height", label: "輸入高 H", disabled: (m) => m.input_auto },
      { key: "input_width", label: "輸入寬 W", disabled: (m) => m.input_auto },
      { key: "conf", label: "信心門檻" },
      { key: "iou", label: "NMS IoU" },
      { key: "unknown_suppress_iou", label: "Unknown 壓制 IoU" },
    ],
    runtime: [
      { key: "acq_cpus", label: "擷取執行緒 CPU（例：0）", kind: "text", placeholder: "不限制" },
      { key: "proc_cpus", label: "處理執行緒 CPU（例：1-3）", kind: "text", placeholder: "不限制" },
      { key: "max_fps", label: "處理速率上限 FPS（0＝不限）", cls: "full" },
    ],
  };
  for (const [section, specs] of entries(FORMS)) {
    for (const spec of specs) spec.help = spec.target ? `yolo.${spec.key}` : `yolo.${section}.${spec.key}`;
  }

  /** 設定或選項有變才重畫，正在輸入時不動，才不會蓋掉使用者打到一半的內容。 */
  function renderForms(force = false) {
    if (!options) return;
    const key = JSON.stringify([status.settings, options, state.devices.map((d) => d.serial), state.info?.iwave]);
    const typing = document.activeElement?.closest?.("#yolo-settings .form");
    if (!force && (key === formKey || typing)) return;
    formKey = key;
    for (const [section, specs] of entries(FORMS)) {
      const target = SECTIONS[section] || section;
      const values = structuredClone(status.settings[target]);
      renderFields($(`#yolo-form-${section}`), specs, values, (spec) => {
        const name = spec.target || spec.key;
        sendPatch({ [target]: { ...paired(target, name, values), [name]: values[spec.key] } });
      }, section === "spectrogram" && fpgaStft());
    }
    $("#yolo-stream").hidden = !usesBoard();
    $("#yolo-stft-fixed").hidden = !fpgaStft();
    $("#yolo-stft-default").disabled = fpgaStft();
    renderRfFixed();
  }

  async function sendPatch(patch) {
    try {
      const result = await api(path("settings"), patch);
      status.settings = result.settings;
      if (result.restarted) toast("設定已更新，來源／模型重新啟動中…", "ok");
    } catch (error) {
      toast(error.message);
    }
    renderForms(true);
    await refresh();
  }

  /** 換接收模式時，新模式做不到的取樣率一起改掉，不必先改取樣率才能換。 */
  function paired(section, name, values) {
    if (section === "rf" && name === "receive_mode" && source() === "bladerf") {
      const rate = values.sample_rate_msps;
      if (values.receive_mode === "iwave" ? ![76.8, 61.44].includes(rate) : rate > 61.44) return { sample_rate_msps: 61.44 };
    }
    return {};
  }

  /** 由設定算出來的接收內容，以及和訓練條件不同時的提醒。 */
  function renderRfFixed() {
    const rf = status.settings.rf, p = options.profile, trained = [["取樣率", "sample_rate_msps", p.sample_rate_hz / 1e6, "MS/s"],
      ["類比頻寬", "bandwidth_mhz", p.bandwidth_hz / 1e6, "MHz"], ["擷取長度", "capture_ms", p.capture_duration_s * 1e3, "ms"]];
    const g = status.geometry;
    const samples = Math.floor(rf.sample_rate_msps * 1e3 * rf.capture_ms / 8192) * 8192;
    kv("#yolo-rf-fixed", fpgaStft() ? [
      ["取樣率", "61.44 MS/s（FPGA 固定）"], ["保留頻寬", "50 MHz（固定），類比頻寬只影響濾波器"],
      ["FPGA 擷取", `${g.frames.toLocaleString()} 幀（${(g.frames * g.time_res_s * 1e3).toFixed(2)} ms），${iwave() && state.info?.iwave?.stft_stream === false ? "每次重開串流" : "串流持續開啟"}`],
    ] : [
      ["擷取時長", `${samples.toLocaleString()} 點（${(samples / rf.sample_rate_msps / 1e3).toFixed(3)} ms，8192 點的整數倍）`],
      ...(usesBoard() ? [["類比頻寬", iwave() && state.info?.iwave?.set_bandwidth === false ? "56 MHz（這版 iWaveRx 固定），時頻圖仍取中間的設定值" : ""],
        ["串流", iwave() ? "由 iWaveRx 設定，持續開啟" : `SC16_Q11，${rf.num_buffers}×${rf.buffer_size}，${rf.num_transfers} transfers`]] : []),
    ]);
    const differs = trained.filter(([, key, value]) => Math.abs(rf[key] - value) > 1e-6 && !(fpgaStft() && key !== "capture_ms"));
    $("#yolo-rf-warn").textContent = differs.length ? `和模型的訓練條件不同：${differs.map(([name, key, value, unit]) => `${name} ${rf[key]}（訓練時 ${value} ${unit}）`).join("、")}。偵測結果可能不準。` : "";
  }

  function kv(selector, rows) {
    $(selector).replaceChildren(...rows.filter(([, v]) => v != null && v !== "")
      .flatMap(([k, v]) => [helped(el("dt", {}, k), k), el("dd", {}, String(v))]));
  }

  // ── 效能監控 ────────────────────────────────────────────
  const SERIES = {
    proc: [["stft", "時頻圖轉換"], ["pre", "前處理"], ["infer", "推論"], ["post", "後處理"]],
    e2e: [["e2e", "端到端"]],
    cpu: [["cpu", "系統總計（平均每核）"], ["proc", "本程式（100%＝一核）"]],
  };

  function createCharts() {
    const series = (name) => SERIES[name].map(([key, label], i) => ({ key, label, color: PALETTE[i] }));
    const legend = (name) => $(`#yolo-legend-${name}`).replaceChildren(...series(name).map((s) => {
      const mark = el("i");
      mark.style.background = s.color;
      return el("span", {}, mark, s.label);
    }));
    legend("proc");
    legend("cpu");
    return {
      proc: new ChartKit.TimeChart($("#yolo-ch-proc"), series("proc"), { stack: true, unit: "ms" }),
      e2e: new ChartKit.TimeChart($("#yolo-ch-e2e"), series("e2e"), { unit: "ms" }),
      cpu: new ChartKit.TimeChart($("#yolo-ch-cpu"), series("cpu"), { unit: "%", xLabel: (p) => clock(p.t) }),
    };
  }

  function renderState() {
    $("#page-yolo").classList.toggle("unavailable", !status);
    const [text, cls] = STATES[status?.state] || ["無法使用", "err"];
    const pill = $("#yolo-pill");
    pill.className = `pill ${cls}`;
    pill.querySelector(".t").textContent = text;
    const busy = ["running", "starting"].includes(status?.state);
    $("#yolo-start").disabled = !status || busy || status.state === "stopping";
    $("#yolo-stop").disabled = !busy;
    if (view === "monitor") $("#yolo-summary").textContent = summary();
    if (!wall) renderStrip("yolo");
  }
  const summary = () => status?.started_at ? `已執行 ${duration(Math.max(0, status.time - status.started_at))}` : "";

  /** 給複合效能監控頁與效能列的摘要。 */
  function head() {
    const [text, cls] = STATES[status?.state] || [unavailable ? "無法使用" : "—", unavailable ? "err" : ""];
    const t = status?.throughput, e2e = status?.stats.stages.e2e, cycle = status?.patrol?.cycle;
    const issues = (level) => (status?.messages || []).filter((m) => m.level === level).length;
    const errors = issues("error"), warnings = issues("warn");
    return { text, cls, summary: summary(), busy: ["running", "starting"].includes(status?.state), problem: unavailable || (status?.state === "error" ? status.error : ""),
      cells: status?.started_at ? [["處理速度", `${fmt(t.process_fps)} FPS`], ["端到端延遲 p50", `${fmt(e2e?.p50_ms)} ms`],
        ["每輪週期", cycle ? `${ms(cycle.average.wall_ms)} ms` : "—"], ["丟棄張數", String(t.dropped), t.dropped ? "warnv" : ""],
        ["錯誤", errors ? `✕ ${errors}` : "0", errors ? "bad" : ""], ["警告", warnings ? `▲ ${warnings}` : "0", warnings ? "warnv" : ""]] : [] };
  }

  function renderTask() {
    const rf = status.settings.rf, t = status.throughput, names = { iwave: "iWaveRx", quick: "quick tune", normal: "一般換頻" };
    const model = status.model?.model_file || status.settings.model.path;
    fillKv("#yolo-task", [["任務", `YOLO 辨識 · ${options?.sources[source()] || source()}`],
      ["正在進行", status.state !== "running" ? "—" : status.latest ? `第 ${status.latest.seq} 張 · ${fmt(status.latest.center_freq_mhz)} MHz` : "等待第一張"],
      ...(usesBoard() ? [["接收模式", names[rf.receive_mode]], ["接收環境", `RX${rf.antenna + 1} · ${rf.gain_db} dB · ${fpgaStft() ? "61.44" : rf.sample_rate_msps} MS/s · BW ${rf.bandwidth_mhz} MHz · ${rf.capture_ms} ms`]] : []),
      ["頻點", `${rf.frequencies_mhz.join(", ")} MHz${rf.hop ? "（每次換下一個）" : ""}`],
      ["模型", !model || model === "none" ? "不推論" : String(model).split("/").pop()],
      ["開始", status.started_at ? stamp(status.started_at) : ""], ["已執行", status.started_at ? duration(Math.max(0, status.time - status.started_at)) : ""],
      ["已處理", `${t.processed} 張，丟棄 ${t.dropped} 張`], ["結果", status.state === "error" ? status.error : STATES[status.state]?.[0], status.state === "error" ? "bad" : ""]]);
  }

  function banner(message) {
    $("#yolo-banner").textContent = message || "";
    $("#yolo-banner").hidden = !message;
  }

  function renderTiles() {
    const t = status.throughput, sys = status.system || {}, stages = status.stats.stages;
    const v = (key, field = "mean_ms") => stages[key] ? fmt(stages[key][field]) : "—";
    const infer = stages["model.infer"];
    const temps = [["Hailo", sys.hailo_temp_c], ["bladeRF", sys.bladerf_temp_c]].filter(([, c]) => c != null).map(([n, c]) => `${n} ${c}°C`).join("・");
    fillTiles($("#yolo-tiles"), [
      ["處理速度", fmt(t.process_fps), "FPS", { sub: `擷取 ${fmt(t.capture_fps)} FPS・丟棄 ${t.dropped}` }],
      ["端到端延遲 p50", v("e2e", "p50_ms"), "ms", { sub: `p95 ${v("e2e", "p95_ms")} ms` }],
      ["時頻圖轉換", v("stft.total"), "ms", { sub: status.stft_engine === "FPGA" ? "由 FPGA 計算，含在擷取內" : `平均・p95 ${v("stft.total", "p95_ms")}・${status.stft_engine}` }],
      ["前處理", v("pre.total"), "ms", { sub: `平均・p95 ${v("pre.total", "p95_ms")}` }],
      ["模型推論", v("model.infer"), "ms", { sub: infer?.mean_ms > 0.05 ? `平均・上限約 ${fmt(1000 / infer.mean_ms)} FPS` : "平均" }],
      ["後處理", v("model.post"), "ms", { sub: `平均・偵測框共 ${t.detections}` }],
      ["CPU 使用率", sys.cpu_total == null ? "—" : fmt(sys.cpu_total), "%", { sub: sys.proc_cpu == null ? "" : `本程式 ${fmt(sys.proc_cpu)}%（${sys.cpu_count} 核）` }],
      ["CPU 溫度", sys.cpu_temp_c == null ? "—" : sys.cpu_temp_c.toFixed(1), "°C", { sub: temps }],
    ]);
  }

  const GROUPS = { acquire: "擷取（來源端）", queue: "佇列", stft: "時頻圖轉換", pre: "前處理", model: "模型", total: "合計" };
  const GROUP_COLORS = { pre: 1, model: 2 };   // PALETTE 的第幾色，其餘用第 0 色
  const TOTALS = new Set(["acquire.total", "stft.total", "pre.total", "model.total", "process.total", "e2e", "queue.wait"]);
  const STAGE_COLUMNS = [["最近", "last"], ["平均", "mean"], ["p50", "p50"], ["p95", "p95"], ["最大", "max"]];

  function renderStages() {
    const { stages, window: size } = status.stats;
    const all = $("#yolo-all-stages").checked;
    const processing = stages["process.total"]?.mean_ms || 0;
    const longest = Math.max(...Object.values(stages).map((s) => s.mean_ms), 1e-9);
    const rows = [];
    let group = null;
    for (const [key, s] of entries(stages)) {
      const total = TOTALS.has(key);
      if (!all && !total) continue;
      if (s.group !== group) {
        group = s.group;
        rows.push(el("tr", { className: "group" }, el("td", { colSpan: 7 }, GROUPS[group] || group)));
      }
      const bar = el("i");
      bar.style.width = `${Math.max(0.5, s.mean_ms / longest * 100).toFixed(1)}%`;
      bar.style.background = PALETTE[GROUP_COLORS[group] || 0];
      const share = ["stft", "pre", "model"].includes(group) && processing ? `${(s.mean_ms / processing * 100).toFixed(0)}%` : "";
      rows.push(el("tr", { className: total ? "total" : "sub" }, helped(el("td", {}, s.label), key),
        ...STAGE_COLUMNS.map(([, field]) => el("td", { className: "num" }, fmt(s[`${field}_ms`]))),
        el("td", {}, el("div", { className: "stagebar" }, el("span", {}, bar), el("small", {}, share)))));
    }
    if (!rows.length) rows.push(el("tr", {}, el("td", { colSpan: 7, className: "empty" }, "開始辨識後顯示")));
    $("#yolo-stages").replaceChildren(
      el("thead", {}, el("tr", {}, el("th", {}, "階段"),
        ...STAGE_COLUMNS.map(([text, field]) => helped(el("th", { className: "num" }, text), `col.${field}`)),
        helped(el("th", { className: "barcol" }, "平均（相對處理合計）"), "col.bar"))),
      el("tbody", {}, ...rows));
    $("#yolo-stats-window").textContent = `最近 ${size} 張的滑動統計・單位 ms・已處理 ${status.throughput.processed} 張`;
  }

  function renderGeometry() {
    const g = status.geometry, w = status.window || {};
    kv("#yolo-geometry", [
      ["hop", `${g.hop} 點（實際 overlap ${(g.overlap_actual * 100).toFixed(1)}%）`],
      ["時頻圖大小", `${g.frames.toLocaleString()} × ${g.freq_bins}（時間 × 頻率）`],
      ["模型輸入", `${g.model_input_hw[0]} × ${g.model_input_hw[1]} × 3`],
      ["縮放比", g.resize_ratio ? `時間 ×${g.resize_ratio[0].toFixed(3)}、頻率 ×${g.resize_ratio[1].toFixed(3)}` : ""],
      ["頻率解析度", `${(g.freq_res_hz / 1e3).toFixed(1)} kHz/bin`],
      ["時間解析度", `${(g.time_res_s * 1e6).toFixed(2)} µs/幀（窗長 ${(g.window_len_s * 1e6).toFixed(2)} µs）`],
      ["保留頻寬", `${(g.kept_bandwidth_hz / 1e6).toFixed(2)} MHz（bin ${g.crop_start}–${g.crop_stop}）`],
      ["捨棄尾端", `${g.discarded_tail_samples} 點`],
      ...(w.enbw_bins ? [["窗 ENBW", `${w.enbw_bins.toFixed(2)} bin（${(w.enbw_bins * g.freq_res_hz / 1e3).toFixed(0)} kHz）`],
        ["最高旁瓣", `${w.highest_sidelobe_db.toFixed(1)} dB`], ["Scalloping", `${w.scalloping_db.toFixed(2)} dB`]] : []),
    ]);
  }

  function renderModel() {
    const m = status.model || {};
    kv("#yolo-model-info", [["後端", m.backend], ["檔案", m.model_file], ["模型輸入", m.input_shape?.join(" × ")],
      ["輸出 head", m.heads?.map((h) => `stride ${h.stride}`).join("、")], ["類別", m.class_names?.join(", ")],
      ["裝置", m.device_ids?.join(", ")], ["備註", m.note]]);
  }

  function renderSystem() {
    const sys = status.system;
    if (!sys?.cpu_per_core) return;
    $("#yolo-cores").replaceChildren(...sys.cpu_per_core.map((v, i) => {
      const fill = el("i");
      fill.style.width = `${Math.min(100, v)}%`;
      const freq = sys.cpu_freq_mhz[i];
      return el("div", { title: freq ? `${freq} MHz` : "" }, `CPU${i} `, el("span", { className: "muted" }, `${fmt(v)}%`), el("span", { className: "track" }, fill));
    }));
    const head = el("thead", {}, el("tr", {}, helped(el("th", {}, "執行緒"), "執行緒"), el("th", { className: "num" }, "CPU %")));
    $("#yolo-threads").replaceChildren(head, el("tbody", {}, ...(sys.threads || []).map((t) =>
      el("tr", {}, el("td", {}, t.name), el("td", { className: "num" }, fmt(t.cpu))))));
    const limit = sys.throttled;
    kv("#yolo-sysinfo", [
      ["負載", (sys.load_avg || []).join(" / ")],
      ["本程式記憶體", `${sys.proc_rss_mb} MB（${sys.proc_threads} 執行緒）`],
      ["系統記憶體", `已用 ${sys.mem_used_pct}%，可用 ${sys.mem_available_mb} MB`],
      ["降頻狀態", limit ? `${limit.raw}${limit.flags.length ? `：${limit.flags.join("、")}` : "（正常）"}` : "無法讀取"],
      ["Hailo 溫度", sys.hailo_temp_c == null ? "" : `${sys.hailo_temp_c} °C`],
      ["bladeRF RFIC 溫度", sys.bladerf_temp_c == null ? "" : `${sys.bladerf_temp_c} °C`],
    ]);
  }

  const RETUNE_NAMES = { iwave: "iWaveRx", quick: "quick tune", full: "完整調諧" };
  /** 一張結果的說明列（序號、增益、換頻…），每段都有說明。 */
  function metaParts(entry, lead) {
    const info = entry.info || {};
    const parts = [helpSpan(`#${entry.seq}`, "seq"), ...lead];
    if (entry.gain_db != null) parts.push(helpSpan(`增益 ${entry.gain_db} dB`, "增益"));
    if (info.retune) parts.push(helpSpan(RETUNE_NAMES[info.retune] || info.retune, "換頻"));
    if (info.clip_ratio != null) parts.push(helpSpan(`削波 ${(info.clip_ratio * 100).toFixed(3)}%`, "削波"));
    parts.push(helpSpan(`${entry.spectrogram_db_range.map(fmt).join(" ~ ")} dB`, "dB 範圍"));
    return parts.flatMap((part, i) => i ? ["・", part] : [part]);
  }

  // 與 render.py 的 BOX_COLORS 相同（那邊是 BGR）
  const BOX_RGB = [[255, 220, 80], [120, 255, 90], [60, 170, 255], [200, 90, 255], [255, 140, 120], [200, 200, 40], [60, 200, 200], [255, 255, 255]];
  function detectionRows(detections) {
    if (!detections.length) return [el("tr", {}, el("td", { colSpan: 5, className: "muted" }, "這張沒有偵測框"))];
    return detections.map((d) => {
      const swatch = el("span", { className: "swatch" });
      swatch.style.background = `rgb(${BOX_RGB[(d.class_id ?? 0) % BOX_RGB.length]})`;
      const num = (text) => el("td", { className: "num" }, text);
      return el("tr", {}, el("td", { title: d.class_name }, swatch, d.class_name), num(d.score.toFixed(2)), num(d.signal_fc_mhz.toFixed(1)),
        num(d.bandwidth_mhz.toFixed(2)), num(`${d.t_start_ms.toFixed(2)}–${d.t_end_ms.toFixed(2)}`));
    });
  }

  async function loadImage(name, query) {
    const response = await fetch(`${path(`image/${name}.jpg`)}?${new URLSearchParams(query)}`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.blob();
  }
  function showImage(img, blob) {
    const old = img.dataset.url;
    img.src = img.dataset.url = URL.createObjectURL(blob);
    if (old) URL.revokeObjectURL(old);
  }

  /** 圖都到了才連同表格一起換，三者一定是同一張；這張已被新的取代時保留舊畫面，下一輪再要。 */
  async function renderLatest() {
    const entry = status.latest;
    if (!entry) { $("#yolo-latest-meta").textContent = "尚無資料"; $("#yolo-dets").replaceChildren(); return; }
    if ($("#yolo-img-pause").checked) return;
    const query = { seq: entry.seq, rotate: Number($("#yolo-img-rotate").checked), boxes: Number($("#yolo-img-boxes").checked),
      cmap: $("#yolo-img-cmap").value || "viridis" };
    const key = JSON.stringify([status.started_at, query]);
    if (key === shownImage) return;
    try {
      const [spec, model] = await Promise.all(["spectrogram", "model_input"].map((name) => loadImage(name, query)));
      showImage($("#yolo-img-spec"), spec);
      showImage($("#yolo-img-model"), model);
    } catch { return; }
    shownImage = key;
    $("#yolo-images").classList.toggle("rotated", Boolean(query.rotate));
    $("#yolo-latest-meta").replaceChildren(...metaParts(entry, [helpSpan(`${fmt(entry.center_freq_mhz)} MHz`, "中心頻率")]),
      ...(entry.kind === "spectrogram" ? ["・", helpSpan("時頻圖由來源提供", "來源提供")] : []));
    $("#yolo-cap-spec").textContent = entry.spectrogram_shape.join(" × ");
    $("#yolo-cap-model").textContent = (entry.input_hw || status.input_hw).join(" × ");
    $("#yolo-dets").replaceChildren(...detectionRows(entry.detections));
  }

  function renderSource() {
    const src = status.source || {};
    if (!src.label) { $("#yolo-source-info").replaceChildren(el("dt", {}, "—"), el("dd", {}, "開始辨識後顯示")); return; }
    const skip = new Set(["name", "label", "provides", "counts", "meta"]);
    const text = (v) => Array.isArray(v) ? v.join(", ") : v && typeof v === "object" ? JSON.stringify(v) : v;
    kv("#yolo-source-info", [["來源", src.label], ...entries(src).filter(([k]) => !skip.has(k)).map(([k, v]) => [k, text(v)]),
      ["次數", src.counts && entries(src.counts).map(([k, v]) => `${k} ${v}`).join("、")],
      ["描述檔", src.meta && Object.keys(src.meta).length ? JSON.stringify(src.meta) : ""]]);
  }

  function renderMessages() {
    $("#yolo-messages").replaceChildren(...status.messages.slice().reverse().map((m) =>
      el("div", { className: m.level === "warn" ? "warning" : m.level }, `${clock(m.t)}  ${m.text}`)));
  }

  async function updateCharts() {
    if (status.started_at !== chartRun) { chartRun = status.started_at; frames = []; lastSeq = 0; resetRounds(); }   // 新的一輪
    const history = await api(path(`history?since=${lastSeq}`));
    if (history.frames.length) {
      frames = frames.concat(history.frames).slice(-MAX_POINTS);
      lastSeq = frames.at(-1).seq;
    }
    addRounds(history.rounds);
    const points = frames.map((f) => ({ ...f, x: f.seq }));
    charts.proc.setData(points);
    charts.e2e.setData(points);
    charts.cpu.setData(history.system);
  }

  async function tickMonitor() {
    status = await api(path("status"));
    if (!options || (status.state !== "running" && Date.now() - optionsAt > 15000)) await loadOptions();
    renderState();
    banner(status.state === "error" ? status.error : "");
    renderForms();
    renderGeometry();
    renderModel();
    await renderLatest();   // 緊接在狀態之後要圖，那一張還在伺服器記憶體裡
  }

  /** 「複合效能監控」頁的 YOLO 部分。 */
  async function tickPerf() {
    if (!options) await loadOptions();
    status = await api(path("status"));
    renderState();
    renderYoloHead();
    renderTask();
    renderTiles();
    renderStages();
    renderSystem();
    renderSource();
    renderMessages();
    await updateCharts();
    const stages = status.stats.stages;
    renderPatrol(status.patrol, (key) => stages[key]?.label || (key === "src.wait" ? "來源節流等待" : key));
  }

  async function loadOptions() {
    options = await api(path("options"));
    optionsAt = Date.now();
    for (const select of [$("#yolo-img-cmap"), option("cmap")]) {
      if (select.options.length) continue;
      select.replaceChildren(...options.colormaps.map((c) => el("option", { value: c }, c)));
    }
    option("cmap").value = prefs.cmap;
  }

  // ── 多頻點偵測 ──────────────────────────────────────────
  const STALE_S = 10;        // 超過幾秒沒更新就變灰
  const EXTRA_KEEP_S = 30;   // 不在設定清單內的頻率（例如檔案來源）多久沒更新就不再顯示
  const DEFAULTS = { mode: "latest", which: "both", rotate: "1", boxes: true, cmap: "viridis", cols: "0", max: "10", interval: "1000", pause: false };
  const option = (name) => $(`#yolo-det-options [data-opt=${name}]`);
  const cards = new Map();   // 中心頻率 → 卡片
  const prefs = { ...DEFAULTS };
  let detections = null;

  function applyLayout() {
    const grid = $("#yolo-det-grid"), cols = Number(prefs.cols);
    grid.classList.toggle("vertical", prefs.rotate === "0");
    grid.classList.toggle("only-spec", prefs.which === "spectrogram");
    grid.classList.toggle("only-model", prefs.which === "model_input");
    grid.style.gridTemplateColumns = cols > 0 ? `repeat(${cols}, minmax(0, 1fr))` : "";
  }

  /** 依實際顯示大小要圖，避免傳太大的 JPEG；取 120 的倍數讓伺服器快取命中。 */
  function imageSize(card) {
    const figure = card.node.querySelector(prefs.which === "model_input" ? ".f-model" : ".f-spec");
    const px = prefs.rotate === "0" ? Math.max(figure.clientHeight, 300) : figure.clientWidth || card.node.clientWidth;
    return Math.min(1800, Math.max(240, Math.round(px * (window.devicePixelRatio || 1) / 120) * 120));
  }

  function makeCard(fc) {
    const node = $("#yolo-card").content.firstElementChild.cloneNode(true);
    const card = { fc, node, seq: null, key: "", loading: false, slot: null };
    const button = node.querySelector(".expand");
    button.onclick = () => {
      button.textContent = node.classList.toggle("expanded") ? "還原" : "放大";
      card.key = "";
      renderCard(card);
    };
    node.querySelector(".fc").textContent = `${fc.toFixed(1)} MHz`;
    return card;
  }

  function visibleSlots() {
    const slots = new Map(detections.slots.map((s) => [s.fc_mhz, s]));
    const wanted = new Set(detections.frequencies_mhz.map(Number));
    const extra = detections.slots.filter((s) => !wanted.has(s.fc_mhz) && detections.time - (s.latest?.captured_at || 0) <= EXTRA_KEEP_S);
    const list = [...wanted, ...extra.map((s) => s.fc_mhz)].sort((a, b) => a - b).map((fc) => ({ fc, slot: slots.get(fc) || null }));
    return { list: list.slice(0, Number(prefs.max)), total: list.length };
  }

  function renderDetections() {
    const d = detections;
    if (!d) return;
    const { list, total } = visibleSlots();
    $("#yolo-summary").textContent = `${d.hop ? "輪巡" : "固定"} ${d.frequencies_mhz.length} 個頻點・顯示 ${list.length}${total > list.length ? ` / ${total}` : ""} 組`;
    banner(d.state === "error" ? status.error
      : d.state === "idle" && !d.slots.length ? "尚未開始：按「開始辨識」，或到「設定與最新影像」調整來源與頻點。"
      : !d.hop && d.frequencies_mhz.length > 1 ? "「每次擷取換下一個頻點」目前關閉，只會更新第一個頻率。要看多組請到「流程監控」開啟。" : "");
    const keep = new Set(list.map((item) => item.fc));
    for (const [fc, card] of cards) if (!keep.has(fc)) { card.node.remove(); cards.delete(fc); }
    const grid = $("#yolo-det-grid");
    list.forEach(({ fc, slot }, i) => {
      if (!cards.has(fc)) cards.set(fc, makeCard(fc));
      const card = cards.get(fc);
      if (grid.children[i] !== card.node) grid.insertBefore(card.node, grid.children[i] || null);
      card.slot = slot;
      renderCard(card);
    });
  }

  function renderCard(card) {
    const { node, slot } = card, part = (selector) => node.querySelector(selector);
    const entry = slot && (prefs.mode === "last_hit" ? slot.last_hit : slot.latest);
    const age = entry ? detections.time - entry.captured_at : null;
    part(".hits").textContent = slot?.count ? `命中 ${slot.hits}/${slot.count}` : "";
    part(".age").textContent = age == null ? "" : `${age.toFixed(age < 10 ? 1 : 0)} s 前`;
    node.classList.toggle("stale", age > STALE_S && prefs.mode === "latest");
    node.classList.toggle("no-data", !entry);
    if (!entry) {
      part(".waiting").textContent = slot && prefs.mode === "last_hit" ? `這個頻率還沒有偵測到訊號（已處理 ${slot.count} 張）` : "等待這個頻率的資料…";
      part(".hitcount").textContent = part(".fmeta").textContent = "";
      card.key = "";
      return;
    }
    const size = imageSize(card);
    const key = JSON.stringify([entry.seq, entry.captured_at, prefs.rotate, prefs.boxes, prefs.cmap, prefs.which, size]);
    if (!card.loading && key !== card.key) loadCard(card, entry, key, size);
  }

  async function loadCard(card, entry, key, size) {
    const { node } = card, part = (selector) => node.querySelector(selector);
    card.loading = true;
    // 窄邊（頻率軸）拉到長邊的 0.4：一格約 2.5:1，十組才放得進一個畫面
    const query = { seq: entry.seq, rotate: prefs.rotate, boxes: Number(prefs.boxes), cmap: prefs.cmap, size,
      narrow: Math.round(size * (node.classList.contains("expanded") ? 0.25 : 0.4)) };
    const names = prefs.which === "both" ? ["spectrogram", "model_input"] : [prefs.which];
    try {
      const blobs = await Promise.all(names.map((name) => loadImage(name, query)));
      names.forEach((name, i) => showImage(part(name === "spectrogram" ? ".f-spec img" : ".f-model img"), blobs[i]));
      const count = entry.detections.length;
      part(".hitcount").textContent = count ? `${count} 個框` : "無偵測";
      part(".hitcount").classList.toggle("hit", count > 0);
      part(".fmeta").replaceChildren(...metaParts(entry, [clock(entry.captured_at)]));
      part(".f-spec .cap").textContent = entry.spectrogram_shape.join(" × ");
      part(".f-model .cap").textContent = entry.input_hw.join(" × ");
      part(".fdets tbody").replaceChildren(...detectionRows(entry.detections));
      card.key = key;
    } catch { /* 這張已被新的取代：保留舊畫面，下一輪再要 */
    } finally {
      card.loading = false;
    }
  }

  async function tickDetections() {
    if (!options) await loadOptions();
    [status, detections] = await Promise.all([api(path("status")), api(path("detections"))]);
    renderState();
    if (!prefs.pause) renderDetections();
  }

  // ── 更新迴圈 ────────────────────────────────────────────
  async function refresh() {
    if (ticking) return;
    ticking = true;
    try {
      await (state.page === "cperf" ? tickPerf() : view === "monitor" ? tickMonitor() : tickDetections());
      unavailable = "";
    } catch (error) {
      if (error.status !== 400) return;   // 斷線由上方列顯示
      unavailable = error.message;        // 缺少套件
      status = null;
      renderState();
      banner(unavailable);
      if (state.page === "cperf") renderYoloHead();
    } finally {
      ticking = false;
    }
  }

  async function loop() {
    clearTimeout(timer);
    const shown = state.page === "yolo" || (state.page === "cperf" && state.cperfView === "yolo");
    if (shown && !document.hidden && !state.restarting) await refresh();
    clearTimeout(timer);
    timer = setTimeout(loop, unavailable ? 10000 : state.page === "yolo" && view === "detections" ? Number(prefs.interval) : 1000);
  }

  function setView(name) {
    if (wall && name === "monitor") { location.href = "/#yolo"; return; }
    view = name;
    if (!wall) writeStorage("yoloView", { name });
    $("#page-yolo").dataset.view = name;
    $$("#yolo-view button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === name)));
    $("#yolo-summary").textContent = "";
    banner(unavailable);
    if (state.page === "yolo") loop();
  }

  async function control(action) {
    await api(path(action), {});
    await Promise.all([refresh(), refreshSystem()]);
  }

  /** 讀回上次的檢視與顯示方式（app.js 比這個檔晚載入，所以在 bind 時才讀）。 */
  function restore() {
    if (wall || readStorage("yoloView").name === "detections") view = "detections";
    Object.assign(prefs, readStorage("yoloDetections"));
    if (!wall) return;
    for (const [key, value] of new URLSearchParams(location.search)) {   // 網址參數可覆寫，方便固定版面
      if (key in DEFAULTS) prefs[key] = typeof DEFAULTS[key] === "boolean" ? ["1", "true"].includes(value) : value;
    }
  }

  function bind() {
    restore();
    charts = createCharts();
    document.body.classList.toggle("wall", wall);
    if (wall) Object.assign($("#yolo-wall"), { textContent: "返回 Monitor", href: "/#yolo", target: "" });
    $$("#yolo-view button").forEach((b) => { b.onclick = () => setView(b.dataset.view); });
    $("#yolo-start").onclick = guard(() => control("start"));
    $("#yolo-stop").onclick = guard(() => { $("#yolo-stop").disabled = true; return control("stop"); });
    $("#yolo-reset").onclick = guard(async () => { await api(path("stats/reset"), {}); frames = []; resetRounds(); lastSeq = status?.latest?.seq || 0; await refresh(); });
    $("#yolo-snapshot").onclick = guard(async () => {
      const saved = await api(path("snapshot"), {});
      toast(`已儲存 ${saved.dir}/${saved.file}`, "ok");
      await loadOptions();
    });
    $("#yolo-rf-default").onclick = guard(() => {
      const { frequencies_mhz, ...rf } = options.defaults.rf;      // 頻點清單不動
      return sendPatch({ rf: { ...rf, receive_mode: status.settings.rf.receive_mode } });
    });
    $("#yolo-stft-default").onclick = guard(() => sendPatch({ spectrogram: options.defaults.spectrogram }));
    $$("[data-yolo-freqs]").forEach((b) => {
      b.onclick = guard(() => sendPatch({ rf: { frequencies_mhz: b.dataset.yoloFreqs === "patrol"
        ? options.profile.patrol_frequencies_mhz : [Number(b.dataset.yoloFreqs)] } }));
    });
    $("#yolo-all-stages").onchange = () => status && renderStages();
    for (const id of ["rotate", "boxes", "cmap"]) $(`#yolo-img-${id}`).onchange = () => status && renderLatest();
    for (const name of Object.keys(DEFAULTS)) {
      const input = option(name), check = input.type === "checkbox";
      if (check) input.checked = prefs[name]; else input.value = prefs[name];
      if (!check && input.options.length && input.selectedIndex < 0) input.value = prefs[name] = DEFAULTS[name];
      input.onchange = () => {
        prefs[name] = check ? input.checked : input.value;
        writeStorage("yoloDetections", prefs);
        applyLayout();
        renderDetections();
        loop();
      };
    }
    let resizing = 0;
    window.addEventListener("resize", () => { clearTimeout(resizing); resizing = setTimeout(renderDetections, 300); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) loop(); });
    applyLayout();
    setView(view);
  }

  return { wall, bind, loop, refresh, head, stop: () => control("stop") };
})();
