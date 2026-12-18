"""税务申报表：PDF 解析入库、列表、详情与应补（退）税额。

自「小河狸发票助手」的申报表模块移植（v1.2.4）。与原版的差异：
- 只保留 tax_filings / tax_filing_metrics 两张表，不带 annotations 待办体系；
- 公司表字段是 tax_no（不是 tax_id），税务主体不匹配时直接拒绝入库；
- 归档目录为 APP_HOME/data/tax_filing/<税号|company_id>/<年>/。

解析与勾稽全部复用 backend/tax_filing_importer.py（纯函数）。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from . import tax_filing_importer as engine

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
    UNIQUE(company_id, form_code, period_key)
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
CREATE INDEX IF NOT EXISTS idx_tax_filings_company_period ON tax_filings(company_id, period_key);
CREATE INDEX IF NOT EXISTS idx_tax_filing_metrics_filing ON tax_filing_metrics(filing_id);
"""

TAX_KIND_META: dict[str, tuple[str, str, str]] = {
    "vat_general_main": ("vat", "增值税", "一般纳税人"),
    "vat_small_main": ("vat", "增值税", "小规模纳税人"),
    "vat_trial_main": ("vat", "增值税", "一般纳税人·试行版"),
    "vat_trial_info": ("vat", "增值税", "试行版业务信息表"),
    "vat_trial_cover": ("vat", "增值税", "试行版封面"),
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
    "unknown": ("other", "其他", "未识别"),
}

# 主表之外的附表：不参与经营口径汇总，只在详情里原文展示
FORM_ORDER = {
    "vat_general_main": 0, "vat_small_main": 0, "vat_trial_main": 0,
    "cit_prepay_main": 0, "cit_annual_main": 0,
    "disability_fund_main": 0, "property_behaviour_tax_main": 0,
    "vat_general_appendix5": 1, "vat_small_appendix2": 1,
    "vat_general_appendix1": 2, "vat_general_appendix2": 2,
    "vat_trial_info": 2,
    "vat_general_appendix3": 3, "vat_general_appendix4": 3, "vat_reduction_detail": 3,
    "cit_schedule": 4, "vat_trial_cover": 4, "unknown": 9,
}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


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


