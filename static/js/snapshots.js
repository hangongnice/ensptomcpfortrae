/* Configuration Snapshots capture, archive timeline, preview, and side-by-side / unified Diff. */
import { $, state, bus, esc, api, notify, downloadText } from './core.js';

let diffMode = 'split'; // 'split' | 'unified'
let lastDiff = null;
let previewSnap = null;
let diffRequest = 0;
let listRequest = 0;
let previewRequest = 0;
let comparison = '';
let capturingAll = false;
const capturing = new Set();

function clearPreview(message = '选择快照查看完整配置') {
  previewRequest++;
  previewSnap = null;
  $('snap-preview-meta').textContent = message;
  $('snap-preview-code').textContent = '';
  $('snap-preview-copy').disabled = true;
  $('snap-preview-download').disabled = true;
}

function resetDiff() {
  diffRequest++;
  lastDiff = null;
  comparison = '';
  renderDiffView();
}

function updateCaptureButtons() {
  const path = $('snap-target').value;
  $('snap-capture-one').disabled = capturingAll || !path || capturing.has(path);
  $('snap-capture-all').disabled = capturingAll || capturing.size > 0 || $('snap-target').options.length < 2;
}

function setTab(tab) {
  const isDiff = tab === 'diff';
  $('snap-tab-diff').setAttribute('aria-pressed', isDiff);
  $('snap-tab-content').setAttribute('aria-pressed', !isDiff);
  $('snap-diff-pane').hidden = !isDiff;
  $('snap-content-pane').hidden = isDiff;
}

export function renderSnapshotControls() {
  const online = [...state.inventory.values()].filter(i => i.connected);
  const targetSel = $('snap-target');
  const prev = targetSel.value;
  targetSel.innerHTML = '<option value="">选择在线设备…</option>' +
    online.map(d => `<option value="${esc(d.path)}">${esc(d.name)} (${esc(d.path)})</option>`).join('');
  if (online.some(d => d.path === prev)) targetSel.value = prev;
  else if (online.length === 1) targetSel.value = online[0].path;
  updateCaptureButtons();
}

export function renderSnapshots() {
  const badge = $('badge-snapshots');
  badge.textContent = String(state.snapshots.length);
  badge.hidden = state.snapshots.length === 0;

  // Device filter options
  const devFilter = $('snap-filter-device');
  const prevFilter = devFilter.value;
  const uniqueDevs = new Map();
  for (const s of state.snapshots) {
    if (!uniqueDevs.has(s.path)) uniqueDevs.set(s.path, state.deviceNames[s.path] || s.name || s.path);
  }
  devFilter.innerHTML = '<option value="all">全部设备</option>' +
    [...uniqueDevs.entries()].map(([p, n]) => `<option value="${esc(p)}">${esc(n)}</option>`).join('');
  if (prevFilter !== 'all' && !uniqueDevs.has(prevFilter)) {
    devFilter.add(new Option(state.deviceNames[prevFilter] || prevFilter, prevFilter));
  }
  devFilter.value = prevFilter || 'all';

  const filtered = devFilter.value === 'all'
    ? state.snapshots
    : state.snapshots.filter(s => s.path === devFilter.value);

  if (previewSnap && !filtered.some(s => s.id === previewSnap.id)) clearPreview();
  $('snap-empty').hidden = filtered.length > 0;
  $('snap-empty').querySelector('p').textContent = devFilter.value === 'all' ? '暂无配置快照' : '此设备暂无快照';
  $('snap-list').innerHTML = filtered.map(s => {
    const title = (state.deviceNames[s.path] || s.name) + (s.label ? ` · ${s.label}` : '');
    const active = previewSnap?.id === s.id ? ' active' : '';
    return `<div class="snap-item${active}" data-snap-id="${esc(s.id)}">` +
      `<div class="snap-item-top"><strong>${esc(title)}</strong><span class="tag mono">${s.line_count} 行</span></div>` +
      `<div class="snap-item-meta mono"><span>${esc(s.created_at)}</span><span>#${esc(s.sha256 || '')}</span></div>` +
      `<div class="snap-item-ops">` +
        `<button type="button" class="link-btn" data-snap-view="${esc(s.id)}">查看</button>` +
        `<button type="button" class="link-btn" data-snap-left="${esc(s.id)}">设为左</button>` +
        `<button type="button" class="link-btn" data-snap-right="${esc(s.id)}">设为右</button>` +
        `<button type="button" class="link-btn danger" data-snap-del="${esc(s.id)}">删除</button>` +
      `</div></div>`;
  }).join('');

  // Diff selectors
  const leftSel = $('diff-left');
  const rightSel = $('diff-right');
  const prevL = leftSel.value, prevR = rightSel.value;
  const opts = filtered.map(s => {
    const shortTime = (s.created_at || '').slice(5, 16);
    const desc = (state.deviceNames[s.path] || s.name) + (s.label ? ' · ' + s.label : '') + (shortTime ? ' (' + shortTime + ')' : '');
    return `<option value="${esc(s.id)}">${esc(desc)}</option>`;
  }).join('');
  leftSel.innerHTML = '<option value="">选择基准快照（左）…</option>' + opts;
  rightSel.innerHTML = '<option value="">选择对比快照（右）…</option>' + opts;
  if (filtered.some(s => s.id === prevL)) leftSel.value = prevL;
  if (filtered.some(s => s.id === prevR)) rightSel.value = prevR;
  if (!leftSel.value && !rightSel.value && filtered.length >= 2) {
    const newest = filtered.find((s, i) => filtered.some((other, j) => j > i && s.path === other.path));
    if (newest) {
      rightSel.value = newest.id;
      leftSel.value = filtered.find(s => s.path === newest.path && s.id !== newest.id).id;
    }
  }
  if (comparison && comparison !== JSON.stringify([leftSel.value, rightSel.value])) resetDiff();
}

