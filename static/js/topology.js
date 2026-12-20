/* Interactive Topology Simulation Studio: Free Editor (Nodes/Links/Zones), LLDP/CDP Discovery, Live Telemetry Overlays, AI Halo, Path Trace Animation, Ping & Guarded Link Fault Simulation, plus Embedded Console Split-Link Mode. */
import {
  $, state, activeDevice, bus, esc, isLocalTopologyConsole, api, notify, downloadText,
  timestampSlug, requestDangerousConfirm, vendors,
} from './core.js';

let zoom = 1;
let panX = 0;
let panY = 0;
let splitZoom = 0.85;
let splitPanX = 0;
let splitPanY = 0;

let editMode = false;
let simPanelOpen = false;
let linkToolActive = false;
let linkSourceIdx = -1;

let showLabels = true;
let showIps = true;
let showStatus = true;
let showOspf = true;

let selectedNodeIdx = -1;
let selectedEdgeIdx = -1;
let selectedZoneIdx = -1;
let activeTrace = null; // { node_ids: [...], hops: [...], target_ip }

let cachedNodes = [];
let cachedPoints = [];
let cachedEdges = [];
let cachedZones = [];

const ZONE_PALETTES = {
  blue: { fill: 'rgba(0, 94, 235, 0.07)', stroke: '#3b82f6', text: '#005eeb' },
  green: { fill: 'rgba(103, 194, 58, 0.08)', stroke: '#22c55e', text: '#15803d' },
  amber: { fill: 'rgba(230, 162, 60, 0.09)', stroke: '#f59e0b', text: '#b45309' },
  purple: { fill: 'rgba(124, 58, 237, 0.07)', stroke: '#8b5cf6', text: '#6d28d9' },
};

/* ---- Crisp Professional Network SVG Glyphs ---- */
function roleIconMeta(model = '') {
  const m = String(model).toLowerCase();
  if (m.includes('fw') || m.includes('usg') || m.includes('asa') || m.includes('firewall')) {
    return {
      color: '#d97706',
      svg: '<path d="M-8,-6 L8,-6 L8,6 L-8,6 Z" fill="none" stroke="currentColor" stroke-width="1.6"/>' +
           '<path d="M-8,-2 L8,-2 M-8,2 L8,2 M-2,-6 L-2,-2 M3,-2 L3,2 M-3,2 L-3,6" stroke="currentColor" stroke-width="1.3"/>',
    };
  }
  if (m.includes('l3') || m.includes('core')) {
    return {
      color: '#0284c7',
      svg: '<rect x="-8" y="-7" width="16" height="14" rx="2" fill="none" stroke="currentColor" stroke-width="1.6"/>' +
           '<circle cx="0" cy="0" r="3" fill="none" stroke="currentColor" stroke-width="1.3"/>' +
           '<path d="M-6,0 L-3,0 M3,0 L6,0 M0,-5 L0,-3 M0,3 L0,5" stroke="currentColor" stroke-width="1.3"/>',
    };
  }
  if (m.includes('sw') || m.includes('ce') || m.includes('s57') || m.includes('s37') || m.includes('switch')) {
    return {
      color: '#0891b2',
      svg: '<rect x="-8" y="-6" width="16" height="12" rx="2" fill="none" stroke="currentColor" stroke-width="1.6"/>' +
           '<path d="M-5,-2 L5,-2 M3,-4 L5,-2 L3,0 M5,2 L-5,2 M-3,0 L-5,2 L-3,4" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
    };
  }
  if (m.includes('ac') || m.includes('wlan')) {
    return {
      color: '#0d9488',
      svg: '<path d="M-6,2 A7,7 0 0 1 6,2 M-3.5,4 A4,4 0 0 1 3.5,4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>' +
           '<circle cx="0" cy="6" r="1.4" fill="currentColor"/>',
    };
  }
  if (m.includes('server')) {
    return {
      color: '#4f46e5',
      svg: '<rect x="-6" y="-8" width="12" height="16" rx="2" fill="none" stroke="currentColor" stroke-width="1.5"/>' +
           '<line x1="-3" y1="-3" x2="3" y2="-3" stroke="currentColor" stroke-width="1.4"/><line x1="-3" y1="1" x2="3" y2="1" stroke="currentColor" stroke-width="1.4"/>' +
           '<circle cx="0" cy="5" r="1" fill="currentColor"/>',
    };
  }
  if (m.includes('pc') || m.includes('client') || m.includes('host')) {
    return {
      color: '#64748b',
      svg: '<rect x="-8" y="-6" width="16" height="10" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.5"/>' +
           '<path d="M-3,7 L3,7 M0,4 L0,7" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
    };
  }
  if (m.includes('cloud')) {
    return {
      color: '#7c3aed',
      svg: '<path d="M-5,5 L5,5 A4,4 0 0 0 5,-2 A5,5 0 0 0 -4,-3 A4,4 0 0 0 -5,5 Z" fill="none" stroke="currentColor" stroke-width="1.5"/>',
    };
  }
  // Router default
  return {
    color: '#005eeb',
    svg: '<circle cx="0" cy="0" r="8" fill="none" stroke="currentColor" stroke-width="1.6"/>' +
         '<path d="M-4,-4 L4,4 M4,-4 L-4,4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
  };
}

function nodeDevicePath(node) {
  if (!node) return '';
  if (node.path && state.inventory.has(node.path)) return node.path;
  if (isLocalTopologyConsole(node)) return '127.0.0.1:' + node.port;
  // Also fallback match by device name
  for (const inv of state.inventory.values()) {
    if (inv.name === node.name) return inv.path;
  }
  return node.path || '';
}

function ensureEditableGraph() {
  if (!state.topology || typeof state.topology !== 'object') state.topology = {};
  if (!Array.isArray(state.topology.devices)) state.topology.devices = [];
  if (!Array.isArray(state.topology.links)) state.topology.links = [];
  if (!state.topology.graph || typeof state.topology.graph !== 'object') {
    state.topology.graph = { positions: {}, links: [], zones: [] };
  }
  if (!state.topology.graph.positions) state.topology.graph.positions = {};
  if (!Array.isArray(state.topology.graph.links)) state.topology.graph.links = [];
  if (!Array.isArray(state.topology.graph.zones)) state.topology.graph.zones = [];
}

let persistTimer = null;
let saving = null;
let pendingGraph = null;

export function acceptTopology(data, fit = true) {
  // Socket.IO also echoes this browser's saves. Never replace a more recent local edit.
  if (pendingGraph || saving) return;
  state.topology = data;
  $('graph-save-state').textContent = '';
  renderTopology(fit);
}

export async function flushTopology() {
  clearTimeout(persistTimer);
  if (saving) await saving;
  if (!pendingGraph) return true;
  if (saving) return saving;
  const graph = pendingGraph;
  const status = $('graph-save-state');
  status.textContent = '正在保存…';
  saving = api('/api/topology', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: graph.body,
  }).then(() => {
    if (pendingGraph === graph) {
      pendingGraph = null;
      status.textContent = '已保存';
    }
    return true;
  }).catch(err => {
    status.textContent = '保存失败，请重试';
    notify('拓扑保存失败，' + err.message, 'error');
    return false;
  }).finally(() => { saving = null; });
  return saving;
}

async function persistTopology(immediate = false) {
  ensureEditableGraph();
  // Sync current cachedPoints back to graph.positions
  const pos = {};
  cachedNodes.forEach((n, i) => {
    if (n.id && cachedPoints[i]) pos[n.id] = [Math.round(cachedPoints[i][0] * 10) / 10, Math.round(cachedPoints[i][1] * 10) / 10];
  });
  state.topology.graph.positions = pos;
  state.topology.graph.zones = cachedZones;
  state.topology.filename ||= 'custom-topology.json';

  pendingGraph = { body: JSON.stringify(state.topology) };
  $('graph-save-state').textContent = '待保存';
  clearTimeout(persistTimer);
  if (immediate) return flushTopology();
  persistTimer = setTimeout(flushTopology, 450);
}

