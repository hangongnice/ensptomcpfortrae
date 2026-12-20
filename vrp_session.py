"""VRP 会话层：与传输方式无关的华为设备 CLI 语义。

TelnetConnection（本地端口直连，老 eNSP）与 ProConsole（eNSP Pro 沙箱控制台）
共享本模块的 More 翻页、提示符判定、交互应答、Ctrl+C 中断逻辑。
子类只需实现 4 个传输钩子与 connect()/close()。
"""
import logging
import os
import re
import select
import socket
import sys
import threading
import time

# 本模块不自己开日志文件：logsetup 的约定是「一个日志文件只由一个进程入口持有」。
# 这里若再 setup_logging('ensp.vrp', 'app.log')，同一进程里就出现两个
# RotatingFileHandler 指向 app.log —— 文件一过 2MB，Windows 上 os.rename 抛
# PermissionError[WinError 32]，此后每条日志都往 stderr 刷一次 '--- Logging error ---',
# 且 app.log 永不轮转（backupCount 失效、无限增长）。
# 由进程入口（app.py）导入后调用 set_logger() 注入自己的 logger；
# 命令日志仍与入口一起落在 app.log（README 里就是这么写的）。
log = logging.getLogger('ensp.vrp')
if not log.handlers:  # 无入口注入时兜底：只写 stderr，不碰任何日志文件
    log.setLevel(os.environ.get('ENSP_LOG_LEVEL', 'INFO').upper())
    _stderr_handler = logging.StreamHandler(sys.stderr)
    _stderr_handler.setFormatter(
        logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))
    log.addHandler(_stderr_handler)


def set_logger(logger):
    """由进程入口注入日志器，避免本模块自行打开第二个指向同一文件的 handler。"""
    global log
    log = logger


# 凭据来源由 app.py 注册，见 set_credentials_provider()。
_credentials_provider = None


def set_credentials_provider(provider):
    """由 app.py 注册凭据来源（无参函数，返回 data/credentials.json 解析出的 dict）。

    不能写成 `from app import device_credentials`：项目用 `python app.py`
    （start.bat 亦然）启动，此时 app.py 的模块名是 '__main__'，函数内导入会把
    整个 app.py 再执行一遍 —— 第二个 Flask app / SocketIO、路由与 socketio
    处理器重复注册、atexit 重复登记、data/*.json 再读一次，且拿到的是那份
    复制模块里的对象，与 '__main__' 里的活对象不是同一份。
    """
    global _credentials_provider
    _credentials_provider = provider


def get_credentials():
    """当前凭据表；入口未注册（独立使用本模块）时返回空表。"""
    return _credentials_provider() if _credentials_provider is not None else {}


# --- socket timeout constants ---
CONNECT_TIMEOUT = 0.5
BANNER_RECV_TIMEOUT = 0.25
CMD_RECV_TIMEOUT = 0.3
# 无提示符时的"输出结束"判据。原为 0.6s：防火墙 / AC 这类慢设备输出中途停顿
# 超过 0.6s 就会被误判为结束、长输出被截断，故放宽到 1.2s。
# 正常命令收到提示符即提前返回，不受此值影响。
IDLE_THRESHOLD = 1.2
# 见到疑似提示符后，再静默观察这么久；期间若又有数据到来，说明刚才那个不是提示符
# （如版本标记行 [V200R003C00]、交互提示 [Y/N]），继续读取。
PROMPT_CONFIRM_DELAY = 0.15

