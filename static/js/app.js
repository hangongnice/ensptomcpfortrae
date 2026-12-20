/* Main Entrypoint: Shell navigation, multi-simulator scanning, topology import, MCP modal, and V2 Socket.IO sync. */
import {
  $, APP_NAME, ACCESS_KEY, DEVICE_KEY, LAYOUT_KEY, SIDEBAR_KEY,
  state, activeDevice, socket, bus, topologyPorts, api, log, notify, setDevice,
  syncThemeLabel, toggleTheme, loadTermPrefs, promptSshTrust, requestDangerousConfirm,
} from './core.js';
import {
  initTerminals, renderPanes, renderSessionTabs, restoreLayout, updateTerminal, appendToTerminal,
  fullRenderTerminal, panelFor, showScannedTerminals, writeRawTerminalOutput, retryPendingDangerous,
  fitAllXterms, clearTerminal, closeTab, disposeXterm, forgetCommand, clearPendingCommands,
} from './terminals.js';
import { initConsoleScan } from './console-scan.js';
import { initFinder } from './finder.js';
import { initPro, refreshProView } from './pro.js';
import { initBatch } from './batch.js';
import { initInventory, renderDevices, renderDeviceActions } from './inventory.js';
import { initTopology, renderTopology, acceptTopology, flushTopology } from './topology.js';
import { initSnapshots, refreshSnapshots } from './snapshots.js';
import { initRecords, renderRuns } from './records.js';
import {
  initDatacenter, renderGlobalReadOnly, renderApprovalMode, refreshAtlas, renderAtlas, refreshChangePlans, renderChangePlans,
} from './datacenter.js';

/* ---- Navigation & Shell Chrome ---- */
const narrow = matchMedia('(max-width: 900px)');

function setMobileNav(open) {
  const trigger = $('open-mobile-sidebar');
  $('app-shell').classList.toggle('mobile-nav-open', open);
  $('mobile-backdrop').hidden = !open;
  $('sidebar').inert = narrow.matches && !open;
  document.querySelector('.main-stage').inert = open;
  trigger.setAttribute('aria-expanded', String(open));
  if (open) $('close-mobile-sidebar').focus();
  else if (narrow.matches) trigger.focus();
}

function closeOpenPopovers(except = null) {
  for (const d of document.querySelectorAll('details.popover-menu[open], details.terminal-menu[open]')) {
    if (d !== except) d.open = false;
  }
}

function showView(viewId, context = null) {
  if (viewId !== 'console-view' && state.maximizedPane !== -1) {
    state.maximizedPane = -1;
    renderPanes();
  }
  state.currentView = viewId;
  closeOpenPopovers();
  $('workspace-body').classList.toggle('is-console', viewId === 'console-view');
  $('workspace-body').classList.toggle('is-topo', viewId === 'topology-view');
  for (const btn of document.querySelectorAll('.side-nav [data-view]')) {
    const active = btn.dataset.view === viewId;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active);
    $(btn.dataset.view).hidden = !active;
  }
  const title = document.querySelector('.side-nav .active .nav-label').textContent;
  $('view-title').textContent = title;
  document.title = APP_NAME + ' · ' + title;
  $('workspace-body').scrollTop = 0;
  if (!$('mobile-backdrop').hidden) setMobileNav(false);
  if (viewId === 'console-view') {
    fitAllXterms();
    if (state.topoSplitOn) bus.emit('topology:renderSplit', false);
  }
  if (viewId === 'pro-view') refreshProView();
  if (viewId === 'topology-view') renderTopology(true);
  if (viewId === 'atlas-view') refreshAtlas();
  if (viewId === 'plans-view') refreshChangePlans();
  if (viewId === 'snapshots-view') refreshSnapshots(context);
}

