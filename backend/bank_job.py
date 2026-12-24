"""网银同步任务管理（v1.6.1）：起子进程、读写状态文件。

架构与发票助手 `backend/etax/jobs.py` 同一套（v1.6.1 移植）：
Flask 主进程只做三件事——起进程、写 input.json、读 state.json；
Playwright 与浏览器全在子进程里，主进程崩溃或窗口被关掉都不影响已开始的同步。

任务目录（%LOCALAPPDATA%\\首席执行官\\data\\bank_jobs\\<job_id>）：
    opts.json      主进程写：本次参数（不含任何密码/凭据）
    state.json     子进程写：阶段 / 消息 / 录制状态 / 待导入文件
    filemap.json   子进程写：file_id → 磁盘文件名（文件本体在 files/）
    files/         子进程落盘：网银下载（临时目录会随子进程退出被删，必须搬出来）
    input.json     主进程写：{"cancel": true} 或 {"command": "record"/"replay"/...}
    rule.json      子进程写：保存的示范流程，主进程读到后写入 settings
    imported.json  主进程写：已确认导入的 file_id
    heartbeat      子进程每 5 秒 touch（用于判断是否还活着）
    pid            子进程 PID
    log.txt        子进程 stdout/stderr（打包版无控制台，这是唯一的栈来源）
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import config

TERMINAL = ("finished", "failed")
# 与界面约定的终态名保持历史值，前端 active 判定不用改
LOCK = threading.Lock()
ROOT_DIR = Path(__file__).resolve().parent.parent

# 网银查询/登录是人工参与的，不能像税局那样按秒判卡死；
# 只有「正在接收下载」这种纯机器动作长时间无进展才强制收尾。
STALL_SECONDS = 900


def _pid_alive(pid: int) -> bool:
    if not pid or sys.platform != "win32":
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    try:
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return False


def _process_image_name(pid: int) -> str:
    """该 PID 对应进程的可执行文件路径；查不到返回空串（v1.7.8：防 PID 复用误判用）。"""
    if not pid or sys.platform != "win32":
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if not ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            return buf.value
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, payload) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_pid(d: Path) -> int:
    try:
        return int((d / "pid").read_text(encoding="utf-8").strip() or 0)
    except Exception:
        return 0


def job_dir(job_id: str) -> Path:
    return config.get_bank_jobs_dir() / job_id


def _job_dirs() -> list[Path]:
    try:
        return sorted([p for p in config.get_bank_jobs_dir().glob("*") if p.is_dir()],
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []


def imported_ids(job_id: str) -> set[str]:
    raw = _read_json(job_dir(job_id) / "imported.json")
    ids = raw.get("ids")
    return {str(x) for x in ids} if isinstance(ids, list) else set()


def read_state(job_id: str) -> dict:
    """读子进程落盘的状态，并合上「进程是否还活着」的判断。

    进程已消失但状态没落到终态 = 异常退出（打包版没有控制台，看不到栈）。
    这种情况必须显式置为 failed 并提示看日志，否则界面会一直显示"正在运行"。
    """
    d = job_dir(job_id)
    state = _read_json(d / "state.json")
    if not state:
        return {"job_id": job_id, "state": "starting", "message": "正在启动同步进程…",
                "files": [], "alive": _pid_alive(_read_pid(d))}
    state["job_id"] = job_id
    pid = _read_pid(d)
    alive = _pid_alive(pid)
    if alive:
        # v1.7.8：防 PID 复用误判——同步子进程被杀后，它的 PID 可能被新开的进程（比如网银浏览器
        # msedge.exe）占用；只看「PID 存在」会以为任务还在跑：界面一直转圈，还挡住新的同步。
        # 这里再核对进程映像是不是本程序（打包版 / 开发版 python 都等于 sys.executable），
        # 并核对子进程每 5 秒刷新的 heartbeat 是否还新鲜。
        image = _process_image_name(pid)
        own = os.path.basename(sys.executable or "").lower()
        if image and own and os.path.basename(image).lower() != own:
            alive = False
        else:
            hb = d / "heartbeat"
            try:
                if hb.exists() and time.time() - hb.stat().st_mtime > 60:
                    alive = False
            except OSError:
                pass
    state["alive"] = alive
    state["pid"] = pid
    if not alive and state.get("state") not in TERMINAL:
        state["state"] = "failed"
        state["message"] = "同步进程已退出，未能完成。点「诊断日志」查看崩在哪一步。"
        state["error"] = state.get("error") or "process exited"
    return state


def describe(job_id: str) -> dict:
    """界面用的完整数据：子进程状态 + 待导入文件（已排除确认导入过的）。"""
    state = read_state(job_id)
    raw_files = state.get("files") or []
    # v1.7.6：本次任务一共导出了几个文件（含已入账 / 需核对 / 出错被排除的），
    # 抽屉里的「自动入账 x / y」拿它当分母。
    state["total_files"] = len(raw_files)
    dismissed = imported_ids(job_id)
    mapping = _read_json(job_dir(job_id) / "filemap.json")
    files = []
    for item in raw_files:
        if not isinstance(item, dict) or str(item.get("id")) in dismissed:
            continue
        if not (job_dir(job_id) / "files" / str(mapping.get(str(item.get("id")), ""))).is_file():
            continue
        files.append(item)
    state["files"] = files
    return state


def file_path(job_id: str, file_id: str) -> Path | None:
    d = job_dir(job_id)
    mapping = _read_json(d / "filemap.json")
    name = mapping.get(str(file_id))
    if not name:
        return None
    path = d / "files" / str(name)
    return path if path.is_file() else None


def current_job_id() -> str | None:
    """仍在运行的 job（浏览器同一时间只允许一个）。"""
    for d in _job_dirs()[:8]:
        state = read_state(d.name)
        if state.get("state") in TERMINAL:
            continue
        if state.get("alive"):
            return d.name
        # 进程刚退出、状态还没落盘的极短窗口内也认为占着
        hb = d / "heartbeat"
        try:
            if hb.exists() and time.time() - hb.stat().st_mtime < 15:
                return d.name
        except OSError:
            pass
    return None


def recent_job_ids() -> list[str]:
    # 任务目录的修改时间会随着导入回执刷新，按任务编号保持实际启动顺序。
    return sorted((entry.name for entry in _job_dirs()), reverse=True)[:20]


def latest_job_id(*, company_id=None, account_id=None) -> str | None:
    for job_id in recent_job_ids():
        if company_id is None and account_id is None:
            return job_id
        state = read_state(job_id)
        if str(state.get("company_id")) == str(company_id) and str(state.get("account_id")) == str(account_id):
            return job_id
    return None


def _build_command(d: Path) -> tuple[list[str], str]:
    """返回 (命令行, 工作目录)。

    打包版必须用 job 目录当 cwd：纯 Python 模块在 PYZ 里，磁盘上没有
    `_internal/backend` 这个目录，用它当 cwd 会直接 WinError 267。
    开发版用项目根当 cwd，`backend.bank_sync_runner` 才能作为包被导入（CEO 布局）。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--bank-sync-job", str(d)], str(d)
    return [sys.executable, "-m", "backend.bank_sync_runner", "--job", str(d)], str(ROOT_DIR)


