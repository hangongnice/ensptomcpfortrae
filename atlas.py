"""V3 Datacenter Network Atlas: Deep multi-vendor L2/L3/Routing/HA/Security collector, anomaly detector, Markdown reporter, and Config Section Slicer."""
import json
import os
import re
import tempfile
import time
from uuid import uuid4

import vendors as vendor_lib
import network_ops
import onboarding

ATLAS_COMMANDS = {
    'vrp': {
        'version': 'display version',
        'vlan': 'display vlan',
        'stp': 'display stp brief',
        'vrrp': 'display vrrp brief',
        'trunk': 'display eth-trunk',
        'routes': 'display ip routing-table',
        'bgp': 'display bgp peer',
        'acl': 'display acl all',
        'nat': 'display nat session summary',
        'zones': 'display firewall zone',
    },
    'comware': {
        'version': 'display version',
        'vlan': 'display vlan brief',
        'stp': 'display stp brief',
        'vrrp': 'display vrrp',
        'trunk': 'display link-aggregation summary',
        'routes': 'display ip routing-table',
        'bgp': 'display bgp peer ipv4',
        'acl': 'display acl all',
        'nat': 'display nat all',
        'zones': 'display security-zone',
    },
    'ios': {
        'version': 'show version',
        'vlan': 'show vlan brief',
        'stp': 'show spanning-tree summary',
        'vrrp': 'show standby brief',
        'trunk': 'show etherchannel summary',
        'routes': 'show ip route',
        'bgp': 'show ip bgp summary',
        'acl': 'show access-lists',
        'nat': 'show ip nat translations',
        'zones': 'show zone security',
    },
    'rgos': {
        'version': 'show version',
        'vlan': 'show vlan',
        'stp': 'show spanning-tree summary',
        'vrrp': 'show vrrp brief',
        'trunk': 'show aggregatePort summary',
        'routes': 'show ip route',
        'bgp': 'show ip bgp summary',
        'acl': 'show access-lists',
        'nat': 'show ip nat translations',
        'zones': '',
    },
    'generic': {
        'version': 'show version',
        'vlan': '',
        'stp': '',
        'vrrp': '',
        'trunk': '',
        'routes': 'show ip route',
        'bgp': '',
        'acl': '',
        'nat': '',
        'zones': '',
    },
}


def parse_version_info(vendor: str, output: str) -> dict:
    text = vendor_lib.clean_cli_output(output)
    model = ''
    version = ''
    uptime = ''
    m_ver = re.search(r'(?:Version|VRP\s*\(R\)\s*software,?\s*Version)\s*([^\r\n,]+)', text, re.I)
    if m_ver:
        version = m_ver.group(1).strip()[:80]
    m_mod = re.search(r'(?:Huawei|H3C|Cisco|Ruijie)\s+([A-Za-z0-9_-]{2,32}(?:\s+[A-Za-z0-9_-]{1,20})?)', text, re.I)
    if m_mod:
        model = m_mod.group(0).strip()[:60]
    m_up = re.search(r'uptime\s+is\s+([^\r\n]+)', text, re.I)
    if m_up:
        uptime = m_up.group(1).strip()[:60]
    return {'model': model, 'version': version, 'uptime': uptime}


def parse_vlans(vendor: str, output: str) -> list[dict]:
    text = vendor_lib.clean_cli_output(output)
    vlans = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', '---', 'VLAN', 'VID', 'Total', 'The total')):
            continue
        # Match leading numeric VLAN ID (1..4094)
        m = re.match(r'^(\d{1,4})\s+(.+)$', s)
        if not m:
            continue
        vid = int(m.group(1))
        if not 1 <= vid <= 4094:
            continue
        rest = m.group(2).strip()
        parts = rest.split()
        name = parts[0] if parts else f'VLAN{vid}'
        if name.lower() in ('common', 'super', 'sub', 'active', 'default'):
            name = f'VLAN{vid}' if name.lower() != 'default' else 'default'
        ports = re.findall(r'\b(?:GE|XGE|Gi|Fa|Eth|Te|GigabitEthernet|FastEthernet|Eth-Trunk|Po)[\w/.-]+', rest, re.I)
        norm_ports = [network_ops.normalize_if_name(p) for p in ports]
        if vid not in vlans:
            vlans[vid] = {'id': vid, 'name': name[:32], 'ports': norm_ports}
        else:
            vlans[vid]['ports'] = list(dict.fromkeys([*vlans[vid]['ports'], *norm_ports]))
    return [vlans[k] for k in sorted(vlans)]