function initShell() {
  // A running Flask service may still serve the previous cached shell.
  const brand = document.querySelector('.brand-lockup');
  if (brand.textContent.trim() !== APP_NAME) {
    const logo = brand.querySelector('img');
    logo.src = '/static/netbench.svg?v=3';
    document.querySelector('link[rel="icon"]').href = logo.src;
    brand.replaceChildren(logo, APP_NAME);
  }
  document.title = APP_NAME + ' · ' + $('view-title').textContent;
  syncThemeLabel();
  loadTermPrefs();

  // Sidebar collapse persistence
  try {
    if (localStorage.getItem(SIDEBAR_KEY) === '1') {
      $('app-shell').classList.add('sidebar-collapsed');
      $('toggle-sidebar').setAttribute('aria-expanded', 'false');
    }
  } catch {}
  $('toggle-sidebar').addEventListener('click', () => {
    const collapsed = $('app-shell').classList.toggle('sidebar-collapsed');
    $('toggle-sidebar').setAttribute('aria-expanded', String(!collapsed));
    try { localStorage.setItem(SIDEBAR_KEY, collapsed ? '1' : '0'); } catch {}
    setTimeout(fitAllXterms, 260);
  });

  // Restore the full mobile navigation even if the desktop sidebar was collapsed.
  $('sidebar').inert = narrow.matches;
  narrow.addEventListener('change', () => setMobileNav(false));
  $('open-mobile-sidebar').addEventListener('click', () => setMobileNav(true));
  for (const id of ['mobile-backdrop', 'close-mobile-sidebar']) {
    $(id).addEventListener('click', () => setMobileNav(false));
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return;
    const menu = document.querySelector('details.popover-menu[open], details.terminal-menu[open]');
    if (menu) {
      menu.open = false;
      menu.querySelector('summary').focus();
      event.preventDefault();
    } else if (!$('mobile-backdrop').hidden) {
      setMobileNav(false);
    }
  });
  initFinder();

  // Nav buttons
  for (const btn of document.querySelectorAll('.side-nav [data-view]')) {
    btn.addEventListener('click', () => showView(btn.dataset.view));
  }

  // Theme switcher
  $('theme-toggle').addEventListener('click', toggleTheme);

  // Dismiss open popovers when clicking outside
  document.addEventListener('click', event => {
    const inside = event.target.closest('details.popover-menu, details.terminal-menu');
    closeOpenPopovers(event.target.closest('.popover-sheet button') ? null : inside);
  });

  // Access token reset
  $('reset-access').addEventListener('click', () => {
    sessionStorage.removeItem(ACCESS_KEY);
    sessionStorage.removeItem(DEVICE_KEY);
    sessionStorage.removeItem(LAYOUT_KEY);
    location.reload();
  });

  bus.on('view:show', showView);
  bus.on('snapshots:device', path => showView('snapshots-view', { path }));
  bus.on('snapshots:compare', context => showView('snapshots-view', context));
  bus.on('deviceActions:render', renderDeviceActions);
}

/* ---- Scanning & Topology Upload ---- */
function updateScanControls() {
  const busy = Boolean(state.scanMode) || state.importingTopology;
  for (const btn of document.querySelectorAll('[data-start-scan]')) btn.disabled = busy;
  for (const id of ['open-scan', 'topbar-scan', 'inv-scan-btn', 'topo-scan-btn', 'scan-range', 'import', 'topo-import-btn', 'empty-topo-import']) {
    const el = $(id);
    if (el) el.disabled = busy;
  }
}

function beginScan(mode) {
  state.scanMode = mode;
  $('device-search').value = '';
  state.emptyScan = false;
  renderDevices();
  updateScanControls();
  const progress = $('scan-progress');
  progress.hidden = false;
  progress.removeAttribute('value');
}

function finishScan() {
  state.scanMode = null;
  updateScanControls();
  $('scan-progress').hidden = true;
}

function showRangeScan() {
  $('scan-error').hidden = true;
  $('scan-dialog').showModal();
}

async function scanTopology() {
  if (!socket.connected) { notify('服务未连接', 'error'); return; }
  const startedWith = JSON.stringify([state.topology.filename, topologyPorts()]);
  beginScan('topology');
  try {
    const result = await api('/api/topology/scan', { method: 'POST' });
    await syncInventory();
    if (!socket.connected || JSON.stringify([state.topology.filename, topologyPorts()]) !== startedWith) return;
    const paths = result.ready.filter(p => state.inventory.get(p)?.connected);
    if (!paths.length) {
      notify(result.found_count ? '已发现端口，未能进入任何设备控制台' : '拓扑中没有发现运行中的控制台', 'error');
      return;
    }
    showScannedTerminals(paths);
    notify(`已连接拓扑设备 ${paths.length}/${result.port_count}`, 'success');
  } catch (err) {
    notify(err.message, 'error');
  } finally {
    finishScan();
  }
}

