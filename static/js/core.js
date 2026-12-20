/* Core state, API client, Socket.IO bootstrap, theme switcher, and shared utilities. */

export const $ = id => document.getElementById(id);

export const APP_NAME = '网络工作台';
export const ACCESS_KEY = 'ensp_access_token';
export const DEVICE_KEY = 'ensp_selected_device';
export const LAYOUT_KEY = 'ensp_terminal_layout_v2';
export const THEME_KEY = 'ensp.theme';
export const SIDEBAR_KEY = 'ensp.sidebarCollapsed';
export const TERM_PREFS_KEY = 'ensp.termPrefs';

export const MAX_TERMINAL_ENTRIES = 1000;
export const MAX_TERMINAL_CHARS = 512 * 1024;
export const MAX_COMMAND_HISTORY = 200;

export const transports = { pro: 'eNSP Pro', telnet: 'Telnet', ssh: 'SSH', serial: 'Console' };
export const vendors = {
  vrp: '华为 VRP',
  ios: '思科 IOS',
  comware: '华三 Comware',
  rgos: '锐捷 RGOS',
  generic: '通用',
};
export const vendorShort = {
  vrp: 'VRP',
  ios: 'IOS',
  comware: 'H3C',
  rgos: 'RGOS',
  generic: 'GEN',
};
export const envLabels = {
  simulator: '模拟器',
  lab_hw: '真机实验',
  prod_hw: '生产真机',
  full_auto: '全自动放行',
};
export const statuses = { ok: '成功', error: '失败', unknown: '结果未知', skipped: '未执行', rolled_back: '已回滚' };

export const commonCommands = {
  vrp: [
    ['接口', [
      ['三层接口概览', 'display ip interface brief'],
      ['接口状态', 'display interface brief'],
      ['接口详细统计', 'display interface'],
    ]],
    ['路由', [
      ['IPv4 路由表', 'display ip routing-table'],
      ['OSPF 简要邻居', 'display ospf peer brief'],
      ['OSPF 接口', 'display ospf interface'],
      ['BGP 邻居', 'display bgp peer'],
    ]],
    ['交换与邻居', [
      ['VLAN 归属', 'display vlan'],
      ['MAC 地址表', 'display mac-address'],
      ['ARP 邻居', 'display arp'],
      ['LLDP 邻居', 'display lldp neighbor brief'],
      ['生成树状态', 'display stp brief'],
    ]],
    ['设备与连通性', [
      ['系统版本', 'display version'],
      ['当前配置', 'display current-configuration'],
      ['Ping 连通性', 'ping '],
      ['路径跟踪', 'tracert '],
    ]],
  ],
  comware: [
    ['接口', [
      ['三层接口概览', 'display ip interface brief'],
      ['接口简要状态', 'display interface brief'],
    ]],
    ['路由与邻居', [
      ['IPv4 路由表', 'display ip routing-table'],
      ['OSPF 简要邻居', 'display ospf peer brief'],
      ['LLDP 邻居列表', 'display lldp neighbor-information list'],
      ['VLAN 归属', 'display vlan'],
      ['ARP 表', 'display arp'],
    ]],
    ['设备与连通性', [
      ['系统版本', 'display version'],
      ['当前配置', 'display current-configuration'],
      ['强制保存配置', 'save force'],
      ['Ping 连通性', 'ping '],
    ]],
  ],
  ios: [
    ['接口', [
      ['三层接口概览', 'show ip interface brief'],
      ['接口详细统计', 'show interfaces'],
    ]],
    ['路由', [
      ['IPv4 路由表', 'show ip route'],
      ['OSPF 邻居', 'show ip ospf neighbor'],
      ['OSPF 接口', 'show ip ospf interface'],
      ['BGP 摘要', 'show ip bgp summary'],
    ]],
    ['交换与邻居', [
      ['VLAN 归属', 'show vlan brief'],
      ['Trunk 接口', 'show interfaces trunk'],
      ['MAC 地址表', 'show mac address-table'],
      ['ARP 邻居', 'show ip arp'],
      ['CDP 邻居详情', 'show cdp neighbors detail'],
      ['LLDP 邻居', 'show lldp neighbors'],
    ]],
    ['设备与连通性', [
      ['系统版本', 'show version'],
      ['当前配置', 'show running-config'],
      ['保存配置', 'write memory'],
      ['Ping 连通性', 'ping '],
      ['路径跟踪', 'traceroute '],
    ]],
  ],
  rgos: [
    ['接口', [
      ['三层接口概览', 'show ip interface brief'],
      ['交换接口状态', 'show interface status'],
    ]],
    ['路由与交换', [
      ['IPv4 路由表', 'show ip route'],
      ['OSPF 邻居', 'show ip ospf neighbor'],
      ['VLAN 归属', 'show vlan'],
      ['LLDP 邻居', 'show lldp neighbors'],
      ['ARP 邻居', 'show arp'],
    ]],
    ['设备', [
      ['系统版本', 'show version'],
      ['当前配置', 'show running-config'],
      ['保存配置', 'write memory'],
    ]],
  ],
  generic: [['设备', [['系统版本', 'show version']]]],
};

