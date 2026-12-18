"""首席执行官 · 数据体检与恢复工具

用途：帮用户判断"数据到底在哪、还在不在、是不是空壳"，并把找到的库安全地放回去。

用法：
    python tools/ceo_data_doctor.py scan                 # 扫描本机所有可能的数据位置
    python tools/ceo_data_doctor.py scan --path D:\\备份  # 只扫指定目录（递归）
    python tools/ceo_data_doctor.py inspect <db路径>      # 体检单个数据库
    python tools/ceo_data_doctor.py restore <源db> --yes  # 恢复到当前用户的数据目录

设计原则：
- 全程只读打开数据库，不在别人的库上产生任何写入。
- restore 默认是演练（dry-run），必须显式 --yes 才动手；动手前先备份现有库。
- 不猜路径：只检查已知的几个落点，找不到就明说找不到。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

APP_DIR_NAME = "首席执行官"
LEGACY_DIR_NAME = "小河狸首席执行官"
DB_NAME = "ceo_assistant.db"
PROCESS_NAME = "首席执行官.exe"

KEY_TABLES = [
    ("companies", "公司"),
    ("invoice_rows", "发票主记录"),
    ("invoice_items", "发票明细行"),
    ("bank_txns", "银行流水"),
    ("documents", "附件/合同"),
    ("contracts", "合同"),
    ("projects", "项目"),
    ("import_batches", "导入批次"),
]

SQLITE_MAGIC = b"SQLite format 3\x00"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} GB"


def ro_connect(db: Path) -> sqlite3.Connection:
    """只读打开。中文路径走 URI，必须转成 posix 并做百分号编码。"""
    uri = "file:" + quote(db.as_posix(), safe="/:") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=2.0)
    con.text_factory = str
    return con


def probe(db: Path) -> dict:
    """体检一个库：返回大小/时间/表数/关键表行数/公司/最新导入时间。"""
    info = {
        "path": db,
        "size": db.stat().st_size,
        "mtime": datetime.fromtimestamp(db.stat().st_mtime),
        "ok": False,
        "error": "",
        "tables": 0,
        "rows": {},
        "companies": [],
        "last_import": "",
    }
    try:
        with open(db, "rb") as f:
            if f.read(16) != SQLITE_MAGIC:
                info["error"] = "不是 SQLite 文件（文件头不对）"
                return info
    except OSError as e:
        info["error"] = f"读不到文件：{e}"
        return info

    try:
        con = ro_connect(db)
        cur = con.cursor()
        cur.execute("select name from sqlite_master where type='table'")
        names = {r[0] for r in cur.fetchall()}
        info["tables"] = len(names)
        for table, _label in KEY_TABLES:
            if table in names:
                try:
                    info["rows"][table] = cur.execute(
                        f'select count(*) from "{table}"'
                    ).fetchone()[0]
                except sqlite3.DatabaseError:
                    info["rows"][table] = -1
        if "companies" in names:
            try:
                info["companies"] = [
                    r[0] for r in cur.execute("select name from companies limit 8")
                ]
            except sqlite3.DatabaseError:
                pass
        if "import_batches" in names:
            try:
                row = cur.execute("select max(imported_at) from import_batches").fetchone()
                info["last_import"] = row[0] or ""
            except sqlite3.DatabaseError:
                pass
        con.close()
        info["ok"] = True
    except sqlite3.DatabaseError as e:
        info["error"] = f"打不开：{e}"
    return info


def verdict(info: dict) -> str:
    """一句话结论，用于快速判断这份库值不值得救。"""
    if not info["ok"]:
        return "无法读取"
    inv = info["rows"].get("invoice_rows", 0) or 0
    bank = info["rows"].get("bank_txns", 0) or 0
    docs = info["rows"].get("documents", 0) or 0
    if inv == 0 and bank == 0:
        return "空壳（新装库，没有业务数据）"
    if inv + bank < 20 and docs == 0:
        return "近乎空库（只有零星测试数据）"
    return "有业务数据"


def candidate_dirs() -> list[Path]:
    """所有已知落点：exe 版、老版本、商店容器、多用户账户、文档目录。"""
    dirs: list[Path] = []
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    dirs += [local / APP_DIR_NAME, local / LEGACY_DIR_NAME, local / (LEGACY_DIR_NAME + "-已迁移备份")]

    packages = local / "Packages"
    if packages.is_dir():
        for pkg in packages.iterdir():
            if not pkg.is_dir():
                continue
            dirs += [
                pkg / "LocalCache" / "Local" / APP_DIR_NAME,
                pkg / "LocalCache" / "Roaming" / APP_DIR_NAME,
                pkg / "LocalState" / APP_DIR_NAME,
                pkg / "LocalState",
            ]

    users = Path("C:/Users")
    if users.is_dir():
        for u in users.iterdir():
            if u.is_dir() and u.name not in {"Public", "Default", "Default User", "All Users"}:
                dirs += [u / "AppData" / "Local" / APP_DIR_NAME, u / "AppData" / "Local" / LEGACY_DIR_NAME]

    dirs.append(Path.home() / "Documents" / APP_DIR_NAME)
    return dirs


def scan(extra: list[Path]) -> int:
    seen: set[str] = set()
    found: list[dict] = []

    def add(db: Path) -> None:
        key = str(db).lower()
        if key in seen:
            return
        seen.add(key)
        found.append(probe(db))

    for d in candidate_dirs():
        if not d.is_dir():
            continue
        db = d / DB_NAME
        if db.is_file():
            add(db)
        for bak in sorted(d.glob("ceo_assistant*.db")):
            add(bak)
        bdir = d / "backups"
        if bdir.is_dir():
            for bak in sorted(bdir.rglob("*.db")):
                add(bak)

    for root in extra:
        if root.is_file() and root.suffix.lower() == ".db":
            add(root)
        elif root.is_dir():
            for db in root.rglob("ceo_assistant*.db"):
                add(db)

    if not found:
        print("没有找到任何 ceo_assistant*.db。")
        print("下一步：查 C 盘『以前的版本』(卷影副本)，或用 DiskGenius/Recuva 按 *.db 扫描。")
        return 1

    found.sort(key=lambda x: (x["size"]), reverse=True)
    print(f"共找到 {len(found)} 个数据库文件（按体积降序）：\n")
    for i, info in enumerate(found, 1):
        print(f"[{i}] {verdict(info)}")
        print(f"    路径  {info['path']}")
        print(f"    大小  {human_size(info['size'])}   修改 {info['mtime']:%Y-%m-%d %H:%M}")
        if info["ok"]:
            rows = "  ".join(
                f"{label}={info['rows'].get(t, 0)}" for t, label in KEY_TABLES[:5]
            )
            print(f"    内容  {rows}")
            if info["companies"]:
                print(f"    公司  {'、'.join(info['companies'])}")
            if info["last_import"]:
                print(f"    最后导入  {info['last_import']}")
        else:
            print(f"    状态  {info['error']}")
        print()
    return 0


def inspect(db: Path) -> int:
    info = probe(db)
    print(f"文件      {info['path']}")
    print(f"大小      {human_size(info['size'])}")
    print(f"修改时间  {info['mtime']:%Y-%m-%d %H:%M:%S}")
    if not info["ok"]:
        print(f"结论      {info['error']}")
        return 1
    print(f"表数量    {info['tables']}")
    print(f"结论      {verdict(info)}")
    print("\n关键表行数：")
    for table, label in KEY_TABLES:
        n = info["rows"].get(table)
        if n is not None:
            print(f"  {label:<10} {table:<16} {n:>8}")
    if info["companies"]:
        print("\n公司：")
        for c in info["companies"]:
            print(f"  - {c}")
    if info["last_import"]:
        print(f"\n最后导入时间  {info['last_import']}")

    if info["rows"].get("bank_txns"):
        try:
            con = ro_connect(db)
            r = con.execute("select min(txn_date), max(txn_date) from bank_txns").fetchone()
            print(f"银行流水区间  {r[0]} ~ {r[1]}")
            con.close()
        except sqlite3.DatabaseError:
            pass
    if info["rows"].get("invoice_rows"):
        try:
            con = ro_connect(db)
            r = con.execute("select min(inv_date), max(inv_date) from invoice_rows").fetchone()
            print(f"发票区间      {r[0]} ~ {r[1]}")
            con.close()
        except sqlite3.DatabaseError:
            pass

    side = [p.name for p in db.parent.glob(DB_NAME + "*") if p.name != DB_NAME]
    if side:
        print(f"\n注意：同目录还有 {', '.join(side)}，说明库可能被进程占用或有未合并的 WAL。")
    return 0


def running() -> bool:
    """tasklist 输出是系统 ANSI 代码页（中文 Windows 为 GBK），不能按 UTF-8 解。"""
    try:
        raw = subprocess.run(
            ["tasklist", "/NH", "/FO", "CSV"],
            capture_output=True, timeout=15,
        ).stdout
        text = raw.decode("mbcs", errors="ignore")
        return PROCESS_NAME.lower() in text.lower()
    except (OSError, subprocess.SubprocessError, LookupError):
        return False


def restore(src: Path, target_home: Path, assume_yes: bool) -> int:
    src = src.resolve()
    if not src.is_file():
        print(f"源文件不存在：{src}")
        return 1
    info = probe(src)
    print(f"源库      {src}")
    print(f"内容      {verdict(info)}")
    if not info["ok"]:
        print(f"拒绝恢复：{info['error']}")
        return 1
    if verdict(info).startswith("空壳"):
        print("拒绝恢复：这份是空库，恢复它等于把用户数据再清一次。")
        return 1

    dest_dir = target_home
    dest = dest_dir / DB_NAME
    print(f"目标      {dest}")

    if running():
        print(f"中止：{PROCESS_NAME} 正在运行。先完全退出应用（托盘也要退），再执行。")
        return 1

    plan = []
    if dest.exists():
        bak = dest.with_name(f"{DB_NAME}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        plan.append(f"备份现有库 → {bak}")
    plan.append(f"拷贝源库 → {dest}")
    if (src.parent / "data" / "documents").is_dir():
        plan.append("源目录带 data/documents 附件，建议恢复后手工合并（本工具不自动覆盖）")

    print("\n将要执行：")
    for line in plan:
        print(f"  - {line}")

    if not assume_yes:
        print("\n这是演练模式，未改动任何文件。确认无误后加 --yes 再执行。")
        return 0

    dest_dir.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        bak = dest.with_name(f"{DB_NAME}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(dest, bak)
        print(f"已备份 → {bak}")
    shutil.copy2(src, dest)
    print(f"已恢复 → {dest}")
    print("\n下一步：启动应用，核对【公司列表 / 发票条数 / 最后导入日期】三项是否与源库一致。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="首席执行官 数据体检与恢复")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="扫描所有可能的数据位置")
    p_scan.add_argument("--path", action="append", default=[], help="额外扫描的目录或 db，可重复")

    p_inspect = sub.add_parser("inspect", help="体检单个数据库")
    p_inspect.add_argument("db")

    p_restore = sub.add_parser("restore", help="把找到的库恢复回数据目录")
    p_restore.add_argument("db")
    p_restore.add_argument("--target-home", default="", help="默认 %%LOCALAPPDATA%%\\首席执行官")
    p_restore.add_argument("--yes", action="store_true", help="真正执行（默认只演练）")

    args = parser.parse_args()

    if args.cmd == "scan":
        return scan([Path(p) for p in args.path])
    if args.cmd == "inspect":
        return inspect(Path(args.db))
    if args.cmd == "restore":
        home = Path(args.target_home) if args.target_home else (
            Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_DIR_NAME
        )
        return restore(Path(args.db), home, args.yes)
    return 1


if __name__ == "__main__":
    sys.exit(main())
