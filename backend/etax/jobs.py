"""采集任务管理：创建 job 目录、拉起子进程、读写状态。

主进程（Flask）只做三件事：起进程、读 state.json、写 input.json。
浏览器与 Playwright 全在子进程内，主进程崩溃或被关掉都不影响已提交的任务。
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

TERMINAL = ("done", "error", "cancelled")
_LOCK = threading.Lock()
_BACKEND_DIR = Path(__file__).resolve().parent.parent
# v1.3.1 看门狗（CEO 本地增强，整包复刻时保留）：主流程超过这么久没有任何
# 日志输出（且进程还活着），判定主线程卡死。心跳是独立线程永远在跳，
# 检测不到 page.evaluate 在税局页面 JS 挂死这类阻塞，只能靠 log.txt 停滞。
STUCK_LOG_SECONDS = 480
# backend/etax/jobs.py → backend → 项目根（python -m backend.etax.runner 的 cwd）
_PROJECT_DIR = _BACKEND_DIR.parent


def _pid_alive(pid: int) -> bool:
    if not pid or sys.platform != "win32":
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    try:
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return False


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def job_dir(job_id: str) -> Path:
    return config.JOBS_DIR / job_id


def _kill_job_tree(pid: int) -> None:
    """看门狗专用：强杀采集进程及其整棵子树（含 Playwright 启动的浏览器）。"""
    if not pid or sys.platform != "win32":
        return
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _mark_state_error(d: Path, state: dict, error: str) -> None:
    """子进程已死、没人写状态，由主进程把 state.json 落到 error 终态。"""
    state["stage"] = "error"
    state["error"] = error
    try:
        (d / "state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def read_state(job_id: str) -> dict:
    d = job_dir(job_id)
    state = _read_json(d / "state.json")
    if not state:
        return {"job_id": job_id, "stage": "starting", "message": "正在启动…"}
    state["job_id"] = job_id
    # 任务归属写进状态：子进程只写自己的进度，公司信息以 opts.json 为准，
    # 这样切到另一家公司时界面不会把上一家的任务当成自己的。
    opts = _read_json(d / "opts.json")
    if not state.get("company_id") and opts.get("company_id") is not None:
        state["company_id"] = opts.get("company_id")
    if not state.get("company_name") and opts.get("company_name"):
        state["company_name"] = opts.get("company_name")
    if not state.get("kind") and opts.get("kind"):
        state["kind"] = opts.get("kind")
    if not state.get("from") and opts.get("from"):
        state["from"] = opts.get("from")
    if not state.get("to") and opts.get("to"):
        state["to"] = opts.get("to")
    if opts.get("home"):
        state["home"] = opts["home"]
    if opts.get("companies"):
        state["company_ids"] = [company["company_id"] for company in opts["companies"]]
    pid = 0
    try:
        pid = int((d / "pid").read_text(encoding="utf-8").strip() or 0)
    except Exception:
        pid = 0
    if state.get("stage") not in TERMINAL:
        if pid and not _pid_alive(pid):
            # 进程已消失但状态没落到终态：说明异常退出（打包版无控制台，看不到栈）
            if any((state.get("result") or {}).values()):
                state["stage"] = "done"
                state["message"] = "采集进程已退出，已取得的文件可继续入库"
                for item in state.get("items", []):
                    if item["status"] == "running":
                        item.update(status="failed", detail=state["message"])
            else:
                state["stage"] = "error"
                state["error"] = state.get("error") or "采集进程已退出，请查看日志"
            state["need_input"] = None
        else:
            hb = d / "heartbeat"
            try:
                age = time.time() - hb.stat().st_mtime
            except OSError:
                age = 0
            # 心跳 20 秒一次；超过 15 分钟没有任何心跳视为浏览器卡死。
            # 和「进程已消失」分支保持一致：已经 checkpoint 到 state.json 的文件
            # 必须还能入库，不能因为心跳超时把 done 改成 error。
            if age > 900 and state.get("stage") != "identity_selection":
                if any((state.get("result") or {}).values()):
                    state["stage"] = "done"
                    state["message"] = "采集进程长时间无响应，已取得的文件可继续入库"
                    for item in state.get("items", []):
                        if item["status"] == "running":
                            item.update(status="failed", detail=state["message"])
                    state["need_input"] = None
                else:
                    state["stage"] = "error"
                    state["error"] = "采集进程超过 15 分钟无响应（浏览器可能已卡死），已中止"
            else:
                # v1.3.1 主线程卡死看门狗：心跳正常但主线程每做一小步都会写
                # log.txt，日志长期停滞即判定卡死 → 杀进程树 → 标记 error。
                try:
                    log_age = time.time() - (d / "log.txt").stat().st_mtime
                except OSError:
                    log_age = 0
                if log_age > STUCK_LOG_SECONDS:
                    stuck_error = (
                        f"主流程超过 {int(log_age // 60)} 分钟没有任何进展，"
                        "疑似税局页面卡死，已自动终止。可点「开始同步」重跑；"
                        "查询期间较长时建议按月/季分批，减少原件打包等待。"
                    )
                    # 已 checkpoint 的文件保留为 done，仍可入库
                    if any((state.get("result") or {}).values()):
                        state["stage"] = "done"
                        state["message"] = stuck_error
                        state["need_input"] = None
                    else:
                        _kill_job_tree(pid)
                        _mark_state_error(d, state, stuck_error)
                    return dict(state)
    return state


def write_input(job_id: str, payload: dict) -> bool:
    d = job_dir(job_id)
    if not d.exists():
        return False
    tmp = d / "input.tmp"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "input.json")
        return True
    except OSError:
        return False


def running_job(company_id: int | str | None = None) -> dict | None:
    """返回仍在运行的 job（浏览器 profile 独占，同一时间只能跑一个）。

    只认「进程还活着」或「5 分钟内有心跳」的任务：历史上被强杀/超时的任务
    会永远停在 running，不排掉会让界面一直显示"正在运行"并禁用按钮。

    传 company_id 时只返回该公司的任务：浏览器虽然只能开一个，但界面必须
    只显示当前公司的进度，否则切公司后会挂着上一家的步骤和提示。
    """
    for d in sorted(config.JOBS_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
        state = read_state(d.name)
        if state.get("stage") in TERMINAL:
            continue
        owners = [state.get("company_id"), *state.get("company_ids", [])]
        if company_id is not None and str(company_id) not in {str(owner) for owner in owners}:
            continue
        try:
            pid = int((d / "pid").read_text(encoding="utf-8").strip() or 0)
        except Exception:
            pid = 0
        if pid and _pid_alive(pid):
            return state
        hb = d / "heartbeat"
        try:
            if hb.exists() and time.time() - hb.stat().st_mtime < 300:
                return state
        except OSError:
            pass
    return None


def latest_job(kind: str | None = None) -> dict | None:
    for d in sorted(config.JOBS_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
        state = read_state(d.name)
        if kind and state.get("kind") != kind:
            continue
        return state
    return None


def pending_jobs(limit: int = 5) -> list[dict]:
    """已跑完、但还没入库的同步任务（按时间倒序）。

    用于「同步完成后关掉助手 / 刷新页面」的补救：结果已经在 state.json 里，
    不能让用户重新下载一遍。是否已入库由调用方结合 ingested_jobs 判断。
    """
    pending = []
    for d in sorted(config.JOBS_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:60]:
        # 只补救最近两天的任务：更早的 done 任务可能已经入库、只是被
        # ingested_jobs 的 50 条上限挤出去了，重复自动导入没有意义。
        try:
            if time.time() - d.stat().st_mtime > 2 * 86400:
                break
        except OSError:
            continue
        if len(pending) >= limit:
            break
        state = read_state(d.name)
        if state.get("kind") not in (None, "sync"):
            continue
        if state.get("stage") != "done":
            continue
        result = state.get("result") or {}
        files = sum(len(value or []) for value in result.values() if isinstance(value, list))
        if not files:
            continue
        pending.append({
            "job_id": state.get("job_id") or d.name,
            "company_id": state.get("company_id"),
            "company_name": state.get("company_name") or "",
            "company_ids": state.get("company_ids") or [],
            "updated_at": state.get("updated_at") or "",
            "message": state.get("message") or "",
            "files": files,
            "from": state.get("from") or "",
            "to": state.get("to") or "",
        })
    return pending


def _build_command(job_dir_path: Path) -> tuple[list[str], str]:
    """返回 (命令行, 工作目录)。

    打包版必须用 job 目录当 cwd：纯 Python 模块全在 PYZ 里，磁盘上没有
    `_internal/backend` 这个目录，用它当 cwd 会直接报 WinError 267（目录名称无效）。
    开发版必须用项目根当 cwd，`backend.etax.runner` 才能作为包被导入（CEO 布局）。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--etax-job", str(job_dir_path)], str(job_dir_path)
    return [sys.executable, "-m", "backend.etax.runner", "--job", str(job_dir_path)], str(_PROJECT_DIR)


