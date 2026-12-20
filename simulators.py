"""Multi-simulator discovery & importers: eNSP, GNS3 REST v2, EVE-NG / PNETLab."""
import re
from urllib.parse import quote, urlsplit
import httpx

SCAN_PRESETS = [
    {'id': 'ensp', 'label': '华为 eNSP Classic', 'host': '127.0.0.1', 'start': 2000, 'end': 2050, 'vendor': 'vrp'},
    {'id': 'gns3', 'label': 'GNS3 默认控制台', 'host': '127.0.0.1', 'start': 5000, 'end': 5100, 'vendor': 'ios'},
    {'id': 'eveng', 'label': 'EVE-NG / PNETLab', 'host': '192.168.100.10', 'start': 32769, 'end': 32850, 'vendor': 'ios'},
]


_COMWARE_BRAND_RE = re.compile(r'\b(?:h3c|comware|hcl)\b|h3cvsr', re.I)
_COMWARE_MODEL_RE = re.compile(r'\b(?:s51\w*|msr\w*)\b', re.I)
_RGOS_RE = re.compile(r'\b(?:ruijie|rgos|star-?os)\b|\brg[-_]', re.I)
_IOS_RE = re.compile(
    r'\b(?:cisco|ios|ios-?xe|iosv\w*|iol|iou|csr\d*|nx-?os|nexus|asa\d*|dynamips|vios\w*|c(?:7200|3725|2691|3640))\b',
    re.I,
)
_VRP_BRAND_RE = re.compile(r'\b(?:huawei|vrp|cloudengine|quidway)\b', re.I)
_VRP_MODEL_RE = re.compile(
    r'\b(?:ar\d+\w*|ar[-_]\w*|ne40\w*|ce(?:68|128)\w*|usg\w*|s(?:57|37)\w*|lsw\d*)\b',
    re.I,
)


def infer_vendor_from_hint(text: str) -> str:
    raw = text or ''
    if _COMWARE_BRAND_RE.search(raw):
        return 'comware'
    if _RGOS_RE.search(raw):
        return 'rgos'
    if _VRP_BRAND_RE.search(raw):
        return 'vrp'
    if _IOS_RE.search(raw):
        return 'ios'
    if _VRP_MODEL_RE.search(raw):
        return 'vrp'
    if _COMWARE_MODEL_RE.search(raw):
        return 'comware'
    return 'generic'


def infer_model_from_hint(text: str) -> str:
    low = (text or '').lower()
    if any(k in low for k in ('fw', 'usg', 'asa', 'firewall', 'forti', 'palo')):
        return 'Firewall'
    if any(k in low for k in ('lsw', 'sw', 'switch', 'ce', 's57', 's37', 'nexus', 'iosvl2')):
        return 'Switch'
    if any(k in low for k in ('pc', 'vpcs', 'client', 'host', 'ubuntu', 'linux', 'win')):
        return 'PC'
    if any(k in low for k in ('cloud', 'nat', 'internet')):
        return 'Cloud'
    return 'Router'


def _clean_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError('请输入模拟器服务地址')
    url = base_url.strip().rstrip('/')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('服务地址必须是有效的 http:// 或 https:// URL')
    return url


