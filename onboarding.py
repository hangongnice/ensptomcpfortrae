"""V3 Datacenter Batch Onboarding: CSV import, CIDR management-subnet scanning, vendor/hostname fingerprinting, and multi-port USB-Console auto-probing."""
import csv
import io
import ipaddress
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from console_codec import ConsoleText, normalize_encoding
from serial_recovery import ruijie_evidence
import vendors as vendor_lib
import safety as safety_lib

MAX_CSV_ROWS = 200
MAX_CIDR_HOSTS = 1024

CSV_TEMPLATE = (
    "name,transport,vendor,host,port,username,serial_port,baud_rate,env,read_only,legacy_ssh,bastion_host,bastion_port,bastion_user\n"
    "Core-SW-01,ssh,vrp,10.10.0.1,22,netadmin,,,prod_hw,true,false,,,\n"
    "Dist-R1,ssh,ios,10.10.0.2,22,netadmin,,,prod_hw,true,true,192.168.1.254,22,ops\n"
    "Access-SW-03,serial,comware,,,,COM3,9600,lab_hw,true,false,,,\n"
)

_COL_ALIASES = {
    'name': ('name', 'hostname', '设备名', '设备名称'),
    'transport': ('transport', 'protocol', '连接方式', '协议'),
    'vendor': ('vendor', 'os', '系统', '厂商', '设备系统'),
    'host': ('host', 'ip', 'address', '主机', '主机地址', '管理ip'),
    'port': ('port', '端口'),
    'username': ('username', 'user', '用户名', 'ssh用户名'),
    'serial_port': ('serial_port', 'serial', 'com', '串口', '串口名称'),
    'baud_rate': ('baud_rate', 'baud', '波特率'),
    'serial_encoding': ('serial_encoding', '串口编码', '字符编码'),
    'env': ('env', 'tier', '环境', '环境分级'),
    'read_only': ('read_only', 'readonly', '只读'),
    'legacy_ssh': ('legacy_ssh', 'legacy', '旧ssh', '兼容旧ssh'),
    'bastion_host': ('bastion_host', 'jump_host', '跳板机', '跳板机主机'),
    'bastion_port': ('bastion_port', 'jump_port', '跳板机端口'),
    'bastion_user': ('bastion_user', 'jump_user', '跳板机用户'),
}


def _parse_bool(val, default=False):
    if isinstance(val, bool):
        return val
    s = str(val or '').strip().lower()
    if s in ('1', 'true', 'yes', 'y', 'on', '是'):
        return True
    if s in ('0', 'false', 'no', 'n', 'off', '否'):
        return False
    return default


def _normalize_row_keys(raw_row: dict) -> dict:
    lowered = {}
    for k, v in raw_row.items():
        if k is None:
            continue
        clean_k = str(k).strip().lstrip('\ufeff').lower()
        lowered[clean_k] = (v or '').strip() if isinstance(v, str) else v
    out = {}
    for canonical, aliases in _COL_ALIASES.items():
        for alias in aliases:
            if alias in lowered and lowered[alias] != '':
                out[canonical] = lowered[alias]
                break
    return out


