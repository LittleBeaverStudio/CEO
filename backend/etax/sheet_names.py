"""电子税务局导出 Excel 的工作表名容错匹配（2.6.8）。

背景：部分用户拿到的税局导出文件，工作表标签末尾会多出数字——如
「信息汇总表1」「发票基础信息1」「建筑服务1」。常见于用 Excel/WPS
复制工作表、把多份导出合并整理，或第三方工具重命名页签。此前导入和
同步都按页签名精确匹配，会直接报「未找到必需的“信息汇总表”和“发票基础信息”」。

规则：
  1. 先按标准名精确匹配（有标准页签时永远优先用它）；
  2. 再宽容匹配：忽略首尾空白、全半角/兼容字符差异，并去掉末尾的
     复制序号，如 1、-1、_1、(1)、（1）、[1]、【1】、副本、副本1、copy；
  3. 只去尾部噪声，页签名中间/开头带其他字眼的（如「信息汇总表说明」）
     不会被误认。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"))
# 尾部噪声：括号序号/副本、(分隔符)副本、分隔符+数字、纯数字
_SUFFIX_NOISE = re.compile(
    r"(?:[\(\[【]\s*(?:(?:副本|copy)\s*\d*|\d+)\s*[\)\]】]|[-_·.]?(?:副本|copy)\s*\d*|[-_·.]?\d+)$",
    re.IGNORECASE,
)


def normalize_sheet_name(name: object) -> str:
    """把页签名归一成可比较的键：全半角统一、去空白、去尾部复制序号。"""
    text = unicodedata.normalize("NFKC", str(name or "")).translate(_ZERO_WIDTH)
    text = re.sub(r"\s+", "", text)
    while True:
        stripped = _SUFFIX_NOISE.sub("", text)
        if stripped == text or not stripped:
            break
        text = stripped
    return text


def resolve_sheet_name(sheetnames: Iterable[str], *expected: str) -> Optional[str]:
    """按 expected 的优先级返回工作簿里真实存在的页签名，找不到返回 None。"""
    names = [str(name) for name in (sheetnames or ())]
    for want in expected:
        if want in names:
            return want
    normalized = [(name, normalize_sheet_name(name)) for name in names]
    for want in expected:
        key = normalize_sheet_name(want)
        if not key:
            continue
        for name, candidate in normalized:
            if candidate == key:
                return name
    return None