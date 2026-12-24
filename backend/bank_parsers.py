#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""银行流水解析器：识别多家银行流水格式并归一化为标准交易记录。

设计要点：
1. 先在工作表前 20 行内定位表头行（按字段类别命中数判定）。
2. 通过表头指纹识别银行格式（工行/中行/民生/招行），未命中走通用列映射。
3. 从表头上方区域提取账户元数据（账号/户名/开户行/期初余额）。
4. 逐行归一化为标准记录，并计算去重键 unique_key。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 表头列映射规则：标准字段 -> 候选表头关键词（按优先级，先命中先得）
# ---------------------------------------------------------------------------
HEADER_RULES: list[tuple[str, list[str]]] = [
    # v1.4.6：自资金助手 1.8.7 移植；尾部保留 CEO 1.4.5 既有别名（老用户导出的 Excel/CSV
    # 表头如「收支标志」「对方账户名」须继续识别）。名称类只加「…名称/户名/单位」全称，
    # 不加裸「付款方/收款方」：新解析器的开头/包含匹配没有旧版的名字词守卫，会抢走账号列。
    ("txn_date", ["交易日期", "交易日", "记账日期", "交易日期/时间", "日期", "转账时间", "入账日期"]),
    ("txn_datetime", ["交易时间", "交易日期时间", "发生时间"]),
    ("direction_flag", ["借贷标志", "借贷标识", "借贷", "借贷方向", "收支标志", "收/支", "收付标志", "收/付款标志", "方向", "标志"]),
    ("debit_amount", ["借方金额", "借方发生额", "转出金额", "支出金额", "支出", "借方", "借", "付款金额"]),
    ("credit_amount", ["贷方金额", "贷方发生额", "转入金额", "收入金额", "收入", "贷方", "贷", "收款金额"]),
    ("signed_amount", ["交易金额", "发生金额", "发生额", "金额"]),
    ("balance", ["交易后余额", "账户余额", "余额"]),
    ("counterparty_name", ["对方单位", "对方账号名称", "对方账户名称", "对方户名", "对方名称", "对手方", "对手户名", "交易对手", "对方",
                           "对方单位名称", "对方账户名", "对手方名称", "交易对手名称"]),
    ("counterparty_account", ["对方账号", "对方账户", "对手方账号", "对手账号", "对方银行账号"]),
    ("counterparty_bank", ["对方开户行", "对方行名", "对方行号", "对手方银行", "对手银行"]),
    ("payer_name", ["付款人名称", "付款人户名", "付款人", "付款方名称", "付款方户名", "付款账户名称", "付款户名"]),
    ("payer_account", ["付款人账号", "付款人账户", "付款方账号", "付款账号"]),
    ("payee_name", ["收款人名称", "收款人户名", "收款人", "收款方名称", "收款方户名", "收款账户名称", "收款户名"]),
    ("payee_account", ["收款人账号", "收款人账户", "收款方账号", "收款账号"]),
    ("summary", ["摘要", "客户附言", "附言", "备注", "用途摘要"]),
    ("purpose", ["用途"]),
    ("biz_type", ["业务类型", "交易类型", "业务种类"]),
    ("txn_ref", ["交易流水号", "主机交易流水号", "流水号", "凭证号码", "凭证号", "参考号"]),
    ("receipt_info", ["回单个性化信息", "回单信息"]),
    ("own_account", ["本方账号", "本方账户", "账号", "银行账号", "账户号码"]),
]

# 这些别名只匹配完整列名，避免把「借贷标志」或「对方开户行」当作其他字段。
EXACT_HEADER_ALIASES = {"借", "贷", "对方"}
AMOUNT_FIELDS = {"debit_amount", "credit_amount", "signed_amount"}
# 表头行判定：至少命中 3 个不同字段类别
HEADER_MIN_CATEGORIES = 3

# 元数据标签：出现在表头上方区域，取同行或右侧相邻非空单元格作为值
# 注意：account_name 必须在 account_no 之前，避免"账户名称"被"账号"类标签误抓
META_LABELS: list[tuple[str, list[str]]] = [
    ("account_name", ["账户名称", "账号名称", "户名", "客户名称"]),
    ("account_no", ["查询账号", "银行账号", "账户号码", "账号", "账户"]),
    ("branch", ["开户机构", "开户网点"]),
    ("opening_balance", ["期初余额", "对账单期初余额", "起始余额"]),
    ("period_start", ["起始日期", "查询开始日期", "开始日期"]),
    ("period_end", ["截至日期", "查询结束日期", "结束日期"]),
]


