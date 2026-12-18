"""红冲发票备注里的「对应正数发票」引用解析。

导入链路（api_server）和税局同步（etax.runner）都要从负数票备注里找出原票号码，
放这里共用一份正则，避免两边规则漂移。
"""
from __future__ import annotations

import re

# 各地税局的备注写法不一样，已见三种：
#   对应正数发票代码:011002200811 号码:861545102024-12-12
#   对应正数发票号码:25110100000000000001
#   被红冲蓝字数电发票号码:25517000000089674555 红字发票信息确认单编号:...
# 最后一种的「红字发票信息确认单编号」也是 20 位，必须靠前面的固定词锚定，不能用裸的「号码」。
ORIGINAL_INVOICE_RE = re.compile(
    r"(?:对应正数发票(?:代码\s*[:：]?\s*(?P<code>\d{12}|\d{10})\s*(?:[;,，；]\s*)?)?"
    r"(?:的)?(?:数电发票)?号码"
    r"|被红冲(?:的)?蓝字(?:数电发票|数电票)?号码"
    r"|[*＊]\s*号码\s*[*＊]?)\s*[:：]?\s*"
    r"(?P<number>\d{20}(?!\d)|\d{8}(?=(?!\d)|\d{4}[-/.]\d{2}[-/.]\d{2}))"
)


def original_refs(remarks: str) -> list[tuple[str, str]]:
    """返回备注里引用的 (发票代码, 发票号码)，按出现顺序去重。"""
    seen: set[tuple[str, str]] = set()
    refs: list[tuple[str, str]] = []
    for match in ORIGINAL_INVOICE_RE.finditer(remarks or ""):
        ref = ((match["code"] or "").strip(), match["number"])
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs
