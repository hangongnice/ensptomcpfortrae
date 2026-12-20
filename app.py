from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO, emit
import socket
import select
import time
import os
import re
import json
import sys
import math
import atexit
import threading
import tempfile
import secrets
import hmac
import hashlib
import ipaddress
import base64
import io
from contextlib import contextmanager, nullcontext
from flask import send_file
import difflib
import inspect
from collections import deque
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from werkzeug.exceptions import HTTPException

from logsetup import setup_logging
from credential_store import (
    credentials_status,
    load_credentials,
    migrate_credentials,
    save_credentials,
)
import ensp_pro
import pro_config
import pro_workbench as pro
import vrp_session
import vendors as vendor_lib
import safety as safety_lib
import simulators as sim_lib
import network_ops
import onboarding
import serial_recovery as recovery
from console_codec import ConsoleText, is_bluetooth_port, normalize_encoding
import atlas as atlas_lib
import change_plans as cp_lib

app = Flask(__name__)
app.config['SECRET_KEY'] = os.urandom(24).hex()
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024
socketio = SocketIO(app, cors_allowed_origins=None, max_http_buffer_size=2 * 1024 * 1024)

log = setup_logging('ensp.app', 'app.log')
vrp_session.set_logger(log)
ensp_pro.set_logger(log)
pro_config.set_logger(log)

devices = {}
scanned_devices_ref = []
_lock = threading.Lock()
_scan_lock = threading.Lock()

# connect_device 并发占位：检查已连接与真正建连之间锁会释放，
# 不占位的话并发连同一端口会互相覆盖连接并泄漏 socket。
class _Connecting:
    pass

# --- 服务端终端缓冲：页面刷新/重连后回放历史输出用（不落盘，断开即清） ---
TERMINAL_MAX_ENTRIES = 500
TERMINAL_MAX_BYTES = 512 * 1024
terminal_buffers = {}   # path -> [{'type': 'output', 'text': ...}, ...]
terminal_sizes = {}     # path -> 当前缓冲总字节数（增量维护，避免每次重算）


def _record_terminal(path, text):
    """把一条输出记入设备的服务端终端缓冲（双上限：条数 + 总字节，超限丢最旧）。"""
    if not text:
        return
    with _lock:
        buf = terminal_buffers.setdefault(path, [])
        buf.append({'type': 'output', 'text': text})
        terminal_sizes[path] = terminal_sizes.get(path, 0) + len(text.encode('utf-8'))
        while buf and (len(buf) > TERMINAL_MAX_ENTRIES
                       or terminal_sizes.get(path, 0) > TERMINAL_MAX_BYTES):
            dropped = buf.pop(0)
            terminal_sizes[path] -= len(dropped['text'].encode('utf-8'))


def _clear_terminal(path):
    with _lock:
        terminal_buffers.pop(path, None)
        terminal_sizes.pop(path, None)

# --- persistent state (device names + topology survive restarts) ---
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
os.makedirs(DATA_DIR, exist_ok=True)
NAMES_FILE = os.path.join(DATA_DIR, 'device_names.json')
TOPOLOGY_FILE = os.path.join(DATA_DIR, 'topology.json')
CRED_FILE = os.path.join(DATA_DIR, 'credentials.json')
TOKEN_FILE = os.path.join(DATA_DIR, '.access-token')
WORKBENCH_ID = hashlib.sha256(os.path.normcase(str(Path(__file__).resolve())).encode()).hexdigest()
INVENTORY_FILE = os.path.join(DATA_DIR, 'inventory.json')
CUSTOM_COMMANDS_FILE = os.path.join(DATA_DIR, 'custom_commands.json')
SAFETY_POLICY_FILE = os.path.join(DATA_DIR, 'safety_policy.json')
DEVICE_META_FILE = os.path.join(DATA_DIR, 'device_meta.json')
KNOWN_HOSTS_FILE = os.path.join(DATA_DIR, 'known_hosts')
SNAPSHOTS_DIR = os.path.join(DATA_DIR, 'snapshots')
SNAPSHOTS_INDEX_FILE = os.path.join(SNAPSHOTS_DIR, 'index.json')
ATLAS_DIR = os.path.join(DATA_DIR, 'atlas')
CHANGE_PLANS_DIR = os.path.join(DATA_DIR, 'change_plans')
os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
os.makedirs(ATLAS_DIR, exist_ok=True)
os.makedirs(CHANGE_PLANS_DIR, exist_ok=True)


def _load_access_token():
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            f.write(secrets.token_urlsafe(32))
    with open(TOKEN_FILE, encoding='ascii') as f:
        token = f.read().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise RuntimeError('本地访问令牌无效，请删除 data/.access-token 后重新启动')
    return token


_ACCESS_TOKEN = _load_access_token()


def _local_host(host):
    if not host:
        return False
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _request_is_local():
    try:
        host = urlsplit(request.host_url).hostname
        origin = request.headers.get('Origin')
        return (_local_host(host) and _local_host(request.remote_addr)
                and (not origin or origin.rstrip('/') == request.host_url.rstrip('/')))
    except ValueError:
        return False


def _valid_token(value):
    return isinstance(value, str) and hmac.compare_digest(value, _ACCESS_TOKEN)


@app.before_request
def _guard_request():
    if not _request_is_local():
        return jsonify(success=False, error='只允许本机同源访问'), 403
    if request.path.startswith('/api/') and request.path != '/api/health':
        if not _valid_token(request.headers.get('X-ENSP-Token')):
            return jsonify(success=False, error='访问令牌无效'), 401
        if request.method in ('POST', 'PUT', 'PATCH') and request.is_json:
            payload = request.get_json(silent=True)
            if payload is not None and not isinstance(payload, dict):
                return jsonify(success=False, error='请求数据必须是 JSON 对象'), 400


@app.after_request
def _security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    if request.path == '/':
        response.headers['Cache-Control'] = 'no-store'
    return response


@socketio.on('connect')
def _authorize_socket(auth):
    if not _request_is_local() or not isinstance(auth, dict) or not _valid_token(auth.get('token')):
        return False


@socketio.on_error_default
def _socket_error(error):
    log.exception('Socket.IO 请求处理失败')
    emit('device_error', {'error': '请求处理失败，请检查输入或查看服务日志'})


def _load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.ensp-', suffix='.tmp', dir=os.path.dirname(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        log.warning('持久化 %s 失败', path, exc_info=True)
        raise
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


device_names = _load_json(NAMES_FILE, {})
topology_data = _load_json(TOPOLOGY_FILE, {})
registered_devices = _load_json(INVENTORY_FILE, {})
if not isinstance(registered_devices, dict):
    registered_devices = {}
custom_commands = _load_json(CUSTOM_COMMANDS_FILE, [])
if not isinstance(custom_commands, list):
    custom_commands = []
safety_policy = safety_lib.normalize_policy(_load_json(SAFETY_POLICY_FILE, None))
device_meta = _load_json(DEVICE_META_FILE, {})
if not isinstance(device_meta, dict):
    device_meta = {}
latest_telemetry = {}
execution_history = deque(maxlen=100)

# 控制台登录凭据：USG 类防火墙的控制台会先弹 Username:/Password:，
# 不会直接给 VRP 提示符。按 "host:port" 或 "port" 索引，另可给 "default" 兜底。
device_credentials = load_credentials(CRED_FILE)
if os.path.exists(CRED_FILE):
    log.warning('仍存在明文控制台凭据，请迁移并在验证后移除明文文件')

# --- socket timeout constants (shared with vrp_session) ---
CONNECT_TIMEOUT = vrp_session.CONNECT_TIMEOUT
BANNER_RECV_TIMEOUT = vrp_session.BANNER_RECV_TIMEOUT
CMD_RECV_TIMEOUT = vrp_session.CMD_RECV_TIMEOUT
PROMPT_CONFIRM_DELAY = vrp_session.PROMPT_CONFIRM_DELAY
MAX_PAGER_PAGES = vrp_session.MAX_PAGER_PAGES
VrpConnection = vrp_session.VrpConnection
CommandOutcomeUnknown = vrp_session.CommandOutcomeUnknown


def _clamp_timeout(value, default, lo=1, hi=300):
    """客户端传入的 timeout 归一化到 [lo, hi]，非法值回退 default。"""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


# Re-export unified VRP prompt & login regexes from vrp_session (single source of truth).
_PROMPT_RE = vrp_session._PROMPT_RE
_SHELL_PROMPT_RE = vendor_lib.SHELL_PROMPT_RE_B
_LOGIN_PROMPT_RE = vrp_session._LOGIN_PROMPT_RE
_USER_PROMPT_RE = vrp_session._USER_PROMPT_RE
_CONFIG_PROMPT_RE = vrp_session._CONFIG_PROMPT_RE

# VRP 命令错误特征：新版风格 "Error: xxx"，旧版风格 "%Unrecognized command" 等。
_VRP_ERROR_RE = re.compile(
    r'^[ \t]*(?:Error:[^\r\n]{0,200}'
    r'|%[ \t]*(?:Unrecognized|Incomplete|Wrong|Too many|Ambiguous|Invalid|Unknown)[^\r\n]{0,120})',
    re.MULTILINE
)


def _detect_vrp_error(output: str):
    """在命令回显中查找 VRP 错误行。返回 (命令是否正常, 错误行文本)。"""
    m = _VRP_ERROR_RE.search(output)
    if m:
        return False, m.group(0).strip()
    return True, None


def _cleanup():
    with _lock:
        active = list(devices.values())
        devices.clear()
    for conn in active:
        if isinstance(conn, TelnetConnection):
            try:
                conn.close()
            except OSError:
                log.debug('关闭设备通道失败', exc_info=True)
    pro.close()


atexit.register(_cleanup)


class UntrustedHostKeyError(ConnectionError):
    def __init__(self, host, port, key_type, fingerprint, public_key_b64):
        self.host_key = {
            'host': host,
            'port': port,
            'key_type': key_type,
            'fingerprint': fingerprint,
            'public_key_b64': public_key_b64,
        }
        super().__init__(f'首次连接未知 SSH 主机 {host}:{port}（SHA256:{fingerprint}），请核对指纹后确认信任')


class TelnetConnection(vrp_session.VrpConnection):
    vendor = 'vrp'
    line_end = b'\r\n'
    pagers = (b'---- More ----', b'---- more ----')
    command_socket_timeout = None
    _cmd_encoding = 'gbk'
    strict_prompt = True

    def __init__(self, host, port):
        super().__init__()
        self.host = host
        self.port = port
        self.sock = None
        self._operation_lock = threading.Lock()
        self._path = None
        self._on_chunk = None
        self._on_disconnect = None
        self._suppress_chunk_stream = False
        self._pump_stop = threading.Event()
        self._pump_pause = threading.Event()
        self._pump_paused = threading.Event()
        self._pump_paused.set()
        self._pump_thread = None

    def start_passive_pump(self, path, on_raw, on_disconnect):
        """Background passive reader: streams live interactive xterm bytes & detects peer disconnect without sending probes."""
        self._path = path
        self._on_chunk = on_raw
        self._on_disconnect = on_disconnect
        self._pump_stop.clear()
        self._pump_pause.clear()

        def loop():
            while not self._pump_stop.is_set():
                if self._pump_pause.is_set():
                    self._pump_paused.set()
                    time.sleep(0.02)
                    continue
                if self.sock is None:
                    break
                self._pump_paused.clear()
                if not self._io_lock.acquire(blocking=False):
                    time.sleep(0.02)
                    continue
                try:
                    if self._pump_pause.is_set() or self._pump_stop.is_set() or self.sock is None:
                        continue
                    try:
                        if not self._readable(0.06) or self._pump_pause.is_set() or self._pump_stop.is_set():
                            continue
                        chunk = self.sock.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        chunk = b''
                    if chunk and on_raw:
                        on_raw(path, self._decode_passive(chunk), record=True)
                finally:
                    self._io_lock.release()
                if not chunk:
                    if not self._pump_stop.is_set() and on_disconnect:
                        on_disconnect(path, self)
                    break
            self._pump_paused.set()

        self._pump_thread = threading.Thread(target=loop, daemon=True, name=f'pump-{path}')
        self._pump_thread.start()

    def pause_pump(self):
        if self._pump_thread is None or not self._pump_thread.is_alive():
            return
        self._pump_pause.set()
        self._pump_paused.wait(timeout=0.18)

    def resume_pump(self):
        self._pump_pause.clear()

    def send_raw(self, data: str):
        if self.sock is None:
            raise ConnectionResetError('连接已关闭')
        with self._io_lock:
            self.sock.sendall(self._encode_cli(data))

    def resize_pty(self, cols: int, rows: int):
        """Override in PTY-backed transports (SSH) to propagate terminal size."""
        return False

    def _readable(self, timeout):
        sock = self.sock
        if sock is None:
            raise ConnectionResetError('连接已关闭')
        ready, _, _ = select.select([sock], [], [], timeout)
        return bool(ready)

    def _has_prompt(self, data):
        return _PROMPT_RE.search(data[-96:])

    def _decode(self, data):
        return data.decode('gbk', errors='replace')

    def _read_for(self, seconds, idle=0.25):
        """持续读取回显：读满 seconds，或已收到数据后连续 idle 秒无新数据即提前返回。"""
        buf = b''
        start = time.monotonic()
        last = start
        while True:
            now = time.monotonic()
            if now - start >= seconds:
                break
            if buf and now - last >= idle:
                break
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                last = time.monotonic()
            except socket.timeout:
                continue
            except Exception:
                break
        return buf

    def _decode_stream(self, data):
        return self._decode(data)

    def _decode_passive(self, data):
        return self._decode_stream(data)

    def _credentials(self):
        """按 host:port → port → default 的顺序取控制台登录凭据。

        返回 (命中的键, username, password)；取不到返回 None。
        键用于日志脱敏：只记用了哪条凭据，不记用户名密码原文。
        """
        for key in (f'{self.host}:{self.port}', str(self.port), 'default'):
            entry = device_credentials.get(key)
            if isinstance(entry, dict) and entry.get('username'):
                return key, entry['username'], entry.get('password', '')
        return None

    def _console_login(self, username, password):
        """响应控制台的 Username:/Password: 交互（此时 Username: 已出现在回显里）。"""
        out = self._read_for(0.5)
        self.sock.send(username.encode('utf-8') + b'\r\n')
        out += self._read_for(3.0)   # 等 Password: 提示
        self.sock.send(password.encode('utf-8') + b'\r\n')
        out += self._read_for(6.0)   # 等登录结果与登录后 banner
        return out

    def connect(self):
        """Establish Telnet connection and return the initial banner/prompt.

        连接后验证输出中出现华为 VRP 提示符（<xxx> / [xxx]）才认为连的是 eNSP 设备，
        避免把本机任意开着 TCP 的端口误当成设备；慢设备给两次回车机会。
        USG 类防火墙的控制台会先要求登录，此时按 data/credentials.json 自动登录。
        """
        self.sock = socket.socket()
        self.sock.settimeout(1)
        self.sock.connect((self.host, self.port))
        time.sleep(0.15)
        self.sock.settimeout(BANNER_RECV_TIMEOUT)
        try:
            self.sock.recv(4096)  # drain greeting
        except Exception:
            pass
        banner = b''
        for _attempt in range(2):
            self.sock.send(b'\r\n')
            time.sleep(0.1)
            banner += self._read_for(1.0)
            if _PROMPT_RE.search(banner[-96:]):
                log.info('%s:%s 直连成功（banner %d 字节）', self.host, self.port, len(banner))
                return banner.decode('gbk', errors='replace')
            if _LOGIN_PROMPT_RE.search(banner[-96:]):
                break  # 该设备要走控制台登录，别再盲目重发回车
        if _LOGIN_PROMPT_RE.search(banner[-96:]):
            creds = self._credentials()
            if creds is None:
                raise ConnectionError(
                    f'设备控制台要求登录（已出现 Username:/Password: 提示），但没找到凭据。'
                    f'请在 data/credentials.json 里给 {self.host}:{self.port} 配上 username 和 password。')
            log.info('%s:%s 走控制台登录（凭据键: %s）', self.host, self.port, creds[0])
            banner += self._console_login(creds[1], creds[2])
            if _PROMPT_RE.search(banner[-96:]):
                log.info('%s:%s 控制台登录成功（banner %d 字节）', self.host, self.port, len(banner))
                return banner.decode('gbk', errors='replace')
            raise ConnectionError(
                '控制台登录失败：用户名或密码不对，请检查 data/credentials.json。')
        raise ConnectionError(
            '设备无响应：端口已开放但未收到华为设备提示符。'
            '常见原因是设备仍在启动中（eNSP 交换机启动较慢），请稍等片刻重试；'
            '若长时间如此，请在 eNSP 中右键重启该设备')

    def _raw_write(self, data: bytes):
        if self.sock is None:
            raise ConnectionResetError('socket 已关闭')
        self.sock.sendall(data)

    def _read_chunk(self, timeout: float):
        if not self._readable(timeout):
            return None
        return self.sock.recv(65536)

    def _quiet_confirmed(self) -> bool:
        """疑似提示符之后是否确实安静了。

        版本标记行 [V200R003C00]、交互提示 [Y/N] 这类内容会骗过提示符正则，
        多等一小会儿确认没有后续数据，才不会把命令输出腰斩。
        """
        return not self._readable(PROMPT_CONFIRM_DELAY)

    def _transport_alive(self) -> bool:
        return self.sock is not None

    def _emit_chunk(self, chunk: bytes):
        if self._on_chunk and self._path and not self._suppress_chunk_stream:
            try:
                self._on_chunk(self._path, self._decode_stream(chunk), record=False)
            except Exception:
                pass

    def _prepare_command_io(self):
        if self.sock is not None:
            self.sock.settimeout(self.command_socket_timeout)

    def close(self):
        self._pump_stop.set()
        self._pump_pause.set()
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class ProConnection(TelnetConnection):
    """Use the existing command/terminal reader on one Pro console subscription."""
    _cmd_encoding = 'utf-8'

    def __init__(self, item):
        super().__init__(None, None)
        self.item = dict(item)
        sandbox, node = pro.ids(item['path'])
        self.console = ensp_pro.ProConsole(pro.session(), sandbox, node, name=item['name'],
                                           password=pro_config.get_pro()['console_password'])
        self.sock = pro.ConsoleChannel(self.console)

    def connect(self):
        return self.console.connect()

    def _readable(self, timeout):
        return self.sock.readable(timeout)

    def _has_prompt(self, data):
        return self.console._has_prompt(data)

    def _before_command(self):
        # The passive terminal may already have displayed a suspended-console banner.
        tail = self.sock.idle_tail
        banner = tail if ensp_pro._IDLE_SUSPEND_RE.search(tail) and not self.console._has_prompt(tail) else b''
        self.console._pending = banner + self.sock.pending + self.console._pending
        self.sock.idle_tail = self.sock.pending = b''
        self.console._ensure_awake()

    def _send_cmd(self, cmd, timeout=10):
        self._before_command()
        return super()._send_cmd(cmd, timeout)

    def _send_interactive_cmd(self, cmd, interactions, timeout=30):
        self._before_command()
        return super()._send_interactive_cmd(cmd, interactions, timeout)

    def send_raw(self, data):
        with self._io_lock:
            self._before_command()
            self.console._raw_write(data.encode('utf-8'))

    def send_break(self):
        self.console._raw_write(b'\x03')
        return ''

    def close(self):
        self._pump_stop.set()
        self._pump_pause.set()
        self.console.close()

    def _decode_passive(self, chunk):
        self.sock.idle_tail = (self.sock.idle_tail + chunk)[-400:]
        return self._decode(chunk)