def cell_to_text(value: Any) -> str:
    """把单元格值转成干净的文本；整数不带小数点。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value).strip()


def clean_amount_text(value: Any) -> str:
    """金额文本清洗：去千分位、货币符号、空格。"""
    text = cell_to_text(value).replace(",", "").replace("，", "")
    text = re.sub(r"[￥¥元\s]", "", text)
    return text


def parse_money(value: Any) -> float | None:
    text = clean_amount_text(value)
    if not text or text in {"-", "--", "—"}:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    if text.startswith("-"):
        negative = not negative
        text = text[1:]
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def parse_date_text(value: Any) -> tuple[str, str]:
    """解析日期（可含时间），返回 (YYYY-MM-DD, HH:MM:SS)。失败返回 ("", "")。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d"), value.strftime("%H:%M:%S")
    text = cell_to_text(value).strip()
    if not text:
        return "", ""
    time_part = ""
    # 日期时间一起
    match = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?", text)
    if match:
        year, month, day, hour, minute = match.groups()[:5]
        second = match.group(6) or "00"
        return f"{year}-{int(month):02d}-{int(day):02d}", f"{int(hour):02d}:{int(minute):02d}:{int(second):02d}"
    # 纯日期
    match = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?$", text)
    if match:
        year, month, day = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}", ""
    # 8 位数字 YYYYMMDD
    match = re.match(r"^(\d{4})(\d{2})(\d{2})$", text)
    if match:
        year, month, day = match.groups()
        return f"{year}-{month}-{day}", ""
    # Excel 序列日期
    try:
        number = float(text)
    except ValueError:
        return "", ""
    if 20000 < number < 80000:  # 合理的 Excel 日期序列范围
        base = datetime(1899, 12, 30)
        moment = base + timedelta(days=number)
        return moment.strftime("%Y-%m-%d"), moment.strftime("%H:%M:%S")
    return "", ""


def parse_time_text(value: Any) -> str:
    text = cell_to_text(value).strip()
    match = re.match(r"^(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$", text)
    if match:
        hour, minute, second = match.groups()
        return f"{int(hour):02d}:{int(minute):02d}:{int(second or 0):02d}"
    return ""


def is_valid_ref(ref: str) -> bool:
    """流水号/回单号是否有效（排除全 0 占位符等）。"""
    if not ref or len(ref) < 6:
        return False
    if set(ref) <= {"0"}:
        return False
    if ref.upper() in {"N/A", "NA", "NULL", "NONE"}:
        return False
    return True