def parse_gns3_project(project: dict, nodes: list, links: list, default_host: str) -> dict:
    """Convert GNS3 REST v2 nodes & links into unified inventory specs + topology graph."""
    devices_to_register = []
    topo_devices = []
    positions = {}
    id_to_name = {}
    id_to_node = {}

    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        nid = str(node.get('node_id') or '')
        name = str(node.get('name') or nid or 'Node').strip()
        if not nid:
            continue
        console_port = node.get('console')
        console_type = str(node.get('console_type') or 'telnet').lower()
        raw_host = str(node.get('console_host') or '').strip()
        host = default_host if raw_host in ('', '0.0.0.0', '::', 'localhost') else raw_host
        hint = f"{name} {node.get('node_type', '')} {node.get('symbol', '')}"
        vendor = infer_vendor_from_hint(hint)
        model = infer_model_from_hint(hint)
        port_int = int(console_port) if isinstance(console_port, int) and 1 <= console_port <= 65535 else 0

        id_to_name[nid] = name
        id_to_node[nid] = node
        topo_devices.append({
            'id': nid,
            'name': name,
            'model': model,
            'vendor': vendor,
            'host': host if port_int else '',
            'port': port_int,
            'transport': 'telnet' if console_type == 'telnet' and port_int else None,
        })
        x, y = node.get('x'), node.get('y')
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            positions[nid] = [float(x), float(y)]
        if port_int and console_type == 'telnet':
            devices_to_register.append({
                'name': name,
                'transport': 'telnet',
                'vendor': vendor,
                'host': host,
                'port': port_int,
                'env': 'simulator',
            })

    topo_links = []
    edges = []
    for link in links or []:
        if not isinstance(link, dict):
            continue
        endpoints = link.get('nodes') or []
        if len(endpoints) != 2:
            continue
        a_ep, b_ep = endpoints[0], endpoints[1]
        src, dst = str(a_ep.get('node_id') or ''), str(b_ep.get('node_id') or '')
        if src not in id_to_name or dst not in id_to_name:
            continue
        topo_links.append([id_to_name[src], id_to_name[dst]])
        a_lbl = (a_ep.get('label') or {}).get('text') or f"p{a_ep.get('adapter_number', 0)}/{a_ep.get('port_number', 0)}"
        b_lbl = (b_ep.get('label') or {}).get('text') or f"p{b_ep.get('adapter_number', 0)}/{b_ep.get('port_number', 0)}"
        edges.append({
            'source': src,
            'target': dst,
            'source_port': str(a_lbl),
            'target_port': str(b_lbl),
        })

    return {
        'simulator': 'gns3',
        'project_name': str(project.get('name') or 'GNS3-Lab'),
        'devices': devices_to_register,
        'topology': {
            'filename': f"{project.get('name') or 'gns3-lab'}.gns3",
            'simulator': 'gns3',
            'devices': topo_devices,
            'links': topo_links,
            'graph': {'positions': positions, 'links': edges, 'zones': []},
        },
    }


def fetch_gns3_lab(base_url: str, project_id: str | None = None, username: str = '',
                   password: str = '', *, verify_tls: bool = True) -> dict:
    url = _clean_base_url(base_url)
    default_host = urlsplit(url).hostname or '127.0.0.1'
    auth = (username, password) if username else None
    with httpx.Client(timeout=10.0, verify=verify_tls, auth=auth) as client:
        resp = client.get(f'{url}/v2/projects')
        resp.raise_for_status()
        projects = resp.json()
        if not isinstance(projects, list) or not projects:
            raise ValueError('GNS3 中未找到任何项目')
        chosen = None
        if project_id:
            chosen = next((p for p in projects if p.get('project_id') == project_id or p.get('name') == project_id), None)
            if not chosen:
                raise ValueError(f'未找到 GNS3 项目：{project_id}')
        else:
            chosen = next((p for p in projects if p.get('status') == 'opened'), projects[0])
        pid = quote(str(chosen['project_id']), safe='')
        nodes_resp = client.get(f'{url}/v2/projects/{pid}/nodes')
        nodes_resp.raise_for_status()
        links_resp = client.get(f'{url}/v2/projects/{pid}/links')
        links_resp.raise_for_status()
        nodes = nodes_resp.json()
        links = links_resp.json()
    return parse_gns3_project(chosen, nodes, links, default_host)