function renderDiffView() {
  const container = $('diff-view');
  const statsBox = $('diff-stats');
  if (!lastDiff) {
    statsBox.innerHTML = '';
    container.innerHTML = '<div class="empty-state compact"><p>选择两份配置快照即可查看行级差异</p></div>';
    return;
  }
  const st = lastDiff.stats;
  statsBox.innerHTML = st.identical
    ? '<span class="tag tag-ok">配置完全一致</span>'
    : `<span class="tag tag-ok">+${st.added} 新增</span><span class="tag tag-err">-${st.removed} 删除</span><span class="tag">${st.unchanged} 未变</span>`;

  if (diffMode === 'unified') {
    if (!lastDiff.unified) {
      container.innerHTML = '<div class="empty-state compact"><p>两份快照内容完全一致，无差异行</p></div>';
      return;
    }
    const html = lastDiff.unified.split('\n').map(line => {
      if (line.startsWith('+++') || line.startsWith('---')) return `<span class="u-hunk">${esc(line)}</span>`;
      if (line.startsWith('@@')) return `<span class="u-hunk">${esc(line)}</span>`;
      if (line.startsWith('+')) return `<span class="u-add">${esc(line)}</span>`;
      if (line.startsWith('-')) return `<span class="u-del">${esc(line)}</span>`;
      return `<span>${esc(line)}\n</span>`;
    }).join('');
    container.innerHTML = `<pre class="diff-unified">${html}</pre>`;
    return;
  }

  const onlyChanged = $('diff-only-changed').checked;
  const rows = onlyChanged ? lastDiff.rows.filter(r => r.type !== 'equal') : lastDiff.rows;
  if (!rows.length) {
    container.innerHTML = '<div class="empty-state compact"><p>无差异行</p></div>';
    return;
  }
  const trs = rows.map(r => {
    const lCls = (r.type === 'delete' || (r.type === 'replace' && r.left_no != null)) ? 'diff-del' : '';
    const rCls = (r.type === 'insert' || (r.type === 'replace' && r.right_no != null)) ? 'diff-add' : '';
    return `<tr>` +
      `<td class="diff-num ${lCls}">${r.left_no ?? ''}</td><td class="${lCls}">${esc(r.left)}</td>` +
      `<td class="diff-sep"></td>` +
      `<td class="diff-num ${rCls}">${r.right_no ?? ''}</td><td class="${rCls}">${esc(r.right)}</td>` +
      `</tr>`;
  }).join('');
  container.innerHTML = `<table class="diff-table"><tbody>${trs}</tbody></table>`;
}

