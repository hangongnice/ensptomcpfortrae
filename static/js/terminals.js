/* Full-Height Multi-Tab, Free-Split, Offline xterm.js Interactive & Structured Terminal Workbench + Right Drawer. */
import {
  $, APP_NAME, LAYOUT_KEY, DEVICE_KEY, MAX_TERMINAL_ENTRIES, MAX_TERMINAL_CHARS, MAX_COMMAND_HISTORY,
  transports, vendors, vendorShort, envLabels, commonCommands, state, activeDevice, socket, bus,
  esc, pathToId, endpoint, promptFor, api, log, notify, downloadText, timestampSlug,
  saveTermPrefs, requestDangerousConfirm,
} from './core.js';

import { reviewAction, targetIdentity } from './review.js';

export const panes = [];
const xterms = new Map(); // path -> { term, fitAddon, ro, opened }
const lastSentCommands = new Map();
let renamePath = null;
let commandTarget = null;
let draftMode = 'commands';

export const panelFor = path => state.terminalPanels.get(path);
export const getTermMode = path => state.termModes[path] || 'xterm';

function visiblePaneCount() {
  if (state.layoutMode === 'single') return 1;
  if (state.layoutMode === 'split-h' || state.layoutMode === 'split-v') return 2;
  return 4;
}

export function saveLayout() {
  try {
    sessionStorage.setItem(LAYOUT_KEY, JSON.stringify({
      paths: state.panePaths,
      openTabs: state.openTabs,
      activePane: state.activePane,
      layoutMode: state.layoutMode,
      splitRatio: state.splitRatio,
      topoSplitOn: state.topoSplitOn,
      topoSplitHeight: state.topoSplitHeight,
      drawerOpen: state.drawerOpen,
    }));
  } catch {}
}

export function restoreLayout(items) {
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(LAYOUT_KEY)); } catch { saved = null; }
  if (saved && Array.isArray(saved.paths) && saved.paths.length === 4) {
    const seen = new Set();
    saved.paths.forEach((path, index) => {
      if (state.inventory.has(path) && !seen.has(path)) {
        state.panePaths[index] = path;
        seen.add(path);
      }
    });
    if (Array.isArray(saved.openTabs)) {
      state.openTabs = saved.openTabs.filter(p => state.inventory.has(p));
    }
    for (const p of state.panePaths) {
      if (p && !state.openTabs.includes(p)) state.openTabs.push(p);
    }
    if (['single', 'split-h', 'split-v', 'quad'].includes(saved.layoutMode)) {
      state.layoutMode = saved.layoutMode;
    }
    if (Number.isInteger(saved.activePane) && saved.activePane >= 0 && saved.activePane < visiblePaneCount()) {
      state.activePane = saved.activePane;
    }
    if (typeof saved.splitRatio === 'number') state.splitRatio = Math.max(0.22, Math.min(0.78, saved.splitRatio));
    state.topoSplitOn = Boolean(saved.topoSplitOn);
    if (typeof saved.topoSplitHeight === 'number') state.topoSplitHeight = Math.max(150, Math.min(480, saved.topoSplitHeight));
    state.drawerOpen = Boolean(saved.drawerOpen);
  } else {
    const previous = sessionStorage.getItem(DEVICE_KEY);
    const connected = items.filter(item => item.connected).map(item => item.path);
    const initial = [...new Set(state.inventory.has(previous) ? [previous, ...connected] : connected)];
    state.openTabs = initial.slice();
    initial.slice(0, 4).forEach((path, index) => { state.panePaths[index] = path; });
    state.layoutMode = 'single';
  }
  state.restoredLayout = true;
}

/* ---- Offline xterm.js Lifecycle ---- */
const XTERM_THEME = {
  background: '#0d1117',
  foreground: '#c9d1d9',
  cursor: '#58a6ff',
  cursorAccent: '#0d1117',
  selectionBackground: 'rgba(88, 166, 255, 0.28)',
  black: '#0d1117',
  red: '#ff7b72',
  green: '#3fb950',
  yellow: '#d29922',
  blue: '#58a6ff',
  magenta: '#bc8cff',
  cyan: '#39c5cf',
  white: '#b1bac4',
  brightBlack: '#6e7681',
  brightRed: '#ffa198',
  brightGreen: '#56d364',
  brightYellow: '#e3b341',
  brightBlue: '#79c0ff',
  brightMagenta: '#d2a8ff',
  brightCyan: '#56d4dd',
  brightWhite: '#f0f6fc',
};

// Bundled socket.io 4.0 uses acknowledgements without socket.timeout().
function serialRequest(event, payload, done) {
  let settled = false;
  const timer = setTimeout(() => {
    settled = true;
    done(true);
  }, 5000);
  socket.emit(event, payload, response => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    done(false, response);
  });
}

function ensureXterm(path) {
  const existing = xterms.get(path);
  const panel = panelFor(path);
  const host = panel?.querySelector('.xterm-host');
  if (!host || typeof window.Terminal !== 'function') return null;
  if (existing && existing.opened && existing.host === host) {
    fitXterm(path);
    return existing;
  }
  if (existing) {
    try { existing.ro?.disconnect(); existing.term?.dispose(); } catch {}
    xterms.delete(path);
  }
  const term = new window.Terminal({
    theme: XTERM_THEME,
    fontFamily: "'Cascadia Mono', 'JetBrains Mono', Consolas, monospace",
    fontSize: state.termPrefs.fontSize,
    lineHeight: Math.min(1.55, state.termPrefs.lineHeight),
    cursorBlink: true,
    cursorStyle: 'bar',
    scrollback: 3000,
    convertEol: false,
    allowProposedApi: false,
  });
  const FitCtor = window.FitAddon?.FitAddon || window.FitAddon;
  const fitAddon = typeof FitCtor === 'function' ? new FitCtor() : null;
  if (fitAddon) term.loadAddon(fitAddon);

  host.innerHTML = '';
  term.open(host);

  // Replay buffered output cleanly into xterm
  const history = state.terminalData[path] || [];
  for (const entry of history) {
    const txt = String(entry.text || '').replace(/\r?\n/g, '\r\n');
    if (entry.type === 'error') term.write(`\x1b[31m${txt}\x1b[0m\r\n`);
    else if (entry.type === 'input') term.write(`\x1b[36m${txt}\x1b[0m\r\n`);
    else term.write(txt);
  }

  // One serial write at a time. Group fast keystrokes while the previous
  // write is in progress. Never retry a write or carry input to another session.
  let queue = '';
  let writing = false;
  function writeSerial(serialId, socketId) {
    const item = state.inventory.get(path);
    if (!item?.connected || item.serial_id !== serialId || !socket.connected ||
        socket.id !== socketId || xterms.get(path)?.term !== term) {
      queue = '';
      return;
    }
    if (!queue) return;
    const data = queue;
    queue = '';
    writing = true;
    serialRequest('terminal_raw_input', { path, data, serial_id: serialId }, (err, res) => {
      writing = false;
      if (err || !res?.success) {
        queue = '';
        if (err) notify('串口输入结果未确认，请核对回显后再操作。', 'error');
        return;
      }
      writeSerial(serialId, socketId);
    });
  }
  term.onData(data => {
    const item = state.inventory.get(path);
    if (!item?.connected || !socket.connected) {
      notify('设备未连接，请先点击右上角「连接」', 'error');
      return;
    }
    if (item.transport === 'serial') {
      if (!item.serial_id || queue.length + data.length > 4096) {
        notify('串口输入过长或连接已变化，请检查回显。', 'error');
        queue = '';
        return;
      }
      queue += data;
      if (!writing) writeSerial(item.serial_id, socket.id);
    } else {
      socket.emit('terminal_raw_input', { path, data });
    }
  });

  const ro = new ResizeObserver(() => fitXterm(path));
  ro.observe(host);
  const record = { term, fitAddon, ro, host, opened: true, lastCols: 0, lastRows: 0, resizeTimer: null };
  xterms.set(path, record);
  requestAnimationFrame(() => fitXterm(path));
  return record;
}

export function disposeXterm(path) {
  const existing = xterms.get(path);
  if (!existing) return;
  if (existing.resizeTimer) clearTimeout(existing.resizeTimer);
  try { existing.ro?.disconnect(); existing.term?.dispose(); } catch {}
  xterms.delete(path);
}

export function fitXterm(path) {
  const rec = xterms.get(path);
  if (!rec?.fitAddon || !rec.host?.offsetParent) return;
  try {
    rec.fitAddon.fit();
    const cols = rec.term?.cols || 0;
    const rows = rec.term?.rows || 0;
    if (cols >= 20 && rows >= 5 && (cols !== rec.lastCols || rows !== rec.lastRows)) {
      rec.lastCols = cols;
      rec.lastRows = rows;
      if (rec.resizeTimer) clearTimeout(rec.resizeTimer);
      rec.resizeTimer = setTimeout(() => {
        if (socket.connected && state.inventory.get(path)?.connected) {
          socket.emit('terminal_resize', { path, cols, rows });
        }
      }, 120);
    }
  } catch {}
}

