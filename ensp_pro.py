"""eNSP Pro 接入层。

- ProClient：REST（免登录、CSRF、沙箱/设备发现）
- ProSession：SockJS + STOMP 长连接（通道 / 分发 / 心跳 / 重连）
- ProConsole：单台设备的控制台，实现 VrpConnection 的传输钩子

协议细节全部来自真机实测（eNSP Pro V100R003C10SPC101），见
docs/superpowers/specs/2026-09-19-ensp-pro-适配-design.md 第 2 节。
"""
import json
import logging
import os
import queue
import random
import re
import select
import socket
import ssl
import string
import sys
import threading
import time
from urllib.parse import urlparse

import httpx
from wsproto import ConnectionType, WSConnection
from wsproto.events import (AcceptConnection, CloseConnection, RejectConnection,
                            Request, TextMessage)

from pro_config import get_pro
from vrp_session import (VrpConnection, _LOGIN_PROMPT_RE, _PROMPT_RE,
                         CMD_RECV_TIMEOUT, IDLE_THRESHOLD)

# 本模块不自行打开日志文件（见「全局约束」）：由入口 set_logger() 注入。
log = logging.getLogger('ensp.pro')
if not log.handlers:
    log.setLevel(os.environ.get('ENSP_LOG_LEVEL', 'INFO').upper())
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))
    log.addHandler(_h)


def set_logger(logger):
    """由进程入口注入日志器。"""
    global log
    log = logger

NUL = '\x00'
# 控制台闲置后设备会"睡着"并喊这些话；此时它把接下来的第一个字节当成"按任意键"，
# 直接发命令会被吃掉（真机 2026-09-20 实测：AR/CE/PC 三种设备都会）。发命令前先唤醒。
_IDLE_SUSPEND_RE = re.compile(
    rb'Please Press ENTER|Please press Enter|press any key to reconnect',
    re.IGNORECASE)
CSRF_COOKIE = 'csrfToken'
SESSION_COOKIE = '__Host-SESSION'
# 自动补登录的冷却窗口（秒）：见 ProClient.login() 的说明 —— 这台离线版同一账号
# 只允许一个会话，工具与浏览器会互相顶下线，冷却用于避免反复抢用户的会话。
LOGIN_COOLDOWN = 20.0


class ProError(Exception):
    """eNSP Pro 侧的通用错误（网络/协议/未配置）。"""


class DeviceNotReadyError(ProError):
    """设备未开机或仍在启动。"""


# 设备没开机时控制台的真实回话（真机 100% 复现，见 README「注意事项 2」）：
# `Device <型号> is not running`。控制台本身接得上、也收得到东西 —— 这段文字一旦
# 被当成 banner 交回上层，用户看到的就是"已连接"，之后每条命令都是假的成功。
# 所以它是「设备没开机」最硬的证据（REST 的 progress 不可信：设备已停仍报 100）。
_DEVICE_NOT_RUNNING_RE = re.compile(rb'is not running', re.IGNORECASE)


def _not_running_tail(data: bytes) -> str:
    """取出设备那句"没在运行"的原文（只用于报错文案；取不到就退回首尾片段）。"""
    text = data.decode('gbk', errors='replace')
    for line in text.splitlines():
        if 'is not running' in line.lower():
            return line.strip()
    return text.strip()[-80:]


