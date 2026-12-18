# -*- coding: utf-8 -*-
"""首席执行官 · 数据恢复（免安装图形版）

给最终用户使用：双击打开，自动找齐本机所有可恢复的数据副本，
按时间/数据量排好，标出建议恢复的那一份，点一下就能恢复。

打包：
    python -m PyInstaller --noconfirm --onefile --windowed ^
        --icon app.ico --name "首席执行官数据恢复" ^
        --distpath dist_installer --workpath build/recovery --specpath build/recovery ^
        tools/ceo_data_recovery.py
"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import quote

APP_DIR = "首席执行官"
LEGACY_DIR = "小河狸首席执行官"
DB = "ceo_assistant.db"
PROCESS = "首席执行官.exe"

FONT = "Microsoft YaHei UI"
C_BG = "#FFFFFF"
C_PANEL = "#F6F7F9"
C_TEXT = "#1F2329"
C_MUTED = "#6B7280"
C_OK = "#0F6E56"
C_OK_BG = "#E8F5F0"
C_WARN = "#A32D2D"
C_ACCENT = "#185FA5"


def local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))


def human_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if f < 1024 or unit == "GB":
            return f"{f:.1f} {unit}" if unit != "B" else f"{int(f)} B"
        f /= 1024
    return f"{f:.1f} GB"


class Item:
    __slots__ = ("path", "kind", "size", "mtime", "ok", "error", "rows",
                 "companies", "last_import", "has_docs", "is_current", "recommend")

    def __init__(self, path: Path, kind: str):
        self.path = path
        self.kind = kind
        self.size = 0
        self.mtime = datetime.fromtimestamp(0)
        self.ok = False
        self.error = ""
        self.rows: dict[str, int] = {}
        self.companies: list[str] = []
        self.last_import = ""
        self.has_docs = False
        self.is_current = False
        self.recommend = False

    @property
    def score(self) -> int:
        return (self.rows.get("invoice_rows", 0) or 0) + (self.rows.get("bank_txns", 0) or 0)

    @property
    def is_empty(self) -> bool:
        return self.ok and self.score == 0

    @property
    def label(self) -> str:
        if not self.ok:
            return "无法读取"
        if self.is_current:
            return "当前库"
        if self.is_empty:
            return "空库"
        if self.recommend:
            return "★ 建议"
        return "可恢复"


def probe(path: Path, kind: str, current: Path) -> Item:
    it = Item(path, kind)
    try:
        st = path.stat()
        it.size = st.st_size
        it.mtime = datetime.fromtimestamp(st.st_mtime)
    except OSError as e:
        it.error = f"读不到：{e}"
        return it

    it.is_current = path.resolve() == current.resolve() if current.exists() else False
    it.has_docs = (path.parent / "data" / "documents").is_dir()

    try:
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                it.error = "不是数据库文件"
                return it
    except OSError as e:
        it.error = f"读不到：{e}"
        return it

    try:
        uri = "file:" + quote(path.as_posix(), safe="/:") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = con.cursor()
        names = {r[0] for r in cur.execute("select name from sqlite_master where type='table'")}
        for t in ("companies", "invoice_rows", "bank_txns", "documents", "import_batches"):
            if t in names:
                try:
                    it.rows[t] = cur.execute(f'select count(*) from "{t}"').fetchone()[0]
                except sqlite3.DatabaseError:
                    it.rows[t] = -1
        if "companies" in names:
            try:
                it.companies = [r[0] for r in cur.execute("select name from companies limit 6")]
            except sqlite3.DatabaseError:
                pass
        if "import_batches" in names:
            try:
                it.last_import = cur.execute("select max(imported_at) from import_batches").fetchone()[0] or ""
            except sqlite3.DatabaseError:
                pass
        con.close()
        it.ok = True
    except sqlite3.DatabaseError as e:
        it.error = f"打不开：{e}"
    return it


def collect() -> list[Item]:
    """找齐所有副本：当前库、backups、商店容器、旧版本目录、其他账户、桌面文档。"""
    local = local_appdata()
    current = local / APP_DIR / DB
    items: list[Item] = []
    seen: set[str] = set()

    def add(p: Path, kind: str) -> None:
        try:
            key = str(p.resolve()).lower()
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        items.append(probe(p, kind, current))

    home = local / APP_DIR
    if current.is_file():
        add(current, "当前")
    bdir = home / "backups"
    if bdir.is_dir():
        for p in bdir.rglob("*.db"):
            add(p, "备份")
    for p in home.glob("ceo_assistant*.db"):
        if p.name != DB:
            add(p, "备份")

    packages = local / "Packages"
    if packages.is_dir():
        for pkg in packages.iterdir():
            if not pkg.is_dir():
                continue
            for rel in ("LocalCache/Local", "LocalCache/Roaming", "LocalState"):
                d = pkg / rel / APP_DIR
                if (d / DB).is_file():
                    add(d / DB, "商店版")

    users = Path("C:/Users")
    if users.is_dir():
        me = Path.home().resolve()
        for u in users.iterdir():
            if not u.is_dir() or u.name in {"Public", "Default", "Default User", "All Users"}:
                continue
            try:
                if u.resolve() == me:
                    continue
            except OSError:
                continue
            for name in (APP_DIR, LEGACY_DIR):
                p = u / "AppData" / "Local" / name / DB
                if p.is_file():
                    add(p, "其他账户")

    legacy = local / LEGACY_DIR / DB
    if legacy.is_file():
        add(legacy, "旧版本")

    for folder in (Path.home() / "Desktop", Path.home() / "Documents", Path.home() / "Downloads"):
        if folder.is_dir():
            for p in list(folder.glob("ceo_assistant*.db")) + list(folder.glob("*首席执行官*.db")):
                add(p, "用户拷贝")

    valid = [i for i in items if i.ok and not i.is_empty and not i.is_current]
    valid.sort(key=lambda i: (i.last_import or i.mtime.isoformat(), i.score), reverse=True)
    if valid:
        valid[0].recommend = True

    items.sort(key=lambda i: (i.mtime), reverse=True)
    return items


def is_running() -> bool:
    try:
        raw = subprocess.run(["tasklist", "/NH", "/FO", "CSV"],
                             capture_output=True, timeout=15).stdout
        return PROCESS.lower() in raw.decode("mbcs", errors="ignore").lower()
    except (OSError, subprocess.SubprocessError, LookupError):
        return False


def target_dirs() -> list[Path]:
    """恢复目标：exe 版真实目录 + 已存在的商店容器目录。"""
    local = local_appdata()
    dirs = [local / APP_DIR]
    packages = local / "Packages"
    if packages.is_dir():
        for pkg in packages.iterdir():
            if pkg.is_dir():
                d = pkg / "LocalCache" / "Local" / APP_DIR
                if (d / DB).exists():
                    dirs.append(d)
    return dirs


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.items: list[Item] = []
        self.by_iid: dict[str, Item] = {}
        self.sort_mode = "time"
        self.busy = False
        self._build()
        self.refresh()

    def _build(self) -> None:
        self.root.title("首席执行官 · 数据恢复")
        w, h = 1080, 720
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        self.root.minsize(900, 620)
        self.root.configure(bg=C_BG)

        head = tk.Frame(self.root, bg=C_BG)
        head.pack(fill="x", padx=24, pady=(20, 0))
        tk.Label(head, text="数据恢复", font=(FONT, 17, "bold"), bg=C_BG, fg=C_TEXT).pack(anchor="w")
        self.subtitle = tk.Label(head, text="正在扫描本机数据…", font=(FONT, 10),
                                 bg=C_BG, fg=C_MUTED)
        self.subtitle.pack(anchor="w", pady=(4, 0))

        self.status = tk.Label(self.root, text="", font=(FONT, 10), bg=C_PANEL, fg=C_TEXT,
                               anchor="w", justify="left", padx=14, pady=10)
        self.status.pack(fill="x", padx=24, pady=(14, 0))

        bar = tk.Frame(self.root, bg=C_BG)
        bar.pack(fill="x", padx=24, pady=(12, 6))
        tk.Label(bar, text="排序", font=(FONT, 9), bg=C_BG, fg=C_MUTED).pack(side="left")
        self.sort_box = ttk.Combobox(bar, values=["时间最新优先", "数据量最多优先"],
                                     state="readonly", width=16, font=(FONT, 9))
        self.sort_box.current(0)
        self.sort_box.pack(side="left", padx=(6, 0))
        self.sort_box.bind("<<ComboboxSelected>>", lambda e: self.render())

        wrap = tk.Frame(self.root, bg=C_BG)
        wrap.pack(fill="both", expand=True, padx=24, pady=(0, 0))

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", font=(FONT, 9), rowheight=30, background=C_BG,
                        fieldbackground=C_BG, borderwidth=0)
        style.configure("Treeview.Heading", font=(FONT, 9), background=C_PANEL,
                        foreground=C_MUTED, relief="flat")
        style.map("Treeview", background=[("selected", "#DCE9F7")],
                  foreground=[("selected", C_TEXT)])

        cols = ("label", "time", "size", "company", "invoice", "bank", "docs", "where")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse")
        heads = {
            "label": ("状态", 76, "center"),
            "time": ("修改时间", 130, "w"),
            "size": ("大小", 86, "e"),
            "company": ("公司", 56, "center"),
            "invoice": ("发票", 68, "e"),
            "bank": ("流水", 68, "e"),
            "docs": ("附件", 62, "e"),
            "where": ("位置", 300, "w"),
        }
        for key, (text, width, anchor) in heads.items():
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "where"))
        self.tree.tag_configure("recommend", background=C_OK_BG, foreground=C_OK)
        self.tree.tag_configure("empty", foreground="#9CA3AF")
        self.tree.tag_configure("current", background="#F3F4F6", foreground=C_MUTED)
        self.tree.tag_configure("bad", foreground=C_WARN)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())

        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)

        detail = tk.Frame(self.root, bg=C_BG)
        detail.pack(fill="x", padx=24, pady=(12, 0))
        self.detail = tk.Label(detail, text="选择一份数据查看详情", font=(FONT, 9),
                               bg=C_BG, fg=C_MUTED, anchor="w", justify="left", wraplength=920)
        self.detail.pack(anchor="w")

        foot = tk.Frame(self.root, bg=C_BG)
        foot.pack(fill="x", padx=24, pady=(14, 20))
        self.btn_restore = tk.Button(foot, text="恢复选中的数据", font=(FONT, 10, "bold"),
                                     bg=C_ACCENT, fg="#FFFFFF", activebackground="#0C447C",
                                     activeforeground="#FFFFFF", relief="flat", bd=0,
                                     padx=22, pady=9, cursor="hand2", command=self.on_restore)
        self.btn_restore.pack(side="left")
        tk.Button(foot, text="打开数据文件夹", font=(FONT, 9), bg=C_PANEL, fg=C_TEXT,
                  relief="flat", bd=0, padx=16, pady=9, cursor="hand2",
                  command=self.open_folder).pack(side="left", padx=(10, 0))
        tk.Button(foot, text="重新扫描", font=(FONT, 9), bg=C_PANEL, fg=C_TEXT,
                  relief="flat", bd=0, padx=16, pady=9, cursor="hand2",
                  command=self.refresh).pack(side="left", padx=(10, 0))
        self.btn_restore.configure(state="disabled")

    def refresh(self) -> None:
        if self.busy:
            return
        self.busy = True
        self.subtitle.configure(text="正在扫描本机数据…")
        self.btn_restore.configure(state="disabled")
        threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            items = collect()
        except Exception as e:  # 扫描失败也要让界面可用
            items = []
            self.root.after(0, lambda: messagebox.showerror("扫描失败", str(e)))
        self.root.after(0, lambda: self._render(items))

    def _render(self, items: list[Item]) -> None:
        self.items = items
        self.busy = False
        self.render()

    def render(self) -> None:
        self.sort_mode = "time" if self.sort_box.current() == 0 else "score"
        rows = list(self.items)
        key = (lambda i: (i.mtime, i.score)) if self.sort_mode == "time" else (lambda i: (i.score, i.mtime))
        rows.sort(key=key, reverse=True)

        self.tree.delete(*self.tree.get_children())
        self.by_iid.clear()
        for idx, it in enumerate(rows):
            iid = f"r{idx}"
            self.by_iid[iid] = it
            tags = []
            if it.recommend:
                tags.append("recommend")
            if it.is_current:
                tags.append("current")
            elif it.ok and it.is_empty:
                tags.append("empty")
            elif not it.ok:
                tags.append("bad")
            if it.kind == "备份":
                folder, stem = it.path.parent.name, it.path.stem.lower()
                merged = (folder + "/" + stem).lower()
                if "bank-repair" in merged:
                    where = "银行修复前备份"
                elif "before_v" in merged:
                    m = re.search(r"before_(v\d+)", merged)
                    where = (m.group(1) + " 升级前备份") if m else "版本升级前备份"
                elif folder != "backups":
                    where = "备份 · " + folder.split("-2026")[0][:22]
                else:
                    where = "手动备份"
            elif it.kind == "其他账户":
                where = "其他账户 · " + it.path.parts[2]
            elif it.kind == "商店版":
                where = "商店版数据"
            elif it.kind == "旧版本":
                where = "旧版本目录"
            elif it.kind == "用户拷贝":
                where = "用户拷贝 · " + it.path.parent.name
            elif it.kind == "当前":
                where = "正在使用"
            else:
                where = it.kind
            self.tree.insert("", "end", iid=iid, tags=tags, values=(
                it.label,
                it.mtime.strftime("%Y-%m-%d %H:%M"),
                human_size(it.size) if it.size else "—",
                len(it.companies) if it.ok else "—",
                it.rows.get("invoice_rows", "—") if it.ok else "—",
                it.rows.get("bank_txns", "—") if it.ok else "—",
                it.rows.get("documents", 0) if it.ok else "—",
                where,
            ))

        valid = [i for i in self.items if i.ok and not i.is_empty]
        rec = next((i for i in self.items if i.recommend), None)
        total = len(self.items)
        if total == 0:
            self.subtitle.configure(text="没有找到任何数据副本")
            self.status.configure(
                text="没有找到可恢复的数据。下一步：查 C 盘「以前的版本」快照，"
                     "或用数据恢复软件按 *.db 扫描。", fg=C_WARN)
        else:
            tip = f"找到 {total} 份数据"
            if rec:
                tip += f"，建议恢复 {rec.mtime:%Y-%m-%d %H:%M} 那一份"
            self.subtitle.configure(text=tip)
            cur = next((i for i in self.items if i.is_current), None)
            if cur:
                self.status.configure(
                    text=f"当前正在使用：{human_size(cur.size)} · {len(cur.companies)} 家公司 · "
                         f"{cur.rows.get('invoice_rows', 0)} 张发票 · {cur.rows.get('bank_txns', 0)} 笔流水"
                         f"\n恢复会覆盖它，覆盖前会自动备份，不会丢。",
                    fg=C_TEXT)
            else:
                self.status.configure(text="当前没有正在使用的数据库，恢复会新建一份。", fg=C_TEXT)

        first = None
        for iid, it in self.by_iid.items():
            if it.recommend:
                first = iid
                break
        if first is None:
            for iid, it in self.by_iid.items():
                if it.ok and not it.is_current:
                    first = iid
                    break
        if first:
            self.tree.selection_set(first)
            self.tree.see(first)
        else:
            self.on_select()

    def selected(self) -> Item | None:
        sel = self.tree.selection()
        return self.by_iid.get(sel[0]) if sel else None

    def on_select(self) -> None:
        it = self.selected()
        if not it:
            self.detail.configure(text="选择一份数据查看详情")
            self.btn_restore.configure(state="disabled")
            return
        lines = [str(it.path)]
        if it.ok:
            bits = [f"最后导入 {it.last_import}" if it.last_import else "无导入记录"]
            if it.companies:
                bits.append("公司：" + "、".join(it.companies))
            if it.has_docs:
                bits.append("带附件文件")
            lines.append(" · ".join(bits))
            if it.is_current:
                lines.append("这是当前正在使用的库，不能作为恢复源。")
            elif it.is_empty:
                lines.append("这是空库，没有业务数据，不建议恢复。")
        else:
            lines.append(it.error)
        self.detail.configure(text="\n".join(lines))
        enabled = bool(it.ok and not it.is_current and not it.is_empty)
        self.btn_restore.configure(state="normal" if enabled else "disabled")

    def open_folder(self) -> None:
        p = local_appdata() / APP_DIR
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(p))
        except OSError:
            pass

    def on_restore(self) -> None:
        it = self.selected()
        if not it or not it.ok:
            return
        if is_running():
            messagebox.showwarning(
                "请先退出应用",
                "「首席执行官」正在运行。\n\n请完全退出（包括右下角托盘图标），再点恢复。",
                parent=self.root)
            return

        targets = target_dirs()
        tgt_txt = "\n".join(f"  · {d}" for d in targets)
        msg = (f"将用这份数据覆盖当前数据库：\n\n"
               f"来源：{it.mtime:%Y-%m-%d %H:%M} · {human_size(it.size)}\n"
               f"      {it.rows.get('invoice_rows', 0)} 张发票 · {it.rows.get('bank_txns', 0)} 笔流水\n"
               f"      {it.path}\n\n"
               f"恢复到：\n{tgt_txt}\n\n"
               f"当前数据库会先自动备份为 ceo_assistant.db.bak-时间戳，不会丢失。\n"
               f"是否继续？")
        if not messagebox.askyesno("确认恢复", msg, parent=self.root):
            return

        self.btn_restore.configure(state="disabled")
        try:
            done, backups = self._do_restore(it, targets)
        except Exception as e:
            messagebox.showerror("恢复失败", f"没有改动任何原有数据。\n\n{e}", parent=self.root)
            self.btn_restore.configure(state="normal")
            return

        detail = "\n".join(f"  · {b}" for b in backups if b)
        messagebox.showinfo(
            "恢复完成",
            f"已恢复到 {done} 个位置。\n\n"
            + (f"原库备份：\n{detail}\n\n" if detail else "")
            + "请重新打开「首席执行官」，核对公司列表和发票条数是否正确。",
            parent=self.root)
        self.refresh()

    @staticmethod
    def _do_restore(it: Item, targets: list[Path]) -> tuple[int, list[Path]]:
        src = it.path
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backups: list[Path] = []
        done = 0
        for d in targets:
            d.mkdir(parents=True, exist_ok=True)
            dest = d / DB
            if dest.exists():
                bak = dest.with_name(f"{DB}.bak-{stamp}")
                shutil.copy2(dest, bak)
                backups.append(bak)
            for side in (DB + "-wal", DB + "-shm"):
                p = d / side
                if p.exists():
                    p.unlink()
            shutil.copy2(src, dest)
            if it.has_docs:
                src_docs = src.parent / "data" / "documents"
                dst_docs = d / "data" / "documents"
                if src_docs.is_dir() and not dst_docs.exists():
                    shutil.copytree(src_docs, dst_docs)
            done += 1
        return done, backups


def cli_scan() -> int:
    for it in collect():
        flag = "建议" if it.recommend else ("空库" if it.is_empty else ("当前" if it.is_current else "可恢复"))
        print(f"[{flag}] {it.mtime:%Y-%m-%d %H:%M} {human_size(it.size):>9} "
              f"发票={it.rows.get('invoice_rows', 0):>5} 流水={it.rows.get('bank_txns', 0):>6} "
              f"{it.path}")
    return 0


def main() -> int:
    if "--scan" in sys.argv:
        return cli_scan()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