export function fitAllXterms() {
  requestAnimationFrame(() => {
    for (const p of state.panePaths.slice(0, visiblePaneCount())) {
      if (p && getTermMode(p) === 'xterm') fitXterm(p);
    }
  });
}

export function writeRawTerminalOutput(path, text, passive = false) {
  if (!text) return;
  state.lastStreamAt[path] = Date.now();
  const rec = xterms.get(path);
  if (rec?.term) {
    rec.term.write(text);
  }
  if (passive) {
    // Also mirror passive raw output into structured data so mode switches stay consistent
    appendToStructuredOnly(path, 'output', text);
  }
}

/* ---- Tabs, Panes & Split Layout ---- */
export function setLayoutMode(mode) {
  if (!['single', 'split-h', 'split-v', 'quad'].includes(mode)) return;
  state.layoutMode = mode;
  const maxVisible = visiblePaneCount();
  if (state.activePane >= maxVisible) {
    const index = state.activePane;
    if (state.panePaths[index]) {
      [state.panePaths[0], state.panePaths[index]] = [state.panePaths[index], state.panePaths[0]];
    }
    state.activePane = 0;
  }
  // Auto-populate additional split slots from openTabs or connected devices
  const candidates = [
    ...state.openTabs,
    ...[...state.inventory.values()].filter(d => d.connected).map(d => d.path),
    ...[...state.inventory.keys()],
  ];
  for (let i = 0; i < maxVisible; i++) {
    if (!state.panePaths[i]) {
      const next = candidates.find(p => state.inventory.has(p) && !state.panePaths.slice(0, maxVisible).includes(p));
      if (next) state.panePaths[i] = next;
    }
  }
  renderPanes();
}

export function toggleTopoSplit(force = null) {
  state.topoSplitOn = force === null ? !state.topoSplitOn : Boolean(force);
  const panel = $('console-topo-panel');
  const resizer = $('topo-split-resizer');
  panel.hidden = !state.topoSplitOn;
  resizer.hidden = !state.topoSplitOn;
  panel.style.height = state.topoSplitHeight + 'px';
  $('topo-split-toggle').setAttribute('aria-pressed', state.topoSplitOn);
  if (state.topoSplitOn) bus.emit('topology:renderSplit', true);
  fitAllXterms();
  saveLayout();
}

export function toggleDrawer(force = null) {
  state.drawerOpen = force === null ? !state.drawerOpen : Boolean(force);
  $('console-drawer').hidden = !state.drawerOpen;
  $('drawer-toggle').setAttribute('aria-pressed', state.drawerOpen);
  if (state.drawerOpen) renderDrawer();
  fitAllXterms();
  saveLayout();
}

export function activatePane(index) {
  if (index < 0 || index >= visiblePaneCount()) index = 0;
  if (state.activePane !== index) {
    state.activePane = index;
    saveLayout();
  }
  for (const pane of panes) pane.root.dataset.active = pane.index === state.activePane;
  renderSessionTabs();
  if (state.drawerOpen) renderDrawer();
}

export function selectDevice(path) {
  if (!state.inventory.has(path)) return;
  if (!state.openTabs.includes(path)) state.openTabs.push(path);
  const count = visiblePaneCount();
  const existing = state.panePaths.indexOf(path);
  const index = existing >= 0 && existing < count ? existing : Math.min(state.activePane, count - 1);
  if (existing >= count) state.panePaths[existing] = state.panePaths[index];
  state.panePaths[index] = path;
  activatePane(index);
  bus.emit('view:show', 'console-view');
  renderPanes();
  bus.emit('runs:render');
  try { sessionStorage.setItem(DEVICE_KEY, path); } catch {}
  if (getTermMode(path) === 'xterm') {
    requestAnimationFrame(() => xterms.get(path)?.term?.focus());
  } else {
    $('input-' + pathToId(path))?.focus();
  }
}

export function closeTab(path) {
  state.openTabs = state.openTabs.filter(p => p !== path);
  for (let i = 0; i < state.panePaths.length; i++) {
    if (state.panePaths[i] === path) {
      const replacement = state.openTabs.find(p => !state.panePaths.includes(p)) || null;
      state.panePaths[i] = replacement;
    }
  }
  disposeXterm(path);
  renderPanes();
}

export function assignPane(index, path) {
  if (!state.inventory.has(path)) return;
  if (!state.openTabs.includes(path)) state.openTabs.push(path);
  const existing = state.panePaths.indexOf(path);
  if (existing !== -1) state.panePaths[existing] = state.panePaths[index];
  state.panePaths[index] = path;
  activatePane(index);
  renderPanes();
}

export function connectDevice(path) {
  if (!socket.connected || state.connecting.has(path) || state.inventory.get(path)?.connected) return;
  state.connecting.add(path);
  updateTerminal(path);
  bus.emit('devices:render');
  socket.emit('connect_device', { path });
}

export function toggleMaximizePane(index) {
  state.maximizedPane = state.maximizedPane === index ? -1 : index;
  renderPanes();
}

export function renderSessionTabs() {
  const container = $('session-tabs');
  if (!container) return;
  const visibleCount = visiblePaneCount();
  const visibleSet = new Set(state.panePaths.slice(0, visibleCount).filter(Boolean));
  const cur = activeDevice();
  for (const target of document.querySelectorAll('#devices [data-device]')) {
    target.setAttribute('aria-pressed', target.dataset.device === cur);
  }

  // Keep valid openTabs
  state.openTabs = state.openTabs.filter(p => state.inventory.has(p));
  for (const p of visibleSet) {
    if (!state.openTabs.includes(p)) state.openTabs.push(p);
  }

  const bar = $('session-tabbar');
  if (bar) bar.classList.toggle('is-empty', !state.openTabs.length);
  if (!state.openTabs.length) {
    container.innerHTML = '';
  } else {
    container.innerHTML = state.openTabs.map(path => {
      const item = state.inventory.get(path);
      if (!item) return '';
      const isActive = path === cur;
      const inSplit = visibleSet.has(path);
      const ai = state.aiActivity[path]?.active;
      const vTag = vendorShort[item.vendor] || 'CLI';
      const cls = `session-tab${isActive ? ' active' : ''}${inSplit ? ' in-split' : ''}`;
      return `<div class="${cls}" role="tab" tabindex="0" aria-selected="${isActive}" data-tab-path="${esc(path)}" title="${esc(item.name)} (${esc(endpoint(item))})">` +
        `<i class="slot-dot ${item.connected ? 'on' : ''}" aria-hidden="true"></i>` +
        `<span class="tab-name">${esc(item.name)}</span>` +
        `<span class="tab-vendor">${esc(vTag)}</span>` +
        (item.read_only ? '<span title="只读保护">只读</span>' : '') +
        (item.connected && item.serial_pause ? '<span class="tag tag-warn">待核对</span>' : '') +
        (ai ? '<span class="tab-ai">AI</span>' : '') +
        `<button type="button" class="tab-close" data-tab-close="${esc(path)}" title="关闭标签" aria-label="关闭标签">×</button>` +
        `</div>`;
    }).join('');
  }

  // Populate "+" quick-add menu
  const addList = $('tab-add-list');
  if (addList) {
    const all = [...state.inventory.values()];
    addList.innerHTML = all.length
      ? all.map(d =>
          `<button type="button" data-tab-add="${esc(d.path)}">` +
          `<i class="slot-dot ${d.connected ? 'on' : ''}" aria-hidden="true"></i> ${esc(d.name)} <small class="muted-note">(${esc(vendorShort[d.vendor] || d.vendor)})</small></button>`
        ).join('')
      : '<button type="button" disabled>暂无设备，请先扫描或添加</button>';
  }
}