function triggerSmartScan() {
  if (topologyPorts().length) scanTopology();
  else showRangeScan();
}

function initScanAndImport() {
  initConsoleScan();
  $('open-scan').addEventListener('click', triggerSmartScan);
  $('terminals').addEventListener('click', event => {
    if (event.target.closest('[data-start-scan]')) $('inv-scan-btn').click();
    if (event.target.closest('[data-start-add]')) $('console-add-btn').click();
    if (event.target.closest('[data-start-pro]')) showView('pro-view');
  });
  $('topbar-scan').addEventListener('click', triggerSmartScan);
  $('inv-scan-btn').addEventListener('click', showRangeScan);
  $('topo-scan-btn').addEventListener('click', () => {
    if (topologyPorts().length) scanTopology();
    else showRangeScan();
  });
  $('scan-range').addEventListener('click', () => {
    $('batch-menu').open = false;
    showRangeScan();
  });
  $('cancel-scan').addEventListener('click', () => $('scan-dialog').close());

  // Multi-simulator scan presets
  $('scan-presets').addEventListener('click', event => {
    const chip = event.target.closest('button[data-preset-host]');
    if (!chip) return;
    $('scan-host').value = chip.dataset.presetHost;
    $('start-port').value = chip.dataset.presetStart;
    $('end-port').value = chip.dataset.presetEnd;
    $('scan-vendor').value = chip.dataset.presetVendor;
  });

  $('scan-form').addEventListener('submit', event => {
    event.preventDefault();
    if (state.scanMode || state.importingTopology) return;
    const host = $('scan-host').value.trim() || '127.0.0.1';
    const vendor = $('scan-vendor').value || 'vrp';
    const start = Number($('start-port').value);
    const end = Number($('end-port').value);
    if (!socket.connected || start > end || end - start + 1 > 1000) {
      $('scan-error').textContent = socket.connected ? '结束端口须大于等于起始端口，最多扫描 1000 个端口。' : '服务未连接';
      $('scan-error').hidden = false;
      return;
    }
    $('scan-dialog').close();
    beginScan('range');
    socket.emit('scan', { host, vendor, start, end });
  });

  $('connect-all').addEventListener('click', () => {
    if (socket.connected) socket.emit('connect_all');
    $('batch-menu').open = false;
  });
  $('disconnect-all').addEventListener('click', () => {
    if (socket.connected && confirm('确认断开所有非 Pro 设备？')) socket.emit('disconnect_all');
    $('batch-menu').open = false;
  });

  // Topology upload
  const openFile = () => $('topology-file').click();
  $('import').addEventListener('click', openFile);
  $('topo-import-btn').addEventListener('click', openFile);
  $('empty-topo-import').addEventListener('click', openFile);
  $('topology-file').addEventListener('change', async event => {
    const file = event.target.files[0];
    if (!file) return;
    if (!await flushTopology()) { event.target.value = ''; return; }
    if (state.topology.devices?.length && !confirm('导入文件会替换当前拓扑，确认继续？')) {
      event.target.value = '';
      return;
    }
    $('file-error').hidden = true;
    state.importingTopology = true;
    updateScanControls();
    const form = new FormData();
    form.append('file', file);
    try {
      const result = await api('/api/topology/file', { method: 'POST', body: form });
      acceptTopology(result.topology);
      showView('topology-view');
      renderTopology(true);
      notify(result.auto_named ? `已导入拓扑并自动命名 ${result.auto_named} 台设备` : '已导入拓扑文件', 'success');
    } catch (err) {
      if (state.currentView !== 'topology-view') notify(err.message, 'error');
      else {
        $('file-error').textContent = err.message;
        $('file-error').hidden = false;
      }
    } finally {
      event.target.value = '';
      state.importingTopology = false;
      updateScanControls();
    }
  });
}