function computePoints(nodes, saved, width, height) {
  const pts = [];
  const missingIdx = [];
  nodes.forEach((node, idx) => {
    const p = saved?.[node.id];
    if (Array.isArray(p) && p.length === 2 && Number.isFinite(p[0]) && Number.isFinite(p[1])) {
      pts[idx] = [p[0], p[1]];
    } else {
      missingIdx.push(idx);
    }
  });
  // Normalize large eNSP coordinates if all nodes come from raw .topo and haven't been positioned inside reasonable bounds
  if (missingIdx.length === 0 && nodes.length > 1) {
    const xs = pts.map(p => p[0]);
    const ys = pts.map(p => p[1]);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(...ys), maxY = Math.max(...ys);
    if (maxX - minX > 3000 || maxY - minY > 3000 || minX < -500 || minY < -500) {
      const spanX = Math.max(maxX - minX, 1);
      const spanY = Math.max(maxY - minY, 1);
      const scale = Math.min(2.5, (width - 200) / spanX, (height - 160) / spanY);
      return pts.map(([x, y]) => [
        width / 2 + (x - (minX + maxX) / 2) * scale,
        height / 2 + (y - (minY + maxY) / 2) * scale,
      ]);
    }
  }
  const rx = Math.min(width * 0.34, 340);
  const ry = Math.min(height * 0.32, 200);
  missingIdx.forEach((idx, k) => {
    if (nodes.length === 1) pts[idx] = [width / 2, height / 2];
    else {
      const angle = (Math.PI * 2 * k) / Math.max(missingIdx.length, 1) - Math.PI / 2;
      pts[idx] = [width / 2 + Math.cos(angle) * rx, height / 2 + Math.sin(angle) * ry];
    }
  });
  return pts;
}

export function renderProMap(target, topology) {
  const nodes = Array.isArray(topology?.devices) ? topology.devices : [];
  const links = Array.isArray(topology?.links) ? topology.links : [];
  if (!nodes.length) {
    target.innerHTML = '<div class="empty-state compact"><p>当前沙箱没有设备</p><span class="muted-note">请确认 Pro 沙箱已启动并包含节点，或点击「刷新沙箱」重新拉取。</span></div>';
    return;
  }
  const points = computePoints(nodes, {}, 720, 340);
  const byId = new Map(nodes.map((n, i) => [n.node_id, i]));
  const lines = links.map(link => {
    const a = points[byId.get(link.left_device_id)], b = points[byId.get(link.right_device_id)];
    if (!a || !b) return '';
    return '<line class="pro-map-wire" x1="' + a[0] + '" y1="' + a[1] + '" x2="' + b[0] + '" y2="' + b[1] + '"><title>' +
      esc(String(link.left_if_id ?? '') + ' ↔ ' + String(link.right_if_id ?? '')) + '</title></line>';
  });
  const labels = nodes.map((node, i) => {
    const [x, y] = points[i], icon = roleIconMeta(node.model);
    const inv = state.inventory.get(node.path);
    const online = Boolean(inv?.connected);
    const name = inv?.name || node.name || node.path;
    return '<g class="pro-map-node' + (online ? ' is-online' : '') + '" data-pro-node-path="' + esc(node.path) + '" transform="translate(' + x + ' ' + y + ')">' +
      '<title>' + esc(name + ' · ' + node.path + (online ? '（在线，点击打开终端）' : '（点击接入终端）')) + '</title>' +
      '<rect class="pro-map-card" x="-44" y="-22" width="88" height="44" rx="10"/>' +
      '<g transform="translate(-22 0)" color="' + icon.color + '">' + icon.svg + '</g>' +
      '<circle class="pro-map-dot' + (online ? ' on' : '') + '" cx="34" cy="-12" r="4"/>' +
      '<text class="pro-map-name" x="6" y="-2" text-anchor="middle">' + esc(name.length > 9 ? name.slice(0, 8) + '…' : name) + '</text>' +
      '<text class="pro-map-model" x="6" y="12" text-anchor="middle">' + esc(String(node.model || 'VRP').slice(0, 10)) + '</text>' +
      '</g>';
  });
  target.innerHTML = '<svg class="pro-map-svg" viewBox="0 0 720 340" width="100%" role="img" aria-label="Pro 沙箱设备与链路">' +
    lines.join('') + labels.join('') + '</svg>';
}


function computeEdges(nodes, graph, links) {
  const byId = new Map(), byName = new Map();
  nodes.forEach((node, index) => {
    if (node.id != null && !byId.has(node.id)) byId.set(node.id, index);
    if (!byName.has(node.name)) byName.set(node.name, index);
  });
  const edges = Array.isArray(graph?.links) ? graph.links.flatMap((item, rawIdx) => {
    const source = byId.get(item?.source), target = byId.get(item?.target);
    if (source === undefined || target === undefined || source === target) return [];
    return [{
      rawIdx,
      source,
      target,
      sourcePort: item.source_port || '',
      targetPort: item.target_port || '',
      sourceIp: item.source_ip || '',
      targetIp: item.target_ip || '',
      status: item.status || 'unknown',
    }];
  }) : [];
  if (edges.length || !Array.isArray(links)) return edges;
  return links.flatMap((pair, rawIdx) => {
    if (!Array.isArray(pair) || pair.length !== 2) return [];
    const source = byName.get(pair[0]), target = byName.get(pair[1]);
    if (source === undefined || target === undefined || source === target) return [];
    return [{ rawIdx, source, target, sourcePort: '', targetPort: '', sourceIp: '', targetIp: '', status: 'unknown' }];
  });
}

function liveEdgeTelemetry(edge) {
  const srcNode = cachedNodes[edge.source];
  const dstNode = cachedNodes[edge.target];
  const srcFact = state.telemetry[nodeDevicePath(srcNode)];
  const dstFact = state.telemetry[nodeDevicePath(dstNode)];
  const findIf = (fact, portName) => {
    if (!fact || !portName) return null;
    const norm = portName.toLowerCase();
    return (fact.interfaces || []).find(i =>
      (i.interface || '').toLowerCase() === norm || (i.raw_interface || '').toLowerCase() === norm
    ) || null;
  };
  const sIf = findIf(srcFact, edge.sourcePort);
  const dIf = findIf(dstFact, edge.targetPort);
  let status = edge.status || 'unknown';
  if (sIf && dIf) status = (sIf.up && dIf.up) ? 'up' : 'down';
  else if (sIf) status = sIf.up ? 'up' : 'down';
  else if (dIf) status = dIf.up ? 'up' : 'down';
  return {
    status,
    sourceIp: sIf?.ip || edge.sourceIp || '',
    targetIp: dIf?.ip || edge.targetIp || '',
  };
}

function applyTransform(container, x, y, z, updateLabel = false) {
  const vp = container?.querySelector('.topo-vp');
  if (vp) vp.setAttribute('transform', `translate(${x.toFixed(1)}, ${y.toFixed(1)}) scale(${z.toFixed(3)})`);
  if (updateLabel && $('topo-zoom-label')) $('topo-zoom-label').textContent = Math.round(z * 100) + '%';
}

export function fitTopology(targetEl = $('map'), isSplit = false) {
  if (!cachedPoints.length || !targetEl) return;
  const rect = targetEl.getBoundingClientRect();
  const cw = rect.width || (isSplit ? 760 : 880);
  const ch = rect.height || (isSplit ? 210 : 500);
  const xs = cachedPoints.map(p => p[0]);
  const ys = cachedPoints.map(p => p[1]);
  for (const z of cachedZones) {
    xs.push(z.x, z.x + z.w);
    ys.push(z.y, z.y + z.h);
  }
  const minX = Math.min(...xs) - 95, maxX = Math.max(...xs) + 95;
  const minY = Math.min(...ys) - 55, maxY = Math.max(...ys) + 55;
  const bw = Math.max(maxX - minX, 220);
  const bh = Math.max(maxY - minY, 160);
  const z = Math.max(0.3, Math.min(1.5, Math.min((cw - 36) / bw, (ch - 32) / bh)));
  const px = cw / 2 - ((minX + maxX) / 2) * z;
  const py = ch / 2 - ((minY + maxY) / 2) * z;
  if (isSplit) {
    splitZoom = z; splitPanX = px; splitPanY = py;
    applyTransform(targetEl, splitPanX, splitPanY, splitZoom, false);
  } else {
    zoom = z; panX = px; panY = py;
    applyTransform(targetEl, panX, panY, zoom, true);
  }
}

