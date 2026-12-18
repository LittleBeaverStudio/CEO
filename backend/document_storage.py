"""原件归档目录：data/documents/<类别>/<公司>/<原文件名>_<短ID>.<ext>。

- documents.stored_name 存相对 data/documents 的路径（用 / 分隔）；旧版平铺的纯文件名仍可直接解析。
- 启动时 migrate_flat_files() 把历史平铺原件移动到分类目录：只移动不删除，重名不覆盖，失败自动回滚。
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

KIND_FOLDERS = {"contract": "合同", "invoice": "发票", "receipt": "回单"}
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL",
             *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_EXT = re.compile(r"^\.[a-z0-9]{1,10}$")


def documents_root(home) -> Path:
    return Path(home) / "data" / "documents"


def safe_part(text, limit: int = 60) -> str:
    """把公司名/文件名里 Windows 不允许的字符压成下划线，并截断到安全长度。"""
    value = _UNSAFE.sub("_", str(text or "")).strip().strip(".")
    value = value[:limit].strip().strip(".")
    if not value or value in {".", ".."}:
        return "未命名"
    if value.upper() in _RESERVED:
        value = "_" + value
    return value


def kind_folder(kind) -> str:
    kind = str(kind or "")
    return KIND_FOLDERS.get(kind) or safe_part(kind or "其他", 20)


def company_folder(name, company_id) -> str:
    if name is not None and str(name).strip():
        return safe_part(name, 40)
    return f"公司{company_id}"


def relative_name(conn, company_id, kind, filename, token) -> str:
    """生成新原件的相对路径：<类别>/<公司>/<原文件名>_<短ID>.<ext>。"""
    row = conn.execute("SELECT name FROM companies WHERE id=?", (company_id,)).fetchone()
    folder = company_folder(row[0] if row else "", company_id)
    original = Path(str(filename or "")).name
    stem = safe_part(Path(original).stem or "原件", 60)
    suffix = Path(original).suffix.lower()
    if not _EXT.match(suffix):
        suffix = ""
    return "/".join([kind_folder(kind), folder, f"{stem}_{token}{suffix}"])


def resolve(home, stored_name) -> Path:
    """把 stored_name 解析为磁盘路径（同时兼容旧版平铺文件名和新版分类相对路径）。"""
    root = documents_root(home)
    parts = [p for p in str(stored_name or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError("原件路径无效")
    path = root.joinpath(*parts)
    root_real, path_real = root.resolve(), path.resolve()
    if path_real != root_real and root_real not in path_real.parents:
        raise ValueError("原件路径无效")
    return path


def migrate_flat_files(conn, home) -> dict:
    """把旧版平铺在 data/documents 根目录的原件归到 类别/公司 子目录。

    只移动文件（同盘改名，不改内容）；目标重名时自动加长随机后缀，不覆盖已有文件；
    任何一步失败都会把已移动的文件移回原处并回滚数据库。返回 {'moved','missing','orphans'}。
    """
    root = documents_root(home)
    stats = {"moved": 0, "missing": 0, "orphans": 0}
    if not root.is_dir():
        return stats
    rows = conn.execute(
        "SELECT id, company_id, kind, file_name, stored_name FROM documents "
        "WHERE stored_name IS NOT NULL AND stored_name<>'' ORDER BY id"
    ).fetchall()
    companies = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM companies").fetchall()}
    occupied: set[str] = set()
    referenced: set[str] = set()
    plan: list[tuple[int, str, str, Path, Path]] = []
    for doc_id, company_id, kind, file_name, stored_name in rows:
        stored = str(stored_name)
        if "/" in stored or "\\" in stored:
            occupied.add(stored.replace("\\", "/"))
            continue
        referenced.add(stored)
        src = root / stored
        if not src.is_file():
            stats["missing"] += 1
            continue
        folder = [kind_folder(kind), company_folder(companies.get(company_id), company_id)]
        ext = Path(stored).suffix.lower()
        if not _EXT.match(ext):
            ext = ""
        stem = safe_part(Path(str(file_name or stored)).stem or Path(stored).stem or "原件", 60)
        base_token = Path(stored).stem or uuid.uuid4().hex[:8]
        token = base_token[:8]
        candidate = "/".join(folder + [f"{stem}_{token}{ext}"])
        step = 1
        while candidate in occupied or root.joinpath(*candidate.split("/")).exists():
            if 8 + 4 * step < len(base_token):
                token = base_token[:8 + 4 * step]
            else:
                token = uuid.uuid4().hex[:8]
            candidate = "/".join(folder + [f"{stem}_{token}{ext}"])
            step += 1
        occupied.add(candidate)
        plan.append((doc_id, stored, candidate, src, root.joinpath(*candidate.split("/"))))
    root_files = {p.name for p in root.iterdir() if p.is_file()}
    stats["orphans"] = len(root_files - referenced)
    if not plan:
        return stats
    moved: list[tuple[int, str, str, Path, Path]] = []
    try:
        for item in plan:
            dst = item[4]
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(item[3], dst)
            moved.append(item)
        for doc_id, old, new, src, dst in moved:
            cur = conn.execute("UPDATE documents SET stored_name=? WHERE id=? AND stored_name=?",
                               (new, doc_id, old))
            if cur.rowcount != 1:
                raise RuntimeError(f"原件迁移更新记录失败：{doc_id}")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        for doc_id, old, new, src, dst in reversed(moved):
            try:
                if dst.exists() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(dst, src)
            except OSError:
                pass
        raise
    stats["moved"] = len(moved)
    try:
        backup_dir = Path(home) / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        log_file = backup_dir / f"documents_layout_{datetime.now():%Y%m%d_%H%M%S}.json"
        log_file.write_text(json.dumps(
            {"moved": [{"id": a, "old": b, "new": c} for a, b, c, _, _ in moved]},
            ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return stats