"""首席执行官 —— Flask API 服务（默认端口 8878）。

端点分组：
- 页面/静态：/ （单文件 index.html）+ /assets/*
- 基础：/api/health、/api/heartbeat、/api/shutdown
- 导入：/api/import/bank、/api/import/invoice、/api/import/status、/api/import/clear
- 合同项目（v1.1.1 三合一）：/api/projects、/api/contracts、/api/project-stats
- 看板：/api/dashboard、/api/runway/what-if
- 配置：/api/config/fixed-expenses、/api/config/expense-overrides、
        /api/config/engine（回收率+安全线）、/api/config/ai、/api/config/wecom
- AI：/api/ai/chat、/api/ai/briefing、/api/ai/attribute、/api/ai/scenario
- 周报：/api/briefing/generate、/api/briefing/push
- skill 只读（守卫照发票助手 1.6.0）：/api/skill/health|info|companies|ceo-brief
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import zipfile
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from flask import Flask, jsonify, make_response, request, send_file, send_from_directory
from werkzeug.utils import secure_filename

from backend import ai_layer, analytics, briefing, document_storage, engine, importer, business_data, tax_filing
from backend.config import (
    APP_VERSION,
    SERVICE_NAME,
    bootstrap_app_data,
    get_app_home,
    get_db_path,
    get_log_path,
)

# 启动日志
logger = logging.getLogger("ceo_app")
if not logger.handlers:
    try:
        get_log_path().parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.FileHandler(get_log_path(), encoding="utf-8")],
        )
    except OSError:
        logging.basicConfig(level=logging.INFO)

SERVER_PORT = int(__import__("os").environ.get("CEO_API_PORT", "8878"))

bootstrap_app_data()
DB_PATH = str(get_db_path())

app = Flask(__name__, static_folder=None)
BUNDLE_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 数据库初始化
# ---------------------------------------------------------------------------

def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS companies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                tax_no TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY, value TEXT
            );
            CREATE TABLE IF NOT EXISTS bank_txns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                account_no TEXT, account_name TEXT,
                txn_date TEXT, txn_time TEXT,
                direction TEXT, amount REAL, balance_after REAL,
                counterparty TEXT, summary TEXT, txn_ref TEXT,
                unique_key TEXT,
                dup_flag TEXT DEFAULT '',
                project_id INTEGER,
                imported_at TEXT,
                batch_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS invoice_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                kind TEXT, inv_date TEXT, counterparty TEXT,
                amount REAL, tax REAL, project TEXT DEFAULT '',
                project_id INTEGER,
                inv_no TEXT DEFAULT '',
                unique_key TEXT,
                imported_at TEXT,
                batch_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                file_name TEXT, kind TEXT,
                raw_rows INTEGER DEFAULT 0,
                inserted INTEGER DEFAULT 0,
                duplicated INTEGER DEFAULT 0,
                updated INTEGER DEFAULT 0,
                suspicious INTEGER DEFAULT 0,
                warnings_json TEXT DEFAULT '[]',
                imported_at TEXT
            );
            CREATE TABLE IF NOT EXISTS fixed_expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                name TEXT, monthly_amount REAL, note TEXT DEFAULT '',
                day_of_month INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS expense_overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                month TEXT, amount REAL, note TEXT DEFAULT '',
                expense_date TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT
            );
            CREATE TABLE IF NOT EXISTS counterparty_aliases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                alias TEXT NOT NULL,
                canonical TEXT NOT NULL,
                created_at TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS ai_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT, content TEXT, created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS briefings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                week_key TEXT, content TEXT, mode TEXT, created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                name TEXT NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS contracts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER DEFAULT 1,
                contract_no TEXT DEFAULT '',
                name TEXT NOT NULL,
                direction TEXT DEFAULT 'sell',
                counterparty TEXT DEFAULT '',
                total_amount REAL DEFAULT 0,
                sign_date TEXT DEFAULT '',
                period_start TEXT DEFAULT '',
                period_end TEXT DEFAULT '',
                status TEXT DEFAULT 'active',
                project_id INTEGER,
                notes TEXT DEFAULT '',
                unique_key TEXT DEFAULT '',
                created_at TEXT,
                updated_at TEXT
            );
            """
        )
        # 公司管理（照发票助手）：至少保留一个公司；默认公司 id=1
        if not conn.execute("SELECT 1 FROM companies LIMIT 1").fetchone():
            conn.execute(
                "INSERT INTO companies (name, note, created_at) VALUES (?, '', ?)",
                ("默认公司", datetime.now().isoformat(timespec="seconds")),
            )
        # 旧库迁移：累积存储/多公司/税号新增列（已存在则跳过）
        for table, col, ddl in [
            ("companies", "tax_no", "ALTER TABLE companies ADD COLUMN tax_no TEXT DEFAULT ''"),
            ("bank_txns", "dup_flag", "ALTER TABLE bank_txns ADD COLUMN dup_flag TEXT DEFAULT ''"),
            ("bank_txns", "imported_at", "ALTER TABLE bank_txns ADD COLUMN imported_at TEXT"),
            ("bank_txns", "batch_id", "ALTER TABLE bank_txns ADD COLUMN batch_id INTEGER"),
            ("invoice_rows", "imported_at", "ALTER TABLE invoice_rows ADD COLUMN imported_at TEXT"),
            ("invoice_rows", "batch_id", "ALTER TABLE invoice_rows ADD COLUMN batch_id INTEGER"),
            ("invoice_rows", "inv_no", "ALTER TABLE invoice_rows ADD COLUMN inv_no TEXT DEFAULT ''"),
            ("bank_txns", "company_id", "ALTER TABLE bank_txns ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("invoice_rows", "company_id", "ALTER TABLE invoice_rows ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("import_batches", "company_id", "ALTER TABLE import_batches ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("fixed_expenses", "company_id", "ALTER TABLE fixed_expenses ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("fixed_expenses", "day_of_month", "ALTER TABLE fixed_expenses ADD COLUMN day_of_month INTEGER DEFAULT 0"),
            ("expense_overrides", "company_id", "ALTER TABLE expense_overrides ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("expense_overrides", "expense_date", "ALTER TABLE expense_overrides ADD COLUMN expense_date TEXT DEFAULT ''"),
            ("briefings", "company_id", "ALTER TABLE briefings ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("counterparty_aliases", "company_id", "ALTER TABLE counterparty_aliases ADD COLUMN company_id INTEGER DEFAULT 1"),
            ("bank_txns", "project_id", "ALTER TABLE bank_txns ADD COLUMN project_id INTEGER"),
            ("invoice_rows", "project_id", "ALTER TABLE invoice_rows ADD COLUMN project_id INTEGER"),
            ("contracts", "unique_key", "ALTER TABLE contracts ADD COLUMN unique_key TEXT DEFAULT ''"),
        ]:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if cols and col not in cols:
                conn.execute(ddl)
        # 唯一索引（旧库若有重复数据则不建，去重仍由应用层保证）
        for ddl in [
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bank_txns_unique ON bank_txns(company_id, unique_key)",
            "CREATE INDEX IF NOT EXISTS idx_bank_txns_date ON bank_txns(txn_date)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_invoice_rows_unique ON invoice_rows(company_id, unique_key)",
            "CREATE INDEX IF NOT EXISTS idx_invoice_rows_date ON invoice_rows(inv_date)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cp_alias_unique ON counterparty_aliases(company_id, alias)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_unique ON projects(company_id, name)",
            "CREATE INDEX IF NOT EXISTS idx_contracts_company ON contracts(company_id)",
            "CREATE INDEX IF NOT EXISTS idx_contracts_project ON contracts(project_id)",
            "CREATE INDEX IF NOT EXISTS idx_bank_txns_project ON bank_txns(project_id)",
            "CREATE INDEX IF NOT EXISTS idx_invoice_rows_project ON invoice_rows(project_id)",
            "CREATE INDEX IF NOT EXISTS idx_contracts_unique ON contracts(company_id, unique_key)",
        ]:
            try:
                conn.execute(ddl)
            except sqlite3.IntegrityError:
                logger.warning("建唯一索引失败（历史数据存在重复 unique_key），去重仍由应用层保证")
        business_data.init_schema(conn)
        # v1.2.4 税务申报表（吸纳自小河狸发票助手）；v1.4.6 对齐 2.7.1：台账化（申报表种类 + 表单）
        tax_filing.ensure_schema(conn)
        tax_filing.rebuild_declarations(conn)
        if not conn.execute("SELECT 1 FROM settings WHERE key='batch_attribution_v120'").fetchone():
            from .batch_maintenance import backfill_document_batches
            backfill_document_batches(conn)
            conn.execute("INSERT INTO settings(key,value) VALUES('batch_attribution_v120','1')")
        if not conn.execute("SELECT 1 FROM settings WHERE key='invoice_number_recovery_v119'").fetchone():
            recovered = importer.recover_archived_invoice_numbers(conn, get_app_home() / 'data')
            conn.execute("INSERT INTO settings(key,value) VALUES('invoice_number_recovery_v119',?)", (str(recovered),))
        if not conn.execute("SELECT 1 FROM settings WHERE key='invoice_number_recovery_v120'").fetchone():
            recovered = importer.recover_archived_invoice_numbers(conn, get_app_home() / 'data', keep_line_numbers=True)
            conn.execute("INSERT INTO settings(key,value) VALUES('invoice_number_recovery_v120',?)", (str(recovered),))
        if not conn.execute("SELECT 1 FROM settings WHERE key='invoice_number_recovery_v121'").fetchone():
            recovered = importer.recover_invoice_numbers_by_tax(conn, get_app_home() / 'data')
            conn.execute("INSERT INTO settings(key,value) VALUES('invoice_number_recovery_v121',?)", (str(recovered),))
        # v1.3.0：一次性清理历史重复原件（同一发票同格式只留最新一份）
        if not conn.execute("SELECT 1 FROM settings WHERE key='originals_dedup_v130'").fetchone():
            deduped = business_data.dedup_invoice_originals(conn)
            conn.execute("INSERT INTO settings(key,value) VALUES('originals_dedup_v130',?)", (str(deduped),))
        conn.commit()
        # 原件归档：把旧版平铺在 data/documents 根目录的文件归到 类别/公司 子目录（幂等，失败不影响启动）
        try:
            moved_stats = document_storage.migrate_flat_files(conn, get_app_home())
            if moved_stats.get("moved"):
                logger.info("原件已按类别/公司归档 %s 个（缺失 %s，未入库文件留在原地 %s）",
                            moved_stats["moved"], moved_stats.get("missing", 0), moved_stats.get("orphans", 0))
        except Exception:
            logger.exception("原件目录归类失败，文件保持原样")
    finally:
        conn.close()
    # v1.4.6：原文留存去重（一次性、幂等）与申报表台账刷新；失败不阻塞启动
    try:
        tax_filing.dedup_tax_filings(DB_PATH)
        tax_filing.sync_declarations(DB_PATH)
    except Exception:
        logger.exception("申报表台账初始化失败")


def _rebuild_legacy_invoices_once():
    """v1.2.2 一次性迁移：重建早期按明细行导入的发票批次（有源文件且未被引用才重建）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        if conn.execute("SELECT 1 FROM settings WHERE key='invoice_legacy_rebuild_v122'").fetchone():
            return
    finally:
        conn.close()
    try:
        rebuilt = importer.rebuild_legacy_invoice_batches(DB_PATH, get_app_home() / 'data')
    except Exception:
        logger.exception("历史发票批次重建失败")
        return
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('invoice_legacy_rebuild_v122',?)",
                     (str(rebuilt),))
        conn.commit()
    finally:
        conn.close()
    if rebuilt:
        logger.info("已按发票级重建 %s 个历史发票批次", rebuilt)


init_db()  # 导入即建表/迁移：无论经启动器还是直接运行本模块，旧库都能补齐新增列
_rebuild_legacy_invoices_once()


# ---------------------------------------------------------------------------
# 本地访问守卫（skill 端点用，照发票助手 1.6.0）
# ---------------------------------------------------------------------------

def is_local_request() -> bool:
    # 只看 remote_addr（客户端伪造不了）；不信任 request.host——
    # 局域网内发 Host: 127.0.0.1 即可冒充本机，导致守卫被绕过。
    remote = (request.remote_addr or "").lower()
    return remote in {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


# ---------------------------------------------------------------------------
# 基础端点
# ---------------------------------------------------------------------------

def _no_cache(resp):
    """v1.0.6：页面与图标一律不缓存。

    Edge 的 --app 窗口复用同一个 user-data-dir，旧 index.html / 旧 logo 会被 disk cache
    顶着，升级后仍然显示老界面（用户就会觉得"logo 没改成功"）。
    """
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/")
def index():
    return _no_cache(make_response(send_from_directory(BUNDLE_DIR, "index.html")))


@app.route("/assets/<path:filename>")
def assets(filename: str):
    return _no_cache(make_response(send_from_directory(BUNDLE_DIR / "assets", filename)))


@app.route("/app.ico")
def app_icon():
    return _no_cache(make_response(send_from_directory(BUNDLE_DIR, "app.ico")))


@app.route("/api/health")
def health():
    return jsonify({
        "service": SERVICE_NAME,
        "display_name": "首席执行官",
        "version": APP_VERSION,
        "port": SERVER_PORT,
        "time": datetime.now().isoformat(timespec="seconds"),
    })


@app.route("/api/shutdown", methods=["POST"])
def shutdown():
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403

    def stopper():
        time.sleep(0.3)
        import os
        os._exit(0)

    threading.Thread(target=stopper, daemon=True).start()
    return jsonify({"success": True})


# 心跳：窗口关闭后服务保持存活（周报定时任务照常跑，§8），仅保留兜底
HEARTBEAT_IDLE_EXIT_SECONDS = 0.0
_HEARTBEAT_LOCK = threading.Lock()
_HEARTBEAT_STATE = {"last_seen": 0.0}


@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    with _HEARTBEAT_LOCK:
        _HEARTBEAT_STATE["last_seen"] = time.time()
    return jsonify({"success": True})


def heartbeat_watchdog() -> None:
    while True:
        time.sleep(5)
        if HEARTBEAT_IDLE_EXIT_SECONDS <= 0:
            continue
        with _HEARTBEAT_LOCK:
            last_seen = _HEARTBEAT_STATE["last_seen"]
        if last_seen > 0 and time.time() - last_seen > HEARTBEAT_IDLE_EXIT_SECONDS:
            logger.info("长时间未收到界面心跳，本地服务自动退出。")
            import os
            os._exit(0)


def start_heartbeat_watchdog() -> None:
    threading.Thread(target=heartbeat_watchdog, daemon=True).start()


# ---------------------------------------------------------------------------
# 公司管理（照发票助手：公司下拉 + 新增/修改/删除，数据按公司隔离）
# ---------------------------------------------------------------------------

def company_id_from() -> int:
    """从 JSON、multipart 表单或 query 读取 company_id；缺失或非法时回退默认公司 1。"""
    raw = None
    if request.method in {"POST", "PUT", "DELETE"}:
        payload = request.get_json(silent=True) or {}
        raw = payload.get("company_id")
        if raw is None:
            raw = request.form.get("company_id")
    if raw is None:
        raw = request.args.get("company_id")
    try:
        return int(raw) if raw is not None else 1
    except (TypeError, ValueError):
        return 1


def company_exists(conn: sqlite3.Connection, company_id: int) -> bool:
    return conn.execute("SELECT 1 FROM companies WHERE id=?", (company_id,)).fetchone() is not None


def get_company(conn: sqlite3.Connection, company_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, name, tax_no, note FROM companies WHERE id=?", (company_id,)).fetchone()
    return dict(row) if row else None


DEFAULT_COMPANY_PLACEHOLDERS = {"默认公司", ""}


def company_ready(company: dict[str, Any] | None) -> tuple[bool, str]:
    """v1.0.3 导入前置校验：本公司必须先设置全称与税号，
    否则发票/流水的"对方"无法与本公司区分，容易把本公司当成客户或供应商。"""
    if company is None:
        return False, "公司不存在，请先到「导入」页选择或新增公司"
    if (company.get("name") or "").strip() in DEFAULT_COMPANY_PLACEHOLDERS:
        return False, "请先在「导入」页完善本公司信息：公司全称还没设置（不能叫「默认公司」）"
    tax = (company.get("tax_no") or "").strip()
    if not tax:
        return False, "请先在「导入」页填写本公司税号（统一社会信用代码），用于区分自己与客户/供应商"
    return True, ""


def require_company_ready(company_id: int) -> tuple[bool, str]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        ok, msg = company_ready(get_company(conn, company_id))
        return ok, msg
    finally:
        conn.close()


@app.route("/api/companies", methods=["GET", "POST"])
def api_companies():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            name = (payload.get("name") or "").strip()
            tax_no = (payload.get("tax_no") or "").strip()
            note = (payload.get("note") or "").strip()
            if not name:
                return jsonify({"success": False, "error": "请填写公司名称"}), 400
            now_text = datetime.now().isoformat(timespec="seconds")
            if payload.get("id"):
                if not company_exists(conn, int(payload["id"])):
                    return jsonify({"success": False, "error": "公司不存在"}), 404
                conn.execute("UPDATE companies SET name=?, tax_no=?, note=? WHERE id=?",
                             (name, tax_no, note, int(payload["id"])))
                target_id = int(payload["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO companies (name, tax_no, note, created_at) VALUES (?,?,?,?)",
                    (name, tax_no, note, now_text),
                )
                target_id = int(cur.lastrowid)
            conn.commit()
            row = conn.execute(
                "SELECT id, name, tax_no, note FROM companies WHERE id=?", (target_id,)).fetchone()
            return jsonify({"success": True, "company": dict(row)})
        rows = conn.execute(
            "SELECT id, name, tax_no, note, created_at FROM companies ORDER BY id").fetchall()
        return jsonify({"success": True, "companies": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.route("/api/companies/<int:company_id>", methods=["DELETE"])
def api_company_delete(company_id: int):
    conn = sqlite3.connect(DB_PATH)
    try:
        if not company_exists(conn, company_id):
            return jsonify({"success": False, "error": "公司不存在"}), 404
        total = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        if total <= 1:
            return jsonify({"success": False, "error": "至少保留一个公司"}), 400
        for table in ("bank_txns", "invoice_rows", "import_batches",
                      "fixed_expenses", "expense_overrides", "briefings",
                      "contracts", "projects", "counterparty_aliases", "documents", "invoice_items", "invoice_aux",
                      "business_links", "performance_nodes", "bank_accounts", "fund_categories",
                      "invoice_usage_periods", "invoice_usage_records",
                      "contract_categories", "contract_attachments", "contract_events"):
            conn.execute(f"DELETE FROM {table} WHERE company_id=?", (company_id,))
        conn.execute("DELETE FROM companies WHERE id=?", (company_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# 合同项目（v1.1.1 三合一：合同台账核心 + 项目档案；数据按公司隔离）
# ---------------------------------------------------------------------------

CONTRACT_DIRECTIONS = ("sell", "buy")    # sell=销售（收入侧）/ buy=采购（成本侧）
CONTRACT_STATUSES = ("active", "done", "terminated", "expired")


@app.route("/api/projects", methods=["GET", "POST"])
def api_projects():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            company_id = company_id_from()
            name = (payload.get("name") or "").strip()
            note = (payload.get("note") or "").strip()
            if not name:
                return jsonify({"success": False, "error": "请填写项目名称"}), 400
            now_text = datetime.now().isoformat(timespec="seconds")
            try:
                if payload.get("id"):
                    pid = int(payload["id"])
                    if not conn.execute(
                            "SELECT 1 FROM projects WHERE id=? AND company_id=?",
                            (pid, company_id)).fetchone():
                        return jsonify({"success": False, "error": "项目不存在"}), 404
                    conn.execute("UPDATE projects SET name=?, note=? WHERE id=?", (name, note, pid))
                    target_id = pid
                else:
                    cur = conn.execute(
                        "INSERT INTO projects (company_id, name, note, created_at) VALUES (?,?,?,?)",
                        (company_id, name, note, now_text),
                    )
                    target_id = int(cur.lastrowid)
                conn.commit()
            except sqlite3.IntegrityError:
                return jsonify({"success": False, "error": "本公司已有同名项目"}), 400
            row = conn.execute(
                "SELECT id, company_id, name, note FROM projects WHERE id=?", (target_id,)).fetchone()
            return jsonify({"success": True, "project": dict(row)})
        company_id = company_id_from()
        rows = conn.execute(
            "SELECT id, company_id, name, note, created_at FROM projects WHERE company_id=? ORDER BY id",
            (company_id,)).fetchall()
        return jsonify({"success": True, "projects": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.route("/api/projects/<int:project_id>", methods=["DELETE"])
def api_project_delete(project_id: int):
    conn = sqlite3.connect(DB_PATH)
    try:
        company_id = company_id_from()
        if not conn.execute("SELECT 1 FROM projects WHERE id=? AND company_id=?",
                            (project_id, company_id)).fetchone():
            return jsonify({"success": False, "error": "项目不存在"}), 404
        # 该项目下的合同回到「未挂项目」，合同本身不删
        conn.execute("UPDATE contracts SET project_id=NULL WHERE project_id=? AND company_id=?",
                     (project_id, company_id))
        conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


@app.route("/api/contracts", methods=["GET", "POST"])
def api_contracts():
    from . import contract_lifecycle as lifecycle
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            company_id = company_id_from()
            conn.execute('BEGIN IMMEDIATE')
            name = (payload.get("name") or "").strip()
            if not name:
                return jsonify({"success": False, "error": "请填写合同名称"}), 400
            direction = payload.get("direction", "sell")
            if direction not in CONTRACT_DIRECTIONS:
                return jsonify({"success": False, "error": "方向只支持 sell（销售）/ buy（采购）"}), 400
            status = payload.get("status") or "active"
            if status not in CONTRACT_STATUSES:
                return jsonify({"success": False, "error": "状态不合法"}), 400
            try:
                total_amount = round(float(payload.get("total_amount") or 0), 2)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "合同金额不是数字"}), 400
            if not __import__('math').isfinite(total_amount) or total_amount < 0:
                return jsonify({"success": False, "error": "合同金额不能为负"}), 400
            project_id = payload.get("project_id")
            project_id = int(project_id) if project_id else None
            if project_id is not None and not conn.execute(
                    "SELECT 1 FROM projects WHERE id=? AND company_id=?",
                    (project_id, company_id)).fetchone():
                return jsonify({"success": False, "error": "项目不存在，请重新选择"}), 400
            contract_no = (payload.get("contract_no") or "").strip()
            counterparty = (payload.get("counterparty") or "").strip()
            sign_date = (payload.get("sign_date") or "").strip()
            period_start = (payload.get("period_start") or "").strip()
            period_end = (payload.get("period_end") or "").strip()
            notes = (payload.get("notes") or "").strip()
            now_text = datetime.now().isoformat(timespec="seconds")
            previous = lifecycle.get_contract(conn, company_id, payload['id']) if payload.get('id') else {}
            category = payload.get('category_key', previous.get('category_key', '')) or ''
            if category and category not in lifecycle.categories(conn, company_id):
                raise ValueError('合同类别不存在')
            terms = payload.get('terms', json.loads(previous.get('terms_json') or '{}'))
            if not isinstance(terms, dict) or len(terms) > 100:
                raise ValueError('专属条款格式不正确')
            rate = payload.get('tax_rate', previous.get('tax_rate'))
            rate = business_data.clean_number(rate, '税率') if rate not in ('', None) else None
            excluded = business_data.clean_number(payload.get('non_invoice_amount', previous.get('non_invoice_amount')) or 0)
            if excluded < 0 or excluded > total_amount or rate is not None and not 0 <= rate <= 100:
                raise ValueError('请检查税率和不计开票基数金额')
            if payload.get('document_id') and not payload.get('id'):
                if conn.execute('SELECT 1 FROM contracts WHERE company_id=? AND document_id=?', (company_id, payload['document_id'])).fetchone():
                    return jsonify(success=False, error='该原件已添加为合同，请到合同台账编辑'), 400
            if payload.get("id"):
                cid = int(payload["id"])
                if lifecycle.has_effective_event(conn, company_id, cid) and total_amount != previous['total_amount']:
                    raise ValueError('已有生效变更或结算，请登记新的变更或结算调整金额')
                if not conn.execute("SELECT 1 FROM contracts WHERE id=? AND company_id=?",
                                    (cid, company_id)).fetchone():
                    return jsonify({"success": False, "error": "合同不存在"}), 404
                linked = conn.execute('SELECT relation,SUM(amount) FROM business_links WHERE company_id=? AND left_id=? AND relation IN ("contract_invoice","contract_bank") GROUP BY relation', (company_id, cid)).fetchall()
                if any(row[1] > total_amount + .001 for row in linked):
                    return jsonify(success=False, error='合同金额小于已匹配金额，请先调整履约匹配'), 400
                if linked:
                    previous = conn.execute('SELECT direction FROM contracts WHERE id=?', (cid,)).fetchone()
                    if previous[0] != direction:
                        return jsonify(success=False, error='已匹配合同更改收付方向前，请先解除关联'), 400
                conn.execute(
                    "UPDATE contracts SET contract_no=?, name=?, direction=?, counterparty=?,"
                    " total_amount=?, sign_date=?, period_start=?, period_end=?, status=?,"
                    " project_id=?, notes=?, updated_at=? WHERE id=?",
                    (contract_no, name, direction, counterparty, total_amount, sign_date,
                     period_start, period_end, status, project_id, notes, now_text, cid))
                target_id = cid
            else:
                cur = conn.execute(
                    "INSERT INTO contracts (company_id, contract_no, name, direction, counterparty,"
                    " total_amount, sign_date, period_start, period_end, status, project_id, notes,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (company_id, contract_no, name, direction, counterparty, total_amount,
                     sign_date, period_start, period_end, status, project_id, notes,
                     now_text, now_text))
                target_id = int(cur.lastrowid)
            if payload.get('document_id'):
                document_id = int(payload['document_id'])
                doc = conn.execute('SELECT * FROM documents WHERE id=? AND company_id=? AND kind="contract"', (document_id, company_id)).fetchone()
                if not doc:
                    return jsonify(success=False, error='合同原件不存在'), 400
                conn.execute('UPDATE contracts SET document_id=? WHERE id=?', (document_id, target_id))
                if not payload.get('id'):
                    batch = importer._new_batch(conn, company_id, 'contract', doc['file_name'])
                    importer._finish_batch(conn, batch, raw_rows=1, inserted=1, duplicated=0, updated=0, suspicious=0, warnings=[])
                    conn.execute('UPDATE contracts SET batch_id=? WHERE id=? AND company_id=?', (batch, target_id, company_id))
                    conn.execute('UPDATE documents SET import_batch_id=? WHERE id=? AND company_id=?', (batch, document_id, company_id))
                elif payload.get('replacement_batch_id'):
                    batch = int(payload['replacement_batch_id'])
                    if previous.get('batch_id') != batch:
                        raise ValueError('所选合同与导入批次不一致')
                    importer.replace_batch(conn, company_id, 'contract', batch, doc['file_name'])
                    importer._finish_batch(conn, batch, raw_rows=1, inserted=0, duplicated=0, updated=1, suspicious=0, warnings=[])
                    conn.execute('UPDATE documents SET import_batch_id=? WHERE id=? AND company_id=?', (batch, document_id, company_id))
            conn.execute('''UPDATE contracts SET category_key=?,terms_json=?,product=?,counterparty_tax=?,tax_rate=?,
                non_invoice_amount=?,base_amount=? WHERE company_id=? AND id=?''',
                (category, json.dumps(terms, ensure_ascii=False), str(payload.get('product', previous.get('product','')) or '').strip(),
                 str(payload.get('counterparty_tax', previous.get('counterparty_tax','')) or '').strip(), rate, excluded,
                 previous.get('base_amount') if lifecycle.has_effective_event(conn, company_id, target_id) else total_amount,
                 company_id, target_id))
            lifecycle.attach(conn, company_id, target_id, payload.get('attachment_ids', []))
            if 'payment_plan' in payload:
                contract = lifecycle.get_contract(conn, company_id, target_id)
                lifecycle.replace_payment_plan(conn, company_id, contract, payload['payment_plan'])
            conn.commit()
            row = conn.execute("SELECT * FROM contracts WHERE id=?", (target_id,)).fetchone()
            return jsonify({"success": True, "contract": dict(row)})
        # 台账列表：方向/状态/项目/关键词筛选；分页展示（与银行流水、发票台账一致）
        # export=1：导出当前筛选下全部合同（不分页），并带上原件路径
        export = request.args.get("export") in {"1", "true"}
        page = _page_int(request.args.get("page"), 1)
        page_size = min(200, max(10, _page_int(request.args.get("page_size"), 50)))
        company_id = company_id_from()
        where = ["company_id=?"]
        params: list[Any] = [company_id]
        if request.args.get('category_key'):
            where.append('category_key=?')
            params.append(request.args['category_key'])
        direction = request.args.get("direction") or ""
        if direction in CONTRACT_DIRECTIONS:
            where.append("direction=?")
            params.append(direction)
        status = request.args.get("status") or ""
        if status in CONTRACT_STATUSES:
            where.append("status=?")
            params.append(status)
        project_q = (request.args.get("project_id") or "").strip()
        if project_q == "none":
            where.append("project_id IS NULL")
        elif project_q:
            try:
                where.append("project_id=?")
                params.append(int(project_q))
            except ValueError:
                pass
        keyword = (request.args.get("keyword") or "").strip()
        if keyword:
            where.append("(name LIKE ? OR contract_no LIKE ? OR counterparty LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like, like, like])
        where_sql = " AND ".join(where)
        limit_sql = "" if export else " LIMIT ? OFFSET ?"
        query_params: list[Any] = [*params] if export else [*params, page_size, (page - 1) * page_size]
        rows = conn.execute(
            "SELECT contracts.*,"
            " (SELECT d.file_name FROM documents d WHERE d.id=contracts.document_id AND d.company_id=contracts.company_id) AS document_file_name,"
            " (SELECT d.stored_name FROM documents d WHERE d.id=contracts.document_id AND d.company_id=contracts.company_id) AS document_stored_name"
            f" FROM contracts WHERE {where_sql} ORDER BY sign_date DESC, id DESC{limit_sql}",
            query_params,
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM contracts WHERE {where_sql}", params).fetchone()[0]
        labels = lifecycle.categories(conn, company_id)
        contracts = []
        for r in rows:
            item = dict(r)
            item["category_name"] = labels.get(r["category_key"], {}).get("name", "")
            stored_name = item.pop("document_stored_name", None)
            if export:
                # 原件就保存在本机 data/documents 下，导出只指示位置，不复制文件
                try:
                    item["document_path"] = str(document_storage.resolve(get_app_home(), stored_name)) if stored_name else ""
                except ValueError:
                    item["document_path"] = ""
            else:
                item.pop("document_file_name", None)
            contracts.append(item)
        return jsonify({"success": True, "contracts": contracts, "total": total,
                        "page": page, "page_size": page_size})
    except ValueError as exc:
        return jsonify(success=False, error=str(exc)), 400
    finally:
        conn.close()


@app.route("/api/contracts/<int:contract_id>", methods=["DELETE"])
def api_contract_delete(contract_id: int):
    conn = sqlite3.connect(DB_PATH)
    try:
        company_id = company_id_from()
        conn.execute('BEGIN IMMEDIATE')
        if not conn.execute("SELECT 1 FROM contracts WHERE id=? AND company_id=?",
                            (contract_id, company_id)).fetchone():
            return jsonify({"success": False, "error": "合同不存在"}), 404
        conn.execute("DELETE FROM contracts WHERE id=? AND company_id=?", (contract_id, company_id))
        for table in ('contract_events', 'contract_attachments'):
            conn.execute(f'DELETE FROM {table} WHERE company_id=? AND contract_id=?', (company_id, contract_id))
        conn.execute('DELETE FROM performance_nodes WHERE company_id=? AND contract_id=?', (company_id, contract_id))
        conn.execute('DELETE FROM business_links WHERE company_id=? AND relation IN ("contract_invoice","contract_bank") AND left_id=?', (company_id, contract_id))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


@app.route("/api/contracts/<int:contract_id>/status", methods=["POST"])
def api_contract_status(contract_id: int):
    payload = request.get_json(silent=True) or {}
    status = payload.get("status") or ""
    if status not in CONTRACT_STATUSES:
        return jsonify({"success": False, "error": "状态不合法（active/done/terminated/expired）"}), 400
    conn = sqlite3.connect(DB_PATH)
    try:
        company_id = company_id_from()
        if not conn.execute("SELECT 1 FROM contracts WHERE id=? AND company_id=?",
                            (contract_id, company_id)).fetchone():
            return jsonify({"success": False, "error": "合同不存在"}), 404
        conn.execute("UPDATE contracts SET status=?, updated_at=? WHERE id=?",
                     (status, datetime.now().isoformat(timespec="seconds"), contract_id))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


@app.route("/api/project-stats")
def api_project_stats():
    company_id = company_id_from()
    project = (request.args.get("project") or "").strip()
    try:
        data = engine.build_project_stats(DB_PATH, company_id, project_name=project or None)
        data["company_id"] = company_id
        return jsonify({"success": True, "stats": data})
    except Exception as exc:
        logger.exception("项目盈亏统计失败")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/ledger/invoice/update-project", methods=["POST"])
def api_invoice_update_project():
    """v1.1.2 手工挂项目：设置/清空单张发票的项目归属（项目名对不上时的兜底）。"""
    payload = request.get_json(silent=True) or {}
    company_id = company_id_from()
    row_id = payload.get("id")
    if not row_id:
        return jsonify({"success": False, "error": "缺少发票行 id"}), 400
    project_id = payload.get("project_id")
    project_id = int(project_id) if project_id else None
    conn = sqlite3.connect(DB_PATH)
    try:
        if project_id is not None and not conn.execute(
                "SELECT 1 FROM projects WHERE id=? AND company_id=?",
                (project_id, company_id)).fetchone():
            return jsonify({"success": False, "error": "项目不存在，请重新选择"}), 400
        cur = conn.execute(
            "UPDATE invoice_rows SET project_id=? WHERE id=? AND company_id=?",
            (project_id, int(row_id), company_id))
        if cur.rowcount == 0:
            return jsonify({"success": False, "error": "发票行不存在"}), 404
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


@app.route("/api/ledger/bank/update-project", methods=["POST"])
def api_bank_update_project():
    """v1.1.2 手工挂项目：设置/清空单笔流水的项目归属（手工归属优先于发票自动匹配）。"""
    payload = request.get_json(silent=True) or {}
    company_id = company_id_from()
    row_id = payload.get("id")
    if not row_id:
        return jsonify({"success": False, "error": "缺少流水行 id"}), 400
    project_id = payload.get("project_id")
    project_id = int(project_id) if project_id else None
    conn = sqlite3.connect(DB_PATH)
    try:
        if project_id is not None and not conn.execute(
                "SELECT 1 FROM projects WHERE id=? AND company_id=?",
                (project_id, company_id)).fetchone():
            return jsonify({"success": False, "error": "项目不存在，请重新选择"}), 400
        cur = conn.execute(
            "UPDATE bank_txns SET project_id=? WHERE id=? AND company_id=?",
            (project_id, int(row_id), company_id))
        if cur.rowcount == 0:
            return jsonify({"success": False, "error": "流水行不存在"}), 404
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# 导入端点（导入即解析，§3.5；数据按公司隔离）
# ---------------------------------------------------------------------------

@app.route("/api/import/bank", methods=["POST"])
def api_import_bank():
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"success": False, "error": "缺少文件"}), 400
    company_id = company_id_from()
    ok, msg = require_company_ready(company_id)  # v1.0.3：先建公司（全称+税号）再导入
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    save_path = _saved_upload_path("bank", file.filename)
    file.save(str(save_path))
    try:
        project = _import_project(company_id)
        summary = importer.import_bank_file(Path(DB_PATH), save_path, company_id, request.form.get('account_no', ''),
                                            project[0] if project else None)
        from .business_api import relink_receipts
        relink_receipts(DB_PATH, company_id)
    except Exception as exc:
        logger.exception("银行流水导入失败")
        return jsonify({"success": False, "error": str(exc)}), 400
    summary["source"] = file.filename
    _restore_batch_filename(summary, company_id, file.filename, save_path,
                            {'account_no': request.form.get('account_no', ''), 'project_id': project[0] if project else None})
    summary["company_id"] = company_id
    return jsonify({"success": True, "summary": summary})


@app.route("/api/import/invoice", methods=["POST"])
def api_import_invoice():
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"success": False, "error": "缺少文件"}), 400
    kind = (request.form.get("kind") or "").strip().lower()
    if kind not in {"issue", "receive", "certified", ""}:
        return jsonify({"success": False, "error": f"未知发票方向：{kind}"}), 400
    company_id = company_id_from()
    ok, msg = require_company_ready(company_id)  # v1.0.3：先建公司（全称+税号）再导入
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    save_path = _saved_upload_path("invoice", file.filename)
    file.save(str(save_path))
    try:
        if kind == 'certified':
            from .invoice_usage import import_certified
            summary = import_certified(DB_PATH, save_path, company_id, file.filename)
        else:
            project = _import_project(company_id)
            summary = importer.import_invoice_file(Path(DB_PATH), save_path, default_kind=kind or None,
                                                   company_id=company_id, default_project=project[1] if project else '')
    except Exception as exc:
        logger.exception("发票明细导入失败")
        return jsonify({"success": False, "error": str(exc)}), 400
    summary["source"] = file.filename
    options = None if kind == 'certified' else {'kind':kind, 'project_id':project[0] if project else None}
    _restore_batch_filename(summary, company_id, file.filename, save_path, options)
    summary["company_id"] = company_id
    return jsonify({"success": True, "summary": summary})


def _import_project(company_id):
    project_id = request.form.get('project_id')
    if project_id:
        with sqlite3.connect(DB_PATH) as conn:
            project = conn.execute('SELECT id,name FROM projects WHERE company_id=? AND id=?', (company_id, project_id)).fetchone()
        if not project:
            raise ValueError('所选项目不存在')
        return project
    return None


def _restore_batch_filename(summary, company_id, filename, path, options=None):
    if summary.get('batch_id'):
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute('''UPDATE import_batches SET file_name=?,stored_name=?,import_options=COALESCE(?,import_options)
                WHERE id=? AND company_id=?''', (filename, path.name, json.dumps(options) if options is not None else None,
                                                  summary['batch_id'], company_id))


def _saved_upload_path(kind: str, filename: str) -> Path:
    """原始上传文件落盘路径。v1.1.2 修正：secure_filename 会把中文文件名剥成只剩
    'xlsx'（连点号都没了），保存出来的文件没有扩展名、解析器拒收——先留原扩展名，
    主体再做安全化，全空时回退 kind 占位。"""
    suffix = Path(filename or "").suffix.lower()
    stem = secure_filename(Path(filename or "").stem) or kind
    return get_app_home() / "data" / f"{kind}_{__import__('uuid').uuid4().hex}_{stem}{suffix or ('.xlsx' if kind == 'contract' else '')}"


@app.route("/api/import/contract", methods=["POST"])
def api_import_contract():
    """v1.1.2 合同清单 Excel 导入（镜像发票导入；项目名自动归并/自动建项目）。"""
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"success": False, "error": "缺少文件"}), 400
    company_id = company_id_from()
    ok, msg = require_company_ready(company_id)
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    save_path = _saved_upload_path("contract", file.filename)
    file.save(str(save_path))
    try:
        summary = importer.import_contracts_file(Path(DB_PATH), save_path, company_id=company_id)
    except Exception as exc:
        logger.exception("合同清单导入失败")
        return jsonify({"success": False, "error": str(exc)}), 400
    summary["source"] = file.filename
    _restore_batch_filename(summary, company_id, file.filename, save_path)
    summary["company_id"] = company_id
    return jsonify({"success": True, "summary": summary})


@app.route("/api/import/contract-template")
def api_contract_template():
    """v1.1.2 下载合同导入模板（表头 + 2 行示例 + 填表说明页）。"""
    from io import BytesIO

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "合同清单"
    headers = ["合同名称", "合同编号", "方向(销售/采购)", "对方单位", "合同金额",
               "签订日期", "履行开始", "履行结束", "状态", "项目名称", "备注"]
    ws.append(headers)
    ws.append(["某某大厦幕墙工程合同", "HT-2026-001", "销售", "某某建设集团有限公司",
               1200000, "2026-01-15", "2026-02-01", "2026-12-31", "履行中", "某某大厦项目", "含税总价"])
    ws.append(["某某大厦幕墙工程分包合同", "HT-2026-002", "采购", "某某幕墙材料有限公司",
               450000, "2026-01-20", "2026-02-01", "2026-12-31", "履行中", "某某大厦项目", ""])
    ws.append(["零星采购协议", "", "采购", "某某五金商行", 8600, "2026-03-05", "", "", "", "", "无编号示例"])
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["D"].width = 24
    ws.column_dimensions["E"].width = 12
    tips = wb.create_sheet("填表说明")
    tips_rows = [
        ["列", "说明"],
        ["合同名称 / 合同金额", "必填；金额为含税总价（数字，不要带单位）"],
        ["合同编号", "选填；有编号时以编号判重（同编号再次导入=更新）"],
        ["方向", "销售=我方收款 / 采购=我方付款；留空默认销售"],
        ["状态", "履行中 / 已完成 / 已到期 / 已终止；留空默认履行中"],
        ["项目名称", "会自动归到同名项目；项目不存在时自动创建"],
        ["日期列", "支持 2026-01-15、2026/1/15、2026年1月15日 等写法"],
        ["判重规则", "无编号时按 名称+对方+金额+签订日期 判重，重复导入自动更新"],
    ]
    for row in tips_rows:
        tips.append(row)
    tips.column_dimensions["A"].width = 22
    tips.column_dimensions["B"].width = 60
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = "attachment; filename=contract_template.xlsx"
    return resp


@app.route("/api/import/status")
def api_import_status():
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        bank_total = conn.execute(
            "SELECT COUNT(*) FROM bank_txns WHERE company_id=?", (company_id,)).fetchone()[0]
        bank_last = conn.execute(
            "SELECT MAX(imported_at), MAX(txn_date) FROM bank_txns WHERE company_id=?",
            (company_id,)).fetchone()
        accounts = conn.execute(
            "SELECT account_no, MAX(account_name) AS account_name, COUNT(*) AS txn_count,"
            " MIN(txn_date) AS first_date, MAX(txn_date) AS last_date"
            " FROM bank_txns WHERE company_id=? GROUP BY account_no ORDER BY account_no",
            (company_id,),
        ).fetchall()
        issue_count = conn.execute(
            "SELECT COUNT(*) FROM invoice_rows WHERE company_id=? AND kind='issue'",
            (company_id,)).fetchone()[0]
        receive_count = conn.execute(
            "SELECT COUNT(*) FROM invoice_rows WHERE company_id=? AND kind='receive'",
            (company_id,)).fetchone()[0]
        inv_last = conn.execute(
            "SELECT MAX(imported_at), MAX(inv_date) FROM invoice_rows WHERE company_id=?",
            (company_id,)).fetchone()
        suspicious = conn.execute(
            "SELECT COUNT(*) FROM bank_txns WHERE company_id=? AND dup_flag='疑似重复'",
            (company_id,)).fetchone()[0]
        contract_total = conn.execute(
            "SELECT COUNT(*) FROM contracts WHERE company_id=?", (company_id,)).fetchone()[0]
        contract_last = conn.execute(
            "SELECT MAX(imported_at) FROM import_batches WHERE company_id=? AND kind='contract'",
            (company_id,)).fetchone()
    finally:
        conn.close()
    return jsonify({
        "success": True, "company_id": company_id,
        "bank": {
            "txn_count": bank_total,
            "last_imported_at": bank_last[0] or "",
            "last_txn_date": bank_last[1] or "",
            "suspicious": suspicious,
            "accounts": [dict(a) for a in accounts],
        },
        "invoice": {
            "issue": {"count": issue_count},
            "receive": {"count": receive_count},
            "last_imported_at": inv_last[0] or "",
            "last_inv_date": inv_last[1] or "",
        },
        "contract": {
            "count": contract_total,
            "last_imported_at": contract_last[0] or "",
        },
    })


@app.route("/api/import/batches")
def api_import_batches():
    """导入批次历史（数据导入页"最近导入"）。按公司隔离。"""
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    from .batch_maintenance import describe
    try:
        rows = conn.execute(
            "SELECT id, file_name, kind, raw_rows, inserted, duplicated, updated, suspicious,"
            " warnings_json, imported_at,import_options FROM import_batches WHERE company_id=?"
            " ORDER BY id DESC LIMIT 50",
            (company_id,),
        ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item['maintenance'] = describe(conn, company_id, item)
            item.pop('import_options', None)
            try:
                item["warnings"] = json.loads(item.pop("warnings_json") or "[]")
            except ValueError:
                item["warnings"] = []
            result.append(item)
    finally:
        conn.close()
    return jsonify({"success": True, "batches": result})


@app.route('/api/import/batches/<int:batch_id>', methods=['POST', 'DELETE'])
def api_maintain_import_batch(batch_id):
    from . import batch_maintenance, invoice_usage

    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if request.method == 'DELETE':
            conn.execute('BEGIN IMMEDIATE')
        batch = batch_maintenance.get_batch(conn, company_id, batch_id)
        mode = batch_maintenance.describe(conn, company_id, batch)
        if request.method == 'DELETE':
            batch_maintenance.delete_batch(conn, company_id, batch)
            conn.commit()
            return jsonify(success=True)
        if mode not in {'bank', 'invoice', 'certified', 'contract'}:
            raise ValueError('请使用此批次对应的单据更新入口')
        file = request.files.get('file')
        suffix = Path(file.filename or '').suffix.lower() if file else ''
        if suffix not in {'.xlsx', '.xls', '.xlsm'} and not (mode == 'bank' and suffix == '.csv'):
            raise ValueError('请选择与该批次同类型的表格文件')
        options = json.loads(batch['import_options'] or '{}')
        table = batch_maintenance.LEDGERS.get(mode)
        if table and not options.get('project_id'):
            original = conn.execute(f'SELECT DISTINCT project_id FROM {table} WHERE company_id=? AND batch_id=?',
                                    (company_id, batch_id)).fetchall()
            if len(original) == 1:
                options['project_id'] = original[0][0]
        project = conn.execute('SELECT id,name FROM projects WHERE company_id=? AND id=?',
                               (company_id, options.get('project_id'))).fetchone()
        if mode == 'bank' and not options.get('account_no'):
            accounts = conn.execute('SELECT DISTINCT account_no FROM bank_txns WHERE company_id=? AND batch_id=?',
                                    (company_id, batch_id)).fetchall()
            if len(accounts) == 1:
                options['account_no'] = accounts[0][0]
        if mode == 'invoice' and not options.get('kind'):
            kinds = conn.execute('SELECT DISTINCT kind FROM invoice_rows WHERE company_id=? AND batch_id=?',
                                 (company_id, batch_id)).fetchall()
            if len(kinds) == 1:
                options['kind'] = kinds[0][0]
        save_path = _saved_upload_path(mode, file.filename)
        file.save(str(save_path))
        try:
            if mode == 'bank':
                result = importer.import_bank_file(Path(DB_PATH), save_path, company_id, options.get('account_no', ''),
                                                   project[0] if project else None, batch_id)
            elif mode == 'invoice':
                result = importer.import_invoice_file(Path(DB_PATH), save_path, options.get('kind'), company_id,
                                                      project[1] if project else '', batch_id)
            elif mode == 'contract':
                result = importer.import_contracts_file(Path(DB_PATH), save_path, company_id, batch_id)
            else:
                result = invoice_usage.import_certified(DB_PATH, save_path, company_id, file.filename, batch_id)
        except Exception:
            save_path.unlink(missing_ok=True)
            raise
        _restore_batch_filename(result, company_id, file.filename, save_path, None if mode == 'certified' else options)
        if mode == 'bank':
            from .business_api import relink_receipts
            relink_receipts(DB_PATH, company_id)
        return jsonify(success=True, summary=result)
    except (ValueError, OSError, KeyError, zipfile.BadZipFile) as exc:
        return jsonify(success=False, error=str(exc)), 400
    finally:
        conn.close()


@app.route("/api/import/clear", methods=["POST"])
def api_import_clear():
    """手动清空（数据源管理用）。仅清本公司数据。"""
    payload = request.get_json(silent=True) or {}
    kind = payload.get("kind", "")
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    try:
        if kind in {"bank", "all"}:
            conn.execute("DELETE FROM bank_txns WHERE company_id=?", (company_id,))
        if kind in {"invoice", "all"}:
            conn.execute("DELETE FROM invoice_rows WHERE company_id=?", (company_id,))
        if kind in {"contract", "all"}:
            conn.execute("DELETE FROM contracts WHERE company_id=?", (company_id,))
        if kind in {"invoice", "all"}:
            for table in ('invoice_items', 'invoice_aux', 'invoice_usage_records', 'invoice_usage_periods'):
                conn.execute(f'DELETE FROM {table} WHERE company_id=?', (company_id,))
            conn.execute('UPDATE documents SET invoice_id=NULL WHERE company_id=?', (company_id,))
            conn.execute('DELETE FROM business_links WHERE company_id=? AND relation IN ("contract_invoice","invoice_bank")', (company_id,))
        if kind in {"bank", "all"}:
            conn.execute('UPDATE documents SET bank_id=NULL WHERE company_id=?', (company_id,))
            conn.execute('DELETE FROM business_links WHERE company_id=? AND relation IN ("contract_bank","invoice_bank")', (company_id,))
        if kind in {"contract", "all"}:
            conn.execute('DELETE FROM performance_nodes WHERE company_id=?', (company_id,))
            for table in ('contract_events', 'contract_attachments'):
                conn.execute(f'DELETE FROM {table} WHERE company_id=?', (company_id,))
            conn.execute('DELETE FROM business_links WHERE company_id=? AND relation IN ("contract_bank","contract_invoice")', (company_id,))
        if kind == "all":
            conn.execute("DELETE FROM import_batches WHERE company_id=?", (company_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# 台账（长期累积业务数据的展示页，参考资金助手日记账/发票助手台账）
# ---------------------------------------------------------------------------

@app.route("/api/bank/accounts", methods=["GET", "POST"])
def api_bank_accounts():
    """v1.0.8 银行账户：列出已导入的账户并支持改名。

    网银文件里有时找不到"本方账号"（或工作表名被当成账号），
    导入时只能用工作表名占位。这里让用户把名字改成真实账户名。
    """
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH, timeout=20)
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            account_no = (payload.get("account_no") or "").strip()
            account_name = (payload.get("account_name") or "").strip()
            if not account_no:
                return jsonify({"success": False, "error": "缺少账户标识"}), 400
            if not account_name:
                return jsonify({"success": False, "error": "账户名不能为空"}), 400
            old_no = str(payload.get('old_account_no', account_no)).strip()
            conn.execute('BEGIN IMMEDIATE')
            if old_no != account_no:
                if not old_no or not conn.execute('''SELECT account_no FROM bank_accounts WHERE company_id=? AND account_no=?
                    UNION SELECT account_no FROM bank_txns WHERE company_id=? AND account_no=?''',
                    (company_id, old_no, company_id, old_no)).fetchone():
                    return jsonify(success=False, error='原账户不存在'), 404
                present = conn.execute('''SELECT account_no FROM bank_accounts WHERE company_id=? AND account_no=?
                    UNION SELECT account_no FROM bank_txns WHERE company_id=? AND account_no=?''',
                    (company_id, account_no, company_id, account_no)).fetchone()
                if present:
                    return jsonify(success=False, error='账号已存在'), 409
                conn.execute('''UPDATE bank_txns SET account_no=?, unique_key=CASE
                    WHEN unique_key LIKE 'ref:%' THEN 'ref:' || ? || ':' || substr(unique_key,?)
                    WHEN unique_key LIKE 'mix:%' THEN 'mix:' || ? || ':' || substr(unique_key,?)
                    ELSE unique_key END WHERE company_id=? AND account_no=?''',
                    (account_no, account_no, len(old_no) + 6, account_no, len(old_no) + 6, company_id, old_no))
                conn.execute('DELETE FROM bank_accounts WHERE company_id=? AND account_no=?', (company_id, old_no))
            conn.execute('''INSERT INTO bank_accounts(company_id,account_no,account_name) VALUES(?,?,?)
                ON CONFLICT(company_id,account_no) DO UPDATE SET account_name=excluded.account_name''',
                (company_id, account_no, account_name))
            conn.execute('UPDATE bank_txns SET account_name=? WHERE company_id=? AND account_no=?',
                         (account_name, company_id, account_no))
            conn.commit()
        rows = conn.execute(
            """WITH imported AS (
                SELECT account_no, MAX(account_name) AS name, MAX(bank_name) AS bank_name, COUNT(*) AS cnt,
                MIN(txn_date) AS first_date, MAX(txn_date) AS last_date FROM bank_txns WHERE company_id=? GROUP BY account_no
            ), all_accounts AS (
                SELECT account_no FROM imported UNION SELECT account_no FROM bank_accounts WHERE company_id=?
            ) SELECT a.account_no, COALESCE(b.account_name,NULLIF(i.name,''),i.bank_name), i.cnt, i.first_date, i.last_date
              FROM all_accounts a LEFT JOIN imported i USING(account_no)
              LEFT JOIN bank_accounts b ON b.account_no=a.account_no AND b.company_id=? ORDER BY a.account_no""",
            (company_id, company_id, company_id),
        ).fetchall()
        accounts = [{
            "account_no": r[0] or "",
            # 旧数据没存账户名时，用"未识别-XX"里的 XX 兜底，列表不至于空着
            "account_name": (r[1] or "").strip() or (
                (r[0] or "").split("未识别-", 1)[1] if (r[0] or "").startswith("未识别-") else ""),
            "count": int(r[2] or 0),
            "first_date": r[3] or "",
            "last_date": r[4] or "",
            "unrecognized": (r[0] or "").startswith("未识别"),
        } for r in rows]
        return jsonify({"success": True, "accounts": accounts})
    finally:
        conn.close()


def _page_int(raw: Any, default: int) -> int:
    """分页参数容错：?page=abc 之类的脏值回退默认值，而不是 500。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, value)


@app.route("/api/ledger/bank")
def api_ledger_bank():
    """银行流水日记账：分页 + 筛选（账户/方向/日期/关键词/疑似重复）。"""
    args = request.args
    page = _page_int(args.get("page"), 1)
    page_size = min(200, max(10, _page_int(args.get("page_size"), 50)))
    export = args.get("export") in {"1", "true"}
    company_id = company_id_from()
    where, params = ["company_id=?"], [company_id]

    def add(cond: str, *vals: Any) -> None:
        where.append(cond)
        params.extend(vals)

    if args.get("account"):
        add("account_no=?", args.get("account"))
    project_id = args.get('project_id', '').strip()
    if project_id == 'none':
        add('project_id IS NULL')
    elif project_id:
        add('project_id IN (SELECT id FROM projects WHERE company_id=? AND id=?)', company_id, project_id)
    if args.get('category_key'):
        category = args['category_key']
        add('effective_fund_category(category_key, summary)=?', '' if category == 'none' else category)
    if args.get("direction") in {"in", "out"}:
        add("direction=?", args.get("direction"))
    if args.get("date_from"):
        add("txn_date>=?", args.get("date_from"))
    if args.get("date_to"):
        add("txn_date<=?", args.get("date_to"))
    if args.get("keyword"):
        kw = f"%{args.get('keyword').strip()}%"
        add("(counterparty LIKE ? OR summary LIKE ? OR txn_ref LIKE ?)", kw, kw, kw)
    for field in ('counterparty', 'summary', 'txn_ref'):
        if args.get(field):
            add(f'{field} LIKE ?', '%' + args[field].strip() + '%')
    if args.get("dup_only") in {"1", "true"}:
        add("dup_flag='疑似重复'")
    if args.get('receipt') == 'attached':
        add('id IN (SELECT bank_id FROM documents WHERE kind="receipt" AND company_id=?)', company_id)
    if args.get('receipt') == 'missing':
        add('id NOT IN (SELECT bank_id FROM documents WHERE kind="receipt" AND company_id=? AND bank_id IS NOT NULL)', company_id)
    for key, op in [('amount_min', '>='), ('amount_max', '<=')]:
        if args.get(key):
            add(f'amount{op}?', float(args[key]))
    where_sql = " AND ".join(where)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    from . import funds
    conn.create_function('effective_fund_category', 2, funds.effective_category, deterministic=True)
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM bank_txns WHERE {where_sql}", params).fetchone()[0]
        limit_clause = "" if export else " LIMIT ? OFFSET ?"
        extra = [] if export else [page_size, (page - 1) * page_size]
        rows = conn.execute(
            f"""
            SELECT id, account_no, account_name, bank_name, txn_date, txn_time, direction, amount,
                   balance_after, counterparty, summary, txn_ref, dup_flag, project_id, imported_at,
                   category_key, invoice_override
            FROM bank_txns WHERE {where_sql}
            ORDER BY txn_date DESC, txn_time DESC, id DESC{limit_clause}
            """,
            [*params, *extra],
        ).fetchall()
        document_rows = [dict(d) for d in conn.execute('SELECT id,bank_id,file_name FROM documents WHERE company_id=? AND kind="receipt" AND bank_id IS NOT NULL', (company_id,))]
        categories = funds.categories(conn, company_id)
        projects = [dict(p) for p in conn.execute('SELECT id,name FROM projects WHERE company_id=? ORDER BY name', (company_id,))]
        links = {}
        bank_lookup = {r['id']: r['direction'] for r in rows}
        for link in conn.execute('''SELECT l.id,l.right_id,l.left_id,l.amount,i.inv_no,i.kind,i.amount AS invoice_amount
            FROM business_links l
            JOIN invoice_rows i ON i.id=l.left_id AND i.company_id=l.company_id
            WHERE l.company_id=? AND l.relation='invoice_bank' ''', (company_id,)):
            item = dict(link)
            invoice_kind, invoice_amount = item.pop('kind'), item.pop('invoice_amount')
            invoice_side = (invoice_kind == 'issue') != (invoice_amount < 0)
            bank_side = bank_lookup.get(item['right_id']) == 'in'
            item['signed_amount'] = item['amount'] if invoice_side == bank_side else -item['amount']
            links.setdefault(item['right_id'], []).append(item)
        rows = [dict(r) for r in rows]
        for r in rows:
            r['receipts'] = [d for d in document_rows if d['bank_id'] == r['id']]
            r['category_name'] = categories.get(funds.category_key(r), {}).get('name', '')
            r['needs_invoice'] = funds.needs_invoice(r, categories)
            r['invoice_links'] = links.get(r['id'], [])
        accounts = conn.execute(
            "SELECT DISTINCT account_no FROM bank_txns WHERE company_id=? ORDER BY account_no",
            (company_id,),
        ).fetchall()
        sums = conn.execute(
            f"""
            SELECT direction, COUNT(*) AS n, IFNULL(SUM(amount),0) AS total_amount
            FROM bank_txns WHERE {where_sql} GROUP BY direction
            """,
            params,
        ).fetchall()
    finally:
        conn.close()
    return jsonify({
        "success": True, "total": total, "page": page, "page_size": page_size,
        "rows": [dict(r) for r in rows],
        "accounts": [a["account_no"] for a in accounts],
        "categories": list(categories.values()),
        "projects": projects,
        "summary": {s["direction"]: {"count": s["n"], "amount": s["total_amount"]} for s in sums},
    })


@app.route("/api/ledger/invoice")
def api_ledger_invoice():
    """发票台账（复刻发票助手台账口径）：分页 + 筛选 + export=1 全量导出。"""
    args = request.args
    with sqlite3.connect(DB_PATH) as view_conn:
        view_conn.row_factory = sqlite3.Row
        try:
            return jsonify(business_data.invoice_view(view_conn, company_id_from(), args))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400


# ---------------------------------------------------------------------------
# 看板
# ---------------------------------------------------------------------------

@app.route("/api/dashboard")
def api_dashboard():
    company_id = company_id_from()
    try:
        data = engine.build_dashboard(DB_PATH, company_id)
        data["company_id"] = company_id
        return jsonify({"success": True, "dashboard": data})
    except Exception as exc:
        logger.exception("看板计算失败")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/runway/what-if", methods=["POST"])
def api_what_if():
    payload = request.get_json(silent=True) or {}
    client = (payload.get("client") or "").strip()
    if not client:
        return jsonify({"success": False, "error": "缺少客户名"}), 400
    try:
        result = ai_layer.ai_scenario_question(DB_PATH, client,
                                               company_id=company_id_from())
        return jsonify({"success": True, "result": result})
    except Exception as exc:
        logger.exception("情景问答失败")
        return jsonify({"success": False, "error": str(exc)}), 500


# ---------------------------------------------------------------------------
# 配置：固定支出 / 大额支出 / 回收率与安全线 / AI / 企微
# ---------------------------------------------------------------------------

@app.route("/api/config/fixed-expenses", methods=["GET", "POST", "DELETE"])
def api_fixed_expenses():
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    try:
        if request.method == "GET":
            data = engine.load_fixed_expenses(conn, company_id)
            return jsonify({"success": True, "company_id": company_id, **data})
        payload = request.get_json(silent=True) or {}
        if request.method == "POST":
            name = (payload.get("name") or "").strip()
            amount = payload.get("monthly_amount")
            if not name or amount is None or amount == "":
                return jsonify({"success": False, "error": "名称与月金额必填"}), 400
            try:
                amount_value = float(amount)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "月金额必须是数字"}), 400
            raw_day = payload.get("day_of_month")
            if raw_day in (None, ""):
                day_value = 0
            else:
                try:
                    day_value = int(float(raw_day))
                except (TypeError, ValueError):
                    return jsonify({"success": False, "error": "每月几号必须是 1~31 的整数"}), 400
                if day_value and not 1 <= day_value <= 31:
                    return jsonify({"success": False, "error": "每月几号必须是 1~31 的整数"}), 400
            note = (payload.get("note") or "").strip()
            if payload.get("id") is not None:
                # v1.0.4 支持修改
                cur = conn.execute(
                    "UPDATE fixed_expenses SET name=?, monthly_amount=?, day_of_month=?, note=? "
                    "WHERE id=? AND company_id=?",
                    (name, amount_value, day_value, note, int(payload["id"]), company_id),
                )
                if cur.rowcount == 0:
                    return jsonify({"success": False, "error": "该记录不存在（可能已被删除）"}), 404
            else:
                conn.execute(
                    "INSERT INTO fixed_expenses (company_id, name, monthly_amount, day_of_month, note) "
                    "VALUES (?,?,?,?,?)",
                    (company_id, name, amount_value, day_value, note),
                )
        else:  # DELETE
            item_id = payload.get("id")
            if item_id is None:
                return jsonify({"success": False, "error": "缺少 id"}), 400
            conn.execute("DELETE FROM fixed_expenses WHERE id=? AND company_id=?",
                         (int(item_id), company_id))
        conn.commit()
        data = engine.load_fixed_expenses(conn, company_id)
        return jsonify({"success": True, **data})
    finally:
        conn.close()


@app.route("/api/config/expense-overrides", methods=["GET", "POST", "DELETE"])
def api_expense_overrides():
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    try:
        payload = request.get_json(silent=True) or {}
        if request.method == "POST":
            date_raw = (payload.get("date") or payload.get("month") or "").strip()
            amount = payload.get("amount")
            if not date_raw:
                return jsonify({"success": False, "error": "日期必填"}), 400
            if amount is None or amount == "":
                return jsonify({"success": False, "error": "金额必填"}), 400
            try:
                amount_value = float(amount)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "金额必须是数字"}), 400
            # 日期允许 YYYY-MM-DD（到日）或 YYYY-MM（旧式到月）
            month = date_raw[:7]
            note = (payload.get("note") or "").strip()
            if payload.get("id") is not None:
                cur = conn.execute(
                    "UPDATE expense_overrides SET month=?, expense_date=?, amount=?, note=? "
                    "WHERE id=? AND company_id=?",
                    (month, date_raw, amount_value, note, int(payload["id"]), company_id),
                )
                if cur.rowcount == 0:
                    return jsonify({"success": False, "error": "该记录不存在（可能已被删除）"}), 404
            else:
                # 同一天重复录入视为覆盖；不同天各自保留（同月可多笔）
                conn.execute(
                    "DELETE FROM expense_overrides WHERE company_id=? AND "
                    "(expense_date=? OR (COALESCE(expense_date,'')='' AND month=?))",
                    (company_id, date_raw, month),
                )
                conn.execute(
                    "INSERT INTO expense_overrides (company_id, month, expense_date, amount, note) "
                    "VALUES (?,?,?,?,?)",
                    (company_id, month, date_raw, amount_value, note),
                )
        elif request.method == "DELETE":
            if payload.get("id") is not None:
                conn.execute("DELETE FROM expense_overrides WHERE id=? AND company_id=?",
                             (int(payload["id"]), company_id))
            elif payload.get("date"):
                conn.execute("DELETE FROM expense_overrides WHERE company_id=? AND expense_date=?",
                             (company_id, payload["date"]))
            elif payload.get("month"):
                conn.execute("DELETE FROM expense_overrides WHERE company_id=? AND month=?",
                             (company_id, payload["month"]))
        conn.commit()
        data = engine.load_fixed_expenses(conn, company_id)
        return jsonify({"success": True, **data})
    finally:
        conn.close()