# VRP 提示符独占一行且位于输出末尾时视为命令结束：<SW> 或 [SW-GigabitEthernet0/0/1]。
# 命中即可提前返回，不必等 IDLE_THRESHOLD。
# 双机热备的防火墙提示符带 HRP 前缀（HRP_M<FW01> / HRP_S<FW01>），一并识别。
#
# 方括号里并不一定是提示符，以下两类必须排除，否则命令输出会被腰斩，
# 残留数据留到下一次调用才被读出（表现为"拿到的是上一条命令的结果"）：
#   [V200R003C00] / [V200R007C10SPC300] —— 设备回显开头的版本标记行
#   [Y/N] / [confirm] / [yes/no]        —— 交互确认提示，不是命令结束
# 字符类放宽到 \x80-\xff：sysname 为中文时提示符是 GBK 高位字节（如 <华为>），
# bytes 模式下 \w 只匹配 ASCII，不含高位字节会导致 connect() 验证失败、
# _send_cmd 也收不到提示符提前返回（退化为每条命令多等一个 IDLE_THRESHOLD）。
# CE 系列交换机进系统视图后提示符带 ~ 前缀（[~HUAWEI]），字符类必须收下它，
# 否则 send_config 认为「进入系统视图失败」、命令提示符匹配不到（2026-09-20 真机踩坑）
_PROMPT_CHARS_B = rb'[\w\x80-\xff.~/-]{1,48}'
_NOT_PROMPT_B = rb'(?!(?:V\d+R\d+|Y/N|y/n|yes/no|YES/NO|confirm|Confirm))'
_HRP_PREFIX_B = rb'(?:(?:HRP|hrp)_[MSms])?'
_PROMPT_BODY_B = rb'(?:<' + _PROMPT_CHARS_B + rb'>|\[' + _NOT_PROMPT_B + _PROMPT_CHARS_B + rb'\])'
_PROMPT_RE = re.compile(rb'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_B + _PROMPT_BODY_B + rb'[ \t]*$')

# 控制台登录提示：USG 类防火墙连上后不直接给 VRP 提示符，而是先要 Username/Password。
_LOGIN_PROMPT_RE = re.compile(rb'(?:Username|Password|Login)\s*:', re.IGNORECASE)

# 提示符形态判别：用于 send_config 判断当前处于用户视图还是配置视图。
_HRP_PREFIX_S = r'(?:(?:HRP|hrp)_[MSms])?'
_NOT_PROMPT_S = r'(?!(?:V\d+R\d+|Y/N|y/n|yes/no|YES/NO|confirm|Confirm))'
_USER_PROMPT_RE = re.compile(r'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_S + r'<[\w./-]{1,48}>[ \t]*$')
_CONFIG_PROMPT_RE = re.compile(r'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_S + r'\[' + _NOT_PROMPT_S + r'[\w.~/-]{1,48}\][ \t]*$')

_MAX_OUTPUT_BYTES = 10 * 1024 * 1024


def _clamp_pager_limit(raw, default=500, lo=50, hi=5000):
    try:
        return max(lo, min(hi, int(raw)))
    except (TypeError, ValueError):
        return default


MAX_PAGER_PAGES = _clamp_pager_limit(os.environ.get('ENSP_MAX_PAGER_PAGES'))


class CommandOutcomeUnknown(Exception):
    def __init__(self, reason, output=''):
        self.reason = reason
        self.output = output
        super().__init__(f'命令结果未确认（{reason}），请检查设备后再操作')


class VrpConnection:
    """统一网络设备 CLI 会话基类。子类实现 4 个传输钩子与 connect()/close()。"""

    # 命令/应答的编码：发送与 trigger 匹配必须与回显解码（默认 GBK）
    # 用同一套，否则 classic Telnet 下含中文的命令（如 `sysname 华为`）必然乱码、
    # 非 ASCII trigger 永远命不中。ProConsole、直连 SSH 用 UTF-8，串口按设备选择。
    _cmd_encoding = 'gbk'
    line_end = b'\r\n'
    pagers = (b'---- More ----', b'---- more ----')
    # True 时要求必须收到提示符才算命令完成，否则抛 CommandOutcomeUnknown（工作台主服务启用）。
    strict_prompt = False

    def __init__(self):
        self._io_lock = threading.Lock()

    # ---------- 传输钩子（子类实现） ----------

    def _waiting_question(self, data):
        return None

    def _encode_cli(self, text):
        return text.encode(self._cmd_encoding, errors='replace')

    def _raw_write(self, data: bytes):
        """把原始字节写到设备输入端。"""
        raise NotImplementedError

    def _read_chunk(self, timeout: float):
        """读一段数据。

        返回 b'' 表示传输已关闭；返回 None 表示本次超时无数据；
        连接故障抛 OSError。
        """
        raise NotImplementedError

    def _quiet_confirmed(self) -> bool:
        """疑似提示符之后是否确实安静了。

        版本标记行 [V200R003C00]、交互提示 [Y/N] 这类内容会骗过提示符正则，
        多等一小会儿确认没有后续数据，才不会把命令输出腰斩。
        """
        raise NotImplementedError

    def _transport_alive(self) -> bool:
        raise NotImplementedError

    def _has_prompt(self, data: bytes) -> bool:
        return bool(_PROMPT_RE.search(data[-96:]))

    def _decode(self, data: bytes) -> str:
        return data.decode('gbk', errors='replace')

    def _emit_chunk(self, chunk: bytes):
        """可选实时流钩子：工作台终端可覆盖以推送实时输出块。"""
        return None

    def _prepare_command_io(self):
        """命令发送后、进入读循环前的可选传输准备钩子。"""
        return None

    # ---------- 通用语义 ----------

    def send_cmd(self, cmd, timeout=10):
        """发送命令并读回显（含多厂商 More 翻页自动应答）。

        同一连接上的命令在此串行化：并发命令排队，不会在共享连接上交错。
        """
        with self._io_lock:
            return self._send_cmd(cmd, timeout=timeout)

    def send_interactive_cmd(self, cmd, interactions, timeout=30):
        """发送命令并按 interactions 应答交互提示。

        interactions: [(trigger_pattern, response)] 有序列表；
        当 trigger（大小写不敏感）出现在最近 500 字节输出中时发送对应应答。
        同时处理分页标记。
        """
        with self._io_lock:
            return self._send_interactive_cmd(cmd, interactions, timeout=timeout)

    def _send_cmd(self, cmd, timeout=10):
        start = time.monotonic()
        self._raw_write(self._encode_cli(cmd) + self.line_end)
        self._prepare_command_io()
        data = b''
        last_recv = start
        deadline = start + timeout
        more_count = 0
        answered_upto = 0  # 分页标记的应答水位，防止同一个 More 反复补空格
        end_reason = 'deadline'

        while time.monotonic() < deadline:
            wait = min(CMD_RECV_TIMEOUT, max(0.0, deadline - time.monotonic()))
            try:
                chunk = self._read_chunk(wait)
            except OSError:
                if self.strict_prompt:
                    log.info('命令结束: connection_lost（%d 字节, %.2fs）',
                             len(data), time.monotonic() - start)
                    raise CommandOutcomeUnknown('connection_lost', self._decode(data))
                raise
            if chunk is None:
                if not self.strict_prompt and time.monotonic() - last_recv > IDLE_THRESHOLD:
                    end_reason = 'idle'
                    break
                continue
            if chunk == b'':
                end_reason = 'socket_closed'
                break
            data += chunk
            last_recv = time.monotonic()
            self._emit_chunk(chunk)
            # 在已收数据里找分页标记：只看当前块的话，标记被切在两个数据块之间
            # 就会漏检。从上次应答水位（回退一个标记长度防跨界）往后扫，长输出下
            # 不必每收一块都回扫整个缓冲
            more_pos = max(data.rfind(marker, max(0, answered_upto - len(marker))) for marker in self.pagers)
            if more_pos >= answered_upto and more_count < MAX_PAGER_PAGES:
                answered_upto = len(data)
                self._raw_write(b' ')
                more_count += 1
                time.sleep(0.02)
            elif (kind := self._waiting_question(data)) and self._quiet_confirmed():
                end_reason = kind
                break
            elif self._has_prompt(data) and self._quiet_confirmed():
                end_reason = 'prompt'
                break  # 收到提示符且确认已安静，命令结束

            if len(data) > _MAX_OUTPUT_BYTES:
                end_reason = 'truncated'
                data += b'\n[Output truncated - exceeded 10MB]'
                break

        elapsed = time.monotonic() - start
        if self.strict_prompt:
            log.info('命令结束: %s（%d 字节, %d 次翻页, %.2fs）',
                     end_reason, len(data), more_count, elapsed)
        else:
            log.info('%r 结束: %s（%d 字节, %d 次翻页, %.2fs）',
                     cmd[:80], end_reason, len(data), more_count, elapsed)
        output = self._decode(data)
        if self.strict_prompt and end_reason != 'prompt':
            raise CommandOutcomeUnknown(end_reason, output)
        return output

    def _send_interactive_cmd(self, cmd, interactions, timeout=30):
        start = time.monotonic()
        self._raw_write(self._encode_cli(cmd) + self.line_end)
        self._prepare_command_io()
        data = b''
        last_recv = start
        deadline = start + timeout
        interaction_idx = 0
        more_count = 0
        answered_upto = 0
        end_reason = 'deadline'

        while time.monotonic() < deadline:
            wait = min(CMD_RECV_TIMEOUT, max(0.0, deadline - time.monotonic()))
            try:
                chunk = self._read_chunk(wait)
            except OSError:
                if self.strict_prompt:
                    raise CommandOutcomeUnknown('connection_lost', self._decode(data))
                raise
            if chunk is None:
                # 非严格模式：无待命交互且长时间没数据才算结束；有待命交互时继续等
                if (not self.strict_prompt
                        and time.monotonic() - last_recv > IDLE_THRESHOLD
                        and interaction_idx >= len(interactions)):
                    end_reason = 'idle'
                    break
                continue
            if chunk == b'':
                end_reason = 'socket_closed'
                break
            data += chunk
            last_recv = time.monotonic()
            self._emit_chunk(chunk)
            more_pos = max(data.rfind(marker, max(0, answered_upto - len(marker))) for marker in self.pagers)

            if more_pos >= answered_upto and more_count < MAX_PAGER_PAGES:
                answered_upto = len(data)
                self._raw_write(b' ')
                more_count += 1
                time.sleep(0.02)
                continue

            tail = data[-500:].lower()
            if interaction_idx < len(interactions):
                trigger, response = interactions[interaction_idx]
                trig_bytes = self._encode_cli(trigger).lower()
                if trig_bytes in tail:
                    resp_bytes = (self._encode_cli(response)
                                  if isinstance(response, str) else response)
                    self._raw_write(resp_bytes if resp_bytes.endswith((b'\n', b'\r'))
                                    else resp_bytes + self.line_end)
                    interaction_idx += 1
                    last_recv = time.monotonic()
                    time.sleep(0.1)
                    continue

            if (kind := self._waiting_question(data)) and self._quiet_confirmed():
                end_reason = kind
                break

            # 退出判据是"没有待命中的 trigger 了"，而不是"interactions 全部消费完"：
            # 实测部分 VRP 版本二次 save 时不弹 overwrite 确认，声明了却永不触发的
            # trigger 会让两条退出路径全部失效、循环空转到 deadline（save 固定 32s）。
            # trigger 必然出现在最终提示符之前，提示符已到且确认静默时，
            # 尾部窗口里没有待命 trigger 就说明命令确已结束。
            if interaction_idx < len(interactions):
                pending = any(self._encode_cli(t).lower() in tail
                              for t, _ in interactions[interaction_idx:])
            else:
                pending = False
            if (not pending
                    and self._has_prompt(data)
                    and self._quiet_confirmed()):
                end_reason = 'prompt'
                break  # 收到提示符且无待命交互，命令结束

            if len(data) > _MAX_OUTPUT_BYTES:
                end_reason = 'truncated'
                data += b'\n[Output truncated - exceeded 10MB]'
                break

        elapsed = time.monotonic() - start
        if self.strict_prompt:
            log.info('交互结束: %s, 命中 %d/%d 条应答（%d 字节, %d 次翻页, %.2fs）',
                     end_reason, interaction_idx, len(interactions), len(data),
                     more_count, elapsed)
        else:
            log.info('%r 交互结束: 命中 %d/%d 条应答（%d 字节, %d 次翻页, %.2fs）',
                     cmd[:80], interaction_idx, len(interactions), len(data),
                     more_count, elapsed)
        output = self._decode(data)
        if self.strict_prompt and end_reason != 'prompt':
            raise CommandOutcomeUnknown(end_reason, output)
        return output

    def send_break(self):
        """发送 Ctrl+C 中断设备上正在运行的命令。

        不等 _io_lock：正在执行的命令全程持锁（最长整个 timeout），排队等锁的
        break 只会在命令结束后才发出，起不到中断作用。写操作与读循环并发安全——
        正在跑的 _send_cmd 会收到 ^C 回显与提示符后自行返回；
        仅当恰好没有命令在跑时，才持锁补读一段回显。
        """
        if not self._transport_alive():
            raise ConnectionResetError('连接已关闭')
        self._raw_write(b'\x03')
        if not self._io_lock.acquire(blocking=False):
            return ''  # 有命令在跑：回显由那条命令自己的读循环消费
        try:
            time.sleep(0.1)
            try:
                chunk = self._read_chunk(BANNER_RECV_TIMEOUT)
            except Exception:
                return ''
            return self._decode(chunk or b'')
        finally:
            self._io_lock.release()

    def close(self):
        raise NotImplementedError


class TelnetConnection(VrpConnection):
    """老 eNSP：直连本机 Telnet 端口的设备控制台。"""

    def __init__(self, host, port):
        super().__init__()
        self.host = host
        self.port = port
        self.sock = None

    # ---------- 传输钩子 ----------

    def _raw_write(self, data: bytes):
        if not self.sock:
            raise ConnectionResetError('socket 已关闭')
        self.sock.send(data)

    def _read_chunk(self, timeout: float):
        r, _, _ = select.select([self.sock], [], [], timeout)
        if not r:
            return None
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            return None
        except OSError:
            raise  # 连接中断上抛，避免把截断输出当成功返回
        return chunk  # b'' 表示对端关闭

    def _quiet_confirmed(self) -> bool:
        r, _, _ = select.select([self.sock], [], [], PROMPT_CONFIRM_DELAY)
        return not r

    def _transport_alive(self) -> bool:
        return self.sock is not None

    # ---------- 连接建立 ----------

    def _read_for(self, seconds, idle=0.25):
        """持续读取回显：读满 seconds，或已收到数据后连续 idle 秒无新数据即提前返回。"""
        buf = b''
        start = time.time()
        last = start
        while True:
            now = time.time()
            if now - start >= seconds:
                break
            if buf and now - last >= idle:
                break
            try:
                self.sock.settimeout(max(0.01, min(0.25, seconds)))
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                last = time.time()
            except socket.timeout:
                continue
            except Exception:
                break
        return buf

    def _credentials(self):
        """按 host:port → port → default 的顺序取控制台登录凭据。

        返回 (命中的键, username, password)；取不到返回 None。
        键用于日志脱敏：只记用了哪条凭据，不记用户名密码原文。
        """
        credentials = get_credentials()
        for key in (f'{self.host}:{self.port}', str(self.port), 'default'):
            entry = credentials.get(key)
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
        """建立 Telnet 连接并返回初始 banner/提示符。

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

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