class _SerialChannel:
    def __init__(self, serial_port):
        self.port = serial_port

    def send(self, data):
        return self.port.write(data)

    def sendall(self, data):
        if self.send(data) != len(data):
            raise OSError('串口写入不完整')

    def recv(self, size):
        return self.port.read(min(size, max(1, self.port.in_waiting)))

    def settimeout(self, timeout):
        self.port.timeout = timeout

    def close(self):
        self.port.close()


class DirectConnection(TelnetConnection):
    line_end = b'\r'
    pagers = (b'---- More ----', b'---- more ----', b'--More--', b'-- More --')
    command_socket_timeout = 0.3
    _cmd_encoding = 'utf-8'

    def __init__(self, spec):
        super().__init__(spec.get('host'), spec.get('port'))
        self.spec = spec
        self.console_text = (ConsoleText(spec.get('serial_encoding', 'auto'))
                             if spec['transport'] == 'serial' else None)
        self.serial_id = uuid4().hex if self.console_text else None
        self.serial_pause = None
        self.serial_tail = ''
        self.serial_step = None
        self.vendor = spec['vendor']
        self.pagers = vendor_lib.get_vendor(self.vendor).pagers
        self.ssh_client = None
        self.bastion_client = None

    def resize_pty(self, cols: int, rows: int):
        if self.spec.get('transport') != 'ssh' or self.sock is None or not hasattr(self.sock, 'resize_pty'):
            return False
        try:
            self.sock.resize_pty(width=cols, height=rows)
            return True
        except Exception:
            return False

    def _readable(self, timeout):
        if self.spec['transport'] == 'telnet':
            return super()._readable(timeout)
        deadline = time.monotonic() + timeout
        while True:
            channel = self.sock
            if channel is None:
                raise ConnectionResetError('连接已关闭')
            if isinstance(channel, _SerialChannel):
                if not channel.port.is_open:
                    raise ConnectionResetError('串口已关闭')
                if channel.port.in_waiting:
                    return True
            elif channel.closed or channel.recv_ready():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.025, remaining))

    def _has_prompt(self, data):
        return vendor_lib.has_prompt_bytes(self.vendor, data)

    def _encode_cli(self, text):
        if self.console_text is not None:
            # Never silently change a command to '?' on a legacy code page.
            return text.encode(self.console_text.outgoing)
        return super()._encode_cli(text)

    def _decode_stream(self, data):
        if self.console_text is not None:
            return self.console_text.feed(data)
        return super()._decode_stream(data)

    def _decode(self, data):
        if self.console_text is not None:
            return self.console_text.complete(data)
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            return super()._decode(data)

    def _waiting_question(self, data):
        if self.console_text is None:
            return None
        # Inspect only the tail. Never feed the live incremental decoder twice.
        tail = data[-1024:]
        if self.console_text.encoding == 'auto':
            return (recovery.question_kind(tail.decode('utf-8', 'replace')) or
                    recovery.question_kind(tail.decode('gb18030', 'replace')))
        return recovery.question_kind(tail.decode(self.console_text.outgoing, 'replace'))

    def observe_vendor(self, text):
        if self.console_text is None or self.vendor != 'generic' or not recovery.ruijie_evidence(text):
            return
        self.vendor = 'rgos'
        self.pagers = vendor_lib.get_vendor(self.vendor).pagers
        log.info('Console 识别到锐捷 RGOS，仅在本次连接生效')
        self._notify_serial()

    def _notify_serial(self):
        if not self._path:
            return
        with _lock:
            if devices.get(self._path) is not self:
                return
            item = _device_info(self._path, connected=True)
        socketio.emit('inventory_updated', item)

    def _ready(self, ready):
        if self.serial_pause and self.serial_pause['ready'] != ready:
            self.serial_pause = dict(self.serial_pause, ready=ready)
            self._notify_serial()

    def _decode_passive(self, data):
        text = super()._decode_passive(data)
        if self.console_text is None or not text:
            return text
        if self.serial_pause or self.vendor == 'generic':
            self.serial_tail = (self.serial_tail + text)[-2048:]
            self.observe_vendor(self.serial_tail)
            if self.serial_pause:
                self._ready(recovery.at_cli(self.vendor, self.serial_tail))
        return text

    def send_raw(self, data):
        if self.console_text is None:
            return super().send_raw(data)
        with self._io_lock:
            if self.sock is None:
                raise ConnectionResetError('串口已关闭')
            payload = self._encode_cli(data)
            if self.serial_pause:
                self.serial_tail = ''
                self._ready(False)
            self.sock.sendall(payload)

    def _direct_credentials(self):
        candidates = []
        transport = self.spec.get('transport')
        if transport == 'serial' and self.spec.get('serial_port'):
            candidates.extend([self.spec['serial_port'], self.spec['serial_port'].upper()])
        elif self.host and self.port:
            host_key = f'[{self.host}]' if ':' in self.host else self.host
            if transport == 'ssh':
                candidates.append(f'ssh://{host_key}:{self.port}')
            candidates.extend([f'{self.host}:{self.port}', str(self.port)])
        candidates.append('default')
        for key in candidates:
            entry = device_credentials.get(key)
            if isinstance(entry, dict) and (entry.get('username') or entry.get('enable_password')):
                return key, entry
        return None, None

    def _read_until_idle(self, max_wait=2.0, idle=0.25):
        buf = b''
        start = time.monotonic()
        last = start
        while time.monotonic() - start < max_wait:
            if buf and time.monotonic() - last >= idle:
                break
            if not self._readable(0.1):
                continue
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            last = time.monotonic()
        return buf

    def _maybe_escalate_enable(self, banner: bytes) -> bytes:
        """Auto-elevate Cisco IOS / Ruijie RGOS user EXEC (Router>) into privileged EXEC (Router#)."""
        decoded = self._decode(banner)
        if not vendor_lib.is_unprivileged_prompt(self.vendor, decoded):
            return banner
        _, entry = self._direct_credentials()
        enable_pw = entry.get('enable_password', '') if isinstance(entry, dict) else ''
        try:
            self.sock.sendall(b'enable' + self.line_end)
            reply = self._read_until_idle(2.0, 0.25)
            banner += reply
            if _LOGIN_PROMPT_RE.search(reply[-96:]):
                if enable_pw:
                    self.sock.sendall(self._encode_cli(enable_pw) + self.line_end)
                    banner += self._read_until_idle(2.5, 0.3)
        except Exception:
            pass
        return banner

    def connect(self):
        transport = self.spec['transport']
        if transport == 'ssh':
            import paramiko
            client = self.ssh_client = paramiko.SSHClient()
            client.load_system_host_keys()
            if os.path.exists(KNOWN_HOSTS_FILE):
                try:
                    client.load_host_keys(KNOWN_HOSTS_FILE)
                except Exception:
                    log.warning('加载受管 known_hosts 失败', exc_info=True)

            target_host, target_port = self.host, self.port

            class _CaptureUntrusted(paramiko.MissingHostKeyPolicy):
                def missing_host_key(self_pol, cli, hostname, key):
                    fp = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode('ascii').rstrip('=')
                    raise UntrustedHostKeyError(
                        target_host, target_port, key.get_name(), fp, key.get_base64()
                    )

            client.set_missing_host_key_policy(_CaptureUntrusted())
            host_key = f'[{self.host}]' if ':' in self.host else self.host
            credential = device_credentials.get(f'ssh://{host_key}:{self.port}', {})
            password = (credential.get('password') if isinstance(credential, dict)
                        and credential.get('username') == self.spec['username'] else None)
            connect_kwargs = dict(
                username=self.spec['username'],
                password=password,
                timeout=6,
                banner_timeout=6,
                auth_timeout=6,
                channel_timeout=6,
            )
            legacy_supported = (
                'ssh-rsa' in getattr(paramiko.Transport, '_key_info', {})
                or 'diffie-hellman-group14-sha1' in getattr(paramiko.Transport, '_kex_info', {})
            )
            if self.spec.get('legacy_ssh'):
                if legacy_supported:
                    connect_kwargs['disabled_algorithms'] = {'pubkeys': ['rsa-sha2-256', 'rsa-sha2-512']}
                else:
                    log.warning('设备 %s:%s 启用了 legacy_ssh，但当前 Paramiko %s 已移除 ssh-rsa/SHA-1 旧算法',
                                self.host, self.port, getattr(paramiko, '__version__', '?'))
            bastion = self.spec.get('bastion')
            if isinstance(bastion, dict) and bastion.get('host'):
                b_host = bastion['host']
                b_port = int(bastion.get('port') or 22)
                b_user = bastion.get('username') or self.spec['username']
                b_client = self.bastion_client = paramiko.SSHClient()
                b_client.load_system_host_keys()
                if os.path.exists(KNOWN_HOSTS_FILE):
                    try:
                        b_client.load_host_keys(KNOWN_HOSTS_FILE)
                    except Exception:
                        pass

                class _CaptureBastion(paramiko.MissingHostKeyPolicy):
                    def missing_host_key(self_pol, cli, hostname, key):
                        fp = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode('ascii').rstrip('=')
                        raise UntrustedHostKeyError(b_host, b_port, key.get_name(), fp, key.get_base64())

                b_client.set_missing_host_key_policy(_CaptureBastion())
                b_key = f'[{b_host}]' if ':' in b_host else b_host
                b_cred = device_credentials.get(f'ssh://{b_key}:{b_port}') or device_credentials.get('default') or {}
                b_pw = b_cred.get('password') if isinstance(b_cred, dict) and b_cred.get('username') == b_user else None
                b_kwargs = dict(username=b_user, password=b_pw, timeout=6, banner_timeout=6, auth_timeout=6)
                if bastion.get('legacy_ssh') and legacy_supported:
                    b_kwargs['disabled_algorithms'] = {'pubkeys': ['rsa-sha2-256', 'rsa-sha2-512']}
                try:
                    b_client.connect(b_host, b_port, **b_kwargs)
                    jump_chan = b_client.get_transport().open_channel(
                        'direct-tcpip', (self.host, self.port), ('127.0.0.1', 0)
                    )
                    connect_kwargs['sock'] = jump_chan
                except UntrustedHostKeyError:
                    raise
                except paramiko.BadHostKeyException as exc:
                    raise ConnectionError('跳板机 SSH 主机密钥不匹配（HOST_KEY_MISMATCH），已拦截连接') from exc
                except Exception as exc:
                    raise ConnectionError(f'SSH 跳板机 {b_host}:{b_port} 连接失败：{exc}') from exc
            try:
                client.connect(self.host, self.port, **connect_kwargs)
                self.sock = client.invoke_shell(term='xterm', width=160, height=32)
            except UntrustedHostKeyError:
                raise
            except paramiko.BadHostKeyException as exc:
                raise ConnectionError('SSH 主机密钥已变化或不匹配（HOST_KEY_MISMATCH），已拦截连接以防止中间人攻击') from exc
            except paramiko.SSHException as exc:
                if not legacy_supported:
                    hint = '（当前 Paramiko 5 已移除 ssh-rsa/SHA-1 旧算法；如设备仅支持旧算法请升级设备 SSH 配置或改用 Paramiko 3.x 环境）'
                elif not self.spec.get('legacy_ssh'):
                    hint = '（如为老旧交换机/路由器，请在编辑设备中开启「兼容旧版 SSH 算法」）'
                else:
                    hint = ''
                raise ConnectionError(f'SSH 连接失败：{exc}{hint}') from exc
        elif transport == 'serial':
            import serial
            dev = self.spec['serial_port']
            try:
                port = serial.Serial(dev, self.spec['baud_rate'], timeout=0, write_timeout=3)
            except OSError as exc:
                # pyserial wraps Win32 errors in SerialException; do not depend on locale.
                detail = str(exc)
                if isinstance(exc, PermissionError) or 'PermissionError' in detail or getattr(exc, 'winerror', 0) == 5:
                    raise ConnectionError(f'{dev} 拒绝访问。请关闭占用同一串口的终端或其他工作台，再检查串口权限。') from exc
                if (isinstance(exc, FileNotFoundError) or 'FileNotFoundError' in detail
                        or getattr(exc, 'winerror', 0) in (2, 433) or 'None, 433)' in detail):
                    raise ConnectionError(f'{dev} 不存在或已拔出。请检查转接线与驱动，刷新串口并核对设备对应的 COM 号。') from exc
                raise
            self.sock = _SerialChannel(port)
        else:
            self.sock = socket.create_connection((self.host, self.port), timeout=4)

        self.sock.settimeout(0.3)
        # A device may still be asking a question after a USB reconnection.
        # Read queued bytes first, so Enter cannot accept a visible default.
        if transport != 'serial' or not self._readable(0.08):
            self.sock.sendall(self.line_end)
        banner = b''
        deadline = time.monotonic() + 5
        login_attempted = False
        while time.monotonic() < deadline:
            if not self._readable(0.25):
                continue
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            banner = (banner + chunk)[-65536:]
            if transport == 'serial' and self._waiting_question(banner) == 'confirmation' and self._quiet_confirmed():
                text = self._decode(banner)
                self.serial_pause = recovery.pause_info('confirmation', text, recovery.step_details('', 'connect'))
                return text
            if self._has_prompt(banner) and self._quiet_confirmed():
                banner = self._maybe_escalate_enable(banner)
                return self._decode(banner)
            if not login_attempted and _LOGIN_PROMPT_RE.search(banner[-96:]):
                login_attempted = True
                cred_key, entry = self._direct_credentials()
                if not entry or not entry.get('username'):
                    raise ConnectionError(
                        '设备控制台要求登录（Username/Password），请先在「凭据管理」中为该设备或 default 配置用户名与密码。'
                    )
                log.info('DirectConnection 走自动登录（凭据键: %s）', cred_key)
                if b'password' in banner[-48:].lower() and b'username' not in banner[-48:].lower() and b'login' not in banner[-48:].lower():
                    self.sock.sendall(self._encode_cli(entry.get('password', '')) + self.line_end)
                else:
                    self.sock.sendall(self._encode_cli(entry['username']) + self.line_end)
                    pw_prompt = self._read_until_idle(2.5, 0.25)
                    banner += pw_prompt
                    self.sock.sendall(self._encode_cli(entry.get('password', '')) + self.line_end)
                banner += self._read_until_idle(4.0, 0.35)
                if self._has_prompt(banner):
                    banner = self._maybe_escalate_enable(banner)
                    return self._decode(banner)
                deadline = time.monotonic() + 2
        if transport == 'serial':
            if not banner:
                raise ConnectionError('Console 未收到数据。请核对 COM 号、波特率、线缆和设备电源。')
            if _LOGIN_PROMPT_RE.search(banner[-96:]):
                raise ConnectionError('Console 仍在等待登录，请核对该串口的登录凭据。')
            raise ConnectionError(f'Console 已收到 {len(banner)} 字节，未识别命令提示符。请核对厂商、波特率和是否停在交互确认。')
        raise ConnectionError('未收到设备命令提示符，请确认设备已启动、系统选择正确且控制台已登录')

    def close(self):
        super().close()
        if self.ssh_client is not None:
            try:
                self.ssh_client.close()
            except Exception:
                pass
            self.ssh_client = None
        if self.bastion_client is not None:
            try:
                self.bastion_client.close()
            except Exception:
                pass
            self.bastion_client = None


def _check_port(port, host='127.0.0.1'):
    """Check if a single port is open. Returns device info or None."""
    s = None
    try:
        s = socket.socket()
        s.settimeout(CONNECT_TIMEOUT)
        if s.connect_ex((host, port)) == 0:
            return {'host': host, 'port': port, 'path': f'{host}:{port}'}
    except Exception:
        pass
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass
    return None