def parse_inventory_csv(csv_text: str, *, default_env: str = 'prod_hw', default_read_only: bool = True) -> dict:
    """Parse bulk datacenter CSV inventory into validated device specs + row-level errors."""
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise ValueError('CSV 内容不能为空')
    if default_env not in safety_lib.VALID_ENVS:
        default_env = 'prod_hw'

    reader = csv.DictReader(io.StringIO(csv_text.lstrip('\ufeff')))
    if not reader.fieldnames:
        raise ValueError('未识别到 CSV 表头行')

    specs = []
    errors = []
    for idx, raw in enumerate(reader, start=2):
        if idx - 1 > MAX_CSV_ROWS:
            errors.append({'row': idx, 'error': f'超过单次导入上限（{MAX_CSV_ROWS} 台）'})
            break
        row = _normalize_row_keys(raw)
        if not any(row.values()):
            continue
        name = row.get('name') or row.get('host') or row.get('serial_port') or ''
        transport = (row.get('transport') or ('serial' if row.get('serial_port') else 'ssh')).lower()
        vendor = (row.get('vendor') or 'vrp').lower()
        if vendor not in vendor_lib.VALID_VENDORS:
            errors.append({'row': idx, 'name': name, 'error': f'不支持的厂商系统：{vendor}'})
            continue
        if transport not in ('ssh', 'telnet', 'serial'):
            errors.append({'row': idx, 'name': name, 'error': f'不支持的连接协议：{transport}'})
            continue

        env = (row.get('env') or default_env).lower()
        if env not in safety_lib.VALID_ENVS:
            env = default_env
        read_only = _parse_bool(row.get('read_only'), default_read_only)

        spec = {
            'name': name[:64],
            'transport': transport,
            'vendor': vendor,
            'env': env,
            'read_only': read_only,
        }
        if transport == 'serial':
            sp = row.get('serial_port', '')
            if not sp:
                errors.append({'row': idx, 'name': name, 'error': '串口设备缺少 serial_port'})
                continue
            try:
                baud = int(row.get('baud_rate') or 9600)
            except ValueError:
                errors.append({'row': idx, 'name': name, 'error': '波特率必须是数字'})
                continue
            spec['serial_port'] = sp
            spec['baud_rate'] = baud
            if row.get('serial_encoding'):
                try:
                    spec['serial_encoding'] = normalize_encoding(row['serial_encoding'])
                except ValueError as exc:
                    errors.append({'row': idx, 'name': name, 'error': str(exc)})
                    continue
        else:
            host = row.get('host', '')
            if not host:
                errors.append({'row': idx, 'name': name, 'error': '缺少主机地址 host'})
                continue
            default_port = 22 if transport == 'ssh' else 23
            try:
                port = int(row.get('port') or default_port)
            except ValueError:
                errors.append({'row': idx, 'name': name, 'error': '端口必须是整数'})
                continue
            spec['host'] = host
            spec['port'] = port
            if transport == 'ssh':
                user = row.get('username', '')
                if not user:
                    errors.append({'row': idx, 'name': name, 'error': 'SSH 设备缺少 username'})
                    continue
                spec['username'] = user
                spec['legacy_ssh'] = _parse_bool(row.get('legacy_ssh'), False)
                if row.get('bastion_host'):
                    try:
                        bport = int(row.get('bastion_port') or 22)
                    except ValueError:
                        errors.append({'row': idx, 'name': name, 'error': '跳板机端口必须是整数'})
                        continue
                    spec['bastion'] = {
                        'host': row['bastion_host'],
                        'port': bport,
                        'username': row.get('bastion_user') or user,
                    }
        specs.append(spec)
    return {'specs': specs, 'errors': errors}


def expand_cidr_hosts(cidr: str, max_hosts: int = MAX_CIDR_HOSTS) -> list[str]:
    """Expand an IPv4/IPv6 CIDR or single IP into host strings with strict upper bound."""
    if not isinstance(cidr, str) or not cidr.strip():
        raise ValueError('请输入管理网段（如 192.168.10.0/24）或单个 IP')
    raw = cidr.strip()
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise ValueError(f'网段或 IP 格式无效：{raw}') from exc
    if net.num_addresses == 1:
        return [str(net.network_address)]
    host_count = net.num_addresses - (2 if net.version == 4 and net.prefixlen <= 30 else 0)
    if host_count > max_hosts:
        raise ValueError(f'网段包含 {host_count} 个主机，超过单次扫描上限（{max_hosts}），请缩小掩码范围（如 /22 或 /24）')
    return [str(ip) for ip in net.hosts()]


def _probe_tcp(host: str, port: int, timeout: float):
    t0 = time.monotonic()
    s = None
    try:
        family = socket.AF_INET6 if ':' in host else socket.AF_INET
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(timeout)
        if s.connect_ex((host, port)) == 0:
            return {'host': host, 'port': port, 'rtt_ms': round((time.monotonic() - t0) * 1000, 1)}
    except OSError:
        return None
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    return None


