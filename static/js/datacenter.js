/* V3 Datacenter Modules: Global Read-Only Lock, Batch Onboarding Center, Network Atlas Studio & Change Plans Approval/Rollback Engine. */
import {
  $, vendors, state, bus, esc, api, notify, downloadText, timestampSlug, statusLabel,
} from './core.js';

import { probeConsoles } from './console-scan.js';

import { initPlanEditor } from './plan-editor.js';
import { flushTopology } from './topology.js';
import { reviewAction } from './review.js';

let atlasTab = 'anomalies';
let atlasRequest = 0;
let planRequest = 0;
const pendingPlans = new Set();

/* ==================== 1. Global Read-Only Discovery Lock ==================== */
export function renderGlobalReadOnly() {
  const locked = Boolean(state.safetyPolicy?.global_read_only);
  const btn = $('global-ro-toggle');
  if (!btn) return;
  btn.classList.toggle('is-locked', locked);
  btn.setAttribute('aria-pressed', locked);
  $('global-ro-label').textContent = locked ? '全网只读' : '正常运维';
}

async function toggleGlobalReadOnly(force = null) {
  const next = force === null ? !Boolean(state.safetyPolicy?.global_read_only) : Boolean(force);
  if (!next && !confirm('解除全网只读后，当前工作台和 MCP 可按设备策略执行写入。确认解除？')) return;
  $('global-ro-toggle').disabled = true;
  try {
    const res = await api('/api/safety/global_readonly', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: next }),
    });
    state.safetyPolicy = res.policy;
    renderGlobalReadOnly();
    notify(next ? '已开启「全网只读测绘模式」：所有配置写入与高危操作已全局锁定' : '已切换回正常运维模式', next ? 'info' : 'success');
  } catch (err) {
    notify(err.message, 'error');
  } finally {
    $('global-ro-toggle').disabled = false;
  }
}

export function renderApprovalMode() {
  const mode = state.safetyPolicy?.approval_mode === 'full_auto' ? 'full_auto' : 'manual';
  const select = $('plan-approval-mode');
  if (select) select.value = mode;
  const note = $('plan-approval-note');
  if (note) {
    note.textContent = mode === 'full_auto'
      ? '全自动放行：AI 提交工单后立即后台执行全部阶段，跳过人工审批与阶段暂停；只读锁仍然有效。'
      : '人工审批：AI 只能提交工单草稿，须在 Web 中审阅后执行。';
    note.classList.toggle('alert-banner', mode === 'full_auto');
  }
}

async function changeApprovalMode(next) {
  const select = $('plan-approval-mode');
  const previous = state.safetyPolicy?.approval_mode === 'full_auto' ? 'full_auto' : 'manual';
  if (next === previous) return;
  if (next === 'full_auto' && !confirm(
    '确认开启「全自动放行」？\n\n此后其他 AI 通过 MCP 提交变更工单时，将无需人工审批，自动执行全部阶段。全局与设备只读锁仍然有效。'
  )) {
    renderApprovalMode();
    return;
  }
  try {
    const res = await api('/api/safety', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ approval_mode: next }),
    });
    state.safetyPolicy = res.policy;
    renderApprovalMode();
    notify(next === 'full_auto' ? '已开启全自动放行：AI 新工单将自动执行' : '已恢复人工审批', next === 'full_auto' ? 'info' : 'success');
  } catch (err) {
    if (select) select.value = previous;
    notify(err.message, 'error');
  }
}

