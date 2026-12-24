#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""银行回单解析器（v1.4.2 重写识别链）。

识别链（按序尝试，任一步拿到「关键字段齐全」的结果即止）：
1. 纯 PDF 文字层：PyMuPDF 直接抽文本（银行网银原生电子回单都有文字层，最优路径）。
2. PDF 文字层损坏/抽不全：Word COM 打开 PDF 重排后读文本（Word 的 PDF Reflow
   能纠正 PyMuPDF 抽不出的字体映射；对纯图片 PDF 无效，不会走这条）。
3. PDF 无文字层（扫描/截图转的 PDF）：按页渲染成图片走 OCR（与图片回单同一引擎）。
4. 图片回单：直接 OCR（RapidOCR 优先，Tesseract 兜底），不再绕道 PDF。

OCR 结果解析：RapidOCR 带文字框坐标，先按 y 聚成视觉行、行内按 x 排序，
再按「付款人/收款人」锚点切左右栏（工行/建行/中信等两栏表格）或按阅读顺序
切上下段（南京/邯郸等单栏版式），逐标签取值。拍屏照片、红章遮挡均实测可用。

「对方行回单」：回单上的付款/收款账号都不在本公司账户清单里时，多半是对方
（或第三方）从他们自己网银下载的回单。仍然支持导入，由调用方给出提醒。
"""
from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

RECEIPT_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tiff", ".tif"}
RECEIPT_FILE_TYPES = {".pdf", *RECEIPT_IMAGE_TYPES}

# 公司户名常见后缀：OCR 断行拼接、以及「第一/第二个户名」兜底时的判定依据
_NAME_SUFFIX_RE = re.compile(
    r"(?:股份有限公司|有限责任公司|有限公司|合伙企业|总公司|分公司|公司|"
    r"医院|门诊部|诊所|卫生院|事务所|合作社|研究院|研究所|中心|学校|学院|大学|"
    r"支行|分行|营业部|银行|信用社|联社)$"
)
# 摘要字段里常见的技术性内容，不适合当业务摘要
_TECHNICAL_SUMMARY_RE = re.compile(r"^(支付交易序号|报文种类|业务类型|委托日期|附言[:：])")

# 银行名同义词归一：开户行全称、回单抬头、银行章上的文字写法五花八门
# （中国工商银行 / 工商银行 / 工行），比对前先归一到标准行名。
# 顺序敏感：长词在前（"中国银行"必须先于"中行"匹配）。
_BANK_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("工商银行", "工商银行"), ("工行", "工商银行"),
    ("农业银行", "农业银行"), ("农行", "农业银行"),
    ("中国银行", "中国银行"), ("中行", "中国银行"),
    ("建设银行", "建设银行"), ("建行", "建设银行"),
    ("交通银行", "交通银行"), ("交行", "交通银行"),
    ("招商银行", "招商银行"), ("招行", "招商银行"),
    ("邮储银行", "邮储银行"), ("邮政储蓄", "邮储银行"), ("邮储", "邮储银行"),
    ("中信银行", "中信银行"), ("民生银行", "民生银行"), ("光大银行", "光大银行"),
    ("浦发银行", "浦发银行"), ("兴业银行", "兴业银行"), ("平安银行", "平安银行"),
    ("华夏银行", "华夏银行"), ("广发银行", "广发银行"), ("浙商银行", "浙商银行"),
    ("渤海银行", "渤海银行"), ("恒丰银行", "恒丰银行"),
    ("渣打银行", "渣打银行"), ("花旗银行", "花旗银行"), ("星展银行", "星展银行"),
    ("农业发展银行", "农业发展银行"), ("进出口银行", "进出口银行"), ("国家开发银行", "国家开发银行"),
    ("农村商业银行", "农村商业银行"), ("农商银行", "农村商业银行"), ("农商行", "农村商业银行"),
    ("农村信用社", "农村信用社"), ("农村信用合作", "农村信用社"), ("信用联社", "农村信用社"),
    ("村镇银行", "村镇银行"),
    ("杭州银行", "杭州银行"), ("南京银行", "南京银行"), ("宁波银行", "宁波银行"),
    ("苏州银行", "苏州银行"), ("北京银行", "北京银行"), ("上海银行", "上海银行"),
    ("成都银行", "成都银行"), ("邯郸银行", "邯郸银行"), ("河北银行", "河北银行"),
    ("徽商银行", "徽商银行"), ("富滇银行", "富滇银行"), ("贵州银行", "贵州银行"),
    ("桂林银行", "桂林银行"), ("柳州银行", "柳州银行"), ("长安银行", "长安银行"),
    ("郑州银行", "郑州银行"), ("长沙银行", "长沙银行"), ("汉口银行", "汉口银行"),
    ("赣州银行", "赣州银行"), ("九江银行", "九江银行"), ("日照银行", "日照银行"),
    ("威海银行", "威海银行"), ("莱商银行", "莱商银行"), ("齐商银行", "齐商银行"),
    ("临商银行", "临商银行"), ("潍坊银行", "潍坊银行"), ("烟台银行", "烟台银行"),
    ("德州市商业银行", "德州银行"), ("德州银行", "德州银行"), ("东营银行", "东营银行"),
    ("济宁银行", "济宁银行"), ("泰安银行", "泰安银行"), ("枣庄银行", "枣庄银行"),
)


def bank_keyword(text: str) -> str:
    """从任意银行写法里提取标准行名：'中国工商银行股份有限公司北京地安门支行'→'工商银行'。

    认不出返回 ""。多词命中时取串里最早出现的那个（位置相同取列表靠前的）。
    """
    s = str(text or "")
    if not s:
        return ""
    best: tuple[int, int] | None = None  # (位置, 同义词序)
    hit = ""
    for idx, (kw, canonical) in enumerate(_BANK_SYNONYMS):
        pos = s.find(kw)
        if pos < 0:
            continue
        if best is None or pos < best[0] or (pos == best[0] and idx < best[1]):
            best, hit = (pos, idx), canonical
    return hit


# 出单行识别时跳过的「标签值行」：这些行里的银行名属于付款/收款方的开户行
# （如 '开户银行 南京银行股份有限公司'），不是回单抬头/银行章
_ISSUING_SKIP_RE = re.compile(r"开户|户名|户号|账号|全称|名称|号码")


def issuing_bank_from_lines(lines: list[str]) -> str:
    """从行文本序列里推断「出单行」（回单所属银行）。

    优先级：回单抬头（前几行，如 '中国工商银行 网上银行电子回单'）
    → 银行章所在行（含 '专用章' 的行，章上文字 RapidOCR 大多能读到）。
    标签值行一律跳过——微信转发常裁掉抬头（实测样张），此时宁可不判定，
    也不能把付款/收款方的开户行错当出单行。
    这是 v1.4.4 回单归属判定的关键信号：出单行 = 付款方或收款方的开户行，
    对应那一侧的主体就是回单所属单位。
    """
    for line in lines[:6]:
        if _ISSUING_SKIP_RE.search(line):
            continue
        hit = bank_keyword(line)
        if hit:
            return hit
    for line in lines:
        if "专用章" in line:
            hit = bank_keyword(line)
            if hit:
                return hit
    return ""


def banks_same(a: str, b: str) -> bool:
    """两个银行写法是否同一行（都归一后比较；空值不算同）。"""
    ka, kb = bank_keyword(a), bank_keyword(b)
    return bool(ka) and bool(kb) and ka == kb


# ---------- 基础 ----------

def clean_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def normalize_date(text: str) -> str:
    text = text.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return ""


_UPPER_DIGIT = {"零": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6,
                "柒": 7, "捌": 8, "玖": 9, "一": 1, "二": 2, "三": 3, "四": 4,
                "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_UPPER_UNIT = {"拾": 10, "伯": 10, "佰": 100, "仟": 1000, "阡": 1000}
_UPPER_SECTION = {"万": 10000, "億": 10 ** 8, "亿": 10 ** 8}


def upper_amount_to_number(text: str) -> float | None:
    """大写金额转数字：壹仟贰佰元整 → 1200.00。识别失败返回 None。"""
    text = clean_text(text).replace("人民币", "").replace("圆", "元").replace("整", "")
    if not text or "元" not in text:
        return None
    try:
        int_part, _, dec_part = text.partition("元")
        total, section, value = 0, 0, 0
        for ch in int_part:
            if ch in _UPPER_DIGIT:
                value = _UPPER_DIGIT[ch]
            elif ch in _UPPER_UNIT:
                section += (value or 1) * _UPPER_UNIT[ch]
                value = 0
            elif ch in _UPPER_SECTION:
                total = (total + section + value) * _UPPER_SECTION[ch]
                section = value = 0
        total += section + value
        dec = 0.0
        if dec_part:
            vals = [_UPPER_DIGIT.get(c, 0) for c in dec_part[:2]]
            dec = vals[0] / 10 + (vals[1] / 100 if len(vals) > 1 else 0)
        result = total + dec
        return round(result, 2) if total or dec else None
    except Exception:
        return None


# ---------- 文本解析（文字层 PDF / Word 重排文本共用）----------

_AMOUNT_PATTERNS = [
    # 金额（小写）：2,800.00 / 交易金额(小写)：CNY9,800.00 / 小写金额 ￥1,200.00元
    r"(?:小写金额|交易金额\s*[（(]\s*小写\s*[）)]|金额\s*[（(]\s*小写\s*[）)])\s*[:：]?\s*(?:CNY|人民币)?\s*[￥¥]?\s*([0-9][0-9,.]*)",
    # 币种及金额： 人民币捌佰伍拾元整 CNY850.00
    r"币种及金额\s*[:：][^\n]*?C?NY?\s*([0-9][0-9,.]*)",
    # 金额: CNY15,000.00 / 交易金额 780.00 / 交易金额(元) 300.00 / 金额 ￥37,427.00
    r"(?:交易金额|金\s*额)\s*(?:[（(][^）)]{1,6}[）)])?\s*[:：]?\s*(?:CNY|人民币|￥|¥)?\s*([0-9][0-9,.]*)\s*元?",
]
# 手续费等不算回单金额
_AMOUNT_EXCLUDE_RE = re.compile(r"手续费|费\s*用|工本费")


def _norm_amount(token: str) -> float | None:
    """金额串归一：处理千分位逗号/点混用、OCR 断行空格（9.800.00 → 9800.00）。"""
    token = re.sub(r"\s+", "", token)
    if not re.fullmatch(r"[0-9][0-9,.]*", token):
        return None
    try:
        if "." in token:
            head, _, dec = token.rpartition(".")
            if len(dec) == 2:
                return float(f"{re.sub(r'[,.]', '', head)}.{dec}")
            return float(re.sub(r"[,.]", "", token))
        return float(token.replace(",", ""))
    except ValueError:
        return None


def _extract_amount(text: str) -> float | None:
    for raw_line in re.split(r"[\n｜|]", text):
        if _AMOUNT_EXCLUDE_RE.search(raw_line):
            continue
        # 数字间被 OCR 拆开的空格/逗号先合并（￥37, 427.00 / ￥37，427.00 → 37427.00）
        line = re.sub(r"(?<=[0-9])[,\s，]+(?=[0-9])", "", raw_line)
        for pattern in _AMOUNT_PATTERNS:
            match = re.search(pattern, line)
            if match:
                value = _norm_amount(match.group(1))
                if value is not None:
                    return round(value, 2)
    return None


def _extract_date(text: str) -> str:
    lines = text.splitlines()
    # 按标签优先级逐行找（日期标签和日期值常被 OCR 拆成两格，行内就近取）
    for label in ("交易日期", "交易时间", "记账日期", "入账日期", "回单日期"):
        for line in lines:
            if label in line:
                normalized = _date_from_line(line)
                if normalized:
                    return normalized
    for line in lines:
        if re.search(r"委托日期|日\s*期[:：]", line):
            normalized = _date_from_line(line)
            if normalized:
                return normalized
    # 兜底：全文第一个裸日期
    return _date_from_line(text)


_DATE_PATTERNS = (
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})",
    r"(\d{4})年(\d{1,2})月(\d{1,2})",
    r"时间戳[:：\s]*(\d{4})-(\d{2})-(\d{2})",
)


def _date_from_line(line: str) -> str:
    for pattern in _DATE_PATTERNS:
        match = re.search(pattern, line)
        if match:
            return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return ""


def _bare_label(line: str) -> str:
    """判断整行是否只有标签（如「收款人名称：」），返回标签名。"""
    match = re.fullmatch(r"\s*([\u4e00-\u9fa5A-Za-z]{2,12})\s*[：:]\s*", str(line or ""))
    return match.group(1) if match else ""


def _resolve_label_blocks(text: str, labels: tuple[str, ...], validator=None) -> tuple[dict[str, str], set[str]]:
    """处理「一串值 + 一串纯标签」的并排排版（中国银行收/付款回单）。

    PDF 文字层按绘制顺序输出，收款/付款两栏被拆成：
        北京埃诺登科技有限公司      ← 付款人名称 的值
        代发专用账户                ← 收款人名称 的值
        付款人名称：                ← 纯标签行（冒号后为空）
        收款人名称：
    只按「上一行找值」会把两个字段都配到最近的那个值。这里按出现顺序配对：
    连续的纯标签行，按顺序对应紧邻上方同数量的值行（从末尾对齐）。

    返回值：(已配对字段, 出现过纯标签的字段名集合)。
    集合用于抑制「配对失败后再往上下行乱找」——那种兜底在并排排版里必然串行。
    """
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    label_set = set(labels)
    resolved: dict[str, str] = {}
    seen: set[str] = set()
    index = 0
    while index < len(lines):
        name = _bare_label(lines[index])
        if name not in label_set:
            index += 1
            continue
        block: list[tuple[int, str]] = []
        while index < len(lines):
            current = _bare_label(lines[index])
            if current not in label_set:
                break
            block.append((index, current))
            index += 1
        seen.update(field for _, field in block)
        values: list[str] = []
        cursor = block[0][0] - 1
        while cursor >= 0:
            candidate = lines[cursor].strip()
            if not candidate or _bare_label(candidate):
                break
            values.append(candidate)
            cursor -= 1
        values.reverse()
        if len(values) >= len(block):
            values = values[-len(block):]
            for (_, field), value in zip(block, values):
                if validator is not None and not validator(value):
                    continue
                resolved.setdefault(field, value)
    return resolved, seen


def _extract_labeled(text: str, labels: tuple[str, ...], pattern: str = r"[0-9A-Za-z\-]") -> str:
    """按优先级取「标签：值」；标签必须完整出现，避免 交易流水号 吃掉 流水号。"""
    for label in labels:
        match = re.search(label + r"[:：\s]*(" + pattern + r"{2,40})", text)
        if match:
            value = match.group(1).strip()
            if value:
                return value
    return ""


# 组织名/银行网点/账号的形态判定（用于「值在标签上一行」的两栏排版）
_ORG_TAIL_RE = re.compile(r"(?:股份有限公司|有限责任公司|有限公司|公司|医院|门诊部|诊所|合作社|研究院|研究中心|中心|支行|分行|银行)$")
_BANK_TAIL_RE = re.compile(r"(?:银行|支行|分行|营业部|信用社|联社)$")
_ACCOUNT_RE = re.compile(r"[0-9A-Za-z\-]{6,32}")
# 「付款人」这种短标签会命中「付款人账号/付款人开户行」等行，冒号后是别的字段时要跳过
_LABEL_CONFLICT_RE = re.compile(r"^(账号|账户|开户行|行号|行名|地址|电话|证件|类型|行别|名称)")


def _is_org(value: str) -> bool:
    return 4 <= len(value) <= 40 and bool(_ORG_TAIL_RE.search(value))


def _is_name_loose(value: str) -> bool:
    """并排排版里按位置配对时用的宽松校验：排除金额/账号/带标签的值即可。"""
    return 3 <= len(value) <= 40 and not re.search(r"\d", value) and "：" not in value and ":" not in value


def _is_bank(value: str) -> bool:
    return 4 <= len(value) <= 40 and bool(_BANK_TAIL_RE.search(value))


def _is_account(value: str) -> bool:
    return bool(_ACCOUNT_RE.fullmatch(value))


def _value_near_label(text: str, labels: tuple[str, ...], validator, back: int = 2, ahead: int = 1) -> str:
    """取标签对应的值，兼容「值画在标签上一行」的两栏排版（v1.6.2）。

    中国银行「客户付费回单」的 PDF 文字层是按绘制顺序输出的：
        付款人账号：337661881270
        北京埃诺登科技有限公司      ← 值
        付款人名称：                ← 标签（冒号后为空）
        中国银行北京学清路支行      ← 值
        付款人开户行：
    旧逻辑只认「标签：值」同行，于是把「付款人名称」的值取成了下一行的开户行、
    把开户行取成了「金额：CNY9.00」，`_fields_good` 判不过就整页 unparsed。
    这里先在同行冒号后取，取不到再看上一行/下一行，并用字段形态校验挡掉错拿。
    """
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    for label in labels:
        for idx, line in enumerate(lines):
            if label not in line:
                continue
            tail = line.split(label, 1)[1].lstrip("：: \t").strip()
            if tail and _LABEL_CONFLICT_RE.match(tail):
                continue
            if tail and validator(tail):
                return tail
            for step, limit in ((-1, back), (1, ahead)):
                cursor, taken = idx, 0
                while taken < limit:
                    cursor += step
                    if cursor < 0 or cursor >= len(lines):
                        break
                    candidate = lines[cursor].strip()
                    if not candidate:
                        taken += 1
                        continue
                    if validator(candidate):
                        return candidate
                    taken += 1
    return ""



def _extract_receipt_no_fuzzy(text: str) -> str:
    """回单号兜底：OCR 把「回单编号」读成「国单8号」等错字时，模糊匹配单号标签。"""
    match = re.search(r"[回国同宫][单丹][编号8B优码]*号[:：\s]*([0-9A-Za-z\-]{6,30})", text)
    if match and not re.match(r"^\d{4}-\d{2}-\d{2}", match.group(1)):
        return match.group(1)
    return ""


def _pick_names(text: str) -> tuple[str, str]:
    """户名兜底：按出现顺序，第一个公司户名=付款方，第二个=收款方。

    输入应为「行文本」（格子之间留空格），公司名以空格/换行/标签为界，
    避免把「付款户名盐城倍美…」整段连体吃进来；银行网点（支行/分行）排除。
    """
    names: list[str] = []
    for match in re.finditer(
        r"([^\s｜|:：，,。]{3,30}?(?:股份有限公司|有限责任公司|有限公司|公司|医院|门诊部|诊所|合作社|研究院|研究中心|中心))",
            text):
        name = match.group(1).strip("（）() 、")
        # 去掉黏在开头的标签残片（付款户名/收款人名称 等）
        name = re.sub(r"^[^\s｜|:：]*?(付款户名|收款户名|付款人名称|收款人名称|户名|全称|名称|付款人|收款人|付款方|收款方)", "", name)
        if len(name) < 4 or re.search(r"\d", name) or name in names:
            continue
        # 排除银行网点/银行机构名（支行/分行/银行 结尾且不是「xx公司」）
        if re.search(r"(支行|分行|营业部|银行|信用社|联社)$", name):
            continue
        names.append(name)
        if len(names) >= 2:
            break
    payer = names[0] if names else ""
    payee = names[1] if len(names) > 1 else ""
    return payer, payee


_ASCII_SPACE_RE = re.compile(r"(?<=[0-9A-Za-z.,\-/年月日])[\t ]+(?=[0-9A-Za-z.,\-/年月日])")


def _collapse_spaced(text: str) -> str:
    """Word 重排的 PDF 会在数字/字母间插空格（0 9 2 2 - 6 5 1 1），合并回去。"""
    return _ASCII_SPACE_RE.sub("", str(text or ""))


_BJ_RECEIPT_LABELS = {
    "付款人", "收款人", "账号", "付款行", "收款行", "业务种类", "日期",
    "金额(小写)", "金额(大写)", "用途", "备注", "凭证号", "流水号",
}
_BJ_UPPER_AMOUNT_RE = re.compile(r"^[零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正]+$")


def _parse_beijing_receipt(text: str) -> dict[str, Any] | None:
    """北京银行电子回单（PDF 文字层）。

    版式（两栏，但 PDF 文字层常把相同值只输出一次）：
        付 款 人 / 收 款 人 → 名称（相同只出现一行）
        账 号 / 账 号 → 付款账号、收款账号（相同/缺失时只出现一行）
        付 款 行 / 收 款 行 → 开户行
        业 务 种 类 / 日 期 → 日期
        金额（小写） → 金额；金额（大写）→ 大写金额
        用 途 → 用途；备 注 → 备注
        凭 证 号 / 流 水 号 → 凭证号（如 ACOR...，与流水表的「流水号」一致，用来匹配流水）
                              和 32 位回单流水号
    标签里的汉字常被 PDF 拆成「付  款  人」，所以先按去空白后的整行识别标签/取值。
    """
    compact = clean_text(text)
    if "北京银行" not in compact or "电子回单" not in compact:
        return None
    if "付款人" not in compact and "收款人" not in compact:
        return None
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    values: list[str] = []
    for raw in raw_lines:
        norm = clean_text(raw).replace("（", "(").replace("）", ")")
        if "北京银行电子回单" in norm or norm.startswith("提示"):
            continue
        if norm.rstrip(":：") in _BJ_RECEIPT_LABELS:
            continue
        if re.fullmatch(r"\d+", norm) and len(norm) == 1:     # 页码之类的单字
            values.append(raw)
            continue
        values.append(raw)

    date_idx = amount_idx = None
    receipt_date = ""
    amount: float | None = None
    for i, v in enumerate(values):
        c = clean_text(v)
        if not receipt_date and re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", c):
            receipt_date = normalize_date(c)
            date_idx = i
            continue
        if date_idx is not None and i > date_idx and amount is None and re.fullmatch(r"[0-9][0-9,]*\.\d{1,2}", c):
            amount = _norm_amount(c)
            amount_idx = i
    if date_idx is None and amount is None:
        return None

    names: list[str] = []
    accounts: list[str] = []
    banks: list[str] = []
    txn_ref = ""
    receipt_no = ""
    first_account_idx = None
    last_account_idx = None
    for i, v in enumerate(values):
        c = clean_text(v)
        if re.fullmatch(r"\d{8,26}", c) and not re.fullmatch(r"(?:19|20)\d{6}", c):
            accounts.append(c)
            if first_account_idx is None:
                first_account_idx = i
            last_account_idx = i
        if not txn_ref and re.fullmatch(r"[A-Za-z]{2,}[0-9A-Za-z]{5,}", c):
            txn_ref = c
        if not receipt_no and re.fullmatch(r"\d{26,40}", c):
            receipt_no = c
    if first_account_idx is not None:
        names = [v.strip() for v in values[:first_account_idx]
                 if not re.fullmatch(r"\d[\d,./-]*", clean_text(v)) and len(v.strip()) >= 2]
    if last_account_idx is not None and date_idx is not None and last_account_idx + 1 < date_idx:
        banks = [v.strip() for v in values[last_account_idx + 1:date_idx] if v.strip()]
    elif last_account_idx is not None:
        banks = [v.strip() for v in values[last_account_idx + 1:last_account_idx + 3] if v.strip()]

    purpose = ""
    remark = ""
    if amount_idx is not None:
        for v in values[amount_idx + 1:]:
            c = clean_text(v)
            if not c or c in {".", "-", "—"}:
                continue
            if re.fullmatch(r"\d{8,40}", c) or re.fullmatch(r"[A-Za-z]{2,}[0-9A-Za-z]{5,}", c):
                continue
            if c == clean_text(receipt_date) or (amount is not None and _norm_amount(c) == amount and "." in c):
                continue
            if _BJ_UPPER_AMOUNT_RE.fullmatch(c):
                continue
            if not purpose:
                purpose = v.strip()
            elif not remark:
                remark = v.strip()
                break

    payer_name = payee_name = ""
    if len(names) >= 2:
        payer_name, payee_name = names[0], names[1]
    elif len(names) == 1:
        payer_name = payee_name = names[0]
    payer_account = payee_account = ""
    if len(accounts) >= 2:
        payer_account, payee_account = accounts[0], accounts[1]
    elif len(accounts) == 1:
        payer_account = payee_account = accounts[0]
    payer_bank = banks[0] if banks else ""
    payee_bank = banks[1] if len(banks) >= 2 else ""

    return {
        "receipt_no": receipt_no,
        "receipt_date": receipt_date,
        "payer_name": payer_name,
        "payee_name": payee_name,
        "payer_account": payer_account,
        "payee_account": payee_account,
        "payer_bank": payer_bank,
        "payee_bank": payee_bank,
        "issuing_bank": "北京银行",
        "amount": amount,
        "txn_ref": txn_ref,
        "summary": purpose or remark,
        "bank_hint": "北京银行",
    }


def parse_receipt_text(text: str) -> dict[str, Any]:
    """从回单全文（文字层/Word 重排）提取结构化字段。"""
    # CEO 沿用 NFKC 归一：OCR 常输出全角数字/连字符（－），不归一会被流水号/日期正则截断
    text = unicodedata.normalize("NFKC", text)
    bj = _parse_beijing_receipt(text)
    if bj is not None:
        return bj
    text = _collapse_spaced(text)
    fields: dict[str, Any] = {
        "receipt_no": "",
        "receipt_date": "",
        "payer_name": "",
        "payee_name": "",
        "payer_account": "",
        "payee_account": "",
        "payer_bank": "",
        "payee_bank": "",
        "issuing_bank": "",
        "amount": None,
        "txn_ref": "",
        "summary": "",
        "bank_hint": "",
    }

    fields["amount"] = _extract_amount(text)
    if fields["amount"] is None:
        upper = re.search(r"(?:大写金额|金额大写|金额\s*[（(]\s*大写\s*[）)]|人民币)[^0-9\n]{0,4}([零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整]+)", text)
        if upper:
            fields["amount"] = upper_amount_to_number(upper.group(1))
    fields["receipt_date"] = _extract_date(text)

    fields["receipt_no"] = _extract_labeled(
        text, ("电子回单号码", "电子回单号", "回单号码", "回单编号", "回单号", "凭证字号", "凭证号", "单编号", "单编"))
    if not fields["receipt_no"]:
        fields["receipt_no"] = _extract_receipt_no_fuzzy(text)
    fields["txn_ref"] = _extract_labeled(
        text, ("交易流水号", "核心流水号", "业务流水号", "交易流水", "流水号", "业务编号", "参考号"))

    # 付款人/收款人：先按「一串值 + 一串标签」的并排排版配对，再退回单行标签查找
    block, block_seen = _resolve_label_blocks(
        text, ("付款人名称", "付款方户名", "付款户名", "付款人", "收款人名称", "收款方户名", "收款户名", "收款人"),
        validator=_is_name_loose)
    for key, section_labels in (
        ("payer_name", ("付款人名称", "付款方户名", "付款户名", "付款人")),
        ("payee_name", ("收款人名称", "收款方户名", "收款户名", "收款人")),
    ):
        value = next((block[label] for label in section_labels if block.get(label)), "")
        if not value and not any(label in block_seen for label in section_labels):
            value = _value_near_label(text, section_labels, _is_org)
        fields[key] = value
    # 账号：先按同行冒号后取第一个账号串（不跨行），取不到再按上下行找
    for key, labels in (
        ("payer_account", ("付款人账号", "付款方账户", "付款账号", "付款账户", "付方账号")),
        ("payee_account", ("收款人账号", "收款方账户", "收款账号", "收款账户", "收方账号")),
    ):
        value = ""
        for label in labels:
            match = re.search(label + r"[ \t：:]*([0-9A-Za-z\-]{6,32})", text)
            if match:
                value = match.group(1)
                break
        fields[key] = value or _value_near_label(text, labels, _is_account)
    # 开户行（v1.4.4：逐侧存，供回单归属判定——出单行对上哪一侧，那一侧就是回单所属单位）
    bank_block, bank_seen = _resolve_label_blocks(
        text, ("付款人开户行", "付款方开户行", "付款开户行", "付款行名称", "付方开户行",
               "收款人开户行", "收款方开户行", "收款开户行", "收款行名称", "收方开户行"),
        validator=_is_bank)
    for key, labels in (
        ("payer_bank", ("付款人开户行", "付款方开户行", "付款开户行", "付款行名称", "付方开户行")),
        ("payee_bank", ("收款人开户行", "收款方开户行", "收款开户行", "收款行名称", "收方开户行")),
    ):
        value = next((bank_block[label] for label in labels if bank_block.get(label)), "")
        if not value and not any(label in bank_seen for label in labels):
            value = _value_near_label(text, labels, _is_bank)
        fields[key] = value
    if not fields["payer_bank"] or not fields["payee_bank"]:
        banks = re.findall(r"开户行(?:名称|网点)?[:：\s]*([^\n｜|]{4,40})", text)
        banks = [b.strip() for b in banks if bank_keyword(b)]
        if banks:
            if not fields["payer_bank"]:
                fields["payer_bank"] = banks[0]
            if not fields["payee_bank"] and len(banks) > 1:
                fields["payee_bank"] = banks[1]
    # 出单行：回单抬头（前几行）优先，其次含「专用章」的行
    fields["issuing_bank"] = issuing_bank_from_lines(text.splitlines())
    if not fields["issuing_bank"]:
        fields["issuing_bank"] = issuing_bank_from_lines(
            [line for line in text.splitlines() if "专用章" in line])

    # 表格式回单（户名/全称 无「付款」前缀）：按出现顺序兜底
    if not fields["payer_name"] or not fields["payee_name"]:
        payer, payee = _pick_names(text)
        fields["payer_name"] = fields["payer_name"] or payer
        fields["payee_name"] = fields["payee_name"] or payee
    if not fields["payer_account"] or not fields["payee_account"]:
        accounts = re.findall(r"(?<![0-9A-Za-z])([0-9]{8,32})(?![0-9A-Za-z])", clean_text(text))
        accounts = [a for a in accounts if not re.match(r"^(18|19|20)\d{2}[01]\d[0-3]\d", a) or len(a) > 14]
        # 排除验证码/时间戳样式长串：优先 6-25 位
        accounts = [a for a in accounts if 6 <= len(a) <= 25]
        if accounts:
            if not fields["payer_account"]:
                fields["payer_account"] = accounts[0]
            if not fields["payee_account"] and len(accounts) > 1:
                fields["payee_account"] = accounts[1]

    # 摘要
    for label in ("用途", "摘要", "附言", "备注"):
        match = re.search(label + r"[:：]?\s*([^\n｜|]{2,40})", text)
        if match:
            value = match.group(1).strip()
            value = re.split(r"\s{2,}|（|大气|业\s*务", value)[0].strip()
            if value and not _TECHNICAL_SUMMARY_RE.match(value) and not re.match(r"^(人民币|网上银行|跨行|汇兑|普通|代发|网银)", value):
                fields["summary"] = value
                break

    # 银行线索
    for bank in ("工商银行", "中国银行", "建设银行", "农业银行", "招商银行", "民生银行", "交通银行",
                 "邮储银行", "中信银行", "光大银行", "浦发银行", "兴业银行", "平安银行", "浙商银行",
                 "渤海银行", "恒丰银行", "南京银行", "杭州银行", "宁波银行", "成都银行", "邯郸银行",
                 "河北银行", "东莞农村商业银行", "农村商业银行", "城市商业银行"):
        if bank in text:
            fields["bank_hint"] = bank
            break

    return fields


# ---------- 成都银行「电子银行交易凭证」：一页可打印多张 ----------

_BOCD_VOUCHER_TITLE = "成都银行电子银行交易凭证"
_BOCD_VOUCHER_LABELS = ("打印日期", "交易类型", "付款方账户", "收款方账户", "付款方户名", "收款方户名",
                        "开户行", "交易金额", "发起渠道", "参考号", "交易日期", "摘要")
# 表格左侧竖排的「付 / 款 / 方」「收 / 款 / 方」和二维码占位行，找值时要跳过（当标签看待）
_BOCD_VOUCHER_NOISE = {"付", "款", "方", "收", "码", "二维码:", "二维码："}


def _bocd_voucher_is_label(line: str) -> bool:
    return line in _BOCD_VOUCHER_NOISE or any(line.startswith(label) for label in _BOCD_VOUCHER_LABELS)


def _bocd_voucher_value(lines: list[str], label: str, occurrence: int = 0) -> str:
    """取凭证块里某个标签的值。

    PyMuPDF 文字层是逐格输出：「标签一行、值一行」（同一格的「交易类型    汇兑往账」
    才会同行）。值缺失时标签的下一行直接是别的标签 → 返回空。
    """
    seen = 0
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line or not line.startswith(label):
            continue
        rest = line[len(label):].strip(" \t:：")
        value = rest
        if not value:
            for nxt in lines[idx + 1: idx + 5]:
                cand = nxt.strip()
                if not cand:
                    continue
                if _bocd_voucher_is_label(cand):
                    break
                value = cand
                break
        if seen == occurrence:
            return value
        seen += 1
    return ""


def _parse_bocd_voucher(block: str) -> dict[str, Any]:
    """解析一张成都银行电子银行交易凭证（一块文字层）。"""
    lines = block.splitlines()
    fields: dict[str, Any] = {
        "receipt_no": "",
        "receipt_date": "",
        "payer_name": "",
        "payee_name": "",
        "payer_account": "",
        "payee_account": "",
        "payer_bank": "",
        "payee_bank": "",
        "issuing_bank": "成都银行",
        "amount": None,
        "txn_ref": "",
        "summary": "",
        "bank_hint": "成都银行",
        "voucher_type": _bocd_voucher_value(lines, "交易类型"),
        "print_date": _date_from_line(_bocd_voucher_value(lines, "打印日期")),
        "parse_source": "text-layer",
    }
    amount_text = _bocd_voucher_value(lines, "交易金额").replace(" ", "")
    fields["amount"] = _norm_amount(amount_text)
    if fields["amount"] is None:
        upper = re.search(r"人民币\s*([零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整]+)", block)
        if upper:
            fields["amount"] = upper_amount_to_number(upper.group(1))
    fields["receipt_date"] = _date_from_line(_bocd_voucher_value(lines, "交易日期"))
    fields["txn_ref"] = _bocd_voucher_value(lines, "参考号")
    fields["summary"] = _bocd_voucher_value(lines, "摘要")
    fields["payer_account"] = re.sub(r"\s+", "", _bocd_voucher_value(lines, "付款方账户"))
    fields["payee_account"] = re.sub(r"\s+", "", _bocd_voucher_value(lines, "收款方账户"))
    fields["payer_name"] = _bocd_voucher_value(lines, "付款方户名")
    fields["payee_name"] = _bocd_voucher_value(lines, "收款方户名")
    fields["payer_bank"] = _bocd_voucher_value(lines, "开户行", 0)
    fields["payee_bank"] = _bocd_voucher_value(lines, "开户行", 1)
    return fields


def parse_bocd_vouchers(text: str) -> list[dict[str, Any]]:
    """把「成都银行电子银行交易凭证」文字层按标题切块，逐张解析字段。

    实测（2026-12-18 成都银行 1021300000767203）：一页 PDF 打印 2 张凭证（共 2 页 4 张，
    对应 4 笔流水）。通用解析按「一页一张」把整页当一张回单，金额读空、户名/开户行串行，
    4 笔流水一张都对不上。这里一张凭证 → 一条回单。
    """
    parts = str(text or "").split(_BOCD_VOUCHER_TITLE)
    blocks = [part for part in parts[1:] if part.strip()]
    if not blocks:
        return []
    vouchers: list[dict[str, Any]] = []
    for index, block in enumerate(blocks, start=1):
        fields = _parse_bocd_voucher(block)
        fields["voucher_index"] = index
        fields["voucher_count"] = len(blocks)
        vouchers.append(fields)
    return vouchers


def extract_pdf_vouchers(path: Path) -> list[dict[str, Any]] | None:
    """一页多张回单（成都银行电子银行交易凭证）→ 按凭证块拆出的多份 fields。

    不是这种版式（或不含可识别凭证）返回 None，调用方回退到通用 PDF 解析。
    """
    try:
        import fitz
        doc = fitz.open(str(path))
        try:
            text_layer = "\n".join(page.get_text() for page in doc)
        finally:
            doc.close()
    except Exception:
        return None
    if _BOCD_VOUCHER_TITLE not in text_layer:
        return None
    vouchers = parse_bocd_vouchers(text_layer)
    if vouchers and any(v.get("amount") is not None or v.get("txn_ref") for v in vouchers):
        return vouchers
    return None


# ---------- OCR ----------

_OCR_ENGINE: dict[str, Any] = {}
_OCR_LOCK = None


def _ocr_lock():
    global _OCR_LOCK
    if _OCR_LOCK is None:
        import threading
        _OCR_LOCK = threading.Lock()
    return _OCR_LOCK


def _get_rapidocr():
    """RapidOCR 单例（模型加载 ~0.6s，复用）。不可用返回 None。"""
    if "rapid" in _OCR_ENGINE:
        return _OCR_ENGINE["rapid"]
    try:
        from rapidocr_onnxruntime import RapidOCR
        engine = RapidOCR()
        _OCR_ENGINE["rapid"] = engine
        return engine
    except Exception:
        _OCR_ENGINE["rapid"] = None
        return None


def _load_image(path: Path):
    """读图（纠正 EXIF 旋转），返回 BGR ndarray；失败返回 None。"""
    try:
        import numpy as np
        from PIL import Image, ImageOps
        with Image.open(str(path)) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            arr = np.asarray(img)
        import cv2
        return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    except Exception:
        return None


def ocr_items_from_image(path: Path) -> tuple[list[dict[str, Any]], str]:
    """图片 → OCR 文字框列表。返回 (items, engine)；items 元素含 x0/y0/x1/y1/text。"""
    engine = _get_rapidocr()
    if engine is not None:
        with _ocr_lock():
            try:
                img = _load_image(path)
                source = str(path) if img is None else img
                result, _ = engine(source)
            except Exception:
                result = None
        if result:
            items = []
            for box, text, score in result:
                try:
                    if score is not None and float(score) < 0.35:
                        continue
                except (TypeError, ValueError):
                    pass
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                items.append({"x0": min(xs), "y0": min(ys), "x1": max(xs), "y1": max(ys), "text": str(text)})
            if items:
                return items, "rapidocr"
    # 兜底：Tesseract（需本机安装且含 chi_sim 语言包）
    items = _tesseract_items(path)
    if items:
        return items, "tesseract"
    return [], ""


def _tesseract_items(path: Path) -> list[dict[str, Any]]:
    try:
        import pytesseract
        from PIL import Image, ImageOps
        with Image.open(str(path)) as img:
            data = pytesseract.image_to_data(ImageOps.exif_transpose(img).convert("RGB"),
                                             lang="chi_sim+eng", config="--psm 6",
                                             output_type=pytesseract.Output.DICT)
    except Exception:
        return []
    items = []
    n = len(data.get("text", []))
    for i in range(n):
        text = (data["text"][i] or "").strip()
        conf = data["conf"][i]
        try:
            if not text or float(conf) < 35:
                continue
        except (TypeError, ValueError):
            pass
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        items.append({"x0": x, "y0": y, "x1": x + w, "y1": y + h, "text": text})
    # 词块按行合并（tesseract 词级输出太碎）
    return _merge_tesseract_words(items)


def _merge_tesseract_words(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return items
    items = sorted(items, key=lambda t: (t["y0"], t["x0"]))
    merged: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for it in items:
        if cur and abs(it["y0"] - cur[-1]["y0"]) <= 12:
            cur.append(it)
        else:
            if cur:
                merged.append(_join_words(cur))
            cur = [it]
    if cur:
        merged.append(_join_words(cur))
    return merged


def _join_words(words: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "x0": min(w["x0"] for w in words), "y0": min(w["y0"] for w in words),
        "x1": max(w["x1"] for w in words), "y1": max(w["y1"] for w in words),
        "text": "".join(w["text"] for w in words),
    }


# ---------- OCR 行重组与字段解析 ----------

# 单元格分类：返回 (side, field, inline_value)
#   side: payer/payee/None   field: name/account/bank/amount/upper/None
# v1.4.4：field 增加 bank（付款人开户行：…），供回单归属判定
_PARTY_CELL_RE = re.compile(
    r"^(?P<side>[付收])[款萨]?"
    r"(?P<mid>[人方行])?"
    r"(?P<field>户名|名称|全称|户号|账户|账号|开户行|开户银行|开户网点|开户行名)?"
    r"[:：]?(?P<value>.*)$", re.X)
_PLAIN_NAME_RE = re.compile(r"^(?:户\s*名|全\s*称|名\s*称|客户名称|户号)$")
_PLAIN_ACCT_RE = re.compile(r"^(?:账\s*号|账\s*户|卡号)$")
_PLAIN_BANK_RE = re.compile(r"^开户行(?:名称|网点|名)?$|^开户网点$|^开户银行$")
_AMOUNT_CELL_RE = re.compile(r"^(?:小写金额|交易金额|金额)(?:[（(][^）)]{1,6}[）)])?[:：]?$")
_UPPER_CELL_RE = re.compile(r"^(?:大写金额|金额大写|金额[（(]大写[）)])[:：]?$")
_NOISE_CELL_RE = re.compile(
    r"^(验证码|校验码|打印次数|打印日期|打印时间|打印人员|经办|复核|授权|主管|制单|"
    r"风险提示|重要提示|温馨提示|电子回单|专用章|手续费|开户行号|行号|传票组\w*|交易币种|币种|借贷方向)$")
# 「付款行名称/收款行名称：xxx」——不能走通用付款人正则（mid=行 + field=名称 会误判成户名）
_BANK_LINE_CELL_RE = re.compile(r"^(?P<side>[付收])[款萨]?行(?:名称)?[:：]?(?P<value>.*)$")


def _classify_cell(text: str) -> tuple[str | None, str | None, str]:
    """识别一个 OCR 格子：付款/收款 侧、字段类型、格内冒号后的值。"""
    t = text.replace(" ", "").strip()
    if not t:
        return None, None, ""
    m = _BANK_LINE_CELL_RE.match(t)
    if m and (m.group("value") or len(t) <= 6):
        side = "payer" if m.group("side") == "付" else "payee"
        return side, "bank", (m.group("value") or "").strip()
    m = _PARTY_CELL_RE.match(t)
    if m:
        side = "payer" if m.group("side") == "付" else "payee"
        field = None
        if m.group("field") in ("户名", "名称", "全称", "户号"):
            field = "name"
        elif m.group("field") in ("账户", "账号"):
            field = "account"
        elif m.group("field") in ("开户行", "开户银行", "开户网点", "开户行名", "付款行", "收款行"):
            field = "bank"
        value = (m.group("value") or "").strip()
        # 「付款人：北京美乐达科技有限公司」——无字段名但冒号后直接是户名
        if field is None and value and re.fullmatch(r"[\u4e00-\u9fa5A-Za-z0-9（）()·]{4,40}", value):
            field = "name"
        if field is not None or (len(t) <= 3):
            return side, field, value
    if _PLAIN_NAME_RE.match(t):
        return None, "name", ""
    if _PLAIN_ACCT_RE.match(t):
        return None, "account", ""
    if _PLAIN_BANK_RE.match(t):
        return None, "bank", ""
    if _UPPER_CELL_RE.match(t):
        return None, "upper", ""
    if _AMOUNT_CELL_RE.match(t):
        return None, "amount", ""
    return None, None, ""


def _group_rows(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """按 y 中心聚类成视觉行，行内按 x 排序。"""
    its = sorted(items, key=lambda t: ((t["y0"] + t["y1"]) / 2, t["x0"]))
    rows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_cy = cur_h = 0.0
    for it in its:
        cy = (it["y0"] + it["y1"]) / 2
        h = max(it["y1"] - it["y0"], 1)
        if cur and abs(cy - cur_cy) <= max(12, 0.55 * max(h, cur_h)):
            cur.append(it)
            cur_cy = sum((t["y0"] + t["y1"]) / 2 for t in cur) / len(cur)
            cur_h = max(t["y1"] - t["y0"] for t in cur)
        else:
            if cur:
                rows.append(cur)
            cur, cur_cy, cur_h = [it], cy, h
    if cur:
        rows.append(cur)
    return [sorted(r, key=lambda t: t["x0"]) for r in rows]


def _row_cells(row: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """行内去重合并（OCR 偶发同框重复）。"""
    cells: list[dict[str, Any]] = []
    for it in row:
        if cells and it["text"] == cells[-1]["text"] and abs(it["x0"] - cells[-1]["x0"]) < 8:
            continue
        cells.append(it)
    return cells


def _column_anchors(rows: list[list[dict[str, Any]]]) -> tuple[float | None, float | None, float | None]:
    """付款人/收款人 竖排标签锚点（可能被拆成 付/款/人 三个碎片格）。

    返回 (payer_x1, payee_x0, boundary)；任一缺失返回 (None, None, None)。
    """
    cols: list[dict[str, Any]] = []  # {cx0, cx1, chars}
    for r in rows:
        for c in r:
            t = c["text"].replace(" ", "")
            if re.fullmatch(r"[付收款人方]{1,3}", t):
                hit = next((col for col in cols
                            if abs((col["cx0"] + col["cx1"]) / 2 - (c["x0"] + c["x1"]) / 2) < 30), None)
                if hit:
                    hit["chars"].update(t)
                    hit["cx0"], hit["cx1"] = min(hit["cx0"], c["x0"]), max(hit["cx1"], c["x1"])
                else:
                    cols.append({"cx0": c["x0"], "cx1": c["x1"], "chars": set(t)})
    payer = next((c for c in cols if "付" in c["chars"]), None)
    payee = next((c for c in cols if "收" in c["chars"]), None)
    if not (payer and payee and payee["cx0"] - payer["cx1"] > 40):
        return None, None, None
    return payer["cx1"], payee["cx0"], (payer["cx1"] + payee["cx0"]) / 2


def _account_value(cells: list[dict[str, Any]]) -> str:
    """账号取值：格内去空格后完整匹配；候选取最长（避免把 开户行号/验证码 粘进来）。"""
    best = ""
    for c in cells:
        tok = c["text"].replace(" ", "").strip()
        if re.fullmatch(r"[0-9A-Za-z\-]{6,32}", tok) and re.search(r"[0-9]", tok) and len(tok) > len(best):
            best = tok
    return best


def parse_receipt_ocr_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    """OCR 文字框 → 字段。两栏表格按锚点切栏，单栏按阅读顺序/顺序计数。"""
    fields: dict[str, Any] = {
        "receipt_no": "", "receipt_date": "", "payer_name": "", "payee_name": "",
        "payer_account": "", "payee_account": "", "payer_bank": "", "payee_bank": "",
        "issuing_bank": "", "amount": None, "txn_ref": "",
        "summary": "", "bank_hint": "",
    }
    rows = [_row_cells(r) for r in _group_rows(items)]
    row_texts = [unicodedata.normalize("NFKC", " ".join(c["text"] for c in r)) for r in rows]
    full_text = "\n".join(row_texts)

    payer_x1, payee_x0, boundary = _column_anchors(rows)
    two_col = boundary is not None

    section = "payer"                # 单栏：阅读顺序状态
    seq = {"name": 0, "account": 0}  # 单栏顺序计数（标签无侧别时）
    pending: dict[str, dict[str, Any]] = {}
    bank_pending: dict[str, dict[str, Any]] = {}  # 开户行取值挂起：等相邻行的行名格子

    def assign(field: str, side: str, value: str) -> None:
        key = f"payer_{field}" if side == "payer" else f"payee_{field}"
        if value and not fields.get(key):
            fields[key] = value

    for ri, r in enumerate(rows):
        cells = [c for c in r if not _NOISE_CELL_RE.match(c["text"].replace(" ", ""))]
        if not cells:
            continue
        # 行内侧别状态（单栏）：收款锚行之后一律 payee
        row_sides = [s for c in cells for s in [_classify_cell(c["text"])[0]] if s]
        if not two_col and "payee" in row_sides:
            section = "payee"
        elif not two_col and "payer" in row_sides:
            section = "payer"
        labels: list[tuple[int, str | None, str, str]] = []
        for idx, c in enumerate(cells):
            side, field, inline = _classify_cell(c["text"])
            if field:
                labels.append((idx, side, field, inline))
        if labels:
            for pos, (idx, side, field, inline) in enumerate(labels):
                end = labels[pos + 1][0] if pos + 1 < len(labels) else len(cells)
                value_cells = [c for c in cells[idx + 1:end]
                               if not _classify_cell(c["text"])[1] and not _classify_cell(c["text"])[0]]
                # 侧别：格内自带 > 两栏边界 > 行内锚状态 > 顺序计数
                eff_side = side
                if eff_side is None and two_col:
                    eff_side = "payer" if cells[idx]["x0"] < boundary else "payee"
                if eff_side is None and field in seq and not two_col:
                    want = "payer" if seq[field] == 0 else "payee"
                    key = f"payer_{field}" if want == "payer" else f"payee_{field}"
                    if not fields.get(key):
                        eff_side = want
                        seq[field] += 1
                if eff_side is None:
                    eff_side = section
                if field == "name":
                    value = "".join(c["text"] for c in value_cells).strip()
                    if inline:
                        value = inline + value
                    if value:
                        key = "payer_name" if eff_side == "payer" else "payee_name"
                        pending.setdefault(key, {"value": value, "row": ri,
                                                 "x0": value_cells[0]["x0"] if value_cells else cells[idx]["x1"]})
                elif field == "account":
                    value = _account_value(value_cells) or re.sub(r"[^0-9A-Za-z\-]", "", inline)
                    assign("account", eff_side, value)
                elif field == "bank":
                    # v1.4.4：开户行逐侧存（归属判定：出单行对上哪侧 = 那侧是回单所属单位）
                    value = "".join(c["text"] for c in value_cells).strip()
                    if inline:
                        value = inline + value
                    value = re.split(r"开户行号|行号|账号", value)[0].strip()
                    if value and bank_keyword(value):
                        assign("bank", eff_side, value)
                    else:
                        # 取值不在本标签直接后随格里（中信等版式把值排到别的标签后面、
                        # 建行把行名断到上一行）：同侧跨标签找第一个含行名的格子，
                        # 再不行挂起等相邻行的区域扫描
                        next_bank = next((labels[q][0] for q in range(pos + 1, len(labels))
                                          if labels[q][2] == "bank"), len(cells))
                        for c in cells[idx + 1:next_bank]:
                            if bank_keyword(c["text"]):
                                assign("bank", eff_side, c["text"].strip())
                                break
                        else:
                            key = "payer_bank" if eff_side == "payer" else "payee_bank"
                            if not fields.get(key):
                                bank_pending.setdefault(key, {"row": ri})
        else:
            # 无标签行：户名换行续行拼接
            for key in list(pending):
                pend = pending[key]
                if pend["row"] == ri - 1:
                    zone_cells = cells
                    if two_col:
                        want_left = (key == "payer_name")
                        zone_cells = [c for c in cells if (c["x0"] < boundary) == want_left]
                    cont = "".join(c["text"] for c in zone_cells).strip()
                    if cont and ":" not in cont and "：" not in cont and not _NAME_SUFFIX_RE.search(pend["value"]):
                        pend["value"] += cont
                        pend["row"] = ri

    # 开户行兜底（v1.4.4）：标签行没取到值的侧，从正文区域（跳过回单抬头）按栏找行名格子。
    # 两栏按边界分侧；单栏按阅读顺序先到先得（付款侧优先，收款侧取下一个没用的）。
    if bank_pending:
        cut = 0
        for i, r2 in enumerate(rows):
            joined = "".join(c["text"] for c in r2)
            if re.search(r"付款|收款|户名|全称|账号|开户行", joined):
                cut = i
                break
        candidates: list[tuple[float, dict[str, Any], str]] = []
        for r2 in rows[cut:]:
            for c in r2:
                t = c["text"].strip()
                if _NOISE_CELL_RE.match(t.replace(" ", "")) or _classify_cell(t)[1]:
                    continue
                if bank_keyword(t):
                    candidates.append((c["x0"], c, t))
        used_ids: set[int] = set()
        for key in ("payer_bank", "payee_bank"):
            if key not in bank_pending or fields.get(key):
                continue
            want_left = (key == "payer_bank")
            for x0, c, t in candidates:
                if id(c) in used_ids:
                    continue
                if two_col and (x0 < boundary) != want_left:
                    continue
                fields[key] = t
                used_ids.add(id(c))
                break

    for key, pend in pending.items():
        value = pend["value"].strip()
        if value and not fields.get(key):
            fields[key] = value

    # 兜底：户名缺失 → 行文本里按顺序找公司户名（排除银行网点）
    if not fields["payer_name"] or not fields["payee_name"]:
        payer, payee = _pick_names(full_text)
        fields["payer_name"] = fields["payer_name"] or payer
        fields["payee_name"] = fields["payee_name"] or payee
    # 兜底：账号缺失 → 长数字串按序取（排除验证码/客户号/时间戳所在行）
    if not fields["payer_account"] or not fields["payee_account"]:
        banned: set[str] = set()
        for text in row_texts:
            if re.search(r"验证码|校验码|客户号|时间戳|行号|传票组|打印次数|手机", text):
                banned.update(re.findall(r"[0-9]{4,}", text))
        accounts = []
        for match in re.findall(r"[0-9A-Za-z\-]{8,32}", full_text):
            token = match.strip("-")
            if re.fullmatch(r"[0-9]{8,25}", token) and token not in banned and token not in accounts:
                accounts.append(token)
        if accounts:
            if not fields["payer_account"]:
                fields["payer_account"] = accounts[0]
            if not fields["payee_account"] and len(accounts) > 1:
                fields["payee_account"] = accounts[1]

    # 全局字段：金额 / 日期 / 单号 / 流水 / 摘要
    fields["amount"] = _extract_amount(full_text)
    if fields["amount"] is None:
        upper = re.search(r"(?:大写金额|金额大写|金额\s*[（(]\s*大写\s*[）)]|人民币)[^0-9\n]{0,6}([零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整]+)", full_text)
        if upper:
            fields["amount"] = upper_amount_to_number(upper.group(1))
        if fields["amount"] is None:
            upper2 = re.search(r"[（(]\s*大写\s*[）)]\s*[:：]?\s*([零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整]+)", full_text)
            if upper2:
                fields["amount"] = upper_amount_to_number(upper2.group(1))
    fields["receipt_date"] = _extract_date(full_text)
    fields["receipt_no"] = _extract_labeled(
        full_text, ("电子回单号码", "电子回单号", "回单号码", "回单编号", "回单号", "凭证字号", "凭证号", "单编号", "单编"))
    if not fields["receipt_no"]:
        fields["receipt_no"] = _extract_receipt_no_fuzzy(full_text)
    fields["txn_ref"] = _extract_labeled(
        full_text, ("交易流水号", "核心流水号", "业务流水号", "交易流水", "流水号", "业务编号", "参考号"))
    for label in ("用途", "摘要", "附言", "备注"):
        match = re.search(label + r"[:：]?\s*([^\n]{2,40})", full_text)
        if match:
            value = match.group(1).strip()
            value = re.split(r"\s{2,}", value)[0].strip()
            if value and not _TECHNICAL_SUMMARY_RE.match(value) and not re.match(r"^(人民币|网上银行|跨行$|普通汇兑$)", value):
                fields["summary"] = value
                break
    # 出单行（v1.4.4）：回单抬头前几行优先，其次银行章所在行
    fields["issuing_bank"] = issuing_bank_from_lines(row_texts[:5])
    if not fields["issuing_bank"]:
        fields["issuing_bank"] = issuing_bank_from_lines(
            [t for t in row_texts if "专用章" in t])
    for bank in ("工商银行", "中国银行", "建设银行", "农业银行", "招商银行", "民生银行", "交通银行",
                 "邮储银行", "中信银行", "南京银行", "杭州银行", "成都银行", "邯郸银行", "河北银行",
                 "东莞农村商业银行", "农村商业银行"):
        if bank in full_text:
            fields["bank_hint"] = bank
            break
    return fields


# ---------- Word COM（文字层损坏的 PDF 救场）----------

_WORD_APP: Any = None
_WORD_LOCK = None


def _word_pdf_text(path: Path) -> str:
    """Word 打开 PDF 并转 docx，抽出全部文本（含表格）。需本机装有 Word。

    Flask 是多线程的：COM 对象跨线程使用要每次 CoInitialize，且整个
    打开/转换过程串行（_WORD_LOCK），避免两个请求同时操作同一个 Word 实例。
    """
    global _WORD_APP
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return ""
    with _word_lock():
        return _word_pdf_text_locked(path)


def _word_lock():
    global _WORD_LOCK
    if _WORD_LOCK is None:
        import threading
        _WORD_LOCK = threading.Lock()
    return _WORD_LOCK


def _word_pdf_text_locked(path: Path) -> str:
    global _WORD_APP
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return ""
    try:
        pythoncom.CoInitialize()
        app = _WORD_APP
        if app is None:
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            app.DisplayAlerts = 0
            _WORD_APP = app
        docx_path = Path(tempfile.gettempdir()) / f"fund_receipt_{os.getpid()}_{id(path)}.docx"
        doc = app.Documents.Open(str(path.resolve()), ConfirmConversions=False, ReadOnly=True)
        try:
            doc.SaveAs2(str(docx_path.resolve()), FileFormat=16)
        finally:
            doc.Close(False)
        from docx import Document
        d = Document(str(docx_path))
        parts = [p.text for p in d.paragraphs if p.text.strip()]
        for tbl in d.tables:
            for row in tbl.rows:
                cells = [c.text.strip().replace("\n", "") for c in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
        try:
            docx_path.unlink()
        except OSError:
            pass
        return "\n".join(parts)
    except Exception:
        # Word 状态可能已坏：丢弃实例，下次重建
        try:
            if _WORD_APP is not None:
                _WORD_APP.Quit()
        except Exception:
            pass
        _WORD_APP = None
        return ""
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def atexit_quit_word() -> None:
    global _WORD_APP
    if _WORD_APP is not None:
        try:
            _WORD_APP.Quit()
        except Exception:
            pass
        _WORD_APP = None


try:
    import atexit as _atexit
    _atexit.register(atexit_quit_word)
except Exception:
    pass


# ---------- PDF 主流程 ----------

def _fields_score(fields: dict[str, Any] | None) -> int:
    """识别质量打分：用于在文字层 / Word 重排 / OCR 之间选最好的那份。"""
    if not fields:
        return -1
    score = 0
    if fields.get("amount") is not None:
        score += 2
    if fields.get("payer_name"):
        score += 1
    if fields.get("payee_name"):
        score += 1
    if fields.get("receipt_no") or fields.get("txn_ref"):
        score += 1
    if fields.get("receipt_date"):
        score += 1
    return score


def _fields_good(fields: dict[str, Any] | None) -> bool:
    """关键字段是否足以认定识别成功。

    v1.6.2 放宽：手续费类回单只有一个当事人（收款方就是出单银行，PDF 里没有
    「收款人名称」字段），旧规则要求 payer+payee 齐全，导致中国银行「客户付费回单」
    的文字层明明读出了金额/日期/户名/回单号，却被判失败后交给 OCR，最终 unparsed。
    改为「金额 + 单号 + 任一侧户名」即算成功。
    """
    if not fields:
        return False
    score = 0
    if fields.get("amount") is not None:
        score += 1
    if fields.get("payer_name") and fields.get("payee_name"):
        score += 2
    elif fields.get("payer_name") or fields.get("payee_name"):
        score += 1
    if fields.get("receipt_no") or fields.get("txn_ref"):
        score += 1
    return score >= 3


def _pdf_render_ocr(path: Path, zoom: float = 3.0) -> dict[str, Any] | None:
    """PDF 无文字层时的 OCR 路径（扫描件/截图转的 PDF）。

    每页先取「内嵌原图」直接 OCR（图片转 PDF 时原图分辨率最高，重渲染反而糊），
    不行再把整页按 zoom 渲染成图片 OCR。
    """
    try:
        import fitz
    except ImportError:
        return None
    try:
        doc = fitz.open(str(path))
    except Exception:
        return None
    try:
        import tempfile as _tf
        with _tf.TemporaryDirectory(prefix="fund_ocr_") as tmp:
            tmp_dir = Path(tmp)
            best: dict[str, Any] | None = None

            def try_ocr(img_path: Path) -> dict[str, Any] | None:
                items, engine = ocr_items_from_image(img_path)
                if not items:
                    return None
                fields = parse_receipt_ocr_items(items)
                fields["parse_source"] = f"ocr-{engine}"
                return fields

            def keep(fields: dict[str, Any] | None) -> dict[str, Any] | None:
                """记录当前最好的一份。放宽 _fields_good 后，内嵌小图（logo/水印）
                也可能凑够分数，不能一命中就返回——那样会丢掉只有整页渲染才读到的回单号。"""
                nonlocal best
                if fields is None:
                    return None
                if best is None or _fields_score(fields) > _fields_score(best):
                    best = fields
                elif not (best.get("receipt_no") or best.get("txn_ref")) and (
                        fields.get("receipt_no") or fields.get("txn_ref")):
                    best = {**best, "receipt_no": fields.get("receipt_no") or "",
                            "txn_ref": fields.get("txn_ref") or best.get("txn_ref", "")}
                # 分数够高且拿到单号 → 可以提前收工
                if best and _fields_good(best) and (best.get("receipt_no") or best.get("txn_ref")) \
                        and _fields_score(best) >= 5:
                    return best
                return None

            for page in doc:
                # 内嵌原图（按显示尺寸从大到小，截图为正文、小图为 logo）
                embedded: list[tuple[int, bytes, str]] = []
                try:
                    for info in page.get_images(full=True):
                        base = doc.extract_image(info[0])
                        embedded.append((base["width"] * base["height"], base["image"], base["ext"]))
                except Exception:
                    embedded = []
                embedded.sort(reverse=True)
                for rank, (_, blob, ext) in enumerate(embedded):
                    img_path = tmp_dir / f"page_{page.number}_emb{rank}.{ext}"
                    try:
                        img_path.write_bytes(blob)
                    except OSError:
                        continue
                    done = keep(try_ocr(img_path))
                    if done:
                        return done
                # 整页渲染兜底
                try:
                    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                    img_path = tmp_dir / f"page_{page.number}.png"
                    pix.save(str(img_path))
                    done = keep(try_ocr(img_path))
                    if done:
                        return done
                except Exception:
                    continue
            return best
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def split_pdf_pages(src: Path, out_dir: Path, stem: str) -> list[tuple[Path, int]]:
    """把多页 PDF 按页拆成单页 PDF，返回 [(单页文件, 原页号)]。

    银行电子回单常把多张回单合并成一个 PDF（网银批量下载）。
    回单匹配是「一张回单 ↔ 一条流水」，所以必须先按页拆开才能逐张解析。
    逻辑参考「小河狸 PDF 编辑器」的按页拆分（pypdf PdfReader/PdfWriter）。

    - 单页 PDF：直接返回 [(原文件, 1)]，不额外落盘，避免无谓的副本。
    - 无文字层且多页：也按页拆，交给后续解析判为 unparsed 进待确认队列。
    - 加密 PDF 打不开：返回空列表，由调用方按整份处理并提示。
    """
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        return []
    try:
        reader = PdfReader(str(src))
        total = len(reader.pages)
    except Exception:
        return []
    if total <= 1:
        return [(src, 1)]
    out_dir.mkdir(parents=True, exist_ok=True)
    result: list[tuple[Path, int]] = []
    for idx in range(total):
        writer = PdfWriter()
        try:
            writer.add_page(reader.pages[idx])
            out_path = out_dir / f"{stem}_p{idx + 1}.pdf"
            with open(out_path, "wb") as fh:
                writer.write(fh)
        except Exception:
            continue
        result.append((out_path, idx + 1))
    return result


_RECEIPT_TITLE = re.compile(r'(?:电子(?:银行)?回单|转账回单|业务回单|付款回单|收款回单|交易回单|银行回单|电子凭证)(?![编号号码])')
_RECEIPT_NUMBER = re.compile(r'回单(?:编[号码]|号(?:码)?)[：:]?[0-9A-Za-z-]{4,}')


def _pdf_lines(page):
    import fitz

    return [(line['bbox'], ''.join(span['text'] for span in line['spans']))
            for block in page.get_text('dict', flags=fitz.TEXTFLAGS_TEXT)['blocks'] for line in block.get('lines', ())]


def _receipt_regions(boxes, bounds):
    """Split on repeated titles, or numbered receipt headers, in reading order."""
    def anchors(pattern):
        hits = []
        for x0, y0, x1, y1, raw in boxes:
            line = clean_text(unicodedata.normalize('NFKC', raw))
            if len(line) <= 38 and not re.match(r'^(提示|备注|说明|温馨提示|注[:：])', line) and pattern.search(line):
                if not any(abs(y0 - y) < 12 and abs(x0 - x) < bounds.width * .27 for x, y in hits):
                    hits.append((x0, y0))
        return sorted(hits, key=lambda point: (point[1], point[0]))

    marks = anchors(_RECEIPT_TITLE)
    is_title = len(marks) > 1
    if not is_title:
        marks = anchors(_RECEIPT_NUMBER)
    if len(marks) < 2:
        return []
    import fitz
    groups = []
    for x, y in marks:
        if not groups or y - groups[-1][0][1] > 22:
            groups.append([])
        groups[-1].append((x, y))
    if not is_title and any(len(group) > 1 for group in groups):
        return []
    margin = 14 if is_title else min(45, (groups[1][0][1] - groups[0][0][1]) / 4)
    edges = [bounds.y0] + [max(bounds.y0, group[0][1] - margin) for group in groups[1:]] + [bounds.y1]
    regions = []
    for index, group in enumerate(groups):
        group.sort()
        dividers = [bounds.x0, *((a[0] + b[0]) / 2 for a, b in zip(group, group[1:])), bounds.x1]
        regions.extend(fitz.Rect(left, edges[index], right, edges[index + 1]) for left, right in zip(dividers, dividers[1:]))
    return regions


def receipt_pdf_parts(raw, filename):
    import hashlib
    import fitz

    result = []
    digest = hashlib.sha256(raw).hexdigest()
    with fitz.open(stream=raw, filetype='pdf') as pdf:
        if pdf.needs_pass or not len(pdf):
            raise ValueError('PDF 无法读取，请检查是否加密或损坏')
        if len(pdf) > 100:
            raise ValueError('合并回单超过 100 页，请分拆后导入')
        for index, page in enumerate(pdf):
            if page.rotation:
                page.remove_rotation()
            lines = _pdf_lines(page)
            regions = _receipt_regions([(*rect, content) for rect, content in lines], page.rect)
            items = []
            if not regions and not _fields_good(parse_receipt_text(page.get_text(sort=True))):
                with tempfile.TemporaryDirectory(prefix='ceo_receipt_') as folder:
                    scale = min(3, 2400 / max(page.rect.width, page.rect.height))
                    image = Path(folder) / 'page.png'
                    page.get_pixmap(matrix=fitz.Matrix(scale, scale)).save(image)
                    try:
                        items, _ = ocr_items_from_image(image)
                    except (OSError, RuntimeError):
                        pass
                for item in items:
                    for key in ('x0', 'y0', 'x1', 'y1'):
                        item[key] /= scale
                regions = _receipt_regions([(i['x0'], i['y0'], i['x1'], i['y1'], i['text']) for i in items], page.rect)
            if not regions:
                fields = parse_pdf_receipt_region(page, page.rect, lines, items)
                if len(pdf) == 1:
                    result.append((filename, raw, None, fields, None))
                else:
                    with fitz.open() as single:
                        single.insert_pdf(pdf, from_page=index, to_page=index)
                        result.append((f'{Path(filename).stem}（第{index+1}页）.pdf', single.tobytes(), f'{digest}:{index}', fields, None))
                continue
            for part, region in enumerate(regions, 1):
                fields = parse_pdf_receipt_region(page, region, lines, items)
                with fitz.open() as single:
                    target = single.new_page(width=region.width, height=region.height)
                    target.show_pdf_page(target.rect, pdf, index, clip=region)
                    name = f'{Path(filename).stem}（第{index+1}页·第{part}笔）.pdf'
                    old_key = digest if len(pdf) == 1 else f'{digest}:{index}'
                    result.append((name, single.tobytes(garbage=4, deflate=True), f'{digest}:{index}:{part}', fields, old_key))
    return result


def parse_pdf_receipt_region(page, region, lines, items=()):
    import fitz

    if not items:
        items = [dict(zip(('x0', 'y0', 'x1', 'y1', 'text'), (*bbox, text))) for bbox, text in lines if text.strip()]
    inside = [i for i in items if region.contains(fitz.Point((i['x0'] + i['x1']) / 2, (i['y0'] + i['y1']) / 2))]
    text_fields = parse_receipt_text(page.get_text(clip=region, sort=True))
    if not inside:
        return text_fields
    normalized = [dict(i, text=re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', i['text'].strip())) for i in inside]
    layout_fields = parse_receipt_ocr_items(normalized)
    for cell in normalized:
        line = cell['text']
        if _RECEIPT_TITLE.search(line) and bank_keyword(line):
            layout_fields['issuing_bank'] = bank_keyword(line)
            break
    return {key: layout_fields.get(key) or value for key, value in text_fields.items()}


def extract_pdf_fields(path: Path) -> dict[str, Any] | None:
    """提取 PDF 回单字段：文字层 → Word 重排 → 页面渲染 OCR，取识别质量最好的一份。

    v1.6.2：旧实现是「文字层不够好就 return ocr_fields」，即使文字层已经读出
    金额/单号，也会被质量更差的 OCR 结果覆盖（中国银行手续费回单就是这么丢的）。
    改为各路径都打分，选分数最高的。
    """
    # 1. 文字层
    text_layer = ""
    try:
        import fitz
        doc = fitz.open(str(path))
        try:
            text_layer = "\n".join(page.get_text() for page in doc)
        finally:
            doc.close()
    except Exception:
        text_layer = ""
    if clean_text(text_layer):
        fields = parse_receipt_text(text_layer)
        fields["parse_source"] = "text-layer"
        if _fields_good(fields):
            return fields
        best = fields
        # 2. 文字层不够好 → Word 重排
        word_text = _word_pdf_text(path)
        if clean_text(word_text):
            wfields = parse_receipt_text(word_text)
            wfields["parse_source"] = "word"
            if _fields_good(wfields):
                return wfields
            if _fields_score(wfields) > _fields_score(best):
                best = wfields
        # 3. 渲染 OCR（文字层是乱码但确实存在时也会走到这）
        ocr_fields = _pdf_render_ocr(path)
        if ocr_fields and _fields_score(ocr_fields) > _fields_score(best):
            best = ocr_fields
        if best.get("amount") is not None or best.get("receipt_no") or best.get("txn_ref"):
            return best
        return None
    # 无文字层：直接渲染 OCR（Word 对纯图片 PDF 无能为力，实测乱码）
    return _pdf_render_ocr(path)


def parse_receipt_file(path: Path) -> dict[str, Any]:
    """解析回单文件，返回字段与解析状态。"""
    suffix = path.suffix.lower()
    if suffix not in RECEIPT_FILE_TYPES:
        return {"parse_status": "unsupported", "fields": {}}
    if suffix == ".pdf":
        # v1.7.8：成都银行「电子银行交易凭证」一页可打印多张 → 逐张解析（vouchers）
        vouchers = extract_pdf_vouchers(path)
        if vouchers:
            has_any_key = any(
                v.get("receipt_no") or v.get("txn_ref") or v.get("amount") is not None for v in vouchers)
            return {
                "parse_status": "parsed" if has_any_key else "unparsed",
                "fields": vouchers[0],
                "vouchers": vouchers,
            }
        fields = extract_pdf_fields(path)
        if fields is None:
            return {"parse_status": "unparsed", "fields": {}}
    else:
        items, engine = ocr_items_from_image(path)
        if not items:
            return {"parse_status": "unparsed", "fields": {}}
        fields = parse_receipt_ocr_items(items)
        fields["parse_source"] = f"ocr-{engine}"
    has_key = fields.get("receipt_no") or fields.get("txn_ref") or fields.get("amount") is not None
    return {
        "parse_status": "parsed" if has_key else "unparsed",
        "fields": fields,
    }


def safe_file_name(text: str, limit: int = 30) -> str:
    """生成规范文件名片段：去非法字符，限长。"""
    text = re.sub(r"[\\/:*?\"<>|\s]+", "", str(text or ""))
    return text[:limit] or "未知"


def account_digits(account: Any) -> str:
    """账号归一（比对用）：去空格/横线，保留字母数字。"""
    return re.sub(r"[^0-9A-Za-z]", "", str(account or "")).upper()