class ProClient:
    """eNSP Pro REST 客户端：免登录 + CSRF + 沙箱/设备发现。"""

    def __init__(self, base_url: str, verify_tls: bool = False, session_cookie=None):
        """session_cookie：可选的浏览器会话票（`__Host-SESSION` 的值）。

        传了它就**不再自己登录**，直接用这张票 —— 离线版同一账号只允许一个会话，
        工具自己登录会把用户浏览器顶下线；复用浏览器那张票则两边共存
        （2026-09-20 真机验证：B 用 A 的票能列沙箱，A 仍保持登录）。
        默认 None 表示不启用（由调用方决定是否从配置里取，避免库层隐式依赖本地配置）。
        """
        self.base_url = base_url.rstrip('/')
        self.verify_tls = verify_tls
        self.session_cookie = (session_cookie or '').strip()
        self._client = None
        self._lock = threading.Lock()
        # _http() 惰性初始化的串行锁：与 _lock 分开（_lock 内的路径会调 login()
        # → _http()，共用一把非重入锁会自锁死）
        self._http_lock = threading.Lock()
        self._project_id_cache = None   # 项目号基本不变，缓存后列沙箱少一跳 REST

    # ---------- 基础设施 ----------

    def _http(self) -> httpx.Client:
        # double-checked locking：两个线程同时首次调用会各自造一个 httpx.Client
        # 并泄漏落败者的连接池（以前只靠"建线程前先单线程登录"的调用约定规避）
        if self._client is None:
            with self._http_lock:
                if self._client is None:
                    # trust_env=False：实验室机器常挂代理，走代理会连不上内网 Pro
                    self._client = httpx.Client(base_url=self.base_url,
                                                verify=self.verify_tls,
                                                follow_redirects=True, timeout=20,
                                                trust_env=False)
        if self.session_cookie and self._client.cookies.get(SESSION_COOKIE) != self.session_cookie:
            # 每次都确保在位（而不是只在创建时设置一次）：服务端响应可能清掉/轮换它，
            # 且测试会注入自己的 client —— 那时创建路径根本没走到
            self._client.cookies.set(SESSION_COOKIE, self.session_cookie)
        return self._client

    def close(self):
        """关闭底层 HTTP 连接池。配置变更后 app 层重建客户端时应调用，
        否则旧实例的 keep-alive 连接只能等 GC 回收。可重复调用。"""
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _verify_shared_session(self) -> dict:
        """校验浏览器会话票是否仍可用；失效则给出可操作的错误。"""
        try:
            r = self._http().get('/api/getUserInfo')
            data = r.json().get('data') or {}
        except Exception as e:
            raise ProError(f'使用浏览器会话失败：{e}') from e
        if not data.get('username'):
            raise ProError(
                '浏览器会话已失效：请重新在 eNSP Pro 网页登录后，按 README「使用浏览器会话」'
                '一节重新复制 __Host-SESSION 的值，填到「eNSP Pro 设置」里。')
        log.info('使用浏览器会话（%s，用户 %s）', self.base_url, data.get('username'))
        self._last_login_at = time.monotonic()
        return data

    def _csrf(self):
        c = self._http()
        for name, value in c.cookies.items():
            if name == CSRF_COOKIE:
                return value
        return None

    def cookie_header(self) -> str:
        """当前会话 Cookie（供后续 ProSession 建 WebSocket 时带认证）。"""
        return '; '.join(f'{k}={v}' for k, v in self._http().cookies.items())

    def _is_logged_in(self) -> bool:
        """探测会话是否仍有效（仅给导出/导入/删除等原始响应接口用）。

        网络异常时保守返回 True（视为仍登录）：误判成"已失效"会触发重登，
        在离线版上要么撞登录冷却把本次操作打失败，要么真的把用户浏览器顶下线
        ——宁可让真正的业务请求去暴露网络错误。
        """
        try:
            r = self._http().get('/api/getUserInfo')
        except Exception:
            return True
        return '尚未登录' not in r.text

    def login(self, force: bool = False) -> dict:
        """免登录：GET /api/login?service={base} 跟随跳转即拿到会话。

        网络/协议异常与 `_request` 保持同一套契约：一律转 `ProError`，
        调用方只需 `except ProError`。

        **为什么要 force 和冷却（2026-09-20 真机实测）**：这台离线版 eNSP Pro 只有
        一个身份（`offline-user`），且**同一账号只允许一个登录会话** —— 实测「A 登录后
        B 再登录，A 立刻变成『尚未登录』」。工具与用户浏览器共用这个身份，于是谁后登录
        谁把对方顶下线，对方再登录又踢回来，表现为用户在网页上"一直被弹回登录页"。

        因此：自动补登录（会话过期时的兜底，force=False）在刚登录过的 `LOGIN_COOLDOWN`
        秒内直接拒绝并给出可读原因，宁可让这次操作失败，也不去反复抢用户的会话。
        用户显式触发的登录（如网页上的「测试连接」）传 force=True，不受冷却限制。
        """
        if self.session_cookie:
            # 配置了浏览器会话：绝不自己登录（否则会把用户浏览器顶下线），只校验它
            return self._verify_shared_session()
        now = time.monotonic()
        last = getattr(self, '_last_login_at', None)
        if not force and last is not None and (now - last) < LOGIN_COOLDOWN:
            wait = int(LOGIN_COOLDOWN - (now - last)) + 1
            raise ProError(
                'eNSP Pro 同一账号只允许一个登录会话：工具刚登录过，再次登录会把你浏览器里的 '
                f'eNSP Pro 顶下线，因此本次不再重复登录（约 {wait} 秒后可重试）。'
                '如果正在使用 eNSP Pro 网页，请先关掉网页再用工具，或稍后重试。')
        try:
            c = self._http()
            r = c.get('/api/login', params={'service': self.base_url})
            if r.status_code >= 400:
                raise ProError(f'登录 eNSP Pro 失败：HTTP {r.status_code}')
            info = c.get('/api/getUserInfo')
        except ProError:
            raise
        except Exception as e:
            raise ProError(f'请求 eNSP Pro 失败：{e}') from e
        try:
            data = info.json().get('data') or {}
        except Exception:
            raise ProError('登录后取用户信息失败：返回不是 JSON')
        if not data.get('username'):
            raise ProError(f'登录后未取得用户信息：{info.text[:200]}')
        log.info('eNSP Pro 登录成功（%s，用户 %s）', self.base_url, data.get('username'))
        self._last_login_at = time.monotonic()   # 供自动补登录的冷却判断
        return data

    def ensure_login(self, probe: bool = False):
        """确保已有可用会话。

        - 首次调用（还没有 HTTP 客户端）：登录一次；
        - probe=True（导出/导入/删除等二进制/原始响应接口用）：额外探测一次会话，
          失效则重登——这些接口拿不到 `_request` 的响应级"尚未登录"兜底；
        - 常规 JSON 接口（probe=False，默认）**不预探测**：每个 REST 调用省一次
          往返，且网络抖动不会被误判成会话失效而触发重登。会话过期由 `_request`
          撞到"尚未登录"响应时重登一次兜底（2026-09-20 评审：预探测在该路径纯冗余，
          还会绕过 LOGIN_COOLDOWN 想防的"误重登顶掉浏览器"）。
        """
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self.login()
            return
        if probe and not self._is_logged_in():
            log.info('eNSP Pro 会话失效，重新登录')
            self.login()

    @staticmethod
    def _expired(payload) -> bool:
        """判断响应是否表示会话已失效（真机返回 message='尚未登录'）。"""
        return isinstance(payload, dict) and '尚未登录' in str(payload.get('message') or '')

    def _request(self, method: str, path: str, body=None, params=None,
                 headers=None) -> dict:
        """统一的 REST 请求策略（GET/POST 共用）。

        - 带当前会话的 X-CSRF-TOKEN；
        - 网络异常 / 非 JSON / `code != 0` 一律转 `ProError`；
        - 撞到"尚未登录"（会话过期）重登一次再试，仍被拒则抛 `ProError`。
        """
        self.ensure_login()
        for attempt in (1, 2):
            hdrs = dict(headers or {})
            token = self._csrf()
            if token:
                hdrs['X-CSRF-TOKEN'] = token
            try:
                r = self._http().request(method, path, json=body,
                                         params=params or None, headers=hdrs)
            except Exception as e:
                raise ProError(f'请求 eNSP Pro 失败：{e}') from e
            try:
                payload = r.json()
            except Exception:
                raise ProError(f'eNSP Pro 返回非 JSON（HTTP {r.status_code}）：{r.text[:200]}')
            if self._expired(payload):
                if attempt == 1:
                    log.info('eNSP Pro 会话失效（%s），重新登录', path)
                    self.login()
                    continue
                raise ProError('eNSP Pro 会话失效：重新登录后仍被拒绝')
            if payload.get('code') not in (0, None):
                raise ProError(f'eNSP Pro 接口错误：{payload.get("message")}')
            return payload

    def _post(self, path: str, body: dict = None) -> dict:
        """POST 便捷入口，策略见 `_request`。"""
        return self._request('POST', path, body=body)

    def _get(self, path: str, **params) -> dict:
        """GET 便捷入口，策略见 `_request`。"""
        return self._request('GET', path, params=params)

    # ---------- 业务 ----------

    def list_sandboxes(self) -> list:
        payload = self._post('/service/ensp/sandbox/getByPage',
                             {'projectId': self._project_id(),
                              'currentPage': 1, 'pageSize': 50})
        return [{'id': s['id'], 'name': s.get('name') or f'沙箱{s["id"]}',
                 'usedVms': s.get('usedVms', 0)}
                for s in (payload.get('data') or [])]

    def _project_id(self) -> int:
        if self._project_id_cache is not None:
            return self._project_id_cache
        payload = self._get('/service/ensp/project/getUserProjects')
        projects = payload.get('data') or []
        if not projects:
            raise ProError('该 eNSP Pro 账号下没有任何项目（project）')
        self._project_id_cache = projects[0]['projectId']
        return self._project_id_cache

    def latest_sandbox(self):
        payload = self._post('/service/ensp/sandbox/getLatestUsedSandbox',
                             {'currentPage': 1, 'pageSize': 1})
        items = payload.get('data') or []
        return items[0]['id'] if items else None

    def resolve_sandbox(self, sandbox_id=None):
        """显式给了用显式的；否则取最近使用；一个都没有返回 None。

        判空用 `is not None` 而不是真值判断：沙箱 0 是显式指定（设计 §4.7 规则 1），
        不能被当成「没配」而悄悄回落到「最近使用」。
        """
        if sandbox_id is not None:
            return int(sandbox_id)
        return self.latest_sandbox()

    def get_sandbox(self, sandbox_id: int) -> dict:
        payload = self._get('/service/ensp/sandbox/getOneSandbox',
                            sandboxId=sandbox_id)
        data = payload.get('data')
        if not isinstance(data, dict):
            raise ProError(f'沙箱 {sandbox_id} 取不到详情')
        return data

    def sandbox_label(self, sandbox_id: int) -> str:
        """沙箱的显示名（UI 标明「当前操作的是哪个沙箱」用，设计 §4.5）。

        先看 getOneSandbox 详情，没有 name 字段再退回沙箱列表；都取不到就退化成
        `沙箱{id}`——这纯粹是显示问题，绝不能让调用方因此失败。
        """
        name = None
        try:
            data = self.get_sandbox(sandbox_id)
            name = data.get('name') or data.get('sandboxName')
        except Exception:
            log.debug('取沙箱 %s 详情失败', sandbox_id, exc_info=True)
        if not name:
            try:
                name = next((s['name'] for s in self.list_sandboxes()
                             if str(s.get('id')) == str(sandbox_id)), None)
            except Exception:
                log.debug('从沙箱列表里取名称失败', exc_info=True)
        return name or f'沙箱{sandbox_id}'

    def get_devices(self, sandbox_id: int) -> list:
        data = self.get_sandbox(sandbox_id)
        out = []
        for d in data.get('devices') or []:
            out.append({
                'node_id': d['id'],
                'name': d.get('name') or f'设备{d["id"]}',
                'model': (d.get('deviceType') or {}).get('displayName', ''),
                'status': d.get('status'),
                'display_status': d.get('displayStatus'),
                'progress': d.get('progress'),
            })
        return out

    def get_links(self, sandbox_id: int) -> list:
        data = self.get_sandbox(sandbox_id)
        return [{'link_id': l.get('id'),
                 'left_device_id': l.get('leftDeviceId'),
                 'right_device_id': l.get('rightDeviceId'),
                 'left_if_id': l.get('leftIfId'),
                 'right_if_id': l.get('rightIfId')}
                for l in (data.get('links') or [])]

    # ---------- 沙箱导入导出（对接 eNSP Pro 原生功能） ----------

    def export_sandbox(self, sandbox_id: int):
        """导出沙箱为 .zip（内含各设备 .cfg/.prop 与拓扑 .enx）。返回 (字节, 文件名)。

        对应网页上的「导出沙箱」：POST /service/ensp/sandbox/batchDownload，
        响应体是二进制 zip，文件名在 Content-Disposition 里（通常是 <沙箱名>.zip）。
        """
        self.ensure_login(probe=True)
        headers = {}
        token = self._csrf()
        if token:
            headers['X-CSRF-TOKEN'] = token
        try:
            r = self._http().post('/service/ensp/sandbox/batchDownload',
                                  json={'sandboxVOS': [{'id': int(sandbox_id)}]},
                                  headers=headers, timeout=120)
        except Exception as e:
            raise ProError(f'导出沙箱失败：{e}') from e
        if r.status_code >= 400:
            raise ProError(f'导出沙箱失败：HTTP {r.status_code} {r.text[:200]}')
        ctype = (r.headers.get('content-type') or '').lower()
        if 'json' in ctype:          # 服务端以 JSON 形式报错
            raise ProError(f'导出沙箱失败：{r.text[:200]}')
        if not r.content:
            raise ProError('导出沙箱失败：响应为空')
        name = 'sandbox.zip'
        m = re.search(r'filename="?([^";]+)"?', r.headers.get('content-disposition') or '')
        if m and m.group(1).strip():
            name = m.group(1).strip()
        log.info('导出沙箱 %s 成功（%s，%d 字节）', sandbox_id, name, len(r.content))
        return r.content, name

    def import_sandbox(self, content: bytes, filename: str, project_id=None,
                       sandbox_name=None, extra_fields=None):
        """导入沙箱：把 .zip（含 .enx + .cfg/.prop）交给 eNSP Pro 建一个新沙箱。

        对应网页上的「导入沙箱」。**会在 eNSP Pro 里新建沙箱**（不是覆盖已有沙箱）。

        表单字段来自前端组件 EnspSandboxImport 的实际提交（2026-09-20 从前端代码读出）：
        templateFiles / name / isPublic / maxVms / importMode / keepTime / projectId，
        其中 name 必填且限 2~50 个「字母/数字/中文/-/_」字符——缺它服务端只回一句
        "missing required parameter ..."，不指明是哪个参数。
        extra_fields 可补齐特定版本额外要求的字段。
        """
        if not content:
            raise ProError('导入沙箱失败：文件内容为空')   # 先本地校验，不必为必然失败去登录
        self.ensure_login(probe=True)
        headers = {}
        token = self._csrf()
        if token:
            headers['X-CSRF-TOKEN'] = token
        name = self._sandbox_name_from(filename, sandbox_name)
        # 名称去重：把导出的 test.zip 再导回来时，「test」已存在会被平台拒绝
        # （"沙箱名称不可重复"）。这里自动挑一个没被占用的名字，让导出→导入闭环可用。
        try:
            existing = {s['name'] for s in self.list_sandboxes()}
        except Exception:
            existing = set()
        if name in existing:
            for i in range(2, 100):
                cand = f'{name[:45]}-{i}'
                if cand not in existing:
                    log.info('沙箱名 %s 已被占用，改用 %s', name, cand)
                    name = cand
                    break
        data = {
            'name': name,
            'isPublic': '0',        # 私有
            'maxVms': '1',          # 设备数上限，导入后平台按 .enx 内容为准
            'importMode': '0',      # 0=从本地文件导入
            'keepTime': '0',
        }
        if project_id is not None:
            data['projectId'] = str(project_id)
        if extra_fields:
            for k, v in extra_fields.items():
                data[str(k)] = str(v)
        files = [('templateFiles', (filename or 'sandbox.zip', content, 'application/zip'))]
        try:
            r = self._http().post('/service/ensp/sandbox/importSandbox',
                                  data=data, files=files, headers=headers, timeout=300)
        except Exception as e:
            raise ProError(f'导入沙箱失败：{e}') from e
        try:
            payload = r.json()
        except Exception:
            raise ProError(f'导入沙箱失败：返回非 JSON（HTTP {r.status_code}）：{r.text[:200]}')
        if payload.get('code') not in (0, None):
            raise ProError(f'导入沙箱失败：{payload.get("message")}')
        log.info('导入沙箱成功（%s，%d 字节）', filename, len(content))
        return payload

    def delete_sandbox(self, sandbox_id: int) -> dict:
        """删除一个沙箱（**破坏性操作**：沙箱内的设备与未保存配置一并消失）。

        对应网页沙箱列表的「批量删除」：POST /service/ensp/sandbox/batchDeleteSandbox，
        请求体 {"sandboxIds":[id]}。界面上未开放此操作，仅用于清理（如测试残留）。
        """
        self.ensure_login(probe=True)
        headers = {}
        token = self._csrf()
        if token:
            headers['X-CSRF-TOKEN'] = token
        try:
            r = self._http().post('/service/ensp/sandbox/batchDeleteSandbox',
                                  json={'sandboxIds': [int(sandbox_id)]},
                                  headers=headers, timeout=60)
        except Exception as e:
            raise ProError(f'删除沙箱失败：{e}') from e
        try:
            payload = r.json()
        except Exception:
            raise ProError(f'删除沙箱失败：返回非 JSON（HTTP {r.status_code}）：{r.text[:200]}')
        if payload.get('code') not in (0, None):
            raise ProError(f'删除沙箱失败：{payload.get("message")}')
        log.info('已删除沙箱 %s', sandbox_id)
        return payload

    @staticmethod
    def _sandbox_name_from(filename: str, sandbox_name=None) -> str:
        """沙箱名：默认取 zip 文件名（去掉 .zip），按平台规则清洗成 2~50 个「字母/数字/中文/-/_」。

        平台校验规则来自前端 checkSandboxName：/^[0-9a-zA-Z\\u4E00-\\u9FA5-_]{2,50}$/。
        """
        raw = sandbox_name
        if not raw:
            raw = filename or 'imported'
            if raw.lower().endswith('.zip'):
                raw = raw[:-4]
        cleaned = re.sub(r'[^0-9A-Za-z一-龥_-]', '_', raw).strip('_')
        if len(cleaned) < 2:                 # 规则要求至少 2 个字符
            cleaned = (cleaned + 'import')[:50]
        return cleaned[:50]

    def default_project_id(self):
        """当前账号的默认项目号（导入沙箱时作为租户参数）。取不到返回 None。"""
        try:
            return self._project_id()
        except Exception:
            return None