@app.route("/api/config/engine", methods=["GET", "POST"])
def api_config_engine():
    """v1.1.2 经营参数（回收率/安全线/固定支出口径）按公司存储；
    该公司未单独设置时读旧全局 'engine'（老配置不丢）。AI/企业微信仍为全局。"""
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            settings = engine.load_settings(conn, company_id)
            if isinstance(payload.get("recovery_rates"), dict):
                for scenario, buckets in payload["recovery_rates"].items():
                    if scenario in settings["recovery_rates"] and isinstance(buckets, dict):
                        for b, v in buckets.items():
                            if b in engine.BUCKETS:
                                try:
                                    settings["recovery_rates"][scenario][b] = max(0.0, min(float(v), 1.0))
                                except (TypeError, ValueError):
                                    pass
            if payload.get("safety_months") is not None:
                try:
                    settings["safety_months"] = max(0.0, float(payload["safety_months"]))
                except (TypeError, ValueError):
                    pass
            if payload.get("fixed_in_cashflow") is not None:
                settings["fixed_in_cashflow"] = bool(payload["fixed_in_cashflow"])
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"engine:{company_id}",
                 json.dumps({"recovery_rates": settings["recovery_rates"],
                             "safety_months": settings["safety_months"],
                             "fixed_in_cashflow": settings["fixed_in_cashflow"]},
                            ensure_ascii=False),),
            )
            conn.commit()
        settings = engine.load_settings(conn, company_id)
        return jsonify({"success": True, "recovery_rates": settings["recovery_rates"],
                        "safety_months": settings["safety_months"],
                        "fixed_in_cashflow": settings["fixed_in_cashflow"],
                        "company_id": company_id})
    finally:
        conn.close()


