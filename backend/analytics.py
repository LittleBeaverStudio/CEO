"""驾驶舱扩展分析（v1.2.9）

把「小河狸发票助手 / 资金助手 / 合同助手」分析看板里的核心图表，
基于首席执行官自身的数据表重算，供驾驶舱分页渲染。

只读模块：不写数据库，不依赖外部网络。
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from . import engine

TREND_MONTHS = 18
TOP_N = 12


def _j(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (ValueError, TypeError):
        return 0.0


def _r2(v: float) -> float:
    return round(v, 2)


def _short(name: Any, n: int = 14) -> str:
    s = str(name or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _month(day: Any) -> str:
    return str(day or "")[:7]


# ---------------------------------------------------------------------------
# 发票分析（发票助手「分析看板」八图的数据源）
# ---------------------------------------------------------------------------
def invoice_analytics(db_path: str, company_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, kind, inv_date, counterparty, amount, tax, detail_json "
            "FROM invoice_rows WHERE company_id=?", (company_id,)).fetchall()]
        items = [dict(r) for r in conn.execute(
            "SELECT invoice_id, payload FROM invoice_items WHERE company_id=?", (company_id,)).fetchall()]
        cat_rows = [dict(r) for r in conn.execute(
            "SELECT category_key, name FROM fund_categories WHERE company_id=?", (company_id,)).fetchall()]
    finally:
        conn.close()

    kind_by_id: dict[int, str] = {}
    monthly: dict[str, dict[str, float]] = defaultdict(
        lambda: {"issue_amt": 0.0, "issue_tax": 0.0, "receive_amt": 0.0, "receive_tax": 0.0,
                 "issue_n": 0, "receive_n": 0})
    by_party: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"amt": 0.0, "n": 0})
    by_type: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"amt": 0.0, "n": 0})

    for r in rows:
        d = _j(r.get("detail_json"))
        if "作废" in str(d.get("status") or "") or "作废" in str(r.get("summary") or ""):
            continue
        kind = "issue" if r.get("kind") == "issue" else "receive"
        kind_by_id[int(r["id"])] = kind
        total = _num(r.get("amount"))
        tax = _num(r.get("tax"))
        mk = _month(r.get("inv_date"))
        if mk:
            slot = "issue" if kind == "issue" else "receive"
            monthly[mk][slot + "_amt"] += total
            monthly[mk][slot + "_tax"] += tax
            monthly[mk][slot + "_n"] += 1
        party = str(r.get("counterparty") or d.get("buyer_name") or d.get("seller_name") or "未填").strip()
        p = by_party[(kind, party)]
        p["amt"] += total
        p["n"] += 1
        itype = str(d.get("invoice_type") or "未分类").strip()
        t = by_type[(kind, itype)]
        t["amt"] += total
        t["n"] += 1

    months = sorted(monthly)[-TREND_MONTHS:]
    by_rate: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"amt": 0.0, "n": 0})
    by_item: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"amt": 0.0, "n": 0})
    item_count = 0
    for it in items:
        kind = kind_by_id.get(int(it.get("invoice_id") or 0))
        if not kind:
            continue
        p = _j(it.get("payload"))
        total = _num(p.get("total_amount") or p.get("amount"))
        rate = str(p.get("tax_rate") or "未填").strip()
        name = str(p.get("item_name") or "未填").strip()
        rr = by_rate[(kind, rate)]
        rr["amt"] += total
        rr["n"] += 1
        ip = by_item[(kind, name)]
        ip["amt"] += total
        ip["n"] += 1
        item_count += 1

    def top(kind: str) -> list[dict[str, Any]]:
        candidates = [(name, v) for (k, name), v in by_party.items() if k == kind and name]
        candidates.sort(key=lambda x: x[1]["amt"], reverse=True)
        return [{"name": _short(name), "full_name": name, "amount": _r2(v["amt"]), "count": int(v["n"])}
                for name, v in candidates[:TOP_N]]

    def products(kind: str) -> list[dict[str, Any]]:
        candidates = [(name, v) for (k, name), v in by_item.items() if k == kind and name]
        candidates.sort(key=lambda x: x[1]["amt"], reverse=True)
        return [{"name": _short(name, 18), "full_name": name, "amount": _r2(v["amt"]), "count": int(v["n"])}
                for name, v in candidates[:TOP_N]]

    issue_total = sum(monthly[m]["issue_amt"] for m in months)
    receive_total = sum(monthly[m]["receive_amt"] for m in months)
    issue_tax = sum(monthly[m]["issue_tax"] for m in months)
    receive_tax = sum(monthly[m]["receive_tax"] for m in months)

    return {
        "has_data": bool(rows),
        "has_items": bool(item_count),
        "summary": {
            "issue_amount": _r2(issue_total), "receive_amount": _r2(receive_total),
            "issue_tax": _r2(issue_tax), "receive_tax": _r2(receive_tax),
            "invoice_count": len(rows), "item_count": item_count,
        },
        "monthly": [
            {"month": m, "issue_amount": _r2(monthly[m]["issue_amt"]),
             "issue_tax": _r2(monthly[m]["issue_tax"]), "issue_count": int(monthly[m]["issue_n"]),
             "receive_amount": _r2(monthly[m]["receive_amt"]),
             "receive_tax": _r2(monthly[m]["receive_tax"]), "receive_count": int(monthly[m]["receive_n"])}
            for m in months
        ],
        "top_customers": top("issue"),
        "top_suppliers": top("receive"),
        "type_structure": [
            {"name": itype, "direction": kind,
             "amount": _r2(v["amt"]), "count": int(v["n"])}
            for (kind, itype), v in sorted(by_type.items(), key=lambda kv: kv[1]["amt"], reverse=True)[:16]
        ],
        "tax_rate_structure": [
            {"name": rate, "direction": kind, "amount": _r2(v["amt"]), "count": int(v["n"])}
            for (kind, rate), v in sorted(by_rate.items(), key=lambda kv: kv[1]["amt"], reverse=True)[:12]
        ],
        "sales_products": products("issue"),
        "purchase_products": products("receive"),
        "fund_categories": {r["category_key"]: r["name"] for r in cat_rows},
    }


# ---------------------------------------------------------------------------
# 资金分析（资金助手「资金分析」页图表的数据源）
# ---------------------------------------------------------------------------
def cash_analytics(db_path: str, company_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, account_no, account_name, bank_name, txn_date, direction, amount, "
            "balance_after, counterparty, summary, category_key "
            "FROM bank_txns WHERE company_id=?", (company_id,)).fetchall()]
        cat_rows = [dict(r) for r in conn.execute(
            "SELECT category_key, name FROM fund_categories WHERE company_id=?", (company_id,)).fetchall()]
        links = [dict(r) for r in conn.execute(
            "SELECT relation, COUNT(*) n, COALESCE(SUM(amount),0) amount "
            "FROM business_links WHERE company_id=? GROUP BY relation", (company_id,)).fetchall()]
    finally:
        conn.close()

    cat_names = {r["category_key"]: r["name"] for r in cat_rows}
    by_cat: dict[str, dict[str, float]] = defaultdict(lambda: {"in": 0.0, "out": 0.0, "n": 0})
    by_party: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"amt": 0.0, "n": 0})
    by_month: dict[str, dict[str, float]] = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    by_acct: dict[str, dict[str, Any]] = {}

    for r in rows:
        d = "in" if r.get("direction") == "in" else "out"
        amt = _num(r.get("amount"))
        cat_key = str(r.get("category_key") or "").strip()
        cat = cat_names.get(cat_key) or (engine.classify_spend(
            str(r.get("counterparty") or ""), str(r.get("summary") or ""))
            if d == "out" else "收入")
        slot = by_cat[cat]
        slot[d] += amt
        slot["n"] += 1
        party = str(r.get("counterparty") or "（未记对方）").strip()
        p = by_party[(d, party)]
        p["amt"] += amt
        p["n"] += 1
        mk = _month(r.get("txn_date"))
        if mk:
            by_month[mk][d] += amt
        key = str(r.get("account_no") or r.get("account_name") or "").strip()
        if key:
            acc = by_acct.setdefault(key, {"key": key, "name": r.get("account_name") or key,
                                           "bank": r.get("bank_name") or "", "balance": 0.0,
                                           "last_date": "", "count": 0, "in": 0.0, "out": 0.0})
            acc["count"] += 1
            acc[d] += amt
            if str(r.get("txn_date") or "") >= acc["last_date"] and r.get("balance_after") is not None:
                acc["balance"] = _num(r.get("balance_after"))
                acc["last_date"] = str(r.get("txn_date") or "")

    months = sorted(by_month)[-TREND_MONTHS:]

    def top(d: str) -> list[dict[str, Any]]:
        candidates = [(n, v) for (dd, n), v in by_party.items() if dd == d]
        candidates.sort(key=lambda x: x[1]["amt"], reverse=True)
        return [{"name": _short(n), "full_name": n, "amount": _r2(v["amt"]), "count": int(v["n"])}
                for n, v in candidates[:TOP_N]]

    cat_rows_out = []
    for name, v in by_cat.items():
        cat_rows_out.append({"name": name, "in": _r2(v["in"]), "out": _r2(v["out"]),
                             "count": int(v["n"])})
    cat_rows_out.sort(key=lambda x: x["out"] + x["in"], reverse=True)

    accounts = sorted(by_acct.values(), key=lambda x: x["balance"], reverse=True)
    for acc in accounts:
        acc["balance"] = _r2(acc["balance"])
        acc["in"] = _r2(acc["in"])
        acc["out"] = _r2(acc["out"])

    return {
        "has_data": bool(rows),
        "summary": {"count": len(rows),
                    "income": _r2(sum(v["in"] for v in by_month.values())),
                    "expense": _r2(sum(v["out"] for v in by_month.values()))},
        "monthly": [{"month": m, "in": _r2(by_month[m]["in"]), "out": _r2(by_month[m]["out"]),
                     "net": _r2(by_month[m]["in"] - by_month[m]["out"])} for m in months],
        "categories": cat_rows_out[:14],
        "income_top": top("in"),
        "expense_top": top("out"),
        "accounts": accounts[:12],
        "links": [{"relation": r["relation"], "count": int(r["n"]), "amount": _r2(r["amount"])}
                  for r in links],
    }


# ---------------------------------------------------------------------------
# 合同分析（合同助手「分析看板」六图的数据源）
# ---------------------------------------------------------------------------
STATUS_TEXT = {
    "active": "履行中", "done": "已完成", "expired": "已过期",
    "terminated": "已终止", "draft": "草稿", "pending": "待生效",
    "sell": "销售", "buy": "采购",
}
DIRECTION_TEXT = {"sell": "销售", "buy": "采购", "销售": "销售", "采购": "采购"}


def contract_analytics(db_path: str, company_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, name, direction, counterparty, total_amount, base_amount, "
            "sign_date, status, category_key, product, non_invoice_amount "
            "FROM contracts WHERE company_id=?", (company_id,)).fetchall()]
        cat_rows = [dict(r) for r in conn.execute(
            "SELECT category_key, name FROM contract_categories WHERE company_id=?", (company_id,)).fetchall()]
        inv_rows = [dict(r) for r in conn.execute(
            "SELECT counterparty, amount, inv_date, kind FROM invoice_rows "
            "WHERE company_id=?", (company_id,)).fetchall()]
        links = [dict(r) for r in conn.execute(
            "SELECT relation, COUNT(*) n, COALESCE(SUM(amount),0) amount "
            "FROM business_links WHERE company_id=? GROUP BY relation", (company_id,)).fetchall()]
    finally:
        conn.close()

    cat_names = {r["category_key"]: r["name"] for r in cat_rows}
    monthly: dict[str, dict[str, float]] = defaultdict(lambda: {"sale": 0.0, "buy": 0.0, "n": 0})
    by_status: dict[str, dict[str, float]] = defaultdict(lambda: {"total": 0.0, "n": 0})
    by_cat: dict[str, dict[str, float]] = defaultdict(
        lambda: {"sale": 0.0, "buy": 0.0, "n": 0, "invoiced": 0.0, "received": 0.0})
    by_party: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"total": 0.0, "n": 0})
    invoice_by_party: dict[str, float] = defaultdict(float)

    for r in inv_rows:
        if r.get("kind") == "issue":
            invoice_by_party[str(r.get("counterparty") or "")] += _num(r.get("amount"))

    sale_total = buy_total = 0.0
    for r in rows:
        amount = _num(r.get("base_amount") if r.get("base_amount") is not None else r.get("total_amount"))
        direction = str(r.get("direction") or "sell")
        kind = "sale" if direction in ("sell", "销售") else "buy"
        if kind == "sale":
            sale_total += amount
        else:
            buy_total += amount
        mk = _month(r.get("sign_date"))
        if mk:
            monthly[mk][kind] += amount
            monthly[mk]["n"] += 1
        st = str(r.get("status") or "active")
        by_status[st]["total"] += amount
        by_status[st]["n"] += 1
        cname = cat_names.get(str(r.get("category_key") or "")) or str(r.get("product") or "").strip() or "未分类"
        by_cat[cname][kind] += amount
        by_cat[cname]["n"] += 1
        by_cat[cname]["invoiced"] += invoice_by_party.get(str(r.get("counterparty") or ""), 0.0)
        party = str(r.get("counterparty") or "未填").strip()
        by_party[(kind, party)]["total"] += amount
        by_party[(kind, party)]["n"] += 1

    months = sorted(monthly)[-TREND_MONTHS:]
    status_rows = [{"status": k, "name": STATUS_TEXT.get(k, k), "total": _r2(v["total"]),
                    "count": int(v["n"])} for k, v in by_status.items()]
    status_rows.sort(key=lambda x: x["total"], reverse=True)
    cat_out = [{"name": k, "sale_total": _r2(v["sale"]), "buy_total": _r2(v["buy"]),
                "count": int(v["n"]), "ar_exposure": _r2(max(0.0, v["sale"] - v["invoiced"]))}
               for k, v in by_cat.items()]
    cat_out.sort(key=lambda x: x["sale_total"] + x["buy_total"], reverse=True)
    party_out = [{"name": _short(n, 18), "full_name": n, "direction": DIRECTION_TEXT.get(k, k),
                  "amount": _r2(v["total"]), "count": int(v["n"])}
                 for (k, n), v in by_party.items()]
    party_out.sort(key=lambda x: x["amount"], reverse=True)

    # 开票覆盖度：销售合同口径 = 按对方名匹配到的开具发票额 / 销售合同额
    cover = round(invoice_by_party_total(invoice_by_party) / sale_total * 100, 1) if sale_total else None

    # 应收敞口 × 合作空窗（按对方分组，只留有销售合同的）
    today = date.today()
    exposure: dict[str, dict[str, Any]] = {}
    for r in rows:
        if str(r.get("direction")) not in ("sell", "销售"):
            continue
        name = str(r.get("counterparty") or "未填")
        e = exposure.setdefault(name, {"sale": 0.0, "invoiced": 0.0, "last_date": ""})
        e["sale"] += _num(r.get("base_amount") if r.get("base_amount") is not None else r.get("total_amount"))
        e["invoiced"] += invoice_by_party.get(name, 0.0)
        sd = str(r.get("sign_date") or "")
        if sd > e["last_date"]:
            e["last_date"] = sd
    buckets: dict[str, dict[str, float]] = defaultdict(lambda: {"ar": 0.0, "n": 0})
    for name, e in exposure.items():
        ar = max(0.0, e["sale"] - e["invoiced"])
        if ar <= 0:
            continue
        try:
            days = (today - datetime.strptime(e["last_date"], "%Y-%m-%d").date()).days
        except ValueError:
            days = 0
        label = ("近半年有合作" if days <= 183 else "半年至一年" if days <= 365
                 else "一至两年" if days <= 730 else "两年以上未合作")
        buckets[label]["ar"] += ar
        buckets[label]["n"] += 1

    return {
        "has_data": bool(rows),
        "summary": {"count": len(rows), "sale_total": _r2(sale_total), "buy_total": _r2(buy_total),
                    "coverage": cover},
        "monthly": [{"month": m, "sale_total": _r2(monthly[m]["sale"]),
                     "buy_total": _r2(monthly[m]["buy"]), "count": int(monthly[m]["n"])}
                    for m in months],
        "by_status": status_rows,
        "by_category": cat_out[:14],
        "top_parties": party_out[:TOP_N],
        "silence": [{"label": k, "ar_exposure": _r2(v["ar"]), "count": int(v["n"])}
                    for k, v in sorted(buckets.items(), key=lambda kv: kv[1]["ar"], reverse=True)],
        "links": [{"relation": r["relation"], "count": int(r["n"]), "amount": _r2(r["amount"])}
                  for r in links],
    }


def invoice_by_party_total(mapping: dict[str, float]) -> float:
    return sum(mapping.values())
