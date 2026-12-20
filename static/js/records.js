/* Execution Records view & Console recent-executions quick strip. */
import { $, state, bus, esc, statusLabel, endpoint } from './core.js';

export function renderRuns() {
  const badge = $('badge-records');
  badge.textContent = String(state.runs.length);
  badge.hidden = state.runs.length === 0;

  // Compact strip on console view (latest 6 runs)
  const stripCard = $('recent-runs-card');
  const stripList = $('recent-runs-list');
  stripCard.hidden = state.runs.length === 0;
  stripList.innerHTML = state.runs.slice(0, 6).map(run =>
    `<button type="button" class="recent-pill" data-recent-run="${esc(run.id)}">` +
    `${statusLabel(run.status)}` +
    `<strong class="mono">${esc(state.deviceNames[run.path] || run.name)}</strong>` +
    `<span>${esc(run.title.slice(0, 36))}</span>` +
    `<span class="muted-note">${esc(run.source)} · ${esc(run.time)}</span>` +
    `</button>`
  ).join('');

  // Full records table
  const srcF = $('rec-filter-source').value;
  const stF = $('rec-filter-status').value;
  const query = $('run-search').value.trim().toLowerCase();
  const filtered = state.runs.filter(run =>
    (!query || [run.title, run.name, run.path, endpoint(state.inventory.get(run.path)), state.deviceNames[run.path]].join(' ').toLowerCase().includes(query)) &&
    (srcF === 'all' || run.source === srcF) && (stF === 'all' || run.status === stF)
  );

  $('runs-empty').hidden = filtered.length > 0;
  const tbody = $('runs');
  tbody.innerHTML = filtered.map(run =>
    `<tr class="${run.id === state.selectedRun ? 'selected-record' : ''}">` +
    `<th scope="row"><button type="button" class="record-command" data-run="${esc(run.id)}" aria-pressed="${run.id === state.selectedRun}">${esc(run.title)}</button></th>` +
    `<td class="mono">${esc(state.deviceNames[run.path] || run.name)}</td>` +
    `<td class="col-hide-sm"><span class="tag">${esc(run.source)}</span></td>` +
    `<td class="col-hide-sm"><time class="mono">${esc(run.time)}</time></td>` +
    `<td class="col-right">${statusLabel(run.status)}</td></tr>`
  ).join('');

  const run = filtered.find(item => item.id === state.selectedRun);
  $('runs-reset').hidden = !(query || srcF !== 'all' || stF !== 'all');
  $('runs-empty').querySelector('p').textContent = !state.runs.length ? '暂无执行记录' : '没有匹配的记录';
  $('detail').hidden = !run;
  if (!run) return;
  $('detail-status').innerHTML = statusLabel(run.status);
  $('result-message').textContent = run.message;
  $('result-message').hidden = !run.message;
  $('result-message').dataset.status = run.status;
  $('steps').innerHTML = (run.steps || []).map(step =>
    `<li><code class="mono">${esc(step.command)}</code>${statusLabel(step.status)}</li>`
  ).join('');
  $('open-record-device').hidden = !state.inventory.has(run.path);
}

function resetFilters() {
  $('run-search').value = '';
  $('rec-filter-source').value = 'all';
  $('rec-filter-status').value = 'all';
}

export function initRecords() {
  $('rec-filter-source').insertAdjacentHTML('beforebegin',
    '<input type="search" class="ipt ipt-sm" id="run-search" placeholder="搜索设备、地址或命令" aria-label="搜索执行记录">');
  $('rec-filter-status').insertAdjacentHTML('afterend',
    '<button class="link-btn" type="button" id="runs-reset" hidden>清除筛选</button>');
  $('run-search').addEventListener('input', renderRuns);
  $('runs-reset').addEventListener('click', () => { resetFilters(); renderRuns(); });
  $('open-record-device').insertAdjacentHTML('beforebegin',
    '<button type="button" class="link-btn" id="record-snapshots">查看设备快照</button>');
  $('record-snapshots').addEventListener('click', () => {
    const run = state.runs.find(item => item.id === state.selectedRun);
    if (run?.path) bus.emit('snapshots:device', run.path);
  });
  $('rec-filter-source').addEventListener('change', renderRuns);
  $('rec-filter-status').addEventListener('change', renderRuns);

  $('runs').addEventListener('click', event => {
    const id = event.target.closest('button')?.dataset.run;
    if (!id) return;
    state.selectedRun = id === state.selectedRun ? undefined : id;
    renderRuns();
  });

  $('recent-runs-list').addEventListener('click', event => {
    const id = event.target.closest('button')?.dataset.recentRun;
    if (!id) return;
    resetFilters();
    state.selectedRun = id;
    renderRuns();
    bus.emit('view:show', 'records-view');
  });

  $('jump-records').addEventListener('click', () => bus.emit('view:show', 'records-view'));

  $('open-record-device').addEventListener('click', () => {
    const run = state.runs.find(r => r.id === state.selectedRun);
    if (run?.path) bus.emit('device:select', run.path);
  });

  bus.on('runs:render', renderRuns);
}
