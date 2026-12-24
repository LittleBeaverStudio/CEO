"""税务申报表：PDF 解析入库、申报表台账、列表、详情与应补（退）税额。

自「小河狸发票助手」的申报表模块移植（v1.2.4）；v1.4.6 对齐发票助手 2.7.1：
- 申报表台账化：tax_filing_declarations 记「申报表种类（合并）」，
  tax_filings 记「其下表单（单独）」，税务归档库支持全部表单 / 单表单双视图；
- 内置官方表单目录（一般纳税人 / 小规模 / 试行版 / 财务报表准则分开）；
- 原文留存（unknown / cit_schedule）按页内容指纹去重与合并；
- 单表单原件按页裁切、整张申报表合并还原（数据与原件）。

与发票助手原版的差异：
- 公司表字段是 tax_no（不是 tax_id），税务主体不匹配时直接拒绝入库；
- 不带 annotations 待办体系与 tax_filing_manual 人工补录；
- 归档目录为 APP_HOME/data/tax_filing/<税号|company_id>/<年>/。

解析与勾稽全部复用 backend/tax_filing_importer.py（纯函数）。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import tax_filing_importer as engine

# 申报表分类（对齐发票助手 1.6.5 起口径）：归档库/申报数据表按「税类」分流
TAX_KIND_META: dict[str, tuple[str, str, str]] = {
    "vat_general_main": ("vat", "增值税", "一般纳税人"),
    "vat_trial_main": ("vat", "增值税", "一般纳税人·试行版"),
    "vat_trial_info": ("vat", "增值税", "试行版业务信息表"),
    "vat_trial_cover": ("vat", "增值税", "试行版封面"),
    "vat_small_main": ("vat", "增值税", "小规模纳税人"),
    "vat_general_appendix1": ("vat", "增值税", "一般纳税人·附一"),
    "vat_general_appendix2": ("vat", "增值税", "一般纳税人·附二"),
    "vat_general_appendix3": ("vat", "增值税", "一般纳税人·附三"),
    "vat_general_appendix4": ("vat", "增值税", "一般纳税人·附四"),
    "vat_reduction_detail": ("vat", "增值税", "减免税明细表"),
    "vat_general_appendix5": ("surtax", "附加税费", "一般纳税人·附五"),
    "vat_small_appendix2": ("surtax", "附加税费", "小规模·附二"),
    "cit_annual_main": ("cit", "企业所得税", "年度汇算"),
    "cit_prepay_main": ("cit", "企业所得税", "季度预缴"),
    "cit_schedule": ("cit", "企业所得税", "附表"),
    "disability_fund_main": ("fund", "残疾人就业保障金", "年度申报"),
    "property_behaviour_tax_main": ("property", "财产和行为税", "按次/按期申报"),
    "vat_prepay_main": ("vat", "增值税", "预缴申报"),
    "vat_prepay_surtax": ("surtax", "附加税费", "预缴附列资料"),
    "land_use_tax_main": ("property", "财产和行为税", "城镇土地使用税"),
    # 财务报表报送（财务报表报送与信息采集）：季报与年报共用同一套 form_code，由 period_key 区分
    "fs_bs_general": ("fs", "财务报表", "一般企业·资产负债表"),
    "fs_is_general": ("fs", "财务报表", "一般企业·利润表"),
    "fs_cf_general": ("fs", "财务报表", "一般企业·现金流量表"),
    "fs_eq_general": ("fs", "财务报表", "一般企业·所有者权益变动表"),
    "fs_bs_small": ("fs", "财务报表", "小企业·资产负债表"),
    "fs_is_small": ("fs", "财务报表", "小企业·利润表"),
    "fs_cf_small": ("fs", "财务报表", "小企业·现金流量表"),
    "unknown": ("other", "其他", "未识别"),
}

# 主表之外的附表：不参与经营口径汇总，只在详情里原文展示
FORM_ORDER = {
    "vat_general_main": 0, "vat_small_main": 0, "vat_trial_main": 0,
    "vat_prepay_main": 0,
    "cit_prepay_main": 0, "cit_annual_main": 0,
    "disability_fund_main": 0, "property_behaviour_tax_main": 0, "land_use_tax_main": 0,
    "fs_bs_general": 0, "fs_bs_small": 0,
    "vat_general_appendix5": 1, "vat_small_appendix2": 1, "vat_prepay_surtax": 1,
    "vat_general_appendix1": 2, "vat_general_appendix2": 2,
    "vat_trial_info": 2,
    "vat_general_appendix3": 3, "vat_general_appendix4": 3, "vat_reduction_detail": 3,
    "cit_schedule": 4, "vat_trial_cover": 4, "unknown": 9,
    "fs_is_general": 1, "fs_is_small": 1,
    "fs_cf_general": 2, "fs_cf_small": 2,
    "fs_eq_general": 3,
}

# ---------------------------------------------------------------------------
# 申报表种类（2.7.1）：一张申报表 = 主表 + 多张附表
# ---------------------------------------------------------------------------
_FAMILY_LABELS: dict[str, str] = {
    "vat_general": "增值税及附加税费申报表（一般纳税人）",
    "vat_small": "增值税及附加税费申报表（小规模纳税人）",
    "vat_trial": "增值税及附加税费申报表（试行）",
    "vat_prepay": "增值税及附加税费预缴表",
    "cit_annual": "企业所得税年度纳税申报表",
    "cit_prepay": "企业所得税月（季）度预缴纳税申报表",
    "fs_general": "财务报表（企业会计准则·一般企业）",
    "fs_small": "财务报表（小企业会计准则）",
    "fund": "残疾人就业保障金缴费申报表",
    "property": "财产和行为税纳税申报表",
    "other": "未识别页面（原文留存）",
}
_FAMILY_ORDER: dict[str, int] = {
    "vat_general": 10, "vat_small": 20, "vat_trial": 30, "vat_prepay": 40,
    "cit_annual": 50, "cit_prepay": 60, "fs_general": 70, "fs_small": 80,
    "fund": 90, "property": 100, "other": 110,
}
_FAMILY_TAX_KIND: dict[str, tuple[str, str]] = {
    "vat_general": ("vat", "增值税"), "vat_small": ("vat", "增值税"), "vat_trial": ("vat", "增值税"),
    "vat_prepay": ("vat", "增值税"),
    "cit_annual": ("cit", "企业所得税"), "cit_prepay": ("cit", "企业所得税"),
    "fs_general": ("fs", "财务报表"), "fs_small": ("fs", "财务报表"),
    "fund": ("fund", "残疾人就业保障金"), "property": ("property", "财产和行为税"),
    "other": ("other", "其他"),
}
# 这些 form_code 在一般纳税人 / 小规模 / 试行版之间共用（附表标题相同），
# 归属跟着「同公司同属期的主表」走；属期内没有主表时按公司纳税人类型兜底。
_VAT_SHARED_CODES: frozenset[str] = frozenset({
    "vat_general_appendix1", "vat_general_appendix2", "vat_general_appendix3",
    "vat_general_appendix4", "vat_general_appendix5", "vat_reduction_detail",
})
# (默认 family, 默认申报表名称, 组内展示顺序)
_FORM_FAMILY_META: dict[str, tuple[str, str, int]] = {
    "vat_general_main": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 10),
    "vat_general_appendix1": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 11),
    "vat_general_appendix2": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 12),
    "vat_general_appendix3": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 13),
    "vat_general_appendix4": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 14),
    "vat_general_appendix5": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 15),
    "vat_reduction_detail": ("vat_general", "增值税及附加税费申报表（一般纳税人）", 16),
    "vat_small_main": ("vat_small", "增值税及附加税费申报表（小规模纳税人）", 10),
    "vat_small_appendix2": ("vat_small", "增值税及附加税费申报表（小规模纳税人）", 12),
    "vat_trial_cover": ("vat_trial", "增值税及附加税费申报表（试行）", 5),
    "vat_trial_info": ("vat_trial", "增值税及附加税费申报表（试行）", 6),
    "vat_trial_main": ("vat_trial", "增值税及附加税费申报表（试行）", 10),
    "vat_prepay_main": ("vat_prepay", "增值税及附加税费预缴表", 10),
    "vat_prepay_surtax": ("vat_prepay", "增值税及附加税费预缴表", 11),
    "cit_annual_main": ("cit_annual", "企业所得税年度纳税申报表", 10),
    "cit_prepay_main": ("cit_prepay", "企业所得税月（季）度预缴纳税申报表", 10),
    "cit_schedule": ("cit_annual", "企业所得税年度纳税申报表", 20),
    "fs_bs_general": ("fs_general", "财务报表（企业会计准则·一般企业）", 10),
    "fs_is_general": ("fs_general", "财务报表（企业会计准则·一般企业）", 20),
    "fs_cf_general": ("fs_general", "财务报表（企业会计准则·一般企业）", 30),
    "fs_eq_general": ("fs_general", "财务报表（企业会计准则·一般企业）", 40),
    "fs_bs_small": ("fs_small", "财务报表（小企业会计准则）", 10),
    "fs_is_small": ("fs_small", "财务报表（小企业会计准则）", 20),
    "fs_cf_small": ("fs_small", "财务报表（小企业会计准则）", 30),
    "disability_fund_main": ("fund", "残疾人就业保障金缴费申报表", 10),
    "property_behaviour_tax_main": ("property", "财产和行为税纳税申报表", 10),
    "land_use_tax_main": ("property", "财产和行为税纳税申报表", 20),
    "unknown": ("other", "未识别页面（原文留存）", 10),
}
# 官方申报表表单目录（内置）：每个申报表种类下列全官方表单，前端下拉据此展示；
# 用户未导入的表单只展示不启用（「用户导入的时候有哪个就显示哪个」）。
_DECLARATION_CATALOG: tuple[dict[str, Any], ...] = (
    {"family": "vat_general", "forms": (
        ("vat_general_main", "增值税及附加税费申报表（一般纳税人适用）"),
        ("vat_general_appendix1", "附列资料（一）本期销售情况明细"),
        ("vat_general_appendix2", "附列资料（二）本期进项税额明细"),
        ("vat_general_appendix3", "附列资料（三）服务、不动产和无形资产扣除项目明细"),
        ("vat_general_appendix4", "附列资料（四）税额抵减情况表"),
        ("vat_general_appendix5", "附列资料（五）附加税费情况表"),
        ("vat_reduction_detail", "增值税减免税申报明细表"),
    )},
    {"family": "vat_small", "forms": (
        ("vat_small_main", "增值税及附加税费申报表（小规模纳税人适用）"),
        ("vat_general_appendix1", "附列资料（一）服务、不动产和无形资产扣除项目明细"),
        ("vat_small_appendix2", "附列资料（二）附加税费情况表"),
        ("vat_reduction_detail", "增值税减免税申报明细表"),
    )},
    {"family": "vat_trial", "forms": (
        ("vat_trial_cover", "封面（基础信息表）"),
        ("vat_trial_info", "业务信息表"),
        ("vat_trial_main", "主表"),
        ("vat_general_appendix1", "附列资料（一）本期销售情况明细"),
        ("vat_general_appendix2", "附列资料（二）本期进项情况明细"),
        ("vat_general_appendix3", "附列资料（三）附加税费情况表"),
        ("vat_reduction_detail", "增值税减免税申报明细表"),
    )},
    {"family": "vat_prepay", "forms": (
        ("vat_prepay_main", "增值税及附加税费预缴表"),
        ("vat_prepay_surtax", "附列资料（附加税费情况表）"),
    )},
    {"family": "cit_annual", "forms": (
        ("cit_annual_main", "企业所得税年度纳税申报表（A100000）"),
        ("cit_schedule", "企业所得税附表（原文留存）"),
    )},
    {"family": "cit_prepay", "forms": (
        ("cit_prepay_main", "企业所得税月（季）度预缴纳税申报表（A200000）"),
        ("cit_schedule", "企业所得税附表（原文留存）"),
    )},
    {"family": "fs_general", "forms": (
        ("fs_bs_general", "资产负债表"),
        ("fs_is_general", "利润表"),
        ("fs_cf_general", "现金流量表"),
        ("fs_eq_general", "所有者权益变动表"),
    )},
    {"family": "fs_small", "forms": (
        ("fs_bs_small", "资产负债表"),
        ("fs_is_small", "利润表"),
        ("fs_cf_small", "现金流量表"),
    )},
    {"family": "fund", "forms": (
        ("disability_fund_main", "残疾人就业保障金缴费申报表"),
    )},
    {"family": "property", "forms": (
        ("property_behaviour_tax_main", "财产和行为税纳税申报表"),
        ("land_use_tax_main", "城镇土地使用税纳税申报表"),
    )},
    {"family": "other", "forms": (
        ("unknown", "未识别页面（原文留存）"),
    )},
)
_CATALOG_FORM_NAMES: dict[tuple[str, str], str] = {
    (entry["family"], code): name
    for entry in _DECLARATION_CATALOG
    for code, name in entry["forms"]
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tax_filings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    form_code TEXT NOT NULL,
    form_title TEXT NOT NULL,
    period_key TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT,
    tax_no TEXT,
    raw_json TEXT NOT NULL,
    source_file TEXT,
    filed_at TEXT,
    check_summary_json TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    document_key TEXT NOT NULL DEFAULT '',
    declaration_id INTEGER,
    UNIQUE(company_id, form_code, period_key, document_key)
);
CREATE TABLE IF NOT EXISTS tax_filing_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filing_id INTEGER NOT NULL,
    row_key TEXT NOT NULL,
    label TEXT,
    col_key TEXT,
    value_numeric REAL,
    raw_text TEXT
);
CREATE TABLE IF NOT EXISTS tax_filing_declarations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    period_key TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT,
    tax_no TEXT,
    form_family TEXT NOT NULL,
    family_label TEXT NOT NULL DEFAULT '',
    family_order INTEGER NOT NULL DEFAULT 999,
    tax_kind TEXT NOT NULL DEFAULT 'other',
    tax_kind_label TEXT NOT NULL DEFAULT '其他',
    form_count INTEGER NOT NULL DEFAULT 0,
    form_codes_json TEXT NOT NULL DEFAULT '[]',
    primary_filing_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT,
    UNIQUE(company_id, period_key, form_family)
);
CREATE INDEX IF NOT EXISTS idx_tax_filings_company_period ON tax_filings(company_id, period_key);
CREATE INDEX IF NOT EXISTS idx_tax_filing_metrics_filing ON tax_filing_metrics(filing_id);
CREATE INDEX IF NOT EXISTS idx_tax_filings_declaration ON tax_filings(declaration_id);
"""