function renderEmptyPaneBody(pane) {
  const candidates = [...state.inventory.values()]
    .filter(item => !state.panePaths.slice(0, visiblePaneCount()).includes(item.path)).slice(0, 6);
  const { empty, index } = pane;
  empty.querySelector('[data-start-scan]').disabled = Boolean(state.scanMode || state.importingTopology);
  empty.querySelector('.pane-caption').textContent = '终端 ' + String(index + 1).padStart(2, '0');
  const expand = empty.querySelector('.pane-expand');
  expand.title = state.maximizedPane === index ? '还原终端' : '放大终端';
  expand.setAttribute('aria-label', expand.title);
  empty.querySelector('.term-empty-title').textContent = candidates.length ? '选择设备连接' : '开启终端会话';
  empty.querySelector('.welcome-note').hidden = candidates.length > 0;
  const hosts = empty.querySelector('.term-quick-hosts');
  hosts.hidden = !candidates.length;
  hosts.innerHTML = candidates.map(item =>
    `<button type="button" class="quick-host-btn" data-quick-open="${esc(item.path)}" title="${esc(endpoint(item))}">` +
    `<i class="slot-dot ${item.connected ? 'on' : ''}"></i>` +
    `<span>${esc(item.name)}</span><small>${esc(endpoint(item, true))}</small></button>`
  ).join('');
}

export function renderPanes() {
  const grid = $('terminals');
  grid.dataset.layout = state.layoutMode;
  const pct = (state.splitRatio * 100).toFixed(2) + '%';
  $('panes-stage').style.setProperty('--split-a', pct);

  for (const btn of document.querySelectorAll('[data-layout-mode]')) {
    btn.setAttribute('aria-pressed', btn.dataset.layoutMode === state.layoutMode);
  }

  // Update draggable splitter visibility
  const divider = $('pane-divider');
  if (divider) {
    const showDiv = state.layoutMode === 'split-h' || state.layoutMode === 'split-v';
    divider.hidden = !showDiv;
    divider.className = 'pane-divider ' + (state.layoutMode === 'split-h' ? 'mode-h' : state.layoutMode === 'split-v' ? 'mode-v' : '');
  }

  // Sync topo split & drawer states
  $('console-topo-panel').hidden = !state.topoSplitOn;
  $('topo-split-resizer').hidden = !state.topoSplitOn;
  $('console-topo-panel').style.height = state.topoSplitHeight + 'px';
  $('topo-split-toggle').setAttribute('aria-pressed', state.topoSplitOn);
  $('console-drawer').hidden = !state.drawerOpen;
  $('drawer-toggle').setAttribute('aria-pressed', state.drawerOpen);

  const count = visiblePaneCount();
  for (const pane of panes) {
    const path = state.panePaths[pane.index];
    pane.root.hidden = pane.index >= count && state.maximizedPane !== pane.index;
    pane.root.dataset.active = pane.index === state.activePane;
    pane.root.classList.toggle('is-maximized', state.maximizedPane === pane.index);

    const panel = path ? panelFor(path) || addTerminal(path) : pane.empty;
    const changed = pane.root.firstElementChild !== panel;
    if (changed) {
      pane.root.replaceChildren(panel);
      const slotName = panel.querySelector('.slot-name');
      // A moved terminal carries its old pane selector until it is rebound here.
      slotName.querySelector('select')?.remove();
      const dot = slotName.querySelector('.slot-dot');
      if (dot) dot.after(pane.pick);
      else slotName.append(pane.pick);
    }

    const options = [...state.inventory.values()].map(item => new Option(item.name, item.path));
    if (!path) {
      const empty = new Option('选择设备…', '');
      empty.disabled = true;
      options.unshift(empty);
    }
    pane.pick.replaceChildren(...options);
    pane.pick.value = path ?? '';
    pane.pick.disabled = state.inventory.size === 0;
    pane.pick.hidden = !path && pane.pick.disabled;

    const maxBtn = panel.querySelector('.maximize-btn');
    if (maxBtn) maxBtn.textContent = state.maximizedPane === pane.index ? '还原' : '放大';

    if (path) {
      updateTerminal(path);
      if (changed) fullRenderTerminal(path);
      if (!pane.root.hidden && getTermMode(path) === 'xterm') ensureXterm(path);
    } else {
      renderEmptyPaneBody(pane);
    }
  }

  renderSessionTabs();
  renderBroadcastBar();
  if (state.drawerOpen) renderDrawer();
  fitAllXterms();
  if (state.restoredLayout) saveLayout();
}

export function addTerminal(path) {
  const id = pathToId(path);
  const panel = document.createElement('div');
  panel.id = 'term-' + id;
  panel.className = 'terminal-panel';
  panel.dataset.path = path;
  panel.innerHTML = [
    '<div class="slot-head">',
    '  <div class="slot-name"><i class="slot-dot" aria-hidden="true"></i><span class="ai-live-pill" hidden>AI 执行中</span></div>',
    '  <div class="slot-actions">',
    '    <div class="mode-switch" role="group" aria-label="交互模式">',
    '      <button type="button" class="mode-xterm-btn" aria-pressed="true" title="真交互模式：直接敲击 Tab 补全、? 帮助、Ctrl+Z 与实时彩色回显">真交互</button>',
    '      <button type="button" class="mode-struct-btn" aria-pressed="false" title="结构化命令条：带命令历史、搜索高亮与快捷选命令">命令条</button>',
    '    </div>',
    '    <button type="button" class="term-btn danger interrupt-btn" hidden>中断 ^C</button>',
    '    <button type="button" class="term-btn maximize-btn" title="放大/还原当前窗口">放大</button>',
    '    <details class="terminal-menu"><summary class="term-btn">更多</summary><div>',
    '      <button type="button" class="search-icon">搜索输出 (Ctrl+F)</button>',
    '      <button type="button" class="export-log-btn">导出会话日志</button>',
    '      <button type="button" class="snap-now-btn">抓取配置快照</button>',
    '      <button type="button" class="clear-icon">清屏 (Ctrl+L)</button>',
    '      <button type="button" class="rename-icon">重命名设备</button>',
    '    </div></details>',
    '    <button type="button" class="term-btn accent terminal-link"></button>',
    '  </div>',
    '</div>',
    `<div class="terminal-search" id="search-${id}" hidden>`,
    `  <input type="search" aria-label="搜索终端" id="searchInput-${id}" placeholder="输入关键词搜索，Enter 下一个">`,
    `  <span id="searchCount-${id}"></span>`,
    '  <button type="button" class="term-btn close-search">关闭</button>',
    '</div>',
    '<div class="console-notice" role="status" hidden>',
    '  <span></span>',
    '  <button class="term-btn manual-console" type="button">转到真交互</button>',
    '  <button class="term-btn resume-console" type="button" title="仅解除暂停，不会再次发送命令">解除暂停</button>',
    '</div>',
    '<div class="terminal-viewport">',
    `  <div class="xterm-host" id="xterm-${id}"></div>`,
    `  <div class="terminal-body" id="body-${id}" role="region" aria-label="终端输出" tabindex="0" hidden></div>`,
    '</div>',
    '<form class="command" hidden>',
    '  <code aria-hidden="true" class="prompt"></code>',
    `  <input type="text" id="input-${id}" aria-label="命令" placeholder="输入命令按回车执行…" autocomplete="off" spellcheck="false" maxlength="4096" required>`,
    '  <button type="button" class="term-btn common">选命令</button>',
    '  <button class="term-submit" type="submit">执行</button>',
    '</form>',
    '<div class="connection-note" hidden><span>设备未连接，点击「连接」建立会话。</span><button type="button" class="term-btn accent quick-conn-btn">立即连接</button></div>',
    '<div class="term-statusbar">',
    '  <div class="term-status-left">',
    '    <span class="slot-endpoint mono"></span>',
    '    <button type="button" class="status-chip-btn env-cycle-btn" title="点击切换环境护栏分级（模拟器 / 真机实验 / 生产真机）"></button>',
    '    <button type="button" class="status-chip-btn ro-toggle-btn" title="点击切换只读保护锁"></button>',
    '  </div>',
    '  <div class="term-status-right">',
    '    <button type="button" class="status-chip-btn save-cfg-btn" title="保存设备配置（华为/华三/思科/锐捷自动适配）">保存配置</button>',
    '    <button type="button" class="status-chip-btn snap-now-btn" title="抓取当前运行配置快照">快照</button>',
    '    <button type="button" class="status-chip-btn common" title="打开命令库">选命令</button>',
    '    <button type="button" class="status-chip-btn font-dec-btn" title="缩小字号">A−</button>',
    '    <button type="button" class="status-chip-btn font-inc-btn" title="放大字号">A+</button>',
    '  </div>',
    '</div>',
  ].join('');

  state.terminalPanels.set(path, panel);
  state.terminalData[path] ||= [];
  state.terminalHistory[path] ||= [];
  state.terminalHistoryIdx[path] = state.terminalHistory[path].length;
  state.searchState[path] = { query: '', matches: [], current: -1 };
  state.termModes[path] ||= 'xterm';

  panel.querySelector('form').addEventListener('submit', event => {
    event.preventDefault();
    executeTerminal(path);
  });
  panel.querySelector('.command input').addEventListener('keydown', event => handleTerminalKey(event, path));
  const search = panel.querySelector('.terminal-search input');
  search.addEventListener('input', () => doSearch(path));
  search.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); searchNext(path); }
    if (event.key === 'Escape') { event.preventDefault(); toggleSearch(path); }
  });
  return panel;
}