def scan_ports(start=2000, end=2050, progress_callback=None, *, host='127.0.0.1'):
    """Scan a port range in parallel using a thread pool."""
    start, end = max(1, min(start, end)), min(65535, max(start, end))
    return _probe_ports(range(start, end + 1), progress_callback, host=host)


def _probe_ports(ports, progress_callback=None, *, host='127.0.0.1'):
    if not ports:
        return []
    found = {}
    t0 = time.time()

    # 并发扫描：Flask-SocketIO 跑 threading 模式（Python 3.14 无 eventlet 可用），
    # 线程池 20 并发，均摊每端口约 80ms。
    from concurrent.futures import ThreadPoolExecutor, as_completed
    accepts_host = 'host' in inspect.signature(_check_port).parameters
    with ThreadPoolExecutor(max_workers=min(len(ports), 20)) as executor:
        if host == '127.0.0.1' or not accepts_host:
            futures = [executor.submit(_check_port, port) for port in ports]
        else:
            futures = [executor.submit(_check_port, port, host) for port in ports]
        for done_count, future in enumerate(as_completed(futures), 1):
            result = future.result()
            if result:
                found[result['port']] = result
            if progress_callback and done_count % 5 == 0:
                progress_callback(done_count, len(ports))

    if progress_callback:
        progress_callback(len(ports), len(ports))
    log.info('扫描 %s 共 %d 个端口完成: 发现 %d 台设备（%.1fs）',
             host, len(ports), len(found), time.time() - t0)
    return [found[port] for port in ports if port in found]


def _remember_scanned(result, *, merge=False, vendor='vrp'):
    global scanned_devices_ref
    with _lock:
        for item in result:
            item.setdefault('host', '127.0.0.1')
            item.setdefault('vendor', vendor)
            item['name'] = device_names.get(item['path'], item['path'])
        previous = {item['path']: item for item in scanned_devices_ref
                    if merge or item.get('source') == 'pro'}
        previous.update((item['path'], item) for item in result)
        scanned_devices_ref = list(previous.values())
        return scanned_devices_ref


def scan_devices(start: int = 2000, end: int = 2050, progress_callback=None, *, host: str = '127.0.0.1', vendor: str = 'vrp'):
    if not isinstance(host, str) or not re.fullmatch(r'[\w.:-]{1,253}', host.strip().strip('[]')):
        raise ValueError('扫描目标主机无效')
    clean_host = host.strip().strip('[]')
    if vendor not in vendor_lib.VALID_VENDORS:
        vendor = 'vrp'
    if not _scan_lock.acquire(blocking=False):
        raise RuntimeError('已有扫描任务正在运行，请稍后重试')
    try:
        result = scan_ports(start, end, progress_callback=progress_callback, host=clean_host)
        _remember_scanned(result, merge=(clean_host != '127.0.0.1'), vendor=vendor)
    finally:
        _scan_lock.release()
    return result


def _on_raw_terminal_chunk(path, text, *, record=False):
    if not text:
        return
    if record:
        _record_terminal(path, text)
    socketio.emit('terminal_raw_output', {'path': path, 'data': text, 'passive': bool(record)})


def _on_passive_disconnect(path, conn):
    if not _discard_conn(path, conn):
        return
    log.info('检测到设备 %s 被动断开', path)
    socketio.emit('device_disconnected', {'path': path, 'reason': 'peer_closed'})


def connect_device(port: int):
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return {'success': False, 'error': '端口号无效'}
    return _connect_path(f'127.0.0.1:{port}', port)


def refresh_pro_devices():
    global scanned_devices_ref
    with pro.lock:
        items = pro.discover()
        with _lock:
            scanned_devices_ref = [d for d in scanned_devices_ref if d.get('source') != 'pro'] + items
        return items


def _connect_requested(data):
    path = data.get('path')
    if path is None:
        return connect_device(data.get('port'))
    if not isinstance(path, str):
        return {'success': False, 'error': '设备 ID 无效'}
    with _lock:
        registered = path in registered_devices
        scanned_entry = next((e for e in scanned_devices_ref if e.get('path') == path), None)
    if path.startswith('pro:'):
        with pro.lock:
            with _lock:
                item = next((d for d in scanned_devices_ref if d['path'] == path), None)
            if not item:
                return {'success': False, 'path': path, 'error': '请刷新 Pro 沙箱后选择设备'}
            if not item['ready']:
                return {'success': False, 'path': path, 'error': 'Pro 设备未就绪，请在沙箱中开机后刷新'}
            return _connect_path(path, pro_item=item)
    if registered:
        return _connect_path(path)
    if scanned_entry and scanned_entry.get('host') and scanned_entry.get('port'):
        return _connect_path(path, scanned_entry['port'], host=scanned_entry['host'],
                             vendor=scanned_entry.get('vendor', 'vrp'))
    match = re.fullmatch(r'127\.0\.0\.1:([0-9]{1,5})', path)
    if match:
        return connect_device(int(match[1]))
    return {'success': False, 'error': '设备未添加或 ID 无效'}


def _connect_path(path, port=None, *, host='127.0.0.1', vendor='vrp', pro_item=None):
    with _lock:
        existing = devices.get(path)
        if isinstance(existing, _Connecting):
            return {'success': False, 'path': path, 'error': '设备正在连接'}
        if existing is not None:
            return {'success': False, 'path': path, 'error': '设备已连接'}
        spec = registered_devices.get(path)
        if spec and spec.get('transport') == 'serial':
            dev = spec['serial_port']
            for other in devices:
                owner = registered_devices.get(other, {})
                if owner.get('transport') == 'serial' and owner['serial_port'].casefold() == dev.casefold():
                    name = device_names.get(other) or owner['name']
                    return {'success': False, 'path': path, 'code': 'SERIAL_BUSY',
                            'error': f'{dev} 正由 {name} 使用。请先断开该会话，换好 Console 线后再连接。'}
        connecting = _Connecting()
        devices[path] = connecting
    conn = None
    try:
        if pro_item is not None:
            conn = ProConnection(pro_item)
        elif spec:
            conn = DirectConnection(spec)
        elif host != '127.0.0.1' or vendor != 'vrp':
            conn = DirectConnection({'name': path, 'transport': 'telnet', 'vendor': vendor, 'host': host, 'port': port})
        else:
            conn = TelnetConnection('127.0.0.1', port)
        banner = conn.connect()
        if isinstance(conn, DirectConnection):
            conn.observe_vendor(banner)
        with _lock:
            existing = devices.get(path)
            if existing is not connecting:
                conn.close()
                if isinstance(existing, TelnetConnection):
                    return {'success': False, 'error': 'Device already connected'}
                log.info('%s 连接建立期间被取消，已丢弃', path)
                return {'success': False, 'path': path,
                        'error': '连接已取消（建立期间被断开），请重新连接'}
            devices[path] = conn
            item = _device_info(path, port, connected=True)
            name = item['name']
        log.info('已连接 %s（%s）', path, name)
        _record_terminal(path, banner)
        if conn.sock is not None:
            conn.start_passive_pump(path, _on_raw_terminal_chunk, _on_passive_disconnect)
        return {'success': True, **item, 'banner': banner}
    except UntrustedHostKeyError as e:
        conn.close()
        with _lock:
            if devices.get(path) is connecting:
                devices.pop(path, None)
        log.warning('SSH 主机密钥未信任 %s: %s', path, e.host_key['fingerprint'])
        return {'success': False, 'path': path, 'code': 'HOST_KEY_UNTRUSTED',
                'host_key': e.host_key, 'error': str(e)}
    except Exception as e:
        if conn is not None:
            conn.close()  # 连接中途失败时释放已创建的通道
        with _lock:
            if devices.get(path) is connecting:
                devices.pop(path, None)
        log.warning('连接 %s 失败: %s', path, e)
        return {'success': False, 'path': path, 'error': str(e)}


def _discard_conn(path, conn):
    """仅移除原连接，底层关闭操作在全局锁外完成。"""
    with pro.lock if isinstance(conn, ProConnection) else nullcontext():
        with _lock:
            current = devices.get(path) is conn
            if current:
                devices.pop(path)
        try:
            conn.close()
        except OSError:
            log.debug('释放设备通道失败', exc_info=True)
        return current


def _try_reconnect(path):
    """断线后按 path 重建 Telnet 连接；成功登记并返回新连接，失败返回 None。"""
    try:
        port = int(path.split(':')[1])
    except (IndexError, ValueError):
        return None
    conn = TelnetConnection('127.0.0.1', port)
    try:
        conn.connect()
    except Exception as e:
        conn.close()
        log.warning('%s 自动重连失败: %s', path, e)
        return None
    with _lock:
        existing = devices.get(path)
        if isinstance(existing, TelnetConnection):
            conn.close()  # 其他线程已重连成功，复用它
            return existing
        devices[path] = conn
    log.info('%s 自动重连成功', path)
    return conn


def _device_storage_key(path):
    if isinstance(path, str) and path.startswith('pro:'):
        return f"{pro_config.get_pro()['base_url']}#{path}"
    return path


def _device_safety_flags(path: str):
    with _lock:
        spec = registered_devices.get(path) or {}
        meta = device_meta.get(_device_storage_key(path)) or {}
        env = meta.get('env') or spec.get('env') or 'simulator'
        read_only = bool(meta.get('read_only', spec.get('read_only', False)))
        policy = safety_policy
    return policy, env, read_only


def _safety_guard(path: str, commands: list[str], *, mode: str = 'command', confirm_dangerous: bool = False):
    policy, env, read_only = _device_safety_flags(path)
    verdict = safety_lib.check_command_safety(
        policy, env=env, read_only=read_only, commands=commands, mode=mode,
        confirm_dangerous=confirm_dangerous,
    )
    if not verdict['allowed']:
        return {'success': False, 'path': path, **{k: v for k, v in verdict.items() if k != 'allowed'}}
    return None


def _run_step(conn, command, timeout, *, stage='command', index=0, total=1, pairs=None):
    serial = getattr(conn, 'console_text', None) is not None
    if serial:
        conn.serial_step = recovery.step_details(command, stage, index, total)
    if pairs is None:
        output = conn.send_cmd(command, timeout=timeout)
    else:
        output = conn.send_interactive_cmd(command, pairs, timeout=timeout)
    if serial:
        conn.serial_step = None
        if re.fullmatch(r'\s*sh(?:ow)?\s+(?:ver(?:sion)?|run(?:ning-config)?)\s*', command, re.I):
            conn.observe_vendor(output)
        elif conn.vendor == 'generic':
            conn.observe_vendor(output.rstrip().split('\n')[-1])
    return output


def _serial_failure(path, conn, reason, output):
    details = conn.serial_step or recovery.step_details('')
    conn.serial_step = None
    info = recovery.pause_info(reason, output, details)
    retained = False
    if reason in ('confirmation', 'authentication', 'deadline'):
        with _lock:
            if devices.get(path) is conn and conn.sock and conn.sock.port.is_open:
                conn.serial_pause = info
                conn.serial_tail = ''
                retained = True
    log.warning('%s Console 未确认 vendor=%s stage=%s step=%s/%s cmd=%s reason=%s retained=%s tail=%s',
                path, conn.vendor, info['stage'], info['step'], info['total'], info['family'],
                reason, retained, info['tail'])
    if retained:
        if output:
            _record_terminal(path, output)
        conn._notify_serial()
        message = recovery.pause_message(info)
    else:
        _discard_conn(path, conn)
        message = 'Console 连接已关闭，结果未确认，请核对设备状态，勿直接重发。'
    result = {'success': False, 'path': path, 'code': 'OUTCOME_UNKNOWN', 'end_reason': reason,
              'output': output, 'error': message, 'connection_retained': retained,
              'stage': info['stage'], 'command_family': info['family']}
    if info['step']:
        result['stopped_at'] = info['step'] - 1
    return result


def _execute_with_reconnect(path, op, *, interrupt=False, activity_title=None, activity_source=None):
    """按设备串行执行；连接中断时不重发结果未知的命令。"""
    if not isinstance(path, str):
        return {'success': False, 'error': '设备路径无效'}
    with _lock:
        if path not in devices:
            return {'success': False, 'path': path, 'error': 'Device not connected'}
        conn = devices[path]
    if not isinstance(conn, TelnetConnection):
        return {'success': False, 'path': path,
                'error': 'Device connection is being established, retry later'}

    def execute():
        with _lock:
            if devices.get(path) is not conn:
                return {'success': False, 'path': path, 'error': '连接已断开或已更换'}
        if getattr(conn, 'serial_pause', None):
            return {'success': False, 'path': path, 'code': 'SERIAL_PAUSED',
                    'error': '串口等待人工核对。请在工作台真交互终端处理后解除暂停，本次未发送命令。'}
        if not interrupt:
            conn.pause_pump()
            if activity_title:
                socketio.emit('ai_activity', {
                    'path': path, 'active': True,
                    'source': activity_source or 'Web', 'title': activity_title[:80],
                })
        try:
            return op(conn)
        except UnicodeEncodeError as exc:
            return {'success': False, 'path': path, 'code': 'SERIAL_ENCODING',
                    'error': f'串口编码 {exc.encoding.upper()} 无法表示输入字符。请核对设备编码或改用英文。'}
        except (CommandOutcomeUnknown, OSError) as e:
            # 命令可能已经到达设备，不允许自动重发。
            reason = getattr(e, 'reason', 'connection_lost')
            output = getattr(e, 'output', '')
            if getattr(conn, 'console_text', None) is not None:
                return _serial_failure(path, conn, reason, output)
            hint = '请重新连接并核对设备当前状态，勿直接重发。'
            log.warning('%s 命令结果未确认，关闭连接 reason=%s vendor=%s transport=%s',
                        path, reason, conn.vendor, getattr(conn, 'spec', {}).get('transport', 'console'))
            _discard_conn(path, conn)
            return {'success': False, 'path': path, 'code': 'OUTCOME_UNKNOWN',
                    'end_reason': reason, 'output': output,
                    'error': '命令结果未确认，连接已断开。' + hint}
        except Exception:
            log.exception('%s 命令执行失败', path)
            return {'success': False, 'path': path, 'error': '命令执行失败，请查看服务日志'}
        finally:
            if not interrupt:
                if activity_title:
                    socketio.emit('ai_activity', {'path': path, 'active': False})
                conn.resume_pump()

    if interrupt:
        return execute()
    with conn._operation_lock:
        return execute()


def _valid_command(command):
    return (isinstance(command, str) and bool(command.strip()) and len(command) <= 4096
            and not any(char in command for char in '\r\n\x00'))


def send_command(path: str, command: str, timeout: int = 10, *, confirm_dangerous: bool = False,
                 source: str = 'Web', silent: bool = False, _stage='command'):
    if not _valid_command(command):
        return {'success': False, 'path': path, 'error': '命令无效：仅允许单行，最多 4096 字符'}
    blocked = _safety_guard(path, [command], mode='command', confirm_dangerous=confirm_dangerous)
    if blocked:
        return blocked

    def op(conn):
        prev_suppress = getattr(conn, '_suppress_chunk_stream', False)
        if silent:
            conn._suppress_chunk_stream = True
        try:
            result = _run_step(conn, command, timeout, stage=_stage)
        finally:
            if silent:
                conn._suppress_chunk_stream = prev_suppress
        if not silent:
            _record_terminal(path, result)
        ok, err_line = vendor_lib.detect_cli_error(getattr(conn, 'vendor', 'vrp'), result)
        resp = {'success': True, 'path': path, 'output': result, 'command_ok': ok}
        if err_line:
            resp['error_line'] = err_line
        return resp

    return _execute_with_reconnect(
        path,
        op,
        activity_title=None if silent else command,
        activity_source=source,
    )


def send_commands(path: str, commands, timeout: int = 10, stop_on_error: bool = True,
                  *, confirm_dangerous: bool = False, source: str = 'Web'):
    """顺序执行多条命令，按命令逐条返回结果（含多厂商 command_ok 错误识别）。"""
    if not isinstance(commands, list) or not commands:
        return {'success': False, 'error': 'commands 必须是非空命令列表'}
    if len(commands) > 200:
        return {'success': False, 'error': f'命令数超过上限（{len(commands)}/200），请分批调用'}
    if not all(_valid_command(command) for command in commands):
        return {'success': False, 'error': '命令列表包含无效命令，未执行任何命令'}
    blocked = _safety_guard(path, commands, mode='commands', confirm_dangerous=confirm_dangerous)
    if blocked:
        return blocked
    results = []

    def op(conn):
        if getattr(conn, 'console_text', None):
            for line in commands:
                conn._encode_cli(line)  # validate the full batch before the first write
        v = getattr(conn, 'vendor', 'vrp')
        i = 0
        while i < len(commands):
            cmd = commands[i]
            if not isinstance(cmd, str) or not cmd.strip():
                results.append({'index': i, 'command': str(cmd), 'command_ok': False,
                                'error_line': '命令为空或不是字符串'})
                return {'success': True, 'path': path, 'results': results,
                        'stopped_at': i, 'message': f'第 {i + 1} 条命令为空，已停止'}
            out = _run_step(conn, cmd, timeout, index=i, total=len(commands))
            _record_terminal(path, out)
            ok, err_line = vendor_lib.detect_cli_error(v, out)
            item = {'index': i, 'command': cmd, 'output': out, 'command_ok': ok}
            if err_line:
                item['error_line'] = err_line
            results.append(item)
            if not ok and stop_on_error:
                return {'success': True, 'path': path, 'results': results,
                        'stopped_at': i, 'message': f'命令 [{cmd}] 执行出错，已停止后续命令'}
            i += 1
        return {'success': True, 'path': path, 'results': results, 'stopped_at': None}

    resp = _execute_with_reconnect(path, op, activity_title=f'批量命令 ({len(commands)}条)', activity_source=source)
    resp.setdefault('results', results)
    return resp


