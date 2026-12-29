"use strict";
// 「版本管理」頁：列出掃描到的 FPGA 影像，載入 RAM 或寫入 flash，並改用配對的 libbladeRF；
// 以及「這片裝置做不到的功能」怎麼呈現：變暗、不能操作，並說明原因。
// 共用工具在 app.js，這個檔只定義函式與常數，先載入。

const ver = { data: null, job: null, board: "", loading: false, polling: false };
const KLE_SIZE = { 49: "A4", 301: "A9" };

// ── 這片裝置做不到的功能 ────────────────────────────────
const FEATURE_NAMES = { sweep: "Sweep", stft: "STFT 時頻圖", decode: "解碼（DSSS、OFDM、DJI）", record: "錄製原始訊號", tx: "IQ 發射" };

/** 功能不能用的原因；可以用、或還沒連接裝置時是空字串。type 是步驟或頁面名稱。 */
function whyNot(type, info = state.info) {
  const iwave = info?.iwave;
  if (!info) return "";
  if (type === "wifi") type = "decode";
  if (type === "tx") return info.tx_problem === null ? "" : info.tx_problem || "無法確認板子上的影像有沒有 TX 電路";
  if (type === "record") {
    if (iwave?.supported && iwave.iq_16bit && iwave.iq_antenna) return "";
    return !iwave ? "目前的 libbladeRF 沒有 iWaveRx 介面" : !iwave.supported ? iwave.mismatch || "板子上的 FPGA 影像不支援 iWaveRx"
      : "目前的 libbladeRF 不能只收一支天線的 16 位元 IQ，需要較新的版本";
  }
  if (type === "stft") {
    if (iwave?.stft) return "";
    if (iwave?.image_stft && iwave.library_stft && iwave.mismatch) return iwave.mismatch;
    return iwave?.image_stft ? "板子上是時頻圖版影像，但目前的 libbladeRF 不是時頻圖版"
      : iwave?.library_stft ? "目前的 libbladeRF 是時頻圖版，但板子上不是時頻圖版影像" : "板子上的影像沒有 FPGA 時頻圖功能";
  }
  if (type === "decode" || type === "sweep") {
    if (info.sweep_circuit === false && !iwave?.image_stft) return `板子上是原廠功能的影像，沒有${type === "sweep" ? " sweep" : "解碼"}電路`;
    if (iwave?.image_stft) return `板子上是時頻圖版影像，只有 IQ 與 STFT`;
    if (iwave?.library_stft) return `目前的 libbladeRF 是時頻圖版，只有 IQ 與 STFT`;
    if (type === "decode" && !iwave) return "目前的 libbladeRF 沒有 iWaveRx 介面";
    if (type === "decode" && !iwave.decode) return iwave.mismatch || "板子上的 FPGA 影像不支援 iWaveRx 解碼";
    if (type === "sweep" && iwave && !(iwave.caps & 1) && !iwave.sweep) return "板子上的 FPGA 影像沒有 sweep 電路";
    if (type === "sweep" && !iwave?.sweep && !info.plan_sweep && !info.quick_sweep) return "目前的 libbladeRF 沒有 sweep 功能";
  }
  return "";
}

/** 不支援的頁面與按鈕都留在畫面上：變暗、不能操作，並寫明原因與去哪裡更換。 */
function renderAvailable() {
  if (state.page === "dash") renderDash();
  for (const button of $$("#nav button")) {
    const why = whyNot(button.dataset.page);
    button.classList.toggle("dim", Boolean(why));   // 仍可點進去看說明
    button.title = why ? `目前不支援：${why}` : "";
  }
  for (const box of $$("[data-needs]")) {
    const off = Boolean(whyNot(box.dataset.needs));
    box.classList.toggle("unsupported", off);
    const body = box.querySelector("[data-note]") ? [...box.children].filter((n) => !n.matches("h3, [data-note]")) : [box];
    for (const node of body) node.inert = off;      // 不能點，也不能用鍵盤移進去
  }
  for (const note of $$("[data-note]")) {
    const why = whyNot(note.dataset.note);
    note.hidden = !why;
    note.replaceChildren(...(why ? [el("b", {}, `目前不支援：${FEATURE_NAMES[note.dataset.note]}`), el("span", {}, `${why}。`),
      el("button", { className: "btn sm", onclick: () => goTo("versions:images") }, "到版本管理更換")] : []));
  }
}