def parse_eveng_lab(lab_name: str, nodes_map: dict, topo_list: list, host: str) -> dict:
    """Convert EVE-NG / PNETLab API nodes & topology into unified specs + topology graph."""
    devices_to_register = []
    topo_devices = []
    positions = {}
    id_to_name = {}

    for raw_id, node in (nodes_map or {}).items():
        if not isinstance(node, dict):
            continue
        nid = str(node.get('id') or raw_id)
        name = str(node.get('name') or f'Node-{nid}').strip()
        hint = f"{name} {node.get('template', '')} {node.get('image', '')} {node.get('icon', '')}"
        vendor = infer_vendor_from_hint(hint)
        model = infer_model_from_hint(hint)
        url_field = str(node.get('url') or '')
        m = re.search(r'telnet://([^:/]+):(\d+)', url_field, re.I)
        port_int = int(m.group(2)) if m else 0
        console_host = host if (not m or m.group(1) in ('0.0.0.0', '127.0.0.1', 'localhost')) else m.group(1)

        id_to_name[nid] = name
        topo_devices.append({
            'id': nid,
            'name': name,
            'model': model,
            'vendor': vendor,
            'host': console_host if port_int else '',
            'port': port_int,
            'transport': 'telnet' if port_int else None,
        })
        try:
            x, y = float(node.get('left', 0)), float(node.get('top', 0))
            positions[nid] = [x, y]
        except (TypeError, ValueError):
            pass
        if port_int:
            devices_to_register.append({
                'name': name,
                'transport': 'telnet',
                'vendor': vendor,
                'host': console_host,
                'port': port_int,
                'env': 'simulator',
            })

    topo_links = []
    edges = []
    for item in topo_list or []:
        if not isinstance(item, dict):
            continue
        if item.get('type') not in (None, 'ethernet', 'serial'):
            continue
        src = str(item.get('source') or '').replace('node', '')
        dst = str(item.get('destination') or '').replace('node', '')
        if src not in id_to_name or dst not in id_to_name or src == dst:
            continue
        topo_links.append([id_to_name[src], id_to_name[dst]])
        edges.append({
            'source': src,
            'target': dst,
            'source_port': str(item.get('source_label') or ''),
            'target_port': str(item.get('destination_label') or ''),
        })

    return {
        'simulator': 'eveng',
        'project_name': lab_name,
        'devices': devices_to_register,
        'topology': {
            'filename': lab_name,
            'simulator': 'eveng',
            'devices': topo_devices,
            'links': topo_links,
            'graph': {'positions': positions, 'links': edges, 'zones': []},
        },
    }


def fetch_eveng_lab(base_url: str, lab_path: str, username: str = 'admin',
                    password: str = 'eve', *, verify_tls: bool = True) -> dict:
    url = _clean_base_url(base_url)
    host = urlsplit(url).hostname or '127.0.0.1'
    if not isinstance(lab_path, str) or not lab_path.strip():
        raise ValueError('请填写 EVE-NG 实验路径（如 /Lab1.unl）')
    segments = [seg for seg in lab_path.strip().replace('\\', '/').split('/') if seg]
    if not segments or any(seg in ('.', '..') for seg in segments):
        raise ValueError('EVE-NG 实验路径无效')
    clean_lab = '/' + '/'.join(segments)
    encoded_lab = '/' + '/'.join(quote(seg, safe='') for seg in segments)
    with httpx.Client(timeout=10.0, verify=verify_tls) as client:
        login = client.post(f'{url}/api/auth/login', json={
            'username': username or 'admin',
            'password': password or 'eve',
            'html5': '-1',
        })
        login.raise_for_status()
        nodes_http = client.get(f'{url}/api/labs{encoded_lab}/nodes')
        nodes_http.raise_for_status()
        topo_http = client.get(f'{url}/api/labs{encoded_lab}/topology')
        topo_http.raise_for_status()
        nodes_resp = nodes_http.json()
        topo_resp = topo_http.json()
    nodes_data = nodes_resp.get('data') if isinstance(nodes_resp, dict) else {}
    topo_data = topo_resp.get('data') if isinstance(topo_resp, dict) else []
    lab_name = clean_lab.rsplit('/', 1)[-1] or 'eve-lab.unl'
    return parse_eveng_lab(lab_name, nodes_data, topo_data, host)
