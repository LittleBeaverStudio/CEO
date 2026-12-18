"""双源导入解析（技术说明 §3，2026-10-16 修订：长期累积存储）：银行流水 xlsx + 发票明细。

设计要点：
- 银行流水：复用移植的 bank_parsers（工/中/民生/招行 + 通用表头指纹），
  多账户合并，去重键 日期+金额+对方+摘要（有流水号优先流水号）。
- 发票明细：来源任选（发票平台导出 / Excel / 小河狸发票助手导出）。
  开具=应收销售，取得=应付成本；可选项目字段。
- 落库（按用户要求修订）：银行流水/发票明细是**连续业务数据，长期累积存储**，
  像"日记账 + 台账"一样可查可审；重复导入自动去重：
  * 银行（照资金助手 bank_api.py）：批内去重 → 库内 unique_key 查重跳过 →
    无流水号记录做"疑似重复"标记（同日同向同金额但对方/摘要不同）→ 记导入批次。
  * 发票（照发票助手 api_server.py upsert）：unique_key 已存在 → 更新字段（updated），
    否则插入（inserted）→ 记导入批次。
- 每次导入落一条 import_batches 批次记录，台账页可查导入历史。
"""
from __future__ import annotations

import json
import re
import sqlite3
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from backend import bank_parsers as bp

# ---------------------------------------------------------------------------
# 发票明细表头规则
# v1.0.3（参考小河狸发票助手识别模式）：支持 购买方/销售方 双列布局——
# 谁是本公司由 公司全称/税号 判定，对方取另一侧；方向自动推导（自己是销方=开具，是购方=取得）。
# ---------------------------------------------------------------------------
INVOICE_HEADER_RULES: list[tuple[str, list[str]]] = [
    ("inv_date", ["开票日期", "开票日", "发票日期", "填开日期", "日期"]),
    ("direction", ["进销方向", "方向", "类型", "类别", "开票类型"]),
    ("buyer_name", ["购买方名称", "购方名称", "购买方", "购方单位", "购方"]),
    ("buyer_tax", ["购买方税号", "购方税号", "购买方纳税人识别号", "购买方识别号"]),
    ("seller_name", ["销售方名称", "销方名称", "销售方", "销方单位", "销方", "开票方名称"]),
    ("seller_tax", ["销售方税号", "销方税号", "销售方纳税人识别号", "销售方识别号"]),
    ("counterparty", [
        "对方单位", "对方名称", "往来单位", "客户名称", "客户",
        "供应商名称", "供应商", "单位名称",
    ]),
    ("amount", ["价税合计", "含税金额", "金额(含税)", "金额（含税）", "合计金额", "金额"]),
    ("tax", ["税额", "税金"]),
    ("project", ["项目名称", "项目", "项目编号", "工程项目"]),
    ("inv_no", ["发票号码", "发票号", "数电票号码"]),
    ("invoice_type", ["发票票种", "票种", "发票种类", "发票类型"]),
    ("invoice_status", ["发票状态"]),
]

# direction 字段取值 -> kind（开具=应收销售 / 取得=应付成本）
ISSUE_WORDS = {"开具", "销项", "销售", "开票", "正数", "销项发票", "开出"}
RECEIVE_WORDS = {"取得", "进项", "采购", "收票", "进项发票", "取得发票"}

INVOICE_MIN_CATEGORIES = 3  # 日期+对方+金额 三类即认定表头


def map_invoice_header(header: list[str]) -> dict[str, int]:
    """发票表头映射：与银行同思路，相等 > 开头 > 包含。"""
    mapping: dict[str, int] = {}
    used: set[int] = set()
    normalized = [bp.normalize_header_label(bp.cell_to_text(cell)) for cell in header]
    for field, candidates in INVOICE_HEADER_RULES:
        for mode in ("eq", "startswith", "contains"):
            for cand in candidates:
                cand_norm = bp.normalize_header_label(cand)
                for idx, head in enumerate(normalized):
                    if idx in used or not head:
                        continue
                    hit = head == cand_norm if mode == "eq" else (
                        head.startswith(cand_norm) if mode == "startswith" else cand_norm in head
                    )
                    if hit:
                        mapping[field] = idx
                        used.add(idx)
                        break
                if field in mapping:
                    break
            if field in mapping:
                break
    return mapping


def invoice_category_hits(col_map: dict[str, int]) -> int:
    return len(set(col_map) - {"inv_no"})


def find_invoice_header(rows: list[list[Any]], scan_limit: int = 20) -> tuple[int, dict[str, int]] | None:
    best: tuple[int, dict[str, int]] | None = None
    best_hits = 0
    for idx in range(min(len(rows), scan_limit)):
        col_map = map_invoice_header(rows[idx])
        hits = invoice_category_hits(col_map)
        if hits >= INVOICE_MIN_CATEGORIES and hits > best_hits:
            best = (idx, col_map)
            best_hits = hits
    return best


def normalize_counterparty(name: str) -> str:
    """对方单位归一化：去空白与括号/全半角差异，便于银行收款轻匹配。"""
    import unicodedata
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = re.sub(r"\s+", "", text)
    text = text.replace("（", "(").replace("）", ")")
    return text


def _clean_tax(t: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(t or "").upper())


def split_tax_ids(value) -> set[str]:
    """一格多税号（换行/顿号/分号/逗号分隔）拆分并归一化，照发票助手口径。"""
    return {clean for part in re.split(r"[\s、，,;；/|]+", str(value or ""))
            if (clean := _clean_tax(part))}


def is_self_party(name: str, tax: str, self_name: str, self_tax: str) -> bool:
    """判定某一方（名称+税号）是否是本公司：税号集合相交优先，其次名称归一化后相等/互含（足够长）。"""
    st, pt = split_tax_ids(self_tax), split_tax_ids(tax)
    if st and pt and st & pt:
        return True
    n1, n2 = normalize_counterparty(name), normalize_counterparty(self_name)
    if not n1 or not n2:
        return False
    if n1 == n2:
        return True
    return (len(n1) >= 4 and n1 in n2) or (len(n2) >= 4 and n2 in n1)


def classify_direction(text: str) -> str | None:
    t = bp.normalize_header_label(text)
    if any(w in t for w in ISSUE_WORDS):
        return "issue"
    if any(w in t for w in RECEIVE_WORDS):
        return "receive"
    return None