def start_job(kind: str, opts: dict, password: str = "") -> dict:
    """启动采集子进程。kind: login / sync。

    密码不落盘：只通过子进程环境变量传递（opts.json 里绝不含密码）。
    """
    with _LOCK:
        busy = running_job()
        if busy:
            who = str(busy.get("company_name") or "")
            doing = busy.get("message") or busy.get("stage") or "同步中"
            current = str(opts.get("company_name") or "")
            if who and who != current:
                error = f"「{who}」的同步任务正在进行（{doing}），请等它结束后再同步当前公司"
            else:
                error = f"已有任务正在进行（{doing}）"
            return {"ok": False, "error": error, "job_id": busy.get("job_id")}

        config.ensure_dirs()
        job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        d = job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)

        opts = dict(opts)
        opts["kind"] = kind
        (d / "opts.json").write_text(json.dumps(opts, ensure_ascii=False, indent=2), encoding="utf-8")

        log_file = open(d / "log.txt", "w", encoding="utf-8", buffering=1)
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("PYTHONPATH", None)
        env.setdefault("CEO_APP_HOME", str(config.APP_HOME))
        if password:
            env["ETAX_PASSWORD"] = password
        else:
            env.pop("ETAX_PASSWORD", None)
        if opts.get("account"):
            env["ETAX_ACCOUNT"] = str(opts["account"])
        else:
            env.pop("ETAX_ACCOUNT", None)

        try:
            cmd, cwd = _build_command(d)
            if not Path(cwd).is_dir():
                cwd = str(d)
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=flags,
                close_fds=True,
            )
        except Exception as exc:
            log_file.close()
            return {"ok": False, "error": f"无法启动采集进程：{exc}"}

        (d / "pid").write_text(str(proc.pid), encoding="utf-8")
        return {"ok": True, "job_id": job_id, "pid": proc.pid}


def cancel_job(job_id: str) -> bool:
    write_input(job_id, {"cancel": True})
    d = job_dir(job_id)
    deadline = time.time() + 8
    while time.time() < deadline:
        if read_state(job_id).get("stage") in TERMINAL:
            return True
        time.sleep(0.5)
    # 兜底：直接结束进程
    try:
        pid = int((d / "pid").read_text(encoding="utf-8").strip())
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    return True


def cleanup_old_jobs(keep: int = 20) -> None:
    dirs = sorted(config.JOBS_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for d in dirs[keep:]:
        state = read_state(d.name)
        if state.get("stage") in TERMINAL:
            try:
                for f in d.iterdir():
                    f.unlink()
                d.rmdir()
            except OSError:
                pass
