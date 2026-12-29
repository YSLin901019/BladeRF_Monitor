"use strict";
// FPGA 資源面板（ALM / M10K / DSP）。共用工具（el、$、fillTable、state…）在 app.js，這個檔只定義函式，先載入。

const FPGA_RESOURCES = [["alm", "ALM"], ["m10k", "M10K"], ["dsp", "DSP"]];
// 顏色固定對應群組；六色在 --panel 底色上通過色盲與對比檢查。沒有影像同時有 sweep 與 STFT，兩者共用一色
const FPGA_GROUPS = [
  ["base", "共用系統", "#338ced"], ["stream", "RX 串流 FIFO", "#e76624"], ["sweep", "FFT sweep", "#00a888"],
  ["stft", "STFT 時頻圖", "#00a888"],
  ["dji", "DJI 偵測", "#d28e05"], ["wifi", "Wi-Fi 解碼", "#e24d8b"], ["decode", "解碼共用", "#9887ef"],
];

/** 區塊在這個步驟會不會運作；when 的意義見 tools/fpga_resources.py。 */
function fpgaBlockUsed(when, step) {
  if (when === "always") return true;
  if (!step || step.type === "wait" || when === "zc") return false;     // Monitor 沒有開啟時頻圖版的 DJI 偵測
  if (when === "stream") return true;
  if (when === "sweep" || when === "stft") return step.type === when;
  if (step.type !== "decode") return false;
  if (when === "decode") return true;
  if (when === "dji") return step.dji;
  const [, kind, number] = when.match(/^(dsss|ofdm|wifi)(\d)$/);
  return step.wifi_channels.length >= Number(number) && (kind === "wifi" ? step.dsss || step.ofdm : step[kind]);
}

/** 目前顯示哪個影像：手動選擇優先，否則用裝置能力位元辨識的結果。 */
function fpgaSelection() {
  const images = state.fpga?.images || [];
  const byId = (id) => images.find((i) => i.id === id);
  const manual = byId(state.fpgaImage);
  const found = (state.info?.fpga_images || []).map(byId).filter(Boolean);
  if (manual) return { image: manual, how: "手動選擇", found };
  if (found.length) return { image: found[0], how: found.length > 1 ? "自動辨識（不只一個符合）" : "自動辨識", found };
  return { image: null, how: "", found };
}

const fpgaShare = (value, total) => `${fx(value / total * 100, 1)}%`;

function fpgaMeter(image, key, label) {
  const total = state.fpga.devices[image.size][key];
  const used = image.used[key];
  const segments = image.blocks.length
    ? FPGA_GROUPS.map(([group, name, color]) => [name, color,
      image.blocks.filter((b) => b.group === group).reduce((a, b) => a + b[key], 0)])
    : [["已使用（沒有分區資料）", "#338ced", used]];
  const bar = el("div", { className: "meter" }, ...segments.filter((s) => s[2] > 0).map(([name, color, value]) => {
    const node = el("i", { style: `width:${value / total * 100}%;background:${color}` });
    node.onpointermove = (e) => tooltip(e, `${name}\n${label} ${Math.round(value).toLocaleString()}（${fpgaShare(value, total)}）`);
    node.onpointerleave = () => tooltip(null);
    return node;
  }));
  return el("div", { className: "meter-row" },
    el("div", {}, withHelp(el("b", {}, label), `fpga/${key}`)), bar,
    el("span", { className: "mono" }, `${used.toLocaleString()} / ${total.toLocaleString()}`),
    el("span", { className: "mono" }, fpgaShare(used, total)),
    el("span", { className: "hint mono" }, `剩 ${(total - used).toLocaleString()}`));
}

/** 執行中的任務串會用到的步驟；閒置時是空的。 */
const fpgaSteps = () => state.running ? (state.status?.chain?.steps || []).filter((s) => s.enabled) : [];