/* ==================== 2. Batch Onboarding Center ==================== */
function initOnboardingModal() {
  $('inv-batch-onboard-btn')?.addEventListener('click', () => {
    $('onboard-dialog').showModal();
  });

  for (const btn of document.querySelectorAll('[data-ob-tab]')) {
    btn.addEventListener('click', () => {
      const target = btn.dataset.obTab;
      for (const b of document.querySelectorAll('[data-ob-tab]')) {
        const active = b.dataset.obTab === target;
        b.setAttribute('aria-pressed', active);
        $('ob-pane-' + b.dataset.obTab).hidden = !active;
      }
    });
  }

  // Tab 1: CSV import
  $('ob-dl-tpl').addEventListener('click', async () => {
    try {
      const res = await api('/api/onboarding/csv_template');
      downloadText('datacenter-devices-template.csv', res.template, 'text/csv;charset=utf-8');
      notify('已下载批量入网 CSV 模板', 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  });
  $('ob-pick-csv').addEventListener('click', () => $('ob-csv-file').click());
  $('ob-csv-file').addEventListener('change', async event => {
    const f = event.target.files[0];
    if (!f) return;
    $('ob-csv-text').value = await f.text();
    event.target.value = '';
  });

  const runCsv = async (previewOnly) => {
    const box = $('ob-csv-result');
    box.innerHTML = '<span class="muted-note">正在解析 CSV…</span>';
    try {
      const res = await api('/api/onboarding/import_csv', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          csv_text: $('ob-csv-text').value,
          default_env: $('ob-csv-env').value,
          default_read_only: $('ob-csv-ro').checked,
          preview_only: previewOnly,
        }),
      });
      if (previewOnly) {
        box.innerHTML = `<div class="ob-row"><span>预检通过 <strong>${res.specs.length}</strong> 台设备</span>` +
          `${res.errors.length ? `<span class="tag tag-err">错误 ${res.errors.length} 行</span>` : '<span class="tag tag-ok">格式全部有效</span>'}</div>` +
          res.errors.map(e => `<div class="ob-row"><span class="tag tag-err">第 ${e.row || '?'} 行</span><span>${esc(e.error)}</span></div>`).join('');
      } else {
        box.innerHTML = `<div class="ob-row"><span>导入完成：新增 <strong>${res.added}</strong> 台，跳过重复 ${res.skipped} 台</span>` +
          `${res.errors.length ? `<span class="tag tag-warn">忽略错误 ${res.errors.length} 行</span>` : '<span class="tag tag-ok">全部成功</span>'}</div>`;
        notify(`CSV 批量入网完成：新增 ${res.added} 台设备`, 'success');
      }
    } catch (err) {
      box.innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
    }
  };
  $('ob-csv-preview').addEventListener('click', () => runCsv(true));
  $('ob-csv-import').addEventListener('click', () => runCsv(false));

  // Tab 2: CIDR Subnet scan
  $('ob-sub-transport').addEventListener('change', e => {
    $('ob-sub-port').value = e.target.value === 'ssh' ? '22' : '23';
  });
  $('ob-sub-run').addEventListener('click', async () => {
    const btn = $('ob-sub-run');
    const box = $('ob-sub-result');
    btn.disabled = true; btn.textContent = '扫描中…';
    box.innerHTML = '<span class="muted-note">正在并发探测管理网段存活端口…</span>';
    try {
      const res = await api('/api/onboarding/scan_subnet', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          cidr: $('ob-cidr').value.trim(),
          transport: $('ob-sub-transport').value,
          port: Number($('ob-sub-port').value) || 22,
          vendor: $('ob-sub-vendor').value,
          username: $('ob-sub-user').value.trim() || 'admin',
          env: $('ob-sub-env').value,
          read_only: $('ob-sub-ro').checked,
          auto_register: $('ob-sub-autoreg').checked,
        }),
      });
      box.innerHTML = `<div class="ob-row"><span>发现存活管理口 <strong>${res.found.length}</strong> 台（已入库 ${res.registered} 台，跳过 ${res.skipped} 台）</span></div>` +
        res.found.slice(0, 30).map(f => `<div class="ob-row"><code class="mono">${esc(f.host)}:${f.port}</code><span class="tag tag-ok">${f.rtt_ms} ms</span></div>`).join('');
      notify(`网段扫描完成：发现 ${res.found.length} 台`, 'success');
    } catch (err) {
      box.innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
    } finally {
      btn.disabled = false; btn.textContent = '开始网段扫描';
    }
  });

  // Tab 3: Multi-port USB-Console probe
  $('ob-ser-run').addEventListener('click', async () => {
    const btn = $('ob-ser-run');
    const box = $('ob-ser-result');
    btn.disabled = true; btn.textContent = '正在探测 COM 口…';
    box.innerHTML = '<span class="muted-note">正在依次尝试 9600/115200 波特率探测本机所有空闲串口…</span>';
    try {
      const res = await probeConsoles({
        env: $('ob-ser-env').value,
        read_only: $('ob-ser-ro').checked,
        auto_register: $('ob-ser-autoreg').checked,
      });
      if (!res.probed.length) {
        box.innerHTML = '<p class="muted-note">未检测到可用空闲 USB-Console 串口。</p>';
      } else {
        box.innerHTML = `<div class="ob-row"><span>共扫描 ${res.probed.length} 个串口，自动建档 <strong>${res.registered}</strong> 台</span></div>` +
          res.probed.map(p =>
            `<div class="ob-row"><span class="mono"><strong>${esc(p.serial_port)}</strong> (${esc(p.description)})</span>` +
            (p.responsive
              ? `<span class="tag tag-ok">${esc(p.hostname || '已响应')} · ${esc(vendors[p.vendor] || p.vendor)} · ${p.baud_rate}</span>`
              : `<span class="tag">${esc(p.error || '无提示符响应')}</span>`) +
            `</div>`
          ).join('');
      }
      notify(`串口探测完成：自动建档 ${res.registered} 台`, 'success');
    } catch (err) {
      box.innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
    } finally {
      btn.disabled = false; btn.textContent = '一键探测全部 COM 口';
    }
  });
}

