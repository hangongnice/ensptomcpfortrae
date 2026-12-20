"""Shared eNSP Pro platform and sandbox discovery for the local workbench."""
import re
import threading
from urllib.parse import urlsplit

import ensp_pro
import pro_config

lock = threading.RLock()
_client = None
_session = None


def client():
    global _client
    with lock:
        if _client is None:
            cfg = pro_config.get_pro()
            if not cfg['base_url']:
                raise ValueError('请先在 eNSP Pro 设置中填写平台地址')
            _client = ensp_pro.ProClient(cfg['base_url'], verify_tls=cfg['verify_tls'],
                                         session_cookie=cfg['session_cookie'])
        return _client


def session():
    global _session
    with lock:
        if _session is None:
            _session = ensp_pro.ProSession(client(), heartbeat_seconds=pro_config.get_pro()['heartbeat_seconds'])
        return _session


def close():
    global _client, _session
    with lock:
        try:
            if _session is not None:
                _session.close()
        finally:
            _session = None
            if _client is not None:
                _client.close()
            _client = None


def config_view():
    values = dict(pro_config.get_pro())
    for key in ('console_password', 'session_cookie'):
        values[key + '_set'] = bool(values.pop(key, ''))
    return values


def configure(data):
    if not isinstance(data, dict) or set(data) - set(pro_config.PRO_KEYS):
        raise ValueError('配置字段无效')
    cfg = pro_config.get_pro()
    updates = dict(data)
    if 'base_url' in updates:
        url = updates['base_url']
        if not isinstance(url, str):
            raise ValueError('平台地址无效')
        parts = urlsplit(url.strip())
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or parts.fragment or parts.path.strip('/')
                or any(c.isspace() for c in url.strip()) or parts.port == 0):
            raise ValueError('平台地址须为 HTTP 或 HTTPS 主机地址，可包含端口')
        updates['base_url'] = url.strip().rstrip('/')
        if updates['base_url'] != cfg['base_url']:
            for field in ('session_cookie', 'console_password'):
                updates.setdefault(field, '')
    if 'sandbox_id' in updates and updates['sandbox_id'] is not None:
        if type(updates['sandbox_id']) is not int or updates['sandbox_id'] < 0:
            raise ValueError('沙箱号须为非负整数')
    if 'verify_tls' in updates and type(updates['verify_tls']) is not bool:
        raise ValueError('证书验证选项无效')
    if 'heartbeat_seconds' in updates:
        seconds = updates['heartbeat_seconds']
        if type(seconds) is not int or not 5 <= seconds <= 300:
            raise ValueError('心跳间隔须为 5 至 300 秒')
    for key in ('console_password', 'session_cookie'):
        if key in updates:
            value = updates[key]
            if not isinstance(value, str) or len(value) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError('凭据格式不正确')
    cookie = updates.get('session_cookie', '')
    if cookie and (len(cookie) < 8 or not cookie.isascii() or any(c.isspace() or c in ';,' for c in cookie)):
        raise ValueError('会话票格式不正确')
    if all(cfg[key] == value for key, value in updates.items()):
        return False
    if not pro_config.update_pro(**updates):
        raise OSError('Pro 设置保存失败')
    return True


def current_sandbox():
    sandbox_id = client().resolve_sandbox(pro_config.get_pro()['sandbox_id'])
    return sandbox_id


def ids(path):
    match = re.fullmatch(r'pro:([0-9]{1,18})/([0-9]{1,18})', path)
    if not match:
        raise ValueError('Pro 设备路径无效')
    return tuple(map(int, match.groups()))


_STOPPED_HINTS = ('stop', 'not running', 'shutdown', 'power off',
                  '未开机', '已停止', '关机')


def _device_stopped(d) -> bool:
    """status/displayStatus 是否明确表示设备已停止（数值不参与判定，见上）。"""
    for key in ('status', 'display_status'):
        v = d.get(key)
        if isinstance(v, str) and any(h in v.strip().lower() for h in _STOPPED_HINTS):
            return True
    return False


def _device_ready(d) -> bool:
    """设备是否已开机到位：进度到位，且 status/displayStatus 没有"已停止"字样。

    `progress` 单独不可信：真机上设备已停、REST 仍报 progress=100（README 注意事项 2），
    所以它只能挡"还在导入/启动"。真正判"设备没开机"的是控制台自己回的那句
    `Device ... is not running`（见 `ensp_pro.ProConsole.connect`）。
    """
    return d.get('progress') == 100 and not _device_stopped(d)


def discover():
    sandbox = current_sandbox()
    if sandbox is None:
        return []
    return [dict(path=f"pro:{sandbox}/{d['node_id']}", source='pro', transport='pro',
                 vendor='vrp', port=None, sandbox_id=sandbox, name=d['name'],
                 model=d['model'], ready=_device_ready(d))
            for d in client().get_devices(sandbox)]


def topology():
    sandbox = current_sandbox()
    nodes = [] if sandbox is None else client().get_devices(sandbox)
    links = [] if sandbox is None else client().get_links(sandbox)
    for node in nodes:
        node['path'] = f"pro:{sandbox}/{node['node_id']}"
    return dict(source='pro', sandbox_id=sandbox, devices=nodes, links=links)


class ConsoleChannel:
    """Socket-like I/O for the workbench command reader, backed by a Pro subscription."""

    def __init__(self, console):
        self.console = console
        self.pending = b''
        self.timeout = 0.1
        self.idle_tail = b''
        self.error = None

    def readable(self, timeout):
        if not self.pending and self.error is None:
            try:
                self.pending = self.console._read_chunk(timeout) or b''
            except OSError as exc:
                self.error = exc
        return bool(self.pending) or self.error is not None

    def recv(self, size):
        if not self.readable(self.timeout):
            raise TimeoutError('控制台暂无回显')
        if self.error is not None:
            raise self.error
        chunk, self.pending = self.pending[:size], self.pending[size:]
        return chunk

    def sendall(self, data):
        self.console._raw_write(data)

    send = sendall

    def settimeout(self, timeout):
        self.timeout = 0.1 if timeout is None else timeout

    def close(self):
        self.console.close()