function fpgaBlockRows(image, keep = () => true) {
  const total = state.fpga.devices[image.size];
  const steps = fpgaSteps();
  const order = FPGA_GROUPS.map((g) => g[0]);
  return image.blocks.filter(keep)
    .sort((a, b) => order.indexOf(a.group) - order.indexOf(b.group) || a.name.localeCompare(b.name, "zh-Hant"))
    .map((b) => {
      const used = b.when === "always" || steps.some((s) => fpgaBlockUsed(b.when, s));
      const [, group, color] = FPGA_GROUPS.find((g) => g[0] === b.group);
      return [
        withHelp(el("span", {}, el("i", { className: "swatch", style: `background:${color}` }), group), `fpga/${b.group}`), b.name,
        ...FPGA_RESOURCES.map(([key]) => ({ v: Math.round(b[key]).toLocaleString(), title: fpgaShare(b[key], total[key]) })),
        { v: used ? "● 使用中" : "○ 待命", cls: used ? "good" : "muted" }];
    });
}
const FPGA_BLOCK_HEADERS = ["功能", "區塊", ["ALM", "num"], ["M10K", "num"], ["DSP", "num"], "目前任務"];

function renderFpga() {
  const table = state.fpga;
  if (!table) return;
  const { image, how, found } = fpgaSelection();
  const select = $("#fpga-image");
  const auto = !state.serial ? "自動（未連接裝置）" : found.length ? `自動：${found.map((i) => i.name).join(" 或 ")}` : "自動：未知的影像";
  const options = [["", auto], ...table.images.map((i) => [i.id, `${i.name} · x${i.size}`])];
  const key = JSON.stringify(options);
  if (select._key !== key) {   // 沒變就不重建，展開中的選單才不會被關掉
    select._key = key;
    select.replaceChildren(...options.map(([value, text]) => el("option", { value }, text)));
    select.value = image && state.fpgaImage ? image.id : "";
  }

  const size = Object.keys(table.devices).find((k) => table.devices[k].kle === state.info?.fpga_size_kle);
  const notes = [];
  if (image && size && image.size !== size) notes.push(`選的影像是 x${image.size} 用的，這片是 x${size}`);
  if (!image && state.serial) notes.push("板子上的影像沒有資源資料（例如原廠功能的影像），用量未知；可從選單指定影像");
  if (image?.note) notes.push(image.note);
  $("#fpga-warn").textContent = notes.join("；");
  $("#fpga-source").textContent = image ? `${how} · ${image.source}` : "";

  $("#fpga-meters").replaceChildren(...(image ? [
    ...FPGA_RESOURCES.map(([key, label]) => fpgaMeter(image, key, label)),
    image.blocks.length ? el("div", { className: "legend mt" }, ...FPGA_GROUPS.filter(([group]) => image.blocks.some((b) => b.group === group)).map(([group, name, color]) =>
      withHelp(el("span", {}, el("i", { style: `background:${color}` }), name), `fpga/${group}`))) : null,
  ].filter(Boolean) : [el("div", { className: "empty" }, state.serial ? "資源用量：未知" : "連接裝置後自動辨識，或從右上選單指定影像")]));

  fillTable($("#fpga-blocks"), FPGA_BLOCK_HEADERS, image ? fpgaBlockRows(image) : [],
    image ? "這個影像只有總量，沒有分區資料" : "尚無資料");
  fillTable($("#fpga-versions"), ["影像", "FPGA", ...FPGA_RESOURCES.map(([, label]) => [label, "num"]), ["Wi-Fi", "num"], ["FFT", "num"]],
    table.images.map((i) => Object.assign([
      i.name, `x${i.size}`,
      ...FPGA_RESOURCES.map(([key]) => ({ v: `${i.used[key].toLocaleString()}（${Math.round(i.used[key] / table.devices[i.size][key] * 100)}%）` })),
      i.wifi || "—", i.fft_points], { rowClass: i === image ? "sel" : "" })));
}