def parse_and_store(db_path: str | Path, pdf_path: str | Path, company_id: int,
                    original_name: str = "", home: str | Path | None = None,
                    overwrite: bool = True) -> dict[str, Any]:
    """解析一份申报表 PDF 并按 (公司, 表单, 属期) 幂等入库。

    返回 {period_key, forms, due_total, check_summary, archived}。
    主体税号与当前公司不一致时抛 ValueError（防止把别家的申报表记到本公司）。
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise ValueError("申报表文件不存在")
    result = engine.parse_tax_filing_pdf(pdf_path)
    period_key = result.get("period_key") or ""
    if not period_key:
        raise ValueError("未能识别税款所属期（PDF 内与文件名均未找到），请确认文件是否为申报表导出件")

    db_path = Path(db_path)
    home = Path(home) if home else db_path.parent
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        own_tax = _company_tax_no(conn, company_id)
    pdf_tax = (result.get("tax_no") or "").strip()
    if pdf_tax and own_tax and _norm_tax_no(pdf_tax) != _norm_tax_no(own_tax):
        raise ValueError(f"申报表内税号 {pdf_tax} 与当前公司税号 {own_tax} 不一致，请切换公司后再导入")

    bundles = _bundle_pages(result)
    if not bundles:
        raise ValueError("PDF 内未解析出任何页面内容")

    primary = next((code for code in sorted(bundles, key=lambda c: FORM_ORDER.get(c, 5))
                    if code != engine.UNKNOWN_FORM), engine.UNKNOWN_FORM)
    year = (result.get("period_start") or period_key)[:4]
    scope = own_tax or pdf_tax or f"company_{company_id}"
    archive_dir = home / "data" / "tax_filing" / scope / year
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / f"{primary}_{period_key}_{datetime.now():%Y%m%d%H%M%S}.pdf"
    archived = ""
    try:
        if pdf_path.parent.resolve() != archive_dir.resolve():
            shutil.move(str(pdf_path), str(target))
            archived = str(target)
        else:
            archived = str(pdf_path)
            target = pdf_path
    except OSError:
        archived = str(pdf_path)
        target = pdf_path

    now = datetime.now().isoformat(timespec="seconds")
    saved: list[dict[str, Any]] = []
    conflict = False
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for code, bundle in bundles.items():
            own = [f for f in (result.get("findings") or []) if f.get("form") == code]
            summary = {
                "passed": sum(1 for f in own if f["severity"] == "pass"),
                "warn": sum(1 for f in own if f["severity"] in {"warn", "info"}),
                "fail": sum(1 for f in own if f["severity"] == "alert"),
            }
            existing = conn.execute(
                "SELECT id FROM tax_filings WHERE company_id=? AND form_code=? AND period_key=?",
                (company_id, code, period_key)).fetchone()
            if existing and not overwrite:
                conflict = True
                continue
            if existing:
                filing_id = int(existing["id"])
                conn.execute(
                    """UPDATE tax_filings SET form_title=?,period_start=?,period_end=?,tax_no=?,
                       raw_json=?,source_file=?,filed_at=?,check_summary_json=?,created_at=? WHERE id=?""",
                    (bundle["form_title"], result.get("period_start", ""), result.get("period_end", ""),
                     pdf_tax, json.dumps(bundle["pages"], ensure_ascii=False),
                     original_name or pdf_path.name, result.get("filed_at", ""),
                     json.dumps(summary, ensure_ascii=False), now, filing_id))
                conn.execute("DELETE FROM tax_filing_metrics WHERE filing_id=?", (filing_id,))
            else:
                cur = conn.execute(
                    """INSERT INTO tax_filings (company_id,form_code,form_title,period_key,period_start,
                       period_end,tax_no,raw_json,source_file,filed_at,check_summary_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (company_id, code, bundle["form_title"], period_key,
                     result.get("period_start", ""), result.get("period_end", ""), pdf_tax,
                     json.dumps(bundle["pages"], ensure_ascii=False),
                     original_name or pdf_path.name, result.get("filed_at", ""),
                     json.dumps(summary, ensure_ascii=False), now))
                filing_id = int(cur.lastrowid)
            for m in bundle["metrics"]:
                conn.execute(
                    """INSERT INTO tax_filing_metrics (filing_id,row_key,label,col_key,value_numeric,raw_text)
                       VALUES (?,?,?,?,?,?)""",
                    (filing_id, m["row_key"], m.get("label", ""), m["col_key"],
                     m.get("value_numeric"), m.get("raw_text", "")))
            saved.append({"id": filing_id, "form_code": code, "form_title": bundle["form_title"],
                          "check_summary": summary,
                          "due_amount": due_amount(conn, filing_id, code)})
        conn.commit()

    due_total = sum(x["due_amount"] for x in saved if x.get("due_amount") is not None) if saved else None
    return {
        "period_key": period_key,
        "period_start": result.get("period_start", ""),
        "period_end": result.get("period_end", ""),
        "forms": saved,
        "due_total": due_total,
        "check_summary": result.get("check_summary") or {},
        "archived": archived,
        "conflict": conflict,
    }


def list_filings(db_path: str | Path, company_id: int, limit: int = 100) -> list[dict[str, Any]]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT id,company_id,form_code,form_title,period_key,period_start,period_end,
                      tax_no,source_file,filed_at,check_summary_json,created_at
               FROM tax_filings WHERE company_id=?
               ORDER BY period_key DESC, id DESC LIMIT ?""",
            (company_id, max(1, min(int(limit), 500)))).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["check_summary"] = json.loads(item.pop("check_summary_json") or "{}")
            item["due_amount"] = due_amount(conn, int(item["id"]), item["form_code"])
            item.update(tax_kind_of(item["form_code"]))
            item["kind_rank"] = FORM_ORDER.get(item["form_code"], 5)
            out.append(item)
    # 同属期按「主表 → 附加税费 → 附表 → 未识别」排列，便于直接阅读
    out.sort(key=lambda x: (x["period_key"], -x["kind_rank"]), reverse=True)
    return out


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
        item["check_summary"] = json.loads(item.pop("check_summary_json") or "{}")
        item["due_amount"] = due_amount(conn, filing_id, item["form_code"])
        item.update(tax_kind_of(item["form_code"]))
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
        conn.commit()
    return True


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
