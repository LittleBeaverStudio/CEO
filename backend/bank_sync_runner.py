"""网银同步：子进程入口（v1.6.1）。

由主进程（api_server）以子进程拉起，架构照发票助手 `backend/etax/runner.py`：
浏览器与 Playwright 全在子进程内，关掉助手主窗口后同步仍可跑完；
所有状态落盘，卡在哪一步、拿到了哪些文件都能离线查。

启动方式：
    开发：python -m backend.bank_sync_runner --job <job_dir>
    打包：首席执行官.exe --bank-sync-job <job_dir>

通信全部走文件（无管道、无端口）：
    <job>/state.json   子进程写：阶段 / 消息 / 录制状态 / 待导入文件
    <job>/filemap.json 子进程写：file_id → files/ 下的文件名
    <job>/input.json   主进程写：{"command": "record"} 或 {"cancel": true}
    <job>/rule.json    子进程写：保存的示范流程（主进程负责入库）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from datetime import date
from pathlib import Path
from queue import Full

from . import bank_job, bank_sync

HEARTBEAT_SECONDS = 5
COMMAND_POLL = 0.4
TERMINAL = set(bank_job.TERMINAL)
# 只有「正在接收下载」这种纯机器动作超过 15 分钟无进展才强退；
# 等用户登录、输验证码不算卡死（那期间状态是 waiting）。
STALL_STATES = {"downloading"}
# 运行日志上限：超过就只留最后 400 行，避免长时间挂机把文件撑爆
LOG_MAX_BYTES = 512 * 1024
LAST_LOG_LINES = 400


def _write_json(path: Path, payload) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


class JobState:
    """把内存里的会话状态原子落到 state.json。"""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.filemap = self.dir / "filemap.json"
        self.heartbeat = self.dir / "heartbeat"
        self._lock = threading.RLock()
        self._last = ""
        self._log_key = None
        self._progress_at = time.monotonic()
        self._data: dict = {}

    @property
    def stage(self) -> str:
        return str(self._data.get("state") or "")

    def publish(self, session) -> None:
        # 一次拿锁把文件清单和文件映射读完：pump 线程也会调 set_status 触发这里，
        # 分开拿锁可能撞上 add_file 正在改字典（dictionary changed size）
        with bank_sync.LOCK:
            files = [info for _, info in list(session.files.values())]
            mapping = {file_id: path.name for file_id, (path, _) in list(session.files.items())}
            payload = {
                "state": session.state,
                "message": session.message,
                "files": files,
                "recording": session.recording,
                "recording_issue": session.recording_issue,
                "recorded_exports": list(session.checkpoints),
                "portal_retry": session.portal_retry,
                "login_status": session.login_status,
                "replay_status": session.replay_status,
                "replay_outcome": session.replay_outcome,
                "workflow_id": session.workflow_id,
                "login_diag": session.login_diag,
                "steps": len(session.steps),
                "rule_saved": bool(session.rule_saved or session.rule.get("steps")),
                "bank": session.bank,
                "url": session.url,
                "company_id": session.company_id,
                "account_id": session.account_id,
                "account_tail": session.account_no[-4:] if session.account_no else "",
                "period": bool(session.period),
                "sync_dates": [day.isoformat() for day in session.sync_dates] if session.sync_dates else None,
                # v1.7.6：抽屉里的阶段进度（登录网银 / 获取流水 / 获取回单 / 自动入账 / 关闭浏览器）
                "phases": [dict(phase) for phase in session.phases],
                "pid": os.getpid(),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        text = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True)
        with self._lock:
            if text == self._last:
                return
            self._last = text
            self._data = json.loads(text)
            self._progress_at = time.monotonic()
            # 先写 filemap 再写 state：主进程按 state 列文件时会去 filemap 找落盘名，
            # 反过来会在两文件之间出现"文件在列表、映射还没写"的空窗。
            _write_json(self.filemap, mapping)
            _write_json(self.path, self._data)
            self._append_log(self._data)

    def _append_log(self, data: dict) -> None:
        """把每次状态变化追加到 log.txt（v1.6.3）。

        之前日志只有崩溃栈，正常跑的时候整份是空的，用户看不到"卡在哪一步"。
        现在每换一次状态记一行，界面「运行日志」里就是一条时间线。
        v1.7.6：状态和消息都没变（只是文件数 / 进度在动）不再重复刷屏——
        之前工行一次同步会刷出 20 多行一模一样的「正在按 … 查询并导出（待导入 N 个文件）」。
        """
        key = (data.get("state"), data.get("message"), bool(data.get("recording")), data.get("replay_status"))
        if key == self._log_key:
            return
        self._log_key = key
        line = f"{data.get('updated_at', '')} [{data.get('state', '')}] {data.get('message', '')}"
        if data.get("recording"):
            line += f"　（示范中·已记录 {len(data.get('recorded_exports') or [])} 次下载）"
        if data.get("replay_status") == "paused":
            line += "　（自动执行已暂停）"
        pending = data.get("files") or []
        if pending:
            line += f"　（待导入 {len(pending)} 个文件）"
        path = self.dir / "log.txt"
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if path.stat().st_size > LOG_MAX_BYTES:
                kept = path.read_text(encoding="utf-8", errors="replace").splitlines()[-LAST_LOG_LINES:]
                path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        except OSError:
            pass

    def fail(self, message: str) -> None:
        with self._lock:
            self._data.update({"state": "failed", "message": message,
                               "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            _write_json(self.path, self._data)

    def monitor(self) -> None:
        """心跳 + 卡死兜底。心跳独立于主循环：主线程被 Playwright 卡住时它仍在跳。"""
        while True:
            try:
                self.heartbeat.write_text(str(time.time()), encoding="utf-8")
            except OSError:
                pass
            with self._lock:
                idle = time.monotonic() - self._progress_at
                stage = self.stage
            if idle > bank_job.STALL_SECONDS and stage in STALL_STATES:
                self.fail(f"网银下载超过 {bank_job.STALL_SECONDS // 60} 分钟没有进展，已中止本次同步")
                os._exit(1)
            time.sleep(HEARTBEAT_SECONDS)


def _pump(job: JobState, session: bank_sync.BankSession) -> None:
    """消费主进程写在 input.json 里的指令。"""
    input_path = job.dir / "input.json"
    while True:
        time.sleep(COMMAND_POLL)
        if not input_path.is_file():
            continue
        try:
            raw = json.loads(input_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        try:
            input_path.unlink()
        except OSError:
            pass
        if not isinstance(raw, dict):
            continue
        if raw.get("cancel"):
            session.stop.set()
            continue
        command = str(raw.get("command") or "")
        if not command:
            continue
        if command == "save_recording":
            if session.state != "waiting" or session.stop.is_set():
                session.set_status("waiting", "请在当前会话完成示范后保存。")
                continue
            try:
                session.save_recording(lambda rule: _write_json(job.dir / "rule.json", rule))
            except ValueError as exc:
                session.set_status("waiting", str(exc))
            continue
        try:
            session.commands.put_nowait({"action": command, "label": str(raw.get("label") or "")})
        except Full:
            session.set_status("waiting", "上一次导出仍在等待，请稍候再试。")


def _force_utf8_streams() -> None:
    """v1.7.3：日志乱码修复。

    打包版（PyInstaller --windowed）里 stdout/stderr 默认跟系统代码页（GBK），
    PYTHONIOENCODING 在冻结进程里不生效：flow_log 的 print 以 GBK 字节写进 log.txt，
    而 JobState._append_log 又以 UTF-8 追加，同一份日志两种编码，中文全成乱码。
    这里在启动最前面把两个流统一成 UTF-8（与 _append_log 一致）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass


def _attach_shared_log(directory: Path) -> None:
    """v1.8.7：把 print 输出改为每次以追加模式打开 log.txt。

    之前子进程 stdout 是主进程以 "ab" 打开的同一个 log.txt 句柄，Windows 上继承来的
    句柄文件指针停在上一次写入的位置，后续 print 会从旧偏移写回去，把
    JobState._append_log 刚写的状态行（暂停原因、等待提示等）覆盖掉，日志查不到卡在哪。
    这里改成子进程自己以追加模式重新打开，两个写入方各自 append，不再互相覆盖。
    """
    path = directory / "log.txt"
    try:
        stream = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return
    sys.stdout = stream
    sys.stderr = stream


def main(argv: list[str] | None = None) -> int:
    _force_utf8_streams()
    parser = argparse.ArgumentParser(description="首席执行官 · 网银同步子进程")
    parser.add_argument("--job", required=True, help="任务目录")
    args = parser.parse_args(argv)

    directory = Path(args.job)
    _attach_shared_log(directory)
    job = JobState(directory)
    try:
        opts = json.loads((directory / "opts.json").read_text(encoding="utf-8"))
    except Exception as exc:
        job.fail(f"任务参数读取失败：{type(exc).__name__}")
        return 1

    raw_period = opts.get("period")
    period = None
    if raw_period:
        try:
            period = (date.fromisoformat(str(raw_period[0])), date.fromisoformat(str(raw_period[1])))
        except (TypeError, ValueError, IndexError):
            period = None

    session = bank_sync.BankSession(
        str(opts.get("url") or ""),
        int(opts.get("company_id") or 0),
        str(opts.get("account_id") or ""),
        str(opts.get("account_no") or ""),
        rule=opts.get("rule") or {},
        days=int(opts.get("days") or 7),
        manual=bool(opts.get("manual")),
        period=period,
        sync_dates=tuple(date.fromisoformat(day) for day in opts["sync_dates"]) if opts.get("sync_dates") else None,
        workflow_id=str(opts.get("workflow_id") or ""),
        bank=str(opts.get("bank") or ""),
        browser=str(opts.get("browser") or ""),
        browser_path=str(opts.get("browser_path") or ""),
        work_dir=directory / "files",
        on_state=job.publish,
    )
    job.publish(session)
    # v1.7.7：日志开头写一行任务环境（版本/系统/银行/账户尾号/查询区间）。导出的诊断日志
    # 第一眼就能看清是在什么环境下跑的哪一次任务。
    try:
        import platform as _platform

        from . import config as _config

        dates = opts.get("sync_dates") or []
        span = f"{dates[0]} 至 {dates[1]}" if len(dates) == 2 else "（未指定区间）"
        print(f"[任务] {directory.name} · {opts.get('bank') or 'other'} · 账户尾号 "
              f"{str(opts.get('account_no') or '')[-4:]} · 查询区间 {span} · "
              f"首席执行官 v{_config.APP_VERSION} · {_platform.platform()} · "
              f"Python {sys.version.split()[0]}", flush=True)
    except Exception:
        pass
    # 自动示范的落盘出口：会话每收到一次下载就写一份 rule.json，
    # 主进程下一次轮询时入库（子进程不碰 sqlite）。
    session.persist = lambda rule: _write_json(directory / "rule.json", rule)
    threading.Thread(target=_pump, args=(job, session), daemon=True, name="ceo-bank-input").start()
    # v1.7.8：心跳线程之前定义了却没启动（heartbeat 文件从来没写过）——主进程靠它 + 进程映像
    # 双重判断子进程是否还活着，防 PID 被别的进程复用后一直误判「还在运行」。
    threading.Thread(target=job.monitor, daemon=True, name="ceo-bank-monitor").start()

    try:
        session.run()
    except Exception as exc:
        traceback.print_exc()
        job.fail(f"同步进程异常退出：{type(exc).__name__}: {exc}")
        return 1
    finally:
        job.publish(session)
    return 0


if __name__ == "__main__":
    sys.exit(main())