def start_job(opts: dict) -> dict:
    """拉起同步子进程。opts 里绝不放密码——凭据由子进程自己从 Windows 凭据管理器读。"""
    with LOCK:
        busy = current_job_id()
        if busy:
            state = read_state(busy)
            return {"ok": False, "job_id": busy,
                    "error": f"已有同步在进行（{state.get('message') or state.get('state')}）"}

        job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        d = job_dir(job_id)
        (d / "files").mkdir(parents=True, exist_ok=True)
        _write_json(d / "opts.json", opts)
        _write_json(d / "state.json", {"state": "starting", "message": "正在启动同步进程…", "files": []})

        # v1.7.6：日志必须两边都用「追加」写。子进程 stdout/stderr 继承这个句柄，
        # 而 JobState._append_log 又以 "a" 打开同一个 log.txt；以前这里用 "w"（独立偏移
        # 从 0 开始），子进程一 print 就从文件开头覆写掉刚写的状态行，还可能把 UTF-8
        # 中文的字节拦腰截断——log_tail 解码失败退回 GB18030，整份日志就成了乱码
        # （2026-12-18 成都银行运行日志乱码 + 早先 [starting] 行消失的真因）。
        log_file = open(d / "log.txt", "ab", buffering=0)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("PYTHONPATH", None)
        env.setdefault("CEO_APP_HOME", str(config.get_app_home()))
        try:
            cmd, cwd = _build_command(d)
            if not Path(cwd).is_dir():
                cwd = str(d)
            proc = subprocess.Popen(
                cmd, cwd=cwd, stdout=log_file, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env, creationflags=flags, close_fds=True,
            )
        except Exception as exc:
            _write_json(d / "state.json", {"state": "failed", "message": f"无法启动同步进程：{exc}", "files": []})
            return {"ok": False, "job_id": job_id, "error": f"无法启动同步进程：{exc}"}
        finally:
            log_file.close()
        (d / "pid").write_text(str(proc.pid), encoding="utf-8")
        threading.Thread(target=proc.wait, daemon=True, name="bank-sync-child").start()
        return {"ok": True, "job_id": job_id, "pid": proc.pid}


