/* Dedicated eNSP Pro Workspace, Sandbox Console Inventory, Topology Preview & ZIP Transfer. */
import { $, state, socket, bus, esc, api, token, notify } from './core.js';
import { renderProMap } from './topology.js';
import { showScannedTerminals } from './terminals.js';

let savedUrl = '';
let lastConfig = null;
let editing = false;
let configRequest = 0;
let saving = false;
let topologyRequest = 0;
let lastTopology = null;
let activeSandboxLabel = '';

function isProDevice(item) {
  return Boolean(item && (item.source === 'pro' || String(item.path || '').startsWith('pro:')));
}

function setStatusTag(el, text, cls = '') {
  if (!el) return;
  el.textContent = text;
  el.className = 'tag' + (cls ? ' ' + cls : '');
}

function updateHeaderStatus(cfg) {
  const pill = $('pro-view-status-pill');
  const urlTag = $('pro-view-url-tag');
  const credTag = $('pro-view-cred-state');
  const kpiSb = $('pro-kpi-sandbox');

  if (!cfg || !cfg.base_url) {
    setStatusTag(pill, '未配置平台', 'tag-warn');
    if (urlTag) urlTag.hidden = true;
    setStatusTag(credTag, '未配置', '');
    if (kpiSb && !activeSandboxLabel) kpiSb.textContent = '未配置';
    return;
  }

  setStatusTag(pill, activeSandboxLabel ? `已连通 · ${activeSandboxLabel}` : '平台已配置', activeSandboxLabel ? 'tag-ok' : 'tag-accent');
  if (urlTag) {
    urlTag.textContent = cfg.base_url;
    urlTag.hidden = false;
  }
  const hasCreds = Boolean(cfg.console_password_set || cfg.session_cookie_set);
  const credParts = [];
  if (cfg.console_password_set) credParts.push('密码');
  if (cfg.session_cookie_set) credParts.push('会话票');
  setStatusTag(credTag, hasCreds ? `${credParts.join(' / ')}已加密保存` : '凭据未设置', hasCreds ? 'tag-ok' : '');
  if (kpiSb) {
    if (activeSandboxLabel) kpiSb.textContent = activeSandboxLabel;
    else if (cfg.sandbox_id != null) kpiSb.textContent = `#${cfg.sandbox_id}`;
    else kpiSb.textContent = '跟随最近';
  }
}

function fillForms(cfg) {
  if (!cfg) return;
  lastConfig = cfg;
  savedUrl = cfg.base_url || '';

  const pairs = [
    ['pro-url', 'pro-view-url', savedUrl],
    ['pro-sandbox', 'pro-view-sandbox', cfg.sandbox_id ?? ''],
  ];
  for (const [dlgId, viewId, val] of pairs) {
    if ($(dlgId)) $(dlgId).value = val;
    if ($(viewId)) $(viewId).value = val;
  }
  if ($('pro-view-heartbeat')) $('pro-view-heartbeat').value = cfg.heartbeat_seconds ?? 30;
  for (const id of ['pro-tls', 'pro-view-tls']) {
    if ($(id)) $(id).checked = Boolean(cfg.verify_tls);
  }
  for (const id of ['pro-clear-cookie', 'pro-view-clear-cookie']) {
    if ($(id)) $(id).checked = false;
  }
  const secretSpecs = [
    [['pro-cookie', 'pro-view-cookie'], cfg.session_cookie_set],
    [['pro-password', 'pro-view-password'], cfg.console_password_set],
  ];
  for (const [ids, isSet] of secretSpecs) {
    for (const id of ids) {
      const el = $(id);
      if (!el) continue;
      el.value = '';
      el.placeholder = isSet ? '已保存，留空保留' : '尚未设置';
    }
  }
  updateHeaderStatus(cfg);
}