@app.route("/api/config/counterparty-aliases", methods=["GET", "POST", "DELETE"])
def api_counterparty_aliases():
    """v1.0.5 往来单位关联：发票名与流水名不一致但属同一家 → 标记后合并计算。

    GET 同时返回候选名单（发票/流水里出现过的对方名称，按笔数排序），前端做 datalist。
    """
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            alias = (payload.get("alias") or "").strip()
            canonical = (payload.get("canonical") or "").strip()
            if not alias or not canonical:
                return jsonify({"success": False, "error": "两个名称都要填"}), 400
            if alias == canonical:
                return jsonify({"success": False, "error": "两个名称相同，无需关联"}), 400
            # 反手关联会形成环（A→B 已有，又来 B→A），先拦掉
            row = conn.execute(
                "SELECT canonical FROM counterparty_aliases WHERE company_id=? AND alias=?",
                (company_id, canonical),
            ).fetchone()
            if row and (row[0] or "").strip() == alias:
                return jsonify({"success": False, "error": "这两家已互为关联，方向反了"}), 400
            conn.execute("DELETE FROM counterparty_aliases WHERE company_id=? AND alias=?",
                         (company_id, alias))
            conn.execute(
                "INSERT INTO counterparty_aliases (company_id, alias, canonical, created_at) "
                "VALUES (?,?,?,?)",
                (company_id, alias, canonical, datetime.now().isoformat(timespec="seconds")),
            )
            conn.commit()
        elif request.method == "DELETE":
            payload = request.get_json(silent=True) or {}
            if payload.get("id") is not None:
                conn.execute("DELETE FROM counterparty_aliases WHERE id=? AND company_id=?",
                             (int(payload["id"]), company_id))
            elif payload.get("alias"):
                conn.execute("DELETE FROM counterparty_aliases WHERE alias=? AND company_id=?",
                             ((payload["alias"] or "").strip(), company_id))
            conn.commit()

        alias_map = engine.load_counterparty_aliases(conn, company_id)
        self_names = engine.load_self_names(conn, company_id)
        rows = conn.execute(
            "SELECT id, alias, canonical FROM counterparty_aliases WHERE company_id=? ORDER BY id",
            (company_id,),
        ).fetchall()
        aliases = [{"id": r[0], "alias": r[1], "canonical": alias_map.get(r[1], r[2]) or r[2]}
                   for r in rows]

        name_counter: dict[str, int] = {}
        for table in ("invoice_rows", "bank_txns", "contracts"):
            for row in conn.execute(
                f"SELECT counterparty, COUNT(*) FROM {table} WHERE company_id=? GROUP BY counterparty",
                (company_id,),
            ).fetchall():
                name = (row[0] or "").strip()
                if not name or engine.is_self_name(name, self_names):
                    continue
                name_counter[name] = name_counter.get(name, 0) + int(row[1])
        names = [n for n, _ in sorted(name_counter.items(), key=lambda kv: (-kv[1], kv[0]))]
        return jsonify({"success": True, "aliases": aliases, "names": names[:400],
                        "self_names": self_names})
    finally:
        conn.close()


