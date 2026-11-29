import { can, table } from "../ui.js";
import { airApi } from "./api.js";
import { asStationTime, day, hour, localInput } from "./clock.js";
import { basisNames, permitNames, readinessNames } from "./labels.js";
import { attempt, formValues, head, note, notice, valve } from "./layout.js";
import { preference, select } from "./state.js";

const stamp = value => day(value) + " " + hour(value);
const nowInput = () => localInput(new Date().toISOString());

function shutdownForm(circuitCode) {
  return `<form data-shutdown-form class="air-form">
    <label>实际停阀时间（中国标准时间）<input name="stopped_at" type="datetime-local" step="60"
      value="${nowInput()}" required></label>
    <label>备注（可选）<input name="note" maxlength="200" placeholder="如：试开不稳，手动停阀"></label>
    <input type="hidden" name="circuit_code" value="${circuitCode}">
    <button>登记停阀</button>
  </form>`;
}

function retestForm(shutdown) {
  if (!shutdown) return "";
  return `<form data-retest-form class="air-form">
    <p>归属停阀 #${shutdown.id} ｜ ${stamp(shutdown.stopped_at)}</p>
    <label>复测时间（中国标准时间）<input name="tested_at" type="datetime-local" step="60"
      value="${nowInput()}" required></label>
    <label>复测结果<select name="passed">
      <option value="true">通过</option>
      <option value="false">未通过（仍计入等待估计）</option>
    </select></label>
    <label>备注（可选）<input name="note" maxlength="200"></label>
    <input type="hidden" name="shutdown_id" value="${shutdown.id}">
    <button>登记复测</button>
  </form>`;
}

function reopenForm(circuitCode, releasable) {
  return `<form data-reopen-form class="air-form">
    <p>确认复开与补报开阀同时提交；每次停阀的许可只能使用一次。</p>
    <label>补报实际开阀时间（留空＝按当下确认）<input name="opened_at" type="datetime-local" step="60"></label>
    <label>备注（可选）<input name="note" maxlength="200"></label>
    <input type="hidden" name="circuit_code" value="${circuitCode}">
    <button ${releasable ? "" : "disabled"}>${releasable ? "确认复开" : "当前不可放行"}</button>
  </form>`;
}

export async function recovery(root) {
  const writable = can("operator", "admin");
  const catalogue = await airApi.circuits();
  const code = preference("recovery_circuit", catalogue.map(item => item.code));
  const [status, history] = await Promise.all([
    airApi.recovery(code),
    airApi.shutdowns(code),
  ]);
  const circuit = catalogue.find(item => item.code === code) ?? status.circuit;
  const shutdown = status.latest_shutdown;
  const estimate = status.estimated_wait_minutes;
  const releasable = status.releasable;
  root.classList.add("air-work");
  root.innerHTML = head("停阀复位", "复位登记", "登记实际停阀与复测（含未通过），按回路经验估计九成恢复等待；许可按次发放。")
    + `<div class="air-split"><section>
      <div class="circuit-picker"><label>回路<select data-circuit-select>${catalogue.map(item =>
        `<option value="${item.code}"${item.code === code ? " selected" : ""}>${item.code} · ${item.name}</option>`).join("")}
      </select></label></div>
      ${circuit ? valve(circuit) : ""}
      <article class="recovery-status status-${status.readiness}">
        <h2>当前放行判断</h2>
        <p><strong>${readinessNames[status.readiness] ?? status.readiness}</strong></p>
        <dl class="recovery-metrics">
          <div><dt>回路复测样本（含未通过）</dt><dd>${status.sample_size}</dd></div>
          <div><dt>九成恢复等待（估不出显示 —）</dt><dd>${estimate === null ? "—" : estimate + " 分钟"}</dd></div>
          <div><dt>最近停阀</dt><dd>${shutdown ? stamp(shutdown.stopped_at) : "未登记"}</dd></div>
          <div><dt>最早可放行时刻</dt><dd>${status.ready_at ? stamp(status.ready_at) : "—"}</dd></div>
          <div><dt>许可状态</dt><dd>${status.permit ? permitNames[status.permit.status] +
            "（" + basisNames[status.permit.basis] + "）" : "尚未生成"}</dd></div>
        </dl>
        ${shutdown ? `<h3>本次停阀的复测（迟到复测也只归此停阀）</h3>
          ${table(["复测时间", "结果", "登记人"], (status.retests ?? []).map(row =>
            [stamp(row.tested_at), row.passed ? "通过" : "未通过", row.recorded_by]))}`
          : '<p class="empty">没有停阀登记，班前卡不予放行。</p>'}
      </article>
      <h2>停阀与许可留底</h2>
      ${table(["停阀时间", "复测(通过/总数)", "许可", "首次复开"], history.map(row => [
        stamp(row.stopped_at),
        `${row.passed_count}/${row.retest_count}`,
        row.permit_status ? permitNames[row.permit_status] : "—",
        row.first_opened_at ? stamp(row.first_opened_at) : "—",
      ]))}
      </section><aside class="air-pane no-print">
      <h2>现场登记</h2>
      ${writable ? shutdownForm(code) + retestForm(shutdown) + reopenForm(code, releasable)
        : "<p>当前账号仅可查阅复位记录。</p>"}
      ${notice}</aside></div>`;

  root.querySelector("[data-circuit-select]").onchange = async event => {
    select("recovery_circuit", event.target.value);
    try { await recovery(root); }
    catch (error) { note(root, error.message); }
  };
  const bind = (selector, operation, success) => {
    const form = root.querySelector(selector);
    if (!form) return;
    form.onsubmit = attempt(root, form.querySelector("button"), async () => {
      const values = formValues(form);
      const result = await operation(values);
      await recovery(root);
      note(root, result?.message || success);
    });
  };
  bind("[data-shutdown-form]", values => airApi.addShutdown({
    circuit_code: values.circuit_code,
    stopped_at: asStationTime(values.stopped_at),
    note: values.note || null,
  }), "实际停阀已登记，班前卡开始按此时刻计时。");
  bind("[data-retest-form]", values => airApi.addRetest({
    shutdown_id: Number(values.shutdown_id),
    tested_at: asStationTime(values.tested_at),
    passed: values.passed === "true",
    note: values.note || null,
  }), "复测已归属原停阀留底。");
  bind("[data-reopen-form]", values => airApi.confirmReopening({
    circuit_code: values.circuit_code,
    opened_at: values.opened_at ? asStationTime(values.opened_at) : null,
    note: values.note || null,
  }), "复开已确认，许可已标记使用。");
}