export function renderProDevices() {
  const allPro = [...state.inventory.values()].filter(isProDevice);
  const onlinePro = allPro.filter(d => d.connected);

  if ($('pro-kpi-total')) $('pro-kpi-total').textContent = String(allPro.length);
  if ($('pro-kpi-online')) $('pro-kpi-online').textContent = String(onlinePro.length);
  if ($('pro-dev-count-pill')) $('pro-dev-count-pill').textContent = String(allPro.length);
  if ($('pro-view-open-all')) $('pro-view-open-all').disabled = onlinePro.length === 0;

  if (!activeSandboxLabel && allPro.length && allPro[0].sandbox_id != null) {
    activeSandboxLabel = `#${allPro[0].sandbox_id}`;
    updateHeaderStatus(lastConfig);
  }

  const q = ($('pro-dev-search')?.value || '').trim().toLowerCase();
  const rows = q
    ? allPro.filter(d => [d.name, d.model, d.path].join(' ').toLowerCase().includes(q))
    : allPro;

  const emptyEl = $('pro-dev-empty');
  const tbody = $('pro-dev-tbody');
  emptyEl.hidden = rows.length > 0;
  if (!rows.length) {
    $('pro-empty-title').textContent = q ? '没有匹配的沙箱设备' : '暂无沙箱设备';
    emptyEl.querySelector('.muted-note').hidden = Boolean(q);
    $('pro-empty-refresh').hidden = Boolean(q);
    $('pro-reset-search').hidden = !q;
  }
  if (tbody) {
    tbody.innerHTML = rows.map(item => {
      const p = esc(item.path);
      const pending = state.connecting.has(item.path);
      const statusBadge = item.connected
        ? '<span class="tag tag-ok">在线</span>'
        : pending
          ? '<span class="tag tag-warn">连接中</span>'
          : item.ready === false
            ? '<span class="tag tag-warn">启动中 / 未开机</span>'
            : '<span class="tag">离线</span>';
      return `<tr>` +
        `<td><strong class="mono">${esc(item.name)}</strong>${item.read_only ? ' <span class="tag tag-warn">只读</span>' : ''}</td>` +
        `<td><span class="tag">${esc(item.model || 'VRP')}</span></td>` +
        `<td class="mono muted-note col-hide-sm">${p}</td>` +
        `<td>${statusBadge}</td>` +
        `<td class="col-right"><div class="row-ops">` +
          (item.connected
            ? `<button type="button" class="link-btn" data-pro-term="${p}">终端</button>` +
              `<button type="button" class="link-btn" data-pro-snap="${p}">快照</button>` +
              `<button type="button" class="link-btn danger" data-pro-disc="${p}">断开</button>`
            : `<button type="button" class="link-btn" data-pro-conn="${p}" ${!socket.connected || pending ? 'disabled' : ''}>连接</button>`) +
          `<button type="button" class="link-btn" data-pro-ro="${p}" title="切换只读锁">${item.read_only ? '解锁' : '只读'}</button>` +
        `</div></td></tr>`;
    }).join('');
  }

  if (lastTopology && $('pro-view-map')) {
    renderProMap($('pro-view-map'), lastTopology);
  }
}

export async function refreshProView() {
  renderProDevices();
  if (editing || saving) return;
  const id = ++configRequest;
  try {
    const res = await api('/api/pro/config');
    if (configRequest === id && !editing && !saving) fillForms(res.pro);
  } catch (err) {
    if ($('pro-view-form-status')) $('pro-view-form-status').textContent = err.message;
  }
}

