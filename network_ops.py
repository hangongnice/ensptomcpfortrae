"""Live network telemetry parsing, LLDP/CDP topology auto-discovery, Path Trace, and Ping parsing."""
import math
import re

from vendors import clean_cli_output


def normalize_if_name(name: str) -> str:
    """Normalize vendor interface abbreviations (GE0/0/1, Gi0/0/1, GigabitEthernet0/0/1 -> GE0/0/1)."""
    raw = (name or '').strip()
    if not raw:
        return ''
    replacements = [
        (r'^Ten-?GigabitEthernet', 'XGE'),
        (r'^10GE', 'XGE'),
        (r'^GigabitEthernet', 'GE'),
        (r'^GigabitEth', 'GE'),
        (r'^Gi(?=\d)', 'GE'),
        (r'^FastEthernet', 'FE'),
        (r'^Fa(?=\d)', 'FE'),
        (r'^Ethernet', 'Eth'),
        (r'^LoopBack', 'Lo'),
        (r'^Loopback', 'Lo'),
        (r'^Vlanif', 'Vlanif'),
        (r'^Vlan-interface', 'Vlanif'),
        (r'^Serial', 'S'),
    ]
    out = raw
    for pat, rep in replacements:
        out = re.sub(pat, rep, out, flags=re.IGNORECASE)
    return out


def parse_interface_brief(vendor: str, output: str) -> list[dict]:
    """Parse interface IP & UP/DOWN table across VRP, Comware, IOS, and RGOS."""
    text = clean_cli_output(output)
    results = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', 'Interface', '---', '*', 'PHY:', 'Protocol')):
            continue
        parts = s.split()
        if len(parts) < 4:
            continue
        # Huawei VRP: GigabitEthernet0/0/0  10.0.1.1/24  up  up
        if vendor in ('vrp', 'comware'):
            # VRP style: IF  IP/MASK  PHY  PROTO
            m_vrp = re.match(
                r'^([A-Za-z][\w/.-]+)\s+(\d+\.\d+\.\d+\.\d+(?:/\d+)?|unassigned|--)\s+'
                r'(\*?up|\*?down|adm\s+down)\s+(up|down|\(s\))',
                s, re.I,
            )
            if m_vrp:
                ifname, ip, phy, proto = m_vrp.groups()
                up = 'up' in phy.lower() and 'up' in proto.lower() and 'down' not in phy.lower()
                results.append({
                    'interface': normalize_if_name(ifname),
                    'raw_interface': ifname,
                    'ip': '' if ip.lower() in ('unassigned', '--') else ip,
                    'physical': phy.lower(),
                    'protocol': proto.lower(),
                    'up': up,
                })
                continue
            # Comware style: GE0/0  UP  UP  10.0.1.1/24
            m_com = re.match(
                r'^([A-Za-z][\w/.-]+)\s+(UP|DOWN|ADM)\s+(UP|DOWN)\s+(\d+\.\d+\.\d+\.\d+(?:/\d+)?|--)',
                s, re.I,
            )
            if m_com:
                ifname, phy, proto, ip = m_com.groups()
                results.append({
                    'interface': normalize_if_name(ifname),
                    'raw_interface': ifname,
                    'ip': '' if ip == '--' else ip,
                    'physical': phy.lower(),
                    'protocol': proto.lower(),
                    'up': phy.upper() == 'UP' and proto.upper() == 'UP',
                })
                continue
        # Cisco IOS / Ruijie RGOS: GigabitEthernet0/0  10.0.1.1  YES manual up  up
        m_ios = re.match(
            r'^([A-Za-z][\w/.-]+)\s+(\d+\.\d+\.\d+\.\d+|unassigned)\s+\S+\s+\S+\s+'
            r'(administratively\s+down|up|down)\s+(up|down)',
            s, re.I,
        )
        if m_ios:
            ifname, ip, phy, proto = m_ios.groups()
            results.append({
                'interface': normalize_if_name(ifname),
                'raw_interface': ifname,
                'ip': '' if ip.lower() == 'unassigned' else ip,
                'physical': phy.lower(),
                'protocol': proto.lower(),
                'up': phy.lower() == 'up' and proto.lower() == 'up',
            })
    return results