@app.route("/api/config/ai", methods=["GET", "POST"])
def api_config_ai():
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        saved = ai_layer.save_ai_config(DB_PATH, payload)
        return jsonify({"success": True, "config": saved,
                        "enabled": ai_layer.read_sources_config(DB_PATH)["enabled"]})
    cfg = ai_layer.read_sources_config(DB_PATH)
    masked = dict(cfg)
    masked["api_key"] = "****" if cfg["api_key"] else ""
    return jsonify({"success": True, "config": masked, "enabled": cfg["enabled"],
                    "providers": {k: {"label": v["label"], "base_url": v["base_url"],
                                      "group": v.get("group", ""),
                                      "hint": v.get("hint", "")}
                                  for k, v in ai_layer.PROVIDER_PRESETS.items()}})


@app.route("/api/config/ai/test", methods=["POST"])
def api_config_ai_test():
    """v1.0.4 测试连接：未保存的表单值也能直接测，返回人话结论。"""
    payload = request.get_json(silent=True) or {}
    try:
        result = ai_layer.test_ai_config(DB_PATH, payload)
    except Exception as exc:  # noqa: BLE001 - 兜底不让按钮把页面搞崩
        return jsonify({"success": True, "ok": False, "message": f"测试失败：{exc}"})
    return jsonify({"success": True, **result})


