"""Field mapping and record normalization ported from 小河狸发票助手; no app initialization."""

from __future__ import annotations
import re, json, hashlib
from typing import Any
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import openpyxl

FIELD_ALIASES = {
    "source_file": "来源文件",
    "seq": "序号",
    "invoice_code": "发票代码",
    "invoice_number": "发票号码",
    "digital_invoice_number": "数电发票号码",
    "seller_tax_id": "销方识别号",
    "seller_name": "销方名称",
    "buyer_tax_id": "购方识别号",
    "buyer_name": "购买方名称",
    "invoice_date": "开票日期",
    "tax_category_code": "税收分类编码",
    "special_business_type": "特定业务类型",
    "item_name": "货物或应税劳务名称",
    "specification": "规格型号",
    "unit": "单位",
    "quantity": "数量",
    "unit_price": "单价",
    "amount": "金额",
    "tax_rate": "税率",
    "tax_amount": "税额",
    "total_amount": "价税合计",
    "invoice_source": "发票来源",
    "invoice_type": "发票票种",
    "status": "发票状态",
    "is_positive": "是否正数发票",
    "risk_level": "发票风险等级",
    "issuer": "开票人",
    "remarks": "备注",
}

FIELD_ALIAS_OPTIONS = {
    "digital_invoice_number": ["数电票号码", "全电发票号码"],
    "invoice_number": ["发票号"],
    "seller_tax_id": ["销方识别号", "销方税号", "销售方识别号", "销售方税号", "销方纳税人识别号", "销售方纳税人识别号", "销方统一社会信用代码", "销售方统一社会信用代码"],
    "buyer_tax_id": ["购方识别号", "购方税号", "购买方识别号", "购买方税号", "购方纳税人识别号", "购买方纳税人识别号", "购方统一社会信用代码", "购买方统一社会信用代码"],
    "seller_name": ["销方名称", "销售方名称", "销货方名称", "销方", "销售方纳税人名称"],
    "buyer_name": ["购买方名称", "购方名称", "购买方", "购方"],
    "invoice_type": ["发票票种", "票种", "发票种类"],
}

FIELD_ALIASES.update({'usage_status':'勾选状态','usage_period':'税款所属期',
                      'confirm_date':'勾选时间','deduct_tax':'有效抵扣税额'})
FIELD_ALIAS_OPTIONS.setdefault('deduct_tax', []).extend(['抵扣税额', '有效抵扣税额(元)'])
FIELD_ALIAS_OPTIONS.setdefault('usage_status', []).extend(['认证状态', '勾选认证状态'])
FIELD_ALIAS_OPTIONS.setdefault('confirm_date', []).extend(['确认时间', '勾选日期', '认证时间'])

def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text in {"--", "-", "－", "—", "None"}:
        return ""
    return text

def normalize_header(value: Any) -> str:
    return clean_text(value).replace(" ", "").replace("\u3000", "").replace("（", "(").replace("）", ")")

def normalize_tax_id(value: Any) -> str:
    text = clean_text(value).upper()
    return "".join(ch for ch in text if ch.isalnum())

