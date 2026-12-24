"use strict";
// 前端放大模組頁：切換 Arduino R4 後面那片載板的濾波器與 LNA 級數，並在上方列顯示目前的設定。
// 對應表與讀寫在 frontend.py。共用工具在 app.js，這個檔只定義函式與常數，先載入。

const frontEnd = { data: null, filters: [], stages: [], busy: false, diagnosis: null };

/** 設定的文字；收伺服器的 brief（歷史紀錄、錄製檔）。 */
function frontEndText(setting) {
  if (!setting) return null;
  const text = setting.filter ? `${setting.label} · ${["直通", "1 級", "2 級"][setting.stage]}` : `不在對應表內（0x${setting.gpio}）`;
  return text + (setting.changed ? "（途中有切換）" : "");
}

/** 目前狀態：[文字, 樣式]。 */
function frontEndStatus(data) {
  if (!data) return ["讀取中…", ""];
  if (!data.boards.length) return ["未接上", ""];
  if (!data.selected) return ["請選擇模組", "warn"];
  if (data.error) return ["無法使用", "err"];
  const s = data.state;
  if (!s) return ["讀取中…", ""];
  if (s.unset) return ["尚未設定", "warn"];
  if (!s.filter) return ["不在對應表內", "warn"];
  return [frontEndText({ ...s, label: frontEnd.filters.find((f) => f.key === s.filter)?.label || s.filter }), s.mismatch ? "warn" : "ok"];
}

/** 收到新的狀態；換了一片或剛接上時去讀一次。 */
function applyFrontEnd(data) {
  if (!data) return;
  const { filters, stages, ...rest } = data;
  if (filters) Object.assign(frontEnd, { filters, stages });
  frontEnd.data = rest;
  if ((rest.unread || !frontEnd.filters.length) && !frontEnd.busy) loadFrontEnd().catch((e) => toast(e.message));
  renderFrontEndHeader();
  if (state.page === "frontend") renderFrontEnd();
}

async function loadFrontEnd(refresh = false) {
  await useFrontEnd(() => api(`/api/frontend/status${refresh ? "?refresh=1" : ""}`));
}

/** 一次只做一件事；做完用回傳的狀態更新畫面。失敗時再問一次，顯示實際停在哪裡。 */
async function useFrontEnd(action) {
  if (frontEnd.busy) return;
  frontEnd.busy = true;
  if (state.page === "frontend") renderFrontEnd();
  let data;
  try {
    data = await action();
  } catch (error) {
    data = await api("/api/frontend/status").catch(() => null);
    throw error;
  } finally {
    frontEnd.busy = false;
    if (data) applyFrontEnd(data);
    else if (state.page === "frontend") renderFrontEnd();
  }
}

function renderFrontEndHeader() {
  const [text, cls] = frontEndStatus(frontEnd.data), box = $("#sys-frontend");
  box.parentElement.hidden = !frontEnd.data?.boards.length;
  box.textContent = text;
  box.className = cls === "err" ? "bad" : cls === "warn" ? "warnv" : "";
}

function frontEndNotes(data) {
  if (!data) return [];
  if (!data.boards.length) return ["找不到 Arduino R4。請把它接到執行 Monitor 的這台主機，接上後會自動出現。"];
  if (!data.selected) return ["接了多片 Arduino R4，請選擇接著放大模組的那一片。"];
  if (data.error) return [data.error];
  const s = data.state, notes = [];
  if (!s) return notes;
  if (s.unset) notes.push("載板剛上電，輸出還沒有設定（高阻抗）。請選一個組合。");
  else if (!s.filter) notes.push("目前的輸出值不在對應表內，可能是其他程式設定的。請選一個組合。");
  if (s.mismatch) notes.push(`腳位的實際電位（0x${s.gpio}）和輸出暫存器（0x${s.olat}）不同，請檢查載板。`);
  if (!s.writable) notes.push("韌體是唯讀版本，只能查看，不能切換。");
  return notes;
}