def parse_stp_summary(vendor: str, output: str) -> dict:
    text = vendor_lib.clean_cli_output(output)
    blocked = []
    mode = ''
    m_mode = re.search(r'\b(MSTP|RSTP|PVST|Rapid-PVST|STP)\b', text, re.I)
    if m_mode:
        mode = m_mode.group(1).upper()
    for line in text.splitlines():
        s = line.strip()
        if re.search(r'\b(DISCARDING|BLOCKING|BLK|ALTE|BACKUP)\b', s, re.I):
            m_if = re.search(r'\b((?:GE|XGE|Gi|Fa|Eth|GigabitEthernet|FastEthernet|Eth-Trunk)[\w/.-]+)\b', s, re.I)
            if m_if:
                blocked.append(network_ops.normalize_if_name(m_if.group(1)))
    is_root = bool(re.search(r'root\s+bridge\s+for|this\s+bridge\s+is\s+the\s+root|ROOT', text, re.I))
    return {'mode': mode, 'is_root': is_root, 'blocked_ports': list(dict.fromkeys(blocked))}


def parse_vrrp_summary(vendor: str, output: str) -> list[dict]:
    text = vendor_lib.clean_cli_output(output)
    groups = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', '---', 'VRID', 'Interface', 'Total')):
            continue
        m_state = re.search(r'\b(Master|Backup|Initialize|Active|Standby|Init)\b', s, re.I)
        m_ip = re.search(r'(\d+\.\d+\.\d+\.\d+)', s)
        if m_state and m_ip:
            m_if = re.search(r'\b((?:Vlanif|Vlan|GE|Gi|Eth|GigabitEthernet)[\w/.-]+)\b', s, re.I)
            m_id = re.search(r'\b(\d{1,3})\b', s)
            st = m_state.group(1)
            groups.append({
                'vrid': int(m_id.group(1)) if m_id else 0,
                'interface': network_ops.normalize_if_name(m_if.group(1)) if m_if else '',
                'state': st,
                'virtual_ip': m_ip.group(1),
                'ok': st.lower() in ('master', 'backup', 'active', 'standby'),
            })
    return groups


def parse_eth_trunks(vendor: str, output: str) -> list[dict]:
    text = vendor_lib.clean_cli_output(output)
    trunks = []
    current = None
    for line in text.splitlines():
        s = line.strip()
        m_hd = re.match(r'^(Eth-Trunk\d+|Bridge-Aggregation\d+|Route-Aggregation\d+|Po\d+|Ag\d+)\b', s, re.I)
        if m_hd:
            if current:
                trunks.append(current)
            st = 'up' if re.search(r'\b(UP|SU|RU)\b', s) else 'down' if re.search(r'\b(DOWN|SD)\b', s) else 'unknown'
            members = [network_ops.normalize_if_name(p) for p in re.findall(r'\b(?:GE|XGE|Gi|Fa|GigabitEthernet|Ten-GigabitEthernet)[\w/.-]+', s, re.I)]
            current = {'trunk': m_hd.group(1), 'status': st, 'members': members}
        elif current:
            for p in re.findall(r'\b(?:GE|XGE|Gi|Fa|GigabitEthernet|Ten-GigabitEthernet)[\w/.-]+', s, re.I):
                norm = network_ops.normalize_if_name(p)
                if norm not in current['members']:
                    current['members'].append(norm)
    if current:
        trunks.append(current)
    return trunks


def parse_bgp_peers(vendor: str, output: str) -> list[dict]:
    text = vendor_lib.clean_cli_output(output)
    peers = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', 'BGP', 'Peer', 'Neighbor', '---')):
            continue
        m = re.match(r'^(\d+\.\d+\.\d+\.\d+)\s+\d+\s+(\d+)\s+(.+)$', s)
        if not m:
            continue
        peer_ip, remote_as, rest = m.groups()
        parts = rest.split()
        last_tok = parts[-1] if parts else ''
        if last_tok.isdigit():
            state, ok = f'Established ({last_tok} pfx)', True
        elif 'established' in rest.lower():
            state, ok = 'Established', True
        else:
            state, ok = last_tok or 'Unknown', False
        peers.append({'peer_ip': peer_ip, 'remote_as': int(remote_as), 'state': state, 'ok': ok})
    return peers