/* ---- MCP Dialog ---- */
function initMcpDialog() {
  const dlg = $('mcp-dialog');
  $('mcp-client-config').value = JSON.stringify(JSON.parse($('mcp-config-data').textContent), null, 2);
  const openMcp = () => {
    const target = state.inventory.get(activeDevice());
    $('mcp-device-id').value = target?.path || '';
    $('mcp-target').textContent = target ? `当前终端设备 ID · ${target.name}` : '当前终端设备 ID';
    $('mcp-copy-device-btn').disabled = !target;
    $('mcp-copy-status').textContent = '';
    dlg.showModal();
  };
  $('open-mcp')?.addEventListener('click', openMcp);
  $('topbar-mcp')?.addEventListener('click', openMcp);
  dlg.addEventListener('click', async event => {
    const btn = event.target.closest('button[data-copy-target]');
    if (!btn) return;
    const target = $(btn.dataset.copyTarget);
    if (!target) return;
    try {
      await navigator.clipboard.writeText(target.value);
      $('mcp-copy-status').textContent = '已复制到剪贴板';
    } catch {
      target.focus();
      target.select();
      $('mcp-copy-status').textContent = '无法直接访问剪贴板，文本已选中，请按 Ctrl+C 复制。';
    }
  });
}

/* ---- Inventory & Socket.IO Sync ---- */
async function syncInventory() {
  const revision = state.inventoryRevision;
  const items = await api('/api/inventory');
  if (!socket.connected) return;
  if (revision !== state.inventoryRevision) return syncInventory();
  state.inventory.clear();
  items.forEach(setDevice);
  if (!state.restoredLayout) restoreLayout(items);
  for (const [index, path] of state.panePaths.entries()) {
    if (path && !state.inventory.has(path)) state.panePaths[index] = null;
  }
  renderPanes();
  for (const item of items) {
    if (item.connected && !state.terminalData[item.path]?.length) {
      socket.emit('get_terminal_history', { path: item.path });
    }
  }
  bus.emit('devices:render');
  bus.emit('topology:render', false);
  bus.emit('runs:render');
}

