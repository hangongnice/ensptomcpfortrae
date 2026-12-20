"""eNSP Pro 连接配置：模式选择与 Pro 接入参数（存 data/pro_config.json）。

- 文件缺失/损坏一律回退默认值，绝不让配置问题把服务拉不起来
- 旧版本文件缺少新增字段时用默认值补齐（深度合并，只补第 2 层）
"""
from credential_store import load_credentials, save_credentials
import copy
import json
import logging
import os
import sys
import threading

# 本模块不自行打开日志文件（见「全局约束」）：由入口 set_logger() 注入。
log = logging.getLogger('ensp.procfg')
if not log.handlers:
    log.setLevel(os.environ.get('ENSP_LOG_LEVEL', 'INFO').upper())
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))
    log.addHandler(_h)


def set_logger(logger):
    """由进程入口注入日志器。"""
    global log
    log = logger

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
CONFIG_FILE = os.path.join(DATA_DIR, 'pro_config.json')

MODES = ('classic', 'pro')

# pro 段允许通过 update_pro 修改的键（白名单，防止前端塞进任意字段）
PRO_KEYS = ('base_url', 'sandbox_id', 'console_password',
            'verify_tls', 'heartbeat_seconds', 'session_cookie')

DEFAULT_CONFIG = {
    'mode': 'pro',              # 兼容独立版文件格式；统一工作台按请求来源选择设备
    'pro': {
        'base_url': '',
        'sandbox_id': None,     # None=自动跟随"最近使用的沙箱"
        'console_password': '',
        'verify_tls': True,    # 可按已知自签平台的需要单独调整
        'heartbeat_seconds': 25,
        # 可选：直接使用浏览器里的会话票（__Host-SESSION 的值）。
        # 填了它就**不再自己登录**——离线版同一账号只允许一个会话，工具自己登录会把
        # 用户浏览器顶下线；复用同一张票则两边共存（2026-09-20 真机验证）。
        # 留空 = 工具自己登录（此时浏览器会被顶下线）。
        'session_cookie': '',
    },
}

# 可重入：save() 持锁写盘，set_mode/update_pro 的读-改-写整段也持同一把锁
# （否则两个并发写请求交错时会静默丢失一方的更新）
_lock = threading.RLock()


def _merge_defaults(cfg):
    """用默认值补齐缺失字段（只合并 mode 与 pro 两个键）。"""
    out = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(cfg, dict):
        if cfg.get('mode') in MODES:
            out['mode'] = cfg['mode']
        pro = cfg.get('pro')
        if isinstance(pro, dict):
            for k, v in pro.items():
                if k in PRO_KEYS and v is not None:
                    out['pro'][k] = v
                elif k == 'sandbox_id':      # sandbox_id 允许显式为 null
                    out['pro'][k] = None
    return out


def load() -> dict:
    try:
        return _merge_defaults(load_credentials(CONFIG_FILE))
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT_CONFIG)
    except Exception:
        if os.path.exists(os.path.splitext(CONFIG_FILE)[0] + '.dpapi'):
            raise RuntimeError('无法读取当前 Windows 用户的 Pro 加密设置')
        log.warning('%s 读取失败，回退默认配置', CONFIG_FILE, exc_info=True)
        return copy.deepcopy(DEFAULT_CONFIG)


def save(cfg: dict) -> bool:
    """写盘。成功返回 True；失败返回 False（不抛，但绝不静默）。

    调用方必须看返回值：写失败（磁盘满 / 权限 / 并发占用）时用户如果仍看到
    "已保存"，重启后配置会静默回落到默认值，现场没有任何线索。
    """
    with _lock:
        try:
            save_credentials(CONFIG_FILE, cfg)
            return True
        except Exception:
            log.warning('%s 写入失败', CONFIG_FILE, exc_info=True)
            return False


def get_mode() -> str:
    return load()['mode']


def set_mode(mode: str) -> bool:
    """切模式并落盘；返回是否真的写成功（见 `save`）。"""
    if mode not in MODES:
        raise ValueError(f'未知模式: {mode!r}（可选 {"/".join(MODES)}）')
    with _lock:
        cfg = load()
        cfg['mode'] = mode
        return save(cfg)


def get_pro() -> dict:
    return load()['pro']


def update_pro(**kwargs) -> bool:
    """改 pro 段白名单字段并落盘；返回是否真的写成功（见 `save`）。

    load→改→save 整段持锁（RLock）：/api/pro/config 这类"先 set_mode 再
    update_pro"的两段写并发交错时，慢的一方会拿旧快照覆盖快的一方。
    """
    with _lock:
        cfg = load()
        for k, v in kwargs.items():
            if k in PRO_KEYS:
                cfg['pro'][k] = v
        return save(cfg)