// ── 版本管理頁 ──────────────────────────────────────────
const VERSION_VIEWS = ["device", "images", "fpga"];
const versionView = () => VERSION_VIEWS.includes(ver.view ||= readStorage("versionView").name) ? ver.view : "device";
/** 切換分頁：裝置與 libbladeRF、影像與燒錄、FPGA 資源。會記住，Monitor 重新啟動後也留在同一個分頁。 */
function setVersionView(view) {
  ver.view = view;
  writeStorage("versionView", { name: view });
  if (state.page === "versions") renderVersionPage();
}

const verBoard = () => state.devices.find((d) => d.serial === ver.board);
/** 板子的 FPGA 是 A4 或 A9；沒連接過的板子不知道，由載入程式核對。 */
const verSize = () => {
  const info = ver.board === state.serial ? state.info : verBoard()?.info;
  return info ? KLE_SIZE[info.fpga_size_kle] || "未知" : null;
};
const verBusy = () => state.restarting ? "正在重新啟動" : ver.job?.running ? "正在執行上面的工作"
  : state.running || state.devices.some((d) => d.running) ? "任務執行中，請先停止" : yoloActive() ? "YOLO 辨識執行中，請先停止"
  : state.bench?.running ? "速度測試執行中，請等它結束" : lab.running ? "回放或 SNR 測試執行中，請先停止" : "";

/** 這張影像和板子回報的版本、能力合不合。 */
function imageFits(image, info) {
  const size = KLE_SIZE[info.fpga_size_kle];
  if (size && image.size !== size) return false;
  if (image.reports && info.fpga && !image.reports.includes(info.fpga)) return false;
  if (image.kind && info.image_kinds && !info.image_kinds.includes(image.kind)) return false;
  if (["hosted", "sweep"].includes(image.kind) || info.iwave === null) return true;     // 沒有 iWaveRx 介面時讀不到能力位元，只能看版本
  return (info.fpga_images || []).includes(image.table || `v${image.version}-x${image.size}`);
}

/** 板子正在執行哪張影像。版本與能力都分不出來時，用上次由這一頁載入的紀錄。 */
function runningImage(info, images, records) {
  if (!info) return { id: "", how: "" };
  const candidates = images.filter((i) => imageFits(i, info));
  const flash = info.fpga_source === "SPI flash", record = records?.[flash ? "flash" : "ram"];
  const recorded = record && images.find((i) => i.id === record.image);
  if (recorded && (candidates.includes(recorded) || !candidates.length)) {
    return { id: recorded.id, how: flash ? "依上次寫入 flash 的紀錄；寫入後要重新上電才會執行" : "上次由這一頁載入" };
  }
  if (candidates.length === 1) return { id: candidates[0].id, how: "依板子回報的版本與能力判斷" };
  return { id: "", how: candidates.length ? `可能是 ${candidates.map((i) => i.name).join("、")}；回報的版本與能力都相同，無法區分`
    : `不在清單內（板子回報 ${info.fpga || "未知"}）` };
}

async function refreshVersions(rescan = false) {
  ver.loading = true;
  renderVersionPage();
  try {
    ver.data = await api(`/api/versions/list${rescan ? "?refresh=1" : ""}`);
    ver.job = ver.data.job;
  } finally {
    ver.loading = false;
    renderVersionPage();
  }
  if (ver.job?.running) watchVersionJob();
}