@app.route("/api/config/ai/models", methods=["GET", "POST"])
def api_config_ai_models():
    """拉取厂商模型列表：填了 Key 就能选，不用背模型名。"""
    payload = request.get_json(silent=True) or {}
    config = ai_layer.config_for_request(ai_layer.read_sources_config(DB_PATH), payload)
    result = ai_layer.list_models(config["base_url"], config["api_key"])
    return jsonify({"success": True, "base_url": config["base_url"], **result})


@app.route("/api/config/wecom", methods=["GET", "POST"])
def api_config_wecom():
    conn = sqlite3.connect(DB_PATH)
    try:
        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('wecom', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"webhook_url": (payload.get("webhook_url") or "").strip()}),),
            )
            conn.commit()
        row = conn.execute("SELECT value FROM settings WHERE key='wecom'").fetchone()
        webhook = ""
        if row:
            try:
                webhook = (json.loads(row[0]) or {}).get("webhook_url", "")
            except ValueError:
                webhook = ""
        masked = (webhook[:38] + "…") if len(webhook) > 42 else webhook
        return jsonify({"success": True, "webhook_url": masked, "configured": bool(webhook)})
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AI 场景端点
# ---------------------------------------------------------------------------

@app.route("/api/ai/chat", methods=["POST"])
def api_ai_chat():
    payload = request.get_json(silent=True) or {}
    question = (payload.get("question") or "").strip()
    if not question:
        return jsonify({"success": False, "error": "问题不能为空"}), 400
    result = ai_layer.ai_chat(DB_PATH, question, company_id=company_id_from())
    conn = sqlite3.connect(DB_PATH)
    try:
        now_text = datetime.now().isoformat(timespec="seconds")
        conn.execute("INSERT INTO ai_history (role, content, created_at) VALUES (?,?,?)",
                     ("user", question, now_text))
        conn.execute("INSERT INTO ai_history (role, content, created_at) VALUES (?,?,?)",
                     ("assistant", result.get("answer", ""), now_text))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, **result})


@app.route("/api/ai/history")
def api_ai_history():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT role, content, created_at FROM ai_history ORDER BY id DESC LIMIT 50"
        ).fetchall()
    finally:
        conn.close()
    return jsonify({"success": True, "history": [dict(r) for r in reversed(rows)]})


@app.route("/api/ai/attribute", methods=["POST"])
def api_ai_attribute():
    payload = request.get_json(silent=True) or {}
    alert = (payload.get("alert") or "").strip()
    if not alert:
        return jsonify({"success": False, "error": "缺少预警内容"}), 400
    return jsonify({"success": True,
                    **ai_layer.ai_attribute_alert(DB_PATH, alert, company_id=company_id_from())})


@app.route("/api/ai/scenario", methods=["POST"])
def api_ai_scenario():
    payload = request.get_json(silent=True) or {}
    client = (payload.get("client") or "").strip()
    if not client:
        return jsonify({"success": False, "error": "缺少客户名"}), 400
    return jsonify({"success": True,
                    **ai_layer.ai_scenario_question(DB_PATH, client, company_id=company_id_from())})


# ---------------------------------------------------------------------------
# 周报
# ---------------------------------------------------------------------------

@app.route("/api/briefing/generate", methods=["POST"])
def api_briefing_generate():
    payload = request.get_json(silent=True) or {}
    try:
        result = briefing.generate_briefing(DB_PATH, force=bool(payload.get("force")),
                                            company_id=company_id_from())
        return jsonify({"success": True, **result})
    except Exception as exc:
        logger.exception("周报生成失败")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/briefing/push", methods=["POST"])
def api_briefing_push():
    payload = request.get_json(silent=True) or {}
    return jsonify(briefing.push_briefing_to_wecom(DB_PATH, payload.get("content")))


# ---------------------------------------------------------------------------
# v1.2.9 驾驶舱扩展分析：发票 / 资金 / 合同三组图表数据（只读）
# ---------------------------------------------------------------------------

@app.route("/api/analytics/invoice")
def api_analytics_invoice():
    try:
        return jsonify({"success": True,
                        "data": analytics.invoice_analytics(DB_PATH, company_id_from())})
    except Exception as exc:
        logger.exception("发票分析计算失败")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/analytics/cash")
def api_analytics_cash():
    try:
        return jsonify({"success": True,
                        "data": analytics.cash_analytics(DB_PATH, company_id_from())})
    except Exception as exc:
        logger.exception("资金分析计算失败")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/analytics/contract")
def api_analytics_contract():
    try:
        return jsonify({"success": True,
                        "data": analytics.contract_analytics(DB_PATH, company_id_from())})
    except Exception as exc:
        logger.exception("合同分析计算失败")
        return jsonify({"success": False, "error": str(exc)}), 500


# ---------------------------------------------------------------------------
# 纳税申报表（v1.2.4 吸纳自「小河狸发票助手」）
# 解析与勾稽在 backend/tax_filing_importer.py，入库与查询在 backend/tax_filing.py。
# ---------------------------------------------------------------------------

@app.route("/api/tax-filings")
def api_tax_filings():
    limit = request.args.get("limit", type=int) or 200
    return jsonify({"success": True, "data": tax_filing.list_filings(
        DB_PATH, company_id_from(), limit,
        family=(request.args.get("family") or "").strip(),
        form_code=(request.args.get("form_code") or "").strip(),
        q=(request.args.get("q") or "").strip(),
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
    )})


@app.route("/api/tax-filings/summary")
def api_tax_filings_summary():
    return jsonify({"success": True, "data": tax_filing.summary(DB_PATH, company_id_from())})


@app.route("/api/tax-filings/dashboard")
def api_tax_filings_dashboard():
    """驾驶舱「纳税申报」看板：按属期汇总应补退、申报销售额、勾稽与明细。"""
    return jsonify({"success": True, "data": tax_filing.dashboard(DB_PATH, company_id_from())})


@app.route("/api/tax-filings/catalog")
def api_tax_filings_catalog():
    """内置官方申报表目录：申报表种类 → 官方表单清单（前端下拉用，不依赖已导入数据）。"""
    return jsonify({"success": True, "data": tax_filing.catalog_payload()})


@app.route("/api/tax-filings/declarations")
def api_tax_filings_declarations():
    """申报表台账列表（2.7.1）：一行 = 一张完整申报表（公司 + 属期 + 申报表种类），其下挂全部表单。

    归档库选「全部表单」时只显示这些合并行；点「数据」/「原件」都给出整张申报表。
    """
    limit = request.args.get("limit", type=int) or 500
    return jsonify({"success": True, "data": tax_filing.list_declarations(
        DB_PATH, company_id_from(), limit,
        family=(request.args.get("family") or "").strip(),
        q=(request.args.get("q") or "").strip(),
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
    )})


@app.route("/api/tax-filings/declarations/<int:declaration_id>", methods=["DELETE"])
def api_tax_filing_declaration_delete(declaration_id: int):
    """删除整张申报表（含其下全部表单记录）；归档原件保留在磁盘。"""
    deleted = tax_filing.delete_declaration(DB_PATH, declaration_id, company_id_from())
    if deleted is None:
        return jsonify({"success": False, "error": "未找到该申报表"}), 404
    return jsonify({"success": True, "data": {"deleted_forms": deleted}})


def _tax_declaration_args() -> tuple[int | None, list[int]]:
    raw = (request.args.get("declaration_id") or "").strip()
    declaration_id = int(raw) if raw.isdigit() else None
    return declaration_id, tax_filing._parse_ids(request.args.get("ids"))


@app.route("/api/tax-filings/merged-form")
def api_tax_filing_merged_form():
    """一张申报表（主表 + 多张附表）合并还原为一个连续页面流。"""
    declaration_id, ids = _tax_declaration_args()
    if declaration_id is None and not ids:
        return jsonify({"success": False, "error": "未指定要合并查看的申报表"}), 400
    if len(ids) > 40:
        return jsonify({"success": False, "error": "一次最多合并查看 40 张表单"}), 400
    data = tax_filing.merged_form(DB_PATH, company_id_from(), declaration_id, ids)
    if not data:
        return jsonify({"success": False, "error": "未找到要合并查看的申报表"}), 404
    return jsonify({"success": True, "data": data})


@app.route("/api/tax-filings/merged-file")
def api_tax_filing_merged_file():
    """合并原件 PDF：把一张申报表（主表 + 附表）的各表单页按顺序拼成一个 PDF 返回。"""
    declaration_id, ids = _tax_declaration_args()
    if declaration_id is None and not ids:
        return jsonify({"success": False, "error": "未指定要合并的申报表"}), 400
    if len(ids) > 40:
        return jsonify({"success": False, "error": "一次最多合并 40 张表单"}), 400
    try:
        result = tax_filing.merged_file(DB_PATH, company_id_from(), declaration_id, ids)
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503
    if not result:
        return jsonify({"success": False, "error": "没有可合并的归档原件"}), 404
    data, filename = result
    return send_file(io.BytesIO(data), mimetype="application/pdf", download_name=filename)