_CE_UNCOMMITTED_PROMPT_RE = re.compile(
    r'(?:^|[\r\n])[ \t]*(?:(?:HRP|hrp)_[MSms])?\[~[^\r\n\]]+\][ \t]*$'
)


def send_config(path: str, commands, timeout: int = 10, *, confirm_dangerous: bool = False,
                source: str = 'Web', auto_snapshot: bool = True):
    """多厂商配置模式封装：VRP/Comware (system-view/return)、IOS/RGOS (configure terminal/end)。"""
    if not isinstance(commands, list) or not commands:
        return {'success': False, 'error': 'commands 必须是非空命令列表'}
    if len(commands) > 200:
        return {'success': False, 'error': '命令数超过上限（200），请分批调用'}
    if not all(_valid_command(command) for command in commands):
        return {'success': False, 'error': '命令列表包含无效命令，未执行任何命令'}
    blocked = _safety_guard(path, commands, mode='config', confirm_dangerous=confirm_dangerous)
    if blocked:
        return blocked

    with _lock:
        current = devices.get(path) if isinstance(path, str) else None
    if getattr(current, 'serial_pause', None):
        return {'success': False, 'path': path, 'code': 'SERIAL_PAUSED',
                'error': '串口等待人工核对。请先在真交互终端处理，当前配置未发送。'}
    if getattr(current, 'vendor', '') in ('ios', 'rgos') or (
            getattr(current, 'console_text', None) and current.vendor == 'generic'):
        if any(re.fullmatch(r'(?:enable|conf(?:igure)?\s+t(?:erminal)?|end)', c.strip(), re.I) for c in commands):
            return {'success': False, 'path': path, 'code': 'CONFIG_WRAPPER',
                    'error': 'send_config 自动进入和退出配置模式。请只传配置正文，去掉 enable、configure terminal 和末尾的 end，保留子模式的 exit。未执行任何命令。'}

    # Auto-snapshot real hardware before applying configuration when policy enables it
    policy, env, _ = _device_safety_flags(path)
    if auto_snapshot and env in ('lab_hw', 'prod_hw', 'full_auto') and policy.get('auto_snapshot_hardware'):
        try:
            snapshot = capture_snapshot(path, label='变更前自动备份', timeout=max(timeout, 20), source=source)
            if snapshot.get('code') in ('OUTCOME_UNKNOWN', 'SERIAL_PAUSED'):
                return {**snapshot, 'stage': 'snapshot', 'config_ok': False,
                        'error': '读取变更前快照时中断，未开始配置。' + snapshot.get('error', '')}
        except Exception:
            log.warning('真机配置前自动快照失败 %s', path, exc_info=True)

    results = []

    def op(conn):
        if getattr(conn, 'console_text', None):
            for line in commands:
                conn._encode_cli(line)  # validate the full batch before the first write
        v = getattr(conn, 'vendor', 'vrp')
        profile = vendor_lib.get_vendor(v)
        if not profile.enter_config_cmd or not profile.exit_config_cmd:
            if getattr(conn, 'console_text', None):
                return {'success': False, 'path': path, 'code': 'SERIAL_VENDOR_UNKNOWN',
                        'error': '未识别串口设备系统。先核对设备，若为锐捷，在特权提示符下运行 show version 或在设备资产中选择锐捷 RGOS。未下发配置。'}
            return {'success': False, 'path': path, 'error': '此设备请使用 send_commands 显式进入和退出配置模式'}

        enter_cmd = profile.enter_config_cmd
        exit_cmd = profile.exit_config_cmd
        out = _run_step(conn, enter_cmd, timeout, stage='enter', total=len(commands))
        _record_terminal(path, out)
        ok, err_line = vendor_lib.detect_cli_error(v, out)
        if not ok or not vendor_lib.is_config_prompt(v, out):
            return {'success': True, 'path': path, 'config_ok': False,
                    'error': f'进入配置视图失败: {err_line or out.strip()[-200:]}',
                    'results': [{'command': enter_cmd, 'output': out, 'command_ok': ok}]}
        results.append({'index': -1, 'command': enter_cmd, 'output': out, 'command_ok': True})

        failed = None
        last_out = out
        for i, cmd in enumerate(commands):
            if not isinstance(cmd, str) or not cmd.strip():
                failed = (i, cmd, '命令为空或不是字符串')
                break
            out = _run_step(conn, cmd, timeout, index=i, total=len(commands))
            last_out = out
            _record_terminal(path, out)
            ok, err_line = vendor_lib.detect_cli_error(v, out)
            if ok and v in ('rgos', 'ios') and not vendor_lib.is_config_prompt(v, out):
                ok, err_line = False, '设备意外离开配置模式'
            item = {'index': i, 'command': cmd, 'output': out, 'command_ok': ok}
            if err_line:
                item['error_line'] = err_line
            results.append(item)
            if not ok:
                failed = (i, cmd, err_line)
                break

        # Huawei CE (VRP8) two-phase commit: [~HOST] prompts ask Y/N/C on `return` if uncommitted.
        ce_uncommitted = (
            v == 'vrp'
            and bool(_CE_UNCOMMITTED_PROMPT_RE.search(vendor_lib.clean_cli_output(last_out)[-120:]))
        )
        if ce_uncommitted:
            if failed is None:
                out_commit = conn.send_cmd('commit', timeout=max(timeout, 15))
                _record_terminal(path, out_commit)
                c_ok, c_err = vendor_lib.detect_cli_error(v, out_commit)
                results.append({'index': len(commands), 'command': 'commit', 'output': out_commit,
                                'command_ok': c_ok, **({'error_line': c_err} if c_err else {})})
                if not c_ok:
                    failed = (len(commands), 'commit', c_err or 'commit 失败')
            else:
                out_clr = conn.send_cmd('clear configuration candidate', timeout=timeout)
                _record_terminal(path, out_clr)

        if v in ('rgos', 'ios') and not vendor_lib.is_config_prompt(v, last_out):
            return {'success': True, 'path': path, 'config_ok': False, 'results': results,
                    'error': f'第 {i + 1} 条命令后已离开配置模式，已停止，请检查当前配置。'}
        out_ret = _run_step(conn, exit_cmd, timeout, stage='exit', total=len(commands))
        _record_terminal(path, out_ret)
        back_ok = vendor_lib.is_user_prompt(v, out_ret)

        if failed:
            i, cmd, why = failed
            resp = {'success': True, 'path': path, 'config_ok': False, 'results': results,
                    'error': f'第 {i + 1} 条命令 [{cmd}] 出错: {why}，已停止'}
        else:
            resp = {'success': True, 'path': path, 'config_ok': True, 'results': results}
        if not back_ok:
            resp['warning'] = f'{exit_cmd} 后未确认回到用户视图，请检查设备状态'
        return resp

    resp = _execute_with_reconnect(path, op, activity_title=f'配置下发 ({len(commands)}条)', activity_source=source)
    if resp.get('code') == 'OUTCOME_UNKNOWN':
        count = sum(1 for item in results if item['index'] >= 0)
        stage = 'enter' if not results else ('exit' if count == len(commands) or not results[-1]['command_ok'] else 'command')
        resp.update(config_ok=False, stage=stage)
        if stage == 'command':
            resp['stopped_at'] = count
            if not resp.get('connection_retained'):
                resp['error'] = f'第 {count + 1} 条配置未确认，后续未下发。' + resp['error']
        log.warning('配置中断 stage=%s completed=%d total=%d', stage, count, len(commands))
    resp.setdefault('results', results)
    return resp


def send_break(path: str):
    def op(conn):
        result = conn.send_break()
        if result:
            _record_terminal(path, result)
        return {'success': True, 'path': path, 'output': result}

    return _execute_with_reconnect(path, op, interrupt=True)


def _normalize_interactions(interactions):
    """校验并归一化交互应答表：[{'trigger':..,'response':..}, ...] → [(trigger, response), ...]。"""
    if not isinstance(interactions, list) or not interactions:
        return None, "interactions 必须是非空数组，形如 [{'trigger': 'Are you sure', 'response': 'Y'}]"
    if len(interactions) > 20:
        return None, 'interactions 最多 20 条'
    pairs = []
    for i, item in enumerate(interactions):
        if not isinstance(item, dict):
            return None, f'interactions[{i}] 必须是对象（含 trigger/response 字段）'
        trigger = item.get('trigger')
        response = item.get('response')
        if not isinstance(trigger, str) or not trigger.strip():
            return None, f'interactions[{i}].trigger 必须是非空字符串'
        if len(trigger) > 200:
            return None, f'interactions[{i}].trigger 超过 200 字符上限'
        if not isinstance(response, str):
            return None, f'interactions[{i}].response 必须是字符串'
        if len(response) > 4096 or '\x00' in response:
            return None, f'interactions[{i}].response 过长或无效'
        pairs.append((trigger, response))
    return pairs, None


def send_interactive(path: str, command: str, interactions, timeout: int = 30,
                     *, confirm_dangerous: bool = False, source: str = 'Web'):
    """通用交互式命令：按 interactions 顺序应答设备确认提示。"""
    if not isinstance(command, str) or not command.strip():
        return {'success': False, 'error': '命令不能为空'}
    if not _valid_command(command):
        return {'success': False, 'error': '命令无效：仅允许单行，最多 4096 字符'}
    pairs, err = _normalize_interactions(interactions)
    if err:
        return {'success': False, 'error': err}
    blocked = _safety_guard(path, [command], mode='interactive', confirm_dangerous=confirm_dangerous)
    if blocked:
        return blocked

    def op(conn):
        if getattr(conn, 'console_text', None):
            for trigger, response in pairs:
                conn._encode_cli(trigger)
                conn._encode_cli(response)
        result = _run_step(conn, command, timeout, pairs=pairs)
        _record_terminal(path, result)
        ok, err_line = vendor_lib.detect_cli_error(getattr(conn, 'vendor', 'vrp'), result)
        resp = {'success': True, 'path': path, 'output': result, 'command_ok': ok}
        if err_line:
            resp['error_line'] = err_line
        return resp

    return _execute_with_reconnect(path, op, activity_title=f'交互命令: {command}', activity_source=source)


def save_device_config(path: str, timeout: int = 30, *, source: str = 'Web'):
    """Multi-vendor configuration save: VRP (interactive save), Comware (save force), IOS/RGOS (write memory)."""
    vendor = 'vrp'
    if isinstance(path, str):
        with _lock:
            conn = devices.get(path)
            spec = registered_devices.get(path)
            if isinstance(conn, TelnetConnection):
                vendor = getattr(conn, 'vendor', 'vrp')
            elif spec:
                vendor = spec.get('vendor', 'vrp')
    profile = vendor_lib.get_vendor(vendor)
    if profile.save_mode is None:
        return {'success': False, 'path': path, 'error': '通用设备请手动发送对应系统的保存命令'}
    blocked = _safety_guard(path, [profile.save_cmd or 'save'], mode='save', confirm_dangerous=True)
    if blocked:
        return blocked
    if profile.save_mode == 'interactive_vrp':
        return send_interactive(path, 'save', [
            {'trigger': 'Are you sure to continue', 'response': 'Y'},
            {'trigger': 'Please input the file name', 'response': ''},
            {'trigger': 'overwrite', 'response': 'Y'},
        ], timeout=timeout, confirm_dangerous=True, source=source)
    return send_command(path, profile.save_cmd, timeout=timeout, confirm_dangerous=True, source=source)


def disconnect_device(path: str):
    if isinstance(path, str) and path.startswith('pro:'):
        with pro.lock:
            return _disconnect_device(path)
    return _disconnect_device(path)


def _disconnect_device(path: str):
    with _lock:
        if path not in devices:
            return {'success': False, 'error': 'Device not connected'}
        conn = devices.pop(path)
    if isinstance(conn, _Connecting):
        return {'success': True, 'path': path, 'note': 'Connection attempt cancelled'}
    try:
        conn.close()
        log.info('已断开 %s', path)
        _clear_terminal(path)
        return {'success': True, 'path': path}
    except Exception as e:
        log.warning('断开 %s 异常: %s', path, e)
        return {'success': False, 'error': str(e)}


def get_connected_devices():
    with _lock:
        return [_device_info(path, conn.port, connected=True)
                for path, conn in devices.items() if isinstance(conn, TelnetConnection)]


def _device_info(path, port=None, *, connected=False):
    spec = registered_devices.get(path)
    scanned_entry = next((e for e in scanned_devices_ref if e.get('path') == path), None)
    if spec:
        item = dict(spec)
    elif path.startswith('pro:'):
        item = dict(scanned_entry or getattr(devices.get(path), 'item', {}) or {'port': None, 'transport': 'pro', 'source': 'pro', 'vendor': 'vrp'})
    else:
        item = {
            'host': (scanned_entry or {}).get('host', '127.0.0.1'),
            'port': port if port is not None else (scanned_entry or {}).get('port'),
            'transport': 'telnet',
            'vendor': (scanned_entry or {}).get('vendor', 'vrp'),
        }
    item.pop('username', None)
    if item.get('transport') == 'serial':
        live = devices.get(path) if connected else None
        item['serial_pause'] = getattr(live, 'serial_pause', None)
        item['serial_id'] = getattr(live, 'serial_id', None)
        item['auto_vendor'] = bool(live and getattr(live, 'vendor', None) == 'rgos' and item.get('vendor') == 'generic')
        if item['auto_vendor']:
            item['vendor'] = 'rgos'
    meta = device_meta.get(_device_storage_key(path)) or {}
    item.update(
        path=path,
        name=device_names.get(_device_storage_key(path), item.get('name', path)),
        connected=connected,
        registered=bool(spec),
        env=meta.get('env') or item.get('env') or 'simulator',
        read_only=bool(meta.get('read_only', item.get('read_only', False))),
        legacy_ssh=bool(item.get('legacy_ssh', False)),
    )
    return item


def get_device_inventory():
    with _lock:
        ports = {entry['path']: entry['port'] for entry in scanned_devices_ref}
        ports.update((path, conn.port) for path, conn in devices.items() if isinstance(conn, TelnetConnection))
        return [_device_info(path, ports.get(path), connected=isinstance(devices.get(path), TelnetConnection))
                for path in dict.fromkeys([*ports, *registered_devices])]


def _validate_device_spec(data, existing=None):
    name = data.get('name', existing['name'] if existing else None)
    transport = data.get('transport', existing['transport'] if existing else None)
    vendor = data.get('vendor', existing['vendor'] if existing else None)
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64 or not name.strip().isprintable():
        raise ValueError('设备名称须为 1–64 个可见字符')
    if transport not in ('ssh', 'serial', 'telnet') or vendor not in vendor_lib.VALID_VENDORS:
        raise ValueError('连接方式或设备系统无效')
    spec = {'name': name.strip(), 'transport': transport, 'vendor': vendor}
    if transport == 'serial':
        serial_port = data.get('serial_port', existing.get('serial_port') if existing else None)
        baud_rate = data.get('baud_rate', existing.get('baud_rate') if existing else None)
        if not isinstance(serial_port, str) or not re.fullmatch(r'(?:COM[1-9][0-9]*|/dev/(?:tty|cu\.)[\w.-]+)', serial_port, re.I):
            raise ValueError('串口名称无效，请填写 COM 端口或 /dev 下的串口')
        if baud_rate not in (9600, 19200, 38400, 57600, 115200):
            raise ValueError('波特率无效')
        encoding = normalize_encoding(data.get('serial_encoding', (existing or {}).get('serial_encoding', 'auto')))
        spec.update(serial_port=serial_port, baud_rate=int(baud_rate), serial_encoding=encoding)
        target_key = ('serial_port', 'name')
        suggested_path = None
    else:
        host = data.get('host', existing.get('host') if existing else None)
        port = data.get('port', existing.get('port') if existing else None)
        if not isinstance(host, str) or not re.fullmatch(r'[\w.:-]{1,253}', host.strip().strip('[]')):
            raise ValueError('请输入主机名或 IP 地址')
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError('端口必须介于 1 和 65535')
        host = host.strip().strip('[]').lower()
        spec.update(host=host, port=port)
        target_key = ('host', 'port')
        suggested_path = None
        if transport == 'telnet' and host in ('localhost', '127.0.0.1'):
            spec['host'] = '127.0.0.1'
            suggested_path = f'127.0.0.1:{port}'
        if transport == 'ssh':
            raw_user = data.get('username')
            if (raw_user is None or raw_user == '') and existing and existing.get('transport') == 'ssh':
                username = existing.get('username')
            else:
                username = raw_user
            if not isinstance(username, str) or not re.fullmatch(r'[^\s\x00-\x1f]{1,64}', username):
                raise ValueError('请输入有效的 SSH 用户名')
            spec['username'] = username
            if 'legacy_ssh' in data or (existing and 'legacy_ssh' in existing):
                spec['legacy_ssh'] = bool(data.get('legacy_ssh', existing.get('legacy_ssh', False) if existing else False))
            if 'bastion' in data or (existing and 'bastion' in existing):
                raw_b = data.get('bastion', existing.get('bastion') if existing else None)
                if raw_b is not None:
                    if not isinstance(raw_b, dict):
                        raise ValueError('跳板机 bastion 配置格式无效')
                    b_host = str(raw_b.get('host') or '').strip().strip('[]').lower()
                    if b_host:
                        if not re.fullmatch(r'[\w.:-]{1,253}', b_host):
                            raise ValueError('跳板机主机地址无效')
                        try:
                            b_port = int(raw_b.get('port') or 22)
                        except (TypeError, ValueError):
                            raise ValueError('跳板机端口无效')
                        if not 1 <= b_port <= 65535:
                            raise ValueError('跳板机端口必须介于 1 和 65535')
                        b_user = str(raw_b.get('username') or username).strip()
                        if not re.fullmatch(r'[^\s\x00-\x1f]{1,64}', b_user):
                            raise ValueError('跳板机用户名无效')
                        spec['bastion'] = {
                            'host': b_host,
                            'port': b_port,
                            'username': b_user,
                            'legacy_ssh': bool(raw_b.get('legacy_ssh', False)),
                        }
    if 'env' in data or (existing and 'env' in existing):
        env = data.get('env', existing.get('env', 'simulator') if existing else 'simulator')
        if env not in safety_lib.VALID_ENVS:
            raise ValueError('设备环境分级无效')
        spec['env'] = env
    if 'read_only' in data or (existing and 'read_only' in existing):
        spec['read_only'] = bool(data.get('read_only', existing.get('read_only', False) if existing else False))
    return spec, target_key, suggested_path