export function setTerminalMode(path, mode) {
  state.termModes[path] = mode === 'structured' ? 'structured' : 'xterm';
  updateTerminal(path);
  if (state.termModes[path] === 'xterm') {
    ensureXterm(path);
    requestAnimationFrame(() => xterms.get(path)?.term?.focus());
  } else {
    fullRenderTerminal(path);
    $('input-' + pathToId(path))?.focus();
  }
}

export function updateTerminal(path) {
  const item = state.inventory.get(path);
  const panel = panelFor(path);
  if (!item || !panel) return;
  const pause = item.connected && item.serial_pause;
  const pending = Boolean(state.pendingCommands[path]);
  const mode = getTermMode(path);
  const ai = state.aiActivity[path];

  const dot = panel.querySelector('.slot-dot');
  if (dot) dot.classList.toggle('on', Boolean(item.connected));

  const aiPill = panel.querySelector('.ai-live-pill');
  if (aiPill) {
    aiPill.hidden = !ai?.active;
    if (ai?.active) aiPill.textContent = `${ai.source || 'AI'} 执行中`;
  }

  panel.querySelector('.mode-xterm-btn').setAttribute('aria-pressed', mode === 'xterm');
  panel.querySelector('.mode-struct-btn').setAttribute('aria-pressed', mode === 'structured');
  panel.querySelector('.xterm-host').hidden = mode !== 'xterm';
  panel.querySelector('.terminal-body').hidden = mode !== 'structured';

  const ep = panel.querySelector('.slot-endpoint');
  if (ep) ep.textContent = `${transports[item.transport] || item.transport} · ${endpoint(item)} · ${vendors[item.vendor] || item.vendor}`;

  // Environment & Read-Only chips in status bar
  const envBtn = panel.querySelector('.env-cycle-btn');
  if (envBtn) {
    const env = item.env || 'simulator';
    envBtn.textContent = envLabels[env] || env;
    envBtn.className = 'status-chip-btn env-cycle-btn' + (env === 'prod_hw' ? ' env-prod' : env === 'lab_hw' || env === 'full_auto' ? ' env-lab' : '');
  }
  const roBtn = panel.querySelector('.ro-toggle-btn');
  if (roBtn) {
    roBtn.textContent = item.read_only ? '只读' : '可写';
    roBtn.classList.toggle('is-ro', Boolean(item.read_only));
  }

  const link = panel.querySelector('.terminal-link');
  link.textContent = item.connected ? '断开' : state.connecting.has(path) ? '连接中…' : '连接';
  link.classList.toggle('accent', !item.connected);
  link.disabled = !socket.connected || state.connecting.has(path);

  const notice = panel.querySelector('.console-notice');
  const unknownVendor = item.connected && item.transport === 'serial' && item.vendor === 'generic';
  notice.hidden = !pause && !unknownVendor;
  notice.querySelector('.manual-console').hidden = !pause || pause.ready;
  notice.querySelector('.resume-console').hidden = !pause;
  notice.querySelector('.resume-console').disabled = !socket.connected || !pause?.ready;
  let hint = '尚未识别设备系统。锐捷设备可在特权模式执行 show version，或编辑设备选择锐捷 RGOS。';
  if (pause) {
    const at = pause.step ? '第 ' + pause.step + '/' + pause.total + ' 条' :
      ({connect: '建立连接', enter: '进入配置', exit: '退出配置', snapshot: '读取快照'}[pause.stage] || '本次操作');
    const name = pause.family === 'other' ? '' : ' ' + pause.family;
    const reason = {confirmation: '设备等待确认', authentication: '设备等待登录', deadline: '回显超时'}[pause.reason] || '结果未确认';
    hint = at + name + ' · ' + (pause.ready ? '已收到提示符。请核对后解除暂停，不会重发。' :
      reason + '。请在真交互中检查回显并手动处理，后续命令已停止。');
  }
  if (pause && !pause.ready && (item.read_only || state.safetyPolicy?.global_read_only)) {
    hint = '串口已暂停。当前为只读，无法通过真交互应答。请核对设备状态与操作权限。';
    notice.querySelector('.manual-console').hidden = true;
  }
  notice.querySelector('span').textContent = hint;
  const saveBtn = panel.querySelector('.save-cfg-btn');
  if (saveBtn) saveBtn.disabled = !item.connected || pending || Boolean(pause) || !socket.connected;

  panel.querySelector('.connection-note').hidden = item.connected || state.connecting.has(path);
  panel.querySelector('.command').hidden = !item.connected || mode !== 'structured';
  panel.querySelector('.prompt').textContent = promptFor(item);
  panel.querySelector('.interrupt-btn').hidden = Boolean(pause) || !item.connected || !socket.connected || (!pending && mode !== 'xterm');
  panel.querySelector('.command .common').disabled = pending || Boolean(pause) || !socket.connected;
  const execute = panel.querySelector('button[type="submit"]');
  execute.disabled = pending || Boolean(pause) || !socket.connected;
  execute.textContent = pending ? '执行中' : '执行';
  const input = panel.querySelector('.command input');
  input.readOnly = pending || Boolean(pause);
  input.disabled = !socket.connected;
}

export function executeTerminal(path, overrideCommand = null, { confirmDangerous = false } = {}) {
  const item = state.inventory.get(path);
  if (!item?.connected || !socket.connected || item.serial_pause || state.pendingCommands[path]) return false;
  const input = $('input-' + pathToId(path));
  const command = (overrideCommand !== null ? overrideCommand : input?.value || '').trim();
  if (!command) return false;
  if (overrideCommand === null && input?.dataset.targetCommand === command) {
    notify('请输入目标 IP 地址或主机名', 'error');
    input.focus();
    return false;
  }
  if (input && overrideCommand === null) {
    delete input.dataset.targetCommand;
    input.value = '';
  }
  state.terminalHistory[path] ||= [];
  state.terminalHistory[path].push(command);
  if (state.terminalHistory[path].length > MAX_COMMAND_HISTORY) state.terminalHistory[path].shift();
  state.terminalHistoryIdx[path] = state.terminalHistory[path].length;

  appendToStructuredOnly(path, 'input', promptFor(item) + ' ' + command);
  const request_id = socket.id + ':' + (++state.commandSequence);
  lastSentCommands.set(request_id, { path, command, identity: targetIdentity(path) });
  state.pendingCommands[path] = request_id;
  updateTerminal(path);
  socket.emit('send_command', { path, command, timeout: 15, request_id, confirm_dangerous: confirmDangerous });
  return true;
}

export function forgetCommand(requestId) {
  lastSentCommands.delete(requestId);
}

export function clearPendingCommands() {
  lastSentCommands.clear();
}

export function retryPendingDangerous(requestId, approved) {
  const meta = lastSentCommands.get(requestId);
  if (!meta) return false;
  forgetCommand(requestId);
  if (!approved) return false;
  if (meta.identity !== targetIdentity(meta.path)) {
    notify('设备状态已变化，未继续发送。', 'error');
    return false;
  }
  return executeTerminal(meta.path, meta.command, { confirmDangerous: true });
}

const ANSI_STRIP_RE = /\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;
function cleanPlainText(str) {
  return String(str ?? '').replace(ANSI_STRIP_RE, '');
}

function appendToStructuredOnly(path, type, text) {
  if (!state.terminalData[path]) state.terminalData[path] = [];
  text = String(text ?? '');
  if (text.length > MAX_TERMINAL_CHARS) text = '[显示内容已截断]\n' + text.slice(-MAX_TERMINAL_CHARS + 16);
  state.terminalData[path].push({ type, text, at: new Date().toLocaleTimeString() });

  let retained = state.terminalData[path].reduce((total, entry) => total + entry.text.length, 0);
  let removed = false;
  while (state.terminalData[path].length > MAX_TERMINAL_ENTRIES || retained > MAX_TERMINAL_CHARS) {
    retained -= state.terminalData[path].shift().text.length;
    removed = true;
  }

  const body = panelFor(path)?.querySelector('.terminal-body');
  if (!body) return;
  if (removed) { fullRenderTerminal(path); return; }
  const div = document.createElement('div');
  div.className = type;
  div.textContent = cleanPlainText(text);
  body.appendChild(div);
  while (body.children.length > MAX_TERMINAL_ENTRIES) body.removeChild(body.firstChild);
  if (state.termPrefs.autoScroll) body.scrollTop = body.scrollHeight;
}