async function runDiff() {
  const leftId = $('diff-left').value;
  const rightId = $('diff-right').value;
  if (!leftId || !rightId) { notify('请先在左右各选择一份快照', 'error'); return; }
  resetDiff();
  if (leftId === rightId) { notify('请选择两个不同的快照版本', 'error'); return; }
  const id = ++diffRequest;
  comparison = JSON.stringify([leftId, rightId]);
  setTab('diff');
  $('diff-view').textContent = '正在比对两个版本…';
  try {
    const result = await api('/api/snapshots/diff', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ left_id: leftId, right_id: rightId }),
    });
    if (id !== diffRequest) return;
    lastDiff = result;
    renderDiffView();
  } catch (err) {
    if (id === diffRequest) $('diff-view').textContent = '对比失败，' + err.message;
  }
}

async function openPreview(snapId) {
  clearPreview('正在读取快照…');
  const id = previewRequest;
  setTab('content');
  try {
    const snap = await api('/api/snapshots/' + encodeURIComponent(snapId));
    if (id !== previewRequest || !state.snapshots.some(s => s.id === snapId)) return;
    previewSnap = snap;
    $('snap-preview-meta').textContent =
      `${snap.name}${snap.label ? ' · ' + snap.label : ''} | ${snap.created_at} | ${snap.line_count} 行 | ${snap.command}`;
    $('snap-preview-code').textContent = snap.content;
    $('snap-preview-copy').disabled = false;
    $('snap-preview-download').disabled = false;
    renderSnapshots();
  } catch (err) {
    if (id === previewRequest) clearPreview('读取失败，' + err.message);
  }
}

export async function captureSingleSnapshot(path, label = '') {
  const item = state.inventory.get(path);
  if (!item?.connected) { notify('设备未连接，无法抓取配置快照', 'error'); return; }
  if (capturingAll || capturing.has(path)) return;
  capturing.add(path);
  updateCaptureButtons();
  notify(`正在抓取 ${item.name} 运行配置…`);
  try {
    const res = await api('/api/snapshots/capture', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, label, timeout: 30 }),
    });
    if (!state.snapshots.some(s => s.id === res.snapshot.id)) {
      state.snapshots.unshift(res.snapshot);
    }
    renderSnapshots();
    notify(`已保存 ${item.name} 配置快照（${res.snapshot.line_count} 行）`, 'success');
  } catch (err) {
    notify(`抓取快照失败：${err.message}`, 'error');
  } finally {
    capturing.delete(path);
    updateCaptureButtons();
  }
}

export async function refreshSnapshots(context = null) {
  const request = ++listRequest;
  const before = state.snapshots.map(s => s.id).join(',');
  try {
    const list = await api('/api/snapshots');
    if (request !== listRequest) return;
    if (before !== state.snapshots.map(s => s.id).join(',')) return refreshSnapshots(context);
    state.snapshots = list;
    renderSnapshots();
    if (!context || state.currentView !== 'snapshots-view') return;
    const filter = $('snap-filter-device');
    if (context.path && ![...filter.options].some(o => o.value === context.path)) {
      filter.add(new Option(state.deviceNames[context.path] || context.path, context.path));
    }
    filter.value = context.path || 'all';
    filter.dispatchEvent(new Event('change'));
    if (context.left && context.right) {
      $('diff-left').value = context.left;
      $('diff-right').value = context.right;
      if (!$('diff-left').value || !$('diff-right').value) {
        notify('工单关联的快照已不存在，无法比较。', 'error');
        return;
      }
      await runDiff();
    }
  } catch (err) {
    if (request === listRequest && state.currentView === 'snapshots-view') notify(err.message, 'error');
  }
}

