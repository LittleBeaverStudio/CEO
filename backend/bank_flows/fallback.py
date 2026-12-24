"""下载兜底：Edge 有时会把网银下载交给自带下载管理器，Playwright 只能拿到 0 字节空壳。

做法：把浏览器的下载目录（含项目内 _downloads 和系统“下载”文件夹）登记下来，
Playwright 保存后如果文件为空/不合法，就去这些目录里找“本次点击之后新出现的文件”，
按扩展名校验后复制到目标路径。
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

_dirs: list[Path] = []

MAGIC = {
    ".zip": (b"PK\x03\x04", b"PK\x05\x06"),
    ".pdf": (b"%PDF",),
    ".xlsx": (b"PK\x03\x04", b"PK\x05\x06"),
    ".xls": (b"PK\x03\x04", b"PK\x05\x06", b"\xd0\xcf\x11\xe0"),
}


class DownloadMissing(RuntimeError):
    pass


def configure(dirs) -> None:
    global _dirs
    out = []
    for d in dirs:
        if not d:
            continue
        p = Path(d)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception:
            continue
        if p not in out:
            out.append(p)
    _dirs = out


def dirs() -> list[Path]:
    return list(_dirs)


def system_download_dir() -> Path:
    return Path(os.environ.get("USERPROFILE", Path.home())) / "Downloads"


def is_valid(path: Path) -> bool:
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size < 32:
            return False
        head = p.open("rb").read(8)
    except Exception:
        return False
    magics = MAGIC.get(p.suffix.lower())
    if not magics:
        return True
    return any(head.startswith(m) for m in magics)


def _newest(since: float, exts: set[str], skip: set[str]) -> Path | None:
    best: Path | None = None
    for d in _dirs:
        try:
            entries = list(d.iterdir())
        except Exception:
            continue
        for p in entries:
            try:
                if not p.is_file() or p.name in skip:
                    continue
                if p.suffix.lower() not in exts:
                    continue
                if p.name.endswith((".crdownload", ".tmp", ".partial")):
                    continue
                st = p.stat()
                if st.st_size < 32 or st.st_mtime < since - 1:
                    continue
                if best is None or st.st_mtime > best.stat().st_mtime:
                    best = p
            except Exception:
                continue
    return best


def copy_newest(dest: Path, since: float, exts, timeout: float = 12.0,
                skip: set[str] | None = None, log=print) -> bool:
    """在下载目录里找本次新文件，复制到 dest。成功返回 True。"""
    dest = Path(dest)
    exts = {e.lower() for e in exts}
    skip = set(skip or ())
    deadline = time.time() + timeout
    while time.time() < deadline:
        src = _newest(since, exts, skip)
        if src and is_valid(src):
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                log(f"  已从浏览器下载目录找回：{src.name}（{src.stat().st_size} 字节）")
                return is_valid(dest)
            except Exception as ex:
                log(f"  复制下载文件失败：{ex}")
                return False
        time.sleep(0.5)
    log(f"  下载目录里没有找到本次新生成的文件（找 {'/'.join(sorted(exts))}，已查 {len(_dirs)} 个目录）")
    return False


def cleanup(days: int = 3) -> None:
    """清掉项目内下载目录里过期的临时文件（只动 _downloads 这类项目目录）。"""
    cutoff = time.time() - days * 86400
    for d in _dirs:
        if "Downloads" in str(d) and "_downloads" not in str(d):
            continue        # 用户自己的“下载”文件夹不清理
        for p in d.glob("*"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
            except Exception:
                pass