export function initPro() {
  $('pro-reset-search').addEventListener('click', () => {
    $('pro-dev-search').value = '';
    renderProDevices();
    $('pro-dev-search').focus();
  });
  const dialog = $('pro-dialog');
  const dlgStatus = $('pro-status');
  const viewFormStatus = $('pro-view-form-status');
  const viewTransferStatus = $('pro-view-transfer-status');
  const form = $('pro-view-form');
  const discard = document.createElement('button');
  discard.type = 'button';
  discard.className = 'link-btn';
  discard.textContent = '放弃修改';
  discard.hidden = true;
  viewFormStatus.after(discard);
  form.addEventListener('input', () => {
    editing = true;
    discard.hidden = false;
    viewFormStatus.textContent = '尚未保存';
  });
  discard.addEventListener('click', () => {
    editing = false;
    discard.hidden = true;
    viewFormStatus.textContent = '';
    form.reset();
    if (lastConfig) fillForms(lastConfig);
    refreshProView();
  });

  function bindAction(id, fn, statusTarget = null) {
    const el = $(id);
    if (!el) return;
    el.addEventListener('click', async () => {
      if (editing && id !== 'pro-view-disconnect') {
        notify('平台配置尚未保存，请先保存或放弃修改。', 'info');
        return;
      }
      el.disabled = true;
      try {
        await fn();
      } catch (error) {
        if (statusTarget) statusTarget.textContent = error.message;
        if (dialog?.open && dlgStatus) dlgStatus.textContent = error.message;
        else notify(error.message, 'error');
      } finally {
        el.disabled = false;
      }
    });
  }

  async function loadProTopology({ popModal = false, silent = false } = {}) {
    const id = ++topologyRequest;
    const topology = await api('/api/topology?source=pro');
    if (id !== topologyRequest) return;
    lastTopology = topology;
    const linksCount = Array.isArray(topology.links) ? topology.links.length : 0;
    const devCount = Array.isArray(topology.devices) ? topology.devices.length : 0;
    if ($('pro-kpi-links')) $('pro-kpi-links').textContent = String(linksCount);
    if (topology.sandbox_id != null) {
      activeSandboxLabel = `#${topology.sandbox_id}`;
      updateHeaderStatus(lastConfig);
    }
    if ($('pro-map-meta')) {
      $('pro-map-meta').textContent = topology.sandbox_id == null
        ? '当前暂无活动沙箱'
        : `沙箱 #${topology.sandbox_id} · ${devCount} 设备 · ${linksCount} 链路（点击节点可进终端）`;
    }
    if ($('pro-view-map')) renderProMap($('pro-view-map'), topology);
    if (popModal) {
      $('pro-map-title').textContent = 'Pro 沙箱拓扑' + (topology.sandbox_id == null ? '' : ' · #' + topology.sandbox_id);
      renderProMap($('pro-map'), topology);
      $('pro-map-dialog').showModal();
    } else if (!silent) {
      notify(`已同步 Pro 沙箱拓扑：${devCount} 台设备、${linksCount} 条链路`, 'success');
    }
  }

  async function refreshSandbox() {
    const items = await api('/api/devices/scan?source=pro');
    if (items.length && items[0].sandbox_id != null) {
      activeSandboxLabel = `#${items[0].sandbox_id}`;
      updateHeaderStatus(lastConfig);
    }
    notify('Pro 沙箱刷新完成，共 ' + items.length + ' 台设备', 'success');
    if (state.currentView === 'pro-view') {
      loadProTopology({ popModal: false, silent: true }).catch(() => {});
    }
  }

  async function testConnection(targetStatus) {
    const info = await api('/api/pro/test', { method: 'POST' });
    activeSandboxLabel = info.sandbox_id == null ? '' : (info.name ? `#${info.sandbox_id} ${info.name}` : `#${info.sandbox_id}`);
    updateHeaderStatus(lastConfig);
    const msg = info.sandbox_id == null
      ? '平台连接成功，当前没有活动沙箱'
      : '连接成功，当前沙箱 ' + (info.name || `#${info.sandbox_id}`);
    if (targetStatus) targetStatus.textContent = msg;
    notify(msg, 'success');
  }

  async function connectAll(targetStatus) {
    await refreshSandbox();
    const result = await api('/api/devices/connect_all?source=pro', { method: 'POST' });
    const ok = result.results.filter(r => r.success).length;
    const msg = `Pro 沙箱设备连接完成：成功 ${ok} / ${result.results.length}`;
    if (targetStatus) targetStatus.textContent = msg;
    notify(msg, ok === result.results.length && ok > 0 ? 'success' : 'info');
  }

  async function disconnectAll(targetStatus) {
    if (!confirm('断开当前工作台的所有 eNSP Pro 设备连接？')) return;
    await api('/api/devices/disconnect_all?source=pro', { method: 'POST' });
    const msg = '已断开全部 eNSP Pro 设备连接';
    if (targetStatus) targetStatus.textContent = msg;
    notify(msg, 'info');
  }

  async function exportZip(targetStatus) {
    const resp = await fetch('/api/pro/sandbox/export', { headers: { 'X-ENSP-Token': token } });
    if (!resp.ok) throw new Error((await resp.json()).error || '导出失败');
    const a = document.createElement('a');
    const cd = resp.headers.get('Content-Disposition') || '';
    const utf = cd.match(/filename\*=UTF-8''([^;]+)/i);
    const fname = utf ? decodeURIComponent(utf[1]) : (cd.match(/filename="?([^";]+)/i)?.[1] || 'sandbox.zip');
    a.download = fname;
    a.href = URL.createObjectURL(await resp.blob());
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    if (targetStatus) targetStatus.textContent = `已开始下载 ${fname}`;
    notify(`已导出沙箱 ${fname}`, 'success');
  }

  async function importZipFile(file, btnEl, targetStatus) {
    if (!file || !confirm('从 ' + file.name + ' 新建 Pro 沙箱？')) return;
    const body = new FormData();
    body.append('file', file);
    if (btnEl) btnEl.disabled = true;
    try {
      const res = await api('/api/pro/sandbox/import', { method: 'POST', body });
      if (targetStatus) targetStatus.textContent = res.message;
      notify(res.message, 'success');
    } catch (error) {
      if (targetStatus) targetStatus.textContent = error.message;
      notify(error.message, 'error');
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  async function submitConfig({ urlEl, sandboxEl, heartbeatEl, passwordEl, cookieEl, clearCookieEl, tlsEl, statusEl }) {
    if (saving) return;
    const url = urlEl.value.trim().replace(/\/+$/, '');
    if (savedUrl && url !== savedUrl && !confirm('更换平台将断开 Pro 连接，并清除旧平台凭据。继续？')) return;
    const data = {
      base_url: url,
      sandbox_id: sandboxEl.value === '' ? null : sandboxEl.valueAsNumber,
      verify_tls: tlsEl.checked,
    };
    if (heartbeatEl && heartbeatEl.value !== '') {
      data.heartbeat_seconds = heartbeatEl.valueAsNumber;
    }
    if (passwordEl.value) data.console_password = passwordEl.value;
    if (cookieEl.value || clearCookieEl.checked) {
      data.session_cookie = clearCookieEl.checked ? '' : cookieEl.value;
    }
    saving = true;
    ++configRequest;
    const inputs = [...urlEl.form.elements].filter(el => !el.disabled);
    inputs.forEach(el => el.disabled = true);
    try {
      const result = await api('/api/pro/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      });
      editing = false;
      discard.hidden = true;
      activeSandboxLabel = '';
      ++topologyRequest;
      lastTopology = null;
      $('pro-view-map').replaceChildren();
      $('pro-map-meta').textContent = '平台设置已更新，请刷新拓扑';
      $('pro-kpi-links').textContent = '—';
      fillForms(result.pro);
      if (statusEl) statusEl.textContent = '配置已安全保存';
      notify('eNSP Pro 平台配置已保存', 'success');
    } catch (error) {
      if (statusEl) statusEl.textContent = error.message;
      notify(error.message, 'error');
    } finally {
      inputs.forEach(el => el.disabled = false);
      saving = false;
    }
  }

  function openDedicatedWorkspace() {
    if ($('batch-menu')) $('batch-menu').open = false;
    bus.emit('view:show', 'pro-view');
  }

  // Sidebar & inventory shortcuts route directly to dedicated eNSP Pro workspace
  $('open-pro')?.addEventListener('click', openDedicatedWorkspace);
  $('inv-pro-settings')?.addEventListener('click', openDedicatedWorkspace);
  bindAction('refresh-pro', refreshSandbox);
  bindAction('inv-pro-refresh', refreshSandbox);

  // Dedicated workspace top toolbar & form bindings
  bindAction('pro-view-connect', () => connectAll(viewFormStatus), viewFormStatus);
  bindAction('pro-view-refresh', refreshSandbox, viewFormStatus);
  bindAction('pro-empty-refresh', refreshSandbox, viewFormStatus);
  bindAction('pro-view-test', () => testConnection(viewFormStatus), viewFormStatus);
  bindAction('pro-view-disconnect', () => disconnectAll(viewFormStatus), viewFormStatus);
  bindAction('pro-view-load-map', () => loadProTopology({ popModal: false }), viewFormStatus);
  bindAction('pro-view-pop-map', () => loadProTopology({ popModal: true }), viewFormStatus);
  bindAction('pro-view-export', () => exportZip(viewTransferStatus), viewTransferStatus);
  $('pro-view-import')?.addEventListener('click', () => $('pro-view-file')?.click());
  $('pro-view-file')?.addEventListener('change', async event => {
    const file = event.target.files[0];
    event.target.value = '';
    if (editing) { notify('请先保存或放弃平台修改。', 'info'); return; }
    await importZipFile(file, $('pro-view-import'), viewTransferStatus);
  });

  $('pro-view-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    await submitConfig({
      urlEl: $('pro-view-url'),
      sandboxEl: $('pro-view-sandbox'),
      heartbeatEl: $('pro-view-heartbeat'),
      passwordEl: $('pro-view-password'),
      cookieEl: $('pro-view-cookie'),
      clearCookieEl: $('pro-view-clear-cookie'),
      tlsEl: $('pro-view-tls'),
      statusEl: viewFormStatus,
    });
  });

  $('pro-dev-search')?.addEventListener('input', renderProDevices);

  $('pro-view-open-all')?.addEventListener('click', () => {
    const onlinePaths = [...state.inventory.values()].filter(d => isProDevice(d) && d.connected).map(d => d.path);
    if (!onlinePaths.length) return;
    showScannedTerminals(onlinePaths);
    bus.emit('view:show', 'console-view');
  });

  // Pro device table row actions
  $('pro-dev-tbody')?.addEventListener('click', async event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.dataset.proTerm) {
      bus.emit('device:select', btn.dataset.proTerm);
    } else if (btn.dataset.proConn) {
      bus.emit('device:connect', btn.dataset.proConn);
    } else if (btn.dataset.proDisc) {
      socket.emit('disconnect_device', { path: btn.dataset.proDisc });
    } else if (btn.dataset.proSnap) {
      bus.emit('snapshot:captureOne', { path: btn.dataset.proSnap });
    } else if (btn.dataset.proRo) {
      const path = btn.dataset.proRo;
      const item = state.inventory.get(path);
      if (!item) return;
      try {
        await api('/api/devices/meta', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path, read_only: !item.read_only }),
        });
        notify(`${item.name} 已${!item.read_only ? '开启' : '解除'}只读锁`, 'info');
      } catch (err) {
        notify(err.message, 'error');
      }
    }
  });

  // Click any node inside Pro sandbox topology (embedded or modal) -> jump to terminal
  function handleProMapClick(event) {
    const nodeG = event.target.closest('[data-pro-node-path]');
    if (!nodeG) return;
    const path = nodeG.dataset.proNodePath;
    if (!path) return;
    if ($('pro-map-dialog')?.open) $('pro-map-dialog').close();
    if (state.inventory.has(path)) {
      bus.emit('device:select', path);
      if (!state.inventory.get(path)?.connected) bus.emit('device:connect', path);
    } else {
      notify('节点尚未加入设备列表，请先点击「刷新沙箱」', 'info');
    }
  }
  $('pro-view-map')?.addEventListener('click', handleProMapClick);
  $('pro-map')?.addEventListener('click', handleProMapClick);

  // Keep legacy dialog & topology view Pro map shortcut working cleanly
  if (dialog) {
    dialog.addEventListener('close', () => {
      if ($('pro-cookie')) $('pro-cookie').value = '';
      if ($('pro-password')) $('pro-password').value = '';
    });
    $('pro-close')?.addEventListener('click', () => dialog.close());
    $('pro-form')?.addEventListener('submit', async event => {
      event.preventDefault();
      await submitConfig({
        urlEl: $('pro-url'),
        sandboxEl: $('pro-sandbox'),
        heartbeatEl: null,
        passwordEl: $('pro-password'),
        cookieEl: $('pro-cookie'),
        clearCookieEl: $('pro-clear-cookie'),
        tlsEl: $('pro-tls'),
        statusEl: dlgStatus,
      });
    });
    bindAction('pro-test', () => testConnection(dlgStatus), dlgStatus);
    bindAction('pro-connect', () => connectAll(dlgStatus), dlgStatus);
    bindAction('pro-disconnect', () => disconnectAll(dlgStatus), dlgStatus);
    bindAction('pro-export', () => exportZip(dlgStatus), dlgStatus);
    $('pro-import')?.addEventListener('click', () => $('pro-file')?.click());
    $('pro-file')?.addEventListener('change', async event => {
      const file = event.target.files[0];
      event.target.value = '';
      await importZipFile(file, $('pro-import'), dlgStatus);
    });
  }
  bindAction('topo-pro', () => loadProTopology({ popModal: true }));

  bus.on('pro:devicesUpdated', renderProDevices);
}