def console_topic(sandbox_id: int, node_id: int) -> str:
    """某台设备控制台输出的 STOMP 主题（订阅它才能收到回显）。"""
    return f'/user/topic/console/message/{sandbox_id}/{node_id}'


def _origin_for(ws_url: str) -> str:
    """握手要带的 Origin：ws → http、wss → https，host:port 原样保留。

    Origin 里只会出现 http(s)：ws/wss 不是合法的 origin scheme，浏览器连
    wss://host:port 时发的就是 https://host:port。真机对这个头做严格校验
    （2026-09-19 实测，repo 根 _pro_origin_probe.py）：
      Origin: https://<部署>:8443 → 101 接受
      Origin: wss://<部署>:8443   → 403（用 ws 的 scheme 就必死）
      Origin: http://<部署>:8443  → 403
      Origin: https://other       → 403
    """
    u = urlparse(ws_url)
    scheme = 'https' if u.scheme in ('wss', 'https') else 'http'
    return f'{scheme}://{u.netloc}'


class ProSession:
    """eNSP Pro 的 SockJS/STOMP 长连接（一个进程一条，承载所有设备控制台）。

    读写各由一个线程负责：读线程解析帧并按 destination 分发到各控制台队列，
    写走 `_send_lock` 串行化，避免多设备并发写把帧切碎。

    通道断开（读线程结束）后 `is_alive()` 变 False 且所有订阅作废；
    下次 `start()` 重建通道，调用方重新 `open_console()` 即完成重连。

    socket 一律保持**阻塞**模式，超时全靠 `select` 显式给（与 Telnet 路径同一套做法）。
    绝不能用 `sock.settimeout()`：Windows 上它就是"把 fd 设成非阻塞"，而这条 socket
    天然被读线程与写线程（心跳、命令线程翻页时补的空格）共用 —— 真机 2026-09-19 的
    三轮验收里，命令输出出现 `---- More ----` 的那一刻读线程必抛
    `BlockingIOError: [WinError 10035]`（本机实测：`create_connection(timeout=…)` 与
    `settimeout(…)` 之后的 fd 用 ws2_32.recv 一读就是 WSAEWOULDBLOCK，只有
    `setblocking(True)` 才是真阻塞），被当成致命故障后整条通道连同所有控制台订阅
    一起作废。详见 `_reader_loop` 与 `_send_bytes`。
    """

    READ_SELECT_TIMEOUT = 1.0     # 读线程等数据的节拍（select 超时，不是 socket 超时）
    SEND_RETRY_TIMEOUT = 5.0      # 写方向撞上瞬时不可写时的重试预算

    def __init__(self, client: ProClient, ws_url: str = None,
                 heartbeat_seconds: int = 25):
        self.client = client
        self.ws_url = ws_url or self._default_ws_url(client.base_url)
        # 下限 1 秒：配置里写了 0/负数时不能变成忙循环，但仍要能被测试压到 1 秒
        self.heartbeat_seconds = max(1, int(heartbeat_seconds))
        self._sock = None
        self._ws = None
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        # 握手串行锁：与 _lock 分开，重连握手（最长 ~20s 阻塞网络 IO）期间
        # 不许把 open/close_console 和心跳快照一起卡住
        self._start_lock = threading.Lock()
        self._queues = {}            # (sbx, node) -> queue.Queue
        self._sub_ids = {}           # (sbx, node) -> 订阅 id（退订时要原样送回）
        self._sub_id = 0
        self._generation = 0         # 每建一次通道 +1：只认当前通道的状态清理
        self._reader = None
        self._heartbeat = None
        self._stop = threading.Event()
        self._alive = False

    @staticmethod
    def _default_ws_url(base_url: str) -> str:
        """https → wss，http → ws；路径固定 /web.socket（真机如此）。"""
        u = urlparse(base_url)
        scheme = 'wss' if u.scheme == 'https' else 'ws'
        return f'{scheme}://{u.netloc}/web.socket'

    # ---------- 连接管理 ----------

    def start(self):
        """建立通道并启动读线程与心跳线程；已建立则直接返回。

        握手（WS + STOMP，各 10s 预算）只持 `_start_lock`、不持 `_lock`：某台设备
        触发重连时，其它设备的 open/close_console 与心跳快照不必跟着卡 20 秒——
        默认 25s 心跳间隔叠 20s 阻塞可能拖到 45s，真机会因空闲超时踢掉控制台。
        状态翻转（代际/队列清理/_alive/起线程）仍在 `_lock` 内完成，与读线程
        收尾的代际复核互为原子（见 `_reader_loop` 末尾）。
        """
        with self._start_lock:
            if self._alive:
                return
            self._stop.clear()
            generation = self._generation + 1
            try:
                self._connect_ws()
                self._stomp_connect()
            except Exception:
                self._close_socket()      # 半开的通道不留着
                raise
            reader = threading.Thread(target=self._reader_loop, args=(generation,),
                                      daemon=True, name='pro-session-reader')
            heartbeat = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                         name='pro-session-heartbeat')
            with self._lock:
                self._generation = generation
                self._queues.clear()      # 新通道：上一轮的订阅已随旧通道失效
                self._sub_ids.clear()
                self._stop.clear()        # 旧读线程收尾可能刚 set 过：新通道要干净的信号
                self._alive = True
                self._reader = reader
                self._heartbeat = heartbeat
            reader.start()
            heartbeat.start()

    def _close_socket(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _connect_ws(self):
        """SockJS over WebSocket 握手（真机要求带会话 Cookie，故必须先登录）。"""
        # 必须在这条线程上登录完再起后台线程：ProClient._http() 的惰性初始化没加锁，
        # 两个线程同时首次调用会各自造一个 httpx.Client 并泄漏落败者的连接池。
        self.client.ensure_login()
        u = urlparse(self.ws_url)
        path = (u.path or '/web.socket').rstrip('/')
        server_id = ''.join(random.choices(string.digits, k=3))
        sess_id = ''.join(random.choices(string.ascii_lowercase + string.digits, k=8))
        target = f'{path}/{server_id}/{sess_id}/websocket'

        host, port = u.hostname, u.port or (443 if u.scheme == 'wss' else 80)
        ctx = None
        if u.scheme == 'wss':
            ctx = ssl.create_default_context()
            if not self.client.verify_tls:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout=10)
        self._sock = ctx.wrap_socket(raw, server_hostname=host) if ctx else raw
        # 握手（含 TLS 握手）沿用 create_connection 的 10 秒预算；握手一结束就转回
        # 阻塞模式，此后超时只由 select 给 —— socket 决不允许停在"超时"（＝非阻塞）态。
        self._sock.setblocking(True)
        self._ws = WSConnection(ConnectionType.CLIENT)
        # Origin 用部署自身的 http(s) origin，不能用 ws/wss（真机只认前者，见 _origin_for）
        headers = [(b'Origin', _origin_for(self.ws_url).encode('latin-1'))]
        cookie = self.client.cookie_header()
        if cookie:
            headers.append((b'Cookie', cookie.encode('latin-1')))
        self._sock.sendall(self._ws.send(Request(host=f'{host}:{port}', target=target,
                                                 extra_headers=headers)))
        # 等服务端接受连接（SockJS 会先发 'o'，由读循环统一处理）
        self._await_accept()

    def _read_within(self, deadline: float, bufsize: int = 8192):
        """在 deadline 之前收一段数据；到点还没数据返回 None。

        只等一个节拍（select 超时 0.5s）就回到调用方重新算 deadline —— 既不给
        socket 设超时（见类文档），也不会因为一次 select 醒来就误判"没数据"。
        socket 已被 `close()` 关掉时返回 b''（读线程侧另有 `_stop` 兜底判断）。
        """
        while True:
            sock = self._sock                # 本地引用：close() 会把它置空
            if sock is None:
                return b''
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            try:
                ready, _, _ = select.select([sock], [], [], min(0.5, remaining))
            except InterruptedError:
                continue
            except (OSError, ValueError):
                return b''
            if not ready:
                continue
            try:
                return sock.recv(bufsize)
            except (BlockingIOError, InterruptedError, socket.timeout, TimeoutError):
                continue

    def _await_accept(self):
        """等 WebSocket 握手完成（AcceptConnection）。

        服务端拒绝（真机对 Origin 严格校验，写错就是 403）时立刻报错：这种响应
        不是升级帧，只等 AcceptConnection 的实现会一直空等到 10 秒超时，把
        "Origin 不被接受"报成"连不上"。
        """
        end = time.time() + 10
        while time.time() < end:
            data = self._read_within(end)
            if data is None:
                break
            if not data:
                raise ProError('eNSP Pro 通道在握手阶段关闭')
            self._ws.receive_data(data)
            for ev in self._ws.events():
                if isinstance(ev, AcceptConnection):
                    return
                if isinstance(ev, RejectConnection):
                    raise ProError(
                        f'eNSP Pro 通道握手被拒绝：HTTP {ev.status_code}'
                        f'（Origin: {_origin_for(self.ws_url)}）')
        raise ProError('eNSP Pro 通道握手超时')

    def _stomp_connect(self):
        """发 STOMP CONNECT 并等 CONNECTED，确保通道真的能吃业务帧了再起线程。"""
        host = self.client.base_url.split('//')[-1]
        self.send_raw(f'CONNECT\naccept-version:1.2,1.1,1.0\n'
                      f'heart-beat:0,0\nhost:{host}\n\n{NUL}')
        end = time.time() + 10
        while time.time() < end:
            data = self._read_within(end)
            if data is None:
                break
            if not data:
                raise ProError('eNSP Pro 通道在 STOMP 握手阶段关闭')
            self._ws.receive_data(data)
            for ev in self._ws.events():
                if isinstance(ev, TextMessage):
                    if any(f.startswith('CONNECTED') for f in self._sockjs_frames(ev.data)):
                        return
                elif isinstance(ev, CloseConnection):
                    raise ProError('eNSP Pro 通道在 STOMP 握手阶段被关闭')
        raise ProError('eNSP Pro 通道 STOMP 握手超时')

    def _send_bytes(self, payload: bytes):
        """把一帧字节写干净：瞬时错误重试，绝不因此拆掉整条通道。

        帧只经过 `wsproto.send()` 一次（重试的只是写 socket），否则重试会把同一帧
        发两遍。用 `send()` 逐段推进而不是 `sendall()`：真机 2026-09-19 的三轮验收里
        写线程与读线程共用同一条 socket，写方向的瞬时不可写（EAGAIN/EINTR）必须当
        "稍后再试"，而不是升级成通道故障 —— 那会把所有控制台订阅一起作废。

        发送前先 `select` 等可写：socket 保持阻塞（红线：不得 settimeout），但
        SELECT 给出的 5 秒预算必须是真的——对端不再读时，一次阻塞的 send() 会
        把 `_send_lock` 无限期占住，所有控制台写与心跳全部排队假死。
        """
        view = memoryview(payload)
        deadline = time.time() + self.SEND_RETRY_TIMEOUT
        while view:
            sock = self._sock                # 本地引用：close() 会把它置空
            if sock is None:
                raise ProError('eNSP Pro 通道未建立或已断开')
            # 可写才 send（阻塞 socket 上 select 可写 ⇒ send 至少能写进一段，不阻塞）。
            # 注意解包顺序：select 返回 (可读, 可写, 异常)，这里取的是第 2 项
            try:
                _, ready, _ = select.select([], [sock], [], 0.2)
            except (OSError, ValueError, InterruptedError):
                ready = []                   # 等价于本节拍不可写，走预算判断
            if not ready:
                if time.time() >= deadline:
                    raise ProError('eNSP Pro 通道发送超时：socket 长时间不可写')
                continue
            try:
                sent = sock.send(view)
            except InterruptedError:
                continue                  # 系统调用被打断：原样重发，不算故障
            if sent <= 0:
                raise ProError('eNSP Pro 通道已断开（对端不再接收数据）')
            view = view[sent:]

    def send_raw(self, frame: str):
        """发一帧原始 STOMP（SockJS 要求客户端发 JSON 数组）。"""
        with self._send_lock:
            if self._sock is None or self._stop.is_set():
                raise ProError('eNSP Pro 通道未建立或已断开')
            self._send_bytes(self._ws.send(TextMessage(data=json.dumps([frame]))))

    def send(self, destination: str, body: str = ''):
        """发送业务帧到 `/app{destination}`（连接/按键/心跳/关闭都走这里）。"""
        head = f'SEND\ndestination:/app{destination}\n'
        if body:
            head += f'content-length:{len(body.encode("utf-8"))}\n'
        self.send_raw(head + '\n' + body + NUL)

    # ---------- 控制台订阅 ----------

    def open_console(self, sandbox_id: int, node_id: int):
        """订阅该设备的输出并打开控制台，返回它的接收队列。"""
        key = (sandbox_id, node_id)
        with self._lock:
            if not self._alive:
                raise ProError('eNSP Pro 通道未启动，无法打开控制台')
            q = self._queues.get(key)
            if q is None:
                q = queue.Queue()
                self._queues[key] = q
                self._sub_id += 1
                self._sub_ids[key] = f'sub-{self._sub_id}'
                self.send_raw(f'SUBSCRIBE\nid:{self._sub_ids[key]}\n'
                              f'destination:{console_topic(sandbox_id, node_id)}\n\n{NUL}')
            self.send(f'/console/connect/{sandbox_id}/{node_id}')
        return q

    def close_console(self, sandbox_id: int, node_id: int):
        """退订并关闭某台设备的控制台（可重复调用）。

        退订必须真的发出去：同一个 destination 订阅两次就是两个订阅，真 broker
        会各投一份，而两份都路由到同一个 (sbx, node) 队列 —— 于是 `close_console()`
        之后重开（Task 5 的 `ProConsole.close()` 再重连正是这条路径）的控制台会把
        每个字符收到两遍。
        """
        key = (sandbox_id, node_id)
        with self._lock:
            if self._queues.pop(key, None) is None:
                return
            sub_id = self._sub_ids.pop(key, None)
            if sub_id is not None:
                self.send_raw(f'UNSUBSCRIBE\nid:{sub_id}\n\n{NUL}')
            self.send(f'/console/close/{sandbox_id}/{node_id}')

    # ---------- 后台线程 ----------

    def _reader_loop(self, generation: int):
        """读线程：收原始字节 → 解析 SockJS/STOMP → 分发到各控制台队列。

        超时用 `select` 给，socket 始终是阻塞的（见类文档）：旧实现走
        `sock.settimeout(1.0)` + `recv()`，在 Windows 上等于把这条被读写两个线程
        共用的 fd 设成非阻塞 —— 真机 2026-09-19 的三轮验收里，命令输出出现
        `---- More ----`（命令线程正在往同一个 socket 写空格翻页）时读线程必抛
        `BlockingIOError: [WinError 10035]`，被 `except OSError: break` 当成致命
        故障，整条通道与所有控制台订阅一起作废，之后每条命令都报"通道已断开"。

        退出原因一律记账（见 `reason`/`abnormal`）。旧实现在"receive_data 抛异常"
        与"读到流结束"两条路径上都是静默 `break`：真机 2026-09-19 的 bad run
        （connect 空转 20s，紧接着控制台又完全可用）在 logs/app.log 里查不到任何
        线索，正是因为这里什么都没留下。
        """
        sock = self._sock                   # 本地引用：close() 会把 self._sock 置空
        closing = False
        reason = '收到停止信号'
        abnormal = False
        last = b''                          # 最近收到的原始字节（诊断用）
        while not self._stop.is_set() and not closing:
            try:
                ready, _, _ = select.select([sock], [], [], self.READ_SELECT_TIMEOUT)
            except InterruptedError:
                continue
            except (OSError, ValueError) as e:
                if self._stop.is_set():
                    reason = '收到停止信号（socket 已被 close() 关掉）'
                else:
                    reason = f'socket 等待可读失败：{type(e).__name__}: {e}'
                    abnormal = True
                break
            if not ready:
                continue                    # 一个节拍没数据：回到循环顶看停止信号
            try:
                data = sock.recv(65536)
            except (BlockingIOError, InterruptedError) as e:
                # 瞬时、可重试：fd 被写线程动过之后偶发"暂时没数据"，数据随后就到。
                # 这绝不是通道故障 —— 一次误判就杀掉整条通道与所有控制台订阅。
                log.debug('eNSP Pro 通道读线程瞬时读取失败（原样重试）：%s', e)
                continue
            except (socket.timeout, TimeoutError):
                continue
            except OSError as e:
                if self._stop.is_set():
                    reason = '收到停止信号（socket 已被 close() 关掉）'
                else:
                    reason = f'socket 读失败：{type(e).__name__}: {e}'
                    abnormal = True
                break
            if not data:
                reason = 'socket 读到空（对端关闭了 TCP）'
                abnormal = True
                break
            last = (last + data)[-256:]
            try:
                self._ws.receive_data(data)
            except Exception as e:
                reason = f'wsproto 解析失败：{type(e).__name__}: {e}'
                abnormal = True
                break
            for ev in self._ws.events():
                if isinstance(ev, TextMessage):
                    if ev.data.startswith('c'):
                        reason = f'服务端 SockJS 关闭帧（{ev.data[:40]!r}）'
                    closing = self._on_sockjs(ev.data)
                elif isinstance(ev, CloseConnection):
                    reason = f'服务端 WS Close 帧（code={ev.code}）'
                    closing = True
                if closing:
                    break
        with self._lock:
            if generation != self._generation:
                # 重连后残留的旧线程：不得动新通道的状态（也无须告警）。
                # 代际复核必须与下面的状态写入同锁：start() 的代际自增也在 _lock 内，
                # 复核与写入之间一旦让出线程，旧线程会把刚建好的新通道打死
                # （_alive=False、_stop.set()、清空新队列）。
                log.debug('eNSP Pro 旧读线程退出（代际 %d，当前 %d）：%s',
                          generation, self._generation, reason)
                return
            self._alive = False
            self._stop.set()
            count = len(self._queues)
            self._queues.clear()
            self._sub_ids.clear()
        self._close_socket()   # 通道已死，fd 不留给 GC 引用计数兜底回收
        if abnormal:
            log.warning('eNSP Pro 通道读线程异常退出：%s（最后收到 %r，'
                        '%d 个控制台订阅作废）', reason, last, count)
        else:
            log.info('eNSP Pro 通道读线程结束：%s（%d 个控制台订阅作废）', reason, count)

    @staticmethod
    def _sockjs_frames(raw: str):
        """拆 SockJS 数据帧 `a[...]` → STOMP 帧列表；心跳/打开/关闭帧返回空。"""
        if not raw.startswith('a'):
            return []
        try:
            return json.loads(raw[1:])
        except ValueError:
            log.warning('eNSP Pro 通道收到无法解析的 SockJS 帧：%r', raw[:200])
            return []

    def _on_sockjs(self, raw: str) -> bool:
        """处理一条 SockJS 帧；返回 True 表示服务端宣告通道关闭。"""
        if raw.startswith('c'):
            return True
        for frame in self._sockjs_frames(raw):
            self._on_stomp(frame)
        return False

    def _on_stomp(self, frame: str):
        if frame.startswith('MESSAGE'):
            head, _, body = frame.partition('\n\n')
            dest = ''
            for line in head.split('\n')[1:]:
                if line.lower().startswith('destination:'):
                    dest = line.split(':', 1)[1].strip()
            key = self._console_key(dest)
            if key is not None:
                q = self._queues.get(key)
                if q is not None:
                    q.put(body.rstrip(NUL))
        elif frame.startswith('ERROR'):
            log.warning('eNSP Pro 通道返回 ERROR：%s', frame[:300])

    @staticmethod
    def _console_key(destination: str):
        """`/user/topic/console/message/{sbx}/{node}` → (sbx, node)；别的主题返回 None。"""
        prefix = '/user/topic/console/message/'
        if not destination.startswith(prefix):
            return None
        sbx, _, node = destination[len(prefix):].partition('/')
        try:
            return int(sbx), int(node)
        except ValueError:
            return None

    def _heartbeat_loop(self):
        """定期给每个已打开的控制台发心跳，否则真机会因空闲超时踢掉控制台。

        发送失败**绝不能退出循环**：线程一退，`is_alive()` 仍是 True、控制台仍登记着，
        没有任何人会发现问题，而保活已经停了——真机会因空闲超时踢掉控制台
        （用户看到的现象是命令发出去、回显永远不来）。一次瞬时写失败（或对端窗口满
        导致的阻塞）只是这一拍没发出去，下一拍照常发。只有通道确实已经关闭
        （读线程收摊、`is_alive()` 为 False，此时 `send` 必定抛错且不会自愈）才退出。
        """
        consecutive_failures = 0
        while not self._stop.wait(self.heartbeat_seconds):
            with self._lock:
                open_consoles = list(self._queues)
            for (sbx, node) in open_consoles:
                try:
                    self.send(f'/console/heartbeat/{sbx}/{node}')
                    consecutive_failures = 0
                except Exception as e:
                    consecutive_failures += 1
                    log.warning('eNSP Pro 心跳发送失败（%s/%s，连续 %d 次）：%s',
                                sbx, node, consecutive_failures, e)
            if consecutive_failures and not self.is_alive():
                log.info('eNSP Pro 通道已关闭，心跳线程退出')
                return

    # ---------- 状态与关闭 ----------

    def is_alive(self) -> bool:
        return self._alive

    def close(self):
        """关掉通道：先关掉所有控制台，再断连接、回收线程。可重复调用。

        不用逐个发 UNSUBSCRIBE：订阅随 STOMP 会话一起消失，会话又随连接关闭。
        """
        with self._lock:
            keys = list(self._queues)
            self._queues.clear()
            self._sub_ids.clear()
        for (sbx, node) in keys:
            try:
                self.send(f'/console/close/{sbx}/{node}')
            except Exception:
                pass
        self._stop.set()
        self._alive = False
        self._close_socket()
        for worker in (self._reader, self._heartbeat):
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=2.0)
        self._reader = self._heartbeat = None


