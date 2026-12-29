"use strict";
// 「總覽」頁：基本操作、主要功能、更新資訊與連結。內容固定寫在這裡，不顯示裝置或任務的即時數字
// （裝置與版本在「版本管理」，效能在兩個效能監控頁）。共用工具在 app.js，這個檔先載入。
// 新增功能時：FEATURES 加一行說明，UPDATES 最前面加一筆。

/** 頁面 → 一句話說明。名稱、圖示與分類取自左側選單，順序也相同。 */
const FEATURES = {
  versions: "連接裝置、查看版本與 FPGA 資源，載入各版 FPGA 影像並切換 libbladeRF。",
  frontend: "切換前端載板的濾波頻段與 LNA 級數。",
  sweep: "掃描一段頻率範圍，看頻譜、瀑布圖與峰值。",
  iq: "擷取原始 IQ，由主機算出時頻圖。",
  stft: "由 FPGA 算好時頻圖，主機直接顯示。",
  wifi: "解出 OpenDroneID 與 DJI DroneID，列出收到的無人機。",
  tx: "把錄製的 IQ 由 bladeRF 發射出去，可選片段、頻率、增益與次數；需要含 TX 的影像。",
  perf: "單一功能的更新率、各環節耗時、主機用量與錯誤。",
  chain: "把多種任務排成一串輪流執行，共用一組接收環境。",
  yolo: "接收 → 時頻圖 → 模型推論，多頻點即時偵測。",
  cperf: "整體週期，以及切換任務與接收模式的損失。",
  iqrec: "把任意頻率的原始 IQ 連同接收參數存檔，並回放時頻圖與頻譜。",
  lab: "錄製解碼頻段的原始訊號，回放解碼、疊加雜訊，比較不同 SNR 的解碼率。",
  history: "每次任務自動留下紀錄，可勾選多筆比較。",
};

/** 基本操作：[標題, 說明, 按鈕文字, 要去的頁面（可用「頁面:分頁」）]。 */
const GUIDE = [
  ["連接裝置", "插上 bladeRF，在版本管理按「連接」。其他程式正在使用時，要先停掉那個程式。", "連接裝置", "versions:device"],
  ["確認版本", "FPGA 影像和 libbladeRF 要成對。變暗的功能表示目前的版本不支援。", "更換影像", "versions:images"],
  ["測試單一功能", "選一項功能，設定後按開始；次數或循環填 0 會一直執行。", "即時 Sweep", "sweep"],
  ["組合成複合任務", "先設定接收環境，再排任務串或執行 YOLO 辨識。", "任務串", "chain"],
  ["分析結果", "在效能監控看時間花在哪裡，到歷史紀錄比較不同設定。", "歷史紀錄", "history"],
];
const TIPS = [
  "有點狀底線的文字，滑鼠停留一下就會顯示說明。",
  "一片 bladeRF 同時只能執行一個任務；上方列可以隨時停止。",
  "要讓其他程式使用 bladeRF，先從上方的裝置選單按「釋放目前裝置」。",
];

/** 更新資訊，新的在前：[日期, [[說明, 相關頁面], …]]。 */
const UPDATES = [
  ["2026-12-29", [["新增 IQ 發射：選一筆錄製由 bladeRF 發射，可設定頻率、增益、片段與次數", "tx"], ["版本管理列出專案內所有版本的影像（含 TX 的原廠功能、Sweep 專用），並可建置各版對應的 libbladeRF", "versions:images"]]],
  ["2026-12-28", [["WiFi 解碼、任務串與解碼實驗室可以調整 DSSS 縮放，收更遠的 RID；預設由 15 改成 12", "wifi"]]],
  ["2026-12-24", [["新增前端放大模組：切換濾波頻段與 LNA 級數，設定會記到歷史紀錄與錄製檔", "frontend"], ["訊號實驗室改名為解碼實驗室，WiFi 解碼頁的錄製移到這裡", "lab:record"]]],
  ["2026-12-23", [["新增 IQ 錄製：可選頻率、取樣率與時間，先估算大小並顯示硬碟剩餘容量，錄完可直接回放", "iqrec"]]],
  ["2026-12-22", [
    ["沒有識別碼的 DJI 以發送時間分開列出，看得出現場有幾架", "wifi"],
    ["回放時量測每個 RID 與 DJI 封包的強度，可看變化並匯出；SNR 測試最多 80 個測試點，並可比較 OFDM 縮放", "lab"],
    ["WiFi 解碼、任務串與錄製可以收 ch 161–165 與 5.1 GHz 的 ch 36–48，DJI 增加 5836.5 MHz", "wifi"],
    ["WiFi 解碼與任務串可以調整 OFDM 縮放，收更弱的 RID；預設由 12 改成 10", "wifi"],
    ["總覽改為介紹頁；裝置、libbladeRF 與 FPGA 資源集中到版本管理", "versions"],
    ["選單分成單一功能與複合任務，各有自己的效能監控頁", "cperf"],
    ["任務串與 YOLO 辨識可以設定專屬的接收環境", "chain"],
    ["在網頁上把各版 FPGA 影像載入 RAM 或寫入 flash", "versions"],
    ["錄製原始訊號，在解碼實驗室疊加雜訊並比較解碼率", "lab"],
  ]],
  ["2026-12-21", [
    ["新增 YOLO 辨識，可同時看多個頻點", "yolo"],
    ["新增由 FPGA 運算的 STFT 時頻圖", "stft"],
    ["解碼會列出加密的 DJI 封包，並合併無法識別的封包", "wifi"],
  ]],
  ["2026-12-18", [["IQ 擷取可以選天線；只收一支時自動使用 16 位元", "iq"]]],
  ["2026-12-17", [
    ["新增 WiFi 解碼（DSSS、OFDM）與 DJI DroneID", "wifi"],
    ["顯示 FPGA 的 ALM、M10K、DSP 用量", "versions"],
    ["可以在網頁上切換 libbladeRF", "versions"],
  ]],
  ["2026-12-11", [["介面改版：左側選單，Sweep 與 IQ 擷取各自一頁", "sweep"]]],
  ["2026-11-27", [["第一版：排任務、看時頻圖與各階段耗時", "chain"]]],
];
const UPDATES_SHOWN = 2;   // 其餘收在「較早的更新」

