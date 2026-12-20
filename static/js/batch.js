/* Multi-device Batch Command & Multi-Vendor Config Deployment view. */
import {
  $, APP_NAME, vendors, transports, state, bus, esc, endpoint, statusLabel, envBadge, api, notify,
  downloadText, timestampSlug, requestDangerousConfirm,
} from './core.js';

import { reviewAction, targetIdentity } from './review.js';

let busy = false;
const selectedPaths = new Set();
let mode = 'commands';
let lastReport = null;

const TEMPLATES = {
  'vrp-inspect': {
    mode: 'commands',
    lines: ['display version', 'display ip interface brief', 'display ip routing-table'],
  },
  'vrp-ospf': {
    mode: 'commands',
    lines: ['display ospf peer brief', 'display ospf interface', 'display ip routing-table protocol ospf'],
  },
  'vrp-vlan': {
    mode: 'config',
    lines: ['vlan batch 10 20', 'vlan 10', ' description Office', 'quit'],
  },
  'comware-inspect': {
    mode: 'commands',
    lines: ['display version', 'display ip interface brief', 'display lldp neighbor-information list'],
  },
  'ios-inspect': {
    mode: 'commands',
    lines: ['show version', 'show ip interface brief', 'show ip route'],
  },
  'rgos-inspect': {
    mode: 'commands',
    lines: ['show version', 'show ip interface brief', 'show interface status'],
  },
};

function parseCommands() {
  return $('batch-commands').value
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean);
}

function updateReadyState() {
  const count = parseCommands().length;
  const n = selectedPaths.size;
  const problem = !n ? '选择在线设备' : n > 50 ? '一次最多选择 50 台设备' :
    !count ? '输入命令或载入模板' : count > 200 ? '最多 200 条命令' :
    !$('batch-timeout').validity.valid || !$('batch-timeout').value ? '超时范围为 1–300 秒' : '';
  $('batch-selected-count').textContent = `已选 ${n}`;
  $('batch-ready').textContent = problem || `${n} 台设备 · 每台 ${count} 条命令`;
  $('batch-run').disabled = busy || Boolean(problem);
  $('batch-run').textContent = busy ? '处理中…' : '核对并下发';
}

function updateLineCount() {
  updateReadyState();
  const count = parseCommands().length;
  $('batch-line-count').textContent = `${count} 条命令`;
}

function setMode(nextMode) {
  mode = nextMode;
  $('batch-mode-commands').setAttribute('aria-pressed', mode === 'commands');
  $('batch-mode-config').setAttribute('aria-pressed', mode === 'config');
  if (mode === 'config') $('batch-stop-error').checked = true;
  $('batch-stop-error').disabled = mode === 'config';
}

export function renderBatchTargets() {
  const devices = [...state.inventory.values()];
  for (const p of [...selectedPaths]) {
    if (!state.inventory.get(p)?.connected) selectedPaths.delete(p);
  }
  updateReadyState();
  const container = $('batch-device-list');
  if (!devices.length) {
    container.innerHTML = '<div class="empty-state compact"><p>暂无设备</p><span class="muted-note">请先扫描或添加设备并连接。</span></div>';
    return;
  }
  container.innerHTML = devices.map(item => {
    const online = Boolean(item.connected);
    const checked = online && selectedPaths.has(item.path);
    return `<label class="batch-dev-row ${online ? '' : 'is-offline'}">` +
      `<input type="checkbox" data-batch-path="${esc(item.path)}" ${checked ? 'checked' : ''} ${online ? '' : 'disabled'}>` +
      `<i class="device-dot" data-connected="${online}"></i>` +
      `<div class="batch-dev-meta"><strong>${esc(item.name)}</strong>` +
      `<small class="mono">${esc(vendors[item.vendor] || item.vendor)} · ${esc(transports[item.transport] || item.transport)} ${esc(endpoint(item, true))}</small></div>` +
      (online ? envBadge(item.env || 'simulator', item.read_only) : `<button type="button" class="link-btn" data-batch-connect="${esc(item.path)}">连接</button>`) +
      `</label>`;
  }).join('');
}