function frontEndButton(filter, stage, current, locked) {
  const active = current?.filter === filter.key && current.stage === stage, name = `${filter.label} · ${frontEnd.stages[stage]}`;
  const button = el("button", { className: "fe-cell", disabled: locked, title: name }, el("b", {}, frontEnd.stages[stage]), el("small", {}, `0x${filter.values[stage]}`));
  button.setAttribute("aria-pressed", active);
  button.setAttribute("aria-label", name);
  button.onclick = guard(async () => {
    await useFrontEnd(() => api("/api/frontend/set", { filter: filter.key, stage }));
    toast(`已切換到 ${name}`, "ok");
  });
  return button;
}

function renderFrontEnd() {
  const { data, busy, filters, stages, diagnosis } = frontEnd;
  if (!changed($("#page-frontend"), [data, busy, filters, diagnosis])) return;
  const s = data?.state, locked = busy || !data?.selected || Boolean(s && !s.writable);
  const [text, cls] = frontEndStatus(data);
  $("#fe-pill").className = `pill ${cls}`;
  $("#fe-pill .t").textContent = text;
  $("#fe-notes").replaceChildren(...frontEndNotes(data).map((note) => el("div", {}, `▲ ${note}`)));
  $("#fe-table").replaceChildren(
    el("tr", {}, el("th", { scope: "col" }, "濾波"), ...stages.map((name) => el("th", { scope: "col" }, name))),
    ...filters.map((f) => el("tr", { className: s?.filter === f.key ? "sel" : "" }, el("th", { scope: "row" }, f.label),
      ...stages.map((_, stage) => el("td", {}, frontEndButton(f, stage, s, locked))))));
  const board = data?.boards.find((b) => b.id === data.selected), many = data?.boards.length > 1;
  $("#fe-board-row").hidden = !many;
  if (many) {
    $("#fe-board").replaceChildren(...(data.selected ? [] : [el("option", { value: "" }, "請選擇")]),
      ...data.boards.map((b) => el("option", { value: b.id }, `${b.name} · ${b.port} · ${b.id}`)));
    $("#fe-board").value = data.selected || "";
    $("#fe-board").disabled = busy;
  }
  fillKv("#fe-info", [
    ["濾波", s?.filter && filters.find((f) => f.key === s.filter)?.label], ["放大級數", s?.filter ? stages[s.stage] : null],
    ["讀取時間", data?.read_at ? stamp(data.read_at) : null],
    ["Arduino", board && `${board.name} · ${board.port}`], ["Arduino 序號", board?.id],
    ["韌體", s?.firmware && `R4_LNA v${s.firmware}${s.writable ? "" : "（唯讀）"}`], ["載板位址", s?.address],
    ["GPIO / OLAT", s && `0x${s.gpio} / 0x${s.olat}`], ["IODIR", s && `0x${s.iodir}`]]);
  for (const id of ["#fe-refresh", "#fe-diagnose"]) $(id).disabled = busy || !data?.selected;
  const d = diagnosis;
  fillKv("#fe-diagnosis", !d ? [] : [
    ["SDA / SCL 閒置電位", `${d.volt.sda_pct}% / ${d.volt.scl_pct}%`, d.pulled_up ? "good" : "bad"],
    ["I2C 位址", !d.pulled_up ? "未掃描" : d.addresses.join("、") || "沒有回應", d.addresses?.length ? "good" : "bad"],
    ["判斷", !d.pulled_up ? "I2C 沒有上拉電壓：檢查載板的 5V、GND，以及 A4（SDA）、A5（SCL）。電位是 Arduino 開機時量的，改好接線後要重新插拔 Arduino"
      : d.addresses.length ? "接線正常" : "有上拉電壓但沒有晶片回應：檢查 A4、A5 是否接反"]]);
}

function bindFrontEnd() {
  $("#fe-refresh").onclick = guard(() => loadFrontEnd(true));
  $("#fe-board").onchange = guard((e) => { if (e.target.value) return useFrontEnd(() => api("/api/frontend/select", { board: e.target.value })); });
  $("#fe-diagnose").onclick = guard(() => useFrontEnd(async () => {
    frontEnd.diagnosis = null;
    frontEnd.diagnosis = await api("/api/frontend/diagnose", {});
    return api("/api/frontend/status?refresh=1");
  }));
}