def send(job_id: str, payload: dict) -> bool:
    d = job_dir(job_id)
    if not d.is_dir():
        return False
    _write_json(d / "input.json", payload)
    return True


def mark_imported(job_id: str, file_id: str) -> None:
    d = job_dir(job_id)
    if not d.is_dir() or not file_id:
        return
    ids = imported_ids(job_id)
    ids.add(file_id)
    _write_json(d / "imported.json", {"ids": sorted(ids)})


def read_rule(job_id: str) -> dict:
    return _read_json(job_dir(job_id) / "rule.json")


def cancel(job_id: str) -> bool:
    """先走文件取消，超时再 taskkill 兜底（Playwright 同步调用卡住时只能强杀）。"""
    send(job_id, {"cancel": True})
    deadline = time.time() + 8
    while time.time() < deadline:
        if read_state(job_id).get("state") in TERMINAL:
            return True
        time.sleep(0.4)
    pid = _read_pid(job_dir(job_id))
    if pid and sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
    return True


def log_tail(job_id: str, lines: int = 160) -> str:
    path = job_dir(job_id) / "log.txt"
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    # 新日志一律 UTF-8；v1.7.2 及以前的冻结进程写出的是 GBK 字节。
    # v1.7.6：逐行解码兜底——某一行不是合法 UTF-8 不再拖累整份日志变乱码
    # （以前整份 decode 失败就整份按 GB18030 解，正常的 UTF-8 中文全成了「鎴愰兘閾惰」）。
    decoded: list[str] = []
    for chunk in raw.splitlines():
        try:
            decoded.append(chunk.decode("utf-8"))
        except UnicodeDecodeError:
            decoded.append(chunk.decode("gb18030", errors="replace"))
    return "\n".join(decoded[-lines:])


def cleanup(keep: int = 20) -> None:
    """只清终态任务，且至少保留最近 keep 个——待导入文件还在里面。"""
    for d in _job_dirs()[keep:]:
        state = read_state(d.name)
        if state.get("state") in TERMINAL and not state.get("alive") and not describe(d.name).get("files"):
            try:
                for f in (d / "files").glob("*"):
                    f.unlink()
                for f in d.iterdir():
                    if f.is_file():
                        f.unlink()
                d.rmdir()
            except OSError:
                pass