def parse_neighbors(vendor: str, output: str) -> list[dict]:
    """Parse LLDP / CDP neighbor tables into [{local_if, remote_name, remote_if}]."""
    text = clean_cli_output(output)
    neighbors = []

    # Cisco CDP detail blocks
    if 'Device ID:' in text:
        blocks = re.split(r'-{5,}', text)
        for blk in blocks:
            m_dev = re.search(r'Device ID:\s*([^\s,(]+)', blk)
            m_if = re.search(r'Interface:\s*([^,\s]+).*?Port ID[^:]*:\s*([^\s,]+)', blk, re.S)
            if m_dev and m_if:
                remote = m_dev.group(1).split('.')[0]
                neighbors.append({
                    'local_if': normalize_if_name(m_if.group(1)),
                    'remote_name': remote,
                    'remote_if': normalize_if_name(m_if.group(2)),
                })
        if neighbors:
            return neighbors

    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', '---', 'Local', 'System', 'Device', 'Capability', 'Total')):
            continue
        parts = s.split()
        if len(parts) < 3:
            continue
        # Huawei VRP `display lldp neighbor brief`: LocalIntf  NeighborDev  NeighborIntf  Exptime
        if vendor in ('vrp', 'comware'):
            if re.match(r'^(?:GE|XGE|FE|Eth|Gigabit|Ten|10GE|S|Serial)', parts[0], re.I):
                neighbors.append({
                    'local_if': normalize_if_name(parts[0]),
                    'remote_name': parts[1].split('.')[0],
                    'remote_if': normalize_if_name(parts[2]),
                })
                continue
        # IOS / RGOS `show lldp neighbors`: DeviceID  LocalIntf  Hold-time  Capability  PortID
        if len(parts) >= 4 and re.match(r'^(?:Gi|Fa|Te|Eth|GE|FE|Gigabit)', parts[1], re.I):
            neighbors.append({
                'local_if': normalize_if_name(parts[1]),
                'remote_name': parts[0].split('.')[0],
                'remote_if': normalize_if_name(parts[-1]),
            })
    return neighbors


def parse_ospf_peers(vendor: str, output: str) -> list[dict]:
    text = clean_cli_output(output)
    peers = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(('<', '[', 'OSPF', 'Area', 'Neighbor', 'Router', '---')):
            continue
        m_ip = re.search(r'(\d+\.\d+\.\d+\.\d+)', s)
        m_state = re.search(r'\b(Full(?:/\S+)?|Init(?:/\S+)?|2-?Way(?:/\S+)?|ExStart(?:/\S+)?|Exchange(?:/\S+)?|Loading(?:/\S+)?|Down)\b', s, re.I)
        if m_ip and m_state:
            st = m_state.group(1)
            m_if = re.search(r'\b((?:GE|Gi|Fa|Eth|GigabitEthernet|FastEthernet|Vlanif|LoopBack)[\w/.-]+)\b', s, re.I)
            peers.append({
                'router_id': m_ip.group(1),
                'interface': normalize_if_name(m_if.group(1)) if m_if else '',
                'state': st,
                'ok': st.lower().startswith('full'),
            })
    return peers


def parse_ping_output(vendor: str, output: str) -> dict:
    text = clean_cli_output(output)
    sent = received = 0
    loss_pct = 100.0
    avg_ms = None

    m_vrp = re.search(r'(\d+)\s+packet\(s\)\s+transmitted.*?(\d+)\s+packet\(s\)\s+received.*?([\d.]+)%\s+packet\s+loss', text, re.S | re.I)
    m_ios = re.search(r'Success rate is\s+(\d+)\s+percent\s*\((\d+)/(\d+)\)', text, re.I)
    if m_vrp:
        sent, received, loss_pct = int(m_vrp.group(1)), int(m_vrp.group(2)), float(m_vrp.group(3))
    elif m_ios:
        received, sent = int(m_ios.group(2)), int(m_ios.group(3))
        loss_pct = round(100.0 - float(m_ios.group(1)), 1)

    m_rtt = re.search(r'min/avg/max\s*=\s*[\d.]+/([\d.]+)/[\d.]+\s*ms', text, re.I)
    if m_rtt:
        avg_ms = float(m_rtt.group(1))

    return {
        'sent': sent,
        'received': received,
        'loss_pct': loss_pct,
        'avg_ms': avg_ms,
        'reachable': received > 0,
        'raw': text.strip(),
    }


def parse_tracert_hops(output: str) -> list[dict]:
    text = clean_cli_output(output)
    hops = []
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r'^(\d{1,2})\s+(.+)$', s)
        if not m:
            continue
        hop_no = int(m.group(1))
        rest = m.group(2)
        m_ip = re.search(r'(\d+\.\d+\.\d+\.\d+)', rest)
        m_ms = re.search(r'([\d.]+)\s*ms', rest, re.I)
        hops.append({
            'hop': hop_no,
            'ip': m_ip.group(1) if m_ip else '',
            'rtt_ms': float(m_ms.group(1)) if m_ms else None,
            'timeout': m_ip is None,
        })
    return hops