@app.route("/api/tax-filings/<int:filing_id>")
def api_tax_filing_detail(filing_id: int):
    data = tax_filing.filing_detail(DB_PATH, filing_id, company_id_from())
    if not data:
        return jsonify({"success": False, "error": "申报表不存在"}), 404
    return jsonify({"success": True, "data": data})


@app.route("/api/tax-filings/<int:filing_id>/file")
def api_tax_filing_file(filing_id: int):
    """浏览器内预览单张表单原件 PDF（整档 PDF 里只含该表单的页，不展示同档其他表单）。"""
    result = tax_filing.single_form_file(DB_PATH, filing_id, company_id_from())
    if not result:
        return jsonify({"success": False, "error": "未找到归档原件或未定位到该表单页"}), 404
    source, filename = result
    if isinstance(source, Path):
        return send_file(str(source), mimetype="application/pdf")
    return send_file(source, mimetype="application/pdf", download_name=filename)


@app.route("/api/tax-filings/<int:filing_id>", methods=["DELETE"])
def api_tax_filing_delete(filing_id: int):
    if not tax_filing.delete_filing(DB_PATH, filing_id, company_id_from()):
        return jsonify({"success": False, "error": "申报表不存在"}), 404
    return jsonify({"success": True, "data": {"deleted": filing_id}})


@app.route("/api/tax-filings/import", methods=["POST"])
def api_tax_filings_import():
    """手工上传申报表 PDF（税局同步之外的备份入口）。"""
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"success": False, "error": "缺少文件"}), 400
    if Path(file.filename).suffix.lower() != ".pdf":
        return jsonify({"success": False, "error": "申报表只支持 PDF"}), 400
    company_id = company_id_from()
    ok, msg = require_company_ready(company_id)
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    save_path = _saved_upload_path("tax_filing", file.filename)
    file.save(str(save_path))
    try:
        result = tax_filing.parse_and_store(DB_PATH, save_path, company_id,
                                            original_name=file.filename, home=get_app_home())
    except Exception as exc:
        logger.exception("申报表导入失败")
        try:
            save_path.unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "data": result})


# ---------------------------------------------------------------------------
# 电子税务局同步（v1.2.4 吸纳自「小河狸发票助手 1.8.3」）
# 采集跑在独立子进程（Playwright 驱动本机 Edge/Chrome），主进程只负责起任务、
# 读状态文件、把产物喂给现有导入链路；关掉窗口不影响已提交的任务跑完。
# ---------------------------------------------------------------------------
ETAX_ITEMS = {
    "invoice_out": "发票明细·开具",
    "invoice_in": "发票明细·取得",
    "usage": "认证发票（用途确认）",
    "filing": "纳税申报表",
    "finreport": "财务报表（季报/年报）",
    "originals": "电子发票原件 PDF/OFD/XML",
}

_ETAX: dict[str, Any] = {}


def _etax_modules() -> dict[str, Any]:
    """懒加载采集模块：缺 playwright 时只有本功能不可用，不拖垮主界面。"""
    if not _ETAX:
        try:
            from .etax import config as cfg
            from .etax import jobs as jb
            from .etax import secrets as sc

            _ETAX.update(config=cfg, jobs=jb, secrets=sc, error="")
        except Exception as exc:  # pragma: no cover - 打包缺依赖时的兜底
            logger.exception("电子税务局采集模块不可用")
            _ETAX.update(config=None, jobs=None, secrets=None, error=str(exc))
    return _ETAX


def _etax_state() -> dict:
    mods = _etax_modules()
    if not mods["config"]:
        return {}
    try:
        return json.loads(mods["config"].STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _etax_save_state(patch: dict) -> None:
    """把少量状态写回 data/etax/state.json（上次勾选、上次同步时间等）。"""
    mods = _etax_modules()
    if not mods["config"]:
        return
    state = _etax_state()
    state.update(patch)
    try:
        mods["config"].ETAX_DIR.mkdir(parents=True, exist_ok=True)
        tmp = mods["config"].STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(mods["config"].STATE_FILE)
    except OSError:
        pass


def _etax_remember(job_id: str, summary: str, complete: bool = True) -> None:
    state = _etax_state()
    done = list(state.get("ingested_jobs") or [])
    if complete and job_id not in done:
        done.append(job_id)
    _etax_save_state({
        "ingested_jobs": done[-50:],
        "last_sync": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_job": job_id,
        "last_summary": summary,
    })


def _etax_start(kind: str):
    """启动登录 / 同步任务（kind: login | sync）。"""
    mods = _etax_modules()
    if not mods["jobs"] or not mods["config"]:
        return jsonify({"success": False, "error": "采集模块未加载：" + (mods.get("error") or "")}), 503
    payload = request.get_json(silent=True) or {}
    company_id = company_id_from()
    ok, msg = require_company_ready(company_id)
    if not ok:
        return jsonify({"success": False, "error": msg}), 400

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT id,name,tax_no FROM companies WHERE id=?", (company_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"success": False, "error": "当前公司不存在"}), 400
    tax_id = (row["tax_no"] or "").strip()
    home = mods["config"].etax_url_for_tax_id(tax_id)
    if not home:
        return jsonify({"success": False,
                        "error": f"税号 {tax_id} 未能匹配到电子税务局入口（该地区暂未收录），请改用「导入」页手工上传"}), 400

    opts = {"kind": kind, "tax_id": tax_id, "home": home,
            "company_id": company_id, "company_name": row["name"]}
    # v1.3.5：对齐发票助手 2.6.3 —— 办税浏览器可选自动/Chrome/Edge/自定义路径。
    # 自定义路径用于 Edge 被卸载或只装了 360 极速、QQ 浏览器这类 Chromium 内核的情况。
    browser = payload.get("browser", "")
    if browser not in ("", "chrome", "edge", "custom"):
        return jsonify({"success": False, "error": "未知的浏览器选项"}), 400
    if browser == "custom":
        path = (payload.get("browser_path") or "").strip()
        if not path:
            return jsonify({"success": False, "error": "请填写浏览器 exe 的完整路径"}), 400
        if not os.path.isfile(path):
            return jsonify({"success": False, "error": f"找不到这个文件：{path}"}), 400
        if not path.lower().endswith(".exe"):
            return jsonify({"success": False, "error": "请选择浏览器的 .exe 文件"}), 400
        opts["browser"] = "custom"
        opts["browser_path"] = path
    elif browser:
        if not mods["config"].find_browser(browser):
            return jsonify({"success": False, "error": f"本机未找到 {browser}，请更换浏览器。"}), 400
        opts["browser"] = browser
    saved = mods["secrets"].load() if mods["secrets"] else {}
    password = payload.get("password") or saved.get("password", "")

    if kind == "login":
        account = (payload.get("account") or saved.get("account") or "").strip()
        if not account or not password:
            return jsonify({"success": False, "error": "请填写身份证号/手机号与个人用户密码"}), 400
        opts["account"] = account
    else:
        opts["account"] = (payload.get("account") or saved.get("account") or "").strip()
        opts["items"] = payload.get("items") or list(ETAX_ITEMS)
        opts["from"] = (payload.get("from") or "").strip()
        opts["to"] = (payload.get("to") or "").strip()

    # v1.2.5：记住密码对「仅登录」和「开始同步」都生效。
    # 1.8.3 只在 login 分支保存，用户直接在同步抽屉里勾选时密码被静默丢弃。
    remembered = False
    if payload.get("remember") and password and opts.get("account") and mods["secrets"]:
        remembered = bool(mods["secrets"].save(opts["account"], password))

    res = mods["jobs"].start_job(kind, opts, password=password)
    if not res.get("ok"):
        return jsonify({"success": False, "error": res.get("error") or "启动失败",
                        "job_id": res.get("job_id")}), 409
    if kind == "sync":
        # v1.2.6：记住本次勾选，下次打开抽屉默认恢复
        _etax_save_state({"last_items": opts.get("items") or []})
    res["remembered"] = remembered
    return jsonify({"success": True, "data": res})


def _etax_job_company_id(job_id: str) -> int | None:
    """任务启动时选定的公司，入库时按它写入，避免期间切换公司导致串数据。"""
    mods = _etax_modules()
    if not mods["jobs"]:
        return None
    try:
        opts = json.loads((mods["jobs"].job_dir(job_id) / "opts.json").read_text(encoding="utf-8"))
        cid = int(opts.get("company_id") or 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    return cid if cid > 0 else None


def _etax_invoice_no(filename: str) -> str:
    filename = filename or ""
    match = (re.search(r"(?:^|_)dzfp_(\d{20}|\d{8})_", filename, re.IGNORECASE)
             or re.search(r"(?<!\d)(\d{20})(?!\d)", filename)
             or re.search(r"(?<!\d)(\d{8})(?!\d)", filename))
    return match.group(1) if match else ""


def _etax_match_company(companies, subjects: list[set[str]], fallback: int) -> int:
    """只有文件主体税号覆盖至少 85% 的发票行且公司唯一，才改变入库公司。"""
    if not subjects:
        return fallback
    matches = [cid for cid, (_, taxes) in companies.items()
               if sum(bool(taxes & row_taxes) for row_taxes in subjects) / len(subjects) >= 0.85]
    return matches[0] if len(matches) == 1 else fallback


def _etax_invoice_index(conn, company_ids: set[int]) -> dict:
    from . import invoice_fields as fields

    index = defaultdict(set)
    for company_id in company_ids:
        rows = conn.execute('SELECT id,kind,inv_no,detail_json FROM invoice_rows WHERE company_id=?', (company_id,))
        for invoice_id, kind, number, detail_json in rows:
            try:
                detail = json.loads(detail_json or '{}')
            except (TypeError, ValueError):
                detail = {}
            for no in fields._stored_invoice_numbers(detail if isinstance(detail, dict) else {}, number):
                index[company_id, kind, no].add(invoice_id)
                index[company_id, None, no].add(invoice_id)
    return index


def _etax_store_original(conn, path: Path, source_company: int, target_company: int, invoice_id: int | None) -> bool:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    previous = None
    if invoice_id is not None and source_company != target_company:
        previous = conn.execute('''SELECT id FROM documents WHERE company_id=? AND kind='invoice'
                                  AND content_hash=? AND invoice_id IS NULL''', (source_company, digest)).fetchone()
        if previous:
            # Reuse the original already saved by the old task, including its stored file.
            conn.execute('''UPDATE OR IGNORE documents SET company_id=?,superseded=0
                            WHERE id=? AND invoice_id IS NULL''', (target_company, previous[0]))
    doc_id, _ = business_data.save_document(
        conn, get_app_home(), target_company, 'invoice', path.name, raw, {}, content_hash=digest)
    if invoice_id is None:
        return False
    linked = conn.execute('''UPDATE documents SET invoice_id=? WHERE id=?
                             AND (invoice_id IS NULL OR invoice_id=?)''', (invoice_id, doc_id, invoice_id))
    if linked.rowcount and previous and previous[0] != doc_id:
        conn.execute('UPDATE documents SET superseded=1 WHERE id=? AND invoice_id IS NULL', (previous[0],))
    return bool(linked.rowcount)


def _ingest_etax_result(company_id: int, result: dict) -> dict:
    """把采集产物喂给现有导入链路：发票明细 / 用途确认 / 申报表归档 / 电子原件。"""
    from . import invoice_fields as fields, invoice_usage

    stats = {"invoices": [], "usage": [], "filings": [], "finreports": [], "originals": 0, "attached": 0,
             "errors": [], "warnings": []}
    pieces: list[str] = []
    file_count = 0
    original_directions = {"originals_out": "issue", "originals_in": "receive"}
    invoice_targets: dict[str, set[int]] = defaultdict(set)
    deferred_originals: list[tuple[str | None, Path]] = []
    auto_matched: set[int] = set()
    with closing(sqlite3.connect(DB_PATH)) as conn:
        companies = {cid: (name, importer.split_tax_ids(tax_no))
                     for cid, name, tax_no in conn.execute('SELECT id,name,tax_no FROM companies')}

    def note_company(target: int, filename: str):
        if target != company_id and target not in auto_matched:
            auto_matched.add(target)
            stats["warnings"].append(f'{filename} 的主体税号唯一匹配公司「{companies[target][0]}」，已归入该公司')

    # 先处理台账，原件按对应方向的实际入库公司匹配。
    for key, files in (result or {}).items():
        for raw in files or []:
            file_count += 1
            p = Path(str(raw))
            if not p.exists():
                stats["errors"].append(f"采集文件已不存在：{p.name}")
                continue
            suffix = p.suffix.lower()
            if key.startswith("originals") and suffix in {".pdf", ".ofd", ".xml"}:
                deferred_originals.append((original_directions.get(key), p))
                continue
            try:
                if key in ("invoice_out", "invoice_in") and suffix in {".xlsx", ".xlsm", ".xls"}:
                    direction = "issue" if key == "invoice_out" else "receive"
                    sheets = business_data.read_tax_invoice_sheets(p)
                    rows = business_data.tax_basic_invoice_rows(dict(sheets).get('发票基础信息', []))
                    tax_field = 'seller_tax_id' if direction == 'issue' else 'buyer_tax_id'
                    subjects = [importer.split_tax_ids(fields.get_field(row, tax_field)) for row in rows]
                    target = _etax_match_company(companies, subjects, company_id)
                    summary = importer.import_invoice_file(Path(DB_PATH), p, direction, target, sheets=sheets)
                    invoice_targets[direction].add(target)
                    note_company(target, p.name)
                    _restore_batch_filename(summary, target, p.name, p, {"kind": direction})
                    stats["invoices"].append({
                        "file": p.name, "direction": direction, "company_id": target,
                        "inserted": summary.get("inserted", 0),
                        "updated": summary.get("updated", 0),
                        "raw_rows": summary.get("raw_rows", 0),
                    })
                    for warning in summary.get("warnings") or []:
                        stats["warnings"].append(f"{p.name}: {warning}")
                elif key == "usage" and suffix in {".xlsx", ".xlsm", ".xls"}:
                    workbook = invoice_usage.read_usage_workbook(p)
                    subjects = [importer.split_tax_ids(workbook[0].get('纳税人识别号'))]
                    target = _etax_match_company(companies, subjects, company_id)
                    summary = invoice_usage.import_certified(DB_PATH, p, target, p.name, workbook=workbook)
                    note_company(target, p.name)
                    stats["usage"].append({
                        "file": p.name, "period": summary.get("period", ""), "company_id": target,
                        "empty": summary.get("empty", False),
                        "inserted": summary.get("inserted", 0),
                        "updated": summary.get("updated", 0),
                        "duplicated": summary.get("duplicated", 0),
                        "unmatched": summary.get("unmatched", 0),
                    })
                elif key == "filing" and suffix == ".pdf":
                    # v1.2.4：申报表不再只归档，解析入库并跑勾稽体检
                    parsed = tax_filing.parse_and_store(
                        DB_PATH, p, company_id, original_name=p.name, home=get_app_home())
                    stats["filings"].append({
                        "file": p.name,
                        "period": parsed.get("period_key", ""),
                        "forms": len(parsed.get("forms") or []),
                        "due": parsed.get("due_total"),
                        "checks": parsed.get("check_summary") or {},
                    })
                elif key == "finreport" and suffix == ".pdf":
                    # v1.4.6：财务报表（季报/年报）与申报表走同一条解析入库链路
                    parsed = tax_filing.parse_and_store(
                        DB_PATH, p, company_id, original_name=p.name, home=get_app_home())
                    stats["finreports"].append({
                        "file": p.name,
                        "period": parsed.get("period_key", ""),
                        "forms": len(parsed.get("forms") or []),
                        "checks": parsed.get("check_summary") or {},
                    })
            except Exception as exc:
                logger.warning("etax ingest failed %s: %s", p.name, exc)
                stats["errors"].append(f"{p.name}: {exc}")

    touched_companies = {company_id}.union(*invoice_targets.values())
    current_original_names = {p.name for _, p in deferred_originals}
    attached_invoices: set[int] = set()
    if deferred_originals or stats["invoices"]:
        try:
            with closing(sqlite3.connect(DB_PATH)) as conn:
                index = _etax_invoice_index(conn, touched_companies)
                for direction, p in deferred_originals:
                    candidates = invoice_targets.get(direction) or {company_id}
                    number = _etax_invoice_no(p.name)
                    matches = [(cid, inv_id) for cid in candidates
                               for inv_id in index.get((cid, direction, number), ())]
                    target, invoice_id = matches[0] if len(matches) == 1 else (company_id, None)
                    if invoice_id is None and len(candidates) == 1:
                        target = next(iter(candidates))
                    try:
                        with conn:
                            if _etax_store_original(conn, p, company_id, target, invoice_id):
                                attached_invoices.add(invoice_id)
                        stats["originals"] += 1
                    except Exception as exc:
                        logger.warning("etax ingest failed %s: %s", p.name, exc)
                        stats["errors"].append(f"{p.name}: {exc}")

                # 兼容先同步原件、后同步台账的历史记录，补扫本次涉及公司的待关联原件。
                with conn:
                    for cid in set().union(*invoice_targets.values()):
                        pending = conn.execute('''
                            SELECT id,file_name FROM documents WHERE company_id=? AND kind='invoice'
                            AND invoice_id IS NULL AND COALESCE(superseded,0)=0
                        ''', (cid,)).fetchall()
                        for doc_id, file_name in pending:
                            if file_name in current_original_names:
                                continue
                            matches = index.get((cid, None, _etax_invoice_no(file_name)), ())
                            if len(matches) == 1:
                                invoice_id = next(iter(matches))
                                conn.execute('UPDATE documents SET invoice_id=? WHERE id=? AND invoice_id IS NULL',
                                             (invoice_id, doc_id))
                                attached_invoices.add(invoice_id)
                    business_data.dedup_invoice_originals(conn, company_ids=touched_companies)
        except Exception as exc:
            logger.warning("etax original linking failed: %s", exc)
            stats["errors"].append(f"电子原件关联失败：{exc}")
    stats["attached"] = len(attached_invoices)

    if stats["invoices"]:
        rows = sum(int(x.get("raw_rows") or 0) for x in stats["invoices"])
        inserted = sum(int(x.get("inserted") or 0) for x in stats["invoices"])
        updated = sum(int(x.get("updated") or 0) for x in stats["invoices"])
        pieces.append(f"发票明细识别 {rows} 行，新增 {inserted} 行，更新 {updated} 行")
    if stats["usage"]:
        inserted = sum(int(x.get("inserted") or 0) for x in stats["usage"])
        updated = sum(int(x.get("updated") or 0) for x in stats["usage"])
        duplicated = sum(int(x.get("duplicated") or 0) for x in stats["usage"])
        periods = "、".join(sorted({x["period"] for x in stats["usage"] if x["period"]}))
        if periods:
            pieces.append(f"用途确认识别 {inserted + updated + duplicated} 条（新增 {inserted} / 更新 {updated}），所属期 {periods}")
        empty = sum(x["empty"] for x in stats["usage"])
        if empty:
            pieces.append(f"用途确认 {empty} 份为空（0 条）")
    if stats["filings"]:
        periods = "、".join(sorted({x.get("period") or "" for x in stats["filings"] if x.get("period")}))
        due = sum(float(x.get("due") or 0) for x in stats["filings"])
        checks = [x.get("checks") or {} for x in stats["filings"]]
        fails = sum(int(c.get("fail") or 0) for c in checks)
        pieces.append(f"申报表 {len(stats['filings'])} 份已解析（属期 {periods or '—'}，"
                      f"应补退合计 {due:,.2f} 元" + (f"，勾稽异常 {fails} 项" if fails else "，勾稽通过") + "）")
    if stats["finreports"]:
        periods = "、".join(sorted({x.get("period") or "" for x in stats["finreports"] if x.get("period")}))
        forms = sum(int(x.get("forms") or 0) for x in stats["finreports"])
        pieces.append(f"财务报表 {len(stats['finreports'])} 份（{forms} 张表单，属期 {periods or '—'}）")
    if stats["originals"]:
        pieces.append(f"电子原件 {stats['originals']} 个，自动关联 {stats['attached']} 张发票")
    elif stats["attached"]:
        pieces.append(f"补关联 {stats['attached']} 张发票的电子原件")
    if not file_count:
        stats["warnings"].append("税局未返回导出文件，请确认查询期间内有数据，或登录态已过期")
    if stats["errors"]:
        pieces.append(f"{len(stats['errors'])} 个文件导入失败")
    if not pieces and not stats["errors"]:
        pieces.append("已处理文件，但没有识别到可导入数据")
    pieces.extend(stats["warnings"])
    stats["summary"] = "；".join(pieces)
    return stats


@app.route("/api/etax/env")
def api_etax_env():
    """采集环境：浏览器、当前公司税号与省局入口、上次同步、已记住的账号。"""
    mods = _etax_modules()
    if not mods["config"]:
        return jsonify({"success": False, "error": "采集模块未加载：" + (mods.get("error") or "")}), 503
    company_id = company_id_from()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT id,name,tax_no FROM companies WHERE id=?", (company_id,)).fetchone()
    finally:
        conn.close()
    company = dict(row) if row else {}
    tax_id = (company.get("tax_no") or "").strip()
    browser = mods["config"].find_browser()
    saved = mods["secrets"].load() if mods["secrets"] else {}
    return jsonify({
        "success": True,
        "data": {
            "available": bool(browser),
            "browser": browser[0] if browser else "",
            "browser_kind": browser[1] if browser else "",
            # v1.3.5：前端据此禁用本机没装的选项，并在一个都没有时默认「自定义路径」
            "browsers": [kind for kind in ("chrome", "edge") if mods["config"].find_browser(kind)],
            "company_id": company_id,
            "company_name": company.get("name") or "",
            "tax_id": tax_id,
            "region": mods["config"].region_from_tax_id(tax_id) or "",
            "home": mods["config"].etax_url_for_tax_id(tax_id) or mods["config"].DEFAULT_ETAX_HOME,
            "saved_account": saved.get("account") or "",
            "has_password": bool(saved.get("password")),
            "can_remember": bool(mods["secrets"] and mods["secrets"].available()),
            "last_sync": _etax_state(),
            "running": mods["jobs"].running_job() if mods["jobs"] else None,
            "items": ETAX_ITEMS,
        },
    })


@app.route("/api/etax/login", methods=["POST"])
def api_etax_login():
    return _etax_start("login")


@app.route("/api/etax/sync", methods=["POST"])
def api_etax_sync():
    return _etax_start("sync")


@app.route("/api/etax/job")
def api_etax_job():
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载"}), 503
    job_id = (request.args.get("job_id") or "").strip()
    state = mods["jobs"].read_state(job_id) if job_id else (mods["jobs"].latest_job() or {"stage": "idle"})
    return jsonify({"success": True, "data": state})


@app.route("/api/etax/job/confirm-login", methods=["POST"])
def api_etax_job_confirm_login():
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载"}), 503
    payload = request.get_json(silent=True) or {}
    job_id = (payload.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"success": False, "error": "缺少任务号"}), 400
    state = mods["jobs"].read_state(job_id)
    # v1.3.4（复刻发票助手 2.x）：短信/业务验证确认，采集子进程等 confirm_verification
    if state.get("stage") == "running" and state.get("need_input") == "business_verification":
        return jsonify({"success": mods["jobs"].write_input(job_id, {"confirm_verification": True})})
    if state.get("stage") not in ("login_form", "need_slider") or state.get("need_input") != "login_confirmation":
        return jsonify({"success": False, "error": "当前任务不在等待登录确认"}), 409
    return jsonify({"success": mods["jobs"].write_input(job_id, {"confirm_login": True})})


@app.route("/api/etax/job/show-window", methods=["POST"])
def api_etax_job_show_window():
    """让采集子进程把税务局浏览器重新切到前台（用户点了「打开税务局窗口」）。"""
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载"}), 503
    payload = request.get_json(silent=True) or {}
    job_id = (payload.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"success": False, "error": "缺少任务号"}), 400
    state = mods["jobs"].read_state(job_id)
    # v1.3.5：不再限定「正在等登录确认」——发票助手 2.6.x 的窗口守护线程在
    # 整个任务期间都能响应 show_window，用户在同步中途也能把税局窗口叫出来看。
    if not state or state.get("stage") in ("done", "error", "cancelled"):
        return jsonify({"success": False, "error": "任务已结束"}), 409
    if not mods["jobs"].write_input(job_id, {"show_window": True}):
        return jsonify({"success": False, "error": "写入任务指令失败"}), 500
    return jsonify({"success": True})


