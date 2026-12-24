"""由主进程保存录制流程、核对并自动导入网银流水与回单（首席执行官版，v1.4.6）。

自「小河狸资金助手 1.8.7」的 bank_sync_import 移植后按 CEO 的数据底座改写：
- 流水写入 CEO 的 bank_txns / import_batches（importer.save_bank_incremental），
  不再是资金助手的 bank_statements；
- 回单写入 CEO 的 documents(kind='receipt') 并用 business_api.match_receipt 关联流水；
- 回单按 业务键（交易流水号/回单号 + 金额）去重（对齐资金助手 1.8.7），
  避免北京银行每次下载字节不同导致重复入库；
- 观测/进度设置存 CEO 的 settings 表（key/value）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path
from threading import Lock

from . import bank_flows, bank_job, bank_parsers, receipt_parsers
from .bank_flows import browser as bank_browser
from .bank_sync import portal_origin

LOCK = Lock()
LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# settings 读写（CEO 的 settings 表没有 updated_at 列）
# ---------------------------------------------------------------------------

def _get_setting(conn, key: str, default: str = "") -> str:
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    except Exception:
        return default
    if row is None:
        return default
    return row[0] if row[0] is not None else default


def _set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def workflow_key(company_id, account_key, url):
    return f"bank_sync.workflow.{company_id}.{account_key}.{portal_origin(url)}"


def load_workflows(conn, key):
    try:
        saved = json.loads(_get_setting(conn, key, "{}"))
    except ValueError:
        saved = {}
    return saved.get("candidates", {}) if isinstance(saved, dict) else {}


def best_workflow(candidates):
    def rank(candidate):
        wins, failures = candidate.get("wins", 0), candidate.get("failures", 0)
        return (wins + 1) / (wins + failures + 2), wins, -len(candidate["rule"]["steps"])

    return max(candidates.items(), key=lambda item: rank(item[1]), default=("", {}))


class ReceiptNeedsReview(ValueError):
    pass


# ---------------------------------------------------------------------------
# 流水导入（沿用 CEO 的手工导入管线：方向自检 / 日期体检 / 增量入库）
# ---------------------------------------------------------------------------

def _statement_import(conn, company_id: int, item: dict, source: Path,
                      sheets: list[dict]) -> dict:
    from . import importer

    for sheet_result in sheets:
        if bank_parsers.detect_direction_inversion(sheet_result["records"]):
            for rec in sheet_result["records"]:
                if rec["direction_source"] in {"flag", "debit", "credit"}:
                    rec["direction"] = "in" if rec["direction"] == "out" else "out"
                    other = "payer" if rec["direction"] == "in" else "payee"
                    rec["counterparty_name"] = rec["named_counterparty"] or rec[other + "_name"]
                    rec["counterparty_account"] = rec["named_counterparty_account"] or rec[other + "_account"]
            sheet_result.setdefault("warnings", []).append(
                f"工作表「{sheet_result['sheet_name']}」借贷语义与余额变动相反，已自动翻转方向"
            )
    date_notes = importer.audit_bank_dates(conn, sheets, company_id)
    if date_notes:
        sheets[0].setdefault("warnings", []).extend(date_notes)
    stored = None
    try:
        upload_dir = source.parent.parent / "statement_archive"
        upload_dir.mkdir(parents=True, exist_ok=True)
        stored = upload_dir / f"网银流水_{item['id']}{source.suffix}"
        shutil.copyfile(source, stored)
    except OSError:
        stored = None
    summary = importer.save_bank_incremental(
        conn, sheets, f"网银_{item['name']}", company_id, None, None)
    if stored is not None and summary.get("batch_id"):
        try:
            conn.execute("UPDATE import_batches SET stored_name=? WHERE id=? AND company_id=?",
                         (stored.name, summary["batch_id"], company_id))
        except Exception:
            pass
    return {
        "kind": "statement",
        "inserted": int(summary.get("inserted") or 0),
        "duplicated": int(summary.get("duplicated") or 0),
        "updated": int(summary.get("updated") or 0),
        "batch_id": summary.get("batch_id"),
    }


# ---------------------------------------------------------------------------
# 回单导入（documents kind='receipt' + 业务键去重 + 自动匹配流水）
# ---------------------------------------------------------------------------

def receipt_business_key(fields: dict) -> str:
    """同资金助手 1.8.7：交易流水号（截断值 <6 不用）+ 金额；否则回单号 + 金额。

    占位符（"-" "/" "无" "—"）视为没有；交易流水号、回单号都没有的回单不参与去重。
    """
    if not isinstance(fields, dict):
        return ""
    amount = fields.get("amount")
    try:
        amount_key = f"{float(amount):.2f}" if amount is not None else ""
    except (TypeError, ValueError):
        amount_key = ""
    if not amount_key:
        return ""
    ref = str(fields.get("txn_ref") or "").strip()
    if ref in {"-", "/", "无", "—"}:
        ref = ""
    no = str(fields.get("receipt_no") or "").strip()
    if no in {"-", "/", "无", "—"}:
        no = ""
    if ref and len(ref) >= 6:
        return f"ref:{ref}|{amount_key}"
    if no:
        return f"no:{no}|{amount_key}"
    return ""


def _receipt_keys(conn, company_id: int) -> set[str]:
    keys: set[str] = set()
    rows = conn.execute(
        "SELECT fields_json FROM documents WHERE company_id=? AND kind='receipt' AND COALESCE(superseded,0)=0",
        (company_id,),
    ).fetchall()
    for row in rows:
        try:
            fields = json.loads(row[0] or "{}")
        except (ValueError, TypeError):
            continue
        key = receipt_business_key(fields if isinstance(fields, dict) else {})
        if key:
            keys.add(key)
    return keys


def _import_receipt(conn, company_id: int, account_no: str, expected: str,
                    item: dict, source: Path) -> dict:
    from . import business_api, business_data, document_storage
    from .config import get_app_home

    filename = str(item.get("name") or source.name)
    raw = source.read_bytes()
    pages = [(filename, raw, None, None, None)]
    if source.suffix.lower() == ".pdf":
        try:
            pages = receipt_parsers.receipt_pdf_parts(raw, filename)
        except Exception as exc:  # noqa: BLE001
            return {"review": f"回单 PDF 无法读取：{exc}"}

    home = get_app_home()
    existing_keys = _receipt_keys(conn, company_id)
    seen_keys: set[str] = set()
    inserted = duplicated = matched_count = 0
    rejected = 0
    for page_name, page_raw, digest, extracted, _old_key in pages:
        fields = extracted or {}
        document_id, created = business_data.save_document(
            conn, home, company_id, "receipt", page_name, page_raw, fields, digest)
        doc = conn.execute(
            "SELECT * FROM documents WHERE id=? AND company_id=?", (document_id, company_id)).fetchone()
        if doc is None:
            continue
        path = document_storage.resolve(home, doc["stored_name"])
        if not fields or fields.get("amount") is None or not (
                fields.get("payer_account") or fields.get("txn_ref") or receipt_parsers._fields_good(fields)):
            try:
                parsed = receipt_parsers.parse_receipt_file(path)
                cand = parsed.get("fields") or {}
                if cand and (not fields or receipt_parsers._fields_good(cand)):
                    fields = cand
            except Exception:
                pass
        # 账号核对：回单的付款/收款账号必须包含本账户
        accounts = {receipt_parsers.account_digits(fields.get(k, ""))
                    for k in ("payer_account", "payee_account")}
        if expected not in accounts:
            rejected += 1
            if created:
                # 账号对不上就不入库（删除刚建的文档记录）
                conn.execute("DELETE FROM documents WHERE id=? AND company_id=?", (document_id, company_id))
            continue
        key = receipt_business_key(fields)
        if key and (key in existing_keys or key in seen_keys):
            duplicated += 1
            if created:
                conn.execute("DELETE FROM documents WHERE id=? AND company_id=?", (document_id, company_id))
            continue
        if key:
            seen_keys.add(key)
        conn.execute("UPDATE documents SET fields_json=? WHERE id=?",
                     (json.dumps(fields, ensure_ascii=False), document_id))
        if not created and doc["bank_id"]:
            duplicated += 1
            matched_count += 1
            continue
        bank_id = doc["bank_id"] if doc["bank_manually_set"] else business_api.match_receipt(conn, company_id, fields)
        if bank_id:
            conn.execute("UPDATE documents SET bank_id=? WHERE id=?", (bank_id, document_id))
            matched_count += 1
        inserted += int(created)

    if rejected and not inserted and not duplicated:
        raise ReceiptNeedsReview("回单账号与本账户不一致，未自动写入台账，请到「回单管理」核对")
    return {"kind": "receipt", "inserted": inserted, "duplicated": duplicated, "matched": matched_count}


def import_verified(conn, state, item, source):
    company_id = int(state["company_id"])
    account_key = str(state.get("account_id") or state.get("account_no") or "")
    account_no = str(state.get("account_no") or account_key)
    start, end = state["sync_dates"]
    expected = bank_parsers.statement_account_no(account_no)
    if not expected:
        return {"review": "请先在首席执行官核对目标账户的完整账号"}
    if item.get("kind") == "receipt":
        return _import_receipt(conn, company_id, account_no, expected, item, source)
    sheets = [sheet for sheet in bank_parsers.parse_bank_workbook(source) if sheet["records"]]
    if not sheets:
        return {"review": "未识别到流水，请核对网银导出格式"}
    if any(
        bank_parsers.statement_account_no(sheet["account"].get("account_no")) != expected
        or set(sheet["account"].get("row_account_numbers", [])) - {expected}
        for sheet in sheets
    ):
        return {"review": "请核对文件中的完整本方账号"}
    if any(not start <= (row.get("txn_date") or "") <= end for sheet in sheets for row in sheet["records"]):
        return {"review": "流水日期超出本次选择的范围，请核对网银查询条件"}
    return _statement_import(conn, company_id, item, source, sheets)


def _file_eligible(state, item, terminal):
    """这个文件现在是不是「该自动入账」：无日期不自动入账；回单要等任务结束；
    本身带解析错误的文件不反复试（成都银行旧版「无法读取工作簿」是例外，会再试一次）。"""
    if not state.get("sync_dates") or not isinstance(item, dict) or not item.get("id"):
        return False
    if item.get("kind") == "receipt" and not terminal:
        return False
    recover_legacy = state.get("bank") == "bocd" and item.get("error") == "无法读取工作簿，请在网银重新导出 Excel"
    if item.get("error") and not recover_legacy:
        return False
    return True


def _decorate_import_state(state, files, remaining, current_name, closed, close_failed=False):
    """把主进程这边的入账进度 / 收尾状态写进返回给界面的 state（含 phases 补丁）。"""
    total = len(files) + len(remaining)
    importing = bool(remaining)
    state["import_progress"] = {
        "total": total,
        "done": len(files),
        "remaining": len(remaining),
        "running": importing,
        "current": current_name if importing else "",
    }
    phases = [dict(phase) for phase in (state.get("phases") or [])]
    if not phases:
        state["browser_closed"] = closed
        return
    by_key = {phase["key"]: phase for phase in phases}

    def put(key: str, status: str, detail: str) -> None:
        if key in by_key:
            by_key[key]["status"] = status
            by_key[key]["detail"] = detail
        else:
            phases.append({"key": key, "label": key, "status": status, "detail": detail})

    job_state = state.get("state")
    auto = state.get("auto_import") or {}
    if job_state == "failed":
        pass                       # 失败时子进程已经标好失败步骤，入账/关闭不再推进
    elif job_state == "finished":
        if importing:
            suffix = f" · {current_name}" if current_name else ""
            put("import", "running", f"正在自动入账 {len(files)}/{total}{suffix}")
        else:
            parts = []
            if auto.get("files"):
                parts.append(f"流水 {auto.get('inserted', 0)} 笔")
            receipt_inserted = auto.get("receipt_inserted", 0) or 0
            receipt_matched = auto.get("receipt_matched", 0) or 0
            receipt_unmatched = max(0, receipt_inserted - receipt_matched)
            if auto.get("receipt_files"):
                receipt_duplicated = auto.get("receipt_duplicated", 0) or 0
                if receipt_unmatched:
                    parts.append(f"回单 {receipt_inserted} 张（{receipt_unmatched} 张未匹配流水）")
                elif receipt_inserted:
                    parts.append(f"回单 {receipt_inserted} 张")
                elif receipt_duplicated:
                    parts.append(f"回单 {receipt_duplicated} 张（已在库中，跳过）")
                else:
                    parts.append("回单 0 张")
            if auto.get("review_files"):
                parts.append(f"{auto['review_files']} 个文件待核对")
            text = "、".join(parts) or "没有需要入账的文件"
            if auto.get("review_files") or (auto.get("receipt_files") and receipt_unmatched):
                put("import", "warning", text)
            elif auto.get("files") or auto.get("receipt_files"):
                put("import", "done", text)
            else:
                put("import", "done", "无需入账")
        close_phase = by_key.get("close")
        if close_phase and close_phase.get("status") != "done":
            if closed:
                put("close", "done", "已关闭")
            elif close_failed:
                put("close", "warning", "网银浏览器未能自动关闭，可手动关掉网银窗口")
            elif importing:
                put("close", "pending", "")      # 入账还没完，浏览器先留着
            else:
                put("close", "running", "正在关闭网银浏览器")
    else:
        if auto.get("files"):
            put("import", "running", f"流水已自动入账 {auto.get('inserted', 0)} 笔，等待导出完成后处理回单")
    state["phases"] = phases
    state["browser_closed"] = closed


def reconcile(job_id, get_conn, max_files: int = 1):
    """每份文件的导入回执与台账同事务写入，重启或重复轮询不会重复创建批次。

    每次最多处理 max_files 个文件（默认 1 个），逐步推进自动入账并回报进度；
    全部处理完后把网银浏览器关掉。
    """
    with LOCK:
        state = bank_job.describe(job_id)
        if not state.get("url"):
            return state
        key = workflow_key(state["company_id"], state.get("account_id") or state.get("account_no"), state["url"])
        result_key = f"bank_sync.job.{job_id}"
        rule = bank_job.read_rule(job_id)
        terminal = state.get("state") in bank_job.TERMINAL
        current_name = ""
        with get_conn() as conn:
            try:
                progress = json.loads(_get_setting(conn, result_key, "{}"))
            except ValueError:
                progress = {}
            candidates = load_workflows(conn, key)
            initial_progress = json.dumps(progress, sort_keys=True)
            initial_candidates = json.dumps(candidates, sort_keys=True)
            files = progress.setdefault("files", {})
            if not progress.get("review_migrated_v181"):
                for item in state.get("files", []):
                    entry = files.get(item.get("id"))
                    if isinstance(entry, dict) and entry.get("review") == "回单日期缺失或超出本次同步范围，请核对后导入":
                        files.pop(item["id"], None)
                progress["review_migrated_v181"] = True
            statement_ready = any("inserted" in entry and entry.get("kind") != "receipt"
                                  for entry in files.values())
            ready = terminal or statement_ready
            pending = sorted(
                (item for item in state["files"]
                 if item.get("id") not in files and _file_eligible(state, item, ready)
                 and bank_job.file_path(job_id, item["id"]) is not None),
                key=lambda entry: entry.get("kind") == "receipt",
            )
            processed = 0
            for item in pending:
                if processed >= max_files:
                    break
                file_id = item["id"]
                source = bank_job.file_path(job_id, file_id)
                current_name = item.get("name", "")
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                conn.execute("SAVEPOINT bank_sync_file")
                try:
                    files[file_id] = import_verified(conn, state, item, source)
                except ReceiptNeedsReview as exc:
                    conn.execute("ROLLBACK TO bank_sync_file")
                    files[file_id] = {"review": str(exc)}
                except Exception:
                    conn.execute("ROLLBACK TO bank_sync_file")
                    LOGGER.exception("Automatic statement import failed for job %s", job_id)
                    files[file_id] = {"review": "自动入账失败，可在此确认导入"}
                finally:
                    conn.execute("RELEASE bank_sync_file")
                processed += 1

            has_import = any("inserted" in item and item.get("kind") != "receipt" for item in files.values())
            if rule.get("version") == 2:
                fingerprint = hashlib.sha256(json.dumps(rule, sort_keys=True).encode()).hexdigest()
                if fingerprint != progress.get("saved_rule"):
                    prev_fp = progress.get("saved_rule")
                    if prev_fp and prev_fp in candidates and not candidates[prev_fp].get("wins") \
                            and not candidates[prev_fp].get("failures"):
                        candidates.pop(prev_fp, None)
                    candidates.setdefault(fingerprint, {"rule": rule, "wins": 0, "failures": 0})
                    progress["saved_rule"] = fingerprint

            outcome = state.get("replay_outcome")
            workflow = candidates.get(state.get("workflow_id"))
            counted = progress.get("outcome")
            if workflow and not counted and outcome == "failure":
                workflow["failures"] += 1
                progress["outcome"] = "failure"
            elif workflow and counted != "success" and outcome == "success" and has_import:
                workflow["wins"] += 1
                progress["outcome"] = "success"

            remaining = [item for item in state["files"]
                         if item.get("id") not in files and _file_eligible(state, item, ready)
                         and bank_job.file_path(job_id, item["id"]) is not None]
            closed = bool(progress.get("browser_closed"))
            close_failed = bool(progress.get("browser_close_failed"))
            need_close = (terminal and state.get("state") == "finished" and not remaining
                          and not closed and not close_failed and not state.get("alive")
                          and state.get("bank") in bank_flows.BANKS)

            if json.dumps(candidates, sort_keys=True) != initial_candidates:
                _set_setting(conn, key, json.dumps({"candidates": candidates}, ensure_ascii=False))
            if json.dumps(progress, sort_keys=True) != initial_progress:
                _set_setting(conn, result_key, json.dumps(progress, ensure_ascii=False))

        if need_close:
            closed = bank_browser.shutdown_browser() if bank_browser.alive() else True
            with get_conn() as conn:
                try:
                    saved_progress = json.loads(_get_setting(conn, result_key, "{}"))
                except ValueError:
                    saved_progress = {}
                if closed:
                    saved_progress["browser_closed"] = True
                else:
                    saved_progress["browser_close_failed"] = True
                _set_setting(conn, result_key, json.dumps(saved_progress, ensure_ascii=False))
            if closed:
                progress["browser_closed"] = True
            else:
                close_failed = True

        verified = [item for item in files.values() if "inserted" in item and item.get("kind") != "receipt"]
        receipts = [item for item in files.values() if "inserted" in item and item.get("kind") == "receipt"]
        state["auto_import"] = {
            "files": len(verified),
            "inserted": sum(item["inserted"] for item in verified),
            "duplicated": sum(item["duplicated"] for item in verified),
            "receipt_files": len(receipts),
            "receipt_inserted": sum(item["inserted"] for item in receipts),
            "receipt_duplicated": sum(item["duplicated"] for item in receipts),
            "receipt_matched": sum(item["matched"] for item in receipts),
        }
        for item in state["files"]:
            if "inserted" in files.get(item["id"], {}):
                bank_job.mark_imported(job_id, item["id"])
        state["files"] = [item for item in state["files"] if "inserted" not in files.get(item["id"], {})]
        for item in state["files"]:
            item["review"] = files.get(item["id"], {}).get("review", "")
            if item["review"] and state.get("bank") == "bocd" and item.get("error") == "无法读取工作簿，请在网银重新导出 Excel":
                item["error"] = ""
        state["auto_import"]["review_files"] = sum(1 for item in state["files"] if item.get("review"))
        _, best = best_workflow(candidates)
        saved = best.get("rule", {})
        state["saved_steps"] = len(saved.get("steps", []))
        state["saved_kinds"] = sorted({kind for point in saved.get("checkpoints", []) for kind in point["kinds"]})
        state["workflow_count"] = len(candidates)
        _decorate_import_state(state, files, remaining, current_name, closed, close_failed)
        return state