function initSocketEvents() {
  socket.on('connect', () => {
    $('connection-status').textContent = '服务已连接';
    $('service-dot').className = 'sum-dot on';
    $('reset-access').hidden = true;
    syncInventory().catch(err => notify(err.message, 'error'));
    const previousTopology = state.topology;
    api('/api/topology').then(data => {
      if (state.topology === previousTopology) acceptTopology(data, false);
    }).catch(err => log(err.message));
    api('/api/topology/telemetry').then(data => { state.telemetry = data.devices || {}; renderTopology(false); }).catch(() => {});
    api('/api/safety').then(data => { state.safetyPolicy = data.policy; renderGlobalReadOnly(); renderApprovalMode(); }).catch(() => {});
    refreshAtlas();
    refreshChangePlans();
    api('/api/commands/custom').then(list => { state.customCommands = Array.isArray(list) ? list : []; bus.emit('customCommands:render'); }).catch(() => {});
    refreshSnapshots();
    api('/api/executions').then(snapshot => {
      const live = new Set(state.runs.map(r => r.id));
      state.runs = [...state.runs, ...snapshot.filter(r => !live.has(r.id))].slice(0, 100);
      state.selectedRun ||= state.runs[0]?.id;
      renderRuns();
    }).catch(err => log(err.message));
  });

  socket.on('connect_error', () => {
    $('connection-status').textContent = '令牌无效或未连接';
    $('service-dot').className = 'sum-dot err';
    $('reset-access').hidden = false;
  });

  socket.on('disconnect', () => {
    $('connection-status').textContent = '服务已断开';
    $('service-dot').className = 'sum-dot err';
    state.connecting.clear();
    clearPendingCommands();
    if (state.scanMode === 'range') finishScan();
    for (const p of Object.keys(state.pendingCommands)) delete state.pendingCommands[p];
    for (const p of state.inventory.keys()) updateTerminal(p);
    bus.emit('devices:render');
  });

  socket.on('inventory_registered', item => {
    state.inventoryRevision++;
    setDevice(item);
    renderPanes();
    bus.emit('devices:render');
  });

  socket.on('inventory_updated', item => {
    state.inventoryRevision++;
    setDevice(item);
    renderPanes();
    bus.emit('devices:render');
  });

  socket.on('inventory_removed', ({ path }) => {
    state.inventoryRevision++;
    state.inventory.delete(path);
    state.connecting.delete(path);
    delete state.pendingCommands[path];
    state.openTabs = state.openTabs.filter(p => p !== path);
    for (let i = 0; i < state.panePaths.length; i++) {
      if (state.panePaths[i] === path) state.panePaths[i] = null;
    }
    disposeXterm(path);
    renderPanes();
    bus.emit('devices:render');
  });

  socket.on('device_connected', ({ banner, ...data }) => {
    state.inventoryRevision++;
    state.connecting.delete(data.path);
    setDevice({ ...data, connected: true });
    if (!state.openTabs.includes(data.path)) state.openTabs.push(data.path);
    if (state.scanMode !== 'topology' && !state.panePaths.some(Boolean)) {
      state.panePaths[state.activePane] = data.path;
    }
    if (!state.panePaths.includes(data.path) && state.scanMode !== 'topology' &&
        (data.transport === 'pro' || state.panePaths.some(path => path?.startsWith('pro:')))) {
      const free = state.panePaths.indexOf(null);
      if (free >= 0) state.panePaths[free] = data.path;
    }
    if (banner) appendToTerminal(data.path, 'output', banner);
    renderPanes();
    bus.emit('devices:render');
    bus.emit('topology:render', false);
  });

  socket.on('terminal_history', ({ path, entries }) => {
    if (!state.terminalData[path]?.length && entries?.length) {
      state.terminalData[path] = entries;
      fullRenderTerminal(path);
      // Mirror restored history into mounted xterm if any
      for (const e of entries) {
        if (e?.text) writeRawTerminalOutput(path, String(e.text).replace(/\r?\n/g, '\r\n'), false);
      }
    }
  });

  socket.on('terminal_raw_output', data => {
    if (data?.path && data?.data) {
      writeRawTerminalOutput(data.path, data.data, Boolean(data.passive));
    }
  });

  socket.on('ai_activity', data => {
    if (!data?.path) return;
    state.aiActivity[data.path] = data.active
      ? { active: true, source: data.source || 'AI', title: data.title || '' }
      : { active: false };
    updateTerminal(data.path);
    renderSessionTabs();
    bus.emit('topology:render', false);
  });

  socket.on('device_output', data => {
    forgetCommand(data.request_id);
    if (data.output) appendToTerminal(data.path, 'output', data.output);
    if (data.request_id && data.request_id === state.pendingCommands[data.path]) {
      delete state.pendingCommands[data.path];
      updateTerminal(data.path);
    }
  });

  socket.on('device_error', async data => {
    if (data.code !== 'DANGEROUS_CONFIRM_REQUIRED') forgetCommand(data.request_id);
    const path = data.path;
    if (path) {
      state.connecting.delete(path);
      if (data.code === 'OUTCOME_UNKNOWN' && state.inventory.has(path)) {
        state.inventoryRevision++;
        if (!data.connection_retained) state.inventory.get(path).connected = false;
        if (data.output) appendToTerminal(path, 'output', data.output);
        if (!data.connection_retained) appendToTerminal(path, 'error', data.error);
      }
      if (data.code === 'OUTCOME_UNKNOWN' || (data.request_id && data.request_id === state.pendingCommands[path])) {
        delete state.pendingCommands[path];
      }
      updateTerminal(path);
      bus.emit('devices:render');

      // TOFU SSH Host Key Confirmation Modal
      if (data.code === 'HOST_KEY_UNTRUSTED' && data.host_key) {
        promptSshTrust(path, data.host_key);
        return;
      }
      // Hardware Dangerous Command Risk Confirmation Modal
      if (data.code === 'DANGEROUS_CONFIRM_REQUIRED' && data.request_id) {
        const ok = await requestDangerousConfirm(data);
        retryPendingDangerous(data.request_id, ok);
        return;
      }
    } else if (state.scanMode === 'range') {
      finishScan();
    }
    notify(data.error, 'error');
  });

  socket.on('device_disconnected', ({ path, reason }) => {
    state.inventoryRevision++;
    state.connecting.delete(path);
    if (state.inventory.has(path)) Object.assign(state.inventory.get(path), { connected: false, serial_pause: null });
    delete state.pendingCommands[path];
    if (reason === 'peer_closed') {
      notify(`检测到设备「${state.deviceNames[path] || path}」连接已断开`, 'error');
    }
    updateTerminal(path);
    bus.emit('devices:render');
    bus.emit('topology:render', false);
  });

  socket.on('device_renamed', data => {
    if (state.inventory.has(data.path)) setDevice(data);
    renderPanes();
    bus.emit('devices:render');
    renderRuns();
  });

  socket.on('custom_commands_updated', list => {
    state.customCommands = Array.isArray(list) ? list : [];
    bus.emit('customCommands:render');
  });

  socket.on('snapshot_created', meta => {
    if (!state.snapshots.some(s => s.id === meta.id)) {
      state.snapshots.unshift(meta);
      bus.emit('snapshots:render');
    }
  });

  socket.on('snapshot_deleted', ({ id }) => {
    state.snapshots = state.snapshots.filter(s => s.id !== id);
    bus.emit('snapshots:render');
  });

  socket.on('topology_updated', data => acceptTopology(data));

  socket.on('telemetry_updated', data => {
    if (data?.devices) {
      state.telemetry = data.devices;
      renderTopology(false);
    }
  });

  socket.on('safety_updated', pol => {
    state.safetyPolicy = pol;
    renderGlobalReadOnly();
    renderApprovalMode();
  });

  socket.on('atlas_updated', atlas => {
    state.atlas = atlas;
    renderAtlas();
  });

  socket.on('change_plan_created', plan => {
    state.changePlans = [plan, ...state.changePlans.filter(p => p.id !== plan.id)];
    renderChangePlans();
    if (plan.created_by === 'MCP') {
      const automatic = plan.approval_mode === 'full_auto';
      notify(automatic ? `AI 工单已自动批准并开始执行：${plan.title}` : `AI 已提交新变更工单待审阅：${plan.title}`, 'info');
    }
  });

  socket.on('change_plan_updated', plan => {
    const idx = state.changePlans.findIndex(p => p.id === plan.id);
    if (idx === -1) state.changePlans.unshift(plan);
    else state.changePlans[idx] = plan;
    renderChangePlans();
  });

  socket.on('change_plan_deleted', ({ id }) => {
    state.changePlans = state.changePlans.filter(p => p.id !== id);
    renderChangePlans();
  });

  socket.on('execution_result', run => {
    if (state.runs.some(row => row.id === run.id)) return;
    if (run.source === 'Web' && activeDevice() === run.path) state.selectedRun = run.id;
    state.runs.unshift(run);
    state.runs.length = Math.min(state.runs.length, 100);
    state.selectedRun = state.runs.some(row => row.id === state.selectedRun) ? state.selectedRun : state.runs[0]?.id;
    renderRuns();
  });

  socket.on('scan_progress', ({ done, total, mode = 'range' }) => {
    if (state.scanMode && state.scanMode !== mode) return;
    const progress = $('scan-progress');
    progress.hidden = false;
    progress.max = total;
    progress.value = done;
  });

  socket.on('pro_inventory_changed', (change = {}) => {
    if (change.reset) {
      for (const path of Object.keys(state.terminalData).filter(key => key.startsWith('pro:'))) {
        clearTerminal(path);
        closeTab(path);
      }
    }
    state.inventoryRevision++;
    syncInventory().catch(err => notify(err.message, 'error'));
  });

  socket.on('scan_result', items => {
    if (state.scanMode === 'range') {
      finishScan();
      notify(items.length ? `扫描完成，发现 ${items.length} 台设备` : '该范围内没有运行中的设备', items.length ? 'success' : 'info');
    } else $('scan-progress').hidden = true;
    state.scanned = items.length > 0;
    state.emptyScan = !items.length;
    bus.emit('devices:render');
    syncInventory().catch(err => notify(err.message, 'error'));
  });

  socket.on('batch_result', data => {
    if (data.action === 'connect_all' && Array.isArray(data.results)) {
      const ok = data.results.filter(row => row.success).length;
      notify(`批量连接完成：${ok}/${data.results.length}`, ok === data.results.length ? 'success' : 'info');
    }
  });
}

/* ---- Bootstrap ---- */
initShell();
initPro();
initTerminals();
initBatch();
initInventory();
initTopology();
initSnapshots();
initRecords();
initDatacenter();
initScanAndImport();
initMcpDialog();
initSocketEvents();
renderPanes();