/* ==================== 3. Network Atlas Studio ==================== */
export function renderAtlas() {
  const atlas = state.atlas;
  const sum = atlas?.summary || {};
  const online = [...state.inventory.values()].filter(d => d.connected);
  if (!$('atlas-build-btn').hasAttribute('aria-busy')) {
    $('atlas-build-btn').disabled = !online.length;
    $('atlas-build-btn').textContent = online.length ? `测绘在线设备 (${online.length})` : '暂无在线设备';
  }
  $('atlas-copy-md').disabled = !atlas?.markdown;
  $('atlas-export-md').disabled = !atlas?.markdown;
  $('atlas-export-json').disabled = !atlas;
  $('atlas-kpi-dev').textContent = String(sum.device_count || 0);
  $('atlas-kpi-if').textContent = `${sum.interfaces_up || 0} / ${sum.interface_count || 0}`;
  $('atlas-kpi-rt').textContent = `${sum.ospf_full || 0}/${sum.ospf_total || 0} · ${sum.bgp_ok || 0}/${sum.bgp_total || 0}`;
  $('atlas-kpi-anom').textContent = String(sum.anomaly_count || 0);
  const tsEl = $('atlas-updated-at');
  tsEl.textContent = atlas?.created_at ? `测绘于 ${atlas.created_at}` : '';
  tsEl.hidden = !atlas?.created_at;

  // Populate config slicer device dropdown
  const sSel = $('slicer-device');
  if (sSel) {
    const prev = sSel.value;
    const devs = [...state.inventory.values()];
    sSel.innerHTML = '<option value="">选择目标设备…</option>' +
      devs.map(d => `<option value="${esc(d.path)}">${esc(d.name)} (${esc(vendors[d.vendor] || d.vendor)})</option>`).join('');
    if (prev && devs.some(d => d.path === prev)) sSel.value = prev;
    else if (prev) sSel.dispatchEvent(new Event('input'));
  }

  for (const btn of document.querySelectorAll('[data-atlas-tab]')) {
    const active = btn.dataset.atlasTab === atlasTab;
    btn.setAttribute('aria-pressed', active);
    $('atlas-pane-' + btn.dataset.atlasTab).hidden = !active;
  }

  if (!atlas) {
    $('atlas-pane-anomalies').innerHTML = '<div class="empty-state"><p>暂无测绘报告</p>' +
      (online.length ? '<span class="muted-note">选择采集范围后，测绘当前在线设备。报告会同步到拓扑画布。</span>' :
        '<button type="button" class="link-btn" id="atlas-connect">前往设备资产连接设备 →</button>') + '</div>';
    $('atlas-md-preview').textContent = '完成测绘后可查看和复制简报。';
    $('atlas-pane-devices').innerHTML = '<p class="muted-note">暂无设备测绘画像。</p>';
    $('atlas-pane-layers').innerHTML = '<p class="muted-note">暂无 L2/L3 与安全数据。</p>';
    return;
  }

  // Tab 1: Health Anomalies
  const anomalies = atlas.anomalies || [];
  $('atlas-pane-anomalies').innerHTML = anomalies.length
    ? '<div class="atlas-anom-list">' + anomalies.map(a =>
        `<div class="atlas-anom-card sev-${esc(a.severity)}">` +
        `<div><span class="tag ${a.severity === 'high' ? 'tag-err' : 'tag-accent'}">${esc(a.category.toUpperCase())}</span> ` +
        `<strong>${esc(a.device)}</strong> — ${esc(a.message)}</div>` +
        `<button type="button" class="link-btn" data-atlas-jump="${esc(a.path)}">打开终端</button>` +
        `</div>`
      ).join('') + '</div>'
    : '<div class="empty-state compact"><p>本次采集范围内没有告警记录</p></div>';

  // Tab 2: Devices Table
  const devs = atlas.devices || [];
  $('atlas-pane-devices').innerHTML = '<div class="table-wrap"><table class="data-table"><thead><tr>' +
    '<th>设备名</th><th>厂商</th><th>型号 / 版本</th><th>接口 (UP/总)</th><th>VLAN</th><th>OSPF</th><th>BGP</th><th>默认网关</th></tr></thead><tbody>' +
    devs.map(d => {
      const ifs = d.interfaces || [];
      const up = ifs.filter(i => i.up).length;
      const ospf = d.ospf_peers || [];
      const bgp = d.bgp_peers || [];
      const gws = (d.routes?.default_gateways || []).join(', ') || '—';
      const ver = d.version_info?.model || d.version_info?.version || '—';
      return `<tr><td><strong class="mono">${esc(d.name)}</strong></td><td>${esc(vendors[d.vendor] || d.vendor)}</td>` +
        `<td class="muted-note">${esc(ver)}</td><td class="mono">${up}/${ifs.length}</td>` +
        `<td class="mono">${(d.vlans || []).length}</td>` +
        `<td class="mono">${ospf.filter(p => p.ok).length}/${ospf.length}</td>` +
        `<td class="mono">${bgp.filter(p => p.ok).length}/${bgp.length}</td>` +
        `<td class="mono">${esc(gws)}</td></tr>`;
    }).join('') + '</tbody></table></div>';

  // Tab 3: L2/L3/Security Detail Cards
  $('atlas-pane-layers').innerHTML = '<div class="atlas-layer-grid">' + devs.map(d => {
    const vlans = (d.vlans || []).map(v => `VLAN${v.id}(${v.name})`).join(', ') || '无';
    const trunks = (d.trunks || []).map(t => `${t.trunk}[${t.status}]`).join(', ') || '无';
    const vrrp = (d.vrrp || []).map(v => `VRID ${v.vrid} ${v.state} ${v.virtual_ip}`).join('; ') || '无';
    const stp = d.stp?.blocked_ports?.length ? `阻塞口: ${d.stp.blocked_ports.join(', ')}` : '无阻塞口';
    const sec = d.security || {};
    const zones = (sec.zones || []).join(', ') || '—';
    const acls = (sec.acls || []).slice(0, 8).join(', ') || '无';
    const protoCounts = Object.entries(d.routes?.counts_by_protocol || {}).map(([k, v]) => `${k}:${v}`).join(' · ') || '—';
    return `<div class="atlas-layer-card">` +
      `<div style="display:flex;justify-content:space-between;align-items:center"><strong class="mono">${esc(d.name)}</strong><span class="tag">${esc(vendors[d.vendor] || d.vendor)}</span></div>` +
      `<div class="kv-list">` +
      `<div class="kv-row"><span>VLAN</span><span class="mono">${esc(vlans)}</span></div>` +
      `<div class="kv-row"><span>聚合口</span><span class="mono">${esc(trunks)}</span></div>` +
      `<div class="kv-row"><span>STP</span><span class="mono">${esc(stp)}</span></div>` +
      `<div class="kv-row"><span>VRRP/HSRP</span><span class="mono">${esc(vrrp)}</span></div>` +
      `<div class="kv-row"><span>路由分布</span><span class="mono">${esc(protoCounts)}</span></div>` +
      `<div class="kv-row"><span>ACL / 安全域</span><span class="mono">${esc(acls)} | ${esc(zones)}</span></div>` +
      `</div></div>`;
  }).join('') + '</div>';

  // Tab 5: Markdown Brief
  $('atlas-md-preview').textContent = atlas.markdown || '';
}