export function initSnapshots() {
  $('snap-tab-diff').addEventListener('click', () => setTab('diff'));
  $('snap-tab-content').addEventListener('click', () => setTab('content'));
  $('snap-target').addEventListener('change', updateCaptureButtons);
  $('snap-filter-device').addEventListener('change', () => {
    clearPreview();
    resetDiff();
    $('diff-left').value = $('diff-right').value = '';
    renderSnapshots();
    setTab('diff');
  });
  for (const id of ['diff-left', 'diff-right']) $(id).addEventListener('change', resetDiff);
  renderSnapshotControls();

  $('snap-capture-one').addEventListener('click', () => {
    const path = $('snap-target').value;
    if (!path) { notify('请先选择一台在线设备', 'error'); return; }
    captureSingleSnapshot(path, $('snap-label').value.trim());
  });

  $('snap-capture-all').addEventListener('click', async () => {
    const online = [...state.inventory.values()].filter(i => i.connected).map(i => i.path);
    if (!online.length) { notify('当前暂无在线设备', 'error'); return; }
    capturingAll = true;
    updateCaptureButtons();
    notify(`正在并行抓取 ${online.length} 台设备运行配置…`);
    try {
      const res = await api('/api/snapshots/capture', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths: online, label: $('snap-label').value.trim(), timeout: 30 }),
      });
      await refreshSnapshots();
      notify(`全网快照完成：成功 ${res.succeeded}/${res.total}`, res.succeeded === res.total ? 'success' : 'error');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      capturingAll = false;
      renderSnapshotControls();
    }
  });

  $('snap-list').addEventListener('click', async event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.dataset.snapView) openPreview(btn.dataset.snapView);
    else if (btn.dataset.snapLeft) {
      resetDiff();
      $('diff-left').value = btn.dataset.snapLeft;
      setTab('diff');
      if ($('diff-right').value) runDiff();
    } else if (btn.dataset.snapRight) {
      resetDiff();
      $('diff-right').value = btn.dataset.snapRight;
      setTab('diff');
      if ($('diff-left').value) runDiff();
    } else if (btn.dataset.snapDel) {
      const id = btn.dataset.snapDel;
      if (!confirm('确认删除此配置快照？')) return;
      try {
        await api('/api/snapshots/' + encodeURIComponent(id), { method: 'DELETE' });
        state.snapshots = state.snapshots.filter(s => s.id !== id);
        if (previewSnap?.id === id) clearPreview();
        renderSnapshots();
        notify('快照已删除');
      } catch (err) {
        notify(err.message, 'error');
      }
    }
  });

  $('diff-run').addEventListener('click', runDiff);
  $('diff-mode-split').addEventListener('click', () => {
    diffMode = 'split';
    $('diff-mode-split').setAttribute('aria-pressed', 'true');
    $('diff-mode-unified').setAttribute('aria-pressed', 'false');
    renderDiffView();
  });
  $('diff-mode-unified').addEventListener('click', () => {
    diffMode = 'unified';
    $('diff-mode-split').setAttribute('aria-pressed', 'false');
    $('diff-mode-unified').setAttribute('aria-pressed', 'true');
    renderDiffView();
  });
  $('diff-only-changed').addEventListener('change', renderDiffView);

  $('snap-preview-copy').addEventListener('click', async () => {
    if (!previewSnap) return;
    try {
      await navigator.clipboard.writeText(previewSnap.content);
      notify('已复制配置全文', 'success');
    } catch {
      notify('复制失败，请手动选中复制', 'error');
    }
  });
  $('snap-preview-download').addEventListener('click', () => {
    if (!previewSnap) return;
    const safe = `${previewSnap.name}-${previewSnap.created_at}`.replace(/[^\w.-]+/g, '_');
    downloadText(`${safe}.cfg`, previewSnap.content);
  });

  bus.on('devices:render', renderSnapshotControls);
  bus.on('snapshots:render', renderSnapshots);
  bus.on('snapshot:captureOne', ({ path }) => captureSingleSnapshot(path));
}