def register_device(data):
    spec, target_key, suggested_path = _validate_device_spec(data)
    path = suggested_path or ('device:' + uuid4().hex)
    with _lock:
        for existing in registered_devices.values():
            if existing['transport'] == spec['transport'] and all(
                    str(existing.get(key)).casefold() == str(spec[key]).casefold() for key in target_key):
                raise ValueError('该串口已有同名设备，请填写不同设备名' if spec['transport'] == 'serial' else '该连接已在设备清单中')
        if path in devices:
            raise ValueError('此端口已有连接，请先断开')
        updated = {**registered_devices, path: spec}
        _save_json(INVENTORY_FILE, updated)
        registered_devices[path] = spec
        return _device_info(path)


def get_registered_device_detail(path: str):
    with _lock:
        spec = registered_devices.get(path)
        if spec is None:
            raise LookupError('设备不存在或非手动登记设备')
        info = dict(spec)
        info.update(
            path=path,
            name=device_names.get(path, spec.get('name', path)),
            connected=isinstance(devices.get(path), TelnetConnection),
            registered=True,
        )
        return info


def update_device(path: str, data: dict):
    with _lock:
        existing = registered_devices.get(path)
        if existing is None:
            raise LookupError('设备不存在或非手动登记设备')
        spec, target_key, _ = _validate_device_spec(data, existing=existing)
        conn_fields = ('transport', 'host', 'port', 'serial_port', 'baud_rate', 'username', 'bastion')
        conn_changed = any(spec.get(k) != existing.get(k) for k in conn_fields)
        if spec['transport'] == 'serial':
            conn_changed |= spec['serial_encoding'] != existing.get('serial_encoding', 'auto')
        live_conn = devices.get(path)
        if live_conn is not None and conn_changed:
            raise ValueError('设备当前已连接，修改连接参数前请先断开连接')
        for other_path, other in registered_devices.items():
            if other_path == path:
                continue
            if other['transport'] == spec['transport'] and all(
                    str(other.get(key)).casefold() == str(spec[key]).casefold() for key in target_key):
                raise ValueError('该连接地址已在设备清单中')
        updated_inv = {**registered_devices, path: spec}
        _save_json(INVENTORY_FILE, updated_inv)
        updated_names = None
        if path in device_names and device_names[path] != spec['name']:
            updated_names = dict(device_names)
            updated_names[path] = spec['name']
            _save_json(NAMES_FILE, updated_names)
        registered_devices[path] = spec
        if updated_names is not None:
            device_names.clear()
            device_names.update(updated_names)
        if isinstance(live_conn, DirectConnection):
            if existing['vendor'] != spec['vendor']:
                live_conn.vendor = spec['vendor']
                live_conn.pagers = vendor_lib.get_vendor(live_conn.vendor).pagers
            live_conn.spec = dict(spec)
        return _device_info(path, connected=isinstance(live_conn, TelnetConnection))


def delete_device(path: str):
    with _lock:
        if path not in registered_devices:
            raise LookupError('设备不存在或非手动登记设备')
        is_connected = path in devices
    disconnected = False
    if is_connected:
        disc = disconnect_device(path)
        disconnected = bool(disc.get('success'))
    with _lock:
        if path not in registered_devices:
            raise LookupError('设备不存在或非手动登记设备')
        updated_inv = {k: v for k, v in registered_devices.items() if k != path}
        _save_json(INVENTORY_FILE, updated_inv)
        updated_names = None
        if path in device_names:
            updated_names = {k: v for k, v in device_names.items() if k != path}
            _save_json(NAMES_FILE, updated_names)
        registered_devices.pop(path, None)
        if updated_names is not None:
            device_names.clear()
            device_names.update(updated_names)
    return {'success': True, 'path': path, 'disconnected': disconnected}


# --- Custom Quick Commands ---
MAX_CUSTOM_COMMANDS = 200


def list_custom_commands():
    with _lock:
        return [dict(item) for item in custom_commands]


def add_custom_command(data: dict):
    vendor = data.get('vendor', 'vrp')
    category = (data.get('category') or '自定义').strip() if isinstance(data.get('category', '自定义'), str) else ''
    label = data.get('label')
    command = data.get('command')
    if vendor not in vendor_lib.VALID_VENDORS:
        raise ValueError('设备系统无效')
    if not category or len(category) > 32 or not category.isprintable():
        raise ValueError('分类名称须为 1–32 个可见字符')
    if not isinstance(label, str) or not label.strip() or len(label.strip()) > 64 or not label.strip().isprintable():
        raise ValueError('命令名称须为 1–64 个可见字符')
    if not isinstance(command, str) or not command.strip() or len(command) > 512 or any(c in command for c in '\r\n\x00'):
        raise ValueError('命令须为非空单行，最多 512 字符')
    item = {
        'id': uuid4().hex,
        'vendor': vendor,
        'category': category,
        'label': label.strip(),
        'command': command.rstrip('\r\n'),
    }
    with _lock:
        if len(custom_commands) >= MAX_CUSTOM_COMMANDS:
            raise ValueError(f'自定义命令已达上限（{MAX_CUSTOM_COMMANDS} 条）')
        updated = [*custom_commands, item]
        _save_json(CUSTOM_COMMANDS_FILE, updated)
        custom_commands.clear()
        custom_commands.extend(updated)
    return item


def delete_custom_command(cmd_id: str):
    with _lock:
        updated = [item for item in custom_commands if item.get('id') != cmd_id]
        if len(updated) == len(custom_commands):
            raise LookupError('自定义命令不存在')
        _save_json(CUSTOM_COMMANDS_FILE, updated)
        custom_commands.clear()
        custom_commands.extend(updated)
    return {'success': True, 'id': cmd_id}


# --- Credentials Management (masked reads, DPAPI-backed writes) ---
def _masked_credentials_locked():
    entries = []
    for key in sorted(device_credentials.keys()):
        entry = device_credentials.get(key)
        if isinstance(entry, dict):
            entries.append({
                'key': key,
                'username': str(entry.get('username', '')),
                'password_set': bool(entry.get('password')),
                'enable_password_set': bool(entry.get('enable_password')),
            })
    return entries


def get_credentials_info():
    with _lock:
        entries = _masked_credentials_locked()
    return {'success': True, 'entries': entries, 'status': credentials_status(CRED_FILE)}


def upsert_credential(data: dict):
    key = data.get('key')
    username = data.get('username')
    password = data.get('password')
    enable_password = data.get('enable_password')
    keep_password = bool(data.get('keep_password', False))
    if not isinstance(key, str) or not key.strip() or len(key.strip()) > 260 or any(c.isspace() or ord(c) < 32 for c in key.strip()):
        raise ValueError('凭据键无效（示例：default、127.0.0.1:2000 或 ssh://10.0.0.1:22）')
    key = key.strip()
    if not isinstance(username, str) or not username.strip() or len(username.strip()) > 128 or any(c in username for c in '\r\n\x00'):
        raise ValueError('用户名须为 1–128 个有效字符')
    username = username.strip()
    if password is not None and (not isinstance(password, str) or len(password) > 512 or any(c in password for c in '\r\n\x00')):
        raise ValueError('密码格式无效')
    if enable_password is not None and (not isinstance(enable_password, str) or len(enable_password) > 512 or any(c in enable_password for c in '\r\n\x00')):
        raise ValueError('Enable 提权密码格式无效')
    with _lock:
        updated = {k: dict(v) if isinstance(v, dict) else v for k, v in device_credentials.items()}
        existing = updated.get(key) if isinstance(updated.get(key), dict) else None
        if (password is None or password == '') and keep_password and existing is not None:
            resolved_password = existing.get('password', '')
        else:
            if not password:
                raise ValueError('请输入登录密码')
            resolved_password = password
        record = {'username': username, 'password': resolved_password}
        if enable_password:
            record['enable_password'] = enable_password
        elif keep_password and existing and existing.get('enable_password'):
            record['enable_password'] = existing['enable_password']
        updated[key] = record
        save_credentials(CRED_FILE, updated)
        device_credentials.clear()
        device_credentials.update(updated)
        entries = _masked_credentials_locked()
    log.info('已更新本机凭据（键: %s）', key)
    out_entry = {'key': key, 'username': username, 'password_set': bool(resolved_password)}
    if record.get('enable_password'):
        out_entry['enable_password_set'] = True
    return {
        'success': True,
        'entry': out_entry,
        'entries': entries,
        'status': credentials_status(CRED_FILE),
    }


def remove_credential(key: str):
    if not isinstance(key, str) or not key.strip():
        raise ValueError('凭据键无效')
    key = key.strip()
    with _lock:
        if key not in device_credentials:
            raise LookupError('凭据不存在')
        updated = {k: (dict(v) if isinstance(v, dict) else v) for k, v in device_credentials.items() if k != key}
        save_credentials(CRED_FILE, updated)
        device_credentials.clear()
        device_credentials.update(updated)
        entries = _masked_credentials_locked()
    log.info('已删除本机凭据（键: %s）', key)
    return {'success': True, 'key': key, 'entries': entries, 'status': credentials_status(CRED_FILE)}


def migrate_credentials_store():
    if not os.path.exists(CRED_FILE):
        raise FileNotFoundError('未找到待迁移的明文凭据文件 data/credentials.json')
    target = migrate_credentials(CRED_FILE)
    loaded = load_credentials(CRED_FILE)
    with _lock:
        device_credentials.clear()
        if isinstance(loaded, dict):
            device_credentials.update(loaded)
        entries = _masked_credentials_locked()
    log.info('已迁移本机凭据至加密存储')
    return {
        'success': True,
        'encrypted_file': os.path.basename(str(target)),
        'message': '已创建并校验加密凭据文件；确认设备登录正常后请手动删除原明文 data/credentials.json。',
        'entries': entries,
        'status': credentials_status(CRED_FILE),
    }


# --- Configuration Snapshots & Diff ---
VENDOR_CONFIG_COMMANDS = {k: v.running_config_cmd for k, v in vendor_lib.VENDORS.items()}
MAX_SNAPSHOTS = 500
_SNAP_ID_RE = re.compile(r'^[a-f0-9]{32}$')


def _snapshot_index_path():
    return os.path.join(SNAPSHOTS_DIR, 'index.json')


def _snapshot_cfg_path(snap_id: str):
    if not isinstance(snap_id, str) or not _SNAP_ID_RE.fullmatch(snap_id):
        raise ValueError('快照 ID 无效')
    return os.path.join(SNAPSHOTS_DIR, f'{snap_id}.cfg')


def _read_snapshots_index_locked():
    data = _load_json(_snapshot_index_path(), [])
    return data if isinstance(data, list) else []


def _write_text_atomic(path, text: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.ensp-snap-', suffix='.tmp', dir=os.path.dirname(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def list_snapshots(path: str | None = None):
    with _lock:
        items = _read_snapshots_index_locked()
    if path:
        items = [item for item in items if item.get('path') == path]
    return items


def get_snapshot(snap_id: str):
    cfg_path = _snapshot_cfg_path(snap_id)
    with _lock:
        items = _read_snapshots_index_locked()
        meta = next((item for item in items if item.get('id') == snap_id), None)
    if meta is None or not os.path.exists(cfg_path):
        raise LookupError('快照不存在')
    with open(cfg_path, 'r', encoding='utf-8', errors='replace') as f:
        content = f.read()
    return {**meta, 'content': content}


def delete_snapshot(snap_id: str):
    cfg_path = _snapshot_cfg_path(snap_id)
    with _lock:
        items = _read_snapshots_index_locked()
        remaining = [item for item in items if item.get('id') != snap_id]
        if len(remaining) == len(items):
            raise LookupError('快照不存在')
        os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
        _save_json(_snapshot_index_path(), remaining)
    if os.path.exists(cfg_path):
        try:
            os.unlink(cfg_path)
        except OSError:
            pass
    return {'success': True, 'id': snap_id}


def capture_snapshot(path: str, *, label: str = '', command: str | None = None, timeout: int = 30, source: str = 'Web'):
    if not isinstance(path, str) or not path.strip():
        return {'success': False, 'error': '设备路径无效'}
    if label is not None and (not isinstance(label, str) or len(label.strip()) > 80):
        return {'success': False, 'path': path, 'error': '快照备注不能超过 80 个字符'}
    clean_label = (label or '').strip()
    with _lock:
        conn = devices.get(path)
        if not isinstance(conn, TelnetConnection):
            return {'success': False, 'path': path, 'error': 'Device not connected'}
        vendor = getattr(conn, 'vendor', 'vrp')
        info = _device_info(path, conn.port, connected=True)
    cmd = (command.strip() if isinstance(command, str) and command.strip()
           else VENDOR_CONFIG_COMMANDS.get(vendor, 'display current-configuration'))
    if not _valid_command(cmd):
        return {'success': False, 'path': path, 'error': '快照命令无效'}
    res = send_command(path, cmd, timeout=_clamp_timeout(timeout, 30), source=source, _stage='snapshot')
    if not res.get('success'):
        _emit_result(lambda ev, d: socketio.emit(ev, d), res, 'device_output', 'device_error')
        _publish_execution(path, f'配置快照: {cmd}', res, source, [cmd])
        return res
    _emit_result(lambda ev, d: socketio.emit(ev, d), res, 'device_output', 'device_error')
    _publish_execution(path, f'配置快照: {cmd}', res, source, [cmd])
    if res.get('command_ok') is False:
        return {
            'success': False,
            'path': path,
            'error': f"抓取配置失败: {res.get('error_line') or '设备返回错误'}",
            'output': res.get('output', ''),
        }
    raw_text = vendor_lib.clean_cli_output(res.get('output') or '')
    snap_id = uuid4().hex
    meta = {
        'id': snap_id,
        'path': path,
        'name': info['name'],
        'vendor': vendor,
        'command': cmd,
        'label': clean_label,
        'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'line_count': len(raw_text.splitlines()),
        'byte_size': len(raw_text.encode('utf-8')),
        'sha256': hashlib.sha256(raw_text.encode('utf-8')).hexdigest()[:16],
    }
    if isinstance(conn, ProConnection):
        meta['pro_platform'] = conn.console.session.client.base_url
    cfg_path = _snapshot_cfg_path(snap_id)
    _write_text_atomic(cfg_path, raw_text)
    evicted = []
    with _lock:
        os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
        items = _read_snapshots_index_locked()
        items.insert(0, meta)
        if len(items) > MAX_SNAPSHOTS:
            evicted = items[MAX_SNAPSHOTS:]
            items = items[:MAX_SNAPSHOTS]
        _save_json(_snapshot_index_path(), items)
    for old in evicted:
        try:
            os.unlink(_snapshot_cfg_path(old['id']))
        except Exception:
            pass
    socketio.emit('snapshot_created', meta)
    return {'success': True, 'snapshot': meta}


def diff_snapshots(left_id: str, right_id: str):
    left = get_snapshot(left_id)
    right = get_snapshot(right_id)
    left_lines = left['content'].splitlines()
    right_lines = right['content'].splitlines()
    matcher = difflib.SequenceMatcher(None, left_lines, right_lines)
    rows = []
    added = removed = unchanged = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            for offset in range(i2 - i1):
                unchanged += 1
                rows.append({
                    'type': 'equal',
                    'left_no': i1 + offset + 1,
                    'left': left_lines[i1 + offset],
                    'right_no': j1 + offset + 1,
                    'right': right_lines[j1 + offset],
                })
        elif tag == 'delete':
            for idx in range(i1, i2):
                removed += 1
                rows.append({'type': 'delete', 'left_no': idx + 1, 'left': left_lines[idx], 'right_no': None, 'right': ''})
        elif tag == 'insert':
            for idx in range(j1, j2):
                added += 1
                rows.append({'type': 'insert', 'left_no': None, 'left': '', 'right_no': idx + 1, 'right': right_lines[idx]})
        elif tag == 'replace':
            span = max(i2 - i1, j2 - j1)
            for offset in range(span):
                l_idx = i1 + offset if i1 + offset < i2 else None
                r_idx = j1 + offset if j1 + offset < j2 else None
                if l_idx is not None:
                    removed += 1
                if r_idx is not None:
                    added += 1
                rows.append({
                    'type': 'replace',
                    'left_no': l_idx + 1 if l_idx is not None else None,
                    'left': left_lines[l_idx] if l_idx is not None else '',
                    'right_no': r_idx + 1 if r_idx is not None else None,
                    'right': right_lines[r_idx] if r_idx is not None else '',
                })
    unified = '\n'.join(difflib.unified_diff(
        left_lines,
        right_lines,
        fromfile=f"{left['name']} ({left['created_at']})",
        tofile=f"{right['name']} ({right['created_at']})",
        lineterm='',
    ))
    left_meta = {k: v for k, v in left.items() if k != 'content'}
    right_meta = {k: v for k, v in right.items() if k != 'content'}
    return {
        'success': True,
        'left': left_meta,
        'right': right_meta,
        'stats': {
            'added': added,
            'removed': removed,
            'unchanged': unchanged,
            'identical': added == 0 and removed == 0,
        },
        'rows': rows,
        'unified': unified,
    }


def batch_execute_devices(paths, mode: str, commands, *, timeout: int = 10, stop_on_error: bool = True,
                          auto_save: bool = False, confirm_dangerous: bool = False, source: str = 'Web'):
    if not isinstance(paths, list) or not paths:
        raise ValueError('请至少选择一台目标设备')
    unique_paths = list(dict.fromkeys(p for p in paths if isinstance(p, str) and p.strip()))
    if not unique_paths:
        raise ValueError('目标设备列表无效')
    if len(unique_paths) > 50:
        raise ValueError('单次批量下发最多支持 50 台设备')
    if mode not in ('commands', 'config'):
        raise ValueError('执行模式必须是 commands 或 config')
    if not isinstance(commands, list) or not commands:
        raise ValueError('commands 必须是非空命令列表')
    if len(commands) > 200:
        raise ValueError(f'命令数超过上限（{len(commands)}/200），请分批执行')
    if not all(_valid_command(cmd) for cmd in commands):
        raise ValueError('命令列表包含无效或跨行命令，未执行任何设备')

    timeout = _clamp_timeout(timeout, 10)
    title = '批量配置下发' if mode == 'config' else '批量命令下发'

    def run_one(path):
        with _lock:
            name = _device_info(path)['name']
            conn = devices.get(path)
            vendor = getattr(conn, 'vendor', 'vrp') if isinstance(conn, TelnetConnection) else None
        if mode == 'config':
            res = send_config(path, commands, timeout=timeout, confirm_dangerous=confirm_dangerous, source=source)
        else:
            res = send_commands(path, commands, timeout=timeout, stop_on_error=stop_on_error,
                                confirm_dangerous=confirm_dangerous, source=source)
        for item in res.get('results', []):
            if 'output' in item:
                socketio.emit('device_output', {'path': path, 'output': item['output']})
        if not res.get('success'):
            _emit_result(socketio.emit, {**res, 'path': path}, 'device_output', 'device_error')
        _publish_execution(path, title, res, source, commands)

        unknown = res.get('code') == 'OUTCOME_UNKNOWN'
        failed = (not res.get('success') or res.get('config_ok') is False
                  or any(item.get('command_ok') is False for item in res.get('results', [])))
        save_res = None
        if auto_save and not unknown and not failed:
            if vendor and vendor_lib.get_vendor(vendor).save_mode is not None:
                save_res = save_device_config(path, timeout=max(timeout, 30), source=source)
                _emit_result(lambda ev, d: socketio.emit(ev, d), save_res, 'device_output', 'device_error')
                _publish_execution(path, '批量后自动保存', save_res, source, [vendor_lib.get_vendor(vendor).save_cmd or 'save'])
                if save_res.get('code') == 'OUTCOME_UNKNOWN':
                    unknown = True
                elif not save_res.get('success') or save_res.get('command_ok') is False:
                    failed = True
            else:
                save_res = {'skipped': True, 'message': '通用设备已跳过自动保存'}
        status = 'unknown' if unknown else 'error' if failed else 'ok'
        entry = {'path': path, 'name': name, 'status': status, **res}
        if save_res is not None:
            entry['save_result'] = save_res
        return entry

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(len(unique_paths), 10)) as executor:
        per_device = list(executor.map(run_one, unique_paths))
    return {
        'success': True,
        'mode': mode,
        'total': len(per_device),
        'succeeded': sum(1 for item in per_device if item['status'] == 'ok'),
        'failed': sum(1 for item in per_device if item['status'] == 'error'),
        'unknown': sum(1 for item in per_device if item['status'] == 'unknown'),
        'results': per_device,
    }