function renderReport(report) {
  lastReport = report;
  $('batch-report').hidden = false;
  $('batch-summary').innerHTML = [
    `<span class="tag">总计 ${report.total}</span>`,
    `<span class="tag tag-ok">成功 ${report.succeeded}</span>`,
    report.failed ? `<span class="tag tag-err">失败 ${report.failed}</span>` : '',
    report.unknown ? `<span class="tag tag-warn">结果未知 ${report.unknown}</span>` : '',
  ].join('');

  $('batch-results').innerHTML = report.results.map(item => {
    const stepsHtml = (item.results || []).map(step => {
      const ok = step.command_ok !== false;
      return `<div><div style="display:flex;justify-content:space-between;gap:8px;margin-bottom:4px">` +
        `<code class="mono">${esc(step.command || '')}</code>` +
        `${ok ? statusLabel('ok') : statusLabel('error')}</div>` +
        `<pre class="batch-step-pre mono">${esc((step.output || step.error || '').trim())}</pre></div>`;
    }).join('');
    const errBox = item.error ? `<p class="alert-banner">${esc(item.error)}</p>` : '';
    const saveBox = item.save_result
      ? `<p class="muted-note">保存配置：${item.save_result.skipped ? esc(item.save_result.message) : item.save_result.success && item.save_result.command_ok !== false ? '已成功保存' : esc(item.save_result.error || item.save_result.error_line || '保存未确认')}</p>`
      : '';
    return `<details class="batch-res-item" ${item.status !== 'ok' ? 'open' : ''}>` +
      `<summary><span>${esc(item.name)} <small class="mono muted-note">${esc(item.path)}</small></span>${statusLabel(item.status)}</summary>` +
      `<div class="batch-res-body">${errBox}${stepsHtml}${saveBox}</div></details>`;
  }).join('');
}

async function executeBatch() {
  if (busy || $('batch-run').disabled) return;
  const paths = [...selectedPaths];
  const commands = parseCommands();
  const payload = {
    mode, commands, timeout: Number($('batch-timeout').value),
    stop_on_error: mode === 'config' || $('batch-stop-error').checked,
    auto_save: $('batch-auto-save').checked,
  };
  const identities = new Map(paths.map(p => [p, targetIdentity(p)]));
  const send = (targets, confirmed = false) => api('/api/devices/batch_execute', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...payload, paths: targets, confirm_dangerous: confirmed }),
  });
  busy = true;
  updateReadyState();
  try {
    const accepted = await reviewAction({
      title: '核对批量下发', paths, commands, action: '确认下发',
      description: [mode === 'config' ? '配置模式' : '命令模式', `每条 ${payload.timeout} 秒`,
        payload.stop_on_error ? '遇错停止' : '遇错继续', payload.auto_save ? '成功后保存配置' : '不自动保存'].join(' · '),
      warning: paths.some(p => state.inventory.get(p)?.env === 'prod_hw') ? '本次包含生产设备，请核对目标和命令。' : '',
    });
    if (!accepted) return;
    $('batch-report').hidden = true;
    const report = await send(paths);
    // A mixed response can include completed devices. Only explicitly blocked paths
    // with no executed steps may be resubmitted, using the exact reviewed payload.
    for (const [index, entry] of report.results.entries()) {
      if (entry.status !== 'error' || entry.code !== 'DANGEROUS_CONFIRM_REQUIRED' ||
          entry.results?.length || !identities.has(entry.path)) continue;
      const identity = identities.get(entry.path);
      identities.delete(entry.path);
      if (!await requestDangerousConfirm(entry)) continue;
      if (identity !== targetIdentity(entry.path)) {
        entry.error = '目标设备状态已改变，未继续下发。';
        continue;
      }
      try {
        const retry = await send([entry.path], true);
        const row = retry.results.find(r => r.path === entry.path);
        if (!row) throw new Error('未收到目标设备的确认结果');
        report.results[index] = row;
      } catch (err) {
        report.results[index] = { ...entry, code: 'OUTCOME_UNKNOWN', status: 'unknown',
          error: `未能确认下发结果，请先核查设备。${err.message}` };
      }
    }
    report.succeeded = report.results.filter(r => r.status === 'ok').length;
    report.failed = report.results.filter(r => r.status === 'error').length;
    report.unknown = report.results.filter(r => r.status === 'unknown').length;
    renderReport(report);
    if (state.currentView === 'batch-view') $('batch-report').scrollIntoView({ block: 'nearest' });
    notify(`批量下发完成，成功 ${report.succeeded}/${report.total}`, report.succeeded === report.total ? 'success' : 'error');
  } catch (err) {
    notify(err.status ? err.message : '未收到完整下发结果，请先核对执行记录和设备状态。', 'error');
  } finally {
    busy = false;
    updateReadyState();
  }
}