def parse_invoice_workbook(path: Path, default_kind: str | None = None,
                           self_name: str = "", self_tax: str = "", *, archived=False) -> dict[str, Any]:
    """解析发票明细文件（v1.0.3 参考发票助手识别模式）。

    - self_name / self_tax：本公司全称与税号（导入前已强制配置），用于识别"谁是本公司"。
    - 双列布局（购买方 + 销售方）：本公司在哪一侧，对方就是另一侧；
      方向自动推导——自己是销售方 = 开具（应收），自己是购买方 = 取得（应付）；
      两侧都不是本公司时按行内方向列，否则按 default_kind，对方按方向取另一侧。
    - 单列布局（只有"对方单位"类列）：对方若匹配本公司 → 跳过该行并警告（防止把自己记成客户/供应商）。

    返回 {file_kind, rows, warnings, source}
    """
    suffix = Path(path).suffix.lower()
    if suffix == ".xls":
        sheets = bp.read_sheets_xls(path)
    elif suffix in {".xlsx", ".xlsm"}:
        sheets = bp.read_sheets_xlsx(path)
    else:
        raise ValueError(f"不支持的文件类型：{suffix}（仅支持 .xls / .xlsx）")

    warnings: list[str] = []
    rows: list[dict[str, Any]] = []
    from .invoice_fields import usable_invoice_number
    kinds_seen: set[str] = set()
    skipped_self = 0

    if not archived and any(name == '发票基础信息' and find_invoice_header(rows) for name, rows in sheets):
        sheets = [(name, rows) for name, rows in sheets if name == '发票基础信息']
    for sheet_name, sheet_rows in sheets:
        found = find_invoice_header(sheet_rows)
        if not found:
            if sheet_rows and len(sheets) == 1:
                warnings.append(f"工作表「{sheet_name}」未识别到发票明细表头，已跳过")
            continue
        header_idx, col_map = found
        digital_cols = [i for i, value in enumerate(sheet_rows[header_idx])
                        if bp.normalize_header_label(bp.cell_to_text(value)) in {'数电发票号码', '数电票号码', '全电发票号码'}]
        dual = "buyer_name" in col_map and "seller_name" in col_map

        for row_idx in range(header_idx + 1, len(sheet_rows)):
            row = sheet_rows[row_idx]
            if not any(bp.cell_to_text(c) for c in row):
                continue

            def cell(field: str) -> Any:
                i = col_map.get(field)
                return row[i] if i is not None and i < len(row) else None

            inv_date, _ = bp.parse_date_text(cell("inv_date"))
            if not inv_date:
                continue
            amount = bp.parse_money(cell("amount"))
            if amount is None or amount == 0:
                continue

            kind = None
            counterparty = ""
            if dual:
                buyer = bp.cell_to_text(cell("buyer_name"))
                seller = bp.cell_to_text(cell("seller_name"))
                buyer_tax = bp.cell_to_text(cell("buyer_tax")) if "buyer_tax" in col_map else ""
                seller_tax = bp.cell_to_text(cell("seller_tax")) if "seller_tax" in col_map else ""
                if is_self_party(seller, seller_tax, self_name, self_tax):
                    # 本公司开出的票 → 对方是购买方（客户）
                    kind, counterparty = "issue", buyer
                elif is_self_party(buyer, buyer_tax, self_name, self_tax):
                    # 对方开给本公司的票 → 对方是销售方（供应商）
                    kind, counterparty = "receive", seller
                else:
                    kind = classify_direction(bp.cell_to_text(cell("direction"))) if "direction" in col_map else None
                    if kind is None:
                        kind = default_kind or "issue"
                    counterparty = buyer if kind == "issue" else seller
            else:
                counterparty = bp.cell_to_text(cell("counterparty"))
                if is_self_party(counterparty, "", self_name, self_tax):
                    skipped_self += 1
                    continue
                kind = classify_direction(bp.cell_to_text(cell("direction"))) if "direction" in col_map else None
                if kind is None:
                    kind = default_kind or "issue"

            if not counterparty:
                continue
            tax = bp.parse_money(cell("tax")) if "tax" in col_map else None
            project = bp.cell_to_text(cell("project")) if "project" in col_map else ""
            digital = next((number for i in digital_cols if i < len(row)
                            if (number := usable_invoice_number(row[i]))), '')
            inv_no = digital or usable_invoice_number(cell("inv_no"))
            if archived:
                amount = abs(amount)
            unique_key = f"inv:{kind}:{inv_no}" if inv_no else (
                f"inv:{kind}:{inv_date}:{amount:.2f}:{normalize_counterparty(counterparty)}"
            )
            rows.append({
                "kind": kind,
                "inv_date": inv_date,
                "counterparty": counterparty.strip(),
                "amount": round(amount, 2),
                "tax": round(tax, 2) if tax is not None else None,
                "project": project.strip(),
                "inv_no": inv_no.strip(),
                "invoice_type": bp.cell_to_text(cell("invoice_type")),
                "invoice_status": bp.cell_to_text(cell("invoice_status")),
                "unique_key": unique_key,
            })
            if archived and dual:
                rows[-1]['original_parties'] = (buyer, seller)
            if archived:
                rows[-1]['from_summary'] = sheet_name == '发票基础信息'
            kinds_seen.add(kind)

    if skipped_self:
        warnings.append(f"有 {skipped_self} 行的对方是本公司自己，已自动跳过（避免把自己记成客户/供应商）")
    if not rows and not warnings:
        warnings.append("未解析到任何有效发票行：需包含 日期/对方单位/金额 三类列。"
                        "文件开头内容为：" + bp.summarize_rows_for_diagnosis(
                            sheets[0][1] if sheets else []))
    if len(kinds_seen) > 1 and default_kind:
        warnings.append("文件内同时含开具与取得行，已按 购买方/销售方/方向列 自动拆分")

    if len(kinds_seen) == 1:
        file_kind = next(iter(kinds_seen))
    elif "issue" in kinds_seen:
        file_kind = "mixed"
    elif default_kind:
        file_kind = default_kind
    else:
        file_kind = "issue"

    return {
        "file_kind": file_kind,
        "rows": rows,
        "warnings": warnings,
        "source": Path(path).name,
    }


# ---------------------------------------------------------------------------
# 落库（长期累积 + 去重，参考资金助手/发票助手）
# ---------------------------------------------------------------------------

def _new_batch(conn: sqlite3.Connection, company_id: int, kind: str, file_name: str) -> int:
    cur = conn.execute(
        "INSERT INTO import_batches (company_id, file_name, kind, raw_rows, inserted, duplicated,"
        " updated, suspicious, warnings_json, imported_at) VALUES (?,?,?,?,?,0,0,0,?,?)",
        (company_id, file_name, kind, 0, 0, "[]", datetime.now().isoformat(timespec="seconds")),
    )
    return int(cur.lastrowid)