def parse_route_summary(vendor: str, output: str) -> dict:
    text = vendor_lib.clean_cli_output(output)
    counts = {}
    default_gws = []
    static_routes = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', '---', 'Route', 'Destination', 'Codes:', 'Gateway')):
            continue
        # Huawei/H3C: 0.0.0.0/0  Static  60  0  RD  10.0.0.1  GE0/0/0
        m_vrp = re.match(r'^(\d+\.\d+\.\d+\.\d+/\d+)\s+([A-Za-z_]+)\s+\d+\s+\d+\s+\S+\s+(\d+\.\d+\.\d+\.\d+)', s)
        if m_vrp:
            dst, proto, nh = m_vrp.groups()
            counts[proto] = counts.get(proto, 0) + 1
            if dst == '0.0.0.0/0':
                default_gws.append(nh)
            elif proto.lower() == 'static' and len(static_routes) < 30:
                static_routes.append({'prefix': dst, 'next_hop': nh})
            continue
        # Cisco/Ruijie: O    10.0.2.0/24 [110/2] via 10.0.12.1
        m_ios = re.match(r'^([A-Z]\*?(?:\s+[A-Z0-9]{1,2})?)\s+(\d+\.\d+\.\d+\.\d+(?:/\d+)?).*?(?:via\s+(\d+\.\d+\.\d+\.\d+)|directly connected)', s)
        if m_ios:
            code, dst, nh = m_ios.groups()
            proto = {'C': 'Direct', 'L': 'Local', 'S': 'Static', 'O': 'OSPF', 'B': 'BGP', 'D': 'EIGRP'}.get(code[0], code)
            counts[proto] = counts.get(proto, 0) + 1
            if dst.startswith('0.0.0.0/0') and nh:
                default_gws.append(nh)
            elif proto == 'Static' and nh and len(static_routes) < 30:
                static_routes.append({'prefix': dst, 'next_hop': nh})
    return {
        'total': sum(counts.values()),
        'counts_by_protocol': counts,
        'default_gateways': list(dict.fromkeys(default_gws)),
        'static_routes': static_routes,
    }


def parse_security_summary(vendor: str, acl_out: str = '', nat_out: str = '', zone_out: str = '') -> dict:
    acl_text = vendor_lib.clean_cli_output(acl_out)
    nat_text = vendor_lib.clean_cli_output(nat_out)
    zone_text = vendor_lib.clean_cli_output(zone_out)

    acls = []
    for m in re.finditer(r'(?:Basic|Advanced|Standard|Extended)?\s*(?:IP\s+)?(?:ACL|access\s+list)\s+([\w-]+)', acl_text, re.I):
        val = m.group(1)
        if val.lower() in ('all', 'number', 'name', 'ipv4', 'ipv6'):
            continue
        if val not in acls and len(acls) < 40:
            acls.append(val)
    nat_lines = [ln for ln in nat_text.splitlines() if re.search(r'\d+\.\d+\.\d+\.\d+', ln)]
    zones = []
    for m in re.finditer(r'(?:^|\n)\s*(?:zone\s+|security-zone\s+name\s+|)(trust|untrust|dmz|local|[\w-]+)\s*(?:\n|$|priority)', zone_text, re.I):
        z = m.group(1)
        if z.lower() not in ('firewall', 'display', 'show', 'interface') and z not in zones and len(zones) < 20:
            zones.append(z)
    return {'acls': acls, 'acl_count': len(acls), 'nat_entries': len(nat_lines), 'zones': zones}