def scan_subnet_ports(cidr: str, port: int = 22, *, timeout: float = 0.4, max_workers: int = 40, progress_callback=None) -> list[dict]:
    """Scan a management subnet for open SSH/Telnet management ports in parallel."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('扫描端口无效')
    hosts = expand_cidr_hosts(cidr)
    found = {}
    with ThreadPoolExecutor(max_workers=min(len(hosts), max_workers)) as executor:
        futures = {executor.submit(_probe_tcp, h, port, timeout): h for h in hosts}
        for done, fut in enumerate(as_completed(futures), 1):
            res = fut.result()
            if res:
                found[res['host']] = res
            if progress_callback and (done % 10 == 0 or done == len(hosts)):
                progress_callback(done, len(hosts))
    return [found[h] for h in hosts if h in found]


_VRP_SUBVIEW_RE = re.compile(
    r'-(?:(?:(?:Ten-)?GigabitEthernet|XGE|GE|FE|Ethernet|Eth-Trunk|Vlanif|LoopBack|Tunnel|NULL|Serial)(?:\d|$)'
    r'|(?:ospf|bgp|isis|rip|acl|aaa|vlan|stp|vrrp|ike|ipsec|diagnose|ui-|vty|console)(?:[-/\d]|$)).*$',
    re.IGNORECASE,
)


def detect_vendor_and_hostname(banner: str = '', version_output: str = '') -> tuple[str, str | None]:
    """Infer network OS vendor and real device hostname from CLI prompt/banner/version text."""
    combined = vendor_lib.clean_cli_output(f'{banner}\n{version_output}')
    low = combined.lower()

    vendor = 'generic'
    if any(k in low for k in ('h3c', 'comware', 'new h3c')):
        vendor = 'comware'
    elif any(k in low for k in ('huawei', 'vrp (r)', 'versatile routing platform', 'quidway', 'cloudengine')):
        vendor = 'vrp'
    elif any(k in low for k in ('ruijie', 'rgos', 'star-os')):
        vendor = 'rgos'
    elif re.search(r'\(config-if-(?:\w*Ethernet|AggregatePort|Vlan)[ \t]+\d[\d./:]*\)#', combined, re.I):
        vendor = 'rgos'
    elif any(k in low for k in ('cisco', 'ios software', 'ios-xe', 'nx-os', 'catalyst')):
        vendor = 'ios'
    else:
        # Fallback to prompt shape
        if re.search(r'(?:^|\n)[ \t]*(?:HRP_[MS])?<[\w./-]{1,48}>[ \t]*$', combined):
            vendor = 'vrp'
        elif re.search(r'(?:^|\n)[ \t]*[\w./:-]{1,48}(?:\([^)]+\))?[>#][ \t]*$', combined):
            vendor = 'ios'

    hostname = None
    m_sys = re.search(r'^\s*(?:sysname|hostname)\s+([\w./-]{1,48})', combined, re.M | re.I)
    if m_sys:
        hostname = m_sys.group(1)
    if not hostname:
        m_vrp = re.search(r'^[ \t]*(?:HRP_[MS])?[<\[]([\w.~/-]{1,48})[>\]][ \t]*$', combined, re.M)
        if m_vrp and not re.match(r'^(?:V\d+R\d+|Y/N|confirm)', m_vrp.group(1), re.I):
            raw_host = m_vrp.group(1).lstrip('~')
            hostname = (_VRP_SUBVIEW_RE.sub('', raw_host) or raw_host) if m_vrp.group(0).strip().startswith('[') else raw_host
    if not hostname:
        m_ios = re.search(r'^[ \t]*([\w./:-]{1,48})(?:\([^)]+\))?[>#][ \t]*$', combined, re.M)
        if m_ios:
            hostname = m_ios.group(1)
    return vendor, hostname


def probe_serial_consoles(baud_rates=(9600, 115200), *, exclude_ports=(), timeout: float = 0.5) -> list[dict]:
    """Probe local USB-Console COM ports across common baud rates to auto-identify connected hardware."""
    try:
        import serial
        from serial.tools import list_ports
    except Exception:
        return []

    excluded = {p.upper() for p in exclude_ports}
    probed = []
    for info in sorted(list_ports.comports(), key=lambda p: p.device or ''):
        dev = info.device
        if not dev or dev.upper() in excluded:
            continue
        item = {
            'serial_port': dev,
            'description': info.description or dev,
            'manufacturer': info.manufacturer or '',
            'responsive': False,
            'baud_rate': 9600,
            'vendor': 'generic',
            'hostname': None,
            'sample': '',
        }
        for baud in baud_rates:
            ser = None
            try:
                ser = serial.Serial(dev, int(baud), timeout=timeout, write_timeout=1)
                ser.reset_input_buffer()
                ser.write(b'\r\n')
                time.sleep(0.22)
                raw = ser.read(ser.in_waiting or 512)
                if not raw:
                    ser.write(b'\r\n')
                    time.sleep(0.22)
                    raw = ser.read(ser.in_waiting or 512)
                if raw:
                    text = ConsoleText().complete(raw)
                    if vendor_lib.has_prompt_bytes('generic', raw) or any(k in text.lower() for k in ('username:', 'login:', 'password:', '>', '#')):
                        vendor, hostname = detect_vendor_and_hostname(text)
                        if ruijie_evidence(text):
                            vendor = 'rgos'
                        elif vendor == 'ios' and not re.search(r'\b(?:cisco|ios software|ios-xe|nx-os|catalyst)\b', text, re.I):
                            # A plain SW1# is shared by multiple network OSes.
                            vendor = 'generic'
                        item.update(
                            responsive=True,
                            baud_rate=int(baud),
                            vendor=vendor,
                            hostname=hostname,
                            sample=vendor_lib.clean_cli_output(text)[-180:].strip(),
                        )
                        break
            except Exception as exc:
                item['error'] = str(exc)
                break
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
        probed.append(item)
    return probed