def normalize_name(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip()


def normalize_header_label(value: str) -> str:
    """表头/标签归一化：去空格、去掉 [英文说明] 与尾部冒号。"""
    text = re.sub(r"\s+", "", str(value or ""))
    text = re.split(r"[\[【（(]", text, maxsplit=1)[0]
    return text.rstrip("：:").strip()


def map_header_columns(header: list[str]) -> dict[str, int]:
    """把表头行映射为 标准字段 -> 列下标。三轮匹配：相等 > 开头 > 包含。"""
    mapping: dict[str, int] = {}
    used: set[int] = set()
    normalized = [normalize_header_label(cell_to_text(cell)) for cell in header]
    for mode in ("eq", "startswith", "contains"):
        for field, candidates in HEADER_RULES:
            if field in mapping or (field == "own_account" and mode != "eq"):
                continue
            for cand in candidates:
                if mode != "eq" and cand in EXACT_HEADER_ALIASES:
                    continue
                for idx, head in enumerate(normalized):
                    if idx in used or not head:
                        continue
                    hit = head == cand if mode == "eq" else (
                        head.startswith(cand) if mode == "startswith" else cand in head
                    )
                    if hit:
                        mapping[field] = idx
                        used.add(idx)
                        break
                if field in mapping:
                    break
    return mapping


def header_category_hits(col_map: dict[str, int]) -> int:
    """表头命中的字段类别数（金额类合并计 1）。"""
    categories = set(col_map)
    if categories & AMOUNT_FIELDS:
        categories -= AMOUNT_FIELDS
        categories.add("amount")
    return len(categories)


def detect_format(col_map: dict[str, int], header: list[str]) -> str:
    """通过表头指纹识别银行格式。"""
    fields = set(col_map)
    header_text = "|".join(normalize_name(cell_to_text(cell)) for cell in header)
    if "凭证号" in header_text and "direction_flag" in fields and "credit_amount" in fields:
        return "工商银行"
    if "对手方" in header_text and "收款账号" in header_text and "balance" in fields:
        # 北京银行企业网银「明细下载」：对手方/对手方账号/对手方银行 + 收款人/收款账号
        return "北京银行"
    if "payer_name" in fields and "payee_name" in fields:
        return "中国银行"
    if "主机交易流水号" in header_text:
        return "民生银行"
    if "起息日" in header_text:
        return "招商银行"
    return "通用格式"


def _merge_header_rows(top: list[Any], bottom: list[Any], prefer_top: bool = True) -> list[str]:
    """两行表头合并。

    部分银行导出的是两行表头（「金额」跨列 + 下一行「转出金额/转入金额」），
    只按单行识别会因为「日期」和「金额」分处两行而找不到表头。
    跨列标题会把两列合成一个「金额」，此时必须以子表头为准（prefer_top=False），
    否则转出/转入会被并成一个有符号金额，方向就靠猜了。
    """
    width = max(len(top), len(bottom))
    merged = []
    for idx in range(width):
        upper = cell_to_text(top[idx] if idx < len(top) else "")
        lower = cell_to_text(bottom[idx] if idx < len(bottom) else "")
        merged.append(upper if prefer_top else lower)
        merged[idx] = merged[idx] or (lower if prefer_top else upper)
    return merged


def find_header_row(rows: list[list[Any]], scan_limit: int = 40) -> tuple[int, dict[str, int], int] | None:
    """在前 scan_limit 行内寻找表头行，返回 (行下标, 列映射, 表头占用行数)。

    v1.6.2：扫描范围 20 → 40 行（有的银行前面有 20 多行说明/汇总），
    并支持两行表头（上行跨列标题 / 下行子表头两种合并方向都试）。
    """
    best: tuple[int, dict[str, int], int] | None = None
    best_rank = (0, 0, 0, -1)
    for idx in range(min(len(rows), scan_limit)):
        single = rows[idx]
        variants: list[tuple[list[Any], int]] = [(single, 1)]
        if idx + 1 < len(rows):
            # 先试「以子表头为准」：跨列标题会把转出/转入并成一个金额，方向就只能靠猜
            for prefer_top in (False, True):
                merged = _merge_header_rows(single, rows[idx + 1], prefer_top)
                if merged != [cell_to_text(cell) for cell in single]:
                    variants.append((merged, 2))
        for header, span in variants:
            col_map = map_header_columns(header)
            if not {"txn_date", "txn_datetime"}.intersection(col_map) or not AMOUNT_FIELDS.intersection(col_map):
                continue
            hits = header_category_hits(col_map)
            amount_cols = len(AMOUNT_FIELDS & set(col_map))
            if hits < HEADER_MIN_CATEGORIES:
                continue
            # 命中类别相同时：借方/贷方分列更可信；单行表头优先于「元信息行+表头」误合并；
            # 同样条件下取更靠下的一行（真正的表头在说明/账号行之后）。
            rank = (hits, amount_cols, 1 if span == 1 else 0, idx)
            if rank > best_rank:
                best = (idx, col_map, span)
                best_rank = rank
    return best


def extract_metadata(rows: list[list[Any]], header_row_idx: int) -> dict[str, str]:
    """从表头上方区域提取账户元数据（标签 + 相邻值）。"""
    meta: dict[str, str] = {}
    region = rows[:header_row_idx]
    for row in region:
        texts = [cell_to_text(cell) for cell in row]
        for col_idx, text in enumerate(texts):
            if not text:
                continue
            inline = re.split(r"[:：]", text, maxsplit=1)
            clean = normalize_header_label(inline[0])
            for key, labels in META_LABELS:
                if key in meta or not clean:
                    continue
                if clean not in {normalize_header_label(label) for label in labels}:
                    continue
                # 值优先取标签单元格自身冒号后的内容，其次右侧相邻非空单元格
                value = inline[1].strip() if len(inline) > 1 else ""
                if not value:
                    for next_idx in range(col_idx + 1, len(texts)):
                        if texts[next_idx]:
                            value = texts[next_idx]
                            break
                if value:
                    meta[key] = value
                break
    return meta


def extract_receipt_ref(text: str) -> str:
    """从回单个性化信息中提取支付交易序号。"""
    match = re.search(r"支付交易序号[:：]\s*([A-Za-z0-9]+)", text or "")
    if match:
        return match.group(1)
    match = re.search(r"指令编号[:：]\s*([A-Za-z0-9]+)", text or "")
    return match.group(1) if match else ""


def build_record(row: list[Any], col_map: dict[str, int], fmt: str) -> dict[str, Any] | None:
    """把一行数据归一化为标准交易记录；无效行返回 None。"""

    def cell(field: str) -> Any:
        idx = col_map.get(field)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    def text(field: str) -> str:
        return cell_to_text(cell(field))

    # 日期/时间
    txn_date, txn_time = "", ""
    if "txn_date" in col_map:
        txn_date, txn_time = parse_date_text(cell("txn_date"))
    if "txn_datetime" in col_map:
        date2, time2 = parse_date_text(cell("txn_datetime"))
        if date2:
            txn_date, txn_time = date2, time2 or txn_time
        elif time2:
            txn_time = time2
        else:
            # 纯时间值（如招行的 16:39:15）
            only_time = parse_time_text(cell("txn_datetime"))
            if only_time:
                txn_time = txn_time or only_time
    if not txn_date and "txn_datetime" in col_map:
        txn_time = parse_time_text(cell("txn_datetime")) or txn_time
    if not txn_date:
        return None

    # 方向与金额（v1.6.2 重排优先级）
    #
    # 旧逻辑：借贷标志 → 借方/贷方金额 → 有符号金额，后面的无条件覆盖前面的。
    # 红塔银行的「转账金额」是有符号的（正常付款为正、退款为负），一旦被当成
    # 「有符号金额」，标志位就被符号顶掉：借（支出）被标成收入、负数的退款被标成支出，
    # 整月余额链全断。
    #
    # 新优先级（谁更能代表"钱从哪进哪出"就信谁）：
    #   1. 借方/贷方金额列（最明确，一行只有一侧有值）
    #   2. 只有单一金额列时：有借贷标志就用标志，没有标志才看正负号
    amount: float | None = None
    direction = ""
    direction_source = ""
    flag_direction = ""
    if "direction_flag" in col_map:
        flag = text("direction_flag").strip()
        if flag.startswith("借") or flag in {"支", "支出", "付", "DEBIT", "D"}:
            flag_direction = "out"
        elif flag.startswith("贷") or flag in {"收", "收入", "贷记", "CREDIT", "C"}:
            flag_direction = "in"
    debit = parse_money(cell("debit_amount")) if "debit_amount" in col_map else None
    credit = parse_money(cell("credit_amount")) if "credit_amount" in col_map else None
    signed = parse_money(cell("signed_amount")) if "signed_amount" in col_map else None
    if debit:
        amount, direction, direction_source = abs(debit), "out", "debit"
    elif credit:
        amount, direction, direction_source = abs(credit), "in", "credit"
    elif signed is not None and signed != 0:
        amount = abs(signed)
        if flag_direction:
            direction, direction_source = flag_direction, "flag"
        else:
            direction, direction_source = ("in" if signed > 0 else "out"), "signed"
    elif flag_direction:
        # 借贷标志有值但金额列全空 → 只可能是汇总行
        direction = flag_direction
    if not direction or amount is None or amount <= 0:
        return None

    # 对方信息
    def _blank_dash(value: str) -> str:
        return "" if value.strip() in {"-", "--", "—", "/"} else value

    counterparty_name = _blank_dash(text("counterparty_name"))
    counterparty_account = _blank_dash(text("counterparty_account"))
    counterparty_bank = _blank_dash(text("counterparty_bank"))
    if fmt == "中国银行":
        # 往账（付）看收款人，来账（收）看付款人
        if direction == "out":
            counterparty_name = counterparty_name or text("payee_name")
            counterparty_account = counterparty_account or text("payee_account")
        else:
            counterparty_name = counterparty_name or text("payer_name")
            counterparty_account = counterparty_account or text("payer_account")

    # 摘要与用途
    summary = _blank_dash(text("summary"))
    purpose = _blank_dash(text("purpose"))
    if not summary:
        summary = _blank_dash(text("biz_type"))

    # 参考号
    txn_ref = text("txn_ref") if is_valid_ref(text("txn_ref")) else ""
    receipt_ref = extract_receipt_ref(text("receipt_info"))

    balance_after = parse_money(cell("balance")) if "balance" in col_map else None

    return {
        "txn_date": txn_date,
        "txn_time": txn_time,
        "direction": direction,
        "direction_source": direction_source,
        "amount": round(amount, 2),
        "balance_after": balance_after,
        "counterparty_name": counterparty_name,
        "counterparty_account": counterparty_account,
        "counterparty_bank": counterparty_bank,
        "summary": summary,
        "purpose": purpose,
        "txn_ref": txn_ref,
        "receipt_ref": receipt_ref,
    }


def unique_key_for(account_no: str, rec: dict[str, Any]) -> str:
    """生成流水唯一键（v1.2.7 起含「交易后余额」）。

    为什么余额必须进键：
    同一天多次扣手续费、退款后又重新付款，这几种情况的
    日期 / 时间 / 方向 / 金额 / 对方 / 摘要可以完全一样，只有「交易后余额」不同——
    余额是时点快照，同一时刻只可能有一个值。旧键不含余额，会把这类真实业务当成
    重复直接丢掉（丢掉的正是余额链里那一环，于是又报「余额断链」）。
    """
    if rec.get("txn_ref"):
        return f"ref:{account_no}:{rec['txn_ref']}"
    balance = rec.get("balance_after")
    balance_part = f"{float(balance):.2f}" if balance is not None else "na"
    return (
        f"mix:{account_no}:{rec['txn_date']}:{rec['txn_time']}:{rec['direction']}:"
        f"{rec['amount']:.2f}:{balance_part}:{normalize_name(rec['counterparty_name'])}:{rec['summary']}"
    )


def legacy_unique_key_for(account_no: str, rec: dict[str, Any]) -> str:
    """v1.2.6 及以前的「不含余额」旧键。

    仅用于兼容旧库判重：老数据里没有余额的行，只能靠这套旧规则认亲。
    有余额的行一律走业务指纹（见 dedup_fingerprint），不能再用旧键——
    否则又会把「同额不同余额」的真实业务误判成重复。
    """
    if rec.get("txn_ref"):
        return f"ref:{account_no}:{rec['txn_ref']}"
    return (
        f"mix:{account_no}:{rec['txn_date']}:{rec['txn_time']}:{rec['direction']}:"
        f"{rec['amount']:.2f}:{normalize_name(rec['counterparty_name'])}:{rec['summary']}"
    )


def loose_fingerprint(account_id: int | None, rec: dict[str, Any]) -> str:
    """不含「日期/时间」的宽松指纹（v1.6.2，v1.6.5 去掉日期）：方向+金额+余额。

    只用于「库里那批流水没有交易时间」的场景（导出文件没有时间列，入库为 00:00:00）。
    之后用网银导出的带时间文件再导一遍时，严格指纹因时间不同对不上，
    同一批业务会被重复入库；余额是客观的，带上余额就足以认亲。

    v1.6.5：**日期也不能进指纹**。实测同一笔交易在中行两套导出里日期会差一天
    （05-10 与 05-11），带上日期照样认不出，4 笔又被重复入库一次。
    余额 + 金额 + 方向 足以定位一笔交易：正常流水里每笔交易后的余额是唯一的。
    """
    balance = rec.get("balance_after")
    return (f"loose:{account_id}:{rec.get('direction') or ''}:"
            f"{(rec.get('amount') or 0):.2f}:{float(balance) if balance is not None else 'na'}")


def dedup_fingerprint(account_id: int | None, rec: dict[str, Any]) -> str:
    """判重用的业务指纹（跨版本稳定，不依赖库里存的 unique_key 格式）。

    - 有银行流水号 → 以流水号为准（银行侧强唯一）
    - 有交易后余额 → 日期+**时间**+方向+金额+余额
    - 无余额 → 退回旧的多字段组合

    为什么「时间」必须进指纹（v1.3.0 修）：
    余额能证明"是不是同一时点"，但同一账户当天完全可能转出去又收回来，
    余额来回走到同一个数上。交通银行 2024-06-28 就是这种情况：
        17:38:26 收 40,000（余额 120,164）
        17:38:28 付 40,000（余额 80,164）
        17:40:08 收 40,000（余额 120,164）
        17:40:08 付 40,000（余额 80,164）
    只看日期+金额+余额，后两笔与 17:38 的两笔完全一样，会被当成重复丢掉——
    丢掉的却是两笔真实业务。时间精确到秒，足以把它们区分开；
    而"重复导入同一份文件"时每行时间也一样，判重能力不受影响。
    """
    if rec.get("txn_ref"):
        return f"ref:{account_id}:{rec['txn_ref']}"
    balance = rec.get("balance_after")
    if balance is not None:
        return (
            f"bal:{account_id}:{rec['txn_date']}:{rec.get('txn_time') or ''}:{rec['direction']}:"
            f"{rec['amount']:.2f}:{float(balance):.2f}"
        )
    return (
        f"legacy:{account_id}:{rec['txn_date']}:{rec['txn_time']}:{rec['direction']}:"
        f"{rec['amount']:.2f}:{normalize_name(rec['counterparty_name'])}:{rec['summary']}"
    )


def statement_account_no(value: str) -> str:
    """返回可用于匹配的完整账号，排除掩码和短尾号。"""
    number = normalize_name(value)
    return number if re.fullmatch(r"[0-9]{6,}", number) else ""


def _header_hint(rows: list[list[Any]], limit: int = 2) -> str:
    """表头识别失败时，把前几行的实际内容回显给用户/排查用。"""
    samples: list[str] = []
    for row in rows[:10]:
        text = " | ".join(cell_to_text(cell)[:10] for cell in row if cell_to_text(cell))
        if text:
            samples.append(text)
        if len(samples) >= limit:
            break
    if not samples:
        return ""
    return "。表格前几行是：" + " ／ ".join(samples)[:180]


def parse_sheet(sheet_name: str, rows: list[list[Any]]) -> dict[str, Any]:
    """解析单个工作表。"""
    warnings: list[str] = []
    found = find_header_row(rows)
    if not found:
        return {
            "sheet_name": sheet_name,
            "format_name": "",
            "account": {},
            "records": [],
            "warnings": [f"工作表「{sheet_name}」未找到同时包含日期和金额的流水表头"
                         + _header_hint(rows)],
        }
    header_idx, col_map, header_span = found
    fmt = detect_format(col_map, rows[header_idx])
    meta = extract_metadata(rows, header_idx)

    account_no = normalize_name(meta.get("account_no", ""))
    account_name = meta.get("account_name", "")

    records: list[dict[str, Any]] = []
    skipped = 0
    for row_idx in range(header_idx + header_span, len(rows)):
        row = rows[row_idx]
        if not any(cell_to_text(cell) for cell in row):
            continue
        rec = build_record(row, col_map, fmt)
        if rec is None:
            # 只有含日期文本的行才算“试图成为数据行”，否则静默跳过（页脚汇总等）
            skipped += 1
            continue
        rec["row_index"] = row_idx
        rec["raw"] = {i: cell_to_text(cell) for i, cell in enumerate(row) if cell_to_text(cell)}
        records.append(rec)

    if not records:
        warnings.append(f"工作表「{sheet_name}」已识别流水表头，请检查表头下方是否有日期和金额有效的交易明细")
    # 没有借贷标志也没有借/贷分列时，方向只能从余额变化推算（v1.6.3）
    if records and not ({"direction_flag", "debit_amount", "credit_amount"} & set(col_map)):
        derived = derive_directions_from_balance(records)
        if derived:
            warnings.append(f"该表没有借贷标志，已按交易后余额的增减推算出 {derived} 笔的收支方向")
    # 借贷语义相反的整体校正（v1.6.4 前移到解析阶段：排序必须先拿到正确方向）
    if records and detect_direction_inversion(records):
        for rec in records:
            if rec.get("direction_source") in ("flag", "debit", "credit", "signed"):
                rec["direction"] = "in" if rec["direction"] == "out" else "out"
                rec["direction_source"] = "flag"
        warnings.append("检测到该工作表借贷方向与常规相反（贷方为支出、借方为收入），已自动校正流水方向")
    # 同一时刻的多笔按余额链排序，否则显示出来就是"余额断"（工行 02:55:25 那种）
    if records and order_by_balance_chain(records):
        warnings.append("同一时刻的多笔已按交易后余额重新排序，避免余额链看似中断")
    numbers = set()
    if "own_account" in col_map:
        account_col = col_map["own_account"]
        numbers = {statement_account_no(rec["raw"].get(account_col, "")) for rec in records}
        if not account_no and len(numbers) == 1:
            account_no = next(iter(numbers))
    if not account_no:
        account_no = f"未识别-{sheet_name}"
        warnings.append(f"工作表「{sheet_name}」未找到本方账号，暂以工作表名标记，导入后可在账户列表中补充")

    return {
        "sheet_name": sheet_name,
        "format_name": fmt,
        "account": {
            "account_no": account_no,
            "account_name": account_name,
            "branch": meta.get("branch", ""),
            "bank_name": fmt if fmt != "通用格式" else "",
            "opening_balance": parse_money(meta.get("opening_balance")),
            "period_start": meta.get("period_start", ""),
            "period_end": meta.get("period_end", ""),
            "row_account_numbers": sorted(numbers),
        },
        "records": records,
        "skipped_rows": skipped,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 文件读取：.xls 用 xlrd，.xlsx 用 openpyxl
# ---------------------------------------------------------------------------

def read_sheets_xls(path: Path) -> list[tuple[str, list[list[Any]]]]:
    import xlrd

    workbook = xlrd.open_workbook(str(path))
    sheets = []
    for sheet in workbook.sheets():
        rows: list[list[Any]] = []
        for r in range(sheet.nrows):
            row_values = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                if cell.ctype == 3:  # XL_CELL_DATE
                    try:
                        moment = xlrd.xldate_as_datetime(cell.value, workbook.datemode)
                        row_values.append(moment)
                        continue
                    except Exception:
                        pass
                row_values.append(cell.value)
            rows.append(row_values)
        sheets.append((sheet.name, rows))
    return sheets


def read_sheets_xlsx(path: Path) -> list[tuple[str, list[list[Any]]]]:
    import openpyxl

    sheets = []
    with path.open("rb") as source:
        workbook = openpyxl.load_workbook(source, read_only=True, data_only=True)
        try:
            for sheet in workbook.worksheets:
                # 部分网银填写 A1 作为固定范围，实际数据仍在后续行列。
                sheet.reset_dimensions()
                rows = [list(row) for row in sheet.iter_rows(values_only=True)]
                sheets.append((sheet.title, rows))
        finally:
            workbook.close()
    return sheets


def read_sheets_text(path: Path) -> list[tuple[str, list[list[Any]]]]:
    """读 CSV / 文本(.dlt/.txt) 流水：自动判编码与分隔符（v1.6.2）。

    工商银行「下载明细」除了 Excel 还提供 EXCEL(.csv) 与 文本(.dlt)，
    用户随手选一个就会撞上旧版「不支持的文件类型」，甚至误报"没识别到表头"。
    """
    import csv
    import io

    raw = Path(path).read_bytes()
    text = ""
    for encoding in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            text = raw.decode(encoding)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if not text:
        text = raw.decode("latin-1", errors="ignore")
    sample = "\n".join(text.splitlines()[:30])
    delimiter = max((",", "\t", "|", ";"), key=lambda ch: sample.count(ch))
    if sample.count(delimiter) == 0:
        delimiter = "\t"
    rows = [list(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    return [(Path(path).stem, rows)]


def parse_bank_workbook(path: Path) -> list[dict[str, Any]]:
    """解析整个流水文件，返回每个工作表的解析结果。"""
    suffix = Path(path).suffix.lower()
    if suffix == ".xls":
        with path.open("rb") as source:
            xlsx = source.read(4) == b"PK\x03\x04"
        sheets = read_sheets_xlsx(path) if xlsx else read_sheets_xls(path)
    elif suffix in {".xlsx", ".xlsm"}:
        sheets = read_sheets_xlsx(path)
    elif suffix in {".csv", ".txt", ".dlt"}:
        sheets = read_sheets_text(path)
    else:
        raise ValueError(f"不支持的文件类型：{suffix}（仅支持 .xls / .xlsx / .csv / .txt）")
    results = []
    for sheet_name, rows in sheets:
        result = parse_sheet(sheet_name, rows)
        if result["records"] or result["format_name"]:
            results.append(result)
        elif result["warnings"]:
            results.append(result)
    return results


def chronological(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按（日期, 时间）升序返回副本；时间相同保持原文件顺序。

    v1.6.3：银行导出的流水**多数是倒序（最新在上）**，红塔、工行都是。
    凡是要拿"相邻两笔的余额差"做推理的地方，都必须先按时间排正序，
    否则差额的正负号天然是反的——借贷被整体翻转、余额链被报满，根因都在这里。
    """
    return sorted(records, key=lambda r: (r.get("txn_date") or "", r.get("txn_time") or ""))


def detect_direction_inversion(records: list[dict[str, Any]]) -> bool:
    """根据余额连续性判断借贷方向语义是否与常规相反（贷方为支出、借方为收入）。

    不同银行对"借方/贷方"与"流入/流出"的对应关系可能不一致：
    - 常规语义：借方发生额 = 支出(out)，贷方发生额 = 收入(in)。
    - 相反语义：借方发生额 = 收入(in)，贷方发生额 = 支出(out)。
    仅凭表头无法区分，但同一张对账单中"交易后余额"的增减方向是客观的：
    余额增加 -> 实际流入(in)；余额减少 -> 实际流出(out)。

    ⚠️ v1.6.3 修正：必须按时间升序比较。旧版直接按文件行序比，
    倒序导出的文件（红塔、工行）每一对的差额符号都是反的，于是把整份流水
    的方向全部翻转——用户看到的就是"借贷方弄反了、余额链全断"。
    """
    ordered = chronological(records)
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    prev: dict[str, Any] | None = None
    for rec in ordered:
        bal = rec.get("balance_after")
        if bal is None:
            prev = None  # 余额缺失处断开，避免跨缺失对比
            continue
        if prev is not None and prev.get("balance_after") is not None:
            # 同一日期同一时间戳的多笔无法确定先后，跳过（不能让它们污染判断）
            if (prev.get("txn_date"), prev.get("txn_time")) != (rec.get("txn_date"), rec.get("txn_time")):
                pairs.append((prev, rec))
        prev = rec
    if not pairs:
        return False
    matches_normal = 0
    matches_flip = 0
    for prev_rec, cur_rec in pairs:
        delta = (cur_rec["balance_after"] or 0.0) - (prev_rec["balance_after"] or 0.0)
        if abs(delta) < 0.005:
            continue  # 余额未变化（如结转、调账），无法判断方向
        actual = "in" if delta > 0 else "out"
        if cur_rec["direction"] == actual:
            matches_normal += 1
        else:
            matches_flip += 1
    # 要求"翻转后明显更吻合"，避免把个别手续费/跨段拼接判成整体反向
    return matches_flip >= 2 and matches_flip > matches_normal * 1.5


def derive_directions_from_balance(records: list[dict[str, Any]]) -> int:
    """没有借贷标志也不用正负号时，用相邻余额差推算方向（v1.6.3）。

    适用：文件只有一个金额列且金额恒为正（红塔、工行、部分城商行），
    表里既没有「借贷标志」也没有负号，方向原本只能靠猜。
    余额是客观的：本笔余额比上一笔高 = 收入，低 = 支出。
    只在前一笔余额 + 本笔金额 与 本笔余额 吻合时采纳，避免串行。

    返回被改正的笔数。
    """
    ordered = chronological(records)
    fixed = 0
    prev: dict[str, Any] | None = None
    for rec in ordered:
        balance = rec.get("balance_after")
        if balance is None or prev is None or prev.get("balance_after") is None:
            prev = rec
            continue
        delta = float(balance) - float(prev["balance_after"])
        amount = float(rec.get("amount") or 0)
        if abs(abs(delta) - amount) > 0.011:
            prev = rec
            continue  # 差额与金额对不上：中间有漏笔或同额多笔，不猜
        expected = "in" if delta > 0 else "out"
        if rec.get("direction") != expected:
            rec["direction"] = expected
            rec["direction_source"] = "balance"
            fixed += 1
        prev = rec
    return fixed


def _before_balance(rec: dict[str, Any]) -> float | None:
    """本笔的「期初余额」= 交易后余额 ∓ 本笔金额。"""
    balance = rec.get("balance_after")
    if balance is None or not rec.get("direction"):
        return None
    amount = float(rec.get("amount") or 0)
    return round(float(balance) - amount, 2) if rec["direction"] == "in" else round(float(balance) + amount, 2)


def order_by_balance_chain(records: list[dict[str, Any]]) -> int:
    """把「同一日期同一时刻」的多笔按余额链重新排序（v1.6.4）。

    工商银行导出的同一秒多笔（如 02:55:25 两笔转入）在文件里是**倒着**排的：
        转入 20,785.06  余额 466,464.30
        转入 133,233.93 余额 445,679.24
    按文件顺序看，余额从 466,464.30 掉到 445,679.24，等于凭空少了 20,785.06 —— 
    余额链当场就断。真实顺序是后一笔在前：445,679.24 + 20,785.06 = 466,464.30。

    这里用「本笔期初余额 == 另一笔的交易后余额」把同一时刻的几笔串成链，
    串得通才改顺序；串不通（方向缺失、金额对不上）保持原序不动。

    返回被调整过的组数。
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for index, rec in enumerate(records):
        groups.setdefault((rec.get("txn_date") or "", rec.get("txn_time") or ""), []).append(index)

    changed = 0
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        items = [records[i] for i in indexes]
        if any(_before_balance(rec) is None for rec in items):
            continue
        after_values = {round(float(rec["balance_after"]), 2) for rec in items}
        remaining = items[:]
        heads = [rec for rec in remaining if _before_balance(rec) not in after_values]
        if len(heads) != 1:
            continue  # 分叉或成环：不猜
        ordered: list[dict[str, Any]] = [heads[0]]
        remaining.remove(heads[0])
        while remaining:
            tail = round(float(ordered[-1]["balance_after"]), 2)
            nxt = next((rec for rec in remaining if _before_balance(rec) == tail), None)
            if nxt is None:
                break
            ordered.append(nxt)
            remaining.remove(nxt)
        if remaining or len(ordered) != len(items):
            continue  # 没串完整，保持原序
        for position, rec in zip(indexes, ordered):
            records[position] = rec
        changed += 1
    return changed


def detect_date_disorder(
    records: list[dict[str, Any]],
    min_back_days: int = 30,
    min_gap: float = 1.0,
) -> list[dict[str, Any]]:
    """检测文件内"日期倒流 + 余额断层"，返回异常明细列表。

    余额断链最常见的根因不是算错，而是"录进去的日期不连续"：
    例如 2024-2026 的流水本来按时间正序排列，中间某几行 2026 年的业务
    被误录成 2025 年，这几行落到了序列中段，时间链当场被打断。

    ⚠️ 为什么不能只看日期倒流就报错（第一版踩过的坑）：
    真实银行流水常是"分段拼接"的——上年末的流水和次年的流水按区块排在一起，
    区块交界处天然会出现日期回退，这是完全正常的。所以光凭"日期往回走"
    就拦导入，会把用户正常的对账单全部误杀。

    因此这里要求两个条件同时成立才算异常：
      ① 日期倒流且幅度够大（≥ min_back_days，默认 30 天，跳过月末/年初的正常接缝）；
      ② 倒流处伴随余额断层（差额 ≥ min_gap）——说明这段流水真的插错了位置。
    纯手续费造成的几元差额不算，避免把正常流水误判成录错。

    返回每项：行号(从1起)、该行日期、与上一行日期、回退天数、余额差额。
    """
    dated = [(idx, rec) for idx, rec in enumerate(records) if rec.get("txn_date")]
    if len(dated) < 3:
        return []

    # 先判定整体方向：正序导出(日期递增) 还是 倒序导出(日期递减)
    asc = sum(1 for a, b in zip(dated, dated[1:]) if b[1]["txn_date"] > a[1]["txn_date"])
    desc = sum(1 for a, b in zip(dated, dated[1:]) if b[1]["txn_date"] < a[1]["txn_date"])
    if asc >= desc:
        # 正序为主：出现日期变小即为倒流
        bad_pairs = [(a, b) for a, b in zip(dated, dated[1:]) if b[1]["txn_date"] < a[1]["txn_date"]]
    else:
        # 倒序为主：出现日期变大即为倒流
        bad_pairs = [(a, b) for a, b in zip(dated, dated[1:]) if b[1]["txn_date"] > a[1]["txn_date"]]

    issues: list[dict[str, Any]] = []
    for (_prev_idx, prev_rec), (idx, rec) in bad_pairs:
        try:
            d1 = datetime.strptime(prev_rec["txn_date"][:10], "%Y-%m-%d")
            d2 = datetime.strptime(rec["txn_date"][:10], "%Y-%m-%d")
            back_days = abs((d2 - d1).days)
        except ValueError:
            continue
        # 幅度太小的（如月末→月初的正常接缝、导出排序抖动）一律放过
        if back_days < max(int(min_back_days), 1):
            continue

        # 日期倒流还不够，必须同时存在余额断层才认定为"插错位置"。
        # 余额缺失时无法验证，放过（由 balance_chain 规则事后兜底）。
        prev_bal = prev_rec.get("balance_after")
        cur_bal = rec.get("balance_after")
        gap: float | None = None
        if prev_bal is not None and cur_bal is not None:
            signed = rec["amount"] if rec["direction"] == "in" else -rec["amount"]
            gap = abs((prev_bal + signed) - cur_bal)
            if gap < max(float(min_gap), 0.0):
                continue

        issues.append({
            "row": idx + 1,                       # 文件内行号，从 1 开始
            "txn_date": rec["txn_date"],
            "prev_date": prev_rec["txn_date"],
            "back_days": back_days,
            "txn_time": rec.get("txn_time") or "",
            "amount": rec.get("amount"),
            "gap": round(gap, 2) if gap is not None else None,
            "counterparty_name": str(rec.get("counterparty_name") or "").strip(),
        })
    return issues


def format_date_disorder_message(sheet_name: str, issues: list[dict[str, Any]]) -> str:
    """把日期乱序明细拼成一句可读、可直接照着改的提示。"""
    if not issues:
        return ""
    total = len(issues)
    samples = "；".join(
        f"第 {it['row']} 行 {it['txn_date']}（上一行是 {it['prev_date']}，回退了 {it['back_days']} 天"
        + (f"，余额差了 {it['gap']:,.2f} 元" if it.get("gap") is not None else "")
        + "）"
        for it in issues[:5]
    )
    more = f"，另有 {total - 5} 处" if total > 5 else ""
    return (
        f"工作表「{sheet_name}」的日期不连续：共发现 {total} 处「日期回退 + 余额断层」，"
        f"例如 {samples}{more}。"
        f"这通常是把某几年的流水误录成了更早的年份（如 2026 年录成 2025 年）。"
        f"这类错行会插进余额时间链的中间，导入后体检会整片报「余额断链」。"
        f"请先修正 Excel 中的日期再导入；确认无误可点「仍然导入」跳过校验。"
    )


def check_balance_continuity(records: list[dict[str, Any]]) -> list[str]:
    """按时间正序校验余额连续性，返回异常描述列表。

    v1.6.3：先按（日期, 时间）升序再比。倒序导出的文件（红塔、工行等）
    若按行序比，每一对都是"反着算"的，会报出满屏假的"余额不连续"。
    """
    issues: list[str] = []
    previous: dict[str, Any] | None = None
    for rec in chronological(records):
        if rec.get("balance_after") is None:
            previous = rec
            continue
        if previous is not None and previous.get("balance_after") is not None:
            signed = rec["amount"] if rec["direction"] == "in" else -rec["amount"]
            expected = previous["balance_after"] + signed
            if abs(expected - rec["balance_after"]) > 0.011:
                issues.append(
                    f"{rec['txn_date']} {rec['txn_time']} 余额不连续：上笔余额 "
                    f"{previous['balance_after']:.2f}，本笔 {rec['direction'] == 'in' and '+' or '-'}{rec['amount']:.2f}，"
                    f"应为 {expected:.2f}，实际 {rec['balance_after']:.2f}"
                )
        previous = rec
    return issues


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("原始数据/银行/银行流水.xls")
    for sheet_result in parse_bank_workbook(target):
        print(f"== {sheet_result['sheet_name']} 格式={sheet_result['format_name'] or '未识别'} "
              f"笔数={len(sheet_result['records'])}")
        print("   账户:", sheet_result["account"])
        for warn in sheet_result["warnings"]:
            print("   警告:", warn)
        for rec in sheet_result["records"][:3]:
            print("  ", rec["txn_date"], rec["txn_time"], rec["direction"], rec["amount"],
                  rec["counterparty_name"], "| 摘要:", rec["summary"], "| ref:", rec["txn_ref"],
                  "| receipt_ref:", rec["receipt_ref"], "| bal:", rec["balance_after"])
        issues = check_balance_continuity(sheet_result["records"])
        for issue in issues[:5]:
            print("   余额异常:", issue)