function buildSvgMarkup(compact = false) {
  // 1. Zones layer (bottom)
  const zoneSvg = cachedZones.map((z, idx) => {
    const pal = ZONE_PALETTES[z.color] || ZONE_PALETTES.blue;
    const sel = !compact && idx === selectedZoneIdx ? ' selected' : '';
    return `<g class="topo-zone${sel}" data-zone-idx="${idx}" transform="translate(${z.x.toFixed(1)}, ${z.y.toFixed(1)})">` +
      `<rect class="topo-zone-rect" width="${z.w}" height="${z.h}" fill="${pal.fill}" stroke="${pal.stroke}"/>` +
      `<text class="topo-zone-label" x="12" y="20" fill="${pal.text}">${esc(z.label || '区域')}</text></g>`;
  });

  // 2. Edges layer + Path Trace overlay
  const tracePairs = new Set();
  if (activeTrace?.node_ids?.length >= 2) {
    for (let i = 0; i < activeTrace.node_ids.length - 1; i++) {
      tracePairs.add([activeTrace.node_ids[i], activeTrace.node_ids[i + 1]].sort().join('|'));
    }
  }

  const pairGroups = new Map();
  cachedEdges.forEach((edge, edgeIdx) => {
    const key = [edge.source, edge.target].sort((a, b) => a - b).join(':');
    if (!pairGroups.has(key)) pairGroups.set(key, []);
    pairGroups.get(key).push({ edge, edgeIdx });
  });

  const edgeSvg = [];
  const traceSvg = [];
  const labelSvg = [];
  for (const group of pairGroups.values()) {
    group.forEach(({ edge, edgeIdx }, gIdx) => {
      const [ax, ay] = cachedPoints[edge.source];
      const [bx, by] = cachedPoints[edge.target];
      const dx = bx - ax, dy = by - ay;
      const dist = Math.hypot(dx, dy) || 1;
      const offset = (gIdx - (group.length - 1) / 2) * 16 * (edge.source < edge.target ? 1 : -1);
      const ox = (-dy / dist) * offset;
      const oy = (dx / dist) * offset;
      const x1 = ax + ox, y1 = ay + oy, x2 = bx + ox, y2 = by + oy;

      const live = liveEdgeTelemetry(edge);
      const statusCls = showStatus
        ? (live.status === 'up' ? ' status-up' : live.status === 'down' ? ' status-down' : '')
        : '';
      const activeCls = !compact && edgeIdx === selectedEdgeIdx ? ' active' : '';

      edgeSvg.push(
        `<g data-edge-idx="${edgeIdx}">` +
        `<line class="topo-wire-hit" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>` +
        `<line class="topo-wire${statusCls}${activeCls}" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>` +
        `</g>`
      );

      // Animated Path Trace stroke if this edge is part of traced path
      const srcId = String(cachedNodes[edge.source]?.id || '');
      const dstId = String(cachedNodes[edge.target]?.id || '');
      if (tracePairs.has([srcId, dstId].sort().join('|'))) {
        // Align flow direction with trace order
        const sPos = activeTrace.node_ids.indexOf(srcId);
        const dPos = activeTrace.node_ids.indexOf(dstId);
        const fx1 = sPos < dPos ? x1 : x2, fy1 = sPos < dPos ? y1 : y2;
        const fx2 = sPos < dPos ? x2 : x1, fy2 = sPos < dPos ? y2 : y1;
        traceSvg.push(`<line class="topo-trace-flow" x1="${fx1.toFixed(1)}" y1="${fy1.toFixed(1)}" x2="${fx2.toFixed(1)}" y2="${fy2.toFixed(1)}"/>`);
      }

      if (!compact && (showLabels || showIps) && dist > 95) {
        const addBadge = (port, ip, t) => {
          const line1 = showLabels ? port : '';
          const line2 = showIps ? ip : '';
          if (!line1 && !line2) return;
          const px = x1 + dx * t;
          const py = y1 + dy * t - 8;
          const maxLen = Math.max(line1.length, line2.length);
          const w = Math.max(42, maxLen * 6.3 + 10);
          const h = line1 && line2 ? 26 : 15;
          labelSvg.push(
            `<g class="topo-port-label" transform="translate(${px.toFixed(1)}, ${py.toFixed(1)})">` +
            `<rect class="topo-port-bg" x="${(-w / 2).toFixed(1)}" y="${(-h / 2).toFixed(1)}" width="${w.toFixed(1)}" height="${h}" rx="4"/>` +
            (line1 ? `<text class="topo-port-text" text-anchor="middle" y="${line2 ? -1 : 3.5}">${esc(line1)}</text>` : '') +
            (line2 ? `<text class="topo-ip-text" text-anchor="middle" y="${line1 ? 9.5 : 3.5}">${esc(line2)}</text>` : '') +
            `</g>`
          );
        };
        addBadge(edge.sourcePort, live.sourceIp, 0.27);
        addBadge(edge.targetPort, live.targetIp, 0.73);
      }
    });
  }

  // 3. Nodes layer (top)
  const traceNodeSet = new Set(activeTrace?.node_ids || []);
  const nodeSvg = cachedNodes.map((node, idx) => {
    const [x, y] = cachedPoints[idx];
    const path = nodeDevicePath(node);
    const inv = path ? state.inventory.get(path) : null;
    const online = Boolean(inv?.connected);
    const selected = (!compact && idx === selectedNodeIdx) || (path && path === activeDevice());
    const aiActive = Boolean(path && state.aiActivity[path]?.active);
    const isLinkSrc = !compact && linkToolActive && idx === linkSourceIdx;
    const isTraceHit = traceNodeSet.has(String(node.id || ''));
    const icon = roleIconMeta(node.model);
    const titleText = node.name.length > 13 ? node.name.slice(0, 12) + '…' : node.name;
    const sub = node.port ? `:${node.port}` : (inv?.vendor ? vendors[inv.vendor] : (node.model || ''));

    // OSPF neighbor count badge
    const fact = path ? state.telemetry[path] : null;
    const ospfPeers = fact?.ospf_peers || [];
    const ospfFull = ospfPeers.filter(p => p.ok).length;
    const ospfBadge = (!compact && showOspf && ospfPeers.length)
      ? `<g class="topo-ospf-pill" transform="translate(36, 20)"><rect x="-26" y="-8" width="56" height="15" rx="7"/><text x="2" y="2.5" text-anchor="middle">OSPF ${ospfFull}/${ospfPeers.length}</text></g>`
      : '';

    const cls = `topo-node${online ? ' online' : ''}${selected ? ' selected' : ''}${isLinkSrc ? ' link-source' : ''}${isTraceHit ? ' trace-hit' : ''}`;
    return `<g class="${cls}" data-node-idx="${idx}" transform="translate(${x.toFixed(1)}, ${y.toFixed(1)})">` +
      (aiActive ? `<rect class="topo-ai-halo" x="-82" y="-29" width="164" height="58" rx="12"/>` : '') +
      `<rect class="topo-node-box" x="-78" y="-25" width="156" height="50" rx="9"/>` +
      `<rect x="-68" y="-15" width="30" height="30" rx="7" fill="${icon.color}" opacity="0.13"/>` +
      `<g transform="translate(-53, 0)" style="color:${icon.color}">${icon.svg}</g>` +
      `<text class="topo-node-title" x="-30" y="-2">${esc(titleText)}</text>` +
      `<text class="topo-node-sub" x="-30" y="13">${esc(String(sub).slice(0, 15))}</text>` +
      `<circle cx="66" cy="-14" r="4.5" fill="${online ? '#67c23a' : '#9aa3b2'}"/>` +
      (inv?.read_only ? `<text x="53" y="-10" font-size="10">🔒</text>` : '') +
      ospfBadge +
      `</g>`;
  });

  return `<svg class="topo-svg" xmlns="http://www.w3.org/2000/svg"><g class="topo-vp">${zoneSvg.join('')}${edgeSvg.join('')}${traceSvg.join('')}${labelSvg.join('')}${nodeSvg.join('')}</g></svg>`;
}