export async function refreshAtlas() {
  renderAtlas();
  const id = ++atlasRequest;
  const original = state.atlas;
  try {
    const res = await api('/api/atlas/latest?section=all');
    if (id !== atlasRequest || state.atlas !== original) return;
    state.atlas = res.atlas || null;
    renderAtlas();
  } catch (err) {
    if (id === atlasRequest && state.currentView === 'atlas-view') notify(err.message, 'error');
  }
}

/* ==================== 4. Change Plans Studio (Approval, Execution & Rollback) ==================== */
const PLAN_STATUS_LABELS = {
  draft: ['待审批', 'tag-accent'],
  running: ['执行中', 'tag-warn'],
  paused_for_review: ['阶段暂停待复核', 'tag-warn'],
  paused_on_error: ['异常熔断', 'tag-err'],
  completed: ['已完成', 'tag-ok'],
  rolled_back: ['已回滚', 'tag'],
  rollback_partial: ['部分回滚', 'tag-warn'],
};

const RISK_LABELS = { low: ['低风险', 'tag-ok'], medium: ['中风险', 'tag-warn'], high: ['高风险', 'tag-err'] };

export function renderChangePlans() {
  const plans = state.changePlans || [];
  const draftCnt = plans.filter(p => p.status === 'draft' || p.status === 'paused_for_review' || p.status === 'paused_on_error').length;
  const badge = $('badge-plans');
  if (badge) { badge.textContent = String(draftCnt); badge.hidden = draftCnt === 0; }
  $('plans-count').textContent = String(plans.length);
  $('plans-empty').hidden = plans.length > 0;

  if (!state.selectedPlanId && plans.length) state.selectedPlanId = plans[0].id;
  if (state.selectedPlanId && !plans.some(p => p.id === state.selectedPlanId)) {
    state.selectedPlanId = plans[0]?.id || null;
  }

  $('plans-list').innerHTML = plans.map(p => {
    const [stLbl, stCls] = PLAN_STATUS_LABELS[p.status] || [p.status, ''];
    const [rkLbl, rkCls] = RISK_LABELS[p.risk_level] || ['中风险', 'tag-warn'];
    const active = p.id === state.selectedPlanId;
    return `<button type="button" class="plan-item${active ? ' active' : ''}" data-plan-select="${esc(p.id)}">` +
      `<div class="plan-item-top"><strong>${esc(p.title)}</strong><span class="tag ${stCls}">${esc(stLbl)}</span></div>` +
      `<div class="snap-item-meta"><span class="tag ${rkCls}">${esc(rkLbl)}</span><span>来源 ${esc(p.created_by || 'Web')}</span><span>${esc(p.created_at || '')}</span></div>` +
      `</button>`;
  }).join('');

  const cur = plans.find(p => p.id === state.selectedPlanId);
  $('plan-detail-empty').hidden = Boolean(cur);
  $('plan-detail-body').hidden = !cur;
  if (!cur) return;

  const [stLbl, stCls] = PLAN_STATUS_LABELS[cur.status] || [cur.status, ''];
  const [rkLbl, rkCls] = RISK_LABELS[cur.risk_level] || ['中风险', 'tag-warn'];
  const anyExecuted = cur.status !== 'rolled_back' && cur.stages.some(st => st.tasks.some(t => t.executed && !t.rolled_back && (t.rollback_commands || []).length > 0));
  const unknown = cur.stages.some(stage => stage.tasks.some(task => task.status === 'unknown'));
  const rollbackUnknown = cur.stages.some(stage => stage.tasks.some(task => task.rollback_result?.code === 'OUTCOME_UNKNOWN'));
  const canExecute = !unknown && ['draft', 'paused_for_review', 'paused_on_error'].includes(cur.status);
  const execText = cur.status === 'paused_for_review' ? '继续执行下一阶段' : cur.status === 'paused_on_error' ? '重试未完成阶段' : '批准并灰度执行';

  const stagesHtml = (cur.stages || []).map((st, sIdx) => {
    const tasksHtml = (st.tasks || []).map(tk => {
      const preHtml = (tk.pre_checks || []).length
        ? `<div><small class="muted-note">前置校验 (${tk.pre_checks.length})</small>` +
          tk.pre_checks.map((c, i) => {
            const res = tk.pre_results?.[i];
            const badgeHtml = res ? (res.passed ? '<span class="tag tag-ok">通过</span>' : `<span class="tag tag-err">失败: ${esc(res.reason)}</span>`) : '<span class="tag">待检</span>';
            return `<div class="check-row"><code class="mono">${esc(c.command)}</code>${badgeHtml}</div>`;
          }).join('') + `</div>`
        : '';
      const postHtml = (tk.post_checks || []).length
        ? `<div><small class="muted-note">变更后验收断言 (${tk.post_checks.length})</small>` +
          tk.post_checks.map((c, i) => {
            const res = tk.post_results?.[i];
            const badgeHtml = res ? (res.passed ? '<span class="tag tag-ok">验收通过</span>' : `<span class="tag tag-err">未通过: ${esc(res.reason)}</span>`) : '<span class="tag">待验</span>';
            return `<div class="check-row"><code class="mono">${esc(c.command)}</code>${badgeHtml}</div>`;
          }).join('') + `</div>`
        : '';
      return `<div class="task-card">` +
        `<div class="task-head"><div><strong class="mono">${esc(tk.device_name || tk.path)}</strong> <small class="muted-note mono">${esc(tk.path)} · ${esc(tk.mode)}</small></div>` +
        `${statusLabel(tk.status === 'pending' ? 'skipped' : tk.status)}</div>` +
        (tk.error ? `<p class="alert-banner">${esc(tk.error)}</p>` : '') +
        preHtml +
        `<div class="task-code-grid">` +
        `<div><small class="muted-note">增量变更命令 (${tk.commands.length} 条)</small><pre class="task-pre mono">${esc(tk.commands.join('\n'))}</pre></div>` +
        `<div><small class="muted-note">逆向回滚脚本 (${(tk.rollback_commands || []).length} 条)</small><pre class="task-pre mono">${esc((tk.rollback_commands || []).join('\n') || '（未配置回滚命令）')}</pre></div>` +
        `</div>` +
        postHtml +
        `</div>`;
    }).join('');
    return `<div class="stage-card"><div class="stage-head"><span>阶段 ${sIdx + 1} · ${esc(st.name)}</span>${statusLabel(st.status === 'pending' ? 'skipped' : st.status)}</div>` +
      `<div class="stage-tasks">${tasksHtml}</div></div>`;
  }).join('');

  const diffPairs = Object.entries(cur.baseline_snapshots || {})
    .filter(([p]) => cur.post_snapshots?.[p])
    .map(([p, baseId]) => `<button type="button" class="btn btn-ghost btn-sm" data-plan-diff-left="${esc(baseId)}" data-plan-diff-right="${esc(cur.post_snapshots[p])}">对比 ${esc(state.deviceNames[p] || p)} Diff</button>`)
    .join('');

  $('plan-detail-body').innerHTML = [
    '<div class="plan-detail-head">',
    `  <div><h3 class="sk-title">${esc(cur.title)}</h3><p class="sk-desc">${esc(cur.summary || '结构化多阶段网络变更工单')}</p>`,
    `    <div class="head-actions plan-tags-row"><span class="tag ${stCls}">${esc(stLbl)}</span><span class="tag ${rkCls}">${esc(rkLbl)}</span><span class="tag">来源：${esc(cur.created_by || 'Web')}</span>${cur.approval_mode === 'full_auto' ? '<span class="tag tag-warn">全自动放行</span>' : ''}${cur.pause_between_stages ? '<span class="tag">阶段间暂停复核</span>' : ''}</div>`,
    '  </div>',
    '  <div class="head-actions">',
    canExecute ? `<button type="button" class="btn btn-primary btn-sm" id="plan-exec-btn">${execText}</button>` : '',
    anyExecuted && !rollbackUnknown ? `<button type="button" class="btn btn-danger-ghost btn-sm" id="plan-rollback-btn">一键逆向回滚</button>` : '',
    diffPairs,
    `<button type="button" class="btn btn-quiet btn-sm" id="plan-del-btn">删除</button>`,
    '  </div>',
    '</div>',
    unknown || rollbackUnknown ? '<p class="review-warning">上次操作结果未知，请在设备上核实实际状态，避免重复下发。</p>' : '',
    `<div class="plan-stages">${stagesHtml}</div>`,
    (cur.execution_log || []).length ? `<pre class="plan-log-pre mono">${esc(cur.execution_log.join('\n'))}</pre>` : '',
  ].join('');
  if (pendingPlans.has(cur.id) || cur.status === 'running') {
    for (const b of $('plan-detail-body').querySelectorAll('#plan-exec-btn, #plan-rollback-btn, #plan-del-btn')) b.disabled = true;
  }
}