def detect_anomalies(devices_list: list[dict]) -> list[dict]:
    """Scan structured datacenter atlas for operational risks and misconfigurations."""
    anomalies = []
    for dev in devices_list:
        name = dev['name']
        path = dev['path']
        # 1. Interface down while IP assigned
        for iface in dev.get('interfaces', []):
            if iface.get('ip') and not iface.get('up'):
                anomalies.append({
                    'severity': 'high',
                    'category': 'interface',
                    'device': name,
                    'path': path,
                    'message': f"三层接口 {iface['interface']} ({iface['ip']}) 当前处于 DOWN 状态（PHY:{iface.get('physical')}/PROTO:{iface.get('protocol')}）",
                })
        # 2. OSPF non-Full peers
        for peer in dev.get('ospf_peers', []):
            if not peer.get('ok'):
                anomalies.append({
                    'severity': 'high',
                    'category': 'ospf',
                    'device': name,
                    'path': path,
                    'message': f"OSPF 邻居 {peer['router_id']} ({peer.get('interface') or '-'}) 状态异常：{peer['state']}",
                })
        # 3. BGP non-Established peers
        for peer in dev.get('bgp_peers', []):
            if not peer.get('ok'):
                anomalies.append({
                    'severity': 'high',
                    'category': 'bgp',
                    'device': name,
                    'path': path,
                    'message': f"BGP 邻居 {peer['peer_ip']} (AS {peer['remote_as']}) 未建连：{peer['state']}",
                })
        # 4. VRRP abnormal state
        for vg in dev.get('vrrp', []):
            if not vg.get('ok'):
                anomalies.append({
                    'severity': 'high',
                    'category': 'vrrp',
                    'device': name,
                    'path': path,
                    'message': f"VRRP 组 {vg['vrid']} ({vg['interface']} {vg['virtual_ip']}) 状态异常：{vg['state']}",
                })
        # 5. STP blocked ports
        stp = dev.get('stp') or {}
        for bp in stp.get('blocked_ports', []):
            anomalies.append({
                'severity': 'info',
                'category': 'stp',
                'device': name,
                'path': path,
                'message': f"STP 阻塞/替代端口：{bp}（模式 {stp.get('mode') or 'STP'}）",
            })
    return anomalies


def render_atlas_markdown(atlas: dict) -> str:
    """Render a compact, AI- and human-friendly Markdown datacenter architecture brief."""
    summary = atlas.get('summary') or {}
    lines = [
        f"# 机房全景架构测绘报告（{atlas.get('created_at', '')}）",
        "",
        f"- **测绘设备数**：{summary.get('device_count', 0)} 台 | **三层接口**：{summary.get('interface_count', 0)}（UP {summary.get('interfaces_up', 0)}）",
        f"- **物理互联链路**：{summary.get('link_count', 0)} 条 | **OSPF 邻居**：{summary.get('ospf_full', 0)}/{summary.get('ospf_total', 0)} Full | **BGP 邻居**：{summary.get('bgp_ok', 0)}/{summary.get('bgp_total', 0)} Established",
        f"- **发现隐患/提醒**：{len(atlas.get('anomalies') or [])} 项",
        "",
    ]
    anomalies = atlas.get('anomalies') or []
    if anomalies:
        lines.append("## 健康体检与隐患告警")
        for a in anomalies:
            lines.append(f"- [{a['severity'].upper()}] **{a['device']}**：{a['message']}")
        lines.append("")

    lines.append("## 设备清单与角色画像")
    lines.append("| 设备名 | 厂商 | 型号/版本 | 接口(UP/总) | VLAN数 | OSPF | BGP | 默认网关 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for d in atlas.get('devices', []):
        ifs = d.get('interfaces') or []
        up_cnt = sum(1 for i in ifs if i.get('up'))
        ospf = d.get('ospf_peers') or []
        bgp = d.get('bgp_peers') or []
        ver = d.get('version_info') or {}
        gws = ', '.join((d.get('routes') or {}).get('default_gateways') or []) or '-'
        lines.append(
            f"| {d['name']} | {d['vendor']} | {ver.get('model') or ver.get('version') or '-'} "
            f"| {up_cnt}/{len(ifs)} | {len(d.get('vlans') or [])} "
            f"| {sum(1 for p in ospf if p.get('ok'))}/{len(ospf)} "
            f"| {sum(1 for p in bgp if p.get('ok'))}/{len(bgp)} | {gws} |"
        )
    lines.append("")

    edges = (atlas.get('topology') or {}).get('graph', {}).get('links') or []
    if edges:
        id2name = {n.get('id'): n.get('name') for n in (atlas.get('topology') or {}).get('devices', [])}
        lines.append("## 物理拓扑互联矩阵")
        for e in edges:
            a = id2name.get(e.get('source'), e.get('source'))
            b = id2name.get(e.get('target'), e.get('target'))
            lines.append(
                f"- `{a}` ({e.get('source_port', '')} {e.get('source_ip', '')}) ↔ "
                f"`{b}` ({e.get('target_port', '')} {e.get('target_ip', '')}) [{e.get('status', 'unknown')}]"
            )
    return '\n'.join(lines)


def slice_config_sections(config_text: str, query: str, *, max_lines: int = 160) -> dict:
    """Extract only matching top-level configuration blocks (e.g., interface GE0/0/1, ospf, acl, bgp) so AI never blows context."""
    cleaned = vendor_lib.clean_cli_output(config_text)
    if not isinstance(query, str) or not query.strip():
        raise ValueError('请提供要提取的配置段关键词（如 interface GE0/0/1、ospf、bgp、acl、vlan）')
    q = query.strip()
    try:
        rx = re.compile(q, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(q), re.IGNORECASE)

    # Split running-config into logical top-level blocks (VRP/Comware use `#`, IOS/RGOS use `!` and indentation)
    blocks = []
    cur = []
    for raw_line in cleaned.splitlines():
        if raw_line.strip() in ('#', '!') or not raw_line.strip():
            if cur:
                blocks.append(cur)
                cur = []
            continue
        is_indented = raw_line.startswith((' ', '\t'))
        if not is_indented and cur:
            # Start a new block when another top-level statement appears after an indented block
            if any(ln.startswith((' ', '\t')) for ln in cur) or len(cur) >= 1:
                blocks.append(cur)
                cur = [raw_line]
                continue
        cur.append(raw_line)
    if cur:
        blocks.append(cur)

    matched = [blk for blk in blocks if any(rx.search(ln) for ln in blk)]
    out_lines = []
    truncated = False
    for blk in matched:
        if len(out_lines) + len(blk) + 1 > max_lines:
            remaining = max_lines - len(out_lines)
            if remaining > 0:
                out_lines.extend(blk[:remaining])
            truncated = True
            break
        if out_lines:
            out_lines.append('#')
        out_lines.extend(blk)

    return {
        'query': q,
        'matched_blocks': len(matched),
        'total_lines': len(out_lines),
        'truncated': truncated,
        'content': '\n'.join(out_lines),
    }


VALID_SCOPES = ('basic', 'l2', 'routing', 'security')


def normalize_scopes(scopes) -> tuple[str, ...]:
    """Normalize optional Atlas collection scopes; defaults to all 4 scopes."""
    if scopes is None:
        return VALID_SCOPES
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(',') if s.strip()]
    if not isinstance(scopes, (list, tuple, set)):
        raise ValueError('scopes 必须是字符串列表（可选 basic/l2/routing/security）')
    if not scopes:
        return VALID_SCOPES
    chosen = []
    for item in scopes:
        key = str(item or '').strip().lower()
        if key not in VALID_SCOPES:
            raise ValueError(f'未知测绘维度：{item}（可选 basic/l2/routing/security）')
        if key not in chosen:
            chosen.append(key)
    if 'basic' not in chosen:
        chosen.insert(0, 'basic')
    return tuple(chosen)