class ProConsole(VrpConnection):
    """eNSP Pro 沙箱里一台设备的控制台：把 STOMP 消息通道冒充成一条 Telnet 通道。

    More 翻页、提示符判定、交互应答、Ctrl+C 全部继承自 `VrpConnection`，
    这里只实现 4 个传输钩子与 connect()/close()。
    """

    CONNECT_TIMEOUT = 20.0        # connect() 的总预算
    CONNECT_ATTEMPTS = 2          # 第一次开控制台等不到提示符就关掉重开一次（见 connect）
    MAX_NUDGES = 2                # 单次开控制台最多补几次回车：设备只回显回车时防忙循环
    LOGIN_SILENCE_TIMEOUT = 5.0   # 设备停在密码提示上不吭声：等这么久就收工（绝不补空回车）
    PROMPT_WINDOW = 256           # 提示符判定窗口（字节）
    TAIL_LOG = 200                # 放弃时打进日志的尾部字节数

    # 通道按 UTF-8 传输（基类默认 GBK 是 Telnet 控制台的编码）：基类发来的
    # 命令字节按 UTF-8 解回文本，编码错的话中文命令会变成乱码字符发出去
    _cmd_encoding = 'utf-8'

    def __init__(self, session: ProSession, sandbox_id: int, node_id: int,
                 name: str = '', password: str = None):
        super().__init__()
        self.session = session
        self.sandbox_id = sandbox_id
        self.node_id = node_id
        self.name = name or f'{sandbox_id}/{node_id}'
        self.password = password if password is not None else get_pro().get('console_password')
        self.queue = None
        self._closed = False
        self._pending = b''         # 静默确认时抢出来的数据，下一次 _read_chunk 原样交回
        self._reset_logged = False  # 通道失效的告警只打一次（_read_chunk 会被轮询）

    # ---------- 传输钩子 ----------

    def _raw_write(self, data: bytes):
        if self._closed or self.queue is None:
            raise ConnectionResetError(f'设备 {self.name} 的控制台未打开')
        if not self.session.is_alive():
            raise ConnectionResetError(f'设备 {self.name} 的 eNSP Pro 通道已断开')
        # 设备终端按字符收键：解码成文本原样发（\r 是回车，\x03 是 Ctrl+C）。
        # 必须按 UTF-8 解：基类按 _cmd_encoding（本类为 utf-8）把命令编码成字节，
        # 按 latin-1/gbk 解会把 '测试' 变成乱码字符发给设备。
        try:
            self.session.send(f'/console/message/{self.sandbox_id}/{self.node_id}',
                              data.decode('utf-8', errors='replace'))
        except ProError as e:
            # 通道在写入的瞬间断开：翻成 OSError，app 层才会走自动重连
            # （ProError 不是 OSError 子类，落进通用错误分支就再也不会重连）。
            raise ConnectionResetError(
                f'设备 {self.name} 的 eNSP Pro 通道已断开：{e}') from e

    def _warn_once(self, why: str):
        """通道失效的原因只告警一次：`_read_chunk` 在读循环里会被反复调用。

        没有这行日志时，"控制台未打开"与"通道读线程已退出"在真机上完全无法区分
        （两者都只是抛 ConnectionResetError，日志里一个字都没有）。
        """
        if self._reset_logged:
            return
        self._reset_logged = True
        log.warning('Pro 控制台 %s 读失败：%s', self.name, why)

    def _read_chunk(self, timeout: float):
        """从该控制台的接收队列取一段数据（等价 Telnet 的 socket 读）。

        返回 None 表示本次超时无数据；通道故障抛 OSError（ConnectionResetError），
        由业务层走断线重连，绝不静默返回空。

        交回基类的必须是 GBK 字节：`VrpConnection._send_cmd` 收尾是
        `data.decode('gbk', errors='replace')`（老 eNSP 的控制台是 GBK 字节流）。
        控制台队列里是 Python str（已是正确文本），故这里编回 GBK 让基类解出原文。
        """
        if self._closed or self.queue is None:
            self._warn_once('控制台未打开或已 close()')
            raise ConnectionResetError(f'设备 {self.name} 的控制台未打开')
        if not self.session.is_alive():
            self._warn_once('eNSP Pro 通道读线程已退出（is_alive=False），订阅已作废')
            raise ConnectionResetError('eNSP Pro 通道已断开')
        if self._pending:
            pending, self._pending = self._pending, b''
            return pending
        try:
            text = self.queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if not text:
            return None      # 空消息按"本轮无数据"处理：基类把 b'' 当"传输已关闭"
        return text.encode('gbk', errors='replace')

    def _quiet_confirmed(self) -> bool:
        """队列暂空即安静（对应 Telnet 的 select 静默判定）。

        抢出来的那一段不丢：存回 `_pending` 交给下一次 `_read_chunk`。
        直接丢弃会吃掉设备紧接着发来的输出 —— 快设备上两块数据连着到时，
        刚读到的"疑似提示符"其实是输出中间的一行，丢掉一块就会截断命令回显。
        """
        if self._pending:
            return False
        try:
            text = self.queue.get_nowait()
        except queue.Empty:
            return True
        self._pending += text.encode('gbk', errors='replace')
        return False

    def _transport_alive(self) -> bool:
        return (not self._closed) and self.queue is not None and self.session.is_alive()

    # ---------- 连接建立 ----------

    @staticmethod
    def _silent_window(data: bytes, window: int = 96) -> bytes:
        """设备安静下来时的尾部窗口：先剥掉尾部空白，再取最后 window 字节。

        真机把提示符和 CRLF 连着发是常态（回车回显 `\\r\\n<HUAWEI>\\r\\n`），而
        `_PROMPT_RE` 的 `$` 只在"提示符正好收尾（至多一个 \\n）"时命中 —— 拿没剥过
        空白的尾部去匹配，就会把"设备早就说了提示符"判成"还没等到提示符"。真机
        2026-09-19 的 bad run 正是这个签名：补回车 6 次、收到 1100 字节，最后还是
        没认出提示符，而紧接着的命令全都跑得通。
        """
        return data.rstrip(b' \t\r\n\x00')[-window:]

    def _has_prompt(self, data: bytes) -> bool:
        """末尾窗口里是否已经出现提示符（容忍尾部空白，窗口比 96 字节宽）。"""
        return bool(data) and bool(
            _PROMPT_RE.search(self._silent_window(data, self.PROMPT_WINDOW)))

    def connect(self):
        """打开控制台并等到 VRP 提示符，返回整段 banner 文本。

        真机（2026-09-19 实测）上控制台打开后设备先说话、然后停在
        'Please Press ENTER.'：不补一次回车就永远等不到提示符，首次开控制台与
        关掉重开都一样。所以只要输出安静下来还没有提示符，就补一次回车。
        首次设置的 'Enter Password' / 'Confirm Password'、登录密码 'Password:'、
        空闲超时的 'press any key to reconnect' 都在这里自动应答。

        一次开控制台等不到提示符时会关掉重开一次再试（共 CONNECT_ATTEMPTS 次）：
        真机的 bad run 里控制台本身是好的（紧接着的命令全跑得通），只有 connect()
        收不到东西 —— 上一次会话被硬杀（进程被杀、没发 /console/close）后控制台
        绑定残留在旧通道上正是这个形态，重开一次即可救回（真机 Run C：0 字节、
        20.18s 后报"设备未开机"，紧接着 send_cmd 就成功）。两次都拿不到才收工：
        有输出就把已收内容交回上层，一个字节都没有才报 DeviceNotReadyError。

        唯一的例外是设备自己回 `Device ... is not running`（= 没在 eNSP Pro 里点
        开机）：这条路径上控制台是通的、输出也收得到，所以以前会把这段报错当
        banner 交回去 —— 用户看到"已连接"，之后每条命令都是假的成功。现在只要
        在拿到提示符之前看到这句话就直接报 DeviceNotReadyError，不再重开重试、
        也不把已收内容交回。
        """
        self.session.start()            # 通道没建/已断时在这里重建
        self._closed = False
        deadline = time.time() + self.CONNECT_TIMEOUT
        received = b''
        nudges = 0
        for attempt in range(1, self.CONNECT_ATTEMPTS + 1):
            data, got_prompt, sent = self._open_and_wait(deadline)
            received += data
            nudges += sent
            if got_prompt:
                # 返回两次尝试累加的内容：真机上第一次尝试常常只收到残留在旧通道
                # 上的片段，留着它对现场判断有用（调用方只看有没有提示符）。
                return received.decode('gbk', errors='replace')
            if _DEVICE_NOT_RUNNING_RE.search(received):
                # 设备自己在说"没在运行"：这不是 banner，是设备侧的拒绝话术，
                # 绝不能交回上层（交回去 = 报连接成功，之后命令全是假的成功）。
                # 也绝不重开控制台重试：设备没开机，重开多少次都是同一句。
                raise DeviceNotReadyError(
                    f'设备 {self.name} 未在运行（eNSP Pro 返回 “'
                    f'{_not_running_tail(received)}”），请先在 eNSP Pro 里点开机再连接')
            if attempt >= self.CONNECT_ATTEMPTS or time.time() >= deadline:
                break
            log.warning('Pro 控制台 %s 第 %d 次开控制台没等到提示符'
                        '（收到 %d 字节、补回车 %d 次，最后 %d 字节：%r），关掉重开一次再试',
                        self.name, attempt, len(data), sent, self.TAIL_LOG,
                        data[-self.TAIL_LOG:])
            self._reopen()

        if received:
            # 有输出但没等到提示符：把已收到的内容返回，交由上层的命令超时逻辑处理。
            # 尾部原文与补回车次数必须进日志，否则"设备没说话"和"设备说了但提示符
            # 没被认出来"这两种完全不同的故障在现场无从区分。
            log.warning('Pro 控制台 %s %d 次尝试后仍未出现提示符'
                        '（共收到 %d 字节、补回车 %d 次，最后 %d 字节：%r），交回已收内容',
                        self.name, attempt, len(received), nudges, self.TAIL_LOG,
                        received[-self.TAIL_LOG:])
            return received.decode('gbk', errors='replace')
        raise DeviceNotReadyError(
            f'设备 {self.name} 无任何输出（已重开 {attempt - 1} 次控制台），'
            f'可能未开机或控制台未接上')

    def _send_password(self):
        """应答一次控制台密码：前置校验（密码没配好就给出可操作报错）+ 明文写入。"""
        self._require_password()
        self._raw_write(f'{self.password}\r'.encode())

    def _open_and_wait(self, deadline: float):
        """打开一次控制台并等到提示符。

        返回 (本次收到的字节, 是否已到提示符, 补回车次数)。
        「输出安静 + 已补过回车」就收工返回、不空等到 deadline：一台能用的控制台
        不该让用户等满 CONNECT_TIMEOUT（真机 bad run 就是这么烧掉 20 秒的）。
        """
        self.queue = self.session.open_console(self.sandbox_id, self.node_id)
        self._pending = b''
        self._reset_logged = False
        self.session.send(f'/console/heartbeat/{self.sandbox_id}/{self.node_id}')

        data = b''
        nudges = 0
        last_recv = time.time()
        nudged_at = None            # 补回车时已收到的字节数（None=还没补过）
        reconnect_pressed = False
        answered_login = False      # 已应答 "Enter Password" / "Login authentication Password"
        answered_confirm = False    # 已应答 "Confirm Password"

        while time.time() < deadline:
            chunk = self._read_chunk(CMD_RECV_TIMEOUT)
            if not chunk:
                if time.time() - last_recv <= IDLE_THRESHOLD:
                    continue
                if _LOGIN_PROMPT_RE.search(self._silent_window(data)):
                    # 设备在等密码 / 正在核对密码：空回车会被当成密码吃掉，只能干等。
                    # 密码提示在收到它的那一块里就已经答过（见下面两个分支），所以
                    # 这里等 LOGIN_SILENCE_TIMEOUT 还没动静就收工，别把 20s 烧完。
                    if time.time() - last_recv > self.LOGIN_SILENCE_TIMEOUT:
                        return data, False, nudges
                    continue
                # 输出安静下来了。真机形态正是这样：设备说完 banner 就停在
                # 'Please Press ENTER.' 一声不吭，不按键永远不会出现提示符 ——
                # 所以"有输出但安静"也要补回车，不能直接收工（收工的话调用方会把
                # 命令写进一台还停在 Please Press ENTER. 的设备：回车被当成"按任意
                # 键"吃掉，命令正文全喂给了随后的 'Password:' 提示）。
                if nudges < self.MAX_NUDGES and nudged_at != len(data):
                    nudged_at = len(data)   # 同一段输出只补一次，避免空转
                    nudges += 1
                    log.info('Pro 控制台 %s 输出已安静但无提示符，补发一次回车（第 %d 次）',
                             self.name, nudges)
                    self._raw_write(b'\r')
                    continue
                return data, False, nudges   # 补过回车还是安静：这一轮到此为止

            data += chunk
            last_recv = time.time()
            new = chunk.decode('gbk', errors='replace')   # 只看新到的数据
            tail = data[-200:]

            if self._has_prompt(data) and self._quiet_confirmed():
                log.info('Pro 控制台 %s 就绪（banner %d 字节，补回车 %d 次）',
                         self.name, len(data), nudges)
                return data, True, nudges

            if b'press any key to reconnect' in tail and not reconnect_pressed:
                reconnect_pressed = True
                log.info('Pro 控制台 %s 空闲超时，按键恢复', self.name)
                self._raw_write(b'\r')
                continue

            # 首次开控制台要求设置登录密码（设一次长期有效）；已设过则直接要登录密码。
            # 交互提示只在新到的数据里匹配：否则旧提示留在累积缓冲里会被反复命中。
            if 'Confirm Password' in new:
                if not answered_confirm:
                    self._send_password()
                    answered_confirm = True
                continue

            if _LOGIN_PROMPT_RE.search(chunk):
                if answered_login:      # 给过密码还再问一次 = 密码不对
                    raise ProError(f'设备 {self.name} 控制台的密码不正确，'
                                   f'请检查设置里的"控制台密码"。')
                self._send_password()
                answered_login = True
                continue
        return data, False, nudges

    # ---------- 发命令前先唤醒沉睡的控制台 ----------

    def _send_cmd(self, cmd, timeout=10):
        """发命令前先确认控制台醒着（见 `_ensure_awake`）。

        必须在这里做而不是在 `_raw_write` 里：翻页的空格、密码应答也走 `_raw_write`，
        在那里判断会把一次唤醒插到命令中间。`_send_cmd` 是基类持锁后的内部入口，
        唤醒与命令因此在同一把锁下串行，不会被别的命令插队。
        """
        self._ensure_awake()
        return super()._send_cmd(cmd, timeout=timeout)

    def _send_interactive_cmd(self, cmd, interactions, timeout=30):
        self._ensure_awake()
        return super()._send_interactive_cmd(cmd, interactions, timeout=timeout)

    def _drain_queued(self) -> bytes:
        """把当前已排队的输出一次性取空（非阻塞）。空队列返回 b''。"""
        out = b''
        if self._pending:
            out, self._pending = self._pending, b''
        while True:
            try:
                text = self.queue.get_nowait()
            except queue.Empty:
                return out
            if text:
                out += text.encode('gbk', errors='replace')

    def _ensure_awake(self):
        """控制台闲置挂起时先按一次键，再让调用方发命令。

        真机现象（2026-09-20）：控制台闲置几分钟后设备会喊一句
        `Please Press ENTER.` / `press any key to reconnect` 并**把接下来的第一个
        字节当成"按任意键"吃掉** —— 于是下一条命令变成半截乱码，AI 看到的是
        "命令没反应"或莫名的报错。这里在命令之前补一次回车并等提示符回来。

        只处理"已经喊过话"的情况（队列里有挂起横幅）；队列为空时不动任何字节，
        正常命令的时序完全不受影响。唤醒横幅本身不属于任何命令的输出，丢弃。
        """
        if self._closed or self.queue is None:
            return
        drained = self._drain_queued()
        if not drained:
            return
        if not _IDLE_SUSPEND_RE.search(drained[-400:]):
            # 与本次命令无关的残留输出：原样放回，交给正常的读循环
            self._pending = drained + self._pending
            return

        log.info('Pro 控制台 %s 处于闲置挂起状态，先按键唤醒', self.name)
        password_sent = False
        for _attempt in range(3):
            self._raw_write(b'\r')
            buf = b''
            deadline = time.time() + 8
            while time.time() < deadline:
                chunk = self._read_chunk(CMD_RECV_TIMEOUT)
                if not chunk:
                    if buf and self._has_prompt(buf):
                        self._discard_wake_noise()
                        return
                    continue
                buf += chunk
                if _IDLE_SUSPEND_RE.search(buf[-400:]):
                    break                       # 设备又喊了一次：再按一下
                # 只在新到的那一段里找密码提示，且整个唤醒过程只答一次：
                # 拿累积缓冲反复匹配会把同一句 `Password:` 命中多次，重复发出的明文密码
                # 落到提示符上就成了"未识别的命令"（真机 2026-09-20 实测踩到）。
                if not password_sent and _LOGIN_PROMPT_RE.search(chunk):
                    password_sent = True
                    self._send_password()
                    log.info('Pro 控制台 %s 唤醒后要求重新登录，已应答密码', self.name)
                if self._has_prompt(buf):
                    self._discard_wake_noise()
                    log.info('Pro 控制台 %s 已唤醒', self.name)
                    return
        log.warning('Pro 控制台 %s 唤醒后仍未见提示符，按原样继续（尾部 %r）',
                    self.name, buf[-120:])

    def _discard_wake_noise(self):
        """唤醒阶段的输出全部丢掉：它不属于任何命令的回显。

        不丢的话这段（含密码提示、VTY 提示、登录时间）会留在队列里，被下一条命令
        当成自己的回显读走 —— 真机上表现为"命令回显里冒出上一轮的密码/报错"。
        """
        self._drain_queued()

    def _reopen(self):
        """关掉再重开一次控制台：清掉可能残留在旧通道上的绑定。

        `close_console()` 会真的发 UNSUBSCRIBE + /console/close（不退订的话重开后
        每个字符会收两份），随后下一次 `open_console()` 重新订阅并重发
        /console/connect。
        """
        self.queue = None               # 旧队列作废：重开前不得再读它
        try:
            self.session.close_console(self.sandbox_id, self.node_id)
        except Exception as e:          # 通道半死时关不掉：不能让它盖住主流程
            log.warning('Pro 控制台 %s 重开前关闭失败：%s', self.name, e)

    def _require_password(self):
        if not self.password:
            raise ProError(f'设备 {self.name} 的控制台要求登录密码，但配置里没有。'
                           f'请在设置里填写"控制台密码"。')

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.queue is None:
            # 这条实例从未成功 open_console()（connect() 没跑、或在开控制台之前就
            # 失败了）：它在会话上没有持有任何订阅，不能调 session.close_console()。
            # close_console() 按 (sbx, node) 无条件摘掉队列并退订，会把另一个
            # ProConsole（并发胜出 / 占先的那条）正在用的订阅一起拆掉，设备随后表现
            # 为「假活」：is_alive 仍为 True、devices 里登记着，命令却只有超时。
            return
        try:
            self.session.close_console(self.sandbox_id, self.node_id)
        except Exception as e:
            log.debug('关闭 Pro 控制台 %s 失败：%s', self.name, e)