def rename_device(path: str, name: str):
    if not isinstance(path, str) or not path.strip():
        return {'success': False, 'error': 'path 不能为空'}
    if not isinstance(name, str) or not name.strip():
        return {'success': False, 'error': '设备名不能为空'}
    name = name.strip()
    if len(name) > 64:
        return {'success': False, 'error': '设备名过长（最多 64 个字符）'}
    if any(c in name for c in '\r\n\t'):
        return {'success': False, 'error': '设备名不能包含换行或制表符'}
    with _lock:
        updated = dict(device_names)
        updated[_device_storage_key(path)] = name
        try:
            _save_json(NAMES_FILE, updated)
        except OSError:
            return {'success': False, 'code': 'PERSISTENCE_FAILED', 'error': '设备名称保存失败，请检查磁盘权限和空间'}
        device_names.clear()
        device_names.update(updated)
    return {'success': True, 'path': path, 'name': name}


def get_topology():
    with _lock:
        data = topology_data.copy() if topology_data else {}
    if 'graph' not in data and isinstance(data.get('content'), str):
        parsed = _parse_topo_content(data['content'])
        if parsed:
            data['graph'] = parsed['graph']
    return data


def save_topology(data):
    global topology_data
    if not isinstance(data, dict):
        return {'success': False, 'error': '拓扑数据必须是对象'}
    with _lock:
        try:
            _save_json(TOPOLOGY_FILE, data)
        except OSError:
            return {'success': False, 'code': 'PERSISTENCE_FAILED', 'error': '拓扑保存失败，请检查磁盘权限和空间'}
        topology_data = data
    return {'success': True, 'topology': topology_data}


def _decode_topo_bytes(content: bytes) -> str:
    """按 BOM / 试探顺序解码 .topo 字节：UTF-16 → UTF-8 → GBK 兜底。"""
    if content[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return content.decode('utf-16')
    if content[:3] == b'\xef\xbb\xbf':
        return content[3:].decode('utf-8', errors='replace')
    try:
        return content.decode('utf-8')
    except UnicodeDecodeError:
        return content.decode('gbk', errors='replace')


def _topo_interface(dev, index):
    """读取 Router 单主板模型的拓扑接口名。其他模型仅保留文件索引。"""
    if index is None:
        return None
    slots = dev.findall('slot')
    if dev.get('model') == 'Router' and len(slots) == 1 and slots[0].get('isMainBoard') == '1':
        offset = index
        for group in slots[0].findall('interface'):
            try:
                size = int(group.get('count', '0'))
            except ValueError:
                continue
            if size <= 0:
                continue
            if offset < size:
                name = group.get('interfacename')
                if name:
                    return f'{name}0/0/{offset}'
                break
            offset -= size
    return f'接口索引 {index}'


def _parse_topo_content(content: str):
    """解析设备、连线及画布信息，失败时返回 None。

    eNSP 的 XML 声明写 encoding="UNICODE"（非法编码名），需去掉声明行再解析；
    PC / 云等无 com_port 的设备 port 记 0，不参与 Telnet 端口命名映射。
    """
    if not content or '<topo' not in content[:2000]:
        return None
    try:
        cleaned = re.sub(r'^\s*<\?xml[^>]*\?>', '', content)
        root = ET.fromstring(cleaned)
    except Exception:
        return None
    devices, id2dev, positions = [], {}, {}
    for dev in root.iter('dev'):
        try:
            port = int(dev.get('com_port') or 0)
        except (TypeError, ValueError):
            port = 0
        item = {'id': dev.get('id'), 'name': dev.get('name'),
                'model': dev.get('model'), 'port': port}
        devices.append(item)
        if item['id']:
            id2dev[item['id']] = dev
            try:
                x, y = float(dev.get('cx', '')), float(dev.get('cy', ''))
            except ValueError:
                continue
            if math.isfinite(x) and math.isfinite(y):
                positions[item['id']] = [x, y]
    links = []
    edges = []
    for line in root.iter('line'):
        src, dst = line.get('srcDeviceID'), line.get('destDeviceID')
        if src not in id2dev or dst not in id2dev:
            continue
        a, b = id2dev[src].get('name'), id2dev[dst].get('name')
        if not a or not b:
            continue
        links.append([a, b])
        for pair in line.findall('interfacePair') or [None]:
            edge = {'source': src, 'target': dst}
            if pair is not None:
                for key, dev, attr in (('source_port', id2dev[src], 'srcIndex'),
                                       ('target_port', id2dev[dst], 'tarIndex')):
                    raw = pair.get(attr, '')
                    if raw.isascii() and raw.isdecimal() and len(raw) <= 9:
                        edge[key] = _topo_interface(dev, int(raw))
            edges.append(edge)
    return {'devices': devices, 'links': links, 'graph': {'positions': positions, 'links': edges}}


def _topology_console_devices(rows):
    if not isinstance(rows, list):
        return []
    return [
        item for item in rows
        if isinstance(item, dict)
        and type(item.get('port')) is int and 1 <= item['port'] <= 65535
        and item.get('transport') in (None, 'telnet')
        and item.get('host') in (None, '', '127.0.0.1', 'localhost')
    ]


def _apply_topo_names(topo_devices):
    """按拓扑 com_port 自动命名设备（127.0.0.1:port -> name），返回 {path: name}。"""
    named = {}
    with _lock:
        updated = dict(device_names)
        for d in _topology_console_devices(topo_devices):
            if isinstance(d.get('name'), str) and d['name'].strip():
                path = f"127.0.0.1:{d['port']}"
                if updated.get(path) != d['name']:
                    updated[path] = d['name']
                    named[path] = d['name']
        if named:
            _save_json(NAMES_FILE, updated)
            device_names.clear()
            device_names.update(updated)
    return named


def _payload(result):
    """去掉 success/error 控制字段，作为客户端事件负载。"""
    return {k: v for k, v in result.items() if k not in ('success', 'error')}


def _emit_result(sender, result, ok_event, err_event):
    """统一 emit：成功发 ok_event，失败发 err_event。sender 决定广播还是当前客户端。

    错误负载带上 path（若有）：前端靠它解除对应终端的输入锁，
    没有的话命令失败后该终端会一直卡在 loading 状态。
    """
    if result.get('success'):
        sender(ok_event, _payload(result))
    else:
        payload = {'error': result.get('error')}
        for key in ('path', 'code', 'output', 'request_id', 'host_key', 'matched', 'connection_retained', 'end_reason', 'stopped_at'):
            if result.get(key) is not None:
                payload[key] = result[key]
        sender(err_event, payload)
    return result


def _publish_execution(path, title, result, source, requested=()):
    if not isinstance(path, str):
        return
    unknown = result.get('code') == 'OUTCOME_UNKNOWN'
    results = result.get('results', [])
    failed = (not result.get('success') or result.get('command_ok') is False
              or result.get('config_ok') is False or any(
                  item.get('command_ok') is False for item in results))
    status = 'unknown' if unknown else 'error' if failed else 'ok'
    steps = []
    if 'results' in result:
        completed = {item['index']: item for item in results if 'index' in item}
        for item in results:
            if item.get('index', -1) == -1:
                steps.append({'command': item['command'], 'status': 'ok' if item.get('command_ok') else 'error'})
        first_unconfirmed = next((i for i in range(len(requested)) if i not in completed), None)
        if result.get('stage') in ('enter', 'snapshot', 'exit'):
            first_unconfirmed = None
        for i, command in enumerate(requested):
            item = completed.get(i)
            step_status = (('ok' if item.get('command_ok') else 'error') if item
                           else 'unknown' if unknown and i == first_unconfirmed else 'skipped')
            steps.append({'command': command[:160], 'status': step_status})
    elif requested:
        steps.append({'command': requested[0][:160], 'status': status})
    message = (result.get('error_line') or result.get('error') or result.get('warning')
               or next((item.get('error_line') for item in results if item.get('error_line')), None))
    with _lock:
        run = {'id': uuid4().hex, 'path': path, 'name': _device_info(path)['name'],
               'title': title[:160], 'source': source, 'time': time.strftime('%H:%M:%S'),
               'status': status, 'message': (message or '')[:300], 'steps': steps}
        execution_history.appendleft(run)
    socketio.emit('execution_result', run)


def _api_source():
    return 'MCP' if request.headers.get('X-ENSP-Source') == 'MCP' else 'API'


def _emit_batch(path, title, result, commands):
    for item in result.get('results', []):
        if 'output' in item:
            socketio.emit('device_output', {'path': path, 'output': item['output']})
    if not result.get('success'):
        _emit_result(socketio.emit, {**result, 'path': path}, 'device_output', 'device_error')
    requested = (commands if isinstance(commands, list) and len(commands) <= 200
                 and all(_valid_command(cmd) for cmd in commands) else ())
    _publish_execution(path, title, result, _api_source(), requested)


def _call_compat(fn, *args, **kwargs):
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


# --- V2 Hardware, Safety, Simulator Import, & Live Topology Simulation Services ---
def list_serial_ports():
    """Enumerate local COM / USB-Serial ports for real hardware console connections."""
    try:
        from serial.tools import list_ports
    except Exception:
        return {'success': True, 'ports': [], 'note': 'pyserial 未安装'}
    items = []
    for port in sorted(list_ports.comports(), key=lambda p: p.device or ''):
        items.append({
            'device': port.device,
            'bluetooth': is_bluetooth_port(port),
            'description': port.description or port.device,
            'hwid': port.hwid or '',
            'manufacturer': port.manufacturer or '',
            'vid': port.vid,
            'pid': port.pid,
        })
    return {'success': True, 'ports': items}


def trust_ssh_host_key(host: str, port: int, key_type: str, public_key_b64: str):
    """Persist a user-confirmed SSH host key into managed data/known_hosts (TOFU)."""
    import paramiko
    if not isinstance(host, str) or not re.fullmatch(r'[\w.:-]{1,253}', host.strip().strip('[]')):
        raise ValueError('主机地址无效')
    clean_host = host.strip().strip('[]').lower()
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('端口号无效')
    if not isinstance(key_type, str) or not re.fullmatch(r'[A-Za-z0-9@._-]{3,80}', key_type.strip()):
        raise ValueError('SSH 密钥类型无效')
    if not isinstance(public_key_b64, str) or not re.fullmatch(r'[A-Za-z0-9+/=]{16,8192}', public_key_b64.strip()):
        raise ValueError('SSH 公钥内容无效')

    entry_host = clean_host if port == 22 else f'[{clean_host}]:{port}'
    line = f'{entry_host} {key_type.strip()} {public_key_b64.strip()}'
    parsed = paramiko.hostkeys.HostKeyEntry.from_line(line)
    if parsed is None or parsed.key is None:
        raise ValueError('无法解析该 SSH 公钥，请核对后重试')

    fingerprint = base64.b64encode(hashlib.sha256(parsed.key.asbytes()).digest()).decode('ascii').rstrip('=')
    with _lock:
        hk = paramiko.HostKeys()
        if os.path.exists(KNOWN_HOSTS_FILE):
            try:
                hk.load(KNOWN_HOSTS_FILE)
            except Exception:
                log.warning('读取已有 known_hosts 失败，将重建文件', exc_info=True)
        hk.add(entry_host, parsed.key.get_name(), parsed.key)
        os.makedirs(os.path.dirname(KNOWN_HOSTS_FILE), exist_ok=True)
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix='.ensp-kh-', suffix='.tmp', dir=os.path.dirname(KNOWN_HOSTS_FILE))
            os.close(fd)
            hk.save(tmp)
            os.replace(tmp, KNOWN_HOSTS_FILE)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
    log.info('已信任 SSH 主机密钥 %s (%s SHA256:%s)', entry_host, parsed.key.get_name(), fingerprint)
    return {'success': True, 'host_entry': entry_host, 'key_type': parsed.key.get_name(), 'fingerprint': fingerprint}


def get_safety_policy():
    with _lock:
        return {'success': True, 'policy': safety_lib.normalize_policy(safety_policy)}


def update_safety_policy(data: dict):
    global safety_policy
    with _lock:
        # PUT accepts partial policy updates so changing one setting never resets another.
        updated = safety_lib.validate_policy_update({**safety_policy, **data})
        _save_json(SAFETY_POLICY_FILE, updated)
        safety_policy = updated
    socketio.emit('safety_updated', updated)
    return {'success': True, 'policy': updated}


def update_device_safety(path: str, data: dict):
    if not isinstance(path, str) or not path.strip():
        raise ValueError('设备路径无效')
    if not isinstance(data, dict):
        raise ValueError('参数无效')
    with _lock:
        storage_key = _device_storage_key(path)
        existing_meta = dict(device_meta.get(storage_key) or {})
        spec = registered_devices.get(path)
        env = data.get('env', existing_meta.get('env') or (spec.get('env') if spec else 'simulator'))
        if env not in safety_lib.VALID_ENVS:
            raise ValueError('设备环境分级无效（simulator / lab_hw / prod_hw / full_auto）')
        read_only = bool(data.get('read_only', existing_meta.get('read_only', spec.get('read_only', False) if spec else False)))
        new_meta = {**device_meta, storage_key: {'env': env, 'read_only': read_only}}
        _save_json(DEVICE_META_FILE, new_meta)
        device_meta.clear()
        device_meta.update(new_meta)
        if spec is not None:
            updated_spec = {**spec, 'env': env, 'read_only': read_only}
            updated_inv = {**registered_devices, path: updated_spec}
            _save_json(INVENTORY_FILE, updated_inv)
            registered_devices[path] = updated_spec
        info = _device_info(path, connected=isinstance(devices.get(path), TelnetConnection))
    socketio.emit('inventory_updated', info)
    return {'success': True, **info}


