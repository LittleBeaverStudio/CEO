"""把「网银流水RPA」已保存的登录信息搬迁过来（v1.7.0）。

两套程序原本各有各的凭据存储：
- 网银流水RPA：%LOCALAPPDATA%\\BankFlowRPA\\secrets.json（DPAPI 加密，按 银行/字段 存 key）
- 小河狸资金助手：Windows 凭据管理器（目标名带账户 id）

用户不该为同一件事填两遍。这里只做「读」，写回凭据管理器的动作在 bank_sync 里，
因为那边才知道当前同步的是哪个账户。DPAPI 是同一用户的同一把密钥，
所以只要还是这台机器、这个 Windows 账号，就能直接解开。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import dpapi

SECRET_FILE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BankFlowRPA" / "secrets.json"

# RPA 的字段名 → 小河狸凭据三元组里的位置
FIELD_MAP = {
    "boc": {"username": "username", "password": "password"},
    "bocd": {"core_no": "client_no", "user_login_no": "username", "password": "password"},
    # 工行只保存卡号/用户名（密码是 CFCA 安全控件，RPA 里也没存）
    "icbc": {"username": "username"},
}


def available() -> bool:
    return SECRET_FILE.is_file() and dpapi.available()


def load(code: str) -> dict:
    """返回 {'client_no':..., 'username':..., 'password':...} 中能解密出来的字段。"""
    if not available() or code not in FIELD_MAP:
        return {}
    try:
        raw = json.loads(SECRET_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for source_field, target_field in FIELD_MAP[code].items():
        token = raw.get(f"{code}/{source_field}")
        if not token:
            continue
        try:
            value = dpapi.unprotect(token)
        except Exception:
            continue
        if value:
            out[target_field] = value
    return out