@app.route("/api/etax/job/cancel", methods=["POST"])
def api_etax_job_cancel():
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载"}), 503
    payload = request.get_json(silent=True) or {}
    job_id = (payload.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"success": False, "error": "缺少任务号"}), 400
    return jsonify({"success": mods["jobs"].cancel_job(job_id)})


@app.route("/api/etax/job/log")
def api_etax_job_log():
    """导出同步诊断日志（v1.3.5：与发票助手一致，头部带步骤汇总与失败原因）。"""
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载"}), 503
    job_id = (request.args.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"success": False, "error": "缺少任务号"}), 400
    if not re.fullmatch(r"\d{8}_\d{6}_[a-f0-9]{6}", job_id):
        return jsonify({"success": False, "error": "同步任务号无效"}), 400
    path = mods["jobs"].job_dir(job_id) / "log.txt"
    if not path.exists():
        return jsonify({"success": False, "error": "这次任务没有日志文件"}), 404
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return jsonify({"success": False, "error": f"读取日志失败：{exc}"}), 500
    state = mods["jobs"].read_state(job_id) or {}
    opts = {}
    try:
        opts = json.loads((mods["jobs"].job_dir(job_id) / "opts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    items = state.get("items") or []
    status_names = {"done": "成功", "warning": "有提示", "failed": "失败", "running": "进行中"}
    counts: dict[str, int] = {}
    for item in items:
        key = str(item.get("status") or "")
        counts[key] = counts.get(key, 0) + 1
    summary = "、".join(f"{status_names[name]} {counts[name]}"
                       for name in ("done", "warning", "failed", "running") if counts.get(name)) or "无"
    failures = [f"  ✗ {item.get('label') or item.get('key')}：{item.get('detail') or '未记录原因'}"
                for item in items if item.get("status") == "failed"]
    labels = [str(it.get("label") or it.get("key") or "") for it in items]
    try:
        import platform as _platform
        system = _platform.platform()
    except Exception:
        system = ""
    header = [
        "小河狸首席执行官 · 税局同步诊断日志",
        f"导出版本：{APP_VERSION}",
        f"导出时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"电脑系统：{system}",
        f"任务编号：{job_id}",
        f"数据公司：{opts.get('company_name') or state.get('company_name') or ''}"
        f"（税号 {opts.get('tax_id') or ''}）",
        f"税局入口：{opts.get('home') or ''}",
        f"办税浏览器：{opts.get('browser') or '自动选择'}{(' · ' + str(opts.get('browser_path'))) if opts.get('browser_path') else ''}",
        f"查询区间：{opts.get('from') or ''} 至 {opts.get('to') or ''}",
        f"勾选项目：{'、'.join(labels)}",
        f"任务阶段：{state.get('stage') or ''}",
        f"失败原因：{state.get('error') or ''}",
        f"步骤结果：{summary}",
        *failures,
        "",
        "=" * 60,
        "",
    ]
    # 日志尾部通常已经够定位问题；完整日志过大时只导出后 3000 行
    body = "\n".join(lines[-3000:])
    safe_company = re.sub(r"[\\/:*?\"<>|\\s]+", "_", str(opts.get("company_name") or "")).strip("_") or "任务"
    name = f"首席执行官同步日志_{safe_company}_{job_id}.txt"
    return jsonify({"success": True, "data": {"log": "\n".join(header) + body, "name": name}})


_ETAX_INGEST_LOCK = threading.Lock()


@app.route("/api/etax/ingest", methods=["POST"])
def api_etax_ingest():
    """把采集产物喂给现有导入链路（发票明细 / 用途确认 / 申报表 / 原件）。"""
    mods = _etax_modules()
    if not mods["jobs"]:
        return jsonify({"success": False, "error": "采集模块未加载：" + (mods.get("error") or "")}), 503
    payload = request.get_json(silent=True) or {}
    job_id = (payload.get("job_id") or "").strip()
    if not re.fullmatch(r"\d{8}_\d{6}_[a-f0-9]{6}", job_id):
        return jsonify({"success": False, "error": "同步任务号无效"}), 400
    state = mods["jobs"].read_state(job_id)
    if state.get("stage") != "done":
        return jsonify({"success": False, "error": "未找到已完成的同步任务"}), 400
    result = state.get("result") or {}

    company_id = _etax_job_company_id(job_id)
    if company_id is None:
        return jsonify({"success": False, "error": "同步任务未记录目标公司，无法安全导入"}), 400
    ok, message = require_company_ready(company_id)
    if not ok:
        return jsonify({"success": False, "error": message}), 400

    with _ETAX_INGEST_LOCK:
        if job_id in (_etax_state().get("ingested_jobs") or []):
            return jsonify({"success": True, "data": {"skipped": True, "summary": "该任务已入库"}})
        stats = _ingest_etax_result(company_id, result)
        _etax_remember(job_id, stats["summary"], complete=not stats["errors"])
    return jsonify({"success": True, "data": stats})


# ---------------------------------------------------------------------------
# 网银同步（v1.4.6 自「小河狸资金助手 1.8.7」移植）
# 架构与电子税务局同步一致：采集跑在独立子进程（Playwright 驱动网银浏览器），
# 主进程只负责起任务、读状态文件、把下载文件自动入账（流水 → bank_txns，回单 → documents）。
# ---------------------------------------------------------------------------

_BANK: dict[str, Any] = {}


def _bank_modules() -> dict[str, Any]:
    """懒加载网银同步模块：缺 playwright 时只有本功能不可用，不拖垮主界面。"""
    if not _BANK:
        try:
            from . import bank_job, bank_parsers, bank_sync, bank_sync_import
            from .bank_flows import browser as bank_browser
            from .bank_sync_boc import CHINA_TIME, validate_period

            _BANK.update(job=bank_job, parsers=bank_parsers, sync=bank_sync,
                         importer=bank_sync_import, browser=bank_browser,
                         china_time=CHINA_TIME, validate_period=validate_period, error="")
        except Exception as exc:  # pragma: no cover - 打包缺依赖时的兜底
            logger.exception("网银同步模块不可用")
            _BANK.update(error=str(exc))
    return _BANK


@contextmanager
def _bank_conn():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _bank_account_key(company_id: int, account_no: str) -> str:
    """凭据/流程的账户标识：CEO 的账户没有整数 id，用 公司 + 完整账号 归一。"""
    mods = _bank_modules()
    parsers = mods.get("parsers")
    clean = parsers.statement_account_no(account_no or "") if parsers else ""
    return f"{company_id}:{clean or (account_no or '').strip()}"


def _bank_account_row(conn, company_id: int, account_no: str):
    if not account_no:
        return None
    return conn.execute(
        "SELECT account_no FROM bank_accounts WHERE company_id=? AND account_no=? "
        "UNION SELECT account_no FROM bank_txns WHERE company_id=? AND account_no=? LIMIT 1",
        (company_id, account_no, company_id, account_no),
    ).fetchone()


@app.route("/api/bank-sync", methods=["GET", "POST", "DELETE"])
def bank_sync_session():
    """网银同步（v1.4.6 移植自资金助手 1.8.7）：子进程 + 文件协议，主进程自动入账。"""
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    if request.method != "GET" and request.headers.get("Sec-Fetch-Site") not in {None, "same-origin"}:
        return jsonify({"success": False, "error": "请在首席执行官页面操作网银同步"}), 403
    mods = _bank_modules()
    if mods.get("error"):
        return jsonify({"success": False, "error": "网银同步模块未加载：" + mods["error"]}), 503
    bank_job = mods["job"]
    bank_sync = mods["sync"]
    bank_parsers = mods["parsers"]
    bank_sync_import = mods["importer"]
    bank_browser = mods["browser"]

    payload = request.get_json(silent=True) or {}
    action = payload.get("action")
    if request.method == "POST" and action == "browser_status":
        try:
            exe, kind = bank_browser.find_browser(
                str(payload.get("browser") or "").strip(), str(payload.get("browser_path") or "").strip())
            return jsonify({"success": True, "data": {
                "found": True, "kind": kind, "path": str(exe), "name": exe.name}})
        except bank_browser.BrowserError as exc:
            return jsonify({"success": True, "data": {"found": False, "error": str(exc)}})

    job_id = None
    just_started = False
    if request.method == "POST" and action in {"start", "save_credentials", "forget_credentials",
                                               "workflow_status", "credential_status"}:
        incremental = action == "start" and payload.get("incremental") is True
        sync_dates = None
        if action == "start" and not incremental and ("start_date" in payload or "end_date" in payload):
            try:
                sync_dates = (date.fromisoformat(str(payload.get("start_date") or "").strip()),
                              date.fromisoformat(str(payload.get("end_date") or "").strip()))
                if not sync_dates[0] <= sync_dates[1] <= datetime.now(mods["china_time"]).date():
                    raise ValueError
            except ValueError:
                return jsonify({"success": False, "error": "请选择完整的查询起止日期，结束日期不能晚于今天"}), 400
        manual = bool(sync_dates) or payload.get("manual") is True or incremental
        period = None
        try:
            company_id = int(payload.get("company_id") or 0)
            account_no = str(payload.get("account_id") or payload.get("account_no") or "").strip()
            url = bank_sync.portal_url(str(payload.get("bank") or "").strip(), str(payload.get("url") or "").strip())
            days = int(payload.get("days", 7))
            if not 1 <= days <= 90:
                raise ValueError("invalid period")
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "请选择账户、银行并填写有效的 HTTPS 网银地址"}), 400
        with _bank_conn() as conn:
            account = _bank_account_row(conn, company_id, account_no)
            max_txn = conn.execute(
                "SELECT MAX(txn_date) AS mx FROM bank_txns WHERE company_id=? AND account_no=?",
                (company_id, account_no)).fetchone()
        if not account:
            return jsonify({"success": False, "error": "请先选择本次同步的收款或付款账户"}), 400
        account_key = _bank_account_key(company_id, account_no)
        if incremental:
            today = datetime.now(mods["china_time"]).date()
            cursor = max((v for v in ((max_txn["mx"] if max_txn else "") or "",) if v), default="")
            sync_dates = bank_sync.incremental_sync_dates(cursor, today, fallback_days=days)
            manual = True
        bank_code = next((code for code, target in bank_sync.PORTALS.items() if target == url), "other")
        browser_choice = str(payload.get("browser") or "").strip().lower() if bank_code == "other" else ""
        browser_path = str(payload.get("browser_path") or "").strip() if browser_choice == "custom" else ""
        if action == "start" and bank_code == "other":
            try:
                bank_browser.find_browser(browser_choice, browser_path)
            except bank_browser.BrowserError as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
        if action == "start" and bank_code != "other" and not sync_dates:
            return jsonify({"success": False, "error": "内置银行按日期同步，请先选择查询起止日期"}), 400
        if action == "start" and url == bank_sync.PORTALS["boc"] and (sync_dates or not manual):
            today = datetime.now(mods["china_time"]).date()
            try:
                raw_start = str(payload.get("start_date") or "").strip()
                raw_end = str(payload.get("end_date") or "").strip()
                if not incremental and bool(raw_start) != bool(raw_end):
                    raise ValueError("请选择完整的起止日期")
                period = sync_dates or (today - timedelta(days=days - 1), today)
            except ValueError:
                return jsonify({"success": False, "error": "请选择有效的中国银行查询起止日期"}), 400
            try:
                mods["validate_period"](*period, today)
            except ValueError as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
        if sync_dates and not bank_parsers.statement_account_no(account_no):
            return jsonify({"success": False, "error": "请先在首席执行官填写目标账户的完整银行账号"}), 400
        if action in {"start", "workflow_status"}:
            last_job = bank_job.latest_job_id()
            if last_job:
                try:
                    bank_sync_import.reconcile(last_job, _bank_conn)
                except Exception:
                    logger.exception("网银同步入账回执刷新失败")
        workflow_id = ""
        rule_key = bank_sync_import.workflow_key(company_id, account_key, url)
        with _bank_conn() as conn:
            candidates = bank_sync_import.load_workflows(conn, rule_key)
        workflow_id, candidate = bank_sync_import.best_workflow(candidates)
        if action == "workflow_status":
            return jsonify({"success": True, "data": {"count": len(candidates),
                                                       "steps": len(candidate.get("rule", {}).get("steps", []))}})
        if action != "start":
            if url not in bank_sync.PORTALS.values():
                return jsonify({"success": False, "error": "当前网银使用手工登录"}), 400
            if action == "credential_status":
                try:
                    values = bank_sync.read_credentials(url, account_key)
                except Exception:
                    values = None
                client_no, username, password = values if values else ("", "", "")
                return jsonify({"success": True, "data": {
                    "saved": bool(values), "client_no": client_no, "username": username,
                    "has_password": bool(password),
                    "rpa_available": bool(bank_sync.rpa_migrate.load(bank_code)),
                }})
            try:
                if action == "forget_credentials":
                    bank_sync.forget_credentials(url, account_key)
                else:
                    password = str(payload.get("password") or "")
                    if not password:
                        try:
                            previous = bank_sync.read_credentials(url, account_key)
                        except Exception:
                            previous = None
                        if previous and previous[2]:
                            password = previous[2]
                    credentials = (str(payload.get("client_no") or "").strip(),
                                   str(payload.get("username") or "").strip(), password)
                    bank_sync.write_credentials(url, account_key, *credentials)
                    if bank_sync.read_credentials(url, account_key) != credentials:
                        return jsonify({"success": False, "error": "凭据写入后无法读回，请检查 Windows 凭据管理器"}), 500
            except ValueError as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
            except Exception:
                return jsonify({"success": False, "error": "Windows 凭据管理器不可用，请在网银窗口手工登录"}), 500
            return jsonify({"success": True})
        if period:
            workflow_id, rule = "", {}
        elif bank_code != "other":
            workflow_id, rule = "", {}
        elif sync_dates:
            rule = candidate.get("rule", {})
            if payload.get("demonstrate") is True:
                workflow_id, rule = "", {}
        elif manual:
            rule = {}
        elif candidates:
            rule = candidate.get("rule", {})
        else:
            rule = {}
        started = bank_job.start_job({
            "url": url, "company_id": company_id, "account_id": account_key,
            "account_no": account_no, "rule": rule, "days": days, "manual": manual,
            "period": [period[0].isoformat(), period[1].isoformat()] if period else None,
            "sync_dates": [day.isoformat() for day in sync_dates] if sync_dates else None,
            "workflow_id": workflow_id if sync_dates else "",
            "bank": bank_code, "browser": browser_choice, "browser_path": browser_path,
        })
        if not started.get("ok"):
            return jsonify({"success": False, "error": started.get("error") or "无法启动同步进程"}), 409
        job_id = started["job_id"]
        just_started = True
    else:
        scope = {}
        if request.method == "GET" and request.args.get("account_id"):
            try:
                q_company = int(request.args.get("company_id") or 1)
            except (TypeError, ValueError):
                q_company = 1
            scope = {"company_id": q_company,
                     "account_id": _bank_account_key(q_company, str(request.args.get("account_id") or ""))}
        job_id = bank_job.current_job_id() or bank_job.latest_job_id(**scope)
    if not job_id:
        return jsonify({"success": True, "data": None})

    data = bank_job.describe(job_id)
    alive = bool(data.get("alive")) and data.get("state") not in bank_job.TERMINAL
    if request.method == "DELETE":
        bank_job.cancel(job_id)
    elif request.method == "POST" and action == "imported":
        target_job = str(payload.get("session_id") or "").strip()
        if not (target_job and bank_job.job_dir(target_job).is_dir()):
            target_job = job_id
        bank_job.mark_imported(target_job, str(payload.get("id") or "").strip())
    elif request.method == "POST" and not just_started:
        if not alive:
            return jsonify({"success": False, "error": "本次同步已结束，请重新打开网银"}), 409
        if action == "export":
            label = str(payload.get("label") or "").strip()
            if not bank_sync.EXPORT_TEXT.fullmatch(label):
                return jsonify({"success": False, "error": "请填写网银页面上的下载或导出按钮文字"}), 400
            bank_job.send(job_id, {"command": "export", "label": label})
        elif action in {"save_recording", "record", "replay", "retry_portal", "focus"}:
            bank_job.send(job_id, {"command": action})
        else:
            return jsonify({"success": False, "error": f"不支持的网银操作：{action or '空'}"}), 400

    data = bank_sync_import.reconcile(job_id, _bank_conn)
    data.update(id=job_id, saved_steps=data.get("saved_steps", 0), saved_kinds=data.get("saved_kinds", []))
    return jsonify({"success": True, "data": data})


