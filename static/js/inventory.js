/* Sidebar Quick Devices, Multi-Vendor Hardware/Simulator Inventory, Serial Enumeration, Credentials, Safety Guardrails & Simulator Importer. */
import {
  $, transports, vendors, vendorShort, envLabels, state, activeDevice, socket, bus, esc, endpoint,
  topologyPorts, envBadge, api, notify, setDevice,
} from './core.js';

import { flushTopology, acceptTopology } from './topology.js';

let editingSafetyRules = [];
let filteredOnline = [];

function matchingSidebarDevices() {
  const devices = [...state.inventory.values()];
  const query = $('device-search').value.trim().toLowerCase();
  if (!query) return devices;
  const terms = query.split(/\s+/);
  return devices.filter(item => {
    const fields = [item.name, item.path, endpoint(item), item.transport, transports[item.transport], vendors[item.vendor], envLabels[item.env]];
    const hay = fields.join(' ').toLowerCase();
    return terms.every(t => hay.includes(t));
  });
}

export function renderDeviceActions() {
  const topologyScan = topologyPorts().length > 0;
  const scanLabel = topologyScan ? '按拓扑连接' : '扫描设备';
  for (const id of ['open-scan', 'topbar-scan']) {
    const button = $(id);
    button.title = scanLabel;
    button.setAttribute('aria-label', scanLabel);
  }
  $('topbar-scan').querySelector('span').textContent = scanLabel;
  $('batch-menu').hidden = false;
  $('scan-range').hidden = !topologyScan;
  $('connect-all').hidden = !state.scanned;
}

export function renderDevices() {
  const all = [...state.inventory.values()];
  const onlineCount = all.filter(i => i.connected).length;
  $('save-all-btn').disabled = $('save-all-btn').hasAttribute('aria-busy') || !socket.connected || !all.some(item => item.connected && item.vendor !== 'generic');
  $('online-count').textContent = String(onlineCount);
  $('total-count').textContent = String(all.length);
  $('online-dot').classList.toggle('on', onlineCount > 0);

  const badgeConsole = $('badge-console');
  badgeConsole.textContent = String(onlineCount);
  badgeConsole.hidden = onlineCount === 0;
  const badgeInv = $('badge-inventory');
  badgeInv.textContent = String(all.length);
  badgeInv.hidden = all.length === 0;
  const badgePro = $('badge-pro');
  if (badgePro) {
    const proCount = all.filter(i => i.source === 'pro' || String(i.path || '').startsWith('pro:')).length;
    badgePro.textContent = String(proCount);
    badgePro.hidden = proCount === 0;
  }

  const list = $('devices');
  const scroll = list.scrollTop;
  const devices = matchingSidebarDevices();
  const searching = state.inventory.size > 0 && Boolean($('device-search').value.trim());
  $('device-search-area').hidden = !state.inventory.size;
  const feedback = searching
    ? (devices.length ? '' : '没有匹配的设备')
    : (!all.length ? (state.emptyScan ? '该范围内无运行中设备' : '暂无设备') : '');
  $('device-placeholder').hidden = !feedback || Boolean(state.scanMode);
  $('device-feedback').textContent = feedback;

  list.innerHTML = devices.map(item => {
    const pending = state.connecting.has(item.path);
    const p = esc(item.path);
    const hwMark = envLabels[item.env] && item.env !== 'simulator'
      ? `<small class="device-env" data-env="${esc(item.env)}">${esc(envLabels[item.env])}</small>` : '';
    const roMark = item.read_only ? '<small class="device-env">只读</small>' : '';
    return `<li><button type="button" class="device-entry" data-device="${p}" aria-pressed="${item.path === activeDevice()}">` +
      `<span class="device-name mono"><i class="device-dot" data-connected="${Boolean(item.connected)}" aria-hidden="true"></i>` +
      `<span class="device-label">${esc(item.name)}</span>${hwMark}${roMark}</span>` +
      `<span class="device-endpoint mono">${esc((vendorShort[item.vendor] || item.vendor) + ' · ' + endpoint(item, true))}</span></button>` +
      (item.connected ? '' : `<button type="button" class="device-connect" data-connect="${p}" ${!socket.connected || pending ? 'disabled' : ''}>${pending ? '连中' : '连接'}</button>`) +
      `</li>`;
  }).join('');
  list.scrollTop = scroll;
  renderDeviceActions();
  renderInventoryTable();
  bus.emit('pro:devicesUpdated');
}