/* ---- Access Token & Socket.IO ---- */
const tokenInUrl = new URLSearchParams(location.hash.slice(1)).get('token');
if (tokenInUrl) history.replaceState(null, '', location.pathname + location.search);
export const token = tokenInUrl || sessionStorage.getItem(ACCESS_KEY) ||
  prompt('请输入 data/.access-token 中的访问令牌，或通过 start.bat 启动。') || '';
if (token) sessionStorage.setItem(ACCESS_KEY, token);

export const socket = window.io({ auth: { token }, reconnectionDelay: 1000 });

/* ---- Shared Reactive State ---- */
export const state = {
  inventory: new Map(),
  connecting: new Set(),
  terminalData: Object.create(null),
  terminalHistory: Object.create(null),
  terminalHistoryIdx: Object.create(null),
  searchState: Object.create(null),
  pendingCommands: Object.create(null),
  deviceNames: Object.create(null),
  termModes: Object.create(null),      // path -> 'xterm' | 'structured'
  aiActivity: Object.create(null),     // path -> { active, source, title }
  lastStreamAt: Object.create(null),   // path -> timestamp ms
  openTabs: [],                        // ordered list of open device paths
  panePaths: Array(4).fill(null),
  terminalPanels: new Map(),
  activePane: 0,
  layoutMode: 'single',                // 'single' | 'split-h' | 'split-v' | 'quad'
  splitRatio: 0.5,
  topoSplitOn: false,
  topoSplitHeight: 206,
  drawerOpen: false,
  drawerTab: 'commands',
  restoredLayout: false,
  maximizedPane: -1,
  broadcastOn: false,
  broadcastTargets: new Set(),
  commandSequence: 0,
  topology: {},
  telemetry: {},
  atlas: null,
  changePlans: [],
  selectedPlanId: null,
  safetyPolicy: null,
  runs: [],
  selectedRun: undefined,
  customCommands: [],
  snapshots: [],
  scanned: false,
  scanMode: null,
  importingTopology: false,
  emptyScan: false,
  inventoryRevision: 0,
  currentView: 'console-view',
  termPrefs: { fontSize: 13, lineHeight: 1.52, autoScroll: true },
};

export const activeDevice = () => state.panePaths[state.activePane] || null;

/* ---- Lightweight Event Bus ---- */
const listeners = new Map();
export const bus = {
  on(event, fn) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    listeners.get(event).add(fn);
  },
  emit(event, payload) {
    const set = listeners.get(event);
    if (!set) return;
    for (const fn of set) fn(payload);
  },
};