# 申报表原样渲染缓存：(PDF路径, mtime, form_code) → 页面几何；避免每次打开详情都重新解析
_FORM_RENDER_CACHE: dict[tuple[str, float, str], list[dict[str, Any]]] = {}
_FORM_INDEX_CACHE: dict[tuple[str, float, str], list[int]] = {}

_FILING_REVISION_RE = re.compile(r"_申报(\d{8}-[01]-\d{6})_([0-9a-f]{12})_")


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _filing_version(filename: str) -> tuple[str, str]:
    """税局归档名中的实际申报日、更正标志、申报时间和表单标识（对齐发票助手 filing_versions）。"""
    match = _FILING_REVISION_RE.search(filename or "")
    return match.groups() if match else ("", "")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建表 / 旧库迁移（加 document_key 唯一键、declaration_id 列、台账表）。"""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(tax_filings)")]
    if columns and "document_key" not in columns:
        # 旧库的唯一约束把同属期的所有未分类附表视为一张。保留原 id 和子表引用。
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass
        conn.execute("""
            CREATE TABLE tax_filings_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL,
                form_code TEXT NOT NULL, form_title TEXT NOT NULL,
                period_key TEXT NOT NULL, period_start TEXT, period_end TEXT,
                tax_no TEXT, raw_json TEXT NOT NULL, source_file TEXT,
                filed_at TEXT, check_summary_json TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                document_key TEXT NOT NULL DEFAULT '',
                declaration_id INTEGER,
                UNIQUE(company_id, form_code, period_key, document_key)
            )
        """)
        fields = ("id,company_id,form_code,form_title,period_key,period_start,period_end,tax_no,"
                  "raw_json,source_file,filed_at,check_summary_json,created_at")
        conn.execute(f"INSERT INTO tax_filings_new ({fields}) SELECT {fields} FROM tax_filings")
        conn.execute("DROP TABLE tax_filings")
        conn.execute("ALTER TABLE tax_filings_new RENAME TO tax_filings")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tax_filings_company_period ON tax_filings(company_id, period_key)")
    conn.executescript(SCHEMA_SQL)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(tax_filings)")]
    if cols and "declaration_id" not in cols:
        conn.execute("ALTER TABLE tax_filings ADD COLUMN declaration_id INTEGER")
    if cols and "document_key" not in cols:
        conn.execute("ALTER TABLE tax_filings ADD COLUMN document_key TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tax_filings_declaration ON tax_filings(declaration_id)")


def _norm_label(text: Any) -> str:
    """标签归一：去空白、统一全/半角括号，供跨版本行次匹配（行号会随申报表修订变动）。"""
    return re.sub(r"[\s\u3000]", "", str(text or "")).replace("(", "（").replace(")", "）")


def _norm_tax_no(text: Any) -> str:
    """税号归一：只留字母数字并大写（PDF 里常带空格或全角字符）。"""
    return "".join(ch for ch in str(text or "").upper() if ch.isalnum())


def _looks_like_due_label(label: str) -> int | None:
    """企业所得税"应补（退）"行的优先级：实际应补 > 本期应补 > 本年应补 > 其他。"""
    text = _norm_label(label)
    if "应补（退）所得税额" not in text:
        return None
    if "分摊" in text or "其中" in text:
        return None
    if "实际应补" in text:
        return 0
    if "本期应补" in text:
        return 1
    if "本年应补" in text:
        return 2
    return 3


def _pick_cit_due(rows: list[sqlite3.Row]) -> float | None:
    candidates: list[tuple[int, float, float]] = []
    for r in rows:
        pref = _looks_like_due_label(r["label"])
        if pref is None or r["value_numeric"] is None:
            continue
        try:
            row_no = float(str(r["row_key"]).split(".")[0])
        except (TypeError, ValueError):
            row_no = 0.0
        candidates.append((pref, -row_no, float(r["value_numeric"])))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]


def due_amount(conn: sqlite3.Connection, filing_id: int, form_code: str) -> float | None:
    """本期应补（退）额：增值税按行次（行次多年稳定），企业所得税按标签匹配。"""
    rows = conn.execute(
        "SELECT row_key, col_key, value_numeric, label FROM tax_filing_metrics WHERE filing_id=?",
        (filing_id,),
    ).fetchall()
    values = {(r["row_key"], r["col_key"]): r["value_numeric"] for r in rows}

    def pick(row_key: str, keys: tuple[str, ...]) -> float | None:
        total = 0.0
        found = False
        for key in keys:
            v = values.get((row_key, key))
            if v is not None:
                total += v
                found = True
        return total if found else None

    if form_code == "vat_small_main":
        due = pick("22", ("goods_current", "service_current"))
        return due if due is not None else pick("20", ("goods_current", "service_current"))
    if form_code == "vat_general_main":
        due = pick("34", ("general_current",))
        return due if due is not None else pick("24", ("general_current",))
    if form_code == "vat_trial_main":
        # 试行版栏次是编码制：0C02=0B20-0C01（本期应补退）
        return pick("0C02", ("general_current",))
    if form_code in {"cit_annual_main", "cit_prepay_main"}:
        return _pick_cit_due(list(rows))
    if form_code == "disability_fund_main":
        # 单行表：本期应补（退）费额 = 栏次 10（c9）
        return pick("1", ("c9",))
    if form_code == "property_behaviour_tax_main":
        # 优先取「合计」行的应补（退）税额，没有合计行就把各税种逐行相加
        total = values.get(("合计", "c10"))
        if total is not None:
            return total
        parts = [v for (row_key, col_key), v in values.items() if col_key == "c10" and v is not None]
        return round(sum(parts), 2) if parts else None
    return None


def tax_kind_of(form_code: str) -> dict[str, str]:
    kind, label, scope = TAX_KIND_META.get(form_code, ("other", "其他", "未识别"))
    return {"tax_kind": kind, "tax_kind_label": label, "scope_label": scope}


# ---------------------------------------------------------------------------
# 申报表种类 / 官方表单目录 / 台账
# ---------------------------------------------------------------------------

def _vat_type_for_codes(codes: set[str]) -> str:
    if "vat_trial_main" in codes:
        return "vat_trial"
    if "vat_general_main" in codes:
        return "vat_general"
    if "vat_small_main" in codes:
        return "vat_small"
    return ""


def _period_vat_types(conn: sqlite3.Connection) -> dict[tuple[int, str], str]:
    """每个 (公司, 属期) 的增值税申报表类型：属期内主表优先，其次公司纳税人类型兜底。

    小规模纳税人申报表也有附列资料（一）和增值税减免税申报明细表（与一般纳税人共用
    form_code），只看 form_code 会把它们错归到一般纳税人；必须看属期内主表是哪种。
    """
    try:
        company_default = {
            int(r["id"]): ("vat_small" if _clean_text(r["taxpayer_type"]) == "小规模" else "vat_general")
            for r in conn.execute("SELECT id, taxpayer_type FROM companies").fetchall()
        }
    except (sqlite3.OperationalError, IndexError):
        company_default = {}
    codes_by_period: dict[tuple[int, str], set[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT company_id, period_key, form_code FROM tax_filings "
        "WHERE form_code IN ('vat_trial_main', 'vat_general_main', 'vat_small_main')"
    ).fetchall():
        codes_by_period.setdefault((int(row["company_id"]), row["period_key"]), set()).add(row["form_code"])
    result: dict[tuple[int, str], str] = {}
    for key, codes in codes_by_period.items():
        kind = _vat_type_for_codes(codes)
        if kind:
            result[key] = kind
    if company_default:
        placeholders = ",".join("?" for _ in _VAT_SHARED_CODES)
        for row in conn.execute(
            f"SELECT DISTINCT company_id, period_key FROM tax_filings WHERE form_code IN ({placeholders})",
            tuple(sorted(_VAT_SHARED_CODES)),
        ).fetchall():
            key = (int(row["company_id"]), row["period_key"])
            if key not in result:
                result[key] = company_default.get(key[0], "vat_general")
    return result


def _form_family_info(form_code: str, period_key: str, *, vat_type: str = "") -> dict[str, Any]:
    """归档库里的「申报表种类」：同公司同属期同 family 的表单合成一张完整申报表。

    cit_schedule（企业所得税附表）按属期归到年报 / 季度预缴：年度属期是 4 位年份。
    增值税共享附表按 vat_type（属期内主表类型 / 公司纳税人类型）归到对应申报表。
    """
    family, label, order = _FORM_FAMILY_META.get(form_code, ("other", "其他", 99))
    if form_code == "cit_schedule":
        if re.fullmatch(r"\d{4}", period_key or ""):
            family, label, order = "cit_annual", _FAMILY_LABELS["cit_annual"], 20
        else:
            family, label, order = "cit_prepay", _FAMILY_LABELS["cit_prepay"], 20
    elif form_code in _VAT_SHARED_CODES and vat_type in _FAMILY_LABELS:
        family, label = vat_type, _FAMILY_LABELS[vat_type]
    return {
        "form_family": family,
        "form_family_label": label,
        "form_family_order": _FAMILY_ORDER.get(family, 999),
        "form_order": order,
    }


def _catalog_form_name(family: str, form_code: str, fallback: str = "") -> str:
    return _CATALOG_FORM_NAMES.get((family, form_code), fallback or form_code)


def catalog_payload() -> list[dict[str, Any]]:
    """内置官方申报表目录：申报表种类 → 官方表单清单（前端下拉用，不依赖已导入数据）。"""
    out: list[dict[str, Any]] = []
    for entry in _DECLARATION_CATALOG:
        family = entry["family"]
        out.append({
            "family": family,
            "label": _FAMILY_LABELS.get(family, family),
            "order": _FAMILY_ORDER.get(family, 999),
            "tax_kind": _FAMILY_TAX_KIND.get(family, ("other", "其他"))[0],
            "tax_kind_label": _FAMILY_TAX_KIND.get(family, ("other", "其他"))[1],
            "forms": [{"form_code": code, "name": name, "order": index}
                      for index, (code, name) in enumerate(entry["forms"], start=1)],
        })
    return out


def rebuild_declarations(conn: sqlite3.Connection) -> None:
    """全量刷新申报表台账（幂等）：一张申报表（公司+属期+申报表种类）一行，并回写 declaration_id。"""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT id, company_id, period_key, period_start, period_end, tax_no, form_code, created_at "
        "FROM tax_filings ORDER BY id"
    ).fetchall()
    vat_types = _period_vat_types(conn)
    groups: dict[tuple[int, str, str], list[tuple[sqlite3.Row, dict[str, Any]]]] = {}
    for row in rows:
        key = (int(row["company_id"]), row["period_key"])
        meta = _form_family_info(row["form_code"], row["period_key"], vat_type=vat_types.get(key, ""))
        groups.setdefault((key[0], key[1], meta["form_family"]), []).append((row, meta))
    now = datetime.now().isoformat(timespec="seconds")
    keep_ids: list[int] = []
    for (company_id, period_key, family), items in groups.items():
        items.sort(key=lambda item: (item[1]["form_order"], int(item[0]["id"])))
        primary, meta = items[0]
        filing_ids = [int(it[0]["id"]) for it in items]
        codes = [it[0]["form_code"] for it in items]
        tax_kind, tax_kind_label = _FAMILY_TAX_KIND.get(family, ("other", "其他"))
        period_start = next((it[0]["period_start"] for it in items if _clean_text(it[0]["period_start"])), "") or ""
        period_end = next((it[0]["period_end"] for it in items if _clean_text(it[0]["period_end"])), "") or ""
        tax_no = next((_clean_text(it[0]["tax_no"]) for it in items if _clean_text(it[0]["tax_no"])), "") or ""
        created_at = min((it[0]["created_at"] or "") for it in items) or now
        existing = conn.execute(
            "SELECT id FROM tax_filing_declarations WHERE company_id=? AND period_key=? AND form_family=?",
            (company_id, period_key, family),
        ).fetchone()
        values = (period_start, period_end, tax_no, meta["form_family_label"], meta["form_family_order"],
                  tax_kind, tax_kind_label, len(items), json.dumps(codes, ensure_ascii=False),
                  int(primary["id"]), now)
        if existing:
            decl_id = int(existing["id"])
            conn.execute(
                "UPDATE tax_filing_declarations SET period_start=?, period_end=?, tax_no=?, family_label=?, "
                "family_order=?, tax_kind=?, tax_kind_label=?, form_count=?, form_codes_json=?, "
                "primary_filing_id=?, updated_at=? WHERE id=?",
                (*values, decl_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO tax_filing_declarations (period_start, period_end, tax_no, family_label, family_order, "
                "tax_kind, tax_kind_label, form_count, form_codes_json, primary_filing_id, updated_at, "
                "company_id, period_key, form_family, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*values, company_id, period_key, family, created_at),
            )
            decl_id = int(cur.lastrowid)
        conn.executemany("UPDATE tax_filings SET declaration_id=? WHERE id=?",
                         [(decl_id, fid) for fid in filing_ids])
        keep_ids.append(decl_id)
    if keep_ids:
        placeholders = ",".join("?" for _ in keep_ids)
        conn.execute(f"UPDATE tax_filings SET declaration_id=NULL WHERE declaration_id IS NOT NULL "
                     f"AND declaration_id NOT IN ({placeholders})", keep_ids)
        conn.execute(f"DELETE FROM tax_filing_declarations WHERE id NOT IN ({placeholders})", keep_ids)
    else:
        conn.execute("UPDATE tax_filings SET declaration_id=NULL WHERE declaration_id IS NOT NULL")
        conn.execute("DELETE FROM tax_filing_declarations")


def sync_declarations(db_path: str | Path) -> None:
    """启动时确保台账与 tax_filings 一致（历史数据升级后自动补台账）。"""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        ensure_schema(conn)
        rebuild_declarations(conn)
        conn.commit()


# ---------------------------------------------------------------------------
# 原文留存去重（页内容指纹）
# ---------------------------------------------------------------------------

def _filing_page_signature(page: dict[str, Any]) -> str:
    """原文留存页指纹：标题 + 表格原文（空白归一）。指纹相同 = 同一页，用于去重/合并。"""
    rows = [[re.sub(r"\s+", "", "" if cell is None else str(cell)) for cell in (row or [])]
            for row in (page.get("rows") or [])]
    title = re.sub(r"\s+", "", str(page.get("title") or ""))
    if not rows and not title:
        return ""
    payload = {"title": title, "rows": rows}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:20]


def _filing_signatures(raw_json: str) -> list[str]:
    try:
        pages = json.loads(raw_json or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(pages, list):
        return []
    out: list[str] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        sig = _filing_page_signature(page)
        if sig:
            out.append(sig)
    return out


def _page_content_signature(page: dict[str, Any]) -> str:
    """合并查看去重用：同一页（标题 + 单元格文字）只展示一次。"""
    payload = {
        "top": re.sub(r"\s+", "", str(page.get("top") or "")),
        "rows": [[re.sub(r"\s+", "", str((cell or {}).get("t") or "")) for cell in (row or [])]
                 for row in (page.get("rows") or [])],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]


def _grouped_filing_metrics(pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """按合并后的页面重建原文留存类申报表的 metrics / 体检结论。"""
    metrics: list[dict[str, Any]] = []
    for page in pages:
        code = page.get("form_code") or "unknown"
        parsed = engine.extract_page_data(page.get("rows") or [], code)
        metrics.extend(engine.metrics_from_page({"form_code": code, "parsed": parsed}))
    findings, _summary = engine.recheck_from_raw(pages)
    own_summary = {
        "passed": sum(1 for f in findings if f["severity"] == "pass"),
        "warn": sum(1 for f in findings if f["severity"] in {"warn", "info"}),
        "fail": sum(1 for f in findings if f["severity"] == "alert"),
    }
    return metrics, own_summary, findings


def dedup_tax_filings(db_path: str | Path) -> None:
    """启动自检：合并「原文留存」类申报表（unknown / cit_schedule）里重复的归档记录。

    同一张附表既可能来自税局批量下载整档，也可能来自逐表下载单档、或手工重导；
    旧逻辑只按 document_key / 页标题集合匹配，内容相同但来源不同就会落成多条记录
    （归档库看起来就是同一份申报表重复出现）。这里按页内容指纹（标题 + 表格原文）
    去重：页面有重叠的记录合并为一条（优先保留页数更全的一条），重复记录及其
    metrics 删除。幂等，只跑一次（settings 标记）。
    """
    marker = "tax_filing_dedup_v1"
    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            if conn.execute("SELECT value FROM settings WHERE key=?", (marker,)).fetchone():
                return
            rows = [dict(r) for r in conn.execute(
                "SELECT id, company_id, form_code, period_key, raw_json FROM tax_filings "
                "WHERE form_code IN ('unknown','cit_schedule') ORDER BY company_id, form_code, period_key, id"
            ).fetchall()]
            groups: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
            for row in rows:
                groups.setdefault((int(row["company_id"]), row["form_code"], row["period_key"]), []).append(row)
            plans: list[tuple[int, list[dict[str, Any]] | None, list[int]]] = []
            for items in groups.values():
                if len(items) < 2:
                    continue
                sigs = {int(it["id"]): set(_filing_signatures(it["raw_json"])) for it in items}
                parent = {int(it["id"]): int(it["id"]) for it in items}

                def find(value: int) -> int:
                    while parent[value] != value:
                        parent[value] = parent[parent[value]]
                        value = parent[value]
                    return value

                ids = list(sigs)
                for i in range(len(ids)):
                    for j in range(i + 1, len(ids)):
                        if sigs[ids[i]] and sigs[ids[j]] and (sigs[ids[i]] & sigs[ids[j]]):
                            left, right = find(ids[i]), find(ids[j])
                            if left != right:
                                parent[right] = left
                clusters: dict[int, list[dict[str, Any]]] = {}
                for item in items:
                    clusters.setdefault(find(int(item["id"])), []).append(item)
                for cluster in clusters.values():
                    if len(cluster) < 2:
                        continue
                    cluster.sort(key=lambda it: (-len(sigs[int(it["id"])]), int(it["id"])))
                    keeper = cluster[0]
                    keeper_pages = list(json.loads(keeper["raw_json"] or "[]"))
                    seen = set(_filing_signatures(keeper["raw_json"]))
                    changed = False
                    for other in cluster[1:]:
                        for page in json.loads(other["raw_json"] or "[]"):
                            sig = _filing_page_signature(page) if isinstance(page, dict) else ""
                            if not sig or sig in seen:
                                continue
                            seen.add(sig)
                            keeper_pages.append(page)
                            changed = True
                    plans.append((int(keeper["id"]), keeper_pages if changed else None,
                                  [int(o["id"]) for o in cluster[1:]]))
            if not plans:
                conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)",
                             (marker, "merged=0"))
                conn.commit()
                return
            conn.execute("BEGIN IMMEDIATE")
            merged = removed = 0
            for keeper_id, merged_pages, dead_ids in plans:
                if merged_pages is not None:
                    metrics, own_summary, _findings = _grouped_filing_metrics(merged_pages)
                    conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (keeper_id,))
                    for m in metrics:
                        conn.execute(
                            "INSERT INTO tax_filing_metrics (filing_id, row_key, label, col_key, value_numeric, raw_text) "
                            "VALUES (?,?,?,?,?,?)",
                            (keeper_id, m["row_key"], m.get("label", ""), m["col_key"],
                             m.get("value_numeric"), m.get("raw_text", "")),
                        )
                    conn.execute(
                        "UPDATE tax_filings SET raw_json=?, check_summary_json=? WHERE id=?",
                        (json.dumps(merged_pages, ensure_ascii=False),
                         json.dumps(own_summary, ensure_ascii=False), keeper_id),
                    )
                for dead_id in dead_ids:
                    conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (dead_id,))
                    conn.execute("DELETE FROM tax_filings WHERE id=?", (dead_id,))
                    removed += 1
                merged += 1
            conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)",
                         (marker, f"merged={merged},removed={removed}"))
            conn.commit()
    except Exception:  # noqa: BLE001 - 迁移失败不阻塞启动
        import logging
        logging.getLogger(__name__).exception("申报表原文留存去重失败")


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------

def _company_tax_no(conn: sqlite3.Connection, company_id: int) -> str:
    row = conn.execute("SELECT tax_no FROM companies WHERE id=?", (company_id,)).fetchone()
    return (row[0] or "").strip() if row else ""


def _bundle_pages(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """按表单把页面分组；未识别页合并成一条 unknown（原文留存）。"""
    bundles: dict[str, dict[str, Any]] = {}
    unknown_pages: list[dict[str, Any]] = []
    for page in result.get("pages") or []:
        code = page.get("form_code") or engine.UNKNOWN_FORM
        if code == engine.UNKNOWN_FORM:
            unknown_pages.append({"form_code": code, "title": page.get("title", ""),
                                  "rows": page.get("rows") or []})
            continue
        bundle = bundles.setdefault(code, {
            "form_code": code,
            "form_title": "企业所得税附表（原文留存）" if code == "cit_schedule" else page.get("title", code),
            "pages": [],
            "metrics": [],
        })
        bundle["pages"].append({"form_code": code, "title": page.get("title", ""),
                                "rows": page.get("rows") or []})
        bundle["metrics"].extend(engine.metrics_from_page(page))
    if unknown_pages:
        bundles[engine.UNKNOWN_FORM] = {
            "form_code": engine.UNKNOWN_FORM, "form_title": "未识别页面（原文留存）",
            "pages": unknown_pages, "metrics": [],
        }
    return bundles


def _move_with_retry(src: Path, dst: Path, attempts: int = 6) -> None:
    """移动文件，遇到 Windows 文件占用（WinError 32）重试。"""
    last: OSError | None = None
    for i in range(attempts):
        try:
            shutil.move(str(src), str(dst))
            return
        except OSError as exc:
            last = exc
            time.sleep(0.6 * (i + 1))
    if last is not None:
        raise last


def _upsert_filing(conn: sqlite3.Connection, company_id: int, page_bundle: dict[str, Any],
                   source_file: str, overwrite: bool) -> dict[str, Any] | str:
    """按 (company_id, form_code, period_key[, document_key]) 幂等写入一条申报表 + metrics。

    原文留存（unknown / cit_schedule）另按页面内容去重：同一页可能来自「批量下载整档」、
    「逐表下载单档」或「手工再导一次」，内容互为子集或重叠时并入已有记录（保留更全的页），
    不再新增行。
    """
    candidates = conn.execute(
        "SELECT id, filed_at, source_file, raw_json, document_key FROM tax_filings "
        "WHERE company_id=? AND form_code=? AND period_key=?",
        (company_id, page_bundle["form_code"], page_bundle["period_key"]),
    ).fetchall()
    grouped = page_bundle["form_code"] in ("unknown", "cit_schedule")
    incoming = page_bundle.get("portal_revision") or ""
    document_key = (page_bundle.get("portal_form") or "") if grouped else ""
    existing = next((row for row in candidates if row["document_key"] == document_key), None)
    if grouped and (not incoming or existing is None):
        titles = {p.get("title") for p in json.loads(page_bundle["raw_json"])} - {None, ""}
        matching = [row for row in candidates if (not incoming or not row["document_key"])
                    and titles and titles == {p.get("title") for p in json.loads(row["raw_json"])} - {None, ""}]
        if len(matching) == 1:
            existing = matching[0]
            document_key = document_key or existing["document_key"]

    merged_pages: list[dict[str, Any]] | None = None
    absorbed: list[sqlite3.Row] = []
    incoming_pages = json.loads(page_bundle["raw_json"] or "[]")
    incoming_pairs = [(p, _filing_page_signature(p)) for p in incoming_pages if isinstance(p, dict)]
    incoming_sigs = [sig for _, sig in incoming_pairs if sig]
    incoming_set = set(incoming_sigs)
    if grouped:
        overlapping: list[tuple[sqlite3.Row, set[str]]] = []
        for row in candidates:
            if existing is not None and row["id"] == existing["id"]:
                continue
            sigs = set(_filing_signatures(row["raw_json"]))
            if sigs and incoming_set and (sigs & incoming_set):
                overlapping.append((row, sigs))
        if existing is None and incoming_set:
            covered = next(((row, sigs) for row, sigs in overlapping if incoming_set <= sigs), None)
            if covered is not None:
                existing = covered[0]
                document_key = document_key or existing["document_key"]
                overlapping = [(row, sigs) for row, sigs in overlapping if row["id"] != existing["id"]]
            elif overlapping:
                base_row, _ = max(overlapping, key=lambda item: (len(item[1]), -int(item[0]["id"])))
                existing = base_row
                document_key = document_key or (base_row["document_key"] or "")
                overlapping = [(row, sigs) for row, sigs in overlapping if row["id"] != existing["id"]]
        if existing is not None:
            existing_pages = json.loads(existing["raw_json"] or "[]")
            existing_sigs = [_filing_page_signature(p) for p in existing_pages if isinstance(p, dict)]
            existing_set = set(existing_sigs)
            if incoming_set > existing_set:
                base_pages = list(incoming_pages)
                base_set = set(incoming_sigs)
            else:
                base_pages = list(existing_pages)
                base_set = set(existing_sigs)
            for page, sig in incoming_pairs:
                if sig and sig not in base_set:
                    base_set.add(sig)
                    base_pages.append(page)
            for row, _sigs in overlapping:
                for page in json.loads(row["raw_json"] or "[]"):
                    sig = _filing_page_signature(page) if isinstance(page, dict) else ""
                    if sig and sig not in base_set:
                        base_set.add(sig)
                        base_pages.append(page)
            if base_set != incoming_set:
                merged_pages = base_pages
            absorbed = [row for row, sigs in overlapping if sigs <= base_set]

    raw_json_final = json.dumps(merged_pages, ensure_ascii=False) if merged_pages is not None else page_bundle["raw_json"]
    duplicate_content = False
    if grouped and existing is not None:
        existing_set0 = set(_filing_signatures(existing["raw_json"]))
        duplicate_content = bool(incoming_set) and incoming_set <= existing_set0
    if existing and incoming:
        previous, _ = _filing_version(Path(existing["source_file"] or "").name)
        if not previous:
            previous = (existing["filed_at"] or "")[:10].replace("-", "")
        if incoming < previous:
            return "conflict"
        stored = Path(existing["source_file"] or "")
        if (not overwrite and incoming == previous and stored.is_file()
                and stored.stat().st_size == Path(source_file).stat().st_size):
            return "conflict"
    elif existing and not overwrite and not (grouped and not duplicate_content):
        return "conflict"
    now = datetime.now().isoformat(timespec="seconds")
    if existing:
        filing_id = int(existing["id"])
        document_key = document_key or (existing["document_key"] or "")
        conn.execute(
            """UPDATE tax_filings SET form_title=?, period_start=?, period_end=?, tax_no=?, raw_json=?,
               source_file=?, filed_at=?, check_summary_json=?, created_at=?, document_key=? WHERE id=?""",
            (page_bundle["form_title"], page_bundle["period_start"], page_bundle["period_end"],
             page_bundle["tax_no"], raw_json_final, source_file, page_bundle["filed_at"],
             json.dumps(page_bundle["check_summary"], ensure_ascii=False), now, document_key, filing_id),
        )
        conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (filing_id,))
    else:
        cur = conn.execute(
            """INSERT INTO tax_filings (company_id, form_code, form_title, period_key, period_start, period_end,
               tax_no, raw_json, source_file, filed_at, check_summary_json, created_at, document_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (company_id, page_bundle["form_code"], page_bundle["form_title"], page_bundle["period_key"],
             page_bundle["period_start"], page_bundle["period_end"], page_bundle["tax_no"],
             raw_json_final, source_file, page_bundle["filed_at"],
             json.dumps(page_bundle["check_summary"], ensure_ascii=False), now, document_key),
        )
        filing_id = int(cur.lastrowid)
    metrics = page_bundle.get("metrics") or []
    if merged_pages is not None:
        metrics = []
        for page in merged_pages:
            code = page.get("form_code") or page_bundle["form_code"]
            parsed = engine.extract_page_data(page.get("rows") or [], code)
            metrics.extend(engine.metrics_from_page({"form_code": code, "parsed": parsed}))
    for m in metrics:
        conn.execute(
            "INSERT INTO tax_filing_metrics (filing_id, row_key, label, col_key, value_numeric, raw_text) "
            "VALUES (?,?,?,?,?,?)",
            (filing_id, m["row_key"], m.get("label", ""), m["col_key"],
             m.get("value_numeric"), m.get("raw_text", "")),
        )
    for row in absorbed:
        dead_id = int(row["id"])
        if dead_id == filing_id:
            continue
        conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (dead_id,))
        conn.execute("DELETE FROM tax_filings WHERE id=?", (dead_id,))
    return {"id": filing_id, "form_code": page_bundle["form_code"], "form_title": page_bundle["form_title"],
            "period_key": page_bundle["period_key"], "check_summary": page_bundle["check_summary"]}