export function appendToTerminal(path, type, text) {
  appendToStructuredOnly(path, type, text);
  const rec = xterms.get(path);
  if (!rec?.term) return;
  // Avoid duplicating live-streamed output already written via terminal_raw_output
  const recentlyStreamed = type === 'output' && (Date.now() - (state.lastStreamAt[path] || 0) < 1200);
  if (!recentlyStreamed) {
    const normalized = String(text ?? '').replace(/\r?\n/g, '\r\n');
    if (type === 'error') rec.term.write(`\r\n\x1b[31m${normalized}\x1b[0m\r\n`);
    else if (type === 'output') rec.term.write(normalized);
  }
}

export function fullRenderTerminal(path) {
  const body = panelFor(path)?.querySelector('.terminal-body');
  if (body && state.terminalData[path]) {
    body.innerHTML = state.terminalData[path].map(item =>
      `<div class="${esc(item.type)}">${esc(cleanPlainText(item.text))}</div>`
    ).join('');
    if (state.termPrefs.autoScroll) body.scrollTop = body.scrollHeight;
  }
}

export function clearTerminal(path) {
  state.terminalData[path] = [];
  const body = $('body-' + pathToId(path));
  if (body) body.innerHTML = '';
  const rec = xterms.get(path);
  if (rec?.term) rec.term.clear();
}

export function exportTerminalLog(path) {
  const item = state.inventory.get(path);
  const entries = state.terminalData[path] || [];
  if (!entries.length) {
    notify('当前终端尚无会话输出可导出', 'error');
    return;
  }
  const header = [
    `# ${APP_NAME} · 终端会话日志`,
    `# 设备 ${item?.name || path} (${path}) [${vendors[item?.vendor] || 'CLI'}]`,
    `# 导出时间 ${new Date().toLocaleString()}`,
    '------------------------------------------------------------',
    '',
  ].join('\n');
  const body = entries.map(e => (e.at ? `[${e.at}] ` : '') + e.text).join('\n');
  const safeName = (item?.name || path).replace(/[^\w.-]+/g, '_');
  downloadText(`${safeName}-${timestampSlug()}.log`, header + body);
  notify(`已导出 ${item?.name || path} 会话日志`, 'success');
}

export async function saveTerminalConfig(path) {
  const item = state.inventory.get(path);
  if (!item?.connected) return;
  if (item.vendor === 'generic') {
    notify('通用设备请直接输入对应系统的保存命令');
    return;
  }
  notify(`正在保存 ${item.name} (${vendors[item.vendor] || item.vendor}) 配置…`);
  try {
    const res = await api('/api/devices/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, timeout: 30 }),
    });
    if (res.command_ok === false) notify(`${item.name} 保存报错：${res.error_line || '请查看终端'}`, 'error');
    else notify(`${item.name} 配置已保存`, 'success');
  } catch (err) {
    notify(`${item.name} 保存失败：${err.message}`, 'error');
  }
}

async function cycleDeviceEnv(path) {
  const item = state.inventory.get(path);
  if (!item) return;
  const order = ['simulator', 'lab_hw', 'prod_hw', 'full_auto'];
  const next = order[(order.indexOf(item.env || 'simulator') + 1) % order.length];
  try {
    await api('/api/inventory/' + encodeURIComponent(path) + '/safety', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ env: next, read_only: Boolean(item.read_only) }),
    });
    notify(`${item.name} 环境分级已切换为「${envLabels[next]}」`, 'success');
  } catch (err) {
    notify(err.message, 'error');
  }
}

async function toggleDeviceReadOnly(path) {
  const item = state.inventory.get(path);
  if (!item) return;
  const next = !item.read_only;
  try {
    await api('/api/inventory/' + encodeURIComponent(path) + '/safety', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ env: item.env || 'simulator', read_only: next }),
    });
    notify(`${item.name} 已${next ? '开启只读保护锁' : '解除只读保护'}`, 'success');
  } catch (err) {
    notify(err.message, 'error');
  }
}

/* ---- Right Collapsible Quick Drawer ---- */
export function renderDrawer() {
  if (!state.drawerOpen) return;
  for (const btn of document.querySelectorAll('[data-drawer-tab]')) {
    const active = btn.dataset.drawerTab === state.drawerTab;
    btn.setAttribute('aria-pressed', active);
    const pane = $('drawer-pane-' + btn.dataset.drawerTab);
    if (pane) pane.hidden = !active;
  }

  const path = activeDevice();
  const item = path ? state.inventory.get(path) : null;

  if (state.drawerTab === 'commands') {
    $('drawer-command-target').textContent = item ? item.name + ' · ' + endpoint(item, true) : '未选择';
    const vSel = $('drawer-cmd-vendor');
    if (item && Object.hasOwn(commonCommands, item.vendor) && !vSel.dataset.userPicked) {
      vSel.value = item.vendor;
    }
    renderDrawerCommands();
  } else if (state.drawerTab === 'draft') {
    $('drawer-draft-target').textContent = item ? `${item.name} (${vendorShort[item.vendor] || ''})` : '未选择设备';
  } else if (state.drawerTab === 'device') {
    const box = $('drawer-device-info');
    if (!item) {
      box.innerHTML = '<p class="muted-note">尚未激活任何终端设备。</p>';
    } else {
      box.innerHTML = [
        '<div class="kv-list">',
        `  <div class="kv-row"><span>当前设备</span><strong class="mono">${esc(item.name)}</strong></div>`,
        `  <div class="kv-row"><span>连接地址</span><strong class="mono">${esc(endpoint(item))}</strong></div>`,
        `  <div class="kv-row"><span>系统厂商</span><strong>${esc(vendors[item.vendor] || item.vendor)}</strong></div>`,
        `  <div class="kv-row"><span>安全护栏</span><strong>${esc(envLabels[item.env || 'simulator'])} ${item.read_only ? '· 只读' : ''}</strong></div>`,
        '</div>',
        '<div class="head-actions">',
        `  <button type="button" class="btn btn-primary btn-sm" id="drawer-snap-btn" ${item.connected ? '' : 'disabled'}>抓取配置快照</button>`,
        `  <button type="button" class="btn btn-ghost btn-sm" id="drawer-save-btn" ${item.connected ? '' : 'disabled'}>保存配置</button>`,
        '</div>',
      ].join('');
      $('drawer-snap-btn')?.addEventListener('click', () => bus.emit('snapshot:captureOne', { path: item.path }));
      $('drawer-save-btn')?.addEventListener('click', () => saveTerminalConfig(item.path));
    }
    bus.emit('runs:render');
  }
}

function renderDrawerCommands() {
  const vendor = $('drawer-cmd-vendor').value;
  const q = $('drawer-cmd-search').value.trim().toLowerCase();
  const baseGroups = commonCommands[vendor] || [];
  const customByCat = new Map();
  for (const c of state.customCommands) {
    if (c.vendor !== vendor) continue;
    const cat = c.category || '自定义';
    if (!customByCat.has(cat)) customByCat.set(cat, []);
    customByCat.get(cat).push([c.label, c.command]);
  }
  const allGroups = [...customByCat.entries(), ...baseGroups];
  const html = [];
  for (const [cat, items] of allGroups) {
    const matched = items.filter(([lbl, cmd]) => !q || `${cat} ${lbl} ${cmd}`.toLowerCase().includes(q));
    if (!matched.length) continue;
    html.push(`<div class="drawer-cmd-group"><h4>${esc(cat)}</h4>` +
      matched.map(([lbl, cmd]) =>
        `<div class="drawer-cmd-item">` +
        `<button type="button" class="drawer-cmd-send" data-dcmd-run="${esc(cmd)}" title="点击立即发送到当前激活终端">` +
        `<span>${esc(lbl)}</span><code class="mono">${esc(cmd)}</code></button>` +
        `</div>`
      ).join('') + `</div>`);
  }
  $('drawer-cmd-list').innerHTML = html.length ? html.join('') : '<p class="muted-note">没有匹配的命令</p>';
}

/* ---- Terminal Search & Keyboard ---- */
function toggleSearch(path) {
  if (getTermMode(path) !== 'structured') setTerminalMode(path, 'structured');
  const id = pathToId(path);
  const bar = $('search-' + id);
  if (!bar) return;
  const active = !bar.hidden;
  bar.hidden = active;
  if (!active) $('searchInput-' + id)?.focus();
  else clearSearchHighlights(path);
}