export function renderInventoryTable() {
  const all = [...state.inventory.values()];
  $('kpi-total').textContent = String(all.length);
  $('kpi-online').textContent = String(all.filter(i => i.connected).length);
  $('kpi-ensp').textContent = String(all.filter(i => (i.env || 'simulator') === 'simulator').length);
  $('kpi-remote').textContent = String(all.filter(i => ['lab_hw', 'prod_hw', 'full_auto'].includes(i.env)).length);

  const q = $('inv-search').value.trim().toLowerCase();
  const statusF = $('inv-filter-status').value;
  const vendorF = $('inv-filter-vendor').value;
  const transF = $('inv-filter-transport').value;
  const envF = $('inv-filter-env').value;

  const rows = all.filter(item => {
    if (statusF === 'online' && !item.connected) return false;
    if (statusF === 'offline' && item.connected) return false;
    if (vendorF !== 'all' && item.vendor !== vendorF) return false;
    if (transF !== 'all' && item.transport !== transF) return false;
    if (envF !== 'all' && (item.env || 'simulator') !== envF) return false;
    if (q) {
      const hay = [item.name, item.path, endpoint(item), vendors[item.vendor], transports[item.transport], envLabels[item.env]].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filteredOnline = rows.filter(item => item.connected).map(item => item.path);
  $('inv-to-batch').textContent = `批量下发 (${filteredOnline.length})`;
  $('inv-to-batch').disabled = !filteredOnline.length || !socket.connected;
  $('inv-empty').hidden = rows.length > 0;
  if (!rows.length) {
    const filtering = Boolean(q) || [statusF, vendorF, transF, envF].some(value => value !== 'all');
    $('inv-empty-title').textContent = filtering ? '没有匹配的设备' : '暂无设备';
    $('inv-empty-tip').hidden = filtering;
    $('inv-reset').hidden = !filtering;
  }
  $('inv-tbody').innerHTML = rows.map(item => {
    const p = esc(item.path);
    const pending = state.connecting.has(item.path);
    const statusBadge = item.connected
      ? '<span class="tag tag-ok">在线</span>'
      : pending ? '<span class="tag tag-warn">连接中</span>' : '<span class="tag">离线</span>';
    return `<tr>` +
      `<td><strong class="mono">${esc(item.name)}</strong>${item.bastion?.host ? ' <span class="tag tag-accent" title="经由跳板机 ' + esc(item.bastion.host) + '">跳板</span>' : ''}</td>` +
      `<td class="mono">${esc(endpoint(item))}</td>` +
      `<td class="col-hide-sm">${esc(transports[item.transport] || item.transport)} · <span class="muted-note">${esc(vendors[item.vendor] || item.vendor)}</span></td>` +
      `<td class="col-hide-sm">${envBadge(item.env || 'simulator', item.read_only)}</td>` +
      `<td>${statusBadge}</td>` +
      `<td class="col-right"><div class="row-ops">` +
        (item.connected
          ? `<button type="button" class="link-btn" data-inv-term="${p}">终端</button>` +
            `<button type="button" class="link-btn" data-inv-snap="${p}">快照</button>` +
            `<button type="button" class="link-btn danger" data-inv-disc="${p}">断开</button>`
          : `<button type="button" class="link-btn" data-inv-conn="${p}" ${!socket.connected || pending ? 'disabled' : ''}>连接</button>`) +
        `<button type="button" class="link-btn" data-inv-ro="${p}" title="快速切换只读锁">${item.read_only ? '解锁' : '只读'}</button>` +
        (item.registered
          ? `<button type="button" class="link-btn" data-inv-edit="${p}">编辑</button>` +
            `<button type="button" class="link-btn danger" data-inv-del="${p}">删除</button>`
          : `<button type="button" class="link-btn" data-inv-rename="${p}">改名</button>`) +
      `</div></td></tr>`;
  }).join('');
}

/* ---- USB-Console Serial Port Enumeration ---- */
let localSerialPorts = null;
function showSerialPortHint() {
  const note = $('serial-port-note');
  const name = $('serial-port').value.trim().toUpperCase();
  const port = localSerialPorts?.find(p => p.device.toUpperCase() === name);
  const bluetoothOnly = localSerialPorts?.length && localSerialPorts.every(p => p.bluetooth);
  note.textContent = !localSerialPorts ? '' :
    port?.bluetooth ? '所选端口为蓝牙虚拟串口。使用 USB 线时，请选择对应的 USB 串口。' :
    name && !port ? '当前未检测到此串口。请检查接线和驱动，刷新后核对 COM 号。' :
    bluetoothOnly ? '当前仅检测到蓝牙串口。接入 USB 转串口线后请刷新。' : '';
  note.hidden = !note.textContent;
}

async function refreshSerialPorts(selectAfter = '') {
  const sel = $('serial-port-select');
  if (!sel) return;
  localSerialPorts = null;
  showSerialPortHint();
  sel.innerHTML = '<option value="">正在扫描本机串口…</option>';
  try {
    const res = await api('/api/serial/ports');
    const ports = res.ports || [];
    localSerialPorts = ports;
    showSerialPortHint();
    if (!ports.length) {
      sel.innerHTML = '<option value="">未检测到可用 USB-Console 串口（可手动输入 COM 口）</option>';
      return;
    }
    sel.innerHTML = '<option value="">选择检测到的本机串口…</option>' +
      ports.map(p => `<option value="${esc(p.device)}">${esc(p.device)} — ${esc(p.description)}</option>`).join('');
    if (selectAfter) sel.value = selectAfter;
  } catch (err) {
    sel.innerHTML = `<option value="">串口检测失败：${esc(err.message)}</option>`;
  }
}

/* ---- Unified Add / Edit Device Dialog ---- */
function updateTransportFields(locked = false) {
  const form = $('device-form');
  const transport = form.elements.transport.value;
  for (const [id, visible] of [
    ['network-fields', transport !== 'serial'],
    ['serial-fields', transport === 'serial'],
    ['ssh-fields', transport === 'ssh'],
  ]) {
    const group = $(id);
    group.hidden = !visible;
    for (const el of group.querySelectorAll('input, select')) el.disabled = !visible || locked;
  }
  if (transport === 'serial' && !locked) {
    $('serial-port-select').disabled = false;
    $('refresh-serial-ports').disabled = false;
  }
  for (const r of form.querySelectorAll('input[name="transport"]')) r.disabled = locked;
  if (!$('device-edit-path').value && transport !== 'serial') {
    $('port').value = transport === 'ssh' ? '22' : '23';
  }
}

export function openAddDeviceDialog() {
  const form = $('device-form');
  form.reset();
  $('device-edit-path').value = '';
  $('device-dialog-title').textContent = '添加设备';
  $('device-submit').textContent = '添加并连接';
  $('device-conn-lock-note').hidden = true;
  $('ssh-user-hint').hidden = true;
  $('username').required = true;
  $('legacy-ssh').checked = false;
  $('bastion-host').value = '';
  $('bastion-port').value = '22';
  $('bastion-user').value = '';
  $('bastion-legacy').checked = false;
  $('bastion-box').open = false;
  $('device-env').value = 'lab_hw';
  $('device-readonly').checked = false;
  $('device-error').hidden = true;
  updateTransportFields(false);
  $('device-dialog').showModal();
}

export function openSerialDeviceDialog(port) {
  openAddDeviceDialog();
  $('serial').checked = true;
  updateTransportFields(false);
  $('serial-port').value = port.serial_port;
  $('baud-rate').value = String(port.baud_rate || 9600);
  $('serial-encoding').value = port.serial_encoding || 'auto';
  $('vendor').value = Object.hasOwn(vendors, port.vendor) ? port.vendor : 'generic';
  $('device-name').value = port.hostname || 'Console-' + port.serial_port;
  $('device-readonly').checked = true;
  refreshSerialPorts(port.serial_port);
}

export async function openEditDeviceDialog(path) {
  try {
    const detail = await api('/api/inventory/' + encodeURIComponent(path));
    const form = $('device-form');
    form.reset();
    $('device-edit-path').value = path;
    $('device-dialog-title').textContent = '编辑设备';
    $('device-submit').textContent = '保存修改';
    $('device-error').hidden = true;

    $('device-name').value = detail.name || '';
    $('vendor').value = detail.vendor || 'vrp';
    $('device-env').value = detail.env || 'simulator';
    $('device-readonly').checked = Boolean(detail.read_only);
    const radio = form.querySelector(`input[name="transport"][value="${detail.transport}"]`);
    if (radio) radio.checked = true;
    const locked = Boolean(detail.connected);
    $('device-conn-lock-note').hidden = !locked;
    updateTransportFields(locked);

    if (detail.transport === 'serial') {
      $('serial-port').value = detail.serial_port || '';
      $('baud-rate').value = String(detail.baud_rate || 9600);
      $('serial-encoding').value = detail.serial_encoding || 'auto';
      $('serial-port-note').hidden = true;
      if (!locked) refreshSerialPorts(detail.serial_port || '');
    } else {
      $('host').value = detail.host || '';
      $('port').value = String(detail.port || (detail.transport === 'ssh' ? 22 : 23));
      if (detail.transport === 'ssh') {
        $('username').value = detail.username || '';
        $('username').required = false;
        $('ssh-user-hint').hidden = false;
        $('legacy-ssh').checked = Boolean(detail.legacy_ssh);
        const b = detail.bastion || {};
        $('bastion-host').value = b.host || '';
        $('bastion-port').value = String(b.port || 22);
        $('bastion-user').value = b.username || '';
        $('bastion-legacy').checked = Boolean(b.legacy_ssh);
        $('bastion-box').open = Boolean(b.host);
      }
    }
    $('device-dialog').showModal();
  } catch (err) {
    notify(err.message, 'error');
  }
}

/* ---- Credentials Dialog (with Enable Password) ---- */
function renderCredentials(info) {
  const s = info.status || {};
  const banner = $('cred-status-banner');
  let statusHtml = s.encrypted
    ? '<span class="tag tag-ok">Windows DPAPI 加密已启用</span>'
    : s.dpapi_supported
      ? '<span class="tag tag-warn">尚未生成加密库（保存后将自动使用 DPAPI 加密）</span>'
      : '<span class="tag">非 Windows 环境（本地文件权限保护）</span>';
  if (s.plaintext_exists) {
    statusHtml += ' <span class="muted-note">检测到遗留明文 data/credentials.json</span>';
  }
  banner.innerHTML = `<div>${statusHtml}</div>` +
    (s.plaintext_exists && !s.encrypted && s.dpapi_supported
      ? '<button type="button" class="btn btn-primary btn-sm" id="cred-migrate-btn">一键迁移加密</button>'
      : '');

  $('cred-migrate-btn')?.addEventListener('click', async () => {
    try {
      const res = await api('/api/credentials/migrate', { method: 'POST' });
      renderCredentials(res);
      notify(res.message, 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  });

  const list = $('cred-list');
  const entries = info.entries || [];
  if (!entries.length) {
    list.innerHTML = '<p class="muted-note" style="padding:8px 2px">暂未配置任何本机凭据。</p>';
    return;
  }
  list.innerHTML = entries.map(item =>
    `<div class="cred-row">` +
    `<div><strong class="mono">${esc(item.key)}</strong> <span class="muted-note">用户：${esc(item.username)}</span> ` +
    `${item.password_set ? '<span class="tag tag-ok">密码已存</span>' : '<span class="tag">空密码</span>'} ` +
    `${item.enable_password_set ? '<span class="tag tag-accent">Enable 已存</span>' : ''}</div>` +
    `<div class="row-ops">` +
      `<button type="button" class="link-btn" data-cred-edit="${esc(item.key)}" data-cred-user="${esc(item.username)}">修改</button>` +
      `<button type="button" class="link-btn danger" data-cred-del="${esc(item.key)}">删除</button>` +
    `</div></div>`
  ).join('');
}

export async function openCredentialsDialog() {
  $('cred-error').hidden = true;
  $('cred-form').reset();
  try {
    const info = await api('/api/credentials');
    renderCredentials(info);
    $('credentials-dialog').showModal();
  } catch (err) {
    notify(err.message, 'error');
  }
}

/* ---- Safety Guardrails Policy Dialog ---- */
function renderSafetyRules() {
  const list = $('safety-rules-list');
  list.innerHTML = editingSafetyRules.map((r, idx) =>
    `<div class="safety-rule-row" data-rule-idx="${idx}">` +
    `<input type="checkbox" data-rule-enable="${idx}" ${r.enabled !== false ? 'checked' : ''} title="启用该规则">` +
    `<input type="text" class="ipt ipt-sm" data-rule-label="${idx}" value="${esc(r.label)}">` +
    `<input type="text" class="ipt ipt-sm mono" data-rule-pat="${idx}" value="${esc(r.pattern)}">` +
    `<button type="button" class="icon-mini" data-rule-del="${idx}" title="删除规则">×</button>` +
    `</div>`
  ).join('');
}

export async function openSafetyDialog() {
  $('safety-error').hidden = true;
  try {
    const res = await api('/api/safety');
    const pol = res.policy;
    state.safetyPolicy = pol;
    $('safety-enabled').checked = pol.enabled !== false;
    $('safety-protect-sim').checked = Boolean(pol.protect_simulators);
    $('safety-auto-snap').checked = pol.auto_snapshot_hardware !== false;
    editingSafetyRules = (pol.rules || []).map(r => ({ ...r }));
    renderSafetyRules();
    $('safety-dialog').showModal();
  } catch (err) {
    notify(err.message, 'error');
  }
}

/* ---- Simulator Import Dialog (GNS3 / EVE-NG) ---- */
export function openSimImportDialog() {
  $('sim-import-error').hidden = true;
  $('sim-import-dialog').showModal();
}

export function initInventory() {
  // Sidebar device clicks & search
  $('devices').addEventListener('click', event => {
    const btn = event.target.closest('button');
    if (btn?.dataset.device) bus.emit('device:select', btn.dataset.device);
    if (btn?.dataset.connect) bus.emit('device:connect', btn.dataset.connect);
  });
  $('device-search').addEventListener('input', renderDevices);
  $('device-search').addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape' && $('device-search').value) {
      event.preventDefault();
      $('device-search').value = '';
      renderDevices();
    } else if (event.key === 'Enter' && $('device-search').value.trim()) {
      event.preventDefault();
      const m = matchingSidebarDevices();
      if (m.length === 1) bus.emit('device:select', m[0].path);
    }
  });

  // Transfer only the visible, online results; no commands are submitted here.
  $('inv-filter-env').insertAdjacentHTML('afterend',
    '<button class="btn btn-ghost btn-sm ml-auto" id="inv-to-batch" type="button" disabled title="将筛选结果中的在线设备带到批量下发页">批量下发 (0)</button>');
  $('inv-to-batch').addEventListener('click', () => bus.emit('batch:targets', filteredOnline));

  // Inventory table filters & actions
  const filters = ['inv-filter-status', 'inv-filter-vendor', 'inv-filter-transport', 'inv-filter-env'];
  $('inv-reset').addEventListener('click', () => {
    $('inv-search').value = '';
    for (const id of filters) $(id).value = 'all';
    renderInventoryTable();
    $('inv-search').focus();
  });
  for (const id of ['inv-search', ...filters]) {
    $(id).addEventListener('input', renderInventoryTable);
    $(id).addEventListener('change', renderInventoryTable);
  }
  $('inv-tbody').addEventListener('click', async event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.dataset.invTerm) bus.emit('device:select', btn.dataset.invTerm);
    else if (btn.dataset.invConn) bus.emit('device:connect', btn.dataset.invConn);
    else if (btn.dataset.invDisc && socket.connected) socket.emit('disconnect_device', { path: btn.dataset.invDisc });
    else if (btn.dataset.invSnap) bus.emit('snapshot:captureOne', { path: btn.dataset.invSnap });
    else if (btn.dataset.invRo) {
      const path = btn.dataset.invRo;
      const item = state.inventory.get(path);
      if (!item) return;
      try {
        await api('/api/inventory/' + encodeURIComponent(path) + '/safety', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ env: item.env || 'simulator', read_only: !item.read_only }),
        });
        notify(`${item.name} 已${!item.read_only ? '开启只读锁' : '解除只读锁'}`, 'success');
      } catch (err) {
        notify(err.message, 'error');
      }
    } else if (btn.dataset.invEdit) openEditDeviceDialog(btn.dataset.invEdit);
    else if (btn.dataset.invRename) {
      const path = btn.dataset.invRename;
      const next = prompt('输入新的设备名称：', state.deviceNames[path] || path);
      if (next && next.trim() && socket.connected) socket.emit('rename_device', { path, name: next.trim() });
    } else if (btn.dataset.invDel) {
      const path = btn.dataset.invDel;
      const name = state.deviceNames[path] || path;
      if (!confirm(`确认从设备清单删除「${name}」？（若在线将先断开连接）`)) return;
      try {
        await api('/api/inventory/' + encodeURIComponent(path), { method: 'DELETE' });
        notify(`已删除设备 ${name}`, 'success');
      } catch (err) {
        notify(err.message, 'error');
      }
    }
  });

  // Add/Edit device modal events
  for (const id of ['open-add', 'console-add-btn', 'inv-add-btn']) {
    $(id).addEventListener('click', openAddDeviceDialog);
  }
  $('cancel-device').addEventListener('click', () => $('device-dialog').close());
  $('device-form').addEventListener('change', event => {
    if (event.target.name === 'transport') {
      updateTransportFields(false);
      if (event.target.value === 'serial') refreshSerialPorts();
    }
  });
  $('serial-port').addEventListener('input', showSerialPortHint);
  $('refresh-serial-ports').addEventListener('click', () => refreshSerialPorts($('serial-port').value));
  $('serial-port-select').addEventListener('change', event => {
    if (event.target.value) $('serial-port').value = event.target.value;
    showSerialPortHint();
  });
  $('device-form').addEventListener('input', () => { $('device-error').hidden = true; });
  $('device-form').addEventListener('submit', async event => {
    event.preventDefault();
    const form = $('device-form');
    const submit = $('device-submit');
    if (submit.disabled) return;
    const editPath = $('device-edit-path').value;
    const locked = !$('device-conn-lock-note').hidden;

    const payload = {
      name: $('device-name').value.trim(),
      vendor: $('vendor').value,
      env: $('device-env').value,
      read_only: $('device-readonly').checked,
    };
    if (!locked) {
      const transport = form.elements.transport.value;
      payload.transport = transport;
      if (transport === 'serial') {
        payload.serial_port = $('serial-port').value.trim();
        payload.baud_rate = Number($('baud-rate').value);
        payload.serial_encoding = $('serial-encoding').value;
      } else {
        payload.host = $('host').value.trim();
        payload.port = Number($('port').value);
        if (transport === 'ssh') {
          payload.username = $('username').value.trim();
          payload.legacy_ssh = $('legacy-ssh').checked;
          const bHost = $('bastion-host').value.trim();
          if (bHost) {
            payload.bastion = {
              host: bHost,
              port: Number($('bastion-port').value) || 22,
              username: $('bastion-user').value.trim() || payload.username,
              legacy_ssh: $('bastion-legacy').checked,
            };
          } else {
            payload.bastion = null;
          }
        }
      }
    }

    submit.disabled = true;
    try {
      if (!socket.connected) throw new Error('服务未连接');
      if (editPath) {
        const item = await api('/api/inventory/' + encodeURIComponent(editPath), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        setDevice(item);
        $('device-dialog').close();
        notify(`已更新设备 ${item.name}`, 'success');
        bus.emit('devices:render');
        bus.emit('terminals:render');
      } else {
        const item = await api('/api/inventory', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        setDevice(item);
        $('device-dialog').close();
        bus.emit('device:select', item.path);
        const shared = item.transport === 'serial' && [...state.inventory.values()].some(other =>
          other.path !== item.path && other.transport === 'serial' &&
          other.serial_port?.toUpperCase() === item.serial_port.toUpperCase());
        if (shared) notify('同口设备已登记。请先断开原设备，换好 Console 线后手动连接。', 'success');
        else bus.emit('device:connect', item.path);
      }
    } catch (err) {
      $('device-error').textContent = err.message;
      $('device-error').hidden = false;
    } finally {
      submit.disabled = false;
    }
  });

  // Credentials modal events
  for (const id of ['open-credentials', 'inv-cred-btn']) {
    $(id)?.addEventListener('click', openCredentialsDialog);
  }
  $('cred-reset-form').addEventListener('click', () => {
    $('cred-form').reset();
    $('cred-error').hidden = true;
  });
  $('cred-list').addEventListener('click', async event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.dataset.credEdit) {
      $('cred-key').value = btn.dataset.credEdit;
      $('cred-user').value = btn.dataset.credUser || '';
      $('cred-pass').value = '';
      $('cred-enable-pass').value = '';
      $('cred-keep-pass').checked = true;
      $('cred-user').focus();
    } else if (btn.dataset.credDel) {
      const key = btn.dataset.credDel;
      if (!confirm(`确认删除凭据「${key}」？`)) return;
      try {
        const res = await api('/api/credentials?key=' + encodeURIComponent(key), { method: 'DELETE' });
        renderCredentials(res);
        notify(`已删除凭据 ${key}`);
      } catch (err) {
        notify(err.message, 'error');
      }
    }
  });
  $('cred-form').addEventListener('submit', async event => {
    event.preventDefault();
    $('cred-error').hidden = true;
    try {
      const body = {
        key: $('cred-key').value.trim(),
        username: $('cred-user').value.trim(),
        password: $('cred-pass').value,
        keep_password: $('cred-keep-pass').checked,
      };
      const enPass = $('cred-enable-pass').value;
      if (enPass) body.enable_password = enPass;
      const res = await api('/api/credentials', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      renderCredentials(res);
      $('cred-form').reset();
      notify('凭据已安全保存', 'success');
    } catch (err) {
      $('cred-error').textContent = err.message;
      $('cred-error').hidden = false;
    }
  });

  // Safety Guardrails modal events
  for (const id of ['open-safety', 'inv-safety-btn']) {
    $(id)?.addEventListener('click', openSafetyDialog);
  }
  $('cancel-safety').addEventListener('click', () => $('safety-dialog').close());
  $('safety-rules-list').addEventListener('input', event => {
    const el = event.target;
    if (el.dataset.ruleLabel !== undefined) editingSafetyRules[Number(el.dataset.ruleLabel)].label = el.value;
    if (el.dataset.rulePat !== undefined) editingSafetyRules[Number(el.dataset.rulePat)].pattern = el.value;
  });
  $('safety-rules-list').addEventListener('change', event => {
    const el = event.target;
    if (el.dataset.ruleEnable !== undefined) editingSafetyRules[Number(el.dataset.ruleEnable)].enabled = el.checked;
  });
  $('safety-rules-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-rule-del]');
    if (!btn) return;
    editingSafetyRules.splice(Number(btn.dataset.ruleDel), 1);
    renderSafetyRules();
  });
  $('safety-add-btn').addEventListener('click', () => {
    const label = $('safety-new-label').value.trim();
    const pattern = $('safety-new-pattern').value.trim();
    if (!pattern) { notify('请输入正则表达式模式', 'error'); return; }
    editingSafetyRules.push({ id: 'custom-' + Date.now(), label: label || pattern, pattern, enabled: true });
    $('safety-new-label').value = '';
    $('safety-new-pattern').value = '';
    renderSafetyRules();
  });
  $('save-safety').addEventListener('click', async () => {
    $('safety-error').hidden = true;
    try {
      const res = await api('/api/safety', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: $('safety-enabled').checked,
          protect_simulators: $('safety-protect-sim').checked,
          auto_snapshot_hardware: $('safety-auto-snap').checked,
          rules: editingSafetyRules,
        }),
      });
      state.safetyPolicy = res.policy;
      $('safety-dialog').close();
      notify('真机安全护栏策略已更新', 'success');
    } catch (err) {
      $('safety-error').textContent = err.message;
      $('safety-error').hidden = false;
    }
  });

  // Simulator Import modal events (GNS3 / EVE-NG)
  for (const id of ['open-sim-import-side', 'inv-sim-import-btn', 'topo-sim-import-btn']) {
    $(id)?.addEventListener('click', () => {
      if ($('batch-menu')) $('batch-menu').open = false;
      openSimImportDialog();
    });
  }
  $('cancel-sim-import').addEventListener('click', () => $('sim-import-dialog').close());
  $('sim-import-form').addEventListener('change', event => {
    if (event.target.name !== 'sim-type') return;
    const isEve = event.target.value === 'eveng';
    $('sim-gns3-field').hidden = isEve;
    $('sim-eveng-field').hidden = !isEve;
    $('sim-base-url').value = isEve ? 'http://192.168.100.10' : 'http://127.0.0.1:3080';
  });
  $('sim-import-form').addEventListener('submit', async event => {
    event.preventDefault();
    $('sim-import-error').hidden = true;
    if (!await flushTopology()) {
      $('sim-import-error').hidden = false;
      $('sim-import-error').textContent = '画布有未保存的修改，请先保存再导入。';
      return;
    }
    const btn = $('sim-import-submit');
    const simType = $('sim-import-form').elements['sim-type'].value;
    btn.disabled = true;
    btn.textContent = '正在导入…';
    try {
      const res = await api('/api/simulators/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          simulator: simType,
          base_url: $('sim-base-url').value.trim(),
          project_id: $('sim-project-id').value.trim(),
          lab_path: $('sim-lab-path').value.trim(),
          username: $('sim-user').value.trim(),
          password: $('sim-pass').value,
        }),
      });
      acceptTopology(res.topology);
      $('sim-import-dialog').close();
      bus.emit('view:show', 'topology-view');
      bus.emit('topology:render', true);
      notify(`已导入 ${res.project_name}：新增 ${res.registered} 台设备（跳过已存在 ${res.skipped} 台）`, 'success');
    } catch (err) {
      $('sim-import-error').textContent = err.message;
      $('sim-import-error').hidden = false;
    } finally {
      btn.disabled = false;
      btn.textContent = '开始导入';
    }
  });

  bus.on('devices:render', renderDevices);
}