function renderSimSelectors() {
  const srcSel = $('sim-src-node');
  const dstSel = $('sim-dst-node');
  if (!srcSel || !dstSel) return;
  const prevSrc = srcSel.value, prevDst = dstSel.value;
  const opts = cachedNodes.map(n => {
    const p = nodeDevicePath(n);
    const inv = p ? state.inventory.get(p) : null;
    return { value: p, label: `${n.name}${inv?.connected ? ' (在线)' : ''}` };
  }).filter(o => o.value);
  const build = (sel, placeholder, prev) => {
    sel.innerHTML = `<option value="">${placeholder}</option>` +
      opts.map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    if (prev && opts.some(o => o.value === prev)) sel.value = prev;
  };
  build(srcSel, '选择起点设备…', prevSrc);
  build(dstSel, '选择目标设备…', prevDst);
}

function renderInspector() {
  const panel = $('topo-inspector');
  const body = $('topo-inspector-body');
  if (!panel || !body) return;

  if (selectedNodeIdx >= 0 && cachedNodes[selectedNodeIdx]) {
    const node = cachedNodes[selectedNodeIdx];
    const path = nodeDevicePath(node);
    const inv = path ? state.inventory.get(path) : null;
    const online = Boolean(inv?.connected);
    const fact = path ? state.telemetry[path] : null;
    const adj = cachedEdges.filter(e => e.source === selectedNodeIdx || e.target === selectedNodeIdx);

    $('topo-inspector-title').textContent = editMode ? `编辑节点 · ${node.name}` : node.name;

    const editSection = editMode ? [
      '<div class="form-stack" style="padding-bottom:10px;border-bottom:1px solid var(--border)">',
      `  <label class="field"><span>节点名称</span><input class="ipt ipt-sm" id="insp-node-name" value="${esc(node.name)}"></label>`,
      '  <label class="field"><span>设备图标角色</span><select class="ipt-select ipt-sm" id="insp-node-model">' +
        ['Router', 'L3-Switch', 'Switch', 'Firewall', 'AC', 'Server', 'PC', 'Cloud'].map(r =>
          `<option value="${r}" ${node.model === r ? 'selected' : ''}>${r}</option>`
        ).join('') + '</select></label>',
      '  <label class="field"><span>绑定设备资产</span><select class="ipt-select ipt-sm" id="insp-node-bind"><option value="">未绑定（纯示意节点）</option>' +
        [...state.inventory.values()].map(d =>
          `<option value="${esc(d.path)}" ${path === d.path ? 'selected' : ''}>${esc(d.name)} (${esc(d.path)})</option>`
        ).join('') + '</select></label>',
      '  <div class="head-actions">',
      '    <button type="button" class="btn btn-primary btn-sm" id="insp-node-save">应用修改</button>',
      '    <button type="button" class="btn btn-danger-ghost btn-sm" id="insp-node-del">删除节点</button>',
      '  </div>',
      '</div>',
    ].join('') : '';

    const ifListHtml = fact?.interfaces?.length
      ? `<div><h4 class="sub-heading">实时接口 (${fact.interfaces.length})</h4><ul class="link-list">` +
        fact.interfaces.slice(0, 8).map(i =>
          `<li>${i.up ? '🟢' : '🔴'} ${esc(i.interface)} ${esc(i.ip || 'unassigned')}</li>`
        ).join('') + '</ul></div>'
      : '';

    body.innerHTML = [
      editSection,
      '<div class="kv-list">',
      `  <div class="kv-row"><span>设备角色</span><strong class="mono">${esc(node.model || 'Router')}</strong></div>`,
      `  <div class="kv-row"><span>资产路径</span><strong class="mono">${esc(path || '未绑定')}</strong></div>`,
      `  <div class="kv-row"><span>实时状态</span>${online ? '<span class="tag tag-ok">在线已连接</span>' : inv ? '<span class="tag">已登记离线</span>' : '<span class="tag">未绑定</span>'}</div>`,
      '</div>',
      path ? `<div class="head-actions">` +
        (online
          ? `<button type="button" class="btn btn-primary btn-sm" data-insp-term="${esc(path)}">打开终端</button>` +
            `<button type="button" class="btn btn-ghost btn-sm" data-insp-snap="${esc(path)}">配置快照</button>`
          : `<button type="button" class="btn btn-primary btn-sm" data-insp-conn="${esc(path)}">连接设备</button>`) +
        `</div>` : '',
      ifListHtml,
      `<div><h4 class="sub-heading">邻接链路 (${adj.length})</h4>` +
      (adj.length
        ? '<ul class="link-list">' + adj.map(e => {
            const isSrc = e.source === selectedNodeIdx;
            const peer = cachedNodes[isSrc ? e.target : e.source]?.name || '?';
            const lp = isSrc ? e.sourcePort : e.targetPort;
            const pp = isSrc ? e.targetPort : e.sourcePort;
            return `<li>${esc(lp || '本端')} ↔ ${esc(peer)} ${esc(pp)}</li>`;
          }).join('') + '</ul>'
        : '<p class="muted-note">无连线记录</p>') +
      '</div>',
    ].join('');
    panel.hidden = false;
  } else if (selectedEdgeIdx >= 0 && cachedEdges[selectedEdgeIdx]) {
    const e = cachedEdges[selectedEdgeIdx];
    const srcNode = cachedNodes[e.source];
    const dstNode = cachedNodes[e.target];
    const srcPath = nodeDevicePath(srcNode);
    const dstPath = nodeDevicePath(dstNode);
    const live = liveEdgeTelemetry(e);

    $('topo-inspector-title').textContent = editMode ? '编辑链路属性' : '链路详情与故障演练';

    const editForm = editMode ? [
      '<div class="form-stack" style="padding-bottom:10px;border-bottom:1px solid var(--border)">',
      `  <label class="field"><span>${esc(srcNode?.name)} 接口</span><input class="ipt ipt-sm mono" id="insp-e-sp" value="${esc(e.sourcePort)}"></label>`,
      `  <label class="field"><span>${esc(srcNode?.name)} IP</span><input class="ipt ipt-sm mono" id="insp-e-sip" value="${esc(e.sourceIp)}"></label>`,
      `  <label class="field"><span>${esc(dstNode?.name)} 接口</span><input class="ipt ipt-sm mono" id="insp-e-tp" value="${esc(e.targetPort)}"></label>`,
      `  <label class="field"><span>${esc(dstNode?.name)} IP</span><input class="ipt ipt-sm mono" id="insp-e-tip" value="${esc(e.targetIp)}"></label>`,
      '  <div class="head-actions">',
      '    <button type="button" class="btn btn-primary btn-sm" id="insp-edge-save">保存链路</button>',
      '    <button type="button" class="btn btn-danger-ghost btn-sm" id="insp-edge-del">删除链路</button>',
      '  </div>',
      '</div>',
    ].join('') : '';

    const faultOps = [];
    if (srcPath && state.inventory.get(srcPath)?.connected && e.sourcePort) {
      faultOps.push(
        `<div class="kv-row"><span>${esc(srcNode.name)} ${esc(e.sourcePort)}</span>` +
        `<div class="row-ops">` +
        `<button type="button" class="btn btn-danger-ghost btn-sm" data-link-down="${esc(srcPath)}" data-link-if="${esc(e.sourcePort)}">关闭</button>` +
        `<button type="button" class="btn btn-ghost btn-sm" data-link-up="${esc(srcPath)}" data-link-if="${esc(e.sourcePort)}">恢复</button>` +
        `</div></div>`
      );
    }
    if (dstPath && state.inventory.get(dstPath)?.connected && e.targetPort) {
      faultOps.push(
        `<div class="kv-row"><span>${esc(dstNode.name)} ${esc(e.targetPort)}</span>` +
        `<div class="row-ops">` +
        `<button type="button" class="btn btn-danger-ghost btn-sm" data-link-down="${esc(dstPath)}" data-link-if="${esc(e.targetPort)}">关闭</button>` +
        `<button type="button" class="btn btn-ghost btn-sm" data-link-up="${esc(dstPath)}" data-link-if="${esc(e.targetPort)}">恢复</button>` +
        `</div></div>`
      );
    }

    body.innerHTML = [
      editForm,
      '<div class="kv-list">',
      `  <div class="kv-row"><span>链路状态</span>${live.status === 'up' ? '<span class="tag tag-ok">UP</span>' : live.status === 'down' ? '<span class="tag tag-err">DOWN</span>' : '<span class="tag">未知</span>'}</div>`,
      `  <div class="kv-row"><span>起点</span><strong class="mono">${esc(srcNode?.name)} ${esc(e.sourcePort)}</strong></div>`,
      live.sourceIp ? `  <div class="kv-row"><span>起点 IP</span><strong class="mono">${esc(live.sourceIp)}</strong></div>` : '',
      `  <div class="kv-row"><span>对端</span><strong class="mono">${esc(dstNode?.name)} ${esc(e.targetPort)}</strong></div>`,
      live.targetIp ? `  <div class="kv-row"><span>对端 IP</span><strong class="mono">${esc(live.targetIp)}</strong></div>` : '',
      '</div>',
      faultOps.length ? `<div style="padding-top:10px;border-top:1px solid var(--border)"><h4 class="sub-heading">链路故障演练 (shutdown)</h4><div class="kv-list">${faultOps.join('')}</div></div>` : '',
    ].join('');
    panel.hidden = false;
  } else if (selectedZoneIdx >= 0 && cachedZones[selectedZoneIdx]) {
    const z = cachedZones[selectedZoneIdx];
    $('topo-inspector-title').textContent = '编辑区域分组框';
    body.innerHTML = [
      '<div class="form-stack">',
      `  <label class="field"><span>区域名称</span><input class="ipt ipt-sm" id="insp-z-label" value="${esc(z.label)}"></label>`,
      '  <div class="fields-2">',
      `    <label class="field"><span>宽度</span><input class="ipt ipt-sm" type="number" min="120" max="1400" id="insp-z-w" value="${z.w}"></label>`,
      `    <label class="field"><span>高度</span><input class="ipt ipt-sm" type="number" min="90" max="900" id="insp-z-h" value="${z.h}"></label>`,
      '  </div>',
      '  <label class="field"><span>区域配色</span><select class="ipt-select ipt-sm" id="insp-z-color">' +
        Object.keys(ZONE_PALETTES).map(c => `<option value="${c}" ${z.color === c ? 'selected' : ''}>${c}</option>`).join('') +
      '  </select></label>',
      '  <div class="head-actions">',
      '    <button type="button" class="btn btn-primary btn-sm" id="insp-zone-save">保存区域</button>',
      '    <button type="button" class="btn btn-danger-ghost btn-sm" id="insp-zone-del">删除区域</button>',
      '  </div>',
      '</div>',
    ].join('');
    panel.hidden = false;
  } else {
    panel.hidden = true;
  }
}