@app.route("/api/bank-sync/log/<job_id>")
def bank_sync_log(job_id: str):
    """同步子进程的诊断日志（打包版没有控制台，崩溃栈只在这里）。"""
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    if not re.fullmatch(r"[0-9A-Za-z_]+", job_id or ""):
        return jsonify({"success": False, "error": "无效的任务编号"}), 400
    mods = _bank_modules()
    if mods.get("error"):
        return jsonify({"success": False, "error": mods["error"]}), 503
    text = mods["job"].log_tail(job_id)
    return jsonify({"success": True, "data": {"log": text or "（暂无日志）"}})


def _bank_log_export_dir() -> Path:
    home = Path(os.path.expanduser("~"))
    for rel in ("Desktop", "桌面", "OneDrive/Desktop", "OneDrive/桌面", "Downloads", "下载"):
        candidate = home / rel
        if candidate.is_dir():
            return candidate
    return home


@app.route("/api/bank-sync/log/export", methods=["POST"])
def bank_sync_log_export():
    """把这次网银同步的诊断日志导成 txt 放到桌面，方便直接发给助手分析。"""
    import platform as _platform

    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    mods = _bank_modules()
    if mods.get("error"):
        return jsonify({"success": False, "error": mods["error"]}), 503
    bank_job = mods["job"]
    payload = request.get_json(silent=True) or {}
    job_id = str(payload.get("job_id") or request.args.get("job_id") or "").strip()
    if not job_id:
        job_id = str(bank_job.latest_job_id() or "")
    if not job_id or not re.fullmatch(r"[0-9A-Za-z_]+", job_id):
        return jsonify({"success": False, "error": "这次还没有同步任务，没有日志可导出"}), 400
    job_dir = bank_job.job_dir(job_id)
    if not job_dir.is_dir():
        return jsonify({"success": False, "error": "找不到这次任务的目录"}), 404
    state = bank_job.read_state(job_id) or {}
    described = bank_job.describe(job_id) or {}
    bank_names = {"boc": "中国银行", "bocd": "成都银行", "icbc": "工商银行"}
    bank = str(state.get("bank") or "")
    bank_label = bank_names.get(bank, "其他银行")
    dates = state.get("sync_dates") or []
    span = f"{dates[0]} 至 {dates[1]}" if len(dates) == 2 else "（未指定）"
    lines = [
        "首席执行官 · 网银同步诊断日志",
        f"导出版本：{APP_VERSION}",
        f"导出时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"电脑系统：{_platform.platform()}",
        f"任务编号：{job_id}",
        f"银行：{bank_label}（{bank or 'other'}）",
        f"网银地址：{state.get('url') or ''}",
        f"账户尾号：{state.get('account_tail') or ''}",
        f"查询区间：{span}",
        f"任务状态：{state.get('state') or ''}",
        f"当前消息：{state.get('message') or ''}",
        "状态标记：登录 {0} · 自动执行 {1} · 结果 {2}".format(
            state.get("login_status") or "-", state.get("replay_status") or "-",
            state.get("replay_outcome") or "-"),
    ]
    phases = described.get("phases") or state.get("phases") or []
    if phases:
        lines.append("阶段进度：")
        marks = {"done": "✓", "failed": "✗", "warning": "!", "running": "●", "pending": "○"}
        for phase in phases:
            detail = f" {phase.get('detail')}" if phase.get("detail") else ""
            lines.append(f"  {marks.get(phase.get('status'), '·')} {phase.get('label') or phase.get('key')}"
                         f"：{phase.get('status') or ''}{detail}")
    auto = described.get("auto_import") or state.get("auto_import") or {}
    if auto:
        lines.append(
            f"自动入账：流水 {auto.get('inserted', 0)} 笔（重复 {auto.get('duplicated', 0)}）"
            f" · 回单 {auto.get('receipt_inserted', 0)} 张（匹配 {auto.get('receipt_matched', 0)}）"
            f" · 待核对文件 {len(described.get('files') or [])} 个")
    lines += ["", "=" * 60, "【运行日志】（完整）", "=" * 60,
              bank_job.log_tail(job_id, lines=100000) or "（暂无日志）",
              "", "=" * 60, "【状态快照 state.json】", "=" * 60]
    try:
        snapshot = {k: v for k, v in state.items() if k != "alive"}
        lines.append(json.dumps(snapshot, ensure_ascii=False, indent=1, default=str))
    except Exception:
        lines.append("（state.json 无法序列化）")
    try:
        app_log = get_log_path()
        raw = app_log.read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]
        keep = [ln for ln in raw if ln.strip() and "werkzeug" not in ln][-120:]
        if keep:
            lines += ["", "=" * 60, "【应用日志·最后 120 条（已过滤轮询请求）】", "=" * 60]
            lines.extend(keep)
    except Exception:
        pass
    filename = f"首席执行官网银同步日志_{bank_label}_{job_id}.txt"
    try:
        target = _bank_log_export_dir() / filename
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as exc:
        return jsonify({"success": False, "error": f"保存失败：{exc}"}), 500
    return jsonify({"success": True, "data": {"path": str(target), "name": filename}})


@app.route("/api/bank-sync/files/<job_id>/<file_id>")
def bank_sync_file(job_id: str, file_id: str):
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    mods = _bank_modules()
    if mods.get("error"):
        return jsonify({"success": False, "error": mods["error"]}), 503
    bank_job = mods["job"]
    if file_id in bank_job.imported_ids(job_id):
        return jsonify({"success": False, "error": "该文件已确认导入"}), 404
    path = bank_job.file_path(job_id, file_id)
    if path is None:
        return jsonify({"success": False, "error": "该文件不在待导入列表中"}), 404
    name = next((item.get("name") for item in bank_job.describe(job_id).get("files", [])
                 if item.get("id") == file_id), path.name)
    result = send_file(path, download_name=str(name), mimetype="application/octet-stream", max_age=0)
    result.headers["Cache-Control"] = "no-store"
    return result


# ---------------------------------------------------------------------------
# skill 只读端点（§7，守卫照发票助手 1.6.0）
# ---------------------------------------------------------------------------

@app.route("/api/skill/health")
def api_skill_health():
    return jsonify({"service": SERVICE_NAME, "version": APP_VERSION, "ok": True})


@app.route("/api/skill/info")
def api_skill_info():
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    return jsonify({
        "success": True,
        "service": SERVICE_NAME,
        "display_name": "首席执行官",
        "version": APP_VERSION,
        "endpoints": ["/api/skill/health", "/api/skill/info", "/api/skill/companies",
                      "/api/skill/ceo-brief?company_id=<id>"],
        "description": "老板经营驾驶舱（只读）：现金跑道/应收/账龄/回款/周报",
    })


@app.route("/api/skill/companies")
def api_skill_companies():
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT id, name FROM companies ORDER BY id").fetchall()
    finally:
        conn.close()
    return jsonify({"success": True, "companies": [dict(row) for row in rows]})


@app.route("/api/skill/ceo-brief")
def api_skill_ceo_brief():
    if not is_local_request():
        return jsonify({"success": False, "error": "local access only"}), 403
    company_id = company_id_from()
    latest = briefing.latest_briefing(DB_PATH, company_id)
    if not latest:
        return jsonify({"success": False, "error": "尚无周报"}), 404
    return jsonify({"success": True, "company_id": company_id, **latest})


from .business_api import register as register_business
register_business(app, DB_PATH, company_id_from, require_company_ready)