def parse_and_store(db_path: str | Path, pdf_path: str | Path, company_id: int,
                    original_name: str = "", home: str | Path | None = None,
                    overwrite: bool = True) -> dict[str, Any]:
    """解析一份申报表 PDF 并按 (公司, 表单, 属期[, 表单标识]) 幂等入库。

    返回 {period_key, forms, due_total, check_summary, archived}。
    主体税号与当前公司不一致时抛 ValueError（防止把别家的申报表记到本公司）。
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise ValueError("申报表文件不存在")
    result = engine.parse_tax_filing_pdf(pdf_path)
    period_key = result.get("period_key") or ""
    # 属期双源校验 + 文件名兜底（与发票助手 _process_tax_filing_pdf 一致）：
    # A100000 简版导出、附列资料、财产和行为税表内无属期行，靠文件名「(起-止)」识别；
    # CEO 上传落盘名会剥掉中文/括号，所以必须用 original_name 而不是 pdf_path.name。
    fn_period = engine._period_from_filename(Path(original_name or pdf_path.name).name)
    if fn_period and period_key and fn_period["period_key"] != period_key:
        raise ValueError(f"属期不一致：文件名显示 {fn_period['period_key']}，PDF 内显示 {period_key}，请核对后再导入")
    if fn_period and not period_key:
        period_key = fn_period["period_key"]
        for key in ("period_start", "period_end"):
            if not result.get(key):
                result[key] = fn_period.get(key, "")
    if not period_key:
        raise ValueError("未能识别税款所属期（PDF 内与文件名均未找到），请确认文件是否为申报表导出件")

    db_path = Path(db_path)
    home = Path(home) if home else db_path.parent
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        own_tax = _company_tax_no(conn, company_id)
        ensure_schema(conn)
    pdf_tax = (result.get("tax_no") or "").strip()
    if pdf_tax and own_tax and _norm_tax_no(pdf_tax) != _norm_tax_no(own_tax):
        raise ValueError(f"申报表内税号 {pdf_tax} 与当前公司税号 {own_tax} 不一致，请切换公司后再导入")

    # 税局归档名里带实际申报日与表单标识：批量下载整档 / 逐表下载单档据此区分
    portal_revision, portal_form = _filing_version(Path(original_name or pdf_path.name).name)
    if portal_revision:
        day = portal_revision[:8]
        result["filed_at"] = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    result["period_key"] = period_key

    bundles = _bundle_pages(result)
    if not bundles:
        raise ValueError("PDF 内未解析出任何页面内容")

    primary = next((code for code in sorted(bundles, key=lambda c: FORM_ORDER.get(c, 5))
                    if code != engine.UNKNOWN_FORM), engine.UNKNOWN_FORM)
    year = (result.get("period_start") or period_key)[:4]
    scope = own_tax or pdf_tax or f"company_{company_id}"
    archive_dir = home / "data" / "tax_filing" / scope / year
    archive_dir.mkdir(parents=True, exist_ok=True)
    marker = f"_申报{portal_revision}_{portal_form}" if portal_revision else ""
    ts = datetime.now().strftime("%Y%m%d%H%M%S_%f")
    target = archive_dir / f"{primary}_{period_key}{marker}_{ts}.pdf"
    archived = ""
    try:
        if pdf_path.parent.resolve() != archive_dir.resolve():
            _move_with_retry(pdf_path, target)
            archived = str(target)
        else:
            archived = str(pdf_path)
            target = pdf_path
    except OSError:
        archived = str(pdf_path)
        target = pdf_path

    now = datetime.now().isoformat(timespec="seconds")
    saved: list[dict[str, Any]] = []
    conflicts: list[str] = []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        ensure_schema(conn)
        for code, bundle in bundles.items():
            own = [f for f in (result.get("findings") or []) if f.get("form") == code]
            summary = {
                "passed": sum(1 for f in own if f["severity"] == "pass"),
                "warn": sum(1 for f in own if f["severity"] in {"warn", "info"}),
                "fail": sum(1 for f in own if f["severity"] == "alert"),
            }
            page_bundle = {
                "form_code": code,
                "form_title": bundle["form_title"],
                "period_key": period_key,
                "period_start": result.get("period_start", ""),
                "period_end": result.get("period_end", ""),
                "tax_no": pdf_tax,
                "filed_at": result.get("filed_at", ""),
                "raw_json": json.dumps(bundle["pages"], ensure_ascii=False),
                "check_summary": summary,
                "metrics": bundle["metrics"],
                "portal_revision": portal_revision,
                "portal_form": portal_form,
            }
            outcome = _upsert_filing(conn, company_id, page_bundle, archived, overwrite)
            if outcome == "conflict":
                conflicts.append(f"{bundle['form_title']}（{period_key}）")
                continue
            filing_id = int(outcome["id"])
            outcome["due_amount"] = due_amount(conn, filing_id, code)
            saved.append(outcome)
        if saved:
            try:
                rebuild_declarations(conn)
            except Exception:  # noqa: BLE001 - 台账刷新失败不阻断表单导入
                import logging
                logging.getLogger(__name__).exception("申报表台账刷新失败")
        conn.commit()

    if conflicts and not saved:
        raise ValueError("已存在同属期同表单：" + "；".join(conflicts))

    due_total = sum(x["due_amount"] for x in saved if x.get("due_amount") is not None) if saved else None
    return {
        "period_key": period_key,
        "period_start": result.get("period_start", ""),
        "period_end": result.get("period_end", ""),
        "forms": saved,
        "due_total": due_total,
        "check_summary": result.get("check_summary") or {},
        "archived": archived,
        "conflict": bool(conflicts),
    }


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _decorate_filing_row(conn: sqlite3.Connection, item: dict[str, Any], vat_types: dict | None = None) -> dict[str, Any]:
    item["check_summary"] = json.loads(item.pop("check_summary_json", "{}") or "{}")
    item["due_amount"] = due_amount(conn, int(item["id"]), item["form_code"])
    item.update(tax_kind_of(item["form_code"]))
    item["kind_rank"] = FORM_ORDER.get(item["form_code"], 5)
    vat_types = vat_types if vat_types is not None else _period_vat_types(conn)
    key = (int(item["company_id"]), item["period_key"])
    item.update(_form_family_info(item["form_code"], item["period_key"], vat_type=vat_types.get(key, "")))
    return item


def list_filings(db_path: str | Path, company_id: int, limit: int = 100, *,
                 family: str = "", form_code: str = "", q: str = "",
                 date_from: str = "", date_to: str = "") -> list[dict[str, Any]]:
    """单张表单列表（归档库「单表单」视图 / 兼容旧调用）。"""
    clauses = ["company_id=?"]
    params: list[Any] = [company_id]
    if form_code:
        clauses.append("form_code=?")
        params.append(form_code)
    if q:
        like = f"%{q}%"
        clauses.append("(form_title LIKE ? OR period_key LIKE ? OR tax_no LIKE ? OR source_file LIKE ?)")
        params.extend([like, like, like, like])
    if date_from:
        clauses.append("COALESCE(NULLIF(period_end,''), period_start) >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("COALESCE(NULLIF(period_start,''), period_end) <= ?")
        params.append(date_to)
    where = " WHERE " + " AND ".join(clauses)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        ensure_schema(conn)
        rows = conn.execute(
            f"""SELECT id,company_id,form_code,form_title,period_key,period_start,period_end,
                       tax_no,source_file,filed_at,check_summary_json,created_at
                FROM tax_filings{where}
                ORDER BY period_key DESC, id DESC LIMIT ?""",
            [*params, max(1, min(int(limit), 500))],
        ).fetchall()
        vat_types = _period_vat_types(conn)
        out = []
        for row in rows:
            item = dict(row)
            _decorate_filing_row(conn, item, vat_types)
            if family and item["form_family"] != family:
                continue
            out.append(item)
    # 同属期按「主表 → 附加税费 → 附表 → 未识别」排列，便于直接阅读
    out.sort(key=lambda x: (x["period_key"], -x["kind_rank"]), reverse=True)
    return out


def list_declarations(db_path: str | Path, company_id: int, limit: int = 500, *,
                      family: str = "", q: str = "", date_from: str = "", date_to: str = "") -> list[dict[str, Any]]:
    """申报表台账列表：一行 = 一张完整申报表（公司 + 属期 + 申报表种类），其下挂全部表单。"""
    clauses = ["d.company_id=?"]
    params: list[Any] = [company_id]
    if family:
        clauses.append("d.form_family=?")
        params.append(family)
    if q:
        like = f"%{q}%"
        clauses.append(
            "(d.family_label LIKE ? OR d.period_key LIKE ? OR d.tax_no LIKE ? "
            "OR EXISTS (SELECT 1 FROM tax_filings x WHERE x.declaration_id=d.id AND x.form_title LIKE ?))"
        )
        params.extend([like, like, like, like])
    if date_from:
        clauses.append("COALESCE(NULLIF(d.period_end,''), d.period_start) >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("COALESCE(NULLIF(d.period_start,''), d.period_end) <= ?")
        params.append(date_to)
    where = " WHERE " + " AND ".join(clauses)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        ensure_schema(conn)
        if not conn.execute("SELECT 1 FROM tax_filing_declarations LIMIT 1").fetchone():
            if conn.execute("SELECT 1 FROM tax_filings LIMIT 1").fetchone():
                rebuild_declarations(conn)
                conn.commit()
        decl_rows = conn.execute(
            f"""SELECT d.id, d.company_id, d.period_key, d.period_start, d.period_end,
                       d.tax_no, d.form_family, d.family_label, d.family_order, d.tax_kind,
                       d.tax_kind_label, d.form_count, d.form_codes_json, d.primary_filing_id,
                       d.created_at, d.updated_at
                FROM tax_filing_declarations d{where}
                ORDER BY d.period_key DESC, d.family_order ASC, d.id ASC LIMIT ?""",
            [*params, max(1, min(int(limit), 500))],
        ).fetchall()
        decl_ids = [int(r["id"]) for r in decl_rows]
        forms_by_decl: dict[int, list[dict[str, Any]]] = {}
        if decl_ids:
            placeholders = ",".join("?" for _ in decl_ids)
            vat_types = _period_vat_types(conn)
            for fr in conn.execute(
                f"SELECT id, declaration_id, company_id, form_code, form_title, period_key, check_summary_json "
                f"FROM tax_filings WHERE declaration_id IN ({placeholders}) ORDER BY id",
                decl_ids,
            ).fetchall():
                key = (int(fr["company_id"]), fr["period_key"])
                meta = _form_family_info(fr["form_code"], fr["period_key"], vat_type=vat_types.get(key, ""))
                forms_by_decl.setdefault(int(fr["declaration_id"]), []).append({
                    "id": int(fr["id"]),
                    "form_code": fr["form_code"],
                    "form_title": fr["form_title"],
                    "form_name": _catalog_form_name(meta["form_family"], fr["form_code"], fr["form_title"]),
                    "form_order": meta["form_order"],
                    "due_amount": due_amount(conn, int(fr["id"]), fr["form_code"]),
                    "check_summary": json.loads(fr["check_summary_json"] or "{}"),
                })
        result: list[dict[str, Any]] = []
        for decl in decl_rows:
            forms = sorted(forms_by_decl.get(int(decl["id"]), []), key=lambda f: (f["form_order"], f["id"]))
            check = {"passed": 0, "warn": 0, "fail": 0}
            due_total: float | None = None
            for form in forms:
                cs = form.get("check_summary") or {}
                for name in ("passed", "warn", "fail"):
                    check[name] += int(cs.get(name) or 0)
                if form.get("due_amount") is not None:
                    due_total = round((due_total or 0) + float(form["due_amount"]), 2)
            result.append({
                "id": int(decl["id"]),
                "company_id": int(decl["company_id"]),
                "period_key": decl["period_key"],
                "period_start": decl["period_start"] or "",
                "period_end": decl["period_end"] or "",
                "tax_no": decl["tax_no"] or "",
                "form_family": decl["form_family"],
                "form_family_label": decl["family_label"],
                "form_family_order": int(decl["family_order"] or 999),
                "tax_kind": decl["tax_kind"],
                "tax_kind_label": decl["tax_kind_label"],
                "form_count": len(forms) or int(decl["form_count"] or 0),
                "forms": forms,
                "form_names": [form["form_name"] for form in forms],
                "form_codes": json.loads(decl["form_codes_json"] or "[]"),
                "due_amount": due_total,
                "check_summary": check,
                "annotation_count": 0,
                "created_at": decl["created_at"] or "",
                "updated_at": decl["updated_at"] or "",
            })
    return result


def summary(db_path: str | Path, company_id: int, limit: int = 3) -> dict[str, Any]:
    """首页用：最近几个属期的主表 + 勾稽告警数 + 最近应补退合计。"""
    filings = list_filings(db_path, company_id, limit=200)
    mains = [f for f in filings if f["form_code"] in
             {"vat_general_main", "vat_small_main", "cit_prepay_main", "cit_annual_main"}]
    periods: list[str] = []
    recent: list[dict[str, Any]] = []
    for f in mains:
        if f["period_key"] not in periods:
            if len(periods) >= limit:
                break
            periods.append(f["period_key"])
        recent.append(f)
    total = sum(f["due_amount"] for f in recent if f.get("due_amount") is not None) if recent else None
    alerts = sum(int(f["check_summary"].get("fail") or 0) for f in filings)
    return {"count": len(filings), "latest_period": periods[0] if periods else "",
            "recent": recent, "due_total": total, "alerts": alerts}


def filing_detail(db_path: str | Path, filing_id: int, company_id: int | None = None) -> dict[str, Any] | None:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        sql = """SELECT f.*, c.name AS company_name FROM tax_filings f
                 LEFT JOIN companies c ON c.id=f.company_id WHERE f.id=?"""
        params: list[Any] = [filing_id]
        if company_id is not None:
            sql += " AND f.company_id=?"
            params.append(company_id)
        row = conn.execute(sql, params).fetchone()
        if not row:
            return None
        item = dict(row)
        raw_pages = json.loads(item.pop("raw_json") or "[]")
        item.pop("document_key", None)
        item["check_summary"] = json.loads(item.pop("check_summary_json") or "{}")
        item["due_amount"] = due_amount(conn, filing_id, item["form_code"])
        item.update(tax_kind_of(item["form_code"]))
        key = (int(item["company_id"]), item["period_key"])
        item.update(_form_family_info(item["form_code"], item["period_key"],
                                      vat_type=_period_vat_types(conn).get(key, "")))
        findings, summary_ = engine.recheck_from_raw(raw_pages)
        own = [f for f in findings if f.get("form") == item["form_code"]]
        item["findings"] = own or findings
        item["check_summary"] = summary_
        item["pages"] = engine.structured_pages(raw_pages)
    return item


def delete_filing(db_path: str | Path, filing_id: int, company_id: int) -> bool:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT id FROM tax_filings WHERE id=? AND company_id=?",
                           (filing_id, company_id)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (filing_id,))
        conn.execute("DELETE FROM tax_filings WHERE id=?", (filing_id,))
        try:
            rebuild_declarations(conn)
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("申报表台账刷新失败")
        conn.commit()
    return True


def delete_declaration(db_path: str | Path, declaration_id: int, company_id: int) -> int | None:
    """删除整张申报表（含其下全部表单记录）；归档原件保留在磁盘。返回删除的表单数。"""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        decl = conn.execute(
            "SELECT id FROM tax_filing_declarations WHERE id=? AND company_id=?",
            (declaration_id, company_id)).fetchone()
        if not decl:
            return None
        filing_ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM tax_filings WHERE declaration_id=?", (declaration_id,)).fetchall()]
        for fid in filing_ids:
            conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (fid,))
            conn.execute("DELETE FROM tax_filings WHERE id=?", (fid,))
        conn.execute("DELETE FROM tax_filing_declarations WHERE id=?", (declaration_id,))
        rebuild_declarations(conn)
        conn.commit()
    return len(filing_ids)


# ---------------------------------------------------------------------------
# 原件：单表单页裁切 / 整张申报表合并还原
# ---------------------------------------------------------------------------

def _render_form_pages_cached(path: Path, form_code: str) -> list[dict[str, Any]]:
    """按归档 PDF 的原始单元格几何还原某张表单的页面（带缓存）。"""
    try:
        key = (str(path), path.stat().st_mtime, form_code)
    except OSError:
        key = (str(path), 0.0, form_code)
    pages = _FORM_RENDER_CACHE.get(key)
    if pages is None:
        pages = engine.render_form_pages(path, form_code)
        if len(_FORM_RENDER_CACHE) > 40:
            _FORM_RENDER_CACHE.clear()
        _FORM_RENDER_CACHE[key] = pages
    return pages


def _filing_pages_from_raw(raw_json: str) -> list[dict[str, Any]]:
    """归档 PDF 不存在/无法渲染时的兜底：用 raw_json 的表格原文拼简版页面。"""
    try:
        raw_pages = json.loads(raw_json or "[]")
    except (TypeError, ValueError):
        raw_pages = []
    out: list[dict[str, Any]] = []
    for raw in raw_pages if isinstance(raw_pages, list) else []:
        if not isinstance(raw, dict):
            continue
        rows = raw.get("rows") or []
        width = max((len(r or []) for r in rows), default=0)
        if not width:
            continue
        out.append({
            "widths": [round(100 / width, 3)] * width,
            "rows": [[{"c": ci, "cs": 1, "rs": 1, "t": str(cell if cell is not None else "")}
                      for ci, cell in enumerate(list(row or []) + [""] * (width - len(row or [])))]
                     for row in rows],
            "top": str(raw.get("title") or ""),
            "page": 0,
        })
    return out


def _form_indices_cached(path: Path, form_code: str) -> list[int]:
    """归档 PDF 中属于某张表单的页序号（0 起，含无标题续页），带缓存。"""
    try:
        key = (str(path), path.stat().st_mtime, form_code)
    except OSError:
        key = (str(path), 0.0, form_code)
    cached = _FORM_INDEX_CACHE.get(key)
    if cached is not None:
        return cached
    indices = engine.form_page_indices(path, form_code)
    if len(_FORM_INDEX_CACHE) > 80:
        _FORM_INDEX_CACHE.clear()
    _FORM_INDEX_CACHE[key] = indices
    return indices


def _pdf_page_count(path: Path) -> int | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return None


def extract_pdf_pages_bytes(path: Path, indices: list[int]) -> bytes | None:
    """用 pypdf 从整档 PDF 里裁出指定页；pypdf 不可用/原件异常时返回 None（调用方回退整档）。"""
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        return None
    try:
        reader = PdfReader(str(path))
        writer = PdfWriter()
        for index in indices:
            if 0 <= index < len(reader.pages):
                writer.add_page(reader.pages[index])
        if len(writer.pages) == 0:
            return None
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("PDF 页提取失败：%s", path)
        return None


def single_form_file(db_path: str | Path, filing_id: int, company_id: int) -> tuple[bytes | Path, str] | None:
    """单张表单原件：整档 PDF 里只含该表单的页（不展示同档其他表单）。"""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT source_file, form_code FROM tax_filings WHERE id=? AND company_id=?",
                           (filing_id, company_id)).fetchone()
    if not row or not _clean_text(row["source_file"]):
        return None
    path = Path(row["source_file"])
    if not path.exists():
        return None
    total = _pdf_page_count(path)
    indices: list[int] | None = None
    try:
        indices = _form_indices_cached(path, row["form_code"] or "unknown")
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("单表单原件：表单页定位失败 id=%s", filing_id)
    if indices is not None and total is not None:
        wanted = sorted({index for index in indices if 0 <= index < total})
        if wanted and len(wanted) < total:
            data = extract_pdf_pages_bytes(path, wanted)
            if data is not None:
                return io.BytesIO(data), f"{row['form_code'] or 'form'}.pdf"
        elif not wanted and total > 1:
            return None
    return path, path.name


def _parse_ids(raw: Any) -> list[int]:
    ids: list[int] = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in ids:
            ids.append(int(part))
    return ids


def _declaration_rows(conn: sqlite3.Connection, company_id: int, declaration_id: int | None,
                      ids: list[int]) -> tuple[sqlite3.Row | None, list[dict[str, Any]]]:
    decl_row = None
    if declaration_id is not None:
        decl_row = conn.execute(
            "SELECT id, company_id, period_key, form_family, family_label FROM tax_filing_declarations "
            "WHERE id=? AND company_id=?", (declaration_id, company_id)).fetchone()
        if decl_row is not None and not ids:
            ids = [int(r["id"]) for r in conn.execute(
                "SELECT id FROM tax_filings WHERE declaration_id=? AND company_id=? ORDER BY id",
                (declaration_id, company_id)).fetchall()]
    if not ids:
        return decl_row, []
    placeholders = ",".join("?" for _ in ids)
    rows = [dict(r) for r in conn.execute(
        f"""SELECT f.id, f.company_id, c.name AS company_name, f.form_code, f.form_title, f.period_key,
                   f.source_file, f.raw_json, f.check_summary_json
            FROM tax_filings f LEFT JOIN companies c ON c.id=f.company_id
            WHERE f.company_id=? AND f.id IN ({placeholders})""",
        [company_id, *ids],
    ).fetchall()]
    vat_types = _period_vat_types(conn)
    for row in rows:
        key = (int(row["company_id"]), row["period_key"])
        row.update(_form_family_info(row["form_code"], row["period_key"], vat_type=vat_types.get(key, "")))
        row["company_name"] = row.get("company_name") or ""
    return decl_row, rows


def merged_form(db_path: str | Path, company_id: int, declaration_id: int | None = None,
                ids: list[int] | None = None) -> dict[str, Any] | None:
    """一张申报表（主表 + 多张附表）合并还原为一个连续页面流。"""
    ids = ids or []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        decl_row, rows = _declaration_rows(conn, company_id, declaration_id, ids)
    if not rows:
        return None
    order_index = {fid: index for index, fid in enumerate(ids)}
    rows.sort(key=lambda r: (r["form_family_order"], r["form_order"], order_index.get(int(r["id"]), 999)))
    seen_pages: set[str] = set()
    groups: list[dict[str, Any]] = []
    total_pages = 0
    for row in rows:
        path = Path(row["source_file"] or "")
        pages: list[dict[str, Any]] = []
        source = "pdf"
        if row["source_file"] and path.is_file():
            try:
                pages = _render_form_pages_cached(path, row["form_code"])
            except Exception:  # noqa: BLE001 - 单张原件损坏时用原文兜底
                pages = []
        if not pages:
            pages = _filing_pages_from_raw(row["raw_json"])
            source = "raw"
        fresh: list[dict[str, Any]] = []
        for page in pages:
            sig = _page_content_signature(page)
            if sig in seen_pages:
                continue
            seen_pages.add(sig)
            fresh.append(page)
        total_pages += len(fresh)
        groups.append({
            "id": int(row["id"]),
            "company_name": row.get("company_name") or "",
            "form_code": row["form_code"],
            "form_title": row["form_title"],
            "form_name": _catalog_form_name(row["form_family"], row["form_code"], row["form_title"]),
            "period_key": row["period_key"],
            "form_family": row["form_family"],
            "form_family_label": row["form_family_label"],
            "form_order": row["form_order"],
            "pages": fresh,
            "source": source,
        })
    first = rows[0]
    return {
        "declaration_id": declaration_id,
        "company_id": company_id,
        "company_name": first.get("company_name") or "",
        "period_key": first["period_key"],
        "form_family": decl_row["form_family"] if decl_row is not None else first["form_family"],
        "form_family_label": decl_row["family_label"] if decl_row is not None else first["form_family_label"],
        "groups": groups,
        "page_count": total_pages,
    }


def merged_file(db_path: str | Path, company_id: int, declaration_id: int | None = None,
                ids: list[int] | None = None) -> tuple[bytes, str] | None:
    """合并原件 PDF：把一张申报表（主表 + 附表）的各表单页按顺序拼成一个 PDF。"""
    ids = ids or []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        decl_row, rows = _declaration_rows(conn, company_id, declaration_id, ids)
    if not rows:
        return None
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise RuntimeError("缺少 PDF 合并组件，请升级或重新安装软件") from exc
    order_index = {fid: index for index, fid in enumerate(ids)}
    rows.sort(key=lambda r: (r["form_family_order"], r["form_order"], order_index.get(int(r["id"]), 999)))
    writer = PdfWriter()
    readers: dict[str, Any] = {}
    seen_pages: set[tuple[str, int]] = set()
    added = 0
    for row in rows:
        raw_path = _clean_text(row.get("source_file"))
        if not raw_path:
            continue
        path = Path(raw_path)
        if not path.is_file():
            continue
        try:
            indices = _form_indices_cached(path, row["form_code"] or "unknown")
        except Exception:  # noqa: BLE001
            continue
        resolved = str(path.resolve())
        if resolved not in readers:
            try:
                readers[resolved] = PdfReader(raw_path)
            except Exception:  # noqa: BLE001
                continue
        reader = readers[resolved]
        for index in indices:
            if not (0 <= index < len(reader.pages)):
                continue
            page_key = (resolved, index)
            if page_key in seen_pages:
                continue
            seen_pages.add(page_key)
            writer.add_page(reader.pages[index])
            added += 1
    if not added:
        return None
    buf = io.BytesIO()
    writer.write(buf)
    label = decl_row["family_label"] if decl_row is not None else rows[0]["form_family_label"]
    period = decl_row["period_key"] if decl_row is not None else rows[0]["period_key"]
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", f"{label}_{period}")[:80] or "申报表"
    return buf.getvalue(), f"{safe}.pdf"


# ---------------------------------------------------------------------------
# 驾驶舱「纳税申报」看板（v1.2.8）
# 口径与归档数据同源：全部从 tax_filing_metrics 取数，缺行即缺项，不做估算。
# ---------------------------------------------------------------------------

_VAT_SALES = {
    "vat_general_main": (("1", "general_current"),),
    "vat_small_main": (("1", "goods_current"), ("1", "service_current")),
}
_VAT_TAX_TOTAL = {
    "vat_general_main": (("24", "general_current"),),
    "vat_small_main": (("20", "goods_current"), ("20", "service_current")),
}
_SURTAX_MAIN = {
    "vat_general_main": (("39", "general_current"), ("40", "general_current"), ("41", "general_current")),
    "vat_small_main": (("23", "goods_current"), ("24", "goods_current"), ("25", "goods_current")),
}
_FS_CODES = {
    "fs_bs_general", "fs_is_general", "fs_cf_general", "fs_eq_general",
    "fs_bs_small", "fs_is_small", "fs_cf_small",
}


def _sum_keys(vals: dict[tuple[str, str], float | None], keys) -> float | None:
    total = 0.0
    found = False
    for key in keys:
        v = vals.get(key)
        if v is not None:
            total += float(v)
            found = True
    return round(total, 2) if found else None


def _label_value(vals: dict, labels: dict[str, str], want: str) -> float | None:
    """按标签取数（企业所得税表样行号跨版本会变）。"""
    for key, label in labels.items():
        if want in _norm_label(label) and vals.get(key) is not None:
            return round(float(vals[key]), 2)
    return None


def dashboard(db_path: str | Path, company_id: int, limit: int = 12) -> dict[str, Any]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        filings = conn.execute(
            """SELECT id,form_code,form_title,period_key,period_start,filed_at,check_summary_json
               FROM tax_filings WHERE company_id=?
               ORDER BY period_key DESC, id DESC""", (company_id,)).fetchall()
        vals_by_filing: dict[int, dict[tuple[str, str], float | None]] = {}
        labels_by_filing: dict[int, dict[str, str]] = {}
        for r in conn.execute(
            """SELECT m.filing_id,m.row_key,m.col_key,m.value_numeric,m.label
               FROM tax_filing_metrics m JOIN tax_filings f ON f.id=m.filing_id
               WHERE f.company_id=?""", (company_id,)):
            vals_by_filing.setdefault(r["filing_id"], {})[(r["row_key"], r["col_key"])] = r["value_numeric"]
            labels_by_filing.setdefault(r["filing_id"], {})[(r["row_key"], r["col_key"])] = r["label"] or ""

        by_period: dict[str, dict[str, Any]] = {}
        surtax_done: set[str] = set()
        for f in filings:
            period = f["period_key"]
            code = f["form_code"]
            if code in _FS_CODES:
                continue  # 财务报表（无应补退）不进纳税申报看板，避免把「最近属期」顶成空值
            agg = by_period.setdefault(period, {
                "period": period, "period_start": f["period_start"] or "",
                "vat_due": None, "surtax_due": None, "cit_due": None,
                "sales": None, "output": None, "input": None, "credit": None,
                "revenue": None, "profit": None,
                "passed": 0, "warn": 0, "fail": 0, "forms": 0,
            })
            agg["forms"] += 1
            vals = vals_by_filing.get(int(f["id"]), {})
            labels = labels_by_filing.get(int(f["id"]), {})
            summary = json.loads(f["check_summary_json"] or "{}")
            for key in ("passed", "warn", "fail"):
                agg[key] += int(summary.get(key) or 0)
            due = due_amount(conn, int(f["id"]), code)

            if code in _VAT_SALES:
                agg["vat_due"] = round((agg["vat_due"] or 0) + (due or 0), 2)
                agg["sales"] = round((agg["sales"] or 0) + (_sum_keys(vals, _VAT_SALES[code]) or 0), 2)
                if code == "vat_general_main":
                    agg["output"] = round((agg["output"] or 0) + (_sum_keys(vals, (("11", "general_current"),)) or 0), 2)
                    agg["input"] = round((agg["input"] or 0) + (_sum_keys(vals, (("12", "general_current"),)) or 0), 2)
                    credit = _sum_keys(vals, (("20", "general_current"),))
                    if credit is not None:
                        agg["credit"] = credit
                else:
                    agg["output"] = round((agg["output"] or 0) + (_sum_keys(vals, _VAT_TAX_TOTAL[code]) or 0), 2)
            elif code in {"cit_annual_main", "cit_prepay_main"}:
                agg["cit_due"] = due
                agg["revenue"] = _label_value(vals, labels, "营业收入")
                agg["profit"] = _label_value(vals, labels, "利润总额")
            elif code in {"vat_general_appendix5", "vat_small_appendix2"} and period not in surtax_done:
                if code == "vat_general_appendix5":
                    total = _sum_keys(vals, (("合计", "c13"),))
                else:
                    total = _sum_keys(vals, (("合计", "c9"),))
                if total is not None:
                    agg["surtax_due"] = total
                    surtax_done.add(period)
            elif code in _SURTAX_MAIN and period not in surtax_done:
                total = _sum_keys(vals, _SURTAX_MAIN[code])
                if total is not None:
                    agg["surtax_due"] = total
                    surtax_done.add(period)

        for agg in by_period.values():
            agg["due_total"] = round(sum(v for v in (agg["vat_due"], agg["surtax_due"], agg["cit_due"])
                                         if v is not None), 2)

    series = sorted(by_period.values(), key=lambda a: (a["period_start"] or a["period"], a["period"]))
    latest = series[-1] if series else {}
    year = (latest.get("period_start") or latest.get("period") or "")[:4]
    ytd = {"year": year, "vat": None, "surtax": None, "cit": None, "total": None}
    for agg in series:
        if (agg["period_start"] or agg["period"])[:4] != year:
            continue
        for key in ("vat", "surtax"):
            src = agg["vat_due"] if key == "vat" else agg["surtax_due"]
            if src is not None:
                ytd[key] = round((ytd[key] or 0) + src, 2)
        if agg["cit_due"] is not None:
            ytd["cit"] = agg["cit_due"]  # 所得税按累计口径，取该年最新一期
    ytd["total"] = round(sum(v for v in (ytd["vat"], ytd["surtax"], ytd["cit"]) if v is not None), 2)

    # 明细只列主表：附表（附一至附五、减免明细）在申报表抽屉里看，混在驾驶舱会淹没主表
    recent = []
    mains = {"vat_general_main", "vat_small_main", "cit_prepay_main", "cit_annual_main"}
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for f in filings:
            if f["form_code"] not in mains:
                continue
            item = dict(f)
            item["check_summary"] = json.loads(item.pop("check_summary_json") or "{}")
            item["due_amount"] = due_amount(conn, int(item["id"]), item["form_code"])
            item.update(tax_kind_of(item["form_code"]))
            recent.append(item)
            if len(recent) >= max(1, limit):
                break

    return {
        "count": len(filings), "period_count": len(series), "latest": latest,
        "ytd": ytd, "series": series,
        "recent": recent,
        "alerts": sum(int(a["fail"] or 0) for a in series),
    }