export function renderSplitTopology(autoFit = false) {
  const mount = $('console-topo-mount');
  if (!mount || !state.topoSplitOn) return;
  if (!cachedNodes.length) {
    mount.innerHTML = '<div class="empty-state compact" style="height:100%"><p>暂无拓扑图</p><span class="muted-note">前往「拓扑仿真」自动发现或绘制拓扑</span></div>';
    return;
  }
  mount.innerHTML = buildSvgMarkup(true);
  if (autoFit) {
    fitTopology(mount, true);
    requestAnimationFrame(() => fitTopology(mount, true));
  } else {
    applyTransform(mount, splitPanX, splitPanY, splitZoom, false);
  }
}

export function renderTopology(autoFit = false) {
  bus.emit('deviceActions:render');
  const filenameEl = $('filename');
  if (filenameEl) {
    filenameEl.textContent = state.topology.filename || '';
    filenameEl.hidden = !state.topology.filename;
  }

  const map = $('map');
  const nodes = Array.isArray(state.topology.devices)
    ? state.topology.devices.filter(item => item && typeof item.name === 'string' && item.name)
    : [];
  const zones = Array.isArray(state.topology.graph?.zones) ? state.topology.graph.zones : [];
  $('topo-empty').hidden = editMode || nodes.length > 0 || zones.length > 0;

  if (!nodes.length && !zones.length) {
    cachedNodes = []; cachedPoints = []; cachedEdges = []; cachedZones = [];
    map.replaceChildren();
    $('topo-inspector').hidden = true;
    renderSimSelectors();
    if (state.topoSplitOn) renderSplitTopology(false);
    return;
  }

  // Ensure every node has an id
  nodes.forEach((n, i) => { if (!n.id) n.id = 'n-' + (i + 1); });
  const rect = map.getBoundingClientRect();
  const baseW = Math.max(rect.width || 900, 760);
  const baseH = Math.max(rect.height || 520, 480);

  cachedNodes = nodes;
  cachedPoints = computePoints(nodes, state.topology.graph?.positions, baseW, baseH);
  cachedEdges = computeEdges(nodes, state.topology.graph, state.topology.links);
  cachedZones = zones.map(z => ({
    id: z.id || ('z-' + Math.random().toString(36).slice(2, 7)),
    label: z.label || 'OSPF Area 0',
    x: Number(z.x) || 80,
    y: Number(z.y) || 60,
    w: Number(z.w) || 280,
    h: Number(z.h) || 180,
    color: z.color || 'blue',
  }));

  map.classList.toggle('is-linking', editMode && linkToolActive);
  map.innerHTML = buildSvgMarkup(false);

  if (autoFit) {
    fitTopology(map, false);
    requestAnimationFrame(() => fitTopology(map, false));
  } else {
    applyTransform(map, panX, panY, zoom, true);
  }
  renderSimSelectors();
  renderInspector();
  if (state.topoSplitOn) renderSplitTopology(autoFit);
}

/* ---- Link Fault Simulation with Guardrail Confirm ---- */
async function triggerLinkState(path, iface, adminUp, confirmDangerous = false) {
  try {
    await api('/api/topology/link_state', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, interface: iface, admin_up: adminUp, confirm_dangerous: confirmDangerous }),
    });
    notify(`已${adminUp ? '恢复' : '关闭'} ${state.deviceNames[path] || path} 的接口 ${iface}`, 'success');
    await refreshTelemetry(true);
  } catch (err) {
    if (err.code === 'DANGEROUS_CONFIRM_REQUIRED' && !confirmDangerous) {
      const ok = await requestDangerousConfirm({ ...err.data, path });
      if (ok) return triggerLinkState(path, iface, adminUp, true);
      return;
    }
    notify(err.message, 'error');
  }
}