def collect_device_atlas(path: str, vendor: str, name: str, env: str, send_cmd_fn, *,
                         timeout: int = 10, port: int = 0, scopes=None) -> dict:
    """Collect L1/L2/L3/Routing/HA/Security profile for a single connected device according to requested scopes."""
    active_scopes = normalize_scopes(scopes)
    scope_set = set(active_scopes)
    profile = vendor_lib.get_vendor(vendor)
    cmds = ATLAS_COMMANDS.get(vendor, ATLAS_COMMANDS['generic'])

    def safe_run(cmd: str) -> str:
        if not cmd:
            return ''
        res = send_cmd_fn(path, cmd, timeout=timeout)
        if res.get('success') and res.get('command_ok', True):
            return res.get('output', '')
        return ''

    ver_out = safe_run(cmds['version'])
    if_out = safe_run(profile.if_brief_cmd)
    lldp_out = safe_run(profile.lldp_cmd)
    neighbors = network_ops.parse_neighbors(vendor, lldp_out)
    if not neighbors and profile.lldp_fallback_cmd:
        neighbors = network_ops.parse_neighbors(vendor, safe_run(profile.lldp_fallback_cmd))

    ospf_peers = network_ops.parse_ospf_peers(vendor, safe_run(profile.ospf_cmd)) if 'routing' in scope_set else []
    bgp_peers = parse_bgp_peers(vendor, safe_run(cmds['bgp'])) if 'routing' in scope_set else []
    vlans = parse_vlans(vendor, safe_run(cmds['vlan'])) if 'l2' in scope_set else []
    stp = parse_stp_summary(vendor, safe_run(cmds['stp'])) if 'l2' in scope_set else {'mode': '', 'is_root': False, 'blocked_ports': []}
    vrrp = parse_vrrp_summary(vendor, safe_run(cmds['vrrp'])) if 'l2' in scope_set else []
    trunks = parse_eth_trunks(vendor, safe_run(cmds['trunk'])) if 'l2' in scope_set else []
    routes = parse_route_summary(vendor, safe_run(cmds['routes'])) if 'routing' in scope_set else {
        'total': 0, 'counts_by_protocol': {}, 'default_gateways': [], 'static_routes': [],
    }
    security = parse_security_summary(
        vendor,
        safe_run(cmds['acl']),
        safe_run(cmds['nat']),
        safe_run(cmds['zones']),
    ) if 'security' in scope_set else {'acls': [], 'acl_count': 0, 'nat_entries': 0, 'zones': []}
    interfaces = network_ops.parse_interface_brief(vendor, if_out)
    version_info = parse_version_info(vendor, ver_out)
    detected_vendor, detected_host = onboarding.detect_vendor_and_hostname('', ver_out)

    return {
        'path': path,
        'name': name,
        'vendor': vendor,
        'port': port,
        'scopes': list(active_scopes),
        'detected_vendor': detected_vendor,
        'detected_hostname': detected_host,
        'env': env,
        'version_info': version_info,
        'interfaces': interfaces,
        'neighbors': neighbors,
        'ospf_peers': ospf_peers,
        'bgp_peers': bgp_peers,
        'vlans': vlans,
        'stp': stp,
        'vrrp': vrrp,
        'trunks': trunks,
        'routes': routes,
        'security': security,
        'collected_at': time.strftime('%H:%M:%S'),
    }


