"""内置网银流程注册表（v1.7.0 起）。

只有真正跑通过的银行才在这里：中国银行（boc）、成都银行（bocd）、工商银行（icbc，v1.7.3）。
其余银行（含红塔、北京银行等）统一归到「其他银行」，仍走
「人工登录 + 示范录制 → 重放」那条通用通道，不假装支持。

流程模块的约定（bank_sync 按这个调用）：
- BANK_NAME / BASE_URL / LOGIN_URL / URL_KEYWORD / MAX_MONTHS_PER_QUERY
- is_logged_in(page) -> bool
- fill_login(page, creds, log) -> bool        能自动填的字段
- export_range(page, start, end, out_root, log) -> list[Path]  完整导出
"""
from __future__ import annotations

from . import boc, bocd, icbc

BANKS = {"boc": boc, "bocd": bocd, "icbc": icbc}
LABELS = {code: module.BANK_NAME for code, module in BANKS.items()}

# 每家银行要填哪些登录字段（与 Windows 凭据管理器里的 client_no/username/password 对应）
CREDENTIAL_FIELDS = {
    "boc": ("username", "password"),
    "bocd": ("core_no", "user_login_no", "password"),
    # 工行密码框是 CFCA 安全控件，只存卡号/用户名用于自动填写；密码每次人工输入
    "icbc": ("username",),
}


def get(code: str):
    return BANKS.get(code)


def is_builtin(code: str) -> bool:
    return code in BANKS


def label(code: str) -> str:
    return LABELS.get(code, "其他银行")