export async function refreshTelemetry(silent = false) {
  const btn = $('topo-telemetry-btn');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/topology/telemetry', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    state.telemetry = res.devices || {};
    renderTopology(false);
    if (!silent) notify(`运行态已刷新（${Object.keys(state.telemetry).length} 台在线设备）`, 'success');
  } catch (err) {
    if (!silent) notify(err.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function buildStandaloneSvg() {
  const svg = $('map').querySelector('.topo-svg');
  if (!svg || !cachedPoints.length) return null;
  const xs = cachedPoints.map(p => p[0]);
  const ys = cachedPoints.map(p => p[1]);
  const minX = Math.min(...xs) - 100;
  const minY = Math.min(...ys) - 60;
  const w = Math.max(Math.max(...xs) - Math.min(...xs) + 200, 420);
  const h = Math.max(Math.max(...ys) - Math.min(...ys) + 120, 300);

  const clone = svg.cloneNode(true);
  clone.setAttribute('viewBox', `${minX} ${minY} ${w} ${h}`);
  clone.setAttribute('width', String(Math.round(w)));
  clone.setAttribute('height', String(Math.round(h)));
  const vp = clone.querySelector('.topo-vp');
  if (vp) vp.removeAttribute('transform');

  const style = document.createElementNS('http://www.w3.org/2000/svg', 'style');
  const cs = getComputedStyle(document.documentElement);
  style.textContent = `
    .topo-wire { stroke: ${cs.getPropertyValue('--topo-wire').trim()}; stroke-width: 2.3; fill: none; }
    .topo-wire.status-up { stroke: ${cs.getPropertyValue('--success').trim()}; }
    .topo-wire.status-down { stroke: ${cs.getPropertyValue('--danger').trim()}; stroke-dasharray: 6 4; }
    .topo-wire-hit { display: none; }
    .topo-node-box { fill: ${cs.getPropertyValue('--bg-card').trim()}; stroke: ${cs.getPropertyValue('--border-strong').trim()}; stroke-width: 1.5; }
    .topo-node.online .topo-node-box { stroke: ${cs.getPropertyValue('--success').trim()}; }
    .topo-node-title { fill: ${cs.getPropertyValue('--text').trim()}; font: 600 12.5px "Segoe UI", sans-serif; }
    .topo-node-sub { fill: ${cs.getPropertyValue('--text-faint').trim()}; font: 10.5px Consolas, monospace; }
    .topo-port-bg { fill: ${cs.getPropertyValue('--bg-card').trim()}; stroke: ${cs.getPropertyValue('--card-border').trim()}; }
    .topo-port-text { fill: ${cs.getPropertyValue('--text-muted').trim()}; font: 10px Consolas, monospace; }
    .topo-ip-text { fill: ${cs.getPropertyValue('--accent').trim()}; font: 9.5px Consolas, monospace; }
  `;
  const bg = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
  bg.setAttribute('x', String(minX));
  bg.setAttribute('y', String(minY));
  bg.setAttribute('width', String(w));
  bg.setAttribute('height', String(h));
  bg.setAttribute('fill', cs.getPropertyValue('--topo-bg').trim() || '#f8fafd');
  clone.prepend(bg);
  clone.prepend(style);
  return { text: new XMLSerializer().serializeToString(clone), width: Math.round(w), height: Math.round(h) };
}

export function initTopology() {
  $('topo-save-now').insertAdjacentHTML('beforebegin',
    '<span class="muted-note" id="graph-save-state" role="status"></span>');
  window.addEventListener('beforeunload', event => {
    if (!pendingGraph) return;
    event.preventDefault();
    event.returnValue = true;
  });
  const map = $('map');
  let dragMode = null; // 'pan' | 'node' | 'zone'
  let dragIdx = -1;
  let startClientX = 0, startClientY = 0;
  let originX = 0, originY = 0;
  let moved = false;
  let downNodeIdx = -1, downEdgeIdx = -1, downZoneIdx = -1;

  map.addEventListener('wheel', event => {
    if (!cachedNodes.length && !cachedZones.length) return;
    event.preventDefault();
    const rect = map.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    const factor = event.deltaY < 0 ? 1.12 : 0.89;
    const nextZoom = Math.max(0.25, Math.min(2.5, zoom * factor));
    const ratio = nextZoom / zoom;
    panX = mx - (mx - panX) * ratio;
    panY = my - (my - panY) * ratio;
    zoom = nextZoom;
    applyTransform(map, panX, panY, zoom, true);
  }, { passive: false });

  map.addEventListener('pointerdown', event => {
    if (event.button !== 0 || (!cachedNodes.length && !cachedZones.length)) return;
    const nodeG = event.target.closest('.topo-node');
    const edgeG = event.target.closest('[data-edge-idx]');
    const zoneG = event.target.closest('.topo-zone');
    moved = false;
    startClientX = event.clientX;
    startClientY = event.clientY;
    downNodeIdx = nodeG ? Number(nodeG.dataset.nodeIdx) : -1;
    downEdgeIdx = !nodeG && edgeG ? Number(edgeG.dataset.edgeIdx) : -1;
    downZoneIdx = !nodeG && !edgeG && zoneG ? Number(zoneG.dataset.zoneIdx) : -1;

    if (downNodeIdx >= 0 && !(editMode && linkToolActive)) {
      dragMode = 'node';
      dragIdx = downNodeIdx;
      [originX, originY] = cachedPoints[dragIdx];
    } else if (downZoneIdx >= 0 && editMode) {
      dragMode = 'zone';
      dragIdx = downZoneIdx;
      originX = cachedZones[dragIdx].x;
      originY = cachedZones[dragIdx].y;
    } else {
      dragMode = 'pan';
      originX = panX;
      originY = panY;
      map.classList.add('is-panning');
    }
    try { map.setPointerCapture(event.pointerId); } catch {}
  });

  map.addEventListener('pointermove', event => {
    if (!dragMode) return;
    const dx = event.clientX - startClientX;
    const dy = event.clientY - startClientY;
    if (Math.hypot(dx, dy) > 4) moved = true;
    if (dragMode === 'pan') {
      panX = originX + dx;
      panY = originY + dy;
      applyTransform(map, panX, panY, zoom, true);
    } else if (dragMode === 'node' && dragIdx >= 0 && moved) {
      cachedPoints[dragIdx] = [originX + dx / zoom, originY + dy / zoom];
      ensureEditableGraph();
      const node = cachedNodes[dragIdx];
      state.topology.graph.positions[node.id] = cachedPoints[dragIdx];
      renderTopology(false);
    } else if (dragMode === 'zone' && dragIdx >= 0 && moved) {
      cachedZones[dragIdx].x = Math.round(originX + dx / zoom);
      cachedZones[dragIdx].y = Math.round(originY + dy / zoom);
      ensureEditableGraph();
      state.topology.graph.zones = cachedZones;
      renderTopology(false);
    }
  });

  map.addEventListener('pointerup', event => {
    if (!dragMode) return;
    try { map.releasePointerCapture(event.pointerId); } catch {}
    const wasMoved = moved;
    const prevDrag = dragMode;
    const hitNode = downNodeIdx, hitEdge = downEdgeIdx, hitZone = downZoneIdx;
    dragMode = null; dragIdx = -1; downNodeIdx = -1; downEdgeIdx = -1; downZoneIdx = -1;
    map.classList.remove('is-panning');

    if (wasMoved) {
      if (prevDrag === 'node' || prevDrag === 'zone') persistTopology(false);
      return;
    }

    // Link tool click-to-connect flow
    if (editMode && linkToolActive && hitNode >= 0) {
      if (linkSourceIdx === -1) {
        linkSourceIdx = hitNode;
        $('topo-edit-hint').textContent = `已选起点「${cachedNodes[hitNode].name}」，请点击对端节点完成连线`;
        renderTopology(false);
      } else if (linkSourceIdx !== hitNode) {
        ensureEditableGraph();
        const a = cachedNodes[linkSourceIdx], b = cachedNodes[hitNode];
        state.topology.graph.links.push({
          source: a.id, target: b.id, source_port: 'GE0/0/0', target_port: 'GE0/0/0',
          source_ip: '', target_ip: '', status: 'unknown',
        });
        state.topology.links.push([a.name, b.name]);
        linkSourceIdx = -1;
        selectedNodeIdx = -1;
        selectedEdgeIdx = state.topology.graph.links.length - 1;
        $('topo-edit-hint').textContent = `已建立链路 ${a.name} ↔ ${b.name}，可在右侧微调接口名与 IP`;
        renderTopology(false);
        persistTopology(false);
      }
      return;
    }

    if (hitNode >= 0) {
      selectedNodeIdx = hitNode; selectedEdgeIdx = -1; selectedZoneIdx = -1;
      renderTopology(false);
    } else if (hitEdge >= 0) {
      selectedEdgeIdx = hitEdge; selectedNodeIdx = -1; selectedZoneIdx = -1;
      renderTopology(false);
    } else if (hitZone >= 0 && editMode) {
      selectedZoneIdx = hitZone; selectedNodeIdx = -1; selectedEdgeIdx = -1;
      renderTopology(false);
    } else {
      selectedNodeIdx = -1; selectedEdgeIdx = -1; selectedZoneIdx = -1;
      renderTopology(false);
    }
  });

  // Embedded Console-Topology Split-Link interactions (pan, zoom, click node -> jump to terminal!)
  const splitMount = $('console-topo-mount');
  if (splitMount) {
    let sPanning = false, sMoved = false, sStartX = 0, sStartY = 0, sOrigX = 0, sOrigY = 0, sHitNode = -1;
    splitMount.addEventListener('wheel', event => {
      if (!cachedNodes.length) return;
      event.preventDefault();
      const rect = splitMount.getBoundingClientRect();
      const mx = event.clientX - rect.left, my = event.clientY - rect.top;
      const next = Math.max(0.25, Math.min(2.0, splitZoom * (event.deltaY < 0 ? 1.12 : 0.89)));
      const ratio = next / splitZoom;
      splitPanX = mx - (mx - splitPanX) * ratio;
      splitPanY = my - (my - splitPanY) * ratio;
      splitZoom = next;
      applyTransform(splitMount, splitPanX, splitPanY, splitZoom, false);
    }, { passive: false });

    splitMount.addEventListener('pointerdown', event => {
      if (event.button !== 0 || !cachedNodes.length) return;
      const nodeG = event.target.closest('.topo-node');
      sHitNode = nodeG ? Number(nodeG.dataset.nodeIdx) : -1;
      sPanning = true; sMoved = false;
      sStartX = event.clientX; sStartY = event.clientY;
      sOrigX = splitPanX; sOrigY = splitPanY;
      try { splitMount.setPointerCapture(event.pointerId); } catch {}
    });
    splitMount.addEventListener('pointermove', event => {
      if (!sPanning) return;
      const dx = event.clientX - sStartX, dy = event.clientY - sStartY;
      if (Math.hypot(dx, dy) > 4) sMoved = true;
      if (sMoved) {
        splitPanX = sOrigX + dx; splitPanY = sOrigY + dy;
        applyTransform(splitMount, splitPanX, splitPanY, splitZoom, false);
      }
    });
    splitMount.addEventListener('pointerup', event => {
      if (!sPanning) return;
      try { splitMount.releasePointerCapture(event.pointerId); } catch {}
      const hit = sHitNode, movedFlag = sMoved;
      sPanning = false; sHitNode = -1;
      if (!movedFlag && hit >= 0 && cachedNodes[hit]) {
        const path = nodeDevicePath(cachedNodes[hit]);
        if (path && state.inventory.has(path)) {
          bus.emit('device:select', path);
          if (!state.inventory.get(path)?.connected) bus.emit('device:connect', path);
        } else {
          notify(`节点「${cachedNodes[hit].name}」尚未绑定设备资产`, 'info');
        }
      }
    });
  }

  // Inspector actions (View, Edit & Link Fault Simulation)
  $('topo-inspector-close').addEventListener('click', () => {
    selectedNodeIdx = -1; selectedEdgeIdx = -1; selectedZoneIdx = -1;
    renderTopology(false);
  });
  $('topo-inspector-body').addEventListener('click', event => {
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.dataset.inspTerm) bus.emit('device:select', btn.dataset.inspTerm);
    else if (btn.dataset.inspConn) bus.emit('device:connect', btn.dataset.inspConn);
    else if (btn.dataset.inspSnap) bus.emit('snapshot:captureOne', { path: btn.dataset.inspSnap });
    else if (btn.dataset.linkDown) triggerLinkState(btn.dataset.linkDown, btn.dataset.linkIf, false);
    else if (btn.dataset.linkUp) triggerLinkState(btn.dataset.linkUp, btn.dataset.linkIf, true);
    else if (btn.id === 'insp-node-save' && selectedNodeIdx >= 0) {
      const node = cachedNodes[selectedNodeIdx];
      node.name = $('insp-node-name').value.trim() || node.name;
      node.model = $('insp-node-model').value;
      const boundPath = $('insp-node-bind').value;
      if (boundPath) {
        node.path = boundPath;
        const inv = state.inventory.get(boundPath);
        if (inv?.port) node.port = inv.port;
      } else {
        delete node.path;
      }
      renderTopology(false);
      persistTopology(true);
    } else if (btn.id === 'insp-node-del' && selectedNodeIdx >= 0) {
      const removed = cachedNodes[selectedNodeIdx];
      if (!confirm(`从画布移除「${removed.name}」及其连线？设备资产会保留。`)) return;
      ensureEditableGraph();
      state.topology.devices = state.topology.devices.filter(d => d.id !== removed.id);
      state.topology.graph.links = state.topology.graph.links.filter(l => l.source !== removed.id && l.target !== removed.id);
      delete state.topology.graph.positions[removed.id];
      selectedNodeIdx = -1;
      renderTopology(false);
      persistTopology(false);
      notify(`已删除节点 ${removed.name}`);
    } else if (btn.id === 'insp-edge-save' && selectedEdgeIdx >= 0) {
      const e = cachedEdges[selectedEdgeIdx];
      const raw = state.topology.graph?.links?.[e.rawIdx];
      if (raw) {
        raw.source_port = $('insp-e-sp').value.trim();
        raw.source_ip = $('insp-e-sip').value.trim();
        raw.target_port = $('insp-e-tp').value.trim();
        raw.target_ip = $('insp-e-tip').value.trim();
      }
      renderTopology(false);
      persistTopology(true);
    } else if (btn.id === 'insp-edge-del' && selectedEdgeIdx >= 0) {
      const e = cachedEdges[selectedEdgeIdx];
      if (Array.isArray(state.topology.graph?.links)) state.topology.graph.links.splice(e.rawIdx, 1);
      selectedEdgeIdx = -1;
      renderTopology(false);
      persistTopology(false);
      notify('已删除链路');
    } else if (btn.id === 'insp-zone-save' && selectedZoneIdx >= 0) {
      const z = cachedZones[selectedZoneIdx];
      z.label = $('insp-z-label').value.trim() || '区域';
      z.w = Math.max(120, Number($('insp-z-w').value) || 280);
      z.h = Math.max(90, Number($('insp-z-h').value) || 180);
      z.color = $('insp-z-color').value;
      ensureEditableGraph();
      state.topology.graph.zones = cachedZones;
      renderTopology(false);
      persistTopology(true);
    } else if (btn.id === 'insp-zone-del' && selectedZoneIdx >= 0) {
      cachedZones.splice(selectedZoneIdx, 1);
      ensureEditableGraph();
      state.topology.graph.zones = cachedZones;
      selectedZoneIdx = -1;
      renderTopology(false);
      persistTopology(false);
      notify('已删除区域框');
    }
  });

  // Top studio buttons: LLDP/CDP Discover & Refresh Telemetry
  $('topo-discover-btn').addEventListener('click', async () => {
    const btn = $('topo-discover-btn');
    if (!await flushTopology()) return;
    btn.disabled = true;
    btn.textContent = '正在采集 LLDP/CDP…';
    try {
      const res = await api('/api/topology/discover', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      acceptTopology(res.topology);
      if (res.telemetry?.devices) state.telemetry = res.telemetry.devices;
      renderTopology(true);
      notify(`自动发现完成：${res.discovered_devices} 台设备、${res.discovered_links} 条链路`, 'success');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = 'LLDP/CDP 自动发现';
    }
  });
  $('topo-telemetry-btn').addEventListener('click', () => refreshTelemetry(false));

  // Editor toolbar toggles & actions
  $('empty-topo-edit').addEventListener('click', () => $('topo-edit-toggle').click());
  $('topo-edit-toggle').addEventListener('click', () => {
    editMode = !editMode;
    if (!editMode) { linkToolActive = false; linkSourceIdx = -1; }
    $('topo-edit-toggle').setAttribute('aria-pressed', editMode);
    $('topo-edit-bar').hidden = !editMode;
    $('topo-link-mode').setAttribute('aria-pressed', linkToolActive);
    renderTopology(false);
    requestAnimationFrame(() => fitTopology(map, false));
  });
  $('topo-add-node').addEventListener('click', () => {
    ensureEditableGraph();
    const role = $('topo-new-role').value;
    const num = state.topology.devices.length + 1;
    const nid = 'node-' + Date.now().toString(36) + '-' + num;
    const rect = map.getBoundingClientRect();
    const cx = ((rect.width || 800) / 2 - panX) / zoom + (num % 4) * 32 - 48;
    const cy = ((rect.height || 460) / 2 - panY) / zoom + ((num % 3) - 1) * 32;
    state.topology.devices.push({ id: nid, name: `${role}-${num}`, model: role, port: 0 });
    state.topology.graph.positions[nid] = [Math.round(cx), Math.round(cy)];
    selectedNodeIdx = state.topology.devices.length - 1;
    selectedEdgeIdx = -1; selectedZoneIdx = -1;
    renderTopology(false);
    persistTopology(false);
  });
  $('topo-link-mode').addEventListener('click', () => {
    linkToolActive = !linkToolActive;
    linkSourceIdx = -1;
    $('topo-link-mode').setAttribute('aria-pressed', linkToolActive);
    $('topo-edit-hint').textContent = linkToolActive
      ? '连线模式已激活：依次点击起点节点与目标节点即可连线'
      : '拖拽节点可微调坐标，点击元素可在右侧编辑属性并绑定资产';
    renderTopology(false);
  });
  $('topo-add-zone').addEventListener('click', () => {
    ensureEditableGraph();
    const idx = state.topology.graph.zones.length + 1;
    state.topology.graph.zones.push({
      id: 'zone-' + Date.now().toString(36),
      label: idx === 1 ? 'OSPF Area 0' : `网络区域 ${idx}`,
      x: 80 + (idx - 1) * 40, y: 60 + (idx - 1) * 30, w: 300, h: 190,
      color: ['blue', 'green', 'amber', 'purple'][(idx - 1) % 4],
    });
    selectedZoneIdx = state.topology.graph.zones.length - 1;
    selectedNodeIdx = -1; selectedEdgeIdx = -1;
    renderTopology(false);
    persistTopology(false);
  });
  $('topo-save-now').addEventListener('click', () => persistTopology(true));

  // Simulation bar: Path Trace & Quick Ping
  $('topo-sim-toggle').addEventListener('click', () => {
    simPanelOpen = !simPanelOpen;
    $('topo-sim-toggle').setAttribute('aria-pressed', simPanelOpen);
    $('topo-sim-bar').hidden = !simPanelOpen;
    if (simPanelOpen) renderSimSelectors();
    requestAnimationFrame(() => fitTopology(map, false));
  });
  $('sim-run-trace').addEventListener('click', async () => {
    const src = $('sim-src-node').value;
    const dst = $('sim-dst-node').value;
    const dstIp = $('sim-dst-ip').value.trim();
    if (!src) { notify('请先选择起点设备', 'error'); return; }
    if (!dst && !dstIp) { notify('请选择目标设备或输入目标 IP', 'error'); return; }
    const btn = $('sim-run-trace');
    btn.disabled = true; btn.textContent = '追踪中…';
    try {
      const res = await api('/api/topology/trace', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_path: src, target_path: dst || null, target_ip: dstIp || null }),
      });
      activeTrace = res;
      $('sim-clear-trace').hidden = false;
      const pill = $('sim-result-pill');
      const hasTimeout = (res.hops || []).some(h => h.timeout);
      pill.textContent = `路径 ${res.hops.length} 跳 → ${res.target_ip}` + (hasTimeout ? ' (存在丢包跳)' : '');
      pill.className = 'sim-result-pill mono ' + (hasTimeout ? 'err' : 'ok');
      pill.hidden = false;
      renderTopology(false);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.disabled = false; btn.textContent = '路径追踪动画';
    }
  });
  $('sim-run-ping').addEventListener('click', async () => {
    const src = $('sim-src-node').value;
    const dst = $('sim-dst-node').value;
    const dstIp = $('sim-dst-ip').value.trim();
    if (!src) { notify('请先选择起点设备', 'error'); return; }
    if (!dst && !dstIp) { notify('请选择目标设备或输入目标 IP', 'error'); return; }
    const btn = $('sim-run-ping');
    btn.disabled = true; btn.textContent = 'Ping 中…';
    try {
      const res = await api('/api/topology/ping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_path: src, target_path: dst || null, target_ip: dstIp || null, count: 4 }),
      });
      const pill = $('sim-result-pill');
      const rtt = res.avg_ms != null ? ` · 平均 ${res.avg_ms}ms` : '';
      pill.textContent = res.reachable
        ? `Ping ${res.target_ip} 连通 · 丢包 ${res.loss_pct}%${rtt}`
        : `Ping ${res.target_ip} 不可达 · 丢包 ${res.loss_pct}%`;
      pill.className = 'sim-result-pill mono ' + (res.reachable ? 'ok' : 'err');
      pill.hidden = false;
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      btn.disabled = false; btn.textContent = '两点 Ping 测';
    }
  });
  $('sim-clear-trace').addEventListener('click', () => {
    activeTrace = null;
    $('sim-clear-trace').hidden = true;
    $('sim-result-pill').hidden = true;
    renderTopology(false);
  });

  // Floating toolbar: Zoom, Layer toggles, Export
  $('topo-zoom-in').addEventListener('click', () => { zoom = Math.min(2.5, zoom * 1.18); applyTransform(map, panX, panY, zoom, true); });
  $('topo-zoom-out').addEventListener('click', () => { zoom = Math.max(0.25, zoom / 1.18); applyTransform(map, panX, panY, zoom, true); });
  $('topo-fit').addEventListener('click', () => fitTopology(map, false));
  $('topo-reset').addEventListener('click', () => { zoom = 1; panX = 0; panY = 0; applyTransform(map, panX, panY, zoom, true); });

  const bindLayer = (id, getter, setter) => {
    $(id).addEventListener('click', e => {
      setter(!getter());
      e.currentTarget.setAttribute('aria-pressed', getter());
      renderTopology(false);
    });
  };
  bindLayer('topo-toggle-labels', () => showLabels, v => { showLabels = v; });
  bindLayer('topo-toggle-ips', () => showIps, v => { showIps = v; });
  bindLayer('topo-toggle-status', () => showStatus, v => { showStatus = v; });
  bindLayer('topo-toggle-ospf', () => showOspf, v => { showOspf = v; });

  $('topo-export-svg').addEventListener('click', () => {
    const res = buildStandaloneSvg();
    if (!res) { notify('当前没有可导出的拓扑图', 'error'); return; }
    downloadText(`topology-${timestampSlug()}.svg`, res.text, 'image/svg+xml;charset=utf-8');
    notify('已导出拓扑 SVG', 'success');
  });
  $('topo-export-png').addEventListener('click', () => {
    const res = buildStandaloneSvg();
    if (!res) { notify('当前没有可导出的拓扑图', 'error'); return; }
    const img = new Image();
    const url = URL.createObjectURL(new Blob([res.text], { type: 'image/svg+xml;charset=utf-8' }));
    img.onload = () => {
      const scale = 2;
      const canvas = document.createElement('canvas');
      canvas.width = res.width * scale; canvas.height = res.height * scale;
      const ctx = canvas.getContext('2d');
      ctx.scale(scale, scale);
      ctx.drawImage(img, 0, 0);
      URL.revokeObjectURL(url);
      canvas.toBlob(blob => {
        if (!blob) return;
        const pngUrl = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = pngUrl;
        link.download = `topology-${timestampSlug()}.png`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(pngUrl), 1000);
        notify('已导出高清拓扑 PNG', 'success');
      }, 'image/png');
    };
    img.onerror = () => { URL.revokeObjectURL(url); notify('导出 PNG 失败', 'error'); };
    img.src = url;
  });

  $('export').addEventListener('click', () => {
    const name = (state.topology.filename || 'topology').replace(/\.[^.]+$/, '') + '.json';
    downloadText(name, JSON.stringify(state.topology, null, 2), 'application/json');
  });

  bus.on('topology:render', autoFit => renderTopology(Boolean(autoFit)));
  bus.on('topology:renderSplit', autoFit => renderSplitTopology(Boolean(autoFit)));
  bus.on('topology:refreshTelemetry', () => refreshTelemetry(false));
  bus.on('devices:render', () => { if (cachedNodes.length) renderTopology(false); });
  bus.on('theme:changed', () => { if (cachedNodes.length) renderTopology(false); });
}