function doSearch(path) {
  const id = pathToId(path);
  const input = $('searchInput-' + id);
  const countEl = $('searchCount-' + id);
  const body = $('body-' + id);
  if (!input || !countEl || !body) return;
  const query = input.value.trim().toLowerCase();
  clearSearchHighlights(path);
  if (!query) {
    countEl.textContent = '';
    state.searchState[path] = { query: '', matches: [], current: -1 };
    return;
  }
  const matches = [];
  body.querySelectorAll('div').forEach(div => {
    if (div.textContent.toLowerCase().includes(query)) {
      div.classList.add('search-highlight');
      matches.push(div);
    }
  });
  state.searchState[path] = { query, matches, current: matches.length ? 0 : -1 };
  if (matches.length) {
    matches[0].classList.add('current');
    matches[0].scrollIntoView({ block: 'center' });
  }
  countEl.textContent = matches.length ? `1/${matches.length}` : '无结果';
}

function searchNext(path) {
  const s = state.searchState[path];
  if (!s || !s.matches.length) return;
  if (s.current >= 0 && s.current < s.matches.length) s.matches[s.current].classList.remove('current');
  s.current = (s.current + 1) % s.matches.length;
  const el = s.matches[s.current];
  el.classList.add('current');
  el.scrollIntoView({ block: 'center' });
  const countEl = $('searchCount-' + pathToId(path));
  if (countEl) countEl.textContent = `${s.current + 1}/${s.matches.length}`;
}

function clearSearchHighlights(path) {
  const body = $('body-' + pathToId(path));
  if (!body) return;
  body.querySelectorAll('.search-highlight').forEach(el => el.classList.remove('search-highlight', 'current'));
}

function handleTerminalKey(e, path) {
  const input = $('input-' + pathToId(path));
  if (!input || e.isComposing) return;
  if (e.key === 'ArrowUp') {
    e.preventDefault();
    const h = state.terminalHistory[path];
    if (!h?.length) return;
    if (state.terminalHistoryIdx[path] === undefined) state.terminalHistoryIdx[path] = h.length;
    if (state.terminalHistoryIdx[path] > 0) {
      state.terminalHistoryIdx[path]--;
      input.value = h[state.terminalHistoryIdx[path]];
    }
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    const h = state.terminalHistory[path];
    if (!h?.length) return;
    if (state.terminalHistoryIdx[path] < h.length - 1) {
      state.terminalHistoryIdx[path]++;
      input.value = h[state.terminalHistoryIdx[path]];
    } else {
      state.terminalHistoryIdx[path] = h.length;
      input.value = '';
    }
  } else if (e.key === 'c' && e.ctrlKey) {
    e.preventDefault();
    if (!socket.connected || !state.inventory.get(path)?.connected) return;
    socket.emit('send_break', { path });
    appendToStructuredOnly(path, 'input', '^C');
  } else if (e.key === 'l' && e.ctrlKey) {
    e.preventDefault();
    clearTerminal(path);
  } else if (e.key === 'f' && e.ctrlKey) {
    e.preventDefault();
    toggleSearch(path);
  }
}

/* ---- Broadcast Input Mode ---- */
export function renderBroadcastBar() {
  const connected = [...state.inventory.values()].filter(item => item.connected);
  const toggleBtn = $('broadcast-toggle');
  if (toggleBtn) toggleBtn.setAttribute('aria-pressed', state.broadcastOn);
  const bar = $('broadcast-bar');
  if (!bar) return;
  bar.hidden = !state.broadcastOn;
  if (!state.broadcastOn) return;

  for (const p of [...state.broadcastTargets]) {
    if (!state.inventory.get(p)?.connected) state.broadcastTargets.delete(p);
  }
  $('broadcast-targets').innerHTML = connected.length
    ? connected.map(item =>
        `<label class="broadcast-chip"><input type="checkbox" data-bc-path="${esc(item.path)}" ${state.broadcastTargets.has(item.path) ? 'checked' : ''}>${esc(item.name)} · ${esc(endpoint(item, true))}</label>`
      ).join('')
    : '<span class="muted-note">当前暂无已连接设备</span>';
  $('broadcast-send').disabled = !connected.length || !state.broadcastTargets.size || !socket.connected;
}

/* ---- Command Picker Modal ---- */
export function renderCommandList() {
  const path = commandTarget;
  if (!path) return;
  const item = state.inventory.get(path);
  const vendor = $('command-vendors').querySelector('input:checked').value;
  const baseGroups = commonCommands[vendor] || [];

  const customByCat = new Map();
  for (const c of state.customCommands) {
    if (c.vendor !== vendor) continue;
    const cat = c.category || '自定义';
    if (!customByCat.has(cat)) customByCat.set(cat, []);
    customByCat.get(cat).push([c.label, c.command, c.id]);
  }
  const allGroups = [...customByCat.entries(), ...baseGroups];
  const labels = new Map(allGroups.flatMap(([, choices]) => choices.map(([label, cmd]) => [cmd, label])));
  const terms = $('command-query').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const recent = vendor === item?.vendor
    ? [...new Set((state.terminalHistory[path] || []).slice().reverse())].slice(0, 5)
    : [];

  const shown = new Set();
  const sections = [];
  for (const [category, choices] of [['最近使用', recent.map(cmd => [labels.get(cmd) || '', cmd, null])], ...allGroups]) {
    const grid = document.createElement('div');
    grid.className = 'command-grid';
    for (const [label, cmd, customId] of choices) {
      const hay = [category, label, cmd].join(' ').toLowerCase();
      if (shown.has(cmd) || !terms.every(t => hay.includes(t))) continue;
      shown.add(cmd);

      const card = document.createElement('div');
      card.className = 'cmd-card';
      const needsTarget = cmd.endsWith(' ');

      const main = document.createElement('button');
      main.type = 'button';
      main.className = 'cmd-card-main';
      main.title = '点击填入命令条';
      main.innerHTML = `${label ? `<span>${esc(label)}</span>` : ''}<code>${esc(cmd + (needsTarget ? '<目标地址>' : ''))}</code>`;
      main.addEventListener('click', () => {
        if (getTermMode(path) !== 'structured') setTerminalMode(path, 'structured');
        const input = panelFor(path)?.querySelector('.command input');
        if (!input) return;
        input.value = cmd;
        input.dataset.targetCommand = needsTarget ? cmd.trim() : '';
        $('commands-dialog').close();
        input.focus();
      });
      card.append(main);

      if (!needsTarget) {
        const runBtn = document.createElement('button');
        runBtn.type = 'button';
        runBtn.className = 'icon-mini';
        runBtn.title = '直接执行此命令';
        runBtn.textContent = '▶';
        runBtn.addEventListener('click', () => {
          $('commands-dialog').close();
          executeTerminal(path, cmd);
        });
        card.append(runBtn);
      }

      if (customId) {
        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'icon-mini';
        delBtn.title = '删除自定义命令';
        delBtn.textContent = '×';
        delBtn.addEventListener('click', async () => {
          try {
            await api('/api/commands/custom/' + encodeURIComponent(customId), { method: 'DELETE' });
            state.customCommands = state.customCommands.filter(x => x.id !== customId);
            renderCommandList();
            renderDrawer();
            notify('已删除自定义命令');
          } catch (err) {
            notify(err.message, 'error');
          }
        });
        card.append(delBtn);
      }
      grid.append(card);
    }
    if (grid.childElementCount) {
      const section = document.createElement('div');
      section.className = 'command-group';
      section.innerHTML = `<h3>${esc(category)}</h3>`;
      section.append(grid);
      sections.push(section);
    }
  }
  if (!sections.length) {
    const empty = document.createElement('p');
    empty.className = 'muted-note';
    empty.textContent = '没有匹配的命令';
    sections.push(empty);
  }
  $('commands').replaceChildren(...sections);
}

export function showCommonCommands(path) {
  commandTarget = path;
  const item = state.inventory.get(path);
  const vendor = Object.hasOwn(commonCommands, item?.vendor) ? item.vendor : 'generic';
  $('commands-target').textContent = `${item?.name || path} · ${vendors[vendor]}`;
  const radio = $('command-vendors').querySelector(`input[value="${vendor}"]`);
  if (radio) radio.checked = true;
  $('command-query').value = '';
  renderCommandList();
  $('commands-dialog').showModal();
}

export function showScannedTerminals(paths) {
  for (const p of paths) {
    if (!state.openTabs.includes(p)) state.openTabs.push(p);
  }
  const target = paths.includes(activeDevice())
    ? activeDevice()
    : paths.find(p => state.panePaths.includes(p)) || paths[0];
  if (target) selectDevice(target);
}

