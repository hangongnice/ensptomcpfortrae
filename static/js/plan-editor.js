import { $, state, api, endpoint, vendors, notify, esc } from './core.js';

const lines = value => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);

// Compose a single-device draft without inventing a target, changes or a rollback.
// The advanced editor preserves all fields for multi-stage plans.
export function initPlanEditor(refresh) {
  const dialog = $('new-plan-dialog');
  const form = $('new-plan-form');
  const json = $('new-plan-json');
  const error = $('new-plan-error');
  const submit = form.querySelector('[type=submit]');
  let generated = '';
  let advanced = false;
  let saving = false;
  $('new-plan-title').textContent = '新建变更工单';
  json.setAttribute('aria-label', '多阶段工单 JSON');
  json.insertAdjacentHTML('beforebegin', `
    <div class="seg-group" role="group" aria-label="工单编辑方式">
      <button type="button" id="plan-simple" class="seg-btn">单台设备</button>
      <button type="button" id="plan-advanced" class="seg-btn">多阶段 JSON</button>
    </div>
    <div id="plan-fields" class="form-stack">
      <label class="field"><span>工单标题</span><input id="plan-title" class="ipt" maxlength="120" required placeholder="简要说明变更目的"></label>
      <label class="field"><span>目标设备</span><select id="plan-target" class="ipt-select" required></select></label>
      <div class="fields-2">
        <label class="field"><span>执行模式</span><select id="plan-mode" class="ipt-select">
          <option value="commands">普通命令</option><option value="config">配置模式</option>
        </select></label>
        <label class="field"><span>风险等级</span><select id="plan-risk" class="ipt-select">
          <option value="low">低风险</option><option value="medium" selected>中风险</option><option value="high">高风险</option>
        </select></label>
      </div>
      <label class="field"><span>变更命令 · 每行一条，最多 100 条</span>
        <textarea class="code-textarea mono" id="plan-commands" required rows="5" spellcheck="false"></textarea>
      </label>
      <label class="field"><span>回滚命令（可选）</span>
        <textarea class="code-textarea mono" id="plan-rollback" rows="3" placeholder="留空时无法通过此工单回滚该任务" spellcheck="false"></textarea>
      </label>
    </div>`);

  function draft() {
    const commands = lines($('plan-commands').value);
    return {
      title: $('plan-title').value.trim(), risk_level: $('plan-risk').value,
      pause_between_stages: true,
      stages: [{ name: '阶段 1', tasks: [{
        path: $('plan-target').value, mode: $('plan-mode').value, commands,
        rollback_commands: lines($('plan-rollback').value), pre_checks: [], post_checks: [], auto_save: false,
      }] }],
    };
  }
  function setMode(next) {
    advanced = next;
    $('plan-fields').hidden = advanced;
    for (const field of $('plan-fields').querySelectorAll('input, textarea, select')) field.disabled = advanced;
    $('plan-simple').setAttribute('aria-pressed', !advanced);
    $('plan-advanced').setAttribute('aria-pressed', advanced);
    json.hidden = json.disabled = !advanced;
    dialog.querySelector('.dlg-head p').textContent = advanced
      ? '首次切换会带入单台设备的内容。手动编辑后的 JSON 单独保留，仅提交当前页内容。'
      : '保存后进入待审批队列。创建草稿不会向设备下发命令。';
    error.hidden = true;
  }
  $('plan-simple').addEventListener('click', () => setMode(false));
  $('plan-advanced').addEventListener('click', () => {
    if (!json.value.trim() || json.value === generated) {
      generated = JSON.stringify(draft(), null, 2);
      json.value = generated;
    }
    setMode(true);
  });
  $('plan-new-btn').addEventListener('click', () => {
    const select = $('plan-target');
    const previous = select.value;
    select.innerHTML = '<option value="">选择设备…</option>' + [...state.inventory.values()].map(d =>
      `<option value="${esc(d.path)}">${esc(d.name)} · ${esc(endpoint(d))} · ${esc(vendors[d.vendor] || d.vendor)}${d.connected ? '' : ' · 离线'}${d.read_only ? ' · 只读' : ''}</option>`
    ).join('');
    if (state.inventory.has(previous)) select.value = previous;
    setMode(advanced);
    dialog.showModal();
  });
  for (const id of ['new-plan-close', 'new-plan-cancel']) $(id).addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving) return;
    error.hidden = true;
    const controls = [...form.elements].filter(el => !el.disabled);
    try {
      const data = advanced ? JSON.parse(json.value) : draft();
      if (!advanced && !state.inventory.has(data.stages[0].tasks[0].path)) throw new Error('请重新选择当前清单中的设备。');
      saving = true;
      controls.forEach(el => el.disabled = true);
      submit.textContent = '正在创建…';
      const res = await api('/api/change_plans', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      });
      state.selectedPlanId = res.plan.id;
      dialog.close();
      form.reset();
      generated = '';
      advanced = false;
      await refresh();
      notify(`已创建变更工单草稿 ${res.plan.title}`, 'success');
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      error.scrollIntoView({ block: 'nearest' });
    } finally {
      saving = false;
      controls.forEach(el => el.disabled = false);
      submit.textContent = '创建草稿工单';
    }
  });
}