def build_discovered_topology(facts_by_path: dict, existing_topology: dict | None = None) -> dict:
    """Merge live LLDP/CDP & interface facts into a topology graph with coordinates & IP metadata."""
    existing = existing_topology if isinstance(existing_topology, dict) else {}
    existing_positions = dict((existing.get('graph') or {}).get('positions') or {})
    existing_zones = list((existing.get('graph') or {}).get('zones') or [])
    existing_by_name = {d.get('name'): d for d in existing.get('devices', []) if isinstance(d, dict) and d.get('name')}

    nodes = []
    name_to_id = {}
    id_to_path = {}
    positions = {}

    # 1. Add every inspected device
    items = list(facts_by_path.values())
    for idx, fact in enumerate(items):
        name = fact['name']
        prev = existing_by_name.get(name, {})
        nid = str(prev.get('id') or f'dev-{idx + 1}')
        name_to_id[name] = nid
        id_to_path[nid] = fact['path']
        node_entry = {
            'id': nid,
            'name': name,
            'model': prev.get('model') or ('Switch' if 'sw' in name.lower() else 'Firewall' if 'fw' in name.lower() else 'Router'),
            'vendor': fact.get('vendor', 'vrp'),
            'path': fact['path'],
            'port': fact.get('port') or prev.get('port') or 0,
        }
        if prev.get('host'):
            node_entry['host'] = prev['host']
        if prev.get('transport'):
            node_entry['transport'] = prev['transport']
        nodes.append(node_entry)
        if prev.get('id') in existing_positions:
            positions[nid] = existing_positions[prev['id']]

    # 2. Add any remote LLDP/CDP neighbor not yet in nodes
    for fact in items:
        for nb in fact.get('neighbors', []):
            rname = nb.get('remote_name')
            if rname and rname not in name_to_id:
                prev = existing_by_name.get(rname, {})
                nid = str(prev.get('id') or f'ext-{len(nodes) + 1}')
                name_to_id[rname] = nid
                nodes.append({
                    'id': nid,
                    'name': rname,
                    'model': prev.get('model') or ('Switch' if 'sw' in rname.lower() else 'Router'),
                    'port': prev.get('port') or 0,
                })
                if prev.get('id') in existing_positions:
                    positions[nid] = existing_positions[prev['id']]

    # Auto-layout any node without saved coordinates in a balanced ring
    missing = [n for n in nodes if n['id'] not in positions]
    for i, node in enumerate(missing):
        angle = (2 * math.pi * i / max(len(missing), 1)) - math.pi / 2
        positions[node['id']] = [round(460 + math.cos(angle) * 240, 1), round(270 + math.sin(angle) * 160, 1)]

    # Build IP lookup per (device_name, norm_if)
    if_lookup = {}
    for fact in items:
        for iface in fact.get('interfaces', []):
            if_lookup[(fact['name'], iface['interface'])] = iface

    # 3. Deduplicate links
    seen_edges = set()
    edges = []
    links = []
    for fact in items:
        src_name = fact['name']
        src_id = name_to_id[src_name]
        for nb in fact.get('neighbors', []):
            dst_name = nb.get('remote_name')
            if not dst_name or dst_name not in name_to_id or dst_name == src_name:
                continue
            dst_id = name_to_id[dst_name]
            src_port = nb.get('local_if', '')
            dst_port = nb.get('remote_if', '')
            pair = tuple(sorted([(src_id, src_port), (dst_id, dst_port)]))
            if pair in seen_edges:
                continue
            seen_edges.add(pair)
            src_info = if_lookup.get((src_name, src_port), {})
            dst_info = if_lookup.get((dst_name, dst_port), {})
            if 'up' in src_info and 'up' in dst_info:
                status = 'up' if (src_info['up'] and dst_info['up']) else 'down'
            elif 'up' in src_info:
                status = 'up' if src_info['up'] else 'down'
            else:
                status = 'unknown'
            links.append([src_name, dst_name])
            edges.append({
                'source': src_id,
                'target': dst_id,
                'source_port': src_port,
                'target_port': dst_port,
                'source_ip': src_info.get('ip', ''),
                'target_ip': dst_info.get('ip', ''),
                'status': status,
            })

    return {
        'filename': existing.get('filename') or 'lldp-discovered.json',
        'discovered': True,
        'devices': nodes,
        'links': links,
        'graph': {
            'positions': positions,
            'links': edges,
            'zones': existing_zones,
        },
    }