/* ---- Formatting & Helpers ---- */
export function esc(value) {
  const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  return String(value ?? '').replace(/[&<>"']/g, ch => map[ch]);
}

export const pathToId = path => encodeURIComponent(path);
export const promptFor = item => (item?.vendor === 'vrp' || item?.vendor === 'comware')
  ? '<' + (item?.name || 'device') + '>'
  : (item?.name || 'device') + '#';

export function endpoint(item, compact = false) {
  if (!item) return '';
  if (item.transport === 'pro') return item.path;
  if (item.transport === 'serial') return item.serial_port + (compact ? '' : ' · ' + item.baud_rate);
  const host = item.host || '127.0.0.1';
  if (compact && host === '127.0.0.1' && item.transport === 'telnet') return ':' + item.port;
  return (host.includes(':') ? '[' + host + ']' : host) + ':' + item.port;
}

export function isLocalTopologyConsole(item) {
  return Number.isInteger(item?.port) && item.port >= 1 && item.port <= 65535 &&
    (item.transport == null || item.transport === 'telnet') &&
    [null, undefined, '', '127.0.0.1', 'localhost'].includes(item.host);
}

export function topologyPorts() {
  return Array.isArray(state.topology.devices)
    ? state.topology.devices.filter(isLocalTopologyConsole).map(item => item.port)
    : [];
}

export function statusLabel(status) {
  return '<span class="status" data-status="' + esc(status) + '">' + esc(statuses[status] || status) + '</span>';
}

export function envBadge(env = 'simulator', readOnly = false) {
  const cls = env === 'prod_hw' ? 'tag-err' : env === 'lab_hw' ? 'tag-warn' : env === 'full_auto' ? 'tag-accent' : '';
  const lock = readOnly ? ' <span class="tag tag-warn">只读</span>' : '';
  return `<span class="tag ${cls}">${esc(envLabels[env] || env)}</span>${lock}`;
}

export function setDevice(item) {
  state.inventory.set(item.path, { ...state.inventory.get(item.path), ...item });
  state.deviceNames[item.path] = state.inventory.get(item.path).name || item.path;
}

export function downloadText(filename, content, mime = 'text/plain;charset=utf-8') {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function timestampSlug() {
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
}

/* ---- HTTP Client (preserves structured error codes for safety/TOFU modals) ---- */
export async function api(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: { 'X-ENSP-Token': token, ...options.headers },
  });
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok || (data && data.success === false)) {
    const err = new Error(data?.error || `请求失败 (${response.status})`);
    err.status = response.status;
    err.code = data?.code || null;
    err.data = data || null;
    throw err;
  }
  return data;
}

/* ---- Logging & Toast ---- */
export function log(message) {
  const container = $('logs');
  if (!container) return;
  const entry = document.createElement('div');
  entry.textContent = '[' + new Date().toLocaleTimeString() + '] ' + message;
  container.append(entry);
  while (container.childElementCount > 250) container.firstChild.remove();
  $('log-details').hidden = false;
}

let toastTimer = null;
export function notify(message, tone = 'info') {
  const level = tone === true ? 'error' : tone === false ? 'info' : tone;
  document.querySelector('.toast')?.remove();
  if (toastTimer) clearTimeout(toastTimer);
  const toast = document.createElement('div');
  toast.className = 'toast' + (level === 'error' ? ' error' : level === 'success' ? ' success' : '');
  toast.setAttribute('role', level === 'error' ? 'alert' : 'status');
  toast.textContent = message;
  document.body.append(toast);
  toastTimer = setTimeout(() => toast.remove(), 4200);
  if (level === 'error') log(message);
}

/* ---- Theme Switcher (Sunny Bright / Deep Space Night) ---- */
export function currentTheme() {
  return document.documentElement.dataset.theme === 'night' ? 'night' : 'sunny';
}

export function syncThemeLabel() {
  const toggle = $('theme-toggle');
  toggle.title = currentTheme() === 'night' ? '切换浅色模式' : '切换深色模式';
  toggle.setAttribute('aria-label', toggle.title);
}

export function toggleTheme(event) {
  const next = currentTheme() === 'night' ? 'sunny' : 'night';
  const root = document.documentElement;
  const apply = () => {
    root.dataset.theme = next;
    root.style.colorScheme = next === 'night' ? 'dark' : 'light';
    root.style.backgroundColor = next === 'night' ? '#141414' : '#f4f4f4';
    try { localStorage.setItem(THEME_KEY, next); } catch {}
    syncThemeLabel();
    bus.emit('theme:changed', next);
  };
  root.classList.add('theme-switching');
  if (event?.clientX && document.startViewTransition && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    root.style.setProperty('--theme-x', Math.round((event.clientX / innerWidth) * 100) + '%');
    root.style.setProperty('--theme-y', Math.round((event.clientY / innerHeight) * 100) + '%');
    const vt = document.startViewTransition(apply);
    vt.finished.finally(() => root.classList.remove('theme-switching'));
  } else {
    apply();
    requestAnimationFrame(() => root.classList.remove('theme-switching'));
  }
}

