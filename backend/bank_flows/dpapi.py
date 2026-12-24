"""Windows DPAPI 加解密（当前登录用户），用于在没有 keyring 时保存网银密码。

密文只能被同一个 Windows 用户在本机解开；换用户、换机器都解不开。
"""
from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes

CRYPTPROTECT_UI_FORBIDDEN = 0x01
_ENTROPY = b"BankFlowRPA/v1"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def available() -> bool:
    return sys.platform == "win32"


def _make_blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _to_bytes(blob: _DATA_BLOB) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def protect(text: str) -> str:
    """明文 -> base64 密文。"""
    if not available():
        raise RuntimeError("DPAPI 只支持 Windows")
    data_in, _keep = _make_blob(text.encode("utf-8"))
    entropy, _keep2 = _make_blob(_ENTROPY)
    data_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(data_in), "BankFlowRPA", ctypes.byref(entropy),
        None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(data_out))
    if not ok:
        raise OSError("CryptProtectData 失败")
    try:
        return base64.b64encode(_to_bytes(data_out)).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(data_out.pbData)


def unprotect(token: str) -> str:
    """base64 密文 -> 明文。"""
    if not available():
        raise RuntimeError("DPAPI 只支持 Windows")
    raw = base64.b64decode(token)
    data_in, _keep = _make_blob(raw)
    entropy, _keep2 = _make_blob(_ENTROPY)
    data_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(data_in), None, ctypes.byref(entropy),
        None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(data_out))
    if not ok:
        raise OSError("CryptUnprotectData 失败（可能换了 Windows 用户或机器）")
    try:
        return _to_bytes(data_out).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(data_out.pbData)