def import_simulator_lab(data: dict):
    if not isinstance(data, dict):
        raise ValueError('导入参数无效')
    sim_type = str(data.get('simulator') or '').strip().lower()
    base_url = data.get('base_url') or ''
    username = str(data.get('username') or '')
    password = str(data.get('password') or '')
    verify_tls = bool(data.get('verify_tls', True))
    if sim_type == 'gns3':
        imported = sim_lib.fetch_gns3_lab(base_url, project_id=data.get('project_id') or None,
                                          username=username, password=password, verify_tls=verify_tls)
    elif sim_type in ('eveng', 'eve-ng', 'pnetlab'):
        imported = sim_lib.fetch_eveng_lab(base_url, lab_path=data.get('lab_path') or '',
                                           username=username or 'admin', password=password or 'eve',
                                           verify_tls=verify_tls)
    else:
        raise ValueError('模拟器类型必须是 gns3 或 eveng')

    registered_count = 0
    skipped_count = 0
    path_by_host_port = {}
    for dev_spec in imported.get('devices', []):
        try:
            item = register_device(dev_spec)
            registered_count += 1
            path_by_host_port[(dev_spec['host'], dev_spec['port'])] = item['path']
            socketio.emit('inventory_registered', item)
        except ValueError:
            skipped_count += 1
            with _lock:
                for p, existing in registered_devices.items():
                    if (existing.get('transport') == 'telnet'
                            and str(existing.get('host', '')).casefold() == str(dev_spec['host']).casefold()
                            and existing.get('port') == dev_spec['port']):
                        path_by_host_port[(dev_spec['host'], dev_spec['port'])] = p
                        break

    topo = imported['topology']
    for node in topo.get('devices', []):
        key = (node.get('host'), node.get('port'))
        if key in path_by_host_port:
            node['path'] = path_by_host_port[key]
    save_res = save_topology(topo)
    if save_res.get('success'):
        socketio.emit('topology_updated', get_topology())
    return {
        'success': True,
        'simulator': imported['simulator'],
        'project_name': imported['project_name'],
        'registered': registered_count,
        'skipped': skipped_count,
        'topology': get_topology(),
    }


def collect_device_facts(path: str, *, timeout: int = 10, include_neighbors: bool = True, include_ospf: bool = True):
    """Inspect a single connected device (interfaces, LLDP/CDP neighbors, OSPF peers) across all 4 vendors."""
    with _lock:
        conn = devices.get(path)
        if not isinstance(conn, TelnetConnection):
            return {'success': False, 'path': path, 'error': 'Device not connected'}
        vendor = getattr(conn, 'vendor', 'vrp')
        info = _device_info(path, conn.port, connected=True)
    profile = vendor_lib.get_vendor(vendor)

    interfaces = []
    if profile.if_brief_cmd:
        res_ip = send_command(path, profile.if_brief_cmd, timeout=timeout, source='Inspect')
        if res_ip.get('success'):
            interfaces = network_ops.parse_interface_brief(vendor, res_ip.get('output', ''))

    neighbors = []
    if include_neighbors:
        if profile.lldp_cmd:
            res_lldp = send_command(path, profile.lldp_cmd, timeout=timeout, source='Inspect')
            if res_lldp.get('success') and res_lldp.get('command_ok', True):
                neighbors = network_ops.parse_neighbors(vendor, res_lldp.get('output', ''))
        if not neighbors and profile.lldp_fallback_cmd:
            res_fb = send_command(path, profile.lldp_fallback_cmd, timeout=timeout, source='Inspect')
            if res_fb.get('success') and res_fb.get('command_ok', True):
                neighbors = network_ops.parse_neighbors(vendor, res_fb.get('output', ''))

    ospf_peers = []
    if include_ospf and profile.ospf_cmd:
        res_ospf = send_command(path, profile.ospf_cmd, timeout=timeout, source='Inspect')
        if res_ospf.get('success') and res_ospf.get('command_ok', True):
            ospf_peers = network_ops.parse_ospf_peers(vendor, res_ospf.get('output', ''))

    return {
        'success': True,
        'path': path,
        'name': info['name'],
        'vendor': vendor,
        'port': info.get('port') or 0,
        'env': info.get('env', 'simulator'),
        'read_only': info.get('read_only', False),
        'interfaces': interfaces,
        'neighbors': neighbors,
        'ospf_peers': ospf_peers,
        'collected_at': time.strftime('%H:%M:%S'),
    }


def collect_network_telemetry(*, paths=None, timeout: int = 10):
    with _lock:
        connected = [p for p, c in devices.items() if isinstance(c, TelnetConnection)]
    target_paths = [p for p in paths if p in connected] if isinstance(paths, list) and paths else connected
    if not target_paths:
        return {'success': False, 'error': '当前没有已连接的设备，无法采集运行态数据', 'devices': {}}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(len(target_paths), 8)) as executor:
        facts_list = list(executor.map(
            lambda p: collect_device_facts(p, timeout=timeout, include_neighbors=True, include_ospf=True),
            target_paths,
        ))
    by_path = {f['path']: f for f in facts_list if f.get('success')}
    with _lock:
        latest_telemetry.update(by_path)
        snapshot = dict(latest_telemetry)
    payload = {'success': True, 'devices': snapshot, 'updated_at': time.strftime('%H:%M:%S')}
    socketio.emit('telemetry_updated', payload)
    return payload


def discover_network_topology(*, timeout: int = 10):
    telemetry_res = collect_network_telemetry(timeout=timeout)
    if not telemetry_res.get('success'):
        return telemetry_res
    facts_by_path = telemetry_res['devices']
    merged = network_ops.build_discovered_topology(facts_by_path, get_topology())
    save_res = save_topology(merged)
    if not save_res.get('success'):
        return save_res
    topo = get_topology()
    socketio.emit('topology_updated', topo)
    return {
        'success': True,
        'discovered_devices': len(topo.get('devices') or []),
        'discovered_links': len((topo.get('graph') or {}).get('links') or []),
        'topology': topo,
        'telemetry': telemetry_res,
    }


def _resolve_target_ip(target_ip: str | None, target_path: str | None) -> str:
    if isinstance(target_ip, str) and target_ip.strip():
        try:
            ipaddress.ip_address(target_ip.strip())
            return target_ip.strip()
        except ValueError:
            raise ValueError('目标 IP 地址格式无效')
    if isinstance(target_path, str) and target_path.strip():
        with _lock:
            fact = latest_telemetry.get(target_path)
        if fact:
            for iface in fact.get('interfaces', []):
                ip_raw = (iface.get('ip') or '').split('/')[0]
                if ip_raw and iface.get('up'):
                    return ip_raw
            for iface in fact.get('interfaces', []):
                ip_raw = (iface.get('ip') or '').split('/')[0]
                if ip_raw:
                    return ip_raw
        # Fallback: inspect target device live once
        live = collect_device_facts(target_path, timeout=8, include_neighbors=False, include_ospf=False)
        if live.get('success'):
            with _lock:
                latest_telemetry[target_path] = live
            for iface in live.get('interfaces', []):
                ip_raw = (iface.get('ip') or '').split('/')[0]
                if ip_raw:
                    return ip_raw
        # Fallback: search topology link IP metadata
        topo = get_topology()
        node = next((d for d in topo.get('devices', []) if d.get('path') == target_path or (d.get('port') and f"127.0.0.1:{d['port']}" == target_path)), None)
        if node:
            for edge in (topo.get('graph') or {}).get('links', []):
                if edge.get('source') == node.get('id') and edge.get('source_ip'):
                    return edge['source_ip'].split('/')[0]
                if edge.get('target') == node.get('id') and edge.get('target_ip'):
                    return edge['target_ip'].split('/')[0]
        raise ValueError('未能解析目标设备的接口 IP，请先刷新运行态或直接输入目标 IP')
    raise ValueError('请提供目标 IP 或目标设备')


def _ip_to_topology_node_map():
    """Map interface IPs -> {node_id, path, name, interface} using telemetry and topology graph."""
    topo = get_topology()
    by_path = {}
    by_name = {}
    for dev in topo.get('devices', []):
        if not isinstance(dev, dict):
            continue
        nid = str(dev.get('id') or '')
        if not nid:
            continue
        p = dev.get('path') or (f"127.0.0.1:{dev['port']}" if dev.get('port') else '')
        if p:
            by_path[p] = dev
        if dev.get('name'):
            by_name[dev['name']] = dev

    ip_map = {}
    with _lock:
        telem_copy = dict(latest_telemetry)
    for p, fact in telem_copy.items():
        node = by_path.get(p) or by_name.get(fact.get('name'))
        nid = str(node.get('id')) if node else None
        for iface in fact.get('interfaces', []):
            ip_only = (iface.get('ip') or '').split('/')[0]
            if ip_only:
                ip_map[ip_only] = {
                    'node_id': nid,
                    'path': p,
                    'name': fact.get('name', p),
                    'interface': iface.get('interface', ''),
                }
    for edge in (topo.get('graph') or {}).get('links', []):
        for end_key, ip_key, port_key in (('source', 'source_ip', 'source_port'), ('target', 'target_ip', 'target_port')):
            ip_only = (edge.get(ip_key) or '').split('/')[0]
            if ip_only and ip_only not in ip_map:
                nid = str(edge.get(end_key) or '')
                dev = next((d for d in topo.get('devices', []) if str(d.get('id')) == nid), {})
                ip_map[ip_only] = {
                    'node_id': nid or None,
                    'path': dev.get('path') or (f"127.0.0.1:{dev['port']}" if dev.get('port') else ''),
                    'name': dev.get('name', nid),
                    'interface': edge.get(port_key, ''),
                }
    return ip_map, by_path


def trace_topology_path(source_path: str, target_ip: str | None = None, target_path: str | None = None, *, timeout: int = 25):
    with _lock:
        conn = devices.get(source_path)
        if not isinstance(conn, TelnetConnection):
            return {'success': False, 'path': source_path, 'error': '起点设备未连接'}
        vendor = getattr(conn, 'vendor', 'vrp')
    resolved_ip = _resolve_target_ip(target_ip, target_path)
    cmd = vendor_lib.tracert_command(vendor, resolved_ip)
    res = send_command(source_path, cmd, timeout=_clamp_timeout(timeout, 25), source='TopoTrace')
    if not res.get('success'):
        return res
    hops = network_ops.parse_tracert_hops(res.get('output', ''))
    ip_map, by_path = _ip_to_topology_node_map()
    src_node = by_path.get(source_path)
    node_ids = [str(src_node['id'])] if src_node and src_node.get('id') else []
    for hop in hops:
        match = ip_map.get(hop['ip']) if hop['ip'] else None
        if match:
            hop['node_id'] = match['node_id']
            hop['device_name'] = match['name']
            hop['interface'] = match['interface']
            if match['node_id'] and (not node_ids or node_ids[-1] != match['node_id']):
                node_ids.append(match['node_id'])
    return {
        'success': True,
        'source_path': source_path,
        'target_ip': resolved_ip,
        'command': cmd,
        'hops': hops,
        'node_ids': node_ids,
        'raw': vendor_lib.clean_cli_output(res.get('output', '')),
    }


def ping_topology_target(source_path: str, target_ip: str | None = None, target_path: str | None = None,
                         *, count: int = 4, timeout: int = 20):
    with _lock:
        conn = devices.get(source_path)
        if not isinstance(conn, TelnetConnection):
            return {'success': False, 'path': source_path, 'error': '起点设备未连接'}
        vendor = getattr(conn, 'vendor', 'vrp')
    resolved_ip = _resolve_target_ip(target_ip, target_path)
    safe_count = max(1, min(10, int(count or 4)))
    cmd = vendor_lib.ping_command(vendor, resolved_ip, safe_count)
    res = send_command(source_path, cmd, timeout=_clamp_timeout(timeout, 20), source='TopoPing')
    if not res.get('success'):
        return res
    parsed = network_ops.parse_ping_output(vendor, res.get('output', ''))
    return {'success': True, 'source_path': source_path, 'target_ip': resolved_ip, 'command': cmd, **parsed}


def set_topology_link_state(path: str, interface: str, admin_up: bool = False,
                            *, confirm_dangerous: bool = False, timeout: int = 15, source: str = 'Web'):
    if not isinstance(interface, str) or not re.fullmatch(r'[A-Za-z][\w/.-]{1,64}', interface.strip()):
        return {'success': False, 'path': path, 'error': '接口名称无效'}
    with _lock:
        conn = devices.get(path)
        if not isinstance(conn, TelnetConnection):
            return {'success': False, 'path': path, 'error': '设备未连接'}
        vendor = getattr(conn, 'vendor', 'vrp')
    cmds = vendor_lib.interface_state_commands(vendor, interface.strip(), admin_up)
    res = send_config(path, cmds, timeout=_clamp_timeout(timeout, 15),
                      confirm_dangerous=confirm_dangerous, source=source)
    _emit_batch(path, f"链路演练 ({'恢复' if admin_up else '关闭'} {interface.strip()})", res, cmds)
    return {**res, 'interface': interface.strip(), 'admin_up': bool(admin_up), 'commands': cmds}


@app.route('/')
def index():
    config = {'mcpServers': {'ensp': {'command': sys.executable,
              'args': [str(Path(__file__).with_name('mcp_server.py').resolve())],
              'env': {'ENSP_SERVER_URL': request.host_url.rstrip('/')}}}}
    return render_template('index.html', mcp_config=config)


@app.route('/api/health')
def api_health():
    """存活探测：脚本 / MCP 客户端用它确认主服务器已启动。"""
    with _lock:
        n = sum(1 for v in devices.values() if isinstance(v, TelnetConnection))
    return jsonify(success=True, status='ok', connected_devices=n, workbench_id=WORKBENCH_ID)


@app.errorhandler(Exception)
def on_unhandled_error(e):
    if isinstance(e, (ensp_pro.ProError, ValueError, OSError)) and (request.path.startswith('/api/pro/') or request.args.get('source') == 'pro'):
        return jsonify(success=False, error=str(e)), 400 if isinstance(e, ValueError) else 502
    if getattr(e, 'code', None) == 413:
        if request.path == '/api/pro/sandbox/import':
            return jsonify(success=False, error='沙箱 ZIP 超过 10 MiB'), 413
        return jsonify({'success': False, 'error': '请求体超过 2 MB 上限'}), 413
    if isinstance(e, HTTPException):
        return e  # 404/405 等走 Flask 默认行为
    log.exception('未处理异常: %s %s', request.method, request.path)
    return jsonify({'success': False, 'error': '服务器内部错误，请查看服务日志'}), 500


# Domain REST API routes are mounted via Blueprints in routes/ (registered below).


def set_global_read_only(enabled: bool):
    global safety_policy
    with _lock:
        updated = safety_lib.normalize_policy({**safety_policy, 'global_read_only': bool(enabled)})
        _save_json(SAFETY_POLICY_FILE, updated)
        safety_policy = updated
    socketio.emit('safety_updated', updated)
    return {'success': True, 'policy': updated}


def batch_import_csv_devices(data: dict):
    csv_text = data.get('csv_text', '')
    default_env = data.get('default_env', 'prod_hw')
    default_ro = bool(data.get('default_read_only', True))
    preview_only = bool(data.get('preview_only', False))
    parsed = onboarding.parse_inventory_csv(csv_text, default_env=default_env, default_read_only=default_ro)
    if preview_only:
        return {'success': True, 'preview': True, 'specs': parsed['specs'], 'errors': parsed['errors']}
    added = []
    skipped = []
    errors = list(parsed['errors'])
    for spec in parsed['specs']:
        try:
            item = register_device(spec)
            added.append(item)
            socketio.emit('inventory_registered', item)
        except ValueError as exc:
            if '已在设备清单' in str(exc):
                skipped.append({'name': spec['name'], 'reason': str(exc)})
            else:
                errors.append({'name': spec['name'], 'error': str(exc)})
    return {
        'success': True,
        'added': len(added),
        'skipped': len(skipped),
        'errors': errors,
        'devices': added,
    }


def scan_management_subnet(data: dict):
    cidr = data.get('cidr', '')
    transport = str(data.get('transport') or 'ssh').lower()
    if transport not in ('ssh', 'telnet'):
        raise ValueError('网段扫描仅支持 ssh 或 telnet 协议')
    default_port = 22 if transport == 'ssh' else 23
    try:
        port = int(data.get('port') or default_port)
    except (TypeError, ValueError):
        raise ValueError('端口必须是整数')
    vendor = str(data.get('vendor') or 'vrp').lower()
    if vendor not in vendor_lib.VALID_VENDORS:
        vendor = 'vrp'
    env = str(data.get('env') or 'prod_hw').lower()
    if env not in safety_lib.VALID_ENVS:
        env = 'prod_hw'
    read_only = bool(data.get('read_only', True))
    username = str(data.get('username') or 'admin').strip()
    legacy_ssh = bool(data.get('legacy_ssh', False))
    bastion = data.get('bastion') if isinstance(data.get('bastion'), dict) and data['bastion'].get('host') else None
    auto_register = bool(data.get('auto_register', False))

    found = onboarding.scan_subnet_ports(cidr, port=port)
    registered = []
    skipped = 0
    if auto_register:
        for entry in found:
            spec = {
                'name': f"Node-{entry['host'].replace('.', '-')}",
                'transport': transport,
                'vendor': vendor,
                'host': entry['host'],
                'port': entry['port'],
                'env': env,
                'read_only': read_only,
            }
            if transport == 'ssh':
                spec['username'] = username or 'admin'
                spec['legacy_ssh'] = legacy_ssh
                if bastion:
                    spec['bastion'] = bastion
            try:
                item = register_device(spec)
                registered.append(item)
                socketio.emit('inventory_registered', item)
            except ValueError:
                skipped += 1
    return {
        'success': True,
        'cidr': cidr,
        'port': port,
        'found': found,
        'registered': len(registered),
        'skipped': skipped,
        'devices': registered,
    }


