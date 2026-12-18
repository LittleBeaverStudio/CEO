"""密码本地加密存储（Windows DPAPI，绑定当前用户账户）。

只在用户勾选「记住密码」时写入；加密后即使拿到文件，换用户或换机器都解不开。
不落明文、不写日志、不进数据库。
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import sys
from pathlib import Path

from . import config

_SECRET_FILE = config.ETAX_DIR / "credentials.dat"
_MAGIC = b"ETAX1"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _blob_bytes(blob: _Blob) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def _protect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    out = _Blob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(_to_blob(data)), "littlebeaver-etax", None, None, None, 0, ctypes.byref(out)
    )
    if not ok:
        raise OSError("CryptProtectData failed")
    try:
        return _blob_bytes(out)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _unprotect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    out = _Blob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(_to_blob(data)), None, None, None, None, 0, ctypes.byref(out)
    )
    if not ok:
        raise OSError("CryptUnprotectData failed")
    try:
        return _blob_bytes(out)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def available() -> bool:
    return sys.platform == "win32"


def save(account: str, password: str) -> bool:
    """保存账号与密码（账号明文，密码 DPAPI 加密）。"""
    if not available() or not password:
        return False
    try:
        payload = json.dumps({"account": account}, ensure_ascii=False).encode("utf-8")
        encrypted = _protect(password.encode("utf-8"))
        blob = _MAGIC + len(payload).to_bytes(4, "little") + payload + encrypted
        config.ETAX_DIR.mkdir(parents=True, exist_ok=True)
        _SECRET_FILE.write_bytes(blob)
        return True
    except Exception:
        return False


def load() -> dict:
    """读取 {account, password}；未保存或解密失败返回空字典。"""
    if not available() or not _SECRET_FILE.exists():
        return {}
    try:
        raw = _SECRET_FILE.read_bytes()
        if not raw.startswith(_MAGIC):
            return {}
        ptr = len(_MAGIC)
        size = int.from_bytes(raw[ptr:ptr + 4], "little")
        ptr += 4
        meta = json.loads(raw[ptr:ptr + size].decode("utf-8"))
        password = _unprotect(raw[ptr + size:]).decode("utf-8")
        return {"account": meta.get("account", ""), "password": password}
    except Exception:
        return {}


def clear() -> None:
    try:
        _SECRET_FILE.unlink()
    except OSError:
        pass


def saved_account() -> str:
    return load().get("account", "")


def has_password() -> bool:
    return bool(load().get("password"))