export function initBatch() {
  $('batch-clear').before(Object.assign(document.createElement('span'), { id: 'batch-ready', className: 'workflow-hint' }));
  $('batch-timeout').addEventListener('input', updateReadyState);
  updateReadyState();
  bus.on('batch:targets', paths => {
    selectedPaths.clear();
    for (const path of paths) if (state.inventory.get(path)?.connected) selectedPaths.add(path);
    renderBatchTargets();
    bus.emit('view:show', 'batch-view');
  });
  $('batch-go-connect').addEventListener('click', () => bus.emit('view:show', 'inventory-view'));
  $('batch-mode-commands').addEventListener('click', () => setMode('commands'));
  $('batch-mode-config').addEventListener('click', () => setMode('config'));

  $('batch-device-list').addEventListener('change', event => {
    const cb = event.target.closest('input[data-batch-path]');
    if (!cb) return;
    if (cb.checked) selectedPaths.add(cb.dataset.batchPath);
    else selectedPaths.delete(cb.dataset.batchPath);
    updateReadyState();
  });
  $('batch-device-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-batch-connect]');
    if (!btn) return;
    event.preventDefault();
    bus.emit('device:connect', btn.dataset.batchConnect);
  });

  $('batch-select-all').addEventListener('click', () => {
    for (const item of state.inventory.values()) {
      if (item.connected) selectedPaths.add(item.path);
    }
    renderBatchTargets();
  });
  $('batch-select-none').addEventListener('click', () => {
    selectedPaths.clear();
    renderBatchTargets();
  });
  $('batch-vendor-filter').addEventListener('click', event => {
    const chip = event.target.closest('button[data-select-vendor]');
    if (!chip) return;
    selectedPaths.clear();
    for (const item of state.inventory.values()) {
      if (item.connected && item.vendor === chip.dataset.selectVendor) selectedPaths.add(item.path);
    }
    renderBatchTargets();
  });

  $('batch-template').addEventListener('change', event => {
    const tpl = TEMPLATES[event.target.value];
    if (!tpl) return;
    if (parseCommands().length && !confirm('载入模板将替换当前脚本，继续吗？')) {
      event.target.value = '';
      return;
    }
    setMode(tpl.mode);
    $('batch-commands').value = tpl.lines.join('\n');
    updateLineCount();
    event.target.value = '';
  });
  $('batch-commands').addEventListener('input', updateLineCount);
  $('batch-clear').addEventListener('click', () => {
    $('batch-commands').value = '';
    updateLineCount();
  });

  $('batch-run').addEventListener('click', executeBatch);

  $('batch-export').addEventListener('click', () => {
    if (!lastReport) return;
    const lines = [
      `# ${APP_NAME} 批量执行报告 (${new Date().toLocaleString()})`,
      `模式: ${lastReport.mode} | 总计: ${lastReport.total} | 成功: ${lastReport.succeeded} | 失败: ${lastReport.failed} | 未知: ${lastReport.unknown}`,
      '',
    ];
    for (const dev of lastReport.results) {
      lines.push(`==================== ${dev.name} (${dev.path}) [${dev.status}] ====================`);
      if (dev.error) lines.push(`错误: ${dev.error}`);
      for (const step of dev.results || []) {
        lines.push(`--- ${step.command} (${step.command_ok === false ? 'FAIL' : 'OK'}) ---`);
        lines.push((step.output || step.error || '').trim());
      }
      lines.push('');
    }
    downloadText(`batch-report-${timestampSlug()}.txt`, lines.join('\n'));
  });

  bus.on('devices:render', renderBatchTargets);
}