def _finish_batch(conn: sqlite3.Connection, batch_id: int, *, raw_rows: int, inserted: int,
                  duplicated: int, updated: int, suspicious: int, warnings: list[str]) -> None:
    conn.execute(
        "UPDATE import_batches SET raw_rows=?, inserted=?, duplicated=?, updated=?, suspicious=?,"
        " warnings_json=? WHERE id=?",
        (raw_rows, inserted, duplicated, updated, suspicious,
         json.dumps(warnings, ensure_ascii=False), batch_id),
    )


def replace_batch(conn, company_id, kind, batch_id, filename):
    if batch_id is None:
        return _new_batch(conn, company_id, kind, filename)
    if not conn.execute('SELECT 1 FROM import_batches WHERE id=? AND company_id=? AND kind=?',
                        (batch_id, company_id, kind)).fetchone():
        raise ValueError('当前公司的导入批次不存在')
    conn.execute('UPDATE import_batches SET file_name=?,imported_at=? WHERE id=?',
                 (filename, datetime.now().isoformat(timespec="seconds"), batch_id))
    return batch_id


def save_bank_incremental(conn: sqlite3.Connection, parse_results: list[dict[str, Any]],
                          source_name: str, company_id: int = 1, project_id=None, target_batch=None) -> dict[str, Any]:
    """银行流水增量入库：批内去重 + 库内查重 + 疑似重复标记（照资金助手逻辑）。

    数据按公司隔离：去重/疑似重复检查均限定 company_id（同一笔流水可分别属于不同公司）。
    """
    batch_id = replace_batch(conn, company_id, "bank", target_batch, source_name)
    retained = set()
    now_text = datetime.now().isoformat(timespec="seconds")
    total_inserted = total_dup = total_suspicious = total_updated = 0
    raw_rows = 0
    accounts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    opening_sum = 0.0
    has_opening = False

    for sheet_result in parse_results:
        acct = sheet_result["account"]
        account_no = acct.get("account_no") or f"未识别-{sheet_result['sheet_name']}"
        registered = conn.execute(
            "SELECT account_name FROM bank_accounts WHERE company_id=? AND account_no=?",
            (company_id, account_no),
        ).fetchone()
        account_name = registered[0] if registered else acct.get("account_name", "")
        accounts[account_no] = {
            "account_no": account_no,
            "account_name": account_name,
            "bank_name": acct.get("bank_name", ""),
            "txn_count": len(sheet_result["records"]),
        }
        if acct.get("opening_balance") is not None:
            opening_sum += acct["opening_balance"]
            has_opening = True
        warnings.extend(sheet_result.get("warnings", []))
        raw_rows += len(sheet_result["records"])

        seen_keys: set[str] = set()
        for rec in sheet_result["records"]:
            key = bp.unique_key_for(account_no, rec)
            # 1) 批内去重（同一文件可能含重复行）
            if key in seen_keys:
                total_dup += 1
                continue
            seen_keys.add(key)
            # 2) 库内查重（跨批次/跨文件重复导入；限定本公司）
            exists = conn.execute(
                "SELECT id,counterparty,counterparty_edited,batch_id,direction FROM bank_txns WHERE company_id=? AND unique_key=?",
                (company_id, key),
            ).fetchone()
            if not exists and not rec.get("txn_ref") and rec.get("counterparty_name"):
                # Old parsers sometimes left the party blank or used its account number.
                legacy_keys = {
                    bp.unique_key_for(account_no, dict(rec, counterparty_name=value))
                    for value in ("", rec.get("counterparty_account", ""))
                    if value != rec["counterparty_name"]
                }
                candidates = [record for legacy_key in legacy_keys if (record := conn.execute(
                    "SELECT id,counterparty,counterparty_edited,batch_id,direction FROM bank_txns WHERE company_id=? AND unique_key=?",
                    (company_id, legacy_key),
                ).fetchone())]
                if len(candidates) == 1:
                    exists = candidates[0]
            if exists:
                row_id, party, edited, owner_batch, direction = exists
                imported_party = rec.get("counterparty_name", "")
                if target_batch and owner_batch == batch_id:
                    from .batch_maintenance import validate_bank_change
                    validate_bank_change(conn, company_id, row_id, direction, rec['direction'], rec['amount'])
                    conn.execute('''UPDATE bank_txns SET txn_date=?,txn_time=?,direction=?,amount=?,balance_after=?,
                        counterparty=?,summary=?,txn_ref=?,unique_key=?,counterparty_account=? WHERE id=? AND company_id=?''',
                        (rec['txn_date'], rec['txn_time'], rec['direction'], rec['amount'], rec.get('balance_after'),
                         party if edited else imported_party, rec.get('summary', ''), rec.get('txn_ref', ''), key,
                         rec.get('counterparty_account', ''), row_id, company_id))
                    retained.add(row_id)
                    total_updated += 1
                    continue
                if not edited and imported_party and (not party or party == rec.get("counterparty_account") and party != imported_party):
                    conn.execute("""UPDATE bank_txns SET counterparty=?, unique_key=?, counterparty_account=?,
                        bank_name=COALESCE(NULLIF(bank_name,''),?) WHERE id=?""",
                        (imported_party, key, rec.get("counterparty_account", ""), acct.get("bank_name", ""), row_id))
                    total_updated += 1
                else:
                    total_dup += 1
                continue
            # 3) 疑似重复：无银行流水号的记录，同账户+同日+同向+同金额但对方/摘要不同
            dup_flag = ""
            if not rec.get("txn_ref"):
                similar = conn.execute(
                    """
                    SELECT 1 FROM bank_txns
                    WHERE company_id=? AND account_no=? AND txn_date=? AND direction=? AND amount=?
                      AND unique_key<>? AND (IFNULL(counterparty,'')<>? OR IFNULL(summary,'')<>?)
                    LIMIT 1
                    """,
                    (company_id, account_no, rec["txn_date"], rec["direction"], rec["amount"], key,
                     rec.get("counterparty_name", ""), rec.get("summary", "")),
                ).fetchone()
                if similar:
                    dup_flag = "疑似重复"
                    total_suspicious += 1
            inserted = conn.execute(
                """
                INSERT INTO bank_txns (company_id, account_no, account_name, txn_date, txn_time,
                                       direction, amount, balance_after, counterparty, summary,
                                       txn_ref, unique_key, dup_flag, imported_at, batch_id, bank_name, counterparty_account, project_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    company_id, account_no, account_name, rec["txn_date"],
                    rec["txn_time"], rec["direction"], rec["amount"], rec.get("balance_after"),
                    rec.get("counterparty_name", ""), rec.get("summary", ""),
                    rec.get("txn_ref", ""), key, dup_flag, now_text, batch_id,
                    acct.get("bank_name", ""), rec.get("counterparty_account", ""), project_id,
                ),
            )
            retained.add(inserted.lastrowid)
            total_inserted += 1

    if target_batch:
        from .batch_maintenance import remove_missing
        remove_missing(conn, company_id, batch_id, 'bank', retained)
    _finish_batch(conn, batch_id, raw_rows=raw_rows, inserted=total_inserted,
                  duplicated=total_dup, updated=total_updated, suspicious=total_suspicious,
                  warnings=warnings)
    # 期初余额合计（供引擎在流水缺余额列时推算当前现金；按公司覆盖式存储）
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"bank_opening_sum:{company_id}", repr(opening_sum) if has_opening else ""),
    )
    return {
        "batch_id": batch_id,
        "raw_rows": raw_rows,
        "inserted": total_inserted,
        "duplicated": total_dup,
        "updated": total_updated,
        "suspicious": total_suspicious,
        "accounts": list(accounts.values()),
        "warnings": warnings,
    }


def recover_archived_invoice_numbers(conn, folder, *, keep_line_numbers=False):
    """Recover legacy blank numbers against their original uploaded batches."""
    from collections import defaultdict

    batches = conn.execute('''SELECT DISTINCT i.batch_id,i.company_id,COALESCE(NULLIF(b.stored_name,''),b.file_name),c.name,c.tax_no
        FROM invoice_rows i JOIN import_batches b ON b.id=i.batch_id AND b.company_id=i.company_id
        JOIN companies c ON c.id=i.company_id
        WHERE COALESCE(i.inv_no,'')='' AND b.kind='invoice' ''').fetchall()
    recovered = 0
    for batch_id, company_id, filename, name, tax_no in batches:
        path = folder / Path(filename or '').name
        if not path.is_file() or path.suffix.lower() not in {'.xls', '.xlsx', '.xlsm'}:
            continue
        try:
            parsed = parse_invoice_workbook(path, self_name=name, self_tax=tax_no, archived=True)
        except (ValueError, OSError, KeyError, EOFError, zipfile.BadZipFile):
            continue
        summary_candidates, detail_candidates = defaultdict(set), defaultdict(set)
        for row in parsed['rows']:
            if row['inv_no']:
                candidates = summary_candidates if row['from_summary'] else detail_candidates
                for party in row.get('original_parties', (row['counterparty'],)):
                    key = (row['kind'], row['inv_date'], row['amount'], normalize_counterparty(party))
                    candidates[key].add(row['inv_no'])
        legacy = conn.execute('''SELECT id,kind,inv_date,amount,counterparty,detail_json FROM invoice_rows
            WHERE company_id=? AND batch_id=? AND COALESCE(inv_no,'')='' ORDER BY id''', (company_id, batch_id)).fetchall()
        proposed = defaultdict(list)
        for row_id, kind, date, amount, counterparty, details in legacy:
            key = (kind, date, amount, normalize_counterparty(counterparty))
            summary = summary_candidates.get(key, set())
            numbers = summary or detail_candidates.get(key, set())
            if len(numbers) == 1:
                proposed[kind, next(iter(numbers))].append((bool(summary), row_id))
            if keep_line_numbers:
                # Old imports sometimes stored one tax invoice as several detail rows.
                # Set a verified display number without changing row identity or allocations.
                verified = summary | detail_candidates.get(key, set())
                if len(verified) == 1:
                    saved = json.loads(details or '{}')
                    saved['archived_invoice_number'] = next(iter(verified))
                    conn.execute('UPDATE invoice_rows SET detail_json=? WHERE company_id=? AND id=?',
                                 (json.dumps(saved, ensure_ascii=False), company_id, row_id))
                    recovered += 1
        for (kind, number), matches in proposed.items():
            row_ids = [row_id for summary, row_id in matches if summary] or [row_id for _, row_id in matches]
            if len(row_ids) != 1:
                continue
            unique_key = f'inv:{kind}:{number}'
            if conn.execute('SELECT 1 FROM invoice_rows WHERE company_id=? AND (unique_key=? OR (kind=? AND inv_no=?))',
                            (company_id, unique_key, kind, number)).fetchone():
                continue
            conn.execute('UPDATE invoice_rows SET inv_no=?,unique_key=? WHERE company_id=? AND id=?',
                         (number, unique_key, company_id, row_ids[0]))
            if not keep_line_numbers:
                recovered += 1
    return recovered


def recover_invoice_numbers_by_tax(conn, folder):
    """Disambiguate archived invoice rows only when the recorded tax also matches."""
    from collections import defaultdict
    from .invoice_fields import stored_invoice_number

    batches = conn.execute('''SELECT DISTINCT i.batch_id,i.company_id,
        COALESCE(NULLIF(b.stored_name,''),b.file_name),c.name,c.tax_no
        FROM invoice_rows i JOIN import_batches b ON b.id=i.batch_id AND b.company_id=i.company_id
        JOIN companies c ON c.id=i.company_id
        WHERE COALESCE(i.inv_no,'')='' AND i.tax IS NOT NULL AND b.kind='invoice' ''').fetchall()
    recovered = 0
    for batch_id, company_id, filename, name, tax_no in batches:
        path = folder / Path(filename or '').name
        if not path.is_file() or path.suffix.lower() not in {'.xls', '.xlsx', '.xlsm'}:
            continue
        try:
            parsed = parse_invoice_workbook(path, self_name=name, self_tax=tax_no, archived=True)
        except (ValueError, OSError, KeyError, EOFError, zipfile.BadZipFile):
            continue
        by_tax = defaultdict(set)
        for invoice in parsed['rows']:
            if not invoice['inv_no'] or invoice['tax'] is None:
                continue
            for party in invoice.get('original_parties', (invoice['counterparty'],)):
                key = (invoice['kind'], invoice['inv_date'], abs(invoice['amount']), abs(invoice['tax']), normalize_counterparty(party))
                by_tax[key].add(invoice['inv_no'])
        for row_id, kind, date, amount, tax, party, details in conn.execute('''SELECT id,kind,inv_date,amount,tax,counterparty,detail_json
                FROM invoice_rows WHERE company_id=? AND batch_id=? AND COALESCE(inv_no,'')='' AND tax IS NOT NULL''',
                (company_id, batch_id)).fetchall():
            if stored_invoice_number('', details):
                continue
            numbers = by_tax[kind, date, abs(amount), abs(tax), normalize_counterparty(party)]
            if len(numbers) != 1:
                continue
            saved = json.loads(details or '{}')
            saved['archived_invoice_number'] = next(iter(numbers))
            conn.execute('UPDATE invoice_rows SET detail_json=? WHERE company_id=? AND id=?',
                         (json.dumps(saved, ensure_ascii=False), company_id, row_id))
            recovered += 1
    return recovered


def rebuild_legacy_invoice_batches(db_path, folder):
    """v1.2.2：重建早期「按明细行导入」的发票批次。

    早期版本把「信息汇总表」逐行当成一张发票，又与「发票基础信息」一起入库，
    结果是同一张票拆成多行、金额重复计数，且号码/票种/状态缺失。
    只要源文件仍在 data/ 且含「发票基础信息」，就按发票级重建该批次。
    已被分摊或被原件引用的批次跳过，避免破坏已有匹配。
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        candidates = conn.execute('''
            SELECT DISTINCT b.id, b.company_id, COALESCE(NULLIF(b.stored_name,''), b.file_name) AS file_name
            FROM import_batches b JOIN invoice_rows i
              ON i.batch_id=b.id AND i.company_id=b.company_id
            WHERE b.kind='invoice' AND json_type(i.detail_json,'$.invoice_type') IS NULL
        ''').fetchall()
        plan = []
        for batch_id, company_id, filename in candidates:
            path = Path(folder) / Path(filename or '').name
            if not path.is_file() or path.suffix.lower() not in {'.xls', '.xlsx', '.xlsm'}:
                continue
            ids = [r[0] for r in conn.execute(
                'SELECT id FROM invoice_rows WHERE company_id=? AND batch_id=?', (company_id, batch_id))]
            if not ids:
                continue
            try:
                sheets = (bp.read_sheets_xls(path) if path.suffix.lower() == '.xls'
                          else bp.read_sheets_xlsx(path))
            except (ValueError, OSError, KeyError, EOFError, zipfile.BadZipFile):
                continue
            if not any(name == '发票基础信息' for name, _ in sheets):
                continue
            marks = ','.join('?' * len(ids))
            used = conn.execute(
                f'''SELECT 1 FROM business_links WHERE company_id=? AND (
                    (relation='contract_invoice' AND right_id IN ({marks})) OR
                    (relation='invoice_bank' AND left_id IN ({marks}))) LIMIT 1''',
                (company_id, *ids, *ids)).fetchone()
            if used or conn.execute(
                    f'SELECT 1 FROM documents WHERE company_id=? AND invoice_id IN ({marks}) LIMIT 1',
                    (company_id, *ids)).fetchone():
                continue
            plan.append((batch_id, company_id, path))
    finally:
        conn.close()

    rebuilt = 0
    for batch_id, company_id, path in plan:
        try:
            import_invoice_file(db_path, path, 'issue', company_id, target_batch=batch_id)
            rebuilt += 1
        except (ValueError, OSError, KeyError, EOFError, zipfile.BadZipFile, sqlite3.DatabaseError):
            continue
    return rebuilt


def save_invoice_incremental(conn: sqlite3.Connection, parse_result: dict[str, Any],
                             default_kind: str, company_id: int = 1, target_batch=None) -> dict[str, Any]:
    """发票增量入库：unique_key upsert（照发票助手逻辑，存在即更新）。按公司隔离。

    v1.1.2：项目文本精确匹配项目注册表 → 写 project_id（匹配不到保持 NULL，
    统计时文本兜底；更新已存在行时不覆盖用户手工挂的项目）。
    """
    batch_id = replace_batch(conn, company_id, "invoice", target_batch, parse_result.get("source", ""))
    retained = set()
    now_text = datetime.now().isoformat(timespec="seconds")
    rows = parse_result["rows"]
    proj_map = {
        (name or "").strip(): pid
        for pid, name in conn.execute(
            "SELECT id, name FROM projects WHERE company_id=?", (company_id,)).fetchall()
        if (name or "").strip()
    }
    inserted = updated = 0
    for r in rows:
        pid = proj_map.get((r.get("project") or "").strip())
        exists = conn.execute(
            "SELECT id,batch_id,amount FROM invoice_rows WHERE company_id=? AND unique_key=?",
            (company_id, r["unique_key"]),
        ).fetchone()
        if exists:
            retained.add(exists[0])
            from .performance import allocated
            used = max(allocated(conn, company_id, 'invoice_bank', 'left_id', exists[0]),
                       allocated(conn, company_id, 'contract_invoice', 'right_id', exists[0]))
            if used > 0 and (used > abs(float(r['amount'])) + .001 or (exists[2] < 0) != (r['amount'] < 0)):
                raise ValueError('更新后的发票金额或正负方向与已分摊金额冲突，请先调整履约匹配')
            conn.execute(
                """
                UPDATE invoice_rows SET kind=?, inv_date=?, counterparty=?, amount=?, tax=?,
                                         project=?, project_id=COALESCE(project_id, ?),
                                         inv_no=?, imported_at=?, batch_id=?
                WHERE company_id=? AND unique_key=?
                """,
                (r["kind"], r["inv_date"], r["counterparty"], r["amount"], r["tax"],
                 r["project"], pid, r.get("inv_no", ""), now_text,
                 exists[1] if target_batch and exists[1] not in (None, batch_id) else batch_id,
                 company_id, r["unique_key"]),
            )
            updated += 1
        else:
            added = conn.execute(
                """
                INSERT INTO invoice_rows (company_id, kind, inv_date, counterparty, amount, tax,
                                          project, project_id, inv_no, unique_key, imported_at, batch_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (company_id, r["kind"], r["inv_date"], r["counterparty"], r["amount"], r["tax"],
                 r["project"], pid, r.get("inv_no", ""), r["unique_key"], now_text, batch_id),
            )
            retained.add(added.lastrowid)
            inserted += 1
        # 票种/状态与号码同级：明细台账必须能直接取到，不再只写状态。
        detail_patch = {}
        if r.get('invoice_type'):
            detail_patch['$.invoice_type'] = r['invoice_type']
        if r.get('invoice_status'):
            detail_patch['$.status'] = r['invoice_status']
        if r.get('inv_no'):
            detail_patch['$.invoice_identity'] = r['inv_no']
        for path, value in detail_patch.items():
            conn.execute(f'''UPDATE invoice_rows SET detail_json=json_set(COALESCE(NULLIF(detail_json,''),'{{}}'),? ,?)
                WHERE company_id=? AND unique_key=?''', (path, value, company_id, r['unique_key']))
    if target_batch:
        from .batch_maintenance import remove_missing
        remove_missing(conn, company_id, batch_id, 'invoice', retained)
    warnings = parse_result.get("warnings", [])
    _finish_batch(conn, batch_id, raw_rows=len(rows), inserted=inserted,
                  duplicated=0, updated=updated, suspicious=0, warnings=warnings)
    issue_n = sum(1 for r in rows if r["kind"] == "issue")
    return {
        "batch_id": batch_id,
        "raw_rows": len(rows),
        "inserted": inserted,
        "updated": updated,
        "duplicated": 0,
        "issue_count": issue_n,
        "receive_count": len(rows) - issue_n,
        "has_project_field": any(r["project"] for r in rows),
        "warnings": warnings,
    }


def audit_bank_dates(conn: sqlite3.Connection, parse_results: list[dict[str, Any]],
                     company_id: int = 1) -> list[str]:
    """v1.0.8 日期体检（参考资金助手）：导入前先看日期有没有明显录错。

    三类问题：
    1) 未来日期 —— 比今天还晚，多半是年份/月份录错；
    2) 与已有数据错位 —— 本次有流水早于该账户已导入的最新日期，可能是补录，也可能日期填错；
    3) 整批比库里旧 —— 本次文件最新日期比库里最新还早一年以上，多半是导错文件或年份写错。
    """
    from datetime import date as _date
    today_text = _date.today().isoformat()
    notes: list[str] = []
    for sheet in parse_results:
        records = [r for r in (sheet.get("records") or []) if r.get("txn_date")]
        if not records:
            continue
        dates = [r["txn_date"] for r in records]
        future = [d for d in dates if d > today_text]
        if future:
            notes.append(
                f"工作表「{sheet['sheet_name']}」有 {len(future)} 笔日期晚于今天"
                f"（最晚 {max(future)}），请核对是否年份/月份录错"
            )
        account_no = (sheet.get("account") or {}).get("account_no") or ""
        if not account_no:
            continue
        row = conn.execute(
            "SELECT MIN(txn_date), MAX(txn_date) FROM bank_txns WHERE company_id=? AND account_no=?",
            (company_id, account_no),
        ).fetchone()
        existing_max = row[1] if row else None
        if not existing_max:
            continue
        batch_max, batch_min = max(dates), min(dates)
        earlier = [d for d in dates if d < existing_max]
        if earlier:
            notes.append(
                f"本次有 {len(earlier)} 笔早于该账户已有最新流水（{existing_max}，最早 {min(earlier)}）："
                "补录历史属正常，若是填错日期请先改文件再导"
            )
        if batch_max < existing_max and month_gap(batch_max, existing_max) >= 10:
            notes.append(
                f"整批日期比库里旧很多（本次最晚 {batch_max}，库里已到 {existing_max}），"
                "确认不是导错文件或年份写错"
            )
    return notes


def month_gap(early: str, late: str) -> int:
    try:
        return (int(late[:4]) - int(early[:4])) * 12 + (int(late[5:7]) - int(early[5:7]))
    except (ValueError, IndexError):
        return 0


def import_bank_file(db_path: Path, file_path: Path, company_id: int = 1, selected_account: str = '',
                     project_id=None, target_batch=None) -> dict[str, Any]:
    parse_results = bp.parse_bank_workbook(file_path)
    if not parse_results:
        raise ValueError("未能从该文件解析出任何银行流水工作表。"
                         "请确认导出的是网银「明细/流水」而不是汇总页；支持 .xlsx / .xls / .csv。")
    # 所有表都没有流水行时也明确报错（parse_bank_workbook 已在 warnings 附上文件开头内容）
    if not any(r["records"] for r in parse_results):
        detail = "；".join(w for r in parse_results for w in r.get("warnings", [])[:2])
        raise ValueError(f"文件识别成功但没解析出流水行。{detail[:300]}")
    # 余额方向自检（移植自资金助手：不同银行借贷语义可能相反）
    for sheet_result in parse_results:
        if bp.detect_direction_inversion(sheet_result["records"]):
            for rec in sheet_result["records"]:
                if rec["direction_source"] in {"flag", "debit", "credit"}:
                    rec["direction"] = "in" if rec["direction"] == "out" else "out"
                    other = "payer" if rec["direction"] == "in" else "payee"
                    rec["counterparty_name"] = rec["named_counterparty"] or rec[other + "_name"]
                    rec["counterparty_account"] = rec["named_counterparty_account"] or rec[other + "_account"]
            sheet_result.setdefault("warnings", []).append(
                f"工作表「{sheet_result['sheet_name']}」借贷语义与余额变动相反，已自动翻转方向"
            )
    # v1.0.3：对方是本公司的流水给个提醒（钱是真的，但对方字段记录的是自己，多见于柜台/内部划转）
    self_name, self_tax = _get_self_info(db_path, company_id)
    if self_name:
        self_rows = sum(
            1 for r in parse_results for rec in r["records"]
            if is_self_party(rec.get("counterparty_name", ""), "", self_name, self_tax)
        )
        if self_rows:
            parse_results[0].setdefault("warnings", []).append(
                f"有 {self_rows} 笔流水的对方写的是本公司自己（常见于内部划转），"
                "已计入现金流，不参与客户/供应商识别"
            )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if selected_account:
            found = conn.execute('''SELECT account_name FROM bank_accounts WHERE company_id=? AND account_no=?
                UNION SELECT account_name FROM bank_txns WHERE company_id=? AND account_no=?''',
                (company_id, selected_account, company_id, selected_account)).fetchone()
            if not found:
                raise ValueError('请选择当前公司的银行账户')
            unknown = [result for result in parse_results if result['records']
                       and result['account'].get('account_no', '').startswith('未识别-')]
            if len(unknown) == 1:
                unknown[0]['account'].update(account_no=selected_account, account_name=found[0])
                unknown[0]['warnings'] = [w for w in unknown[0]['warnings'] if '未找到本方账号' not in w]
        # v1.0.8：入库前先体检日期（未来日期 / 比库里旧 / 与已有数据错位）
        date_notes = audit_bank_dates(conn, parse_results, company_id)
        if date_notes:
            parse_results[0].setdefault("warnings", []).extend(date_notes)
        summary = save_bank_incremental(conn, parse_results, file_path.name, company_id, project_id, target_batch)
        conn.commit()
    finally:
        conn.close()
    return summary


def _get_self_info(db_path: Path, company_id: int) -> tuple[str, str]:
    """读本公司全称与税号（导入前已由 API 层校验过非空）。"""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT name, tax_no FROM companies WHERE id=?",
                           (company_id,)).fetchone()
        return (row[0] or "", row[1] or "") if row else ("", "")
    finally:
        conn.close()


def import_invoice_file(db_path: Path, file_path: Path, default_kind: str | None,
                        company_id: int = 1, default_project: str = '', target_batch=None, *,
                        sheets=None) -> dict[str, Any]:
    from .business_data import import_tax_workbook
    tax_summary = import_tax_workbook(db_path, file_path, default_kind, company_id, default_project, target_batch,
                                      sheets=sheets)
    if tax_summary is not None:
        return tax_summary
    self_name, self_tax = _get_self_info(db_path, company_id)
    parse_result = parse_invoice_workbook(file_path, default_kind=default_kind,
                                          self_name=self_name, self_tax=self_tax)
    for row in parse_result['rows']:
        if not row.get('project'):
            row['project'] = default_project
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if target_batch and not parse_result['rows']:
            raise ValueError('更新文件未识别到发票记录')
        if target_batch:
            conn.execute('DELETE FROM invoice_aux WHERE company_id=? AND batch_id=?', (company_id, target_batch))
        summary = save_invoice_incremental(conn, parse_result, default_kind or "issue", company_id, target_batch)
        conn.commit()
    finally:
        conn.close()
    return summary


# ---------------------------------------------------------------------------
# v1.1.2 合同清单导入（镜像发票导入模式：表头指纹 + unique_key upsert + 项目自动归并）
# ---------------------------------------------------------------------------

CONTRACT_HEADER_RULES: list[tuple[str, list[str]]] = [
    ("name", ["合同名称", "合同标题", "合同名", "合同"]),
    ("contract_no", ["合同编号", "合同号", "编号"]),
    ("direction", ["方向", "合同方向", "类型", "类别"]),
    ("counterparty", ["对方单位", "对方名称", "签约对方", "往来单位", "客户名称", "供应商名称", "对方"]),
    ("total_amount", ["合同金额", "含税金额", "金额(含税)", "金额（含税）", "合同总价", "价税合计", "总金额", "金额"]),
    ("sign_date", ["签订日期", "签署日期", "签定日期", "签约日期"]),
    ("period_start", ["履行开始", "履行开始日期", "开始日期", "工期开始", "起始日期"]),
    ("period_end", ["履行结束", "履行结束日期", "结束日期", "工期结束", "截止日期"]),
    ("status", ["状态", "履行状态", "合同状态"]),
    ("project", ["项目名称", "所属项目", "项目", "项目编号", "工程项目"]),
    ("notes", ["备注", "说明", "摘要"]),
]

# 方向/状态 中文取值 -> 库内枚举（v1.1.1 api_server CONTRACT_DIRECTIONS/STATUSES 同款）
SELL_WORDS = {"销售", "收入", "销项", "卖", "收款", "我方收款"}
BUY_WORDS = {"采购", "支出", "进项", "买", "付款", "我方付款"}
STATUS_WORDS: dict[str, set[str]] = {
    "active": {"履行中", "执行中", "进行中", "在履约", "正常"},
    "done": {"已完成", "已履行", "完成", "履约完成"},
    "terminated": {"已终止", "终止", "解除", "已解除"},
    "expired": {"已到期", "到期", "过期"},
}

CONTRACT_MIN_CATEGORIES = 3  # 名称+金额+（对方/日期任一）即认定表头；名称/金额必填


def map_contract_header(header: list[str]) -> dict[str, int]:
    """合同表头映射：相等 > 开头 > 包含（与发票同思路，列只认领一次）。"""
    mapping: dict[str, int] = {}
    used: set[int] = set()
    normalized = [bp.normalize_header_label(bp.cell_to_text(cell)) for cell in header]
    for field, candidates in CONTRACT_HEADER_RULES:
        for mode in ("eq", "startswith", "contains"):
            for cand in candidates:
                cand_norm = bp.normalize_header_label(cand)
                for idx, head in enumerate(normalized):
                    if idx in used or not head:
                        continue
                    hit = head == cand_norm if mode == "eq" else (
                        head.startswith(cand_norm) if mode == "startswith" else cand_norm in head
                    )
                    if hit:
                        mapping[field] = idx
                        used.add(idx)
                        break
                if field in mapping:
                    break
            if field in mapping:
                break
    return mapping


def find_contract_header(rows: list[list[Any]], scan_limit: int = 20) -> tuple[int, dict[str, int]] | None:
    best: tuple[int, dict[str, int]] | None = None
    best_hits = 0
    for idx in range(min(len(rows), scan_limit)):
        col_map = map_contract_header(rows[idx])
        hits = len({k for k in col_map if k not in {"contract_no", "notes", "status", "direction"}})
        if hits >= CONTRACT_MIN_CATEGORIES and hits > best_hits:
            best = (idx, col_map)
            best_hits = hits
    return best


def _cell_text(value: Any) -> str:
    return bp.cell_to_text(value).strip()


def _cell_date(value: Any) -> str:
    """日期单元格兼容 文本/datetime/date，统一输出 yyyy-mm-dd；解析失败返回原文本。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _cell_text(value)
    m = re.search(r"(\d{4})[年./\-](\d{1,2})[月./\-](\d{1,2})日?", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def _map_contract_direction(text: str) -> str:
    t = bp.normalize_header_label(text)
    if any(w in t for w in BUY_WORDS):
        return "buy"
    return "sell"  # 缺省销售（收入侧），与手动录入一致


def _map_contract_status(text: str) -> str:
    t = bp.normalize_header_label(text)
    for status, words in STATUS_WORDS.items():
        if any(w in t for w in words):
            return status
    return "active"


def parse_contract_workbook(path: Path) -> dict[str, Any]:
    """解析合同清单文件（.xlsx/.xlsm/.xls），返回 {rows, warnings, source}。

    必填列：合同名称 + 合同金额（缺任一整表拒绝）；其余列可选。
    """
    suffix = Path(path).suffix.lower()
    if suffix == ".xls":
        sheets = bp.read_sheets_xls(path)
    elif suffix in {".xlsx", ".xlsm"}:
        sheets = bp.read_sheets_xlsx(path)
    else:
        raise ValueError(f"不支持的文件类型：{suffix}（仅支持 .xls / .xlsx）")

    warnings: list[str] = []
    rows: list[dict[str, Any]] = []
    for sheet_name, sheet_rows in sheets:
        found = find_contract_header(sheet_rows)
        if not found:
            if sheet_rows and len(sheets) == 1:
                warnings.append(f"工作表「{sheet_name}」未识别到合同清单表头，已跳过")
            continue
        header_idx, col_map = found
        for raw in sheet_rows[header_idx + 1:]:
            if raw is None or all(v is None or str(v).strip() == "" for v in raw):
                continue
            get = lambda field: _cell_text(raw[col_map[field]]) if field in col_map and col_map[field] < len(raw) else ""
            name = get("name")
            amount_text = get("total_amount").replace(",", "").replace("，", "")
            try:
                amount = round(float(amount_text), 2) if amount_text else 0.0
            except ValueError:
                warnings.append(f"「{name or '未命名合同'}」金额“{get('total_amount')}”不是数字，该行已跳过")
                continue
            if not name or amount <= 0:
                if name or amount_text:
                    warnings.append(f"合同名称或金额缺失（{name or '未命名'} / {amount_text or '空'}），该行已跳过")
                continue
            rows.append({
                "name": name,
                "contract_no": get("contract_no"),
                "direction": _map_contract_direction(get("direction")),
                "counterparty": get("counterparty"),
                "total_amount": amount,
                "sign_date": _cell_date(raw[col_map["sign_date"]]) if "sign_date" in col_map and col_map["sign_date"] < len(raw) else "",
                "period_start": _cell_date(raw[col_map["period_start"]]) if "period_start" in col_map and col_map["period_start"] < len(raw) else "",
                "period_end": _cell_date(raw[col_map["period_end"]]) if "period_end" in col_map and col_map["period_end"] < len(raw) else "",
                "status": _map_contract_status(get("status")),
                "project": get("project"),
                "notes": get("notes"),
            })
    if not rows and not warnings:
        raise ValueError("没有识别到有效的合同行（需要 合同名称 + 合同金额 两列）")
    return {"rows": rows, "warnings": warnings, "source": Path(path).name}


def save_contracts_incremental(conn: sqlite3.Connection, parse_result: dict[str, Any],
                               company_id: int = 1, target_batch=None) -> dict[str, Any]:
    """合同清单入库：unique_key upsert（存在即更新，同发票）；项目名自动归并到注册表，
    匹配不到的项目自动创建（老板不用先去建项目档案）。"""
    batch_id = replace_batch(conn, company_id, 'contract', target_batch, parse_result.get('source', ''))
    retained = set()
    now_text = datetime.now().isoformat(timespec="seconds")
    rows = parse_result["rows"]
    warnings = list(parse_result.get("warnings", []))
    inserted = updated = 0
    auto_projects: list[str] = []

    def project_id_for(raw_name: str) -> int | None:
        nonlocal auto_projects
        name = (raw_name or "").strip()
        if not name:
            return None
        row = conn.execute(
            "SELECT id FROM projects WHERE company_id=? AND name=?", (company_id, name)).fetchone()
        if row:
            return int(row[0])
        cur = conn.execute(
            "INSERT INTO projects (company_id, name, note, created_at) VALUES (?,?,?,?)",
            (company_id, name, "合同导入自动创建", now_text))
        auto_projects.append(name)
        return int(cur.lastrowid)

    seen_keys: set[str] = set()
    for r in rows:
        key = (f"ct:{r['contract_no']}" if r["contract_no"]
               else f"ct:{r['name']}:{normalize_counterparty(r['counterparty'])}:"
                    f"{r['total_amount']:.2f}:{r['sign_date']}")
        if key in seen_keys:
            warnings.append(f"「{r['name']}」在文件内重复，只导入一次")
            continue
        seen_keys.add(key)
        pid = project_id_for(r["project"])
        exists = conn.execute(
            "SELECT id, total_amount, direction, non_invoice_amount FROM contracts WHERE company_id=? AND unique_key=?",
            (company_id, key),
        ).fetchone()
        if exists:
            from . import contract_lifecycle as lifecycle
            contract_id, current_amount, current_direction, non_invoice = exists
            retained.add(contract_id)
            governed = lifecycle.has_effective_event(conn, company_id, contract_id)
            next_amount = current_amount if governed else r['total_amount']
            if governed and r['total_amount'] != current_amount:
                warnings.append(f"「{r['name']}」保留已确认的变更或结算金额")
            lifecycle.validate_amount(conn, company_id, contract_id, next_amount, non_invoice or 0)
            if r['direction'] != current_direction and conn.execute('''SELECT 1 FROM business_links
                WHERE company_id=? AND left_id=? AND relation IN ('contract_invoice','contract_bank')''',
                (company_id, contract_id)).fetchone():
                raise ValueError(f"「{r['name']}」已匹配，请先解除关联再更改方向")
            conn.execute(
                """
                UPDATE contracts SET contract_no=?, name=?, direction=?, counterparty=?,
                                     total_amount=?, sign_date=?, period_start=?, period_end=?,
                                     status=?, project_id=?, notes=?, updated_at=?
                WHERE company_id=? AND unique_key=?
                """,
                (r["contract_no"], r["name"], r["direction"], r["counterparty"],
                 next_amount, r["sign_date"], r["period_start"], r["period_end"],
                 r["status"], pid, r["notes"], now_text, company_id, key),
            )
            if not governed:
                conn.execute('UPDATE contracts SET base_amount=? WHERE company_id=? AND id=?',
                             (next_amount, company_id, contract_id))
            updated += 1
        else:
            cur = conn.execute(
                """
                INSERT INTO contracts (company_id, contract_no, name, direction, counterparty,
                                       total_amount, sign_date, period_start, period_end, status,
                                       project_id, notes, unique_key, created_at, updated_at, batch_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (company_id, r["contract_no"], r["name"], r["direction"], r["counterparty"],
                 r["total_amount"], r["sign_date"], r["period_start"], r["period_end"],
                 r["status"], pid, r["notes"], key, now_text, now_text, batch_id),
            )
            retained.add(cur.lastrowid)
            inserted += 1
    if target_batch:
        from .batch_maintenance import remove_missing
        remove_missing(conn, company_id, batch_id, 'contract', retained)
    if auto_projects:
        warnings.append(f"自动创建项目 {len(auto_projects)} 个：{('、'.join(auto_projects))[:80]}"
                        + ("…" if len("、".join(auto_projects)) > 80 else ""))
    _finish_batch(conn, batch_id, raw_rows=len(rows), inserted=inserted,
                  duplicated=0, updated=updated, suspicious=0, warnings=warnings)
    sell_n = sum(1 for r in rows if r["direction"] == "sell")
    return {
        "batch_id": batch_id,
        "raw_rows": len(rows),
        "inserted": inserted,
        "updated": updated,
        "duplicated": 0,
        "sell_count": sell_n,
        "buy_count": len(rows) - sell_n,
        "auto_projects": len(auto_projects),
        "warnings": warnings,
    }


def import_contracts_file(db_path: Path, file_path: Path, company_id: int = 1, target_batch=None) -> dict[str, Any]:
    parse_result = parse_contract_workbook(file_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if target_batch and not parse_result['rows']:
            raise ValueError('更新文件未识别到合同记录')
        summary = save_contracts_incremental(conn, parse_result, company_id, target_batch)
        conn.commit()
    finally:
        conn.close()
    return summary
