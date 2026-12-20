/* Local serial discovery. Listing a port never opens it or writes to the inventory. */
import { $, api, bus, esc, state, vendors } from './core.js';
import { openSerialDeviceDialog } from './inventory.js';

let probing = false;

// Both entry points use the same serial bus. A second click must not open a port twice.
export async function probeConsoles(options) {
  if (probing) throw new Error('正在探测串口，请等待本次探测完成。');
  probing = true;
  try {
    return await api('/api/onboarding/probe_serial', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ baud_rates: [9600, 115200], ...options }),
    });
  } finally {
    probing = false;
  }
}

function registeredPort(port) {
  const matches = [...state.inventory.values()].filter(item => item.transport === 'serial' &&
    item.serial_port?.toUpperCase() === port.toUpperCase());
  return matches.find(item => item.connected) || matches[0];
}

export function initConsoleScan() {
  const dialog = $('scan-dialog');
  const network = $('scan-form');
  const header = network.querySelector('.dlg-head');
  const hint = header.querySelector('p');
  const networkHint = hint.textContent;
  // Keep serial actions outside the form so the network IP/port constraints never apply.
  dialog.prepend(header);
  header.insertAdjacentHTML('beforeend', `
    <div class="seg-group scan-modes" role="group" aria-label="扫描方式">
      <button type="button" class="seg-btn" id="scan-network" aria-pressed="true" aria-controls="scan-form">模拟器端口</button>
      <button type="button" class="seg-btn" id="scan-console" aria-pressed="false" aria-controls="console-scan-pane">Console 串口</button>
    </div>`);
  dialog.insertAdjacentHTML('beforeend', `
    <section id="console-scan-pane" hidden aria-label="Console 串口自动扫描">
      <div class="dlg-body form-stack">
        <div class="serial-heading">
          <strong id="serial-total">本机串口</strong>
          <button type="button" class="link-btn" id="serial-reload">刷新列表</button>
        </div>
        <div id="serial-results" aria-live="polite"></div>
        <p class="muted-note">探测会向工作台未连接的本机串口发送回车，依次尝试 9600 和 115200 波特率。请先确认这些端口可用于 Console。</p>
        <label class="check-label"><input type="checkbox" id="serial-register">将有响应的设备加入资产（真机实验、只读）</label>
        <p class="form-error" id="serial-scan-error" role="alert" hidden></p>
      </div>
      <div class="dlg-foot">
        <button type="button" class="btn btn-ghost" id="serial-close">关闭</button>
        <button type="button" class="btn btn-primary" id="serial-probe" disabled>开始探测</button>
      </div>
    </section>`);

  const pane = $('console-scan-pane');
  const results = $('serial-results');
  const error = $('serial-scan-error');
  const probe = $('serial-probe');
  const refresh = $('serial-reload');
  const register = $('serial-register');
  let ports = [];
  let running = false;
  let requestId = 0;
  let keepResults = false;

  function render(summary) {
    $('serial-total').textContent = summary;
    results.innerHTML = ports.map((p, index) => {
      const saved = registeredPort(p.serial_port);
      const info = p.responsive
        ? [p.hostname, vendors[p.vendor] || '通用', p.baud_rate].filter(Boolean).join(' · ')
        : p.bluetooth ? '蓝牙虚拟串口，请核对 USB 转串口设备' : p.description || p.serial_port;
      const status = saved?.connected ? '已连接，已跳过' : p.error || (p.responsive ? '已响应' :
        p.responsive === false ? '无响应' : saved ? '已登记' : '待探测');
      return `<div class="serial-row">
        <div><strong class="mono">${esc(p.serial_port)}</strong>
          <span class="tag ${p.responsive ? 'tag-ok' : p.error ? 'tag-warn' : ''}">${esc(status)}</span>
          <p class="muted-note">${esc(info)}</p>
        </div>
        <div>${saved ? `<button type="button" class="link-btn" data-port-index="${index}">打开终端</button>` : ''}
        <button type="button" class="link-btn" data-add="1" data-port-index="${index}">${saved ? '同口新增' : '添加设备'}</button></div>
      </div>`;
    }).join('');
    if (!ports.length) results.textContent = '未发现本机串口。插入 USB-Console 线后刷新列表。';
    probe.disabled = !ports.some(p => !registeredPort(p.serial_port)?.connected);
  }

  async function listPorts() {
    if (running) return;
    keepResults = false;
    const id = ++requestId;
    probe.disabled = refresh.disabled = true;
    probe.textContent = '开始探测';
    error.hidden = true;
    $('serial-total').textContent = '本机串口';
    results.textContent = '正在读取串口列表…';
    try {
      const data = await api('/api/serial/ports');
      if (id !== requestId) return;
      if (data.note) throw new Error(data.note);
      ports = data.ports.map(p => ({ serial_port: p.device, description: p.description, bluetooth: p.bluetooth }));
      render(`本机串口 · ${ports.length}`);
    } catch (err) {
      if (id !== requestId) return;
      results.textContent = '';
      error.hidden = false;
      error.textContent = '无法读取串口列表，' + err.message;
    } finally {
      if (id === requestId) refresh.disabled = false;
    }
  }

  function selectMode(serial) {
    network.hidden = serial;
    pane.hidden = !serial;
    $('scan-network').setAttribute('aria-pressed', !serial);
    $('scan-console').setAttribute('aria-pressed', serial);
    hint.textContent = serial ? '自动列出串口，探测后识别厂商和波特率。' : networkHint;
    if (serial && !running && !keepResults) listPorts();
  }
  $('scan-network').addEventListener('click', () => selectMode(false));
  $('scan-console').addEventListener('click', () => {
    if (pane.hidden) selectMode(true);
  });
  $('serial-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    ++requestId;
    selectMode(false);
    if (!running) { register.checked = false; keepResults = false; }
  });
  refresh.addEventListener('click', listPorts);
  probe.addEventListener('click', async () => {
    if (running) return;
    const auto = register.checked;
    running = true;
    error.hidden = true;
    probe.disabled = refresh.disabled = register.disabled = true;
    probe.textContent = '探测中…';
    results.textContent = '正在探测串口，关闭窗口不会中断本次探测。';
    try {
      const res = await probeConsoles({ auto_register: auto, env: 'lab_hw', read_only: true });
      const detected = new Map(res.probed.map(p => [p.serial_port, p]));
      const busy = ports.filter(p => !detected.has(p.serial_port) && registeredPort(p.serial_port)?.connected);
      ports = [...res.probed, ...busy];
      const count = res.probed.filter(p => p.responsive).length;
      render(`探测 ${res.probed.length} 个 · 响应 ${count} 个` + (auto ? ` · 新增 ${res.registered} 台` : ''));
      if (auto && count > res.registered && res.probed.some(p => p.responsive && !registeredPort(p.serial_port))) {
        error.hidden = false;
        error.textContent = '未新增设备。请检查该串口是否已登记，或手动添加设备。';
      }
    } catch (err) {
      results.textContent = '';
      error.hidden = false;
      error.textContent = err.message;
      probe.disabled = false;
    } finally {
      keepResults = true;
      running = false;
      probe.textContent = '重新探测';
      register.checked = false;
      refresh.disabled = register.disabled = false;
    }
  });
  results.addEventListener('click', event => {
    const button = event.target.closest('[data-port-index]');
    if (!button || running) return;
    const port = ports[Number(button.dataset.portIndex)];
    const item = registeredPort(port.serial_port);
    dialog.close();
    if (item && button.dataset.add) openSerialDeviceDialog({ ...port, vendor: port.vendor || item.vendor, baud_rate: port.baud_rate || item.baud_rate, serial_encoding: item.serial_encoding, hostname: '' });
    else if (item) bus.emit('device:select', item.path);
    else openSerialDeviceDialog(port);
  });
}