export async function refreshChangePlans() {
  const id = ++planRequest;
  const plans = state.changePlans.slice();
  try {
    const res = await api('/api/change_plans');
    if (id !== planRequest) return;
    if (plans.length !== state.changePlans.length || plans.some((plan, i) => plan !== state.changePlans[i])) return refreshChangePlans();
    state.changePlans = res.plans || [];
    renderChangePlans();
  } catch (err) {
    if (id === planRequest && state.currentView === 'plans-view') notify(err.message, 'error');
  }
}

export function initDatacenter() {
  // Global Read-Only Lock toggle
  $('global-ro-toggle')?.addEventListener('click', () => toggleGlobalReadOnly());

  // Batch Onboarding modal
  initOnboardingModal();

  // Network Atlas view
  for (const btn of document.querySelectorAll('[data-atlas-tab]')) {
    btn.addEventListener('click', () => {
      atlasTab = btn.dataset.atlasTab;
      renderAtlas();
    });
  }
  $('atlas-jump-topo')?.addEventListener('click', () => bus.emit('view:show', 'topology-view'));
  $('atlas-build-btn')?.addEventListener('click', async () => {
    const btn = $('atlas-build-btn');
    const paths = [...state.inventory.values()].filter(item => item.connected).map(item => item.path);
    if (!paths.length || btn.disabled) return;
    const scopes = [...document.querySelectorAll('#atlas-scopes input[type="checkbox"]:checked')].map(el => el.value);
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    btn.textContent = '正在测绘…';
    try {
      if (!await flushTopology()) return;
      const res = await api('/api/atlas/build', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths, scopes: scopes.length ? scopes : ['basic', 'l2', 'routing', 'security'], silent: true }),
      });
      state.atlas = res.atlas;
      renderAtlas();
      notify(`全网测绘完成：${res.atlas.summary.device_count} 台设备，发现 ${res.atlas.summary.anomaly_count} 项体检提醒`, 'success');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.removeAttribute('aria-busy');
      renderAtlas();
    }
  });
  $('atlas-copy-md')?.addEventListener('click', async () => {
    if (!state.atlas?.markdown) { notify('请先执行一次全网测绘', 'error'); return; }
    try {
      await navigator.clipboard.writeText(state.atlas.markdown);
      notify('已复制机房全景 Markdown 简报，可直接粘贴给 AI 分析', 'success');
    } catch {
      notify('剪贴板受限，请切到「Markdown 简报」标签手动复制', 'error');
    }
  });
  $('atlas-export-md')?.addEventListener('click', () => {
    if (!state.atlas?.markdown) { notify('请先执行一次全网测绘', 'error'); return; }
    downloadText(`network-atlas-${timestampSlug()}.md`, state.atlas.markdown, 'text/markdown;charset=utf-8');
  });
  $('atlas-export-json')?.addEventListener('click', () => {
    if (!state.atlas) { notify('请先执行一次全网测绘', 'error'); return; }
    downloadText(`network-atlas-${timestampSlug()}.json`, JSON.stringify(state.atlas, null, 2), 'application/json');
  });
  $('atlas-pane-anomalies')?.addEventListener('click', event => {
    if (event.target.closest('#atlas-connect')) bus.emit('view:show', 'inventory-view');
    const btn = event.target.closest('button[data-atlas-jump]');
    if (btn) bus.emit('device:select', btn.dataset.atlasJump);
  });

  // Config Section Slicer
  let sliceRequest = 0;
  for (const id of ['slicer-device', 'slicer-query', 'slicer-refresh']) {
    $(id).addEventListener('input', () => {
      ++sliceRequest;
      $('slicer-meta').textContent = '';
      $('slicer-output').textContent = '选择设备并输入关键词后提取配置。';
    });
  }

  $('slicer-run')?.addEventListener('click', async () => {
    const path = $('slicer-device').value;
    const query = $('slicer-query').value.trim();
    if (!path || !query) { notify('请选择设备并输入配置段关键词', 'error'); return; }
    const btn = $('slicer-run');
    const request = ++sliceRequest;
    btn.disabled = true; btn.textContent = '提取中…';
    try {
      const res = await api('/api/atlas/config_section', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, query, refresh: $('slicer-refresh').checked }),
      });
      if (request !== sliceRequest || path !== $('slicer-device').value) return;
      $('slicer-meta').textContent = `${res.device_name} · 命中 ${res.matched_blocks} 个配置块 (${res.total_lines} 行 · 来源 ${res.source})`;
      $('slicer-output').textContent = res.content || '（未匹配到任何配置段）';
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.disabled = false; btn.textContent = '精准提取';
    }
  });

  // Change Plans view
  renderApprovalMode();
  $('plan-approval-mode')?.addEventListener('change', event => changeApprovalMode(event.target.value));
  $('plan-refresh-btn')?.addEventListener('click', refreshChangePlans);
  $('plans-list')?.addEventListener('click', event => {
    const btn = event.target.closest('button[data-plan-select]');
    if (!btn) return;
    state.selectedPlanId = btn.dataset.planSelect;
    renderChangePlans();
  });

  initPlanEditor(refreshChangePlans);

  // Plan detail actions (Execute, Rollback, Diff, Delete)
  $('plan-detail-body')?.addEventListener('click', async event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    const planId = state.selectedPlanId;
    if (!planId) return;

    if (btn.id === 'plan-exec-btn' || btn.id === 'plan-rollback-btn') {
      const plan = state.changePlans.find(p => p.id === planId);
      if (!plan || pendingPlans.has(planId)) return;
      const rollback = btn.id === 'plan-rollback-btn';
      const remaining = plan.stages.filter(stage => stage.status !== 'ok');
      const paused = plan.pause_between_stages && state.safetyPolicy?.approval_mode !== 'full_auto';
      const tasks = rollback
        ? plan.stages.flatMap(stage => stage.tasks).filter(t => t.executed && !t.rolled_back && t.rollback_commands?.length)
        : (paused ? remaining.slice(0, 1) : remaining).flatMap(stage => stage.tasks).filter(t => t.status !== 'ok');
      const paths = [...new Set(tasks.map(t => t.path))];
      const unlock = Boolean(state.safetyPolicy?.global_read_only);
      const accepted = await reviewAction({
        title: rollback ? '核对回滚范围' : '核对工单执行范围',
        description: `${plan.title} · ${tasks.length} 项任务 · ${RISK_LABELS[plan.risk_level]?.[0] || '风险未标注'}`,
        warning: [
          unlock && '本次操作会先解除全网只读，完成后不会自动恢复。',
          rollback && '仅对已执行且提供回滚命令的任务按逆序回滚。',
          !rollback && tasks.some(t => t.executed) && '此前已尝试执行部分任务，请先核实设备状态。',
          !rollback && tasks.some(t => !t.rollback_commands?.length) && '部分任务未提供回滚命令。',
        ].filter(Boolean).join(' '),
        paths, action: (unlock ? '解除只读并' : '确认') + (rollback ? '回滚' : '执行'),
      });
      if (!accepted) return;
      if (plan !== state.changePlans.find(p => p.id === planId) || unlock !== Boolean(state.safetyPolicy?.global_read_only)) {
        notify('工单或只读状态已更新，请重新核对。', 'error');
        return;
      }
      pendingPlans.add(planId);
      renderChangePlans();
      try {
        const res = await api(`/api/change_plans/${encodeURIComponent(planId)}/${rollback ? 'rollback' : 'execute'}`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ unlock_global_readonly: unlock }),
        });
        const status = res.plan.status;
        notify(`工单状态 · ${PLAN_STATUS_LABELS[status]?.[0] || status}`,
          ['completed', 'rolled_back'].includes(status) ? 'success' : 'info');
      } catch (err) {
        notify(err.message, 'error');
      } finally {
        pendingPlans.delete(planId);
        await refreshChangePlans();
        renderChangePlans();
      }
    } else if (btn.id === 'plan-del-btn') {
      if (!confirm('确认删除此变更工单记录？')) return;
      try {
        await api(`/api/change_plans/${encodeURIComponent(planId)}`, { method: 'DELETE' });
        state.changePlans = state.changePlans.filter(p => p.id !== planId);
        renderChangePlans();
        notify('已删除变更工单');
      } catch (err) {
        notify(err.message, 'error');
      }
    } else if (btn.dataset.planDiffLeft && btn.dataset.planDiffRight) {
      bus.emit('snapshots:compare', { left: btn.dataset.planDiffLeft, right: btn.dataset.planDiffRight });
    }
  });

  bus.on('devices:render', () => { if (state.currentView === 'atlas-view') renderAtlas(); });
  bus.on('safety:render', () => { renderGlobalReadOnly(); renderApprovalMode(); });
}
