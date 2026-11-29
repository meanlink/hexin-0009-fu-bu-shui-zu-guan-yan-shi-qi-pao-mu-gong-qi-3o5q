import { esc } from "../ui.js";
import { airApi } from "./api.js";
import { asStationTime, day, hour } from "./clock.js";
import { basisNames, dispatchNames, permitNames, readinessNames } from "./labels.js";
import { attempt, formValues, head, note, notice, valve } from "./layout.js";
import { preference, select } from "./state.js";
import { can } from "../ui.js";

const stamp = value => day(value) + " " + hour(value);

function recoveryPanel(recovery, writable) {
  const shutdown = recovery.latest_shutdown;
  const estimate = recovery.estimated_wait_minutes;
  const releasable = recovery.releasable;
  const retests = recovery.retests ?? [];
  return `<article class="recovery-status status-${recovery.readiness}">
    <h2>停阀复位与复开许可</h2>
    <p><strong>${readinessNames[recovery.readiness] ?? recovery.readiness}</strong></p>
    <dl class="recovery-metrics">
      <div><dt>回路复测样本（含未通过）</dt><dd>${recovery.sample_size}</dd></div>
      <div><dt>九成恢复等待</dt><dd>${estimate === null ? "估不出，须本次复测通过" : estimate + " 分钟"}</dd></div>
      <div><dt>实际停阀时刻</dt><dd>${shutdown ? stamp(shutdown.stopped_at) : "未登记（不放行）"}</dd></div>
      <div><dt>最早可放行</dt><dd>${recovery.ready_at ? stamp(recovery.ready_at) : "—"}</dd></div>
      <div><dt>许可</dt><dd>${recovery.permit ? permitNames[recovery.permit.status] +
        "（" + basisNames[recovery.permit.basis] + "）" : "未生成"}</dd></div>
    </dl>
    ${shutdown ? `<h3>本次停阀复测</h3>
      <ul class="retest-list">${retests.map(row =>
        `<li>${stamp(row.tested_at)} ｜ ${row.passed ? "通过" : "未通过"} ｜ ${esc(row.recorded_by)}</li>`).join("")
        || "<li>暂无复测。迟到复测仍归原停阀，不能放行下一次。</li>"}</ul>` : ""}
    ${writable && shutdown ? `<form data-reopen-form class="air-form">
      <label>补报实际开阀时间（留空＝按当下确认复开）<input name="opened_at" type="datetime-local" step="60"></label>
      <input type="hidden" name="circuit_code" value="${esc(recovery.circuit_code)}">
      <button ${releasable ? "" : "disabled"}>${releasable ? "确认复开（同时提交补报）" : "当前不可放行"}</button>
      <p class="form-hint">补报开阀若晚于本次停阀：未用许可作废，已用许可照实留底。</p>
    </form>` : ""}
  </article>`;
}

export async function opening(root) {
  const writable = can("operator", "admin");
  const orders = (await airApi.dispatch()).filter(order => order.state !== "draft");
  const code = preference("card", orders.map(order => order.code));
  const banner = head("开阀交接", "班前卡", "保留发布时的预测版次、逐时预留和阀柜回路，用于班前确认。");
  root.classList.add("air-work", "print-card");
  if (!code) {
    root.innerHTML = banner + '<h2>待签发</h2><p>发布开阀令后，本页为当班员显示相应步骤。</p>';
    return;
  }
  let card;
  try {
    card = await airApi.opening(code);
  } catch (error) {
    root.innerHTML = banner + `<div class="air-split"><section class="opening-ticket">
      <h2>班前卡暂不可放行</h2><p class="canceled-status">${esc(error.message)}</p>
      <p>先到 <a href="/#recovery">复位登记</a> 登记该回路的实际停阀。</p>
    </section><aside class="air-pane no-print">${cardSelector(orders, code)}${notice}</aside></div>`;
    bindSelector(root);
    return;
  }
  const {dispatch, hours, recovery} = card;
  const canceled = dispatch.state === "canceled";
  root.innerHTML = banner + `<div class="air-split">
    <section class="opening-ticket">
      <header><span>${esc(dispatch.code)} ｜ ${dispatchNames[dispatch.state]}</span><h2>${esc(dispatch.title)}</h2>
      <p>${day(dispatch.starts)} ${hour(dispatch.starts)} ｜ ${dispatch.duration_hours} 小时</p></header>
      ${valve({...dispatch, code: dispatch.circuit_code, name: dispatch.circuit_name})}
      ${canceled ? '<p class="canceled-status">档期已撤销，按此卡开启的授权已失效。</p>' : `<ol class="opening-steps">
      <li>班前核对 ${esc(dispatch.cabinet)}，确认回路 ${esc(dispatch.circuit_code)} 与节目单一致。</li>
      <li>按以下整点档启阀，逐时保留规定的分流量。</li>
      <li>演示结束关闭回路，记录停阀复位时长 ${dispatch.rest_hours} 小时。</li></ol>`}
      <ul class="hour-signoffs">${hours.map(slot => `<li><strong>${day(slot.hour)} ${hour(slot.hour)}</strong>
        <span>R${slot.revision} ｜ 预留 ${slot.reserved_lpm} L/min ｜ 总管 ${slot.headroom_lpm} L/min</span></li>`).join("")}</ul>
      ${canceled ? "" : recoveryPanel(recovery, writable)}
    </section><aside class="air-pane no-print">
      <h2>签发登记</h2>${cardSelector(orders, code)}
      <p>签发员 ${esc(dispatch.published_by)}<br>签发时点 ${day(dispatch.published_at)} ${hour(dispatch.published_at)}</p>
      <button id="print-card">打印班前卡</button>${notice}
    </aside></div>`;
  bindSelector(root);
  root.querySelector("#print-card").onclick = () => window.print();
  const form = root.querySelector("[data-reopen-form]");
  if (form) form.onsubmit = attempt(root, form.querySelector("button"), async () => {
    const values = formValues(form);
    const result = await airApi.confirmReopening({
      circuit_code: values.circuit_code,
      opened_at: values.opened_at ? asStationTime(values.opened_at) : null,
      note: values.note || null,
    });
    await opening(root);
    note(root, result.message || "复开已确认，本次停阀的许可已标记使用。");
  });
}

function cardSelector(orders, code) {
  return `<label>班前卡<select data-card-select>${orders.map(item =>
    `<option value="${esc(item.code)}"${item.code === code ? " selected" : ""}>${esc(item.code)} · ${esc(item.title)}</option>`).join("")}</select></label>`;
}

function bindSelector(root) {
  const selector = root.querySelector("[data-card-select]");
  if (!selector) return;
  selector.onchange = async event => {
    select("card", event.target.value);
    try { await opening(root); }
    catch (error) { note(root, error.message); }
  };
}