/* ---- Terminal Preferences ---- */
export function loadTermPrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(TERM_PREFS_KEY));
    if (saved && typeof saved === 'object') {
      state.termPrefs.fontSize = Math.min(18, Math.max(12, Number(saved.fontSize) || 13));
      state.termPrefs.lineHeight = Math.min(1.9, Math.max(1.3, Number(saved.lineHeight) || 1.52));
      state.termPrefs.autoScroll = saved.autoScroll !== false;
    }
  } catch {}
  applyTermPrefs();
}

export function applyTermPrefs() {
  document.documentElement.style.setProperty('--term-font-size', state.termPrefs.fontSize + 'px');
  document.documentElement.style.setProperty('--term-line-height', String(state.termPrefs.lineHeight));
  bus.emit('termPrefs:changed', state.termPrefs);
}

export function saveTermPrefs() {
  applyTermPrefs();
  try { localStorage.setItem(TERM_PREFS_KEY, JSON.stringify(state.termPrefs)); } catch {}
}

/* ---- Global Risk Confirmation & SSH Trust Modals ---- */
// A broadcast can return several independent challenges within one event loop turn.
let confirmationTail = Promise.resolve();
export function requestDangerousConfirm(detail) {
  const next = confirmationTail.then(() => showDangerousConfirm(detail));
  confirmationTail = next.catch(() => false);
  return next;
}

function showDangerousConfirm(detail) {
  return new Promise(resolve => {
    const dlg = $('danger-confirm-dialog');
    const hits = Array.isArray(detail?.matched) ? detail.matched : [];
    const devName = state.deviceNames[detail?.path] || detail?.path || '目标设备';
    const address = endpoint(state.inventory.get(detail?.path));
    const envTxt = envLabels[detail?.env] || detail?.env || '受保护设备';
    $('danger-subtitle').textContent = `${devName}${address ? " · " + address : ""}（${envTxt}）命中安全护栏，以下指令可能造成业务中断或配置丢失：`;
    $('danger-hits').innerHTML = hits.length
      ? hits.map(h =>
          `<div class="danger-hit-row"><span class="tag tag-err">${esc(h.label || '高危指令')}</span><code class="mono">${esc(h.command)}</code></div>`
        ).join('')
      : `<div class="danger-hit-row"><span class="tag tag-err">高危操作</span><span>${esc(detail?.error || '高危命令')}</span></div>`;

    const cleanup = ans => {
      $('danger-cancel').removeEventListener('click', onCancel);
      $('danger-proceed').removeEventListener('click', onProceed);
      dlg.removeEventListener('cancel', onCancel);
      if (dlg.open) dlg.close();
      resolve(ans);
    };
    const onCancel = () => cleanup(false);
    const onProceed = () => cleanup(true);
    $('danger-cancel').addEventListener('click', onCancel);
    $('danger-proceed').addEventListener('click', onProceed);
    dlg.addEventListener('cancel', onCancel);
    dlg.showModal();
  });
}

export function promptSshTrust(path, hostKey) {
  const dlg = $('ssh-trust-dialog');
  if (!dlg || !hostKey) return;
  $('ssh-trust-host').textContent = `${hostKey.host}:${hostKey.port}`;
  $('ssh-trust-type').textContent = hostKey.key_type;
  $('ssh-trust-fp').textContent = `SHA256:${hostKey.fingerprint}`;

  const onCancel = () => {
    cleanup();
    if (dlg.open) dlg.close();
  };
  const onAccept = async () => {
    const btn = $('ssh-trust-accept');
    btn.disabled = true;
    try {
      await api('/api/ssh/trust', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(hostKey),
      });
      cleanup();
      dlg.close();
      notify(`已信任 ${hostKey.host}:${hostKey.port} 主机指纹，正在重新连接…`, 'success');
      if (path) bus.emit('device:connect', path);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  };
  const cleanup = () => {
    $('ssh-trust-cancel').removeEventListener('click', onCancel);
    $('ssh-trust-accept').removeEventListener('click', onAccept);
    dlg.removeEventListener('cancel', onCancel);
  };
  $('ssh-trust-cancel').addEventListener('click', onCancel);
  $('ssh-trust-accept').addEventListener('click', onAccept);
  dlg.addEventListener('cancel', onCancel);
  dlg.showModal();
}