const LINKS = [
  ["本軟體", [
    ["操作說明與原始碼", "https://github.com/YSLin901019/BladeRF_Monitor", "README 有完整的功能、數字定義與安裝方式"],
    ["多頻點偵測全螢幕", "/detections", "YOLO 辨識的展示畫面，適合外接螢幕"],
    ["iWaveRx FPGA 專案", "https://github.com/iwavenology/iWave_bladeRF2_rx_FPGA", "FPGA 影像與配套的 libbladeRF"],
  ]],
  ["bladeRF 官方", [
    ["bladeRF 2.0 micro", "https://www.nuand.com/bladerf-2-0-micro/", "產品介紹與規格"],
    ["bladeRF Wiki", "https://github.com/Nuand/bladeRF/wiki", "安裝與疑難排解"],
    ["libbladeRF API 文件", "https://www.nuand.com/libbladeRF-doc/", "各版本的函式說明"],
    ["FX3 韌體", "https://www.nuand.com/fx3_images/", "官方韌體下載"],
    ["官方 FPGA 影像", "https://www.nuand.com/fpga_images/", "原廠影像，不含 iWaveRx 的功能"],
  ]],
  ["協定", [["OpenDroneID", "https://github.com/opendroneid/opendroneid-core-c", "Remote ID 的訊息格式與參考程式"]]],
];

/** 前往頁面；「versions:images」這種寫法會同時選好分頁。 */
function goTo(target) {
  const [page, view] = target.split(":");
  if (page === "versions" && view) setVersionView(view);
  if (page === "lab" && view) setLabView(view);
  showPage(page);
}

function featureCard(button) {
  const page = button.dataset.page, why = whyNot(page);
  return el("button", { className: "feature" + (why ? " off" : ""), onclick: () => goTo(page) },
    el("span", { className: "ico" }, button.querySelector(".ico").textContent),
    el("span", {}, el("b", {}, [...button.childNodes].find((n) => n.nodeType === Node.TEXT_NODE).textContent), el("span", { className: "hint" }, FEATURES[page]),
      why ? el("span", { className: "hint warn" }, `目前不支援：${why}`) : null));
}

const updateEntry = ([date, items]) => el("div", { className: "update" }, el("time", { dateTime: date }, date),
  el("ul", {}, ...items.map(([text, page]) => el("li", {}, el("button", { className: "plain", onclick: () => goTo(page) }, text)))));

/** 只有版本或「目前支援哪些功能」變了才重畫，焦點與展開的區塊才不會跑掉。 */
function renderDash() {
  const buttons = [...$$("#nav button")].filter((b) => FEATURES[b.dataset.page]);
  const box = $("#dash-features");
  if (!changed(box, [state.lib?.version, buttons.map((b) => whyNot(b.dataset.page))])) return;
  $("#dash-version").textContent = state.lib?.version ? `v${state.lib.version}` : "";
  const groups = new Map();
  for (const button of buttons) {
    const title = button.closest(".navgroup").querySelector(".navhead")?.textContent || "裝置與版本";
    groups.set(title, [...(groups.get(title) || []), button]);
  }
  box.replaceChildren(...[...groups].flatMap(([title, list]) => [el("h4", {}, title), el("div", { className: "features" }, ...list.map(featureCard))]));
}

function bindDash() {
  $("#dash-guide").replaceChildren(...GUIDE.map(([title, text, action, target], i) => el("li", {},
    el("span", { className: "no" }, String(i + 1)), el("b", {}, title), el("p", { className: "hint" }, text),
    el("button", { className: "btn sm", onclick: () => goTo(target) }, `${action} →`))));
  $("#dash-tips").replaceChildren(...TIPS.map((text) => el("li", {}, text)));
  $("#dash-updates").replaceChildren(...UPDATES.slice(0, UPDATES_SHOWN).map(updateEntry),
    el("details", {}, el("summary", {}, "較早的更新"), ...UPDATES.slice(UPDATES_SHOWN).map(updateEntry)));
  $("#dash-links").replaceChildren(...LINKS.flatMap(([title, links]) => [el("h4", {}, title), el("ul", { className: "links" }, ...links.map(([name, href, note]) =>
    el("li", {}, el("a", { href, target: "_blank", rel: "noopener noreferrer" }, name), el("span", { className: "hint" }, note))))]));
}