function renderVersionPage() {
  $("#ver-live").hidden = !ver.job?.running;
  if (state.page !== "versions") return;
  renderVersionJob();
  const view = versionView();
  $("#page-versions").dataset.view = view;
  $$("#ver-view button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
  if (view === "device") { renderHost(); renderVersions(); renderDeviceInfo(); }
  else if (view === "fpga") renderFpga();
  else renderImages();
}

/** 影像與燒錄：板子、載入選項、支援的版本與掃描到的專案。 */
function renderImages() {
  const present = state.devices.filter((d) => d.present);
  if (!present.some((d) => d.serial === ver.board)) ver.board = state.serial || present[0]?.serial || "";
  const select = $("#ver-board");
  if (document.activeElement !== select) {
    select.replaceChildren(...(present.length ? present.map((d) => el("option", { value: d.serial }, `${d.serial.slice(0, 16)}… [${d.serial === state.serial && !d.lent_to ? "已連接" : devStatus(d)}]`))
      : [el("option", { value: "" }, "沒有偵測到 bladeRF")]));
    select.value = ver.board;
  }
  select.disabled = !present.length || Boolean(ver.job?.running);
  const info = ver.board === state.serial ? state.info : verBoard()?.info;
  const images = ver.data?.images || [], records = ver.data?.records[ver.board] || {};
  const running = runningImage(info, images, records);
  const past = (r) => r ? `${r.name}（${stamp(r.time)}）` : "沒有紀錄";
  const now = images.find((i) => i.id === running.id), runningName = now?.name;
  const other = now?.library && now.library.id !== ver.data.current_library ? now.library : null;
  fillKv("#ver-board-info", !ver.board ? [["狀態", "未連接", "muted"]] : [
    ["FPGA", info ? `x${verSize()}（${info.fpga_size_kle} KLE）` : "連接後才知道"],
    ["執行中的影像", info ? [runningName, running.how && (runningName ? `（${running.how}）` : running.how)].filter(Boolean).join("") : "連接後才知道"],
    ["板子回報的版本", info?.fpga || "連接後才知道"],
    ["FPGA 載入來源", info?.fpga_source || "連接後才知道"],
    ["libbladeRF", `${state.lib?.libbladerf || "—"}${other ? `（這張影像對應的是 ${versionText(other.version)}，可在「裝置與 libbladeRF」切換）` : ""}`],
    ["上次載入 RAM", past(records.ram)], ["上次寫入 flash", past(records.flash)],
  ]);
  const busy = verBusy();
  $("#ver-busy").textContent = busy && !ver.job?.running ? busy : "";
  $("#ver-rescan").disabled = ver.loading || Boolean(ver.job?.running);
  $("#ver-note").textContent = ver.loading ? "掃描中…" : ver.data ? `${images.length} 個影像` : "";
  $("#ver-root").textContent = ver.data?.root || "";
  renderVersionTable(images, running.id, busy);
  fillTable($("#ver-projects"), ["專案", "目前分支", ["影像", "num"], "可建置的 libbladeRF", "路徑"], (ver.data?.projects || []).map((p) =>
    [{ v: p.name }, p.branch, p.images, { v: p.error ? `▲ ${p.error}` : (p.releases || []).map((v) => `v${v}`).join("、") || "—" }, { v: p.path, cls: "mono" }]),
  ver.data ? `在 ${ver.data.root} 找不到 bladeRF 的專案或影像` : "掃描中…");
}

const versionText = (version) => `${/^\d/.test(version) ? "v" : ""}${version}`;
const verMark = (on) => ({ v: on == null ? "未知" : on ? "✓" : "✕", cls: on == null ? "muted" : on ? "good" : "muted" });

function renderVersionTable(images, runningId, busy) {
  const size = verSize();
  const rows = images.map((image) => {
    const f = image.features, lib = image.library;
    const wrong = size && image.size !== size ? `這片板子是 x${size}，不能載入 x${image.size} 的影像` : "";
    const why = !ver.board ? "沒有偵測到 bladeRF" : wrong || image.problem || busy;
    const button = (text, target, cls) => el("button", { className: `btn sm ${cls}`, disabled: Boolean(why), title: why || "",
      onclick: guard(() => loadImage(image, target)) }, text);
    const build = image.build && !wrong ? el("button", { className: "btn sm", disabled: Boolean(busy || ver.data.build_problem),
      title: ver.data.build_problem || busy || "用 docker 建置，放在 libbladeRF/ 內", onclick: guard(() => buildLibrary(image.build)) }, `建置 v${image.build}`) : null;
    const row = [
      el("div", {}, el("b", {}, image.name), image.id === runningId ? el("span", { className: "badge now" }, "執行中") : null,
        el("div", { className: "hint", title: image.places.join("\n") }, image.places[0]),
        image.note ? el("div", { className: "hint" }, image.note) : null,
        wrong || image.problem ? el("div", { className: "hint warn" }, wrong || image.problem) : null),
      `x${image.size}`, verMark(f?.iq), verMark(f && f.sweep), verMark(f && f.stft),
      f ? { v: f.wifi || "✕", cls: f.wifi ? "good" : "muted" } : verMark(null), verMark(f && f.dji), verMark(image.tx), f ? f.fft_points : "未知",
      el("div", {}, lib ? el("div", { title: lib.name }, versionText(lib.version), lib.id === ver.data.current_library ? el("span", { className: "hint" }, "（使用中）") : null)
        : el("div", { className: "hint warn" }, "沒有可搭配的"),
      lib && !lib.exact ? el("div", { className: "hint" }, image.kind === "hosted" || image.kind === "sweep" ? "沒有對應的版本，這一份也能用" : "沒有同版本的，改用最新的") : null, build),
      el("div", { className: "row" }, button("載入 RAM", "ram", "primary"), button("寫入 flash", "flash", "danger")),
    ];
    row.rowClass = wrong || image.problem ? "unsupported" : "";
    return row;
  });
  fillTable($("#ver-table"), ["版本", "FPGA", ["IQ", "num"], ["Sweep", "num"], ["STFT", "num"], ["Wi-Fi 頻道", "num"], ["DJI", "num"], ["TX", "num"], ["FFT 點數", "num"],
    "libbladeRF", "操作"], rows, ver.data ? "找不到影像" : "掃描中…");
}

function renderVersionJob() {
  const job = ver.job;
  $("#ver-job").hidden = !job;
  if (!job) return;
  const target = job.target ? { ram: "載入 RAM", flash: "寫入 flash" }[job.target] : "";
  $("#ver-job-text").textContent = `${job.name}${target ? ` · ${target}` : ""} · ${job.stage}${job.percent == null ? "" : ` ${job.percent}%`}` +
    ` · ${fx(job.seconds, 0)} s`;
  $("#ver-progress").classList.toggle("wait", job.running && job.percent == null);
  $("#ver-progress i").style.width = `${job.running ? job.percent ?? 0 : job.error ? 0 : 100}%`;
  const note = job.error ? job.error : job.running && job.target === "flash" ? "寫入中請不要拔掉板子或關閉電腦"
    : !job.running && job.kind === "load" && job.targets.at(-1) === "flash" ? "已寫入 flash。拔掉板子的電源再接回後生效；之後如果提示版本不相符，請在「裝置與 libbladeRF」切換 libbladeRF。" : "";
  $("#ver-job-error").textContent = note;
  $("#ver-log").textContent = job.log.join("\n") || "—";
}

async function loadImage(image, target) {
  const body = { serial: ver.board, image: image.id, target, switch: $("#ver-switch").checked };
  if (target === "flash") {
    body.also_ram = $("#ver-also-ram").checked;
    const typed = prompt(`把 ${image.name}（x${image.size}）寫入 ${ver.board.slice(0, 8)}… 的 flash。\n` +
      "會取代目前 flash 內的影像，之後每次上電都載入這一版。\n\n確定的話請輸入 FLASH：");
    if (typed === null) return;
    body.confirm = typed.trim();
  }
  ver.instance = ver.data.instance;
  ver.job = (await api("/api/versions/load", body)).job;
  await refreshDevices();
  watchVersionJob();
}

async function buildLibrary(version) {
  ver.job = (await api("/api/versions/build", { version })).job;
  watchVersionJob();
}

/** 等工作結束。改用另一份 libbladeRF 時 Monitor 會重新啟動，接著重新載入網頁。 */
async function watchVersionJob() {
  if (ver.polling) return;
  ver.polling = true;
  ver.instance ||= ver.data?.instance;
  const last = ver.job;
  try {
    while (ver.job?.running) {
      renderVersionPage();
      await new Promise((resolve) => setTimeout(resolve, 500));
      const now = await api("/api/versions/job").catch((error) => {
        if (!last?.switch) throw error;
        return null;
      });
      if (!now || now.instance !== ver.instance) { await waitForRestart(ver.instance, last?.serial); return; }
      ver.job = now.job;
    }
    if (ver.job?.error) toast(ver.job.error);
    else if (ver.job) toast(ver.job.kind === "build" ? "libbladeRF 建置完成" : "影像已載入", "ok");
    if (ver.job?.kind === "build") await refreshLibraries();
    else await reloadDevice();
    await refreshVersions();
  } catch (error) {
    toast(error.message);
  } finally {
    ver.polling = false;
    renderVersionPage();
  }
}

function bindVersions() {
  for (const [id, key] of [["#ver-switch", "switch"], ["#ver-also-ram", "alsoRam"]]) {
    const saved = readStorage("versions");
    if (key in saved) $(id).checked = saved[key];
    $(id).onchange = () => writeStorage("versions", { switch: $("#ver-switch").checked, alsoRam: $("#ver-also-ram").checked });
  }
  $("#ver-board").onchange = (e) => { ver.board = e.target.value; e.target.blur(); renderVersionPage(); };
  $$("#ver-view button").forEach((b) => { b.onclick = () => setVersionView(b.dataset.view); });
  $("#ver-rescan").onclick = guard(() => refreshVersions(true));
}