def probe_serial_devices(data: dict):
    baud_rates = data.get('baud_rates') or [9600, 115200]
    if not isinstance(baud_rates, list) or not baud_rates:
        baud_rates = [9600, 115200]
    auto_register = bool(data.get('auto_register', False))
    env = str(data.get('env') or 'lab_hw').lower()
    if env not in safety_lib.VALID_ENVS:
        env = 'lab_hw'
    read_only = bool(data.get('read_only', True))
    with _lock:
        busy_serials = [
            spec.get('serial_port') for p, spec in registered_devices.items()
            if p in devices and spec.get('transport') == 'serial' and spec.get('serial_port')
        ]
    probed = onboarding.probe_serial_consoles(tuple(int(b) for b in baud_rates[:4]), exclude_ports=busy_serials)
    registered = []
    if auto_register:
        for item in probed:
            if not item.get('responsive'):
                continue
            spec = {
                'name': item.get('hostname') or f"Console-{item['serial_port']}",
                'transport': 'serial',
                'vendor': item.get('vendor') if item.get('vendor') in vendor_lib.VALID_VENDORS else 'generic',
                'serial_port': item['serial_port'],
                'baud_rate': int(item.get('baud_rate') or 9600),
                'env': env,
                'read_only': read_only,
            }
            try:
                reg = register_device(spec)
                registered.append(reg)
                socketio.emit('inventory_registered', reg)
            except ValueError:
                pass
    return {'success': True, 'probed': probed, 'registered': len(registered), 'devices': registered}


def build_datacenter_atlas(*, paths=None, timeout: int = 12, scopes=None, silent: bool = True):
    """Concurrently collect L2/L3/Routing/HA/Security facts across connected devices and persist Network Atlas."""
    active_scopes = atlas_lib.normalize_scopes(scopes)
    with _lock:
        connected = [p for p, c in devices.items() if isinstance(c, TelnetConnection)]
    target_paths = [p for p in paths if p in connected] if isinstance(paths, list) and paths else connected
    if not target_paths:
        return {'success': False, 'error': '当前没有已连接的设备，无法执行机房全景测绘'}

    def inspect_one(path):
        with _lock:
            conn = devices.get(path)
            info = _device_info(path, getattr(conn, 'port', None), connected=True)
            vendor = getattr(conn, 'vendor', info.get('vendor', 'vrp'))
        socketio.emit('ai_activity', {
            'path': path, 'active': True, 'source': 'Atlas', 'title': '机房全景测绘',
        })
        try:
            return atlas_lib.collect_device_atlas(
                path, vendor, info['name'], info.get('env', 'simulator'),
                lambda p, cmd, timeout=10: send_command(p, cmd, timeout=timeout, source='Atlas', silent=silent),
                timeout=timeout,
                port=info.get('port') or 0,
                scopes=active_scopes,
            )
        finally:
            socketio.emit('ai_activity', {'path': path, 'active': False})

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(len(target_paths), 8)) as executor:
        device_atlases = list(executor.map(inspect_one, target_paths))

    merged_atlas = atlas_lib.assemble_network_atlas(device_atlases, get_topology())
    atlas_lib.save_atlas_file(ATLAS_DIR, merged_atlas)
    save_topology(merged_atlas['topology'])
    with _lock:
        for d in device_atlases:
            latest_telemetry[d['path']] = {
                'path': d['path'], 'name': d['name'], 'vendor': d['vendor'],
                'interfaces': d['interfaces'], 'neighbors': d['neighbors'],
                'ospf_peers': d['ospf_peers'], 'collected_at': d['collected_at'],
            }
        telem_snap = dict(latest_telemetry)
    socketio.emit('topology_updated', get_topology())
    socketio.emit('telemetry_updated', {'success': True, 'devices': telem_snap, 'updated_at': time.strftime('%H:%M:%S')})
    socketio.emit('atlas_updated', merged_atlas)
    return {'success': True, 'atlas': merged_atlas}


def query_device_config_section(path: str, query: str, *, max_lines: int = 160, refresh: bool = False):
    if not isinstance(path, str) or not path.strip():
        raise ValueError('设备路径无效')
    max_lines = max(20, min(500, int(max_lines or 160)))
    config_text = None
    source_used = 'snapshot'
    if not refresh:
        snaps = list_snapshots(path=path)
        if path.startswith('pro:'):
            platform = pro_config.get_pro()['base_url']
            snaps = [snap for snap in snaps if snap.get('pro_platform') == platform]
        if snaps:
            try:
                latest_snap = get_snapshot(snaps[0]['id'])
                config_text = latest_snap.get('content', '')
                source_used = f"snapshot:{snaps[0]['id'][:8]}"
            except Exception:
                config_text = None
    if config_text is None:
        cap = capture_snapshot(path, label='AI 测绘按需切片缓存', timeout=25, source='Atlas')
        if not cap.get('success'):
            raise ValueError(cap.get('error') or '无法获取设备运行配置，请确认设备已连接')
        latest_snap = get_snapshot(cap['snapshot']['id'])
        config_text = latest_snap.get('content', '')
        source_used = f"live_snapshot:{cap['snapshot']['id'][:8]}"
    sliced = atlas_lib.slice_config_sections(config_text, query, max_lines=max_lines)
    with _lock:
        name = _device_info(path)['name']
    return {'success': True, 'path': path, 'device_name': name, 'source': source_used, **sliced}


def _has_pro_tasks(plan):
    return any(task['path'].startswith('pro:') for stage in plan['stages'] for task in stage['tasks'])


def _assert_plan_platform(plan):
    if not _has_pro_tasks(plan):
        return
    with pro.lock:
        if not plan.get('pro_platform') or plan['pro_platform'] != pro_config.get_pro()['base_url']:
            raise ValueError('Pro 平台已更换，请重新核对目标并另建工单')


def connect_all_devices(max_workers=10, retry_wait=3.0, *, ports=None):
    """并行连接所有已扫描但未连接的设备，返回 [{'port': ..., **result}]。

    connect_device 内部对共享状态的访问已加锁，可安全并发；
    事件通知由调用方在 join 后统一发出，避免跨线程 emit。
    失败的设备（常见于 eNSP 设备仍在启动中）等 retry_wait 秒后自动重试一轮。
    """
    with _lock:
        if ports is None:
            targets = {d['path']: d['port'] for d in scanned_devices_ref
                       if d.get('source') != 'pro' and d['path'] not in devices}
        else:
            targets = {f'127.0.0.1:{port}': port for port in ports if f'127.0.0.1:{port}' not in devices}
    if not targets:
        return []
    from concurrent.futures import ThreadPoolExecutor

    def connect_target(path):
        if ports is not None:
            return connect_device(targets[path])
        return _connect_requested({'path': path})

    def run_round(paths):
        with ThreadPoolExecutor(max_workers=min(len(paths), max_workers)) as executor:
            return dict(zip(paths, executor.map(connect_target, paths)))

    results = run_round(targets)
    failed = [path for path, result in results.items() if not result.get('success')]
    if failed and retry_wait is not None:
        time.sleep(retry_wait)
        results.update(run_round(failed))
    return [{'port': port, 'path': path, **results[path]} for path, port in targets.items()]


def connect_source(source):
    if source == 'classic':
        return connect_all_devices()
    with pro.lock:
        with _lock:
            paths = [d['path'] for d in scanned_devices_ref if d.get('source') == 'pro'
                     and d['ready'] and d['path'] not in devices]
        return [{'port': None, **_connect_requested({'path': path})} for path in paths]


def source_connections(source):
    with _lock:
        return [path for path in devices if path.startswith('pro:') == (source == 'pro')]


from routes import register_blueprints
register_blueprints(app, sys.modules[__name__])


@socketio.on('scan')
def on_scan(data):
    try:
        start = int(data.get('start', 2000))
        end = int(data.get('end', 2050))
    except (TypeError, ValueError):
        emit('device_error', {'error': 'start/end 必须是端口号（整数）'})
        return
    host = data.get('host', '127.0.0.1') or '127.0.0.1'
    vendor = data.get('vendor', 'vrp') or 'vrp'
    start, end = max(1, min(start, end)), min(65535, max(start, end))
    if end - start + 1 > 1000:
        emit('device_error', {'error': '端口范围不能超过1000'})
        return

    def on_progress(done, total_ports):
        socketio.emit('scan_progress', {'done': done, 'total': total_ports})

    try:
        result = _call_compat(scan_devices, start, end, progress_callback=on_progress, host=host, vendor=vendor)
    except (ValueError, RuntimeError) as e:
        emit('device_error', {'error': str(e)})
        return
    socketio.emit('scan_result', result)


@socketio.on('get_connected_devices')
def on_get_connected_devices():
    connected = get_connected_devices()
    emit('connected_devices_list', connected)


@socketio.on('get_terminal_history')
def on_get_terminal_history(data):
    """回放服务端终端缓冲：页面刷新后恢复历史输出（仅输出，不含输入回显行）。"""
    path = data.get('path')
    with _lock:
        entries = [dict(e) for e in terminal_buffers.get(path, [])]
    emit('terminal_history', {'path': path, 'entries': entries})


@socketio.on('connect_device')
def on_connect(data):
    result = _connect_requested(data)
    _emit_result(lambda ev, d: socketio.emit(ev, d), result, 'device_connected', 'device_error')


@socketio.on('send_command')
def on_send(data):
    path = data.get('path')
    cmd = data.get('command')
    if not isinstance(cmd, str) or not cmd.strip():
        emit('device_error', {'error': '命令不能为空', 'path': path,
                              'request_id': data.get('request_id')})
        return
    timeout = _clamp_timeout(data.get('timeout'), 10)
    confirm_dangerous = bool(data.get('confirm_dangerous', False))
    result = _call_compat(send_command, path, cmd, timeout=timeout,
                          confirm_dangerous=confirm_dangerous, source='Web')
    request_id = data.get('request_id')
    if isinstance(request_id, str) and len(request_id) <= 128:
        result['request_id'] = request_id
    _emit_result(lambda ev, d: socketio.emit(ev, d), result, 'device_output', 'device_error')
    _publish_execution(path, cmd, result, 'Web', [cmd])


def resume_serial(path, pause_id):
    # This only releases the local automation gate. No command, response or
    # remaining batch is sent to the device. Old tabs cannot unlock a later pause.
    with _lock:
        conn = devices.get(path) if isinstance(path, str) else None
    if not getattr(conn, 'serial_pause', None):
        return {'success': False, 'error': '此串口当前没有待处理的会话。'}
    with conn._operation_lock:
        conn.pause_pump()
        try:
            return _resume_paused(path, conn, pause_id)
        finally:
            conn.resume_pump()


def _resume_paused(path, conn, pause_id):
    with conn._io_lock:
        with _lock:
            pause = conn.serial_pause
            if devices.get(path) is not conn or not pause or pause['id'] != pause_id:
                return {'success': False, 'error': '串口会话已变化，请刷新。'}
            if not pause['ready'] or not conn.sock or not conn.sock.port.is_open:
                return {'success': False, 'error': '尚未看到新的设备提示符，请在真交互中核对。'}
            try:
                if conn.sock.port.in_waiting:
                    return {'success': False, 'error': '设备还在输出，请稍后核对提示符。'}
            except OSError:
                return {'success': False, 'error': '串口不可用，请检查接线。'}
            conn.serial_pause = None
            conn.serial_tail = ''
        conn._notify_serial()
    log.info('%s 已人工解除串口暂停，未重发命令', path)
    return {'success': True}


@socketio.on('resume_serial')
def on_resume_serial(data):
    if not isinstance(data, dict):
        return {'success': False, 'error': '请求格式错误'}
    return resume_serial(data.get('path'), data.get('pause_id'))


@socketio.on('terminal_raw_input')
def on_terminal_raw_input(data):
    """Interactive xterm.js keystroke pass-through (Tab, ?, Ctrl+Z, arrows, etc.)."""
    if not isinstance(data, dict):
        return
    path = data.get('path')
    raw = data.get('data')
    if not isinstance(path, str) or not isinstance(raw, str) or not raw:
        return
    if len(raw) > 4096:
        emit('device_error', {'path': path, 'error': '单次原始输入过长（最多 4096 字符）'})
        return
    policy, _, read_only = _device_safety_flags(path)
    if policy.get('global_read_only'):
        emit('device_error', {'path': path, 'code': 'GLOBAL_READ_ONLY_ACTIVE',
                              'error': '全局只读测绘模式已开启，真交互输入已禁用（请先在顶栏解除只读锁或切换命令条做只读查询）'})
        return
    if read_only:
        emit('device_error', {'path': path, 'code': 'READ_ONLY_BLOCKED',
                              'error': '该设备处于只读模式，真交互输入已禁用（请先关闭只读锁或切换为命令条发送只读查询）'})
        return
    with _lock:
        conn = devices.get(path)
    if not isinstance(conn, TelnetConnection):
        emit('device_error', {'path': path, 'error': 'Device not connected'})
        return
    if not conn._operation_lock.acquire(blocking=False):
        emit('device_error', {'path': path, 'code': 'DEVICE_BUSY',
                              'error': 'AI 或批量任务正在操作此设备，请稍候片刻再输入'})
        return
    serial = getattr(conn, 'console_text', None) is not None
    try:
        if serial:
            if data.get('serial_id') and conn.serial_id != data['serial_id']:
                emit('device_error', {'path': path, 'error': '串口连接已切换，旧输入未发送。'})
                return
            # Give the writer priority over the repeating passive read. send_raw
            # still holds _io_lock while writing and updating the pause state.
            conn._pump_pause.set()
        conn.send_raw(raw)
        return {'success': True}
    except UnicodeEncodeError as exc:
        emit('device_error', {'path': path, 'code': 'SERIAL_ENCODING',
                              'error': f'当前串口编码 {exc.encoding.upper()} 不支持输入字符，本次输入未发送。'})
    except Exception as e:
        log.warning('raw input 发送失败 %s: %s', path, e)
        emit('device_error', {'path': path, 'error': f'发送按键失败: {e}'})
    finally:
        if serial:
            conn.resume_pump()
        conn._operation_lock.release()


@socketio.on('terminal_resize')
def on_terminal_resize(data):
    """Propagate xterm.js viewport dimensions to PTY-backed transports (e.g. SSH)."""
    if not isinstance(data, dict):
        return
    path = data.get('path')
    if not isinstance(path, str):
        return
    try:
        cols = max(20, min(500, int(data.get('cols', 0))))
        rows = max(5, min(200, int(data.get('rows', 0))))
    except (TypeError, ValueError):
        return
    with _lock:
        conn = devices.get(path)
    if isinstance(conn, TelnetConnection):
        conn.resize_pty(cols, rows)


@socketio.on('send_break')
def on_send_break(data):
    path = data.get('path')
    result = send_break(path)
    if result.get('success') and not result.get('output'):
        emit('break_sent', {'path': path})
    else:
        _emit_result(lambda ev, d: emit(ev, d), result, 'device_output', 'device_error')


@socketio.on('save_device_config')
def on_save_device_config(data):
    path = data.get('path')
    timeout = _clamp_timeout(data.get('timeout'), 30)
    result = save_device_config(path, timeout=timeout, source='Web')
    _emit_result(lambda ev, d: socketio.emit(ev, d), result, 'device_output', 'device_error')
    _publish_execution(path, '保存配置', result, 'Web', ['save'])


@socketio.on('disconnect_device')
def on_disconnect_device(data):
    path = data.get('path')
    result = disconnect_device(path)
    _emit_result(lambda ev, d: socketio.emit(ev, d), result, 'device_disconnected', 'device_error')


@socketio.on('rename_device')
def on_rename(data):
    path = data.get('path')
    new_name = data.get('name', path)
    result = rename_device(path, new_name)
    if result.get('success'):
        socketio.emit('device_renamed', {'path': path, 'name': result['name']})
    else:
        emit('device_error', {'path': path, 'error': result.get('error')})


@socketio.on('connect_all')
def on_connect_all():
    results = connect_all_devices()
    if not results:
        emit('batch_result', {'action': 'connect_all', 'message': '没有可连接的设备'})
        return
    for r in results:
        _emit_result(lambda ev, d: socketio.emit(ev, d), r, 'device_connected', 'device_error')
    emit('batch_result', {'action': 'connect_all',
                          'results': [{'port': r['port'], 'success': r['success']} for r in results]})


@socketio.on('disconnect_all')
def on_disconnect_all():
    paths = source_connections('classic')
    for path in paths:
        result = disconnect_device(path)
        _emit_result(lambda ev, d: socketio.emit(ev, d), result, 'device_disconnected', 'device_error')


if __name__ == '__main__':
    host = os.environ.get('ENSPSRV_HOST', '127.0.0.1')
    port = int(os.environ.get('ENSPSRV_PORT', '5000'))
    if not _local_host(host):
        raise SystemExit('为保护设备，服务只能绑定本机回环地址')
    print(f'eNSP Server starting on http://{host}:{port}')
    socketio.run(app, host=host, port=port)