def assemble_network_atlas(device_atlases: list[dict], existing_topology: dict | None = None) -> dict:
    """Combine per-device atlas profiles into a unified datacenter blueprint + topology + anomaly report."""
    facts_by_path = {
        d['path']: {
            'path': d['path'],
            'name': d['name'],
            'vendor': d['vendor'],
            'port': d.get('port') or 0,
            'interfaces': d['interfaces'],
            'neighbors': d['neighbors'],
            'ospf_peers': d['ospf_peers'],
        }
        for d in device_atlases
    }
    topo = network_ops.build_discovered_topology(facts_by_path, existing_topology)
    anomalies = detect_anomalies(device_atlases)

    total_ifs = sum(len(d.get('interfaces') or []) for d in device_atlases)
    up_ifs = sum(sum(1 for i in (d.get('interfaces') or []) if i.get('up')) for d in device_atlases)
    ospf_total = sum(len(d.get('ospf_peers') or []) for d in device_atlases)
    ospf_full = sum(sum(1 for p in (d.get('ospf_peers') or []) if p.get('ok')) for d in device_atlases)
    bgp_total = sum(len(d.get('bgp_peers') or []) for d in device_atlases)
    bgp_ok = sum(sum(1 for p in (d.get('bgp_peers') or []) if p.get('ok')) for d in device_atlases)

    all_scopes = list(dict.fromkeys(
        s for d in device_atlases for s in (d.get('scopes') or VALID_SCOPES)
    )) or list(VALID_SCOPES)
    atlas = {
        'id': uuid4().hex,
        'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'scopes': all_scopes,
        'summary': {
            'device_count': len(device_atlases),
            'interface_count': total_ifs,
            'interfaces_up': up_ifs,
            'link_count': len((topo.get('graph') or {}).get('links') or []),
            'ospf_total': ospf_total,
            'ospf_full': ospf_full,
            'bgp_total': bgp_total,
            'bgp_ok': bgp_ok,
            'anomaly_count': len(anomalies),
        },
        'devices': device_atlases,
        'anomalies': anomalies,
        'topology': topo,
    }
    atlas['markdown'] = render_atlas_markdown(atlas)
    return atlas


def save_atlas_file(atlas_dir: str, atlas: dict):
    os.makedirs(atlas_dir, exist_ok=True)
    target = os.path.join(atlas_dir, 'latest.json')
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.ensp-atlas-', suffix='.tmp', dir=atlas_dir)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(atlas, f, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def load_latest_atlas(atlas_dir: str) -> dict | None:
    path = os.path.join(atlas_dir, 'latest.json')
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None