def money(value: Any) -> float:
    text = clean_text(value).replace(",", "").replace("￥", "").replace("¥", "")
    if not text:
        return 0.0
    try:
        return float(Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return 0.0

def number_or_none(value: Any) -> float | None:
    text = clean_text(value).replace(",", "")
    if not text:
        return None
    try:
        return float(Decimal(text))
    except (InvalidOperation, ValueError):
        return None

def parse_date(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = clean_text(value)
    if not text:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    # 中文日期（"2018年9月18日"/"2018年09月18日"）→ ISO；景安宏悦存量数据大量为此格式
    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日?", text.strip())
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text[:10]

def normalize_item_name(value: Any) -> str:
    return clean_text(value).replace("(", "").replace(")", "").replace("（", "").replace("）", "")

def is_removed_summary_item(value: Any) -> bool:
    name = normalize_item_name(value)
    return "详见销货清单" in name or name in {"原价合计", "折扣额合计"}

def row_to_dict(headers: list[str], row: tuple[Any, ...]) -> dict[str, Any]:
    return {headers[i]: row[i] if i < len(row) else None for i in range(len(headers)) if headers[i]}

def sheet_rows(ws: openpyxl.worksheet.worksheet.Worksheet) -> tuple[list[str], list[dict[str, Any]]]:
    iterator = ws.iter_rows(values_only=True)
    try:
        headers = [clean_text(v) for v in next(iterator)]
    except StopIteration:
        return [], []
    rows = []
    for row in iterator:
        if row and any(clean_text(v) for v in row):
            rows.append(row_to_dict(headers, row))
    return headers, rows

def get_field(row: dict[str, Any], field_key: str) -> Any:
    primary = FIELD_ALIASES[field_key]
    if primary in row:
        return row.get(primary)
    aliases = FIELD_ALIAS_OPTIONS.get(field_key, [])
    for alias in aliases:
        if alias in row:
            return row.get(alias)
    normalized_aliases = {normalize_header(alias) for alias in [primary, *aliases]}
    for key, value in row.items():
        if normalize_header(key) in normalized_aliases:
            return value
    return None

def usable_invoice_number(value: Any) -> str:
    number = clean_text(value).strip()
    if number.casefold() in {'', '-', '—', '/', '无', 'none', 'null', 'nan', 'n/a'} or re.fullmatch(r'0+(?:\.0+)?', number):
        return ''
    if re.fullmatch(r'\d+\.0+', number):
        return number.split('.', 1)[0]
    return number


def invoice_identity(row: dict[str, Any]) -> str:
    for field in ('digital_invoice_number', 'invoice_number'):
        headers = {normalize_header(label) for label in [FIELD_ALIASES[field], *FIELD_ALIAS_OPTIONS.get(field, [])]}
        for label, value in row.items():
            if normalize_header(label) in headers and (number := usable_invoice_number(value)):
                return number
    return ''


def stored_invoice_number(number, detail_json):
    detail = json.loads(detail_json or '{}')
    return next(iter(_stored_invoice_numbers(detail, number)), '')


def _stored_invoice_numbers(detail, number):
    keys = ('digital_invoice_number', '数电发票号码', '数电票号码', '全电发票号码',
            'invoice_number', '发票号码', '发票号', 'invoice_identity', 'archived_invoice_number')
    original = invoice_identity(detail)
    return [cleaned for value in [original, *(detail.get(k) for k in keys), number]
            if (cleaned := usable_invoice_number(value))]


def invoice_number_matches(number, detail_json, query):
    return any(query.casefold() in value.casefold()
               for value in _stored_invoice_numbers(json.loads(detail_json or '{}'), number))

def is_basic_invoice_row(row: dict[str, Any]) -> bool:
    seq = clean_text(get_field(row, "seq"))
    if "合计" in seq:
        return False
    return bool(invoice_identity(row) and parse_date(get_field(row, "invoice_date")) and clean_text(get_field(row, "status")))

def unique_key_for(direction: str, row: dict[str, Any]) -> str:
    parts = [
        direction,
        clean_text(get_field(row, "invoice_code")),
        invoice_identity(row),
        parse_date(get_field(row, "invoice_date")),
        normalize_tax_id(get_field(row, "seller_tax_id")),
        normalize_tax_id(get_field(row, "buyer_tax_id")),
        f"{money(get_field(row, 'amount')):.2f}",
        f"{money(get_field(row, 'tax_amount')):.2f}",
        f"{money(get_field(row, 'total_amount')):.2f}",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

def row_hash(row: dict[str, Any]) -> str:
    payload = json.dumps({k: clean_text(v) for k, v in row.items()}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def build_invoice_record(direction: str, row: dict[str, Any], batch_id: int, company_id: int) -> dict[str, Any]:
    date_text = parse_date(get_field(row, "invoice_date"))
    year = int(date_text[:4]) if len(date_text) >= 4 and date_text[:4].isdigit() else None
    month = int(date_text[5:7]) if len(date_text) >= 7 and date_text[5:7].isdigit() else None
    return {
        "company_id": company_id,
        "unique_key": unique_key_for(direction, row),
        "match_key": invoice_match_key(row),
        "direction": direction,
        "invoice_code": clean_text(get_field(row, "invoice_code")),
        "invoice_number": clean_text(get_field(row, "invoice_number")),
        "digital_invoice_number": clean_text(get_field(row, "digital_invoice_number")),
        "invoice_identity": invoice_identity(row),
        "invoice_date": date_text,
        "invoice_year": year,
        "invoice_month": month,
        "seller_tax_id": normalize_tax_id(get_field(row, "seller_tax_id")),
        "seller_name": clean_text(get_field(row, "seller_name")),
        "buyer_tax_id": normalize_tax_id(get_field(row, "buyer_tax_id")),
        "buyer_name": clean_text(get_field(row, "buyer_name")),
        "amount": money(get_field(row, "amount")),
        "tax_amount": money(get_field(row, "tax_amount")),
        "total_amount": money(get_field(row, "total_amount")),
        "invoice_source": clean_text(get_field(row, "invoice_source")),
        "invoice_type": clean_text(get_field(row, "invoice_type")),
        "status": clean_text(get_field(row, "status")),
        "is_positive": clean_text(get_field(row, "is_positive")),
        "risk_level": clean_text(get_field(row, "risk_level")),
        "issuer": clean_text(get_field(row, "issuer")),
        "remarks": clean_text(get_field(row, "remarks")),
        "source_file": clean_text(get_field(row, "source_file")),
        "raw_json": json.dumps(row, ensure_ascii=False, default=str),
        "batch_id": batch_id,
    }

def build_item_record(direction: str, row: dict[str, Any], batch_id: int, invoice_id: int | None, company_id: int) -> dict[str, Any]:
    return {
        "company_id": company_id,
        "invoice_id": invoice_id,
        "batch_id": batch_id,
        "direction": direction,
        "invoice_code": clean_text(get_field(row, "invoice_code")),
        "invoice_number": clean_text(get_field(row, "invoice_number")),
        "digital_invoice_number": clean_text(get_field(row, "digital_invoice_number")),
        "invoice_identity": invoice_identity(row),
        "invoice_date": parse_date(get_field(row, "invoice_date")),
        "seller_tax_id": normalize_tax_id(get_field(row, "seller_tax_id")),
        "seller_name": clean_text(get_field(row, "seller_name")),
        "buyer_tax_id": normalize_tax_id(get_field(row, "buyer_tax_id")),
        "buyer_name": clean_text(get_field(row, "buyer_name")),
        "tax_category_code": clean_text(get_field(row, "tax_category_code")),
        "special_business_type": clean_text(get_field(row, "special_business_type")),
        "item_name": clean_text(get_field(row, "item_name")),
        "specification": clean_text(get_field(row, "specification")),
        "unit": clean_text(get_field(row, "unit")),
        "quantity": number_or_none(get_field(row, "quantity")),
        "unit_price": number_or_none(get_field(row, "unit_price")),
        "amount": money(get_field(row, "amount")),
        "tax_rate": clean_text(get_field(row, "tax_rate")),
        "tax_amount": money(get_field(row, "tax_amount")),
        "total_amount": money(get_field(row, "total_amount")),
        "invoice_source": clean_text(get_field(row, "invoice_source")),
        "invoice_type": clean_text(get_field(row, "invoice_type")),
        "status": clean_text(get_field(row, "status")),
        "is_positive": clean_text(get_field(row, "is_positive")),
        "risk_level": clean_text(get_field(row, "risk_level")),
        "issuer": clean_text(get_field(row, "issuer")),
        "remarks": clean_text(get_field(row, "remarks")),
        "source_file": clean_text(get_field(row, "source_file")),
        "raw_json": json.dumps(row, ensure_ascii=False, default=str),
        "row_hash": row_hash(row),
    }

def usage_match_key(digital: Any, code: Any, number: Any) -> str:
    """跨表关联键：数电发票号码优先，回退「发票代码 + 发票号码」。"""
    digital = clean_text(digital)
    if digital:
        return "D:" + digital
    code, number = clean_text(code), clean_text(number)
    if code and number:
        return f"C:{code}:{number}"
    return ""

def invoice_match_key(row: dict[str, Any]) -> str:
    return usage_match_key(
        get_field(row, "digital_invoice_number"),
        get_field(row, "invoice_code"),
        get_field(row, "invoice_number"),
    )
