"""Windows user-scoped credential storage and explicit migration for eNSP."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import tempfile
from ctypes import wintypes


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, *, decrypt=False) -> bytes:
    if os.name != 'nt':
        raise RuntimeError('加密凭据需要 Windows DPAPI')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    protect = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    protect.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                        ctypes.POINTER(_Blob)]
    protect.restype = wintypes.BOOL
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = _Blob(len(data), buffer)
    destination = _Blob()
    if not protect(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(destination)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        kernel.LocalFree(destination.pbData)


def load_credentials(plain_path, default=None):
    encrypted = Path(plain_path).with_suffix('.dpapi')
    if encrypted.exists():
        return json.loads(_dpapi(encrypted.read_bytes(), decrypt=True).decode('utf-8'))
    try:
        with open(plain_path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {} if default is None else default


def credentials_status(plain_path):
    plain = Path(plain_path)
    encrypted = plain.with_suffix('.dpapi')
    has_enc = encrypted.exists()
    has_plain = plain.exists()
    return {
        'encrypted': has_enc,
        'plaintext_exists': has_plain,
        'dpapi_supported': os.name == 'nt',
        'active_source': 'dpapi' if has_enc else ('plaintext' if has_plain else 'none'),
    }


def save_credentials(plain_path, data):
    if not isinstance(data, dict):
        raise ValueError('凭据数据必须是 JSON 对象')
    plain = Path(plain_path)
    plain.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    if os.name == 'nt':
        target = plain.with_suffix('.dpapi')
        payload = _dpapi(raw)
        if _dpapi(payload, decrypt=True) != raw:
            raise RuntimeError('加密凭据校验失败')
    else:
        target = plain
        payload = raw
    fd, temp_name = tempfile.mkstemp(prefix='.credentials-', dir=plain.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(payload)
        if os.name != 'nt':
            try:
                os.chmod(temp_name, 0o600)
            except OSError:
                pass
        os.replace(temp_name, target)
    except Exception:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return target


def migrate_credentials(plain_path):
    plain = Path(plain_path)
    encrypted = plain.with_suffix('.dpapi')
    if encrypted.exists():
        raise FileExistsError('加密凭据已存在，未覆盖')
    raw = plain.read_bytes()
    value = json.loads(raw.decode('utf-8'))
    if not isinstance(value, dict):
        raise ValueError('凭据文件必须是 JSON 对象')
    protected = _dpapi(raw)
    if _dpapi(protected, decrypt=True) != raw:
        raise RuntimeError('加密凭据校验失败')
    fd, temp_name = tempfile.mkstemp(prefix='.credentials-', dir=plain.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(protected)
        # Hard link ensures the destination must not exist; never overwrite it.
        os.link(temp_name, encrypted)
    finally:
        os.unlink(temp_name)
    return encrypted


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='迁移本机 eNSP 控制台凭据到 Windows 用户加密存储')
    parser.add_argument('action', choices=['migrate'])
    args = parser.parse_args()
    source = Path(__file__).resolve().parent / 'data' / 'credentials.json'
    try:
        result = migrate_credentials(source)
        print(f'已创建并验证加密文件: {result}')
        print('原明文文件仍保留；请确认设备登录正常后自行删除 data/credentials.json。')
    except Exception as exc:
        print(f'迁移失败: {exc}')
        raise SystemExit(1)