/* ---- Draggable Splitters ---- */
function initSplitters() {
  // 1. Topology-Terminal vertical height splitter
  const topoResizer = $('topo-split-resizer');
  topoResizer.addEventListener('pointerdown', event => {
    event.preventDefault();
    topoResizer.classList.add('dragging');
    const startY = event.clientY;
    const startH = state.topoSplitHeight;
    const onMove = e => {
      state.topoSplitHeight = Math.max(150, Math.min(window.innerHeight * 0.55, startH + (e.clientY - startY)));
      $('console-topo-panel').style.height = Math.round(state.topoSplitHeight) + 'px';
      fitAllXterms();
    };
    const onUp = () => {
      topoResizer.classList.remove('dragging');
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      bus.emit('topology:renderSplit', false);
      fitAllXterms();
      saveLayout();
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  });

  // 2. 2-pane split divider (left-right or top-bottom)
  const paneDivider = $('pane-divider');
  paneDivider.addEventListener('pointerdown', event => {
    event.preventDefault();
    const stage = $('panes-stage');
    const rect = stage.getBoundingClientRect();
    paneDivider.classList.add('dragging');
    const isH = state.layoutMode === 'split-h';
    const onMove = e => {
      const ratio = isH
        ? (e.clientX - rect.left) / Math.max(rect.width, 1)
        : (e.clientY - rect.top) / Math.max(rect.height, 1);
      state.splitRatio = Math.max(0.22, Math.min(0.78, ratio));
      const pct = (state.splitRatio * 100).toFixed(2) + '%';
      stage.style.setProperty('--split-a', pct);
      fitAllXterms();
    };
    const onUp = () => {
      paneDivider.classList.remove('dragging');
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      fitAllXterms();
      saveLayout();
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  });
}

export function initTerminals() {
  for (let index = 0; index < 4; index++) {
    const root = document.createElement('section');
    root.className = 'slot';
    root.setAttribute('aria-label', `第 ${index + 1} 个终端`);

    const pick = document.createElement('select');
    pick.setAttribute('aria-label', `第 ${index + 1} 个终端设备`);
    pick.addEventListener('change', () => assignPane(index, pick.value));

    const empty = $('empty-terminal').content.firstElementChild.cloneNode(true);
    empty.querySelector('.pane-expand').addEventListener('click', () => toggleMaximizePane(index));

    root.addEventListener('pointerdown', () => activatePane(index));
    root.addEventListener('focusin', () => activatePane(index));
    $('terminals').append(root);
    panes.push({ index, root, pick, empty });
  }

  // Layout buttons
  for (const btn of document.querySelectorAll('[data-layout-mode]')) {
    btn.addEventListener('click', () => setLayoutMode(btn.dataset.layoutMode));
  }

  // Topology-Terminal split-link toggle
  $('topo-split-toggle').addEventListener('click', () => toggleTopoSplit());
  $('split-topo-close').addEventListener('click', () => toggleTopoSplit(false));
  $('split-topo-fit').addEventListener('click', () => bus.emit('topology:renderSplit', true));
  $('split-topo-full').addEventListener('click', () => bus.emit('view:show', 'topology-view'));
  $('split-topo-refresh').addEventListener('click', () => bus.emit('topology:refreshTelemetry'));

  // Right quick drawer
  $('drawer-toggle').addEventListener('click', () => toggleDrawer());
  $('drawer-close').addEventListener('click', () => toggleDrawer(false));
  for (const btn of document.querySelectorAll('[data-drawer-tab]')) {
    btn.addEventListener('click', () => {
      state.drawerTab = btn.dataset.drawerTab;
      renderDrawer();
    });
  }
  $('drawer-cmd-vendor').addEventListener('change', () => {
    $('drawer-cmd-vendor').dataset.userPicked = '1';
    renderDrawerCommands();
  });
  $('drawer-cmd-search').addEventListener('input', renderDrawerCommands);
  $('drawer-cmd-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-dcmd-run]');
    if (!btn) return;
    const cmd = btn.dataset.dcmdRun;
    const path = activeDevice();
    if (!path || !state.inventory.get(path)?.connected) {
      notify('请先连接一台设备后再发送快捷命令', 'error');
      return;
    }
    if (cmd.endsWith(' ')) {
      setTerminalMode(path, 'structured');
      const ipt = $('input-' + pathToId(path));
      if (ipt) { ipt.value = cmd; ipt.focus(); }
    } else {
      executeTerminal(path, cmd);
    }
  });
  $('drawer-custom-cmd-form').addEventListener('submit', async event => {
    event.preventDefault();
    const vendor = $('drawer-cmd-vendor').value;
    const label = $('drawer-cc-label').value.trim();
    const command = $('drawer-cc-cmd').value.trim();
    if (!label || !command) return;
    try {
      const res = await api('/api/commands/custom', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vendor, category: '自定义', label, command }),
      });
      state.customCommands.push(res.item);
      $('drawer-cc-label').value = '';
      $('drawer-cc-cmd').value = '';
      renderDrawerCommands();
      notify('已保存自定义命令', 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  });

  // Multi-line Draft runner
  $('draft-mode-cmd').addEventListener('click', () => {
    draftMode = 'commands';
    $('draft-mode-cmd').setAttribute('aria-pressed', 'true');
    $('draft-mode-cfg').setAttribute('aria-pressed', 'false');
  });
  $('draft-mode-cfg').addEventListener('click', () => {
    draftMode = 'config';
    $('draft-mode-cmd').setAttribute('aria-pressed', 'false');
    $('draft-mode-cfg').setAttribute('aria-pressed', 'true');
  });
  $('drawer-draft-clear').addEventListener('click', () => { $('drawer-draft-text').value = ''; });
  $('drawer-draft-run').addEventListener('click', async () => {
    const path = activeDevice();
    if (!path || !state.inventory.get(path)?.connected) {
      notify('请先激活并连接一台目标设备', 'error');
      return;
    }
    const lines = $('drawer-draft-text').value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    if (!lines.length) { notify('请先粘贴或输入至少一行命令', 'error'); return; }
    const url = draftMode === 'config' ? '/api/devices/config' : '/api/devices/commands';
    const runDraft = async (confirmDangerous = false) => {
      const btn = $('drawer-draft-run');
      btn.disabled = true;
      try {
        await api(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path, commands: lines, timeout: 15, confirm_dangerous: confirmDangerous }),
        });
        notify(`已下发 ${lines.length} 行草稿到 ${state.deviceNames[path] || path}`, 'success');
      } catch (err) {
        if (err.code === 'DANGEROUS_CONFIRM_REQUIRED' && !confirmDangerous) {
          const ok = await requestDangerousConfirm({ ...err.data, path });
          if (ok) return runDraft(true);
          return;
        }
        notify(err.message, 'error');
      } finally {
        btn.disabled = false;
      }
    };
    runDraft(false);
  });

  // Session Tabs interactions
  $('session-tabs').addEventListener('keydown', event => {
    if (event.target.matches('[data-tab-path]') && ['Enter', ' '].includes(event.key)) {
      event.preventDefault();
      selectDevice(event.target.dataset.tabPath);
    }
  });
  $('session-tabs').addEventListener('click', event => {
    const closeBtn = event.target.closest('button[data-tab-close]');
    if (closeBtn) {
      event.stopPropagation();
      closeTab(closeBtn.dataset.tabClose);
      return;
    }
    const tab = event.target.closest('[data-tab-path]');
    if (tab) selectDevice(tab.dataset.tabPath);
  });
  $('tab-add-list').addEventListener('click', event => {
    const btn = event.target.closest('button[data-tab-add]');
    if (!btn) return;
    $('tab-add-menu').open = false;
    selectDevice(btn.dataset.tabAdd);
  });

  // Broadcast bar
  $('broadcast-toggle').addEventListener('click', () => {
    state.broadcastOn = !state.broadcastOn;
    state.broadcastTargets.clear();
    const path = activeDevice();
    if (state.broadcastOn && state.inventory.get(path)?.connected) state.broadcastTargets.add(path);
    renderBroadcastBar();
    if (state.broadcastOn) $('broadcast-input').focus();
    fitAllXterms();
  });
  $('broadcast-close').addEventListener('click', () => {
    state.broadcastOn = false;
    renderBroadcastBar();
    fitAllXterms();
  });
  $('broadcast-targets').addEventListener('change', event => {
    const cb = event.target.closest('input[data-bc-path]');
    if (!cb) return;
    if (cb.checked) state.broadcastTargets.add(cb.dataset.bcPath);
    else state.broadcastTargets.delete(cb.dataset.bcPath);
    $('broadcast-send').disabled = !state.broadcastTargets.size || !socket.connected;
  });
  $('broadcast-form').addEventListener('submit', async event => {
    event.preventDefault();
    const cmd = $('broadcast-input').value.trim();
    if (!cmd) return;
    const targets = [...state.broadcastTargets].filter(p => state.inventory.get(p)?.connected);
    if (!targets.length) { notify('请先勾选至少一台已连接设备', 'error'); return; }
    if (targets.some(path => state.pendingCommands[path])) {
      notify('有目标设备正在执行命令，请等待本次执行结束。', 'info');
      return;
    }
    if (targets.length > 1 && !await reviewAction({
      title: '核对广播目标', description: '同一条命令将发送到以下终端。', paths: targets,
      commands: [cmd], action: '确认广播',
    })) return;
    let sent = 0;
    for (const p of targets) {
      if (!panelFor(p)) addTerminal(p);
      if (executeTerminal(p, cmd)) sent++;
    }
    if (sent) $('broadcast-input').value = '';
    notify(`已提交 ${sent}/${targets.length} 台，执行结果请查看记录。`, sent === targets.length ? 'info' : 'error');
  });

  // Save all connected devices (multi-vendor VRP / Comware / IOS / RGOS)
  $('save-all-btn').addEventListener('click', async () => {
    const online = [...state.inventory.values()].filter(d => d.connected && d.vendor !== 'generic');
    if (!online.length) { notify('当前没有支持一键保存的在线设备', 'error'); return; }
    if (!await reviewAction({
      title: '保存设备配置', description: '将以下设备的运行配置写入启动配置。',
      paths: online.map(item => item.path), action: '确认保存',
    })) return;
    $('save-all-btn').disabled = true;
    $('save-all-btn').setAttribute('aria-busy', 'true');
    notify(`正在保存 ${online.length} 台设备配置…`);
    const results = await Promise.allSettled(online.map(d =>
      api('/api/devices/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: d.path, timeout: 30 }),
      })
    ));
    const ok = results.filter(r => r.status === 'fulfilled' && r.value.command_ok !== false).length;
    $('save-all-btn').removeAttribute('aria-busy');
    bus.emit('devices:render');
    notify(`全部保存完成：${ok}/${online.length} 台成功`, ok === online.length ? 'success' : 'error');
  });

  // Delegated clicks inside terminal grid
  $('terminals').addEventListener('click', event => {
    const quick = event.target.closest('button[data-quick-open]');
    if (quick) {
      const targetPath = quick.dataset.quickOpen;
      const slotEl = quick.closest('.slot');
      const idx = panes.findIndex(p => p.root === slotEl);
      if (idx !== -1) assignPane(idx, targetPath);
      else selectDevice(targetPath);
      if (!state.inventory.get(targetPath)?.connected) connectDevice(targetPath);
      return;
    }
    const button = event.target.closest('button');
    const panel = button?.closest('.terminal-panel');
    const path = panel?.dataset.path;
    if (!button || !path) return;
    const slotEl = button.closest('.slot');
    const paneIndex = panes.findIndex(p => p.root === slotEl);

    if (button.matches('.terminal-link, .quick-conn-btn')) {
      if (state.inventory.get(path)?.connected && socket.connected && button.matches('.terminal-link')) {
        socket.emit('disconnect_device', { path });
      } else {
        connectDevice(path);
      }
    } else if (button.matches('.resume-console')) {
      const pause = state.inventory.get(path)?.serial_pause;
      if (!pause?.ready || !socket.connected) return;
      button.disabled = true;
      serialRequest('resume_serial', { path, pause_id: pause.id }, (err, res) => {
        if (err || !res?.success) notify(res?.error || '未确认解除结果，请刷新设备状态。', 'error');
        else notify('已解除暂停。请核对当前配置，仅补发未完成部分。', 'success');
        updateTerminal(path);
      });
    } else if (button.matches('.mode-xterm-btn, .manual-console')) {
      setTerminalMode(path, 'xterm');
    } else if (button.matches('.mode-struct-btn')) {
      setTerminalMode(path, 'structured');
    } else if (button.matches('.save-cfg-btn')) {
      saveTerminalConfig(path);
    } else if (button.matches('.env-cycle-btn')) {
      cycleDeviceEnv(path);
    } else if (button.matches('.ro-toggle-btn')) {
      toggleDeviceReadOnly(path);
    } else if (button.matches('.font-dec-btn')) {
      state.termPrefs.fontSize = Math.max(12, state.termPrefs.fontSize - 1);
      saveTermPrefs();
    } else if (button.matches('.font-inc-btn')) {
      state.termPrefs.fontSize = Math.min(18, state.termPrefs.fontSize + 1);
      saveTermPrefs();
    } else if (button.matches('.maximize-btn') && paneIndex !== -1) {
      toggleMaximizePane(paneIndex);
    } else if (button.matches('.export-log-btn')) {
      exportTerminalLog(path);
    } else if (button.matches('.snap-now-btn')) {
      bus.emit('snapshot:captureOne', { path });
    } else if (button.matches('.clear-icon')) {
      clearTerminal(path);
    } else if (button.matches('.search-icon, .close-search')) {
      toggleSearch(path);
    } else if (button.matches('.interrupt-btn') && socket.connected) {
      socket.emit('send_break', { path });
    } else if (button.matches('.rename-icon')) {
      renamePath = path;
      $('rename-name').value = state.deviceNames[path] || path;
      $('rename-dialog').showModal();
    } else if (button.matches('.common')) {
      showCommonCommands(path);
    }
    const menu = button.closest('.terminal-menu');
    if (menu) menu.open = false;
  });

  // Escape exits maximized terminal
  document.addEventListener('keydown', event => {
    if (!event.defaultPrevented && event.key === 'Escape' && state.maximizedPane !== -1 && !document.querySelector('dialog[open]')) {
      state.maximizedPane = -1;
      renderPanes();
    }
  });

  // Rename dialog
  $('cancel-rename').addEventListener('click', () => $('rename-dialog').close());
  $('rename-form').addEventListener('submit', event => {
    event.preventDefault();
    const name = $('rename-name').value.trim();
    if (!name || !socket.connected || !renamePath) return;
    socket.emit('rename_device', { path: renamePath, name });
    $('rename-dialog').close();
  });

  // Command picker modal
  $('command-vendors').addEventListener('change', renderCommandList);
  $('command-query').addEventListener('input', renderCommandList);
  $('command-query').addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') { event.preventDefault(); $('commands-dialog').close(); return; }
    if (event.key === 'Enter') {
      event.preventDefault();
      const matches = $('commands').querySelectorAll('.cmd-card-main');
      if (matches.length === 1) matches[0].click();
    }
  });
  $('custom-cmd-form').addEventListener('submit', async event => {
    event.preventDefault();
    const vendor = $('command-vendors').querySelector('input:checked').value;
    const category = $('custom-cmd-category').value.trim() || '自定义';
    const label = $('custom-cmd-label').value.trim();
    const command = $('custom-cmd-value').value.trim();
    if (!label || !command) return;
    try {
      const res = await api('/api/commands/custom', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vendor, category, label, command }),
      });
      state.customCommands.push(res.item);
      $('custom-cmd-label').value = '';
      $('custom-cmd-value').value = '';
      renderCommandList();
      renderDrawer();
      notify('已保存自定义命令', 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  });

  // Terminal Display Preferences dialog
  $('open-term-prefs').addEventListener('click', () => {
    $('pref-font-size').value = state.termPrefs.fontSize;
    $('pref-font-size-val').textContent = state.termPrefs.fontSize + 'px';
    $('pref-line-height').value = state.termPrefs.lineHeight;
    $('pref-line-height-val').textContent = state.termPrefs.lineHeight.toFixed(2);
    $('pref-auto-scroll').checked = state.termPrefs.autoScroll;
    $('term-prefs-dialog').showModal();
  });
  $('pref-font-size').addEventListener('input', event => {
    state.termPrefs.fontSize = Number(event.target.value);
    $('pref-font-size-val').textContent = state.termPrefs.fontSize + 'px';
    saveTermPrefs();
  });
  $('pref-line-height').addEventListener('input', event => {
    state.termPrefs.lineHeight = Number(event.target.value);
    $('pref-line-height-val').textContent = state.termPrefs.lineHeight.toFixed(2);
    saveTermPrefs();
  });
  $('pref-auto-scroll').addEventListener('change', event => {
    state.termPrefs.autoScroll = event.target.checked;
    saveTermPrefs();
  });

  initSplitters();

  // Sync xterm options when font preferences change
  bus.on('termPrefs:changed', prefs => {
    for (const rec of xterms.values()) {
      if (rec?.term) {
        rec.term.options.fontSize = prefs.fontSize;
        rec.term.options.lineHeight = Math.min(1.55, prefs.lineHeight);
      }
    }
    fitAllXterms();
  });

  bus.on('device:select', selectDevice);
  bus.on('device:connect', connectDevice);
  bus.on('terminals:render', renderPanes);
  bus.on('terminals:fit', fitAllXterms);
  bus.on('customCommands:render', () => {
    if ($('commands-dialog').open) renderCommandList();
    if (state.drawerOpen) renderDrawer();
  });
}
