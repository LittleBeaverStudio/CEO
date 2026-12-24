"""电子税务局采集：子进程入口。

由主进程（api_server）以子进程方式拉起，避免浏览器自动化与 Flask 请求线程
互相牵连；关掉助手窗口后任务仍可继续跑完。

启动方式：
    开发：python -m etax.runner --job <job_dir>
    打包：小河狸发票助手.exe --etax-job <job_dir>

通信全部走文件（无管道、无端口）：
    <job>/state.json   子进程写：阶段 / 进度 / 是否等待验证码 / 结果 / 错误
    <job>/input.json   主进程写：{"code": "123456"} 或 {"cancel": true}
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config, tasks
from .helpers import human_error, log, set_auto_mode, set_progress_hook
from .red_refs import original_refs
from .session import Session, browser_windows
from .sheet_names import resolve_sheet_name

STAGES = ("starting", "browser", "login_form", "need_slider",
          "logged_in", "running", "identity_selection", "done", "error", "cancelled")
_ITEM_LABELS = {
    "invoice_out": "发票明细·开具",
    "invoice_in": "发票明细·取得",
    "originals_out": "电子发票原件·开具",
    "originals_in": "电子发票原件·取得",
    "usage": "认证发票（用途确认）",
    "filing": "纳税申报表",
    "finreport": "财务报表",
}


def _plan_items(items, companies=None) -> list[dict]:
    """把用户勾选的项目展开成完整步骤清单，卡死时用来补齐未执行的提示框。"""
    keys: list[str] = []
    for item in items or ():
        if item == "originals":
            keys.extend(("originals_out", "originals_in"))
        elif item in _ITEM_LABELS:
            keys.append(item)
    plan: list[dict] = []
    if companies:
        for company in companies:
            suffix = f":{company['company_id']}"
            for key in keys:
                plan.append({"key": key + suffix,
                             "label": f"{company['company_name']} · {_ITEM_LABELS[key]}"})
    else:
        for key in keys:
            plan.append({"key": key, "label": _ITEM_LABELS[key]})
    return plan
# 普通步骤（查询/导出/翻页）也可能因为税局站点慢而超过 240 秒；
# 原来的 240 秒看门狗会把正常的「取得发票查询」误杀（用户 2.4.6 实测多次）。
DEFAULT_STALL_SECONDS = 10 * 60
# 取件阶段是税局后台批量打包，最慢；fetch_batch_zips 自身预算 15 分钟，
# 再加进入进度页/翻页的余量，看门狗必须放宽到 20 分钟，否则会在取件中途
# 把进程连同已下载文件一起杀掉（60 秒级等待 × 多批就会超过原来的 240 秒）。
ORIGINAL_RETRIEVAL_STALL_SECONDS = 20 * 60


class SyncStalled(KeyboardInterrupt):
    pass


# ---------------------------------------------------------------------------
# 任务状态文件
# ---------------------------------------------------------------------------
class Job:
    def __init__(self, job_dir: Path) -> None:
        self.window_requested = False
        self.dir = Path(job_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.input_path = self.dir / "input.json"
        self._lock = threading.RLock()
        self._last_activity = time.monotonic()
        self.stall_timeout = DEFAULT_STALL_SECONDS
        self._stall_reason = ""
        self._stall_requested_at = 0.0
        self._data = {
            "stage": "starting",
            "message": "",
            "need_input": None,
            "items": [],
            "result": None,
            "error": "",
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": "",
        }
        self.write()

    def write(self) -> None:
        self._last_activity = time.monotonic()
        self._data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def update(self, **kw) -> None:
        with self._lock:
            self._data.update(kw)
            self.write()

    def item(self, key: str, label: str, status: str = "running", detail: str = "") -> None:
        """更新单项进度（同 key 覆盖）。"""
        with self._lock:
            items = self._data.setdefault("items", [])
            for it in items:
                if it.get("key") == key:
                    it.update({"status": status, "detail": detail})
                    break
            else:
                items.append({"key": key, "label": label, "status": status, "detail": detail})
            self.write()

    def stop_stalled_sync(self, timeout: int) -> None:
        with self._lock:
            now = time.monotonic()
            if self._stall_reason:
                # 驱动完全卡死时主线程无法自行退出。之前落盘的结果仍可入库。
                if self._data["stage"] == "running" and now - self._stall_requested_at >= 30:
                    self.finish_stalled()
                    os._exit(1)
                return
            if (self._data["stage"] != "running"
                    or self._data.get("need_input") in ("business_verification", "identity_selection")
                    or now - self._last_activity < timeout):
                return
            last_step = self._data["message"]
            running = next((item for item in reversed(self._data["items"])
                            if item["status"] == "running"), None)
            context = running["label"] if running else last_step
            if context and last_step and last_step != context:
                context = f"{context}：{last_step}"
            self._stall_reason = (
                f"税局页面超过 {timeout // 60} 分钟没有响应（{context}），已停止本轮；"
                "通常是税局页面卡死、网络中断或该查询无响应，不是数据本身的问题，建议重试该企业")
            self._stall_requested_at = now
            self.update(message="浏览器长时间未响应，正在结束同步并保留已取得的文件")

    def finish_stalled(self) -> None:
        with self._lock:
            for item in self._data["items"]:
                if item["status"] == "running":
                    item.update(status="failed", detail=self._stall_reason)
            # 卡死时进程在当前步骤被直接结束，后面的步骤连提示框都没有。
            # 按勾选项目清单补齐“未执行”，让用户知道哪些没跑、为什么。
            existing = {item["key"] for item in self._data["items"]}
            for planned in self._data.get("planned_items") or []:
                if planned["key"] not in existing:
                    self._data["items"].append({
                        "key": planned["key"], "label": planned["label"],
                        "status": "failed", "detail": "上一项页面卡住，未执行",
                    })
                    existing.add(planned["key"])
            has_files = any((self._data["result"] or {}).values())
            if has_files:
                self.update(stage="done", message=self._stall_reason, need_input=None)
            else:
                self.update(stage="error", error=self._stall_reason, need_input=None)

    def check_running(self) -> None:
        if self._stall_reason:
            raise SyncStalled(self._stall_reason)
        if self.cancel_requested():
            raise KeyboardInterrupt("用户取消")

    def checkpoint(self, key: str, files: list[str], *, append: bool = False) -> None:
        with self._lock:
            result = dict(self._data["result"] or {})
            result[key] = list(dict.fromkeys(result.get(key, []) + files)) if append else files
            if result != self._data["result"]:
                self.update(result=result)

    def cancel_requested(self) -> bool:
        try:
            raw = json.loads(self.input_path.read_text(encoding="utf-8"))
            return bool(raw.get("cancel"))
        except Exception:
            return False

    def take_input(self) -> dict:
        """读取并消费 input.json（弹出窗口/确认登录/取消都走这里）。"""
        try:
            raw = json.loads(self.input_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        try:
            self.input_path.unlink()
        except OSError:
            pass
        return raw if isinstance(raw, dict) else {}

    def login_confirmation_requested(self) -> bool:
        try:
            raw = json.loads(self.input_path.read_text(encoding="utf-8"))
            if not raw.get("confirm_login"):
                return False
            self.input_path.unlink()
            return True
        except Exception:
            return False

    def take_show_window(self) -> bool:
        """只消费单独的 show_window 指令，别抢 cancel/confirm_login。

        同步过程中点「查看税局窗口」时 input.json 只有 show_window 一个键；
        如果同时还带着取消/确认，留给业务侧的 take_input() 处理。
        """
        try:
            raw = json.loads(self.input_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if (not isinstance(raw, dict) or not raw.get("show_window") or len(raw) > 1
                or self._data.get("need_input") in ("login_confirmation", "business_verification")):
            return False
        try:
            self.input_path.unlink()
        except OSError:
            pass
        return True

# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------
def _visible_inputs(page) -> list[dict]:
    """列出页面上可见的输入框（索引与 Playwright 的 input 顺序一致）。"""
    try:
        return page.evaluate(
            """() => [...document.querySelectorAll('input')]
                .map((i, idx) => ({idx, ph: i.placeholder || '', type: i.type || '',
                                   vis: !!i.offsetParent, dis: !!i.disabled}))
                .filter(x => x.vis && !x.dis && x.type !== 'hidden')"""
        ) or []
    except Exception:
        return []


def _login_form_ready(page) -> bool:
    """只要出现可见的密码框，就认为登录表单已就绪（不依赖具体 class）。"""
    if page is None:
        return False
    return any(f["type"] == "password" for f in _visible_inputs(page))


def _reach_login_form(session, *, seconds: int = 12):
    """在登录表单可用时立即返回，兼顾门户的自动登录跳转。"""
    if not _login_form_ready(session.page):
        session.ensure_portal(seconds=seconds, login_ready=_login_form_ready)
    return session.page if _login_form_ready(session.page) else None


def _pick_input(fields: list[dict], keys: tuple, password: bool = False):
    pool = [f for f in fields if (not password or f["type"] == "password")]
    for f in pool:
        if any(k in f["ph"] for k in keys):
            return f["idx"]
    # 密码框经常没有 placeholder，直接取第一个可见密码框
    if password and pool:
        return pool[0]["idx"]
    return None


def _fill_account(page, tax_id: str, account: str, password: str) -> None:
    """填三件套。按 placeholder / type 定位，不依赖 el-input 之类会变的 class。"""
    from .helpers import log as _log
    fields = _visible_inputs(page)
    _log("登录页输入框：" + str([(f["idx"], f["ph"], f["type"]) for f in fields]))

    targets = [
        (_pick_input(fields, ("统一社会信用代码", "纳税人识别号")), tax_id, "税号"),
        (_pick_input(fields, ("身份证", "手机号", "用户名")), account, "账号"),
        (_pick_input(fields, ("密码",), password=True), password, "密码"),
    ]
    filled = 0
    for idx, value, label in targets:
        if idx is None:
            continue
        try:
            page.locator("input").nth(idx).fill(value)
            filled += 1
            page.wait_for_timeout(200)
        except Exception as exc:
            _log(f"填「{label}」失败：{type(exc).__name__}")
    if filled < 2:
        raise RuntimeError(f"只填上 {filled} 个输入框；页面输入框：{fields}")
    _log("登录表单已填写")


def _click_login(page) -> bool:
    # 优先 JS 直点「最靠下的可见登录按钮」：登录页顶部常有一个同名 tab/链接，
    # 取 last 有时会点到它，导致填了表却没提交。
    try:
        hit = page.evaluate(
            """() => {
                const btns = [...document.querySelectorAll('button')].filter(b => {
                    const t = (b.innerText || '').trim();
                    const r = b.getBoundingClientRect();
                    return t === '登录' && r.width > 0 && r.height > 0 && !b.disabled;
                });
                if (!btns.length) return false;
                btns.sort((a, b) => b.getBoundingClientRect().top - a.getBoundingClientRect().top);
                btns[0].click();
                return true;
            }"""
        )
        if hit:
            return True
    except Exception:
        pass
    for sel in ("button:has-text('登录')", ".el-button:has-text('登录')"):
        try:
            btn = page.locator(sel).last
            if btn.count():
                btn.click(timeout=3000)
                return True
        except Exception:
            continue
    try:
        page.get_by_text("登录", exact=True).last.click(timeout=3000)
        return True
    except Exception:
        return False


def _slider_box(page):
    try:
        return page.evaluate(
            """() => {
                const el = document.querySelector('.slide-verify .drag')
                        || document.querySelector('.drag');
                if (!el) return null;
                const r = el.getBoundingClientRect();
                if (r.width < 4 || r.height < 4) return null;
                const p = el.closest('.slide-verify') || el.parentElement;
                const pr = p.getBoundingClientRect();
                return {x:r.x, y:r.y, w:r.width, h:r.height,
                        px:pr.x, pw:pr.width, py:pr.y, ph:pr.height};
            }"""
        )
    except Exception:
        return None


def _slider_passed(page) -> bool:
    try:
        return bool(page.evaluate(
            """() => {
                const t = document.querySelector('.drag_text');
                const box = document.querySelector('.slide-verify');
                const passed = (t && /成功|通过/.test(t.innerText || ''));
                const gone = !box || box.getBoundingClientRect().height < 4;
                return !!(passed || gone);
            }"""
        ))
    except Exception:
        return False


def solve_slider(page, attempts: int = 3) -> bool:
    """模拟人手拖动滑块到最右。失败返回 False，交由调用方降级为人工。"""
    for _ in range(attempts):
        box = _slider_box(page)
        if not box:
            page.wait_for_timeout(1500)
            continue
        start_x = box["x"] + box["w"] / 2
        start_y = box["y"] + box["h"] / 2
        end_x = box["px"] + box["pw"] - box["w"] / 2 - 3
        try:
            page.mouse.move(start_x, start_y)
            page.mouse.down()
            steps = 30
            for i in range(1, steps + 1):
                t = i / steps
                x = start_x + (end_x - start_x) * t
                y = start_y + random.uniform(-0.8, 0.8)
                page.mouse.move(x, y)
                page.wait_for_timeout(random.randint(9, 22))
            page.mouse.up()
        except Exception:
            continue
        page.wait_for_timeout(1800)
        if _slider_passed(page):
            log("滑块已通过")
            return True
        log("滑块未通过，重试")
        page.wait_for_timeout(1200)
    return False


def _manual_login_fallback(job: Job, session: Session, page, reason: str, tax_id: str = "",
                           ready=None, *, timeout_is_error: bool = True,
                           auto_foreground: bool = True) -> str:
    """自动识别用户验证完成，也接受用户点击登录确认。

    auto_foreground=False 用于多公司批量切换下一家：税局可能要求重新短信验证，
    但不该突然把浏览器窗口抢到用户面前。窗口保持后台，进度面板提示用户点
    「查看税局窗口」后再验证。
    """
    from .helpers import page_text
    page = page or session.page
    # 同一次登录里可能被多次调用（填表失败→兜底、点登录失败→兜底），
    # 每次都弹一次窗口会反复打断用户；同一任务 60 秒内只自动前置一次。
    # 用户点「查看税局窗口」走下面的 show_window 分支，不受此限制。
    if auto_foreground:
        last = getattr(job, "_last_onscreen", 0.0)
        if session.silent or time.time() - last > 60:
            session.silent = False
            info = _bring_onscreen(page)
            try:
                job._last_onscreen = time.time()
            except Exception:
                pass
        else:
            info = {"cdp": True, "found": 0, "moved": False, "foreground": True}
    else:
        session.silent = True
        info = {"cdp": True, "found": 0, "moved": False, "foreground": False}
    url = ((page.url if page else "") or "")[:80]
    body = (page_text(page)[:80] if page else "").replace("\n", " ")
    log(f"等待用户确认登录：{reason}｜{url}｜{body}｜移窗={info}")
    if not auto_foreground:
        tip = "税务局窗口保持在后台，点面板里的「查看税局窗口」完成短信、图形或扫码验证"
    elif info.get("foreground") or info.get("moved") or info.get("cdp"):
        tip = "税务局窗口已切到前台，请在那里完成短信、图形或扫码验证"
    else:
        tip = "没能自动弹出税务局窗口：请点任务栏里的 Edge/Chrome 窗口完成验证"
    hint = "请进入目标企业业务首页，再点“我已登录，继续”"
    role_tip = "请在税局窗口的「身份类型选择」中点「确定」，助手核验目标企业后会自动继续"
    deadline = time.time() + 300
    next_check = time.monotonic()
    role_handled = False
    role_pending = False
    challenge_noted = False
    while time.time() < deadline:
        if page is not None and not page.is_closed() and tasks.download_challenge_page(page, timeout=0.12):
            # 登录页上的图形/短信验证码也会命中「下载验证」的特征串。登录阶段
            # 还没注册下载验证的处理器，直接走 _wait_download_verification 会抛
            # OriginalDownloadRejected，把整个登录（以及浏览器窗口）一起带走
            # ——2026-12-15 实测：输完账号点验证码时页面直接关掉。
            # 这里改成：有处理器就交给它，没有就继续等用户自己完成验证。
            if callable(getattr(page.context, "_etax_download_verification", None)):
                tasks._wait_download_verification(page)
            elif not challenge_noted:
                log("登录页出现图形/短信验证，等待用户完成后自动继续")
                challenge_noted = True
        else:
            challenge_noted = False
        role_pending = page is not None and not page.is_closed() and tasks.identity_role_pending(page)
        if role_pending and not role_handled:
            try:
                role_handled = bool(tasks._select_identity_role(page))
                role_pending = not page.is_closed() and tasks.identity_role_pending(page)
            except tasks.IdentityRoleConfirmationRequired as exc:
                role_handled = True
                log(str(exc))
                if exc.challenge:
                    role_handled = False
                    if callable(getattr(page.context, "_etax_download_verification", None)):
                        tasks._wait_download_verification(page)
                    else:
                        log("身份确认前需要在浏览器里完成验证，完成后会自动继续")
        if role_pending:
            job.update(stage="login_form", need_input=None, checking_login=False, message=role_tip)
        elif role_handled and (page.is_closed() or not tasks._is_login_page(page)):
            job.update(stage="login_form", need_input=None, message="正在等待税局返回目标企业的办税首页")
        else:
            left = max(0, int(deadline - time.time()))
            job.update(stage="login_form", need_input="login_confirmation",
                       message=f"{hint}。{tip}。剩余 {left // 60} 分 {left % 60} 秒")
        action = job.take_input()
        if action.get("cancel"):
            return "stopped"
        if not role_pending and (
                action.get("confirm_login") or (not action.get("show_window") and time.monotonic() >= next_check)):
            manual = bool(action.get("confirm_login"))
            if manual:
                job.update(checking_login=True, message="正在核对企业业务页面…")
            selected = session.select_enterprise(tax_id) if manual else session.select_enterprise(tax_id, seconds=3)
            confirmed = None
            if selected is not False and ready is not None:
                base = session.page or page
                if base is not None and not base.is_closed():
                    confirmed = tasks._existing_tab(base, ready)
            logged_in = (confirmed is not None if ready is not None else session.looks_logged_in())
            if (selected is False or not logged_in) and manual:
                hint = "还未识别到目标企业业务页。若仍显示“登录”或“选择企业”，请在税务局窗口完成"
                job.update(checking_login=False, message=f"{hint}，然后再点“我已登录，继续”。")
                log("已收到登录确认，企业业务页尚未就绪")
            if selected is not False and logged_in:
                if confirmed is not None:
                    session.page = session.portal_page = confirmed
                if ready is None and session.page is not None:
                    _recover_enterprise_landing(session)
                session.save_state()
                job.update(stage="logged_in", need_input=None, checking_login=False,
                           message="已识别企业业务页，正在继续")
                return "logged_in"
            next_check = time.monotonic() + 1
        if action.get("show_window"):
            again = _bring_onscreen(page)
            hint = ("已再次把税务局窗口切到前台"
                    if again.get("foreground") else
                    "已尝试切到前台；仍看不到请点任务栏里的 Edge/Chrome 图标")
            log(f"用户请求弹出窗口：{again}")
            job.update(message=f"{hint}。{role_tip}" if role_pending else f"{hint}。完成后点“我已登录，继续”。")
            continue
        if page is not None and not page.is_closed():
            page.wait_for_timeout(1000)
        else:
            time.sleep(1)
    timeout_message = f"等待登录确认超时（{reason}）"
    if role_pending:
        timeout_message = "等待确认办税身份超时，请在税局的「身份类型选择」中点「确定」"
    elif role_handled and job._data["need_input"] is None:
        timeout_message = "确认办税身份后，税局未返回目标企业的办税首页"
    if timeout_is_error:
        job.update(stage="error", error=timeout_message, need_input=None)
    else:
        job.update(stage="running", need_input=None, checking_login=False, message=timeout_message)
    return "timeout"


def _recover_enterprise_landing(session: Session) -> None:
    page = session.page
    if page is None or page.is_closed():
        return
    profile = tasks._existing_tab(page, tasks.is_enterprise_profile)
    if profile is None:
        return
    portal = page if tasks.is_portal_home(page) else tasks.goto_portal_home(profile)
    if tasks.is_portal_home(portal):
        session.page = session.portal_page = portal
        tasks._close_profile_tabs(portal)
        log("税局已打开企业基本信息页，助手切回办税首页")
        # 静默：只激活标签，不把浏览器窗口拉到前台
        try:
            from .helpers import activate_tab
            activate_tab(portal)
        except Exception:
            pass


def do_login(job: Job, session: Session, opts: dict, *, auto_foreground: bool = True) -> bool:
    """自动填写账号密码，人工完成税务局验证后由用户确认继续。"""
    def wait_for_login(target, reason):
        outcome = _manual_login_fallback(job, session, target, reason, opts.get("tax_id", ""),
                                         timeout_is_error=not opts.get("batch"),
                                         auto_foreground=auto_foreground)
        if outcome == "stopped" and opts.get("batch"):
            raise KeyboardInterrupt("用户取消")
        return outcome == "logged_in"

    job.update(stage="browser", message="正在打开电子税务局…")
    # 「登录」是用户主动点的，窗口越早出现越好：先把离屏窗口搬到屏幕内，
    # 用户能立刻看到浏览器在干什么，而不是在抽屉里干等十几秒。
    if auto_foreground and not session.looks_logged_in():
        info = _bring_onscreen(session.page)
        log(f"登录任务：浏览器窗口已前置 {info}")
    job.update(stage="login_form", message="正在打开登录页…")
    # 登录页（tpass）在浏览器刚启动、内存紧张时会十几秒才渲染出输入框。
    # 等 12 秒就放弃的话，后面连账号密码都不会填，用户看到的就是「空表单」。
    page = _reach_login_form(session, seconds=30)
    if page is None and not session.looks_logged_in():
        log("登录页表单尚未出现，再等 20 秒")
        page = _reach_login_form(session, seconds=20)
    if session.looks_logged_in():
        _recover_enterprise_landing(session)
        job.update(stage="logged_in", message="已是登录状态")
        session.save_state()
        return True

    if page is None:
        return wait_for_login(page, "登录页未加载出输入框")

    job.update(stage="login_form", message="正在填写登录信息…")
    try:
        _fill_account(page, opts["tax_id"], opts["account"], opts["password"])
    except Exception as exc:
        return wait_for_login(page, str(exc))
    job.update(stage="login_form", message="已自动填好账号密码，正在提交…")
    _bring_onscreen(page)          # 提交前置前，用户才能看到滑块/扫码/验证码
    if not _click_login(page):
        return wait_for_login(page, "未找到登录按钮")

    # 点完登录别只等 2.5 秒：滑块/跳转经常要 4~8 秒，等太短会把本来能自动
    # 完成的登录误判成「需要人工验证」，用户每次都得手动点一次继续。
    deadline = time.time() + 12
    slider_tried = False
    profile_checked = False
    while time.time() < deadline:
        if not profile_checked and tasks._existing_tab(session.page or page, tasks.is_enterprise_profile) is not None:
            _recover_enterprise_landing(session)
            profile_checked = True
        if session.looks_logged_in():
            session.save_state()
            job.update(stage="logged_in", message="登录成功，登录态已保存")
            return True
        body = ""
        try:
            body = page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
        except Exception:
            pass
        if any(k in body for k in ("密码错误", "用户名或密码", "验证码错误", "账号或密码")):
            return wait_for_login(page, "账号或密码未通过，需手动登录")
        if not slider_tried and _slider_box(page):
            slider_tried = True
            job.update(stage="need_slider", message="请在浏览器中完成滑块验证…")
            if not solve_slider(page):
                break
            continue
        page.wait_for_timeout(1000)

    if session.looks_logged_in():
        if not profile_checked:
            _recover_enterprise_landing(session)
        session.save_state()
        job.update(stage="logged_in", message="登录成功，登录态已保存")
        return True

    return wait_for_login(page, "税务局需要人工验证")


def _relogin_for_company(job: Job, session: Session, opts: dict,
                         company_name: str, tax_id: str, *, already_logged_out: bool = False):
    """退出当前企业，按目标税号重新登录（单公司换主体 = B 方案）。

    用户反馈：同一地区先同步 A 再同步 B，浏览器会停在 A 的首页；税局账户中心
    的「身份切换」清单有时还不包含当前主体，切起来容易只剩一家。直接退出旧
    企业、用目标税号重新登录最稳，代价是用户要做一次短信/扫码验证。
    """
    page = session.portal_page or session.page
    job.update(stage="login_form", need_input=None, checking_login=False,
               message=f"正在重新登录「{company_name}」")
    if already_logged_out:
        login_page = page
        context = session.context
        for target in list(getattr(context, "pages", ()) or ()):
            if target is page:
                continue
            try:
                if not target.is_closed():
                    target.close()
            except Exception:
                continue
        session.page = login_page
        session.portal_page = None
    else:
        try:
            login_page = tasks.logout_portal(page)
        except Exception as exc:
            log(f"退出当前企业失败：{human_error(exc)}")
            return None
        session.page = session.portal_page = login_page
    session.save_state()
    auto_foreground = not opts.get("batch")
    if opts.get("password"):
        ok = do_login(job, session, opts, auto_foreground=auto_foreground)
    else:
        outcome = _manual_login_fallback(
            job, session, login_page, f"请登录「{company_name}」（税号 {tax_id}）",
            tax_id, timeout_is_error=False, auto_foreground=auto_foreground)
        if outcome == "stopped":
            raise KeyboardInterrupt("用户取消")
        ok = outcome == "logged_in"
    if not ok:
        return None
    logged = session.portal_page or session.page
    if tax_id and not tasks.confirmed_enterprise_portal(logged, company_name, tax_id):
        selected = session.select_enterprise(tax_id, seconds=10)
        if selected:
            logged = session.portal_page or session.page
    if tax_id and not tasks.confirmed_enterprise_portal(logged, company_name, tax_id):
        # 登录后税局可能停在选择企业/账户中心，再给用户一次确认机会
        def ready(target):
            return tasks.confirmed_enterprise_portal(target, company_name, tax_id)

        outcome = _manual_login_fallback(job, session, logged, "请进入目标企业业务首页",
                                         tax_id, ready=ready, timeout_is_error=False,
                                         auto_foreground=auto_foreground)
        if outcome == "stopped":
            raise KeyboardInterrupt("用户取消")
        logged = session.portal_page if outcome == "logged_in" else None
    if logged is None or not tasks.confirmed_enterprise_portal(logged, company_name, tax_id):
        return None
    session.page = session.portal_page = logged
    session.save_state()
    return logged


_WINDOW_TITLE_HINTS = ("电子税务局", "发票", "国家税务总局", "全国统一规范")


def _win32_show_browser(title: str = "") -> dict:
    """恢复本次采集的浏览器窗口，优先显示正在等待验证的页面。

    广州 2.6.0 实测：同一台机器上会同时存在两个浏览器窗口（手动从快速启动栏
    打开的那个＋Playwright 起的那个），原来只取 windows[0]，很可能把用户真正
    想看的那一个留在屏幕外，日志里就出现 found=2 但「窗口出来了页面还是登录页」。
    现在按窗口标题挑：先精确匹配传入标题，再按「电子税务局/发票」等关键字，
    并把每个窗口的标题都写进日志，下次就能直接看出弹的是哪一个。
    """
    info = {"found": 0, "moved": False, "foreground": False}
    if os.name != "nt":
        return info
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    windows = browser_windows()
    info["found"] = len(windows)
    if not windows:
        return info
    titles = {}
    for candidate in windows:
        text = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(candidate, text, len(text))
        titles[candidate] = text.value.strip()
    info["titles"] = [value or "-" for value in titles.values()]

    def rank(item) -> int:
        value = item[1]
        if title and title in value:
            return 0
        for index, hint in enumerate(_WINDOW_TITLE_HINTS):
            if hint in value:
                return 1 + index
        return 99

    hwnd = min(titles.items(), key=rank)[0]
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    rect = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)) and (rect.left <= -500 or rect.top <= -500):
        info["moved"] = bool(user32.MoveWindow(hwnd, 80, 40, 1440, 900, True))
    flags = 0x1 | 0x2 | 0x40  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, flags)
    user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, flags)
    info["foreground"] = bool(user32.SetForegroundWindow(hwnd))
    return info


def _bring_onscreen(page=None) -> dict:
    """把离屏的浏览器窗口移回屏幕内并置前，供用户手动登录/过滑块。

    返回 {cdp, found, moved, foreground}。
    """
    info = {"cdp": False, "found": 0, "moved": False, "foreground": False}
    title = ""

    # 1) CDP 改窗口位置：比 SendMessage/MoveWindow 更可靠，能处理离屏实例
    if page is not None:
        try:
            page.bring_to_front()
        except Exception:
            pass
        try:
            cdp = page.context.new_cdp_session(page)
            wid = cdp.send("Browser.getWindowForTarget")["windowId"]
            try:
                cdp.send("Browser.setWindowBounds",
                         {"windowId": wid, "bounds": {"windowState": "normal"}})
            except Exception:
                pass
            cdp.send("Browser.setWindowBounds",
                     {"windowId": wid,
                      "bounds": {"left": 80, "top": 40, "width": 1440, "height": 900}})
            info["cdp"] = True
        except Exception as exc:
            log(f"CDP 移窗失败：{type(exc).__name__}")
        try:
            title = page.title().strip()
        except Exception:
            pass

    info.update(_win32_show_browser(title))
    return info


def _start_window_watcher(job: Job, session: Session) -> None:
    """每秒响应一次「查看税局窗口」：登录/同步任何阶段都能把窗口叫到前台。"""
    def loop() -> None:
        while True:
            try:
                if job.take_show_window():
                    job.window_requested = True
                    session.silent = False
                    info = _win32_show_browser()
                    log(f"用户请求查看税务局窗口：{info}")
                    if not info["found"]:
                        message = "没有找到税务局的浏览器窗口，请从任务栏打开"
                    elif info["foreground"] or info["moved"]:
                        message = "税务局窗口已打开"
                    else:
                        message = "税务局窗口已在任务栏点亮，若没看到请点一下任务栏的浏览器窗口"
                    job.update(message=message)
            except Exception:
                pass
            time.sleep(0.8)

    threading.Thread(target=loop, daemon=True).start()


# ---------------------------------------------------------------------------
# 同步
# ---------------------------------------------------------------------------
def _work_page(session: Session, page, *, invoice_task: bool = False):
    """保留活动门户，让任务优先复用本次会话已打开的业务页。"""
    if invoice_task:
        business = tasks._existing_tab(page, tasks.is_full_invoice_query, same_company=True)
        if business is None:
            business = tasks._existing_tab(page, tasks.is_invoice_dashboard, same_company=True)
        if business is not None:
            return business
        entry_error = getattr(page.context, "_etax_invoice_entry_error", None)
        if entry_error is not None:
            raise entry_error

    portal = session.portal_page
    if portal is not None and not portal.is_closed() and tasks.is_portal_home(portal):
        return portal
    if page is not portal and not page.is_closed() and tasks.is_portal_home(page):
        return page
    target = tasks.goto_portal_home(page)
    if target is not page:
        session.portal_page = target
    return target


_RED_STATUSES = {"已红冲-全额", "已红冲-部分"}
_MAX_RED_MONTHS = 6


def _detail_rows(path: Path) -> list[dict]:
    """读税局导出的明细（发票基础信息表）为字典行。"""
    import openpyxl
    try:
        from ..openpyxl_compat import patch_openpyxl_filter_tolerance
    except ImportError:
        from openpyxl_compat import patch_openpyxl_filter_tolerance
    patch_openpyxl_filter_tolerance()

    rows: list[dict] = []
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        log(f"读取明细失败 {path.name}：{type(exc).__name__}")
        return rows
    try:
        sheet_name = resolve_sheet_name(workbook.sheetnames, "发票基础信息", "信息汇总表")
        sheet = workbook[sheet_name] if sheet_name else None
        if sheet is None:
            return rows
        values = sheet.values
        header = None
        for line in values:
            names = {str(value or "").strip(): idx for idx, value in enumerate(line)}
            if "开票日期" in names and ("数电发票号码" in names or "发票号码" in names):
                header = names
                break
        if header is None:
            return rows
        for line in values:
            rows.append({name: (line[idx] if idx < len(line) else None)
                         for name, idx in header.items()})
    finally:
        workbook.close()
    return rows


def _text(row: dict, name: str) -> str:
    value = row.get(name)
    return "" if value is None else str(value).strip()


def _money(row: dict, name: str) -> float:
    try:
        return float(_text(row, name).replace(",", ""))
    except ValueError:
        return 0.0


def _iso_day(value: str) -> str:
    match = re.match(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", str(value or "").strip())
    return f"{int(match[1]):04d}-{int(match[2]):02d}-{int(match[3]):02d}" if match else ""


def _cross_month_months(detail_files, company_id: int, direction: str,
                        d1: str, d2: str, db_path=None) -> tuple[list[str], int]:
    """找负数票备注里引用的跨期原票，返回需要补导的月份（最多 6 个）。

    只看台账里已经存在、日期早于红票、且状态还不是已红冲的原票；原票若已在本期
    明细范围内，本期导入时就会更新，不必再导。
    """
    rows = [row for path in detail_files for row in _detail_rows(Path(path))]
    if not rows:
        return [], 0
    present = {_text(row, "数电发票号码") or _text(row, "发票号码") for row in rows}
    refs: list[tuple[str, str, str, str, str]] = []
    for row in rows:
        sign = _text(row, "是否正数发票")
        if sign == "是":
            continue
        if sign not in {"否", "负数", "负数发票"} and not any(
                _money(row, key) < 0 for key in ("金额", "税额", "价税合计")):
            continue
        day = _iso_day(_text(row, "开票日期"))
        if not day:
            continue
        seller = _text(row, "销方识别号").upper()
        buyer = _text(row, "购方识别号").upper()
        for code, number in original_refs(_text(row, "备注")):
            if number in present:
                continue
            refs.append((day[:7], code, number, seller, buyer))
    if not refs:
        return [], 0
    numbers = sorted({ref[2] for ref in refs})
    db = Path(db_path) if db_path else Path(config.APP_HOME) / "data" / "invoice_assistant.db"
    if not db.exists():
        log("台账数据库不存在，跳过跨月红冲自动补导")
        return [], 0
    marks = ",".join("?" * len(numbers))
    sql = (
        "SELECT invoice_date, status, seller_tax_id, buyer_tax_id, invoice_code,"
        " invoice_number, digital_invoice_number, invoice_identity"
        " FROM invoices WHERE company_id=? AND direction=?"
        " AND COALESCE(is_positive,'') NOT IN ('否','负数','负数发票')"
        " AND COALESCE(total_amount,0)>=0 AND COALESCE(amount,0)>=0"
        f" AND (invoice_identity IN ({marks}) OR digital_invoice_number IN ({marks})"
        f" OR invoice_number IN ({marks}))"
    )
    conn = None
    try:
        conn = sqlite3.connect(str(db), timeout=3)
        conn.row_factory = sqlite3.Row
        found = conn.execute(sql, [company_id, direction, *numbers, *numbers, *numbers]).fetchall()
    except sqlite3.Error as exc:
        log(f"跨月红冲查询台账失败：{exc}")
        return [], 0
    finally:
        if conn is not None:
            conn.close()
    bucket: dict[str, dict[int, sqlite3.Row]] = {}
    for row in found:
        for key in {row["digital_invoice_number"], row["invoice_number"], row["invoice_identity"]}:
            if key:
                bucket.setdefault(str(key), {})[id(row)] = row
    months: set[str] = set()
    for red_month, code, number, seller, buyer in refs:
        matches = []
        for row in bucket.get(number, {}).values():
            row_code = str(row["invoice_code"] or "")
            if len(number) != 20 and code and row_code and row_code != code:
                continue
            row_seller = str(row["seller_tax_id"] or "").upper()
            row_buyer = str(row["buyer_tax_id"] or "").upper()
            if seller and row_seller and seller != row_seller:
                continue
            if buyer and row_buyer and buyer != row_buyer:
                continue
            matches.append(row)
        if len(matches) != 1:
            continue
        row = matches[0]
        day = str(row["invoice_date"] or "")[:10]
        month = day[:7]
        if not month or month >= red_month:
            continue
        if d1 <= day <= d2:
            continue
        if str(row["status"] or "") in _RED_STATUSES:
            continue
        months.add(month)
    ordered = sorted(months)
    return ordered[:_MAX_RED_MONTHS], max(0, len(ordered) - _MAX_RED_MONTHS)


def _export_cross_month_details(page, direction: str, months: list[str],
                                progress) -> list[Path]:
    """按整月补导明细；这些文件会先于本期明细入库，让原票状态先更新。"""
    files: list[Path] = []
    for month in months:
        year, mon = int(month[:4]), int(month[5:7])
        start = f"{month}-01"
        end = f"{month}-{monthrange(year, mon)[1]:02d}"
        progress(f"补导{direction}发票 {month} 明细（跨月红冲原票）")
        queried = tasks.do_query(page, start, end, direction)
        if queried is None:
            continue
        page = queried
        try:
            files.extend(tasks._export_invoice_detail_window(page, direction, start, end, progress))
        except (tasks.PlaywrightError, RuntimeError, OSError) as exc:
            log(f"{month} 跨月明细补导失败：{exc}")
    return files


def do_sync(job: Job, session: Session, opts: dict) -> dict:
    # 任务层（tasks）没有 Job 引用，靠这个钩子把「请你手工点一下」送到进度条
    def report_progress(message):
        job.check_running()
        log(message)
        job.update(message=message)

    set_progress_hook(report_progress)
    key_suffix = f":{opts['company_id']}" if opts.get("batch") else ""
    label_prefix = f"{opts['company_name']} · " if key_suffix else ""

    def reject_company(reason):
        if key_suffix:
            raise RuntimeError(reason)
        job.update(stage="error", error=reason)
        return {}

    company_name = opts.get("company_name", "")
    tax_id = opts.get("tax_id", "")
    # 登录确认后用户可能停在 tpass、公共首页或新开的企业门户上，别假设当前页就是门户：
    # 没命中登录态就再走一次「点登录 → SSO」。否则后续每一步都会在公共首页上找菜单。
    if session.looks_logged_in():
        page = session.portal_page or session.page
    else:
        page = session.ensure_portal(seconds=20)
        if page is None:
            # 常见于用户在税局页面「还没真正登录完」就点了「我已登录，继续」。
            # 再给一次人工确认机会，而不是直接跑出 3 个 0 文件。
            retry = _manual_login_fallback(job, session, session.page, "尚未进入企业业务门户",
                                           tax_id, timeout_is_error=not key_suffix)
            if retry == "logged_in":
                page = session.portal_page
            elif retry == "stopped":
                raise KeyboardInterrupt("用户取消")
        if page is None:
            return reject_company("尚未进入企业业务门户，请登录后在税务局页面选择目标企业")
    if page is None:
        return reject_company("登录态已失效，请重新登录后再同步")
    job.update(stage="running", message=f"正在核验 {company_name} 的办税身份")
    selected = None if tasks.is_portal_home(page) else session.select_enterprise(tax_id)
    if selected is False:
        return reject_company(f"未能进入税号 {tax_id} 对应的企业门户")
    if selected is True:
        page = session.portal_page or session.page
    elif not session.looks_logged_in():
        return reject_company("登录验证已确认，请在税务局页面进入目标企业业务门户后重试")
    if not session.silent and not job.window_requested:
        session.minimize_windows()
    page.context._etax_expected_company = None
    if tax_id and not tasks.is_portal_home(page):
        home = tasks.goto_portal_home(page)
        if home is not page:
            page = session.page = session.portal_page = home
    # 税局登录后常自己开一个「企业基本信息」标签，关掉，别让它顶在最前面
    tasks._close_profile_tabs(page)

    def verify_download(target):
        was_silent = session.silent
        session.silent = False
        _bring_onscreen(target)
        saved_message = job._data["message"]
        job.update(need_input="business_verification",
                   message="已把税务局窗口调到前台，请完成人机验证；验证通过后会自动继续。")
        deadline = time.monotonic() + 300
        clear_since: float | None = None
        try:
            while time.monotonic() < deadline:
                action = job.take_input()
                if action.get("cancel"):
                    raise KeyboardInterrupt("用户取消")
                if action.get("show_window") and not target.is_closed():
                    _bring_onscreen(target)
                if action.get("confirm_verification"):
                    # 手动确认立即生效：自动检测可能被页面残留文案（如验证
                    # 成功的 toast）误判，用户说完成了就以用户为准
                    log("用户确认已完成人机验证，继续")
                    return
                if target.is_closed():
                    time.sleep(0.35)
                    continue
                # 自动检测为主：验证弹窗连续 2 秒不再出现即视为已通过，无需点击
                try:
                    if tasks.download_challenge_page(target) is None:
                        clear_since = clear_since or time.monotonic()
                        if time.monotonic() - clear_since >= 2.0:
                            log("验证弹窗已消失，自动继续")
                            return
                    else:
                        clear_since = None
                except tasks.PlaywrightError:
                    clear_since = None
                target.wait_for_timeout(350)
            raise tasks.OriginalDownloadRejected("等待人工验证超时")
        finally:
            if was_silent:
                session.minimize_windows()
            job.update(need_input=None, message=saved_message)

    page.context._etax_download_verification = verify_download

    def identity_progress(message, *, warning=False):
        job.check_running()
        job.update(stage="running", message=message)

    def wait_identity_selection(confirmed, error=""):
        """保持税局窗口和登录态，等待面板选择主体或重试读取。"""
        job.update(
            stage="identity_selection",
            need_input="identity_selection",
            identity_matches=confirmed,
            identity_error=error,
            message=(error or "已读取税局企业办税身份，请在同步面板选择要同步的公司"),
        )
        by_id = {int(entry["company_id"]): entry for entry in confirmed}
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            action = job.take_input()
            if action.get("cancel"):
                raise KeyboardInterrupt("用户取消")
            if action.get("show_window"):
                _bring_onscreen(session.page or page)
            if action.get("retry_identity"):
                job.update(stage="running", need_input=None, identity_error="",
                           message="正在重新读取税局企业办税身份")
                return None
            raw_ids = action.get("selected_company_ids")
            if not isinstance(raw_ids, list):
                time.sleep(0.35)
                continue
            if not raw_ids or any(type(value) is not int or value not in by_id for value in raw_ids):
                job.update(message="请至少选择一家已核对的企业")
                continue
            return [by_id[value] for value in dict.fromkeys(raw_ids)]
        raise RuntimeError("等待选择公司超时，请重新打开同步面板")

    candidates = opts.get("identity_candidates") or []
    identity_hints = tuple(dict.fromkeys(
        [entry.get("company_name", "") for entry in candidates] + [opts.get("account", "")]))
    current_name = next((entry["company_name"] for entry in candidates
                         if tasks.confirmed_enterprise_portal(page, entry["company_name"], entry["tax_id"])), "")

    def read_identities():
        nonlocal page
        try:
            directory, matches = tasks.enterprise_directory(page, current_name, identity_progress,
                                                            hints=identity_hints)
        except (tasks.PlaywrightError, RuntimeError, OSError) as exc:
            log(f"读取企业办税列表失败：{human_error(exc)}")
            directory, matches = None, set()
        confirmed = [entry for entry in candidates if entry["tax_id"].upper() in matches]
        pages = [candidate for candidate in page.context.pages if not candidate.is_closed()]
        directory_page = directory
        if directory is not None and directory is page:
            page = tasks.goto_portal_home(directory)
        for entry in candidates:
            if entry in confirmed:
                continue
            # 当前登录的企业可能不在「身份切换」清单里（税局会隐藏当前主体），
            # 所以除了清单匹配，还要从门户标签和账户中心页头「纳税人名称/税号」
            # 再确认一次（用户实测：登录 A 后清单只回 B）。
            for candidate_page in [page, directory_page, *pages]:
                if candidate_page is None or candidate_page.is_closed():
                    continue
                hit = tasks.confirmed_enterprise_portal(
                    candidate_page, entry["company_name"], entry["tax_id"])
                if not hit and candidate_page is directory_page:
                    # 账户中心页头就写着当前登录主体，不要求它是办税首页
                    hit = tasks.portal_company_evidence(
                        candidate_page, entry["company_name"], entry["tax_id"]) is True
                if hit:
                    confirmed.append(entry)
                    page = candidate_page if tasks.is_portal_home(candidate_page) else page
                    break
        if directory is not None and directory is not page and not directory.is_closed():
            directory.close()
        order = {entry["tax_id"]: index for index, entry in enumerate(candidates)}
        confirmed.sort(key=lambda item: order.get(item["tax_id"], 999))
        session.page = session.portal_page = page
        return directory is not None, confirmed

    if (opts.get("identity_only") or opts.get("identity_selection")) and "identity_matches" not in job._data:
        found, confirmed = read_identities()
        if found:
            job.update(identity_matches=confirmed)
        if opts.get("identity_only"):
            if not found:
                job.update(stage="error", error="未能打开税局的企业办税列表，请在税务局窗口确认已登录后重试")
            else:
                job.update(stage="done", message=f"已核对 {len(confirmed)} 家已建档公司")
            return {}

        if opts.get("identity_selection"):
            while True:
                error = ""
                if not found:
                    error = "未能打开税局的企业办税列表，请查看税局窗口后重试读取。"
                elif not confirmed:
                    error = "税局清单中没有匹配到已建档公司，请检查企业状态后重试读取。"
                selected = wait_identity_selection(confirmed if found else [], error)
                if selected is None:
                    found, confirmed = read_identities()
                    continue
                opts["companies"] = selected
                opts["identity_selection"] = False
                saved_opts = {key: value for key, value in opts.items() if key != "password"}
                tmp = job.dir / "opts.tmp"
                tmp.write_text(json.dumps(saved_opts, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, job.dir / "opts.json")
                job.update(stage="running", need_input=None, identity_error="",
                           message=f"已选择 {len(selected)} 家公司，开始依次同步")
                return {}

    # 先在当前税局会话中切换主体，保留已完成的登录验证。
    if tax_id and not tasks.confirmed_enterprise_portal(page, company_name, tax_id):
        if not tasks.is_portal_home(page):
            page = tasks.goto_portal_home(page)
        switched = None
        try:
            switched = tasks.switch_enterprise(page, company_name, tax_id, current_name=current_name,
                                               on_step=identity_progress, hints=identity_hints)
        except tasks.BusinessLoginRequired as exc:
            if tasks._is_login_page(exc.page):
                session.page = session.portal_page = exc.page
                switched = _relogin_for_company(
                    job, session, opts, company_name, tax_id, already_logged_out=True)
            else:
                def ready(target):
                    return tasks.confirmed_enterprise_portal(target, company_name, tax_id)

                outcome = _manual_login_fallback(job, session, exc.page, str(exc), tax_id, ready=ready,
                                                 timeout_is_error=False,
                                                 auto_foreground=not opts.get("batch"))
                if outcome == "stopped":
                    raise KeyboardInterrupt("用户取消")
                switched = session.portal_page if outcome == "logged_in" else None
        if switched is None or not tasks.confirmed_enterprise_portal(switched, company_name, tax_id):
            return reject_company(f"税局未能确认已切换到「{company_name}」（税号 {tax_id}）。"
                                  "原企业会话已保留，请核对税局窗口并重试该公司。")
        page = switched
        tasks.reset_enterprise_tabs(page)
        tasks.close_business_tabs(page)
        session.page = session.portal_page = page
        session.save_state()
        job.update(stage="running", message=f"已切换到 {company_name}，并核验办税身份")
    elif key_suffix and tax_id:
        tasks.reset_enterprise_tabs(page)
    else:
        tasks.scope_portal_tabs(page, company_name, tax_id)
    session.page = session.portal_page = page
    if tax_id:
        page.context._etax_expected_company = (company_name, tax_id)
    d1 = opts.get("from") or (datetime.now() - timedelta(days=config.MAX_RANGE_DAYS - 1)).strftime("%Y-%m-%d")
    d2 = opts.get("to") or datetime.now().strftime("%Y-%m-%d")
    detail_d1, detail_d2 = tasks.set_range_override(d1, d2)
    items = opts.get("items") or config.DEFAULT_SYNC_ITEMS
    if not opts.get("batch"):
        job.update(planned_items=_plan_items(items))
    original_keys = config.original_directions(items)
    result: dict[str, list[str]] = {}

    login_recovery = {"used": 0, "at": 0.0}

    def recover_login(exc) -> bool:
        """税局把会话踢掉时，整家公司只麻烦用户一次。

        2.6.2：以前「明细」「原件」各自撞一次墙、各弹一次人工确认，用户得在
        窗口前反复点。现在同一次会话里最多恢复两次，且 90 秒内不重复弹：
        登录 + 进入目标企业一次做完，成功就原地重跑当前步骤。
        2.7.0：触发恢复的是登录页时，不能拿恢复前就显示公司名的旧门户页
        当「登录已恢复」——四川 2.6.8 日志里请求人工登录 2 秒后就判恢复，
        实际用户没重新登录，重试仍被税局踢回登录页。
        """
        now = time.monotonic()
        if login_recovery["used"] >= 2 or now - login_recovery["at"] < 90:
            if login_recovery["used"]:
                log("刚刚已经请用户登录过一次，本次不重复弹窗，按失败处理")
            return False
        login_recovery["used"] += 1
        login_recovery["at"] = now
        target = getattr(exc, "page", None) or session.page or page
        before_holders = {holder for holder in (session.page, session.portal_page) if holder is not None}
        try:
            target_login = bool(target is not None and not target.is_closed() and tasks._is_login_page(target))
        except Exception:
            target_login = False

        def ready(candidate):
            if not tax_id:
                return True
            if not tasks.confirmed_enterprise_portal(candidate, company_name, tax_id):
                return False
            if not target_login:
                return True
            try:
                if candidate is target and not tasks._is_login_page(candidate):
                    return True
            except Exception:
                pass
            return candidate is not target and candidate not in before_holders

        log("税局登录态失效，正在请求一次人工登录（登录并进入企业后自动继续）")
        outcome = _manual_login_fallback(
            job, session, target,
            f"{company_name} 的登录态已失效，请登录并进入该企业（只需一次，之后自动继续）",
            tax_id, ready=ready, timeout_is_error=False, auto_foreground=True)
        if outcome == "stopped":
            raise KeyboardInterrupt("用户取消")
        if outcome != "logged_in":
            log("人工登录未完成，本步骤按失败处理；后续步骤会复用当前会话")
            return False
        for holder in (session.page, session.portal_page):
            if holder is None or holder.is_closed():
                continue
            try:
                holder.context._etax_invoice_entry_error = None
                holder.context._etax_home_refresh_count = 0
                holder.context._etax_switched_retry_done = False
            except Exception:
                pass
        log("登录已恢复，正在重试本步骤")
        return True

    def _step(key: str, label: str, fn, *, work_page: bool = True):
        nonlocal page
        job.check_running()
        label = label_prefix + label
        item_key = key + key_suffix
        job.item(item_key, label, "running", "")
        job.update(stage="running", message=label)
        started = time.time()
        warning_count = 0
        last_progress = ""
        last_warning = ""

        def progress(message: str, *, warning: bool = False) -> None:
            nonlocal last_progress, last_warning, warning_count
            last_progress = message
            job.check_running()
            if warning:
                warning_count += 1
                last_warning = message
            job.item(item_key, label, "running", message)
            job.update(message=f"{label}：{message}")

        def run_step():
            nonlocal page
            progress("正在查找已登录的办税页面")
            log(f"[{key}] 正在查找已登录的办税页面")
            if work_page and key != "filing":
                page = _work_page(session, page, invoice_task=True)
                progress("正在检查办税页面的登录状态")
                if not (session.looks_logged_in(page) or tasks.is_invoice_dashboard(page)
                        or tasks.is_full_invoice_query(page)):
                    raise RuntimeError("企业业务页已退出，请重新完成登录或选择企业")
                session.page = page
            return fn(page, progress)

        try:
            try:
                out = run_step()
            except tasks.BusinessLoginRequired as exc:
                if not recover_login(exc):
                    raise
                out = run_step()
            files = [str(p) for p in (out or [])]
            result[item_key] = files
            job.checkpoint(item_key, files or (job._data["result"] or {}).get(item_key, []))
            cost = max(0, int(time.time() - started))
            note = last_progress if key.startswith("originals_") else f"{len(files)} 个文件"
            if last_warning and (last_warning != last_progress or not key.startswith("originals_")):
                note += f" · {last_warning}"
            elif warning_count and "仍缺" not in note:
                note += " · 部分操作有提示"
            status = "warning" if warning_count or not files else "done"
            job.item(item_key, label, status, f"{note} · {cost} 秒")
        except tasks.UsageNotApplicable as exc:
            result[item_key] = []
            cost = max(0, int(time.time() - started))
            job.item(item_key, label, "warning", f"{exc} · {cost} 秒")
        except tasks.UsageNoData as exc:
            result[item_key] = []
            cost = max(0, int(time.time() - started))
            job.item(item_key, label, "done", f"{exc} · {cost} 秒")
        except tasks.InvoiceNoData as exc:
            # 当期确实没有开票/取得发票，不是失败；直接以中文说明并快速结束该步
            result[item_key] = []
            cost = max(0, int(time.time() - started))
            job.item(item_key, label, "done", f"{exc} · {cost} 秒")
        except tasks.FinancialReportNoData as exc:
            result[item_key] = []
            cost = max(0, int(time.time() - started))
            job.item(item_key, label, "done", f"{exc} · {cost} 秒")
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            cost = max(0, int(time.time() - started))
            log(f"[{key}] 失败：{type(exc).__name__}: {exc}")
            reason = str(exc).splitlines()[0][:85] if str(exc) else type(exc).__name__
            if reason.startswith(("Locator.", "Page.", "Frame.")):
                reason = "税局页面操作未完成，详见采集日志"
            job.item(item_key, label, "failed", f"{reason}（{cost} 秒）")
            result[item_key] = []
            if "税务数字账户" in str(exc) or "功能地址检查失败" in str(exc):
                # 这两条提示九成是「当前登录的企业不对」或「该企业没开数电票试点」，
                # 光看报错用户不知道该改什么，这里直接点名要核对的企业。
                job.update(message=f"{label}：税局拒绝进入发票业务，请点「打开税务局窗口」核对"
                                   f"右上角企业是否为「{opts.get('company_name', '')}」"
                                   f"（税号 {opts.get('tax_id', '')}）；不是就先切换企业或重新登录")

    original_jobs = {}

    def make_progress(key: str, label: str, warnings: list[str] | None = None):
        def progress(message: str, *, warning: bool = False) -> None:
            job.check_running()
            if warning:
                log(message)
                if warnings is not None:
                    warnings.append(message.splitlines()[0][:140])
            job.item(key + key_suffix, label_prefix + label, "running", message)
            job.update(message=f"{label_prefix}{label}：{message}")
        return progress

    def checkpoint_original(key, path):
        if path.suffix.lower() in {".zip", ".pdf", ".ofd", ".xml"}:
            job.checkpoint(key + key_suffix, [str(path)], append=True)

    pairs = (("out", "开具"), ("in", "取得"))

    def _export_detail_with_red(p, direction: str, progress):
        """导完本期明细后，自动补导跨月红冲原票所在的月份。"""
        files = tasks.export_invoice_detail(p, direction, progress)
        company_id = opts.get("company_id")
        if not company_id:
            return files
        try:
            months, more = _cross_month_months(files, int(company_id), direction,
                                               detail_d1, detail_d2)
        except Exception as exc:
            log(f"跨期红冲检查失败：{type(exc).__name__}: {exc}")
            return files
        if not months:
            return files
        if more:
            progress(f"另有 {more} 个跨月原票月份未补导（单次最多 6 个月）")
        progress(f"发现跨月红冲原票，自动补导 {'、'.join(months)} 的{direction}明细")
        try:
            extra = _export_cross_month_details(p, direction, months, progress)
        except (tasks.PlaywrightError, RuntimeError, OSError) as exc:
            progress(f"补导跨月原票明细失败：{human_error(exc)}", warning=True)
            return files
        if extra:
            progress(f"已补导 {len(extra)} 个跨月明细文件，将先于本期明细入库")
        return extra + files

    # 明细先导：票种保持默认「全部」（不选就是全选）。原件必须筛「数电发票」，
    # 一旦筛过再导明细就会漏掉纸质票，所以两个方向的明细都要在筛选之前导完。
    for suffix, direction in pairs:
        if f"invoice_{suffix}" in items:
            _step(f"invoice_{suffix}", f"发票明细·{direction}",
                  lambda p, progress, d=direction: _export_detail_with_red(p, d, progress))

    # 原件随后：在同一个全量查询页只筛一次票种，再按方向查询、设 100 条/页、
    # 逐页提交，省掉一次「清空票种 → 再筛」的往返。
    for suffix, direction in pairs:
        original_key = f"originals_{suffix}"
        if original_key not in original_keys:
            continue
        label = f"电子发票原件·{direction}"
        prepared: dict[tuple[str, str], tasks.OriginalSubmission] = {}
        warnings: list[str] = []
        progress = make_progress(original_key, label, warnings)
        windows = list(tasks._date_windows(detail_d1, detail_d2))
        for idx, (start, end) in enumerate(windows):
            progress(f"正在查询{direction}发票（{start} 至 {end}）{tasks.span_note(windows, idx)}")
            try:
                page = _work_page(session, page, invoice_task=True)
                queried = tasks.do_query(page, start, end, direction, digital_types=True)
                if queried is None:
                    raise RuntimeError("未进入全量发票查询结果页")
                page = session.page = queried
                queried._etax_original_checkpoint = lambda path, key=original_key: checkpoint_original(key, path)
                try:
                    submission = tasks.submit_invoice_originals(
                        queried, "ALL", direction, None, progress, filter_types=False)
                finally:
                    queried._etax_original_checkpoint = None
                prepared[start, end] = submission
                for path in submission.files:
                    checkpoint_original(original_key, path)
            except tasks.BusinessLoginRequired:
                # 登录态问题不能吞成「0 张」的提示：交给 _step 一次性
                # 登录+选企业后重跑，否则原件步骤会静默变成空结果。
                raise
            except (tasks.PlaywrightError, RuntimeError, OSError) as exc:
                progress(f"{start} 至 {end} 原件提交失败：{tasks.friendly_browser_error(str(exc))}", warning=True)
        if prepared:
            job.item(original_key + key_suffix, label_prefix + label, "running", "已完成提交步骤，正在准备取件")
        original_jobs[original_key] = (direction, prepared, warnings, result.get(f"invoice_{suffix}{key_suffix}"))
    def resume_filing(exc, *, label: str = "纳税申报表", accept_query=None):
        was_silent = session.silent
        # 被判成「需要重新登录」的那个页面其实就是申报页 → 是判定错了
        # （四川 2.6.1：申报信息查询页已经打开，页头残留的「登录」链接让它
        # 被判成登录页，用户被白要求登录一次）。直接把它交回去继续。
        try:
            if exc.page is not None and not exc.page.is_closed() and (
                    tasks.is_filing_query_page(exc.page) or tasks.is_filing_download_page(exc.page)
                    or (accept_query is not None and accept_query(exc.page))):
                log(f"「{label}」页面仍在会话中，无需重新登录")
                return exc.page
        except tasks.PlaywrightError:
            pass

        def ready(target):
            # 申报子页不显示企业名称，只能按结构认；企业身份由这里登录后
            # 的 confirmed_enterprise_portal 再核一次。门户首页才要求企业匹配。
            if tasks.is_portal_home(target):
                return tasks.portal_company_evidence(target, company_name, tax_id) is not False
            return (tasks.is_filing_download_page(target)
                    or tasks.is_filing_query_page(target)
                    or (accept_query is not None and accept_query(target)))

        try:
            outcome = _manual_login_fallback(job, session, exc.page, str(exc),
                                             opts.get("tax_id", ""), ready=ready, timeout_is_error=False)
        finally:
            if was_silent:
                session.minimize_windows()
        if outcome == "stopped":
            raise KeyboardInterrupt("用户取消")
        if outcome != "logged_in":
            raise RuntimeError(f"{label}业务登录确认超时，其他已登录项目可继续")
        if tax_id:
            home = tasks.goto_portal_home(session.page)
            if not tasks.confirmed_enterprise_portal(home, company_name, tax_id):
                raise RuntimeError(f"重新登录后无法核验「{company_name}」身份，已停止{label}取件")
        job.update(stage="running", message=f"{label}：登录已确认，继续取件")
        return session.page

    if original_jobs:
        submissions = [submission for _, prepared, _, _ in original_jobs.values()
                       for submission in prepared.values()]
        retrieval_warning = ""
        unassigned_key = "originals_unassigned"
        unassigned = []

        def report_retrieval(message: str, *, warning: bool = False) -> None:
            nonlocal retrieval_warning
            job.check_running()
            if warning:
                retrieval_warning = message
            job.update(stage="running", message=f"{label_prefix}电子发票原件：{message}")

        job.stall_timeout = ORIGINAL_RETRIEVAL_STALL_SECONDS
        try:
            tasks.retrieve_invoice_submissions(
                page, submissions, report_retrieval,
                on_file=lambda path: checkpoint_original(unassigned_key, path), unassigned=unassigned)
        except (tasks.PlaywrightError, RuntimeError, OSError) as exc:
            report_retrieval(f"批量取件未完成：{human_error(exc)}", warning=True)
        finally:
            paired = set()
            for key, (_, prepared, _, _) in original_jobs.items():
                for submission in prepared.values():
                    for path in submission.files:
                        checkpoint_original(key, path)
                        paired.add(str(path))
            pending_key = unassigned_key + key_suffix
            pending = (job._data["result"] or {}).get(pending_key, [])
            if pending or unassigned:
                job.checkpoint(pending_key, [path for path in dict.fromkeys(pending + list(map(str, unassigned)))
                                             if path not in paired])
            job.stall_timeout = DEFAULT_STALL_SECONDS

        for key, (direction, prepared, warnings, detail_files) in original_jobs.items():
            if not prepared and not warnings:
                job.item(key + key_suffix, label_prefix + f"电子发票原件·{direction}", "done",
                         f"该期间没有{direction}发票，无需下载原件")
                result[key + key_suffix] = []
                continue

            def archive_originals(p, progress, direction=direction, prepared=prepared,
                                  warnings=warnings, detail_files=detail_files):
                for message in warnings:
                    progress(message, warning=True)
                if retrieval_warning and any(
                    task.missing_batches for task in prepared.values()
                ):
                    progress(retrieval_warning, warning=True)
                return tasks.export_invoice_files(
                    p, "ALL", direction, detail_d1, detail_d2, on_step=progress,
                    detail_files=[Path(file) for file in detail_files] if detail_files is not None else None,
                    reconcile_in_ledger=bool(opts.get("company_id")), prepared=prepared, collect_only=True)

            _step(key, f"电子发票原件·{direction}", archive_originals, work_page=False)
    if "usage" in items:
        # 认证/用途确认按用户选择期间逐月导出历史确认信息（税局限一年内）。
        # 旧逻辑只导「上一个开放勾选期」，用户选一年时其他月份就永远没有数据。
        usage_end_day = min(date.fromisoformat(d2),
                            date.today().replace(day=1) - timedelta(days=1))
        usage_start_day = date.fromisoformat(d1)
        if (usage_end_day.year - usage_start_day.year) * 12 + usage_end_day.month - usage_start_day.month > 11:
            months = usage_end_day.year * 12 + usage_end_day.month - 12
            usage_start_day = date(months // 12, months % 12 + 1, 1)
        if usage_start_day > usage_end_day:
            usage_start_day = usage_end_day
        usage_start, usage_end = usage_start_day.isoformat(), usage_end_day.isoformat()
        _step("usage", "认证发票（用途确认）",
              lambda p, progress: tasks.export_usage_confirm(
                  p, on_step=progress, start=usage_start, end=usage_end))
    if "filing" in items:
        _step("filing", "纳税申报表",
              lambda p, progress: tasks.export_tax_return_files(
                  p, d1=d1, d2=d2, on_step=progress, on_login=resume_filing))
    if "finreport" in items:
        def resume_finreport(exc):
            return resume_filing(exc, label="财务报表", accept_query=tasks.is_fin_report_query_page)

        _step("finreport", "财务报表",
              lambda p, progress: tasks.export_financial_reports(
                  p, d1=d1, d2=d2, on_step=progress, on_login=resume_finreport),
              work_page=False)
    return result


def sync_companies(job: Job, session: Session, opts: dict) -> None:
    companies = opts.get("companies") or []
    if not companies:
        do_sync(job, session, opts)
        companies = opts.get("companies") or []
    # 当前已经登录的公司先同步：用户本来就是用 A 公司进来的，没必要先切到 B
    # 再拉数据。切换一次要重新验证身份/短信，纯属多花时间。
    current = None
    context_pages = []
    try:
        if session.context:
            context_pages = list(session.context.pages)
    except Exception:
        context_pages = []
    candidates = [page for page in (session.portal_page, session.page, *context_pages)
                  if page is not None]
    for company in companies:
        for candidate in candidates:
            try:
                if not candidate.is_closed() and tasks.confirmed_enterprise_portal(
                        candidate, company["company_name"], company["tax_id"]):
                    current = company
                    break
            except Exception:
                continue
        if current is not None:
            break
    if current is not None:
        companies = [current] + [company for company in companies if company is not current]
    if companies:
        job.update(planned_items=_plan_items(
            opts.get("items") or config.DEFAULT_SYNC_ITEMS, companies))

    for company_index, company in enumerate(companies):
        job.check_running()
        company_opts = {**opts, **company, "batch": True}
        name = company["company_name"]
        job.update(stage="running", message=f"正在准备同步 {name}")
        try:
            if not session.looks_logged_in() and not session.ensure_portal(seconds=8, login_ready=_login_form_ready):
                if company_opts.get("password"):
                    logged_in = do_login(job, session, company_opts)
                else:
                    outcome = _manual_login_fallback(job, session, session.page, f"登录已过期，请登录后同步 {name}",
                                                     company["tax_id"], timeout_is_error=False,
                                                     auto_foreground=not opts.get("batch"))
                    if outcome == "stopped":
                        raise KeyboardInterrupt("用户取消")
                    logged_in = outcome == "logged_in"
                if not logged_in:
                    raise RuntimeError("税局登录未完成")
            do_sync(job, session, company_opts)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            # 单家公司失败不能拖垮整批；把登录/验证的等待态也清掉，
            # 否则下一家公司还在跑，界面却挂着上一家的「等待验证」条。
            reason = human_error(exc)
            job.update(need_input=None, checking_login=False)
            for item in job._data["items"]:
                if item["key"].endswith(f":{company['company_id']}") and item["status"] == "running":
                    job.item(item["key"], item["label"], "failed", reason)
            job.item(f"identity:{company['company_id']}", f"{name} · 企业同步", "failed", reason)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _start_heartbeat(job: Job, interval: int = 20) -> None:
    """写进程心跳，并在浏览器长期没有实际进展时结束本轮同步。"""
    path = job.dir / "heartbeat"

    def loop() -> None:
        while True:
            try:
                path.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
            except OSError:
                pass
            job.stop_stalled_sync(timeout=job.stall_timeout)
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True).start()


def selftest(job: Job) -> int:
    """无副作用自检：只启动一次浏览器打开空白页，验证打包内的 Playwright 可用。"""
    from playwright.sync_api import sync_playwright
    found = config.find_browser()
    if not found:
        job.update(stage="error", error="未找到 Edge/Chrome")
        return 1
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(executable_path=found[0], headless=True,
                                             chromium_sandbox=True,
                                             args=["--no-first-run", "--no-default-browser-check"])
            except Exception:
                browser = pw.chromium.launch(executable_path=found[0], headless=True,
                                             args=["--no-first-run", "--no-default-browser-check"])
            page = browser.new_page()
            page.goto("about:blank")
            ua = page.evaluate("() => navigator.userAgent")[:80]
            browser.close()
        job.update(stage="done", message="自检通过", result={"ok": True, "browser": found[1], "ua": ua})
        return 0
    except Exception as exc:
        job.update(stage="error", error=human_error(exc))
        return 1


def _available_memory_gb() -> float:
    """系统当前可用物理内存（GB）。读不到时返回一个大数，不阻塞流程。"""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullAvailPhys / 1024 ** 3
    except Exception:
        pass
    return 99.0


def _finish_cancelled(job: Job) -> int:
    """用户取消：已经 checkpoint 到 result 的文件必须还能入库。

    入库端只接受 done；如果这里无条件落 cancelled，用户点一次取消就会把
    已经下载好的原件/明细全部留在磁盘上进不了台账。
    """
    if any((job._data["result"] or {}).values()):
        job.update(stage="done", need_input=None,
                   message="已取消同步，已下载的文件会继续入库")
    else:
        job.update(stage="cancelled", need_input=None, message="已取消")
    return 2


def _exit_for_system_close(job: Job, reason: str) -> None:
    """系统要关闭/更新应用时，把当前任务落到终态并结束整棵进程树。

    在后台线程里执行（窗口过程不能阻塞）：先写 state.json，再 taskkill /T，
    连同 Playwright 驱动（位于包目录内，会占用 MSIX 包文件）和自动化浏览器一起结束。
    """
    has_files = any((job._data.get("result") or {}).values())
    if has_files:
        job.update(stage="done", need_input=None,
                   message="应用更新或系统关闭，已下载的文件会继续入库")
    else:
        job.update(stage="cancelled", need_input=None,
                   message="应用更新或系统关闭，同步已中断，请重新开始")
    try:
        subprocess.Popen(
            ["taskkill", "/PID", str(os.getpid()), "/T", "/F"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    except Exception:
        pass
    time.sleep(1.0)
    os._exit(0)


def _start_lifecycle_watcher(job: Job) -> None:
    """应用更新（MSIX quiesce）/注销/关机时，采集子进程也要在宽限期内退出。

    子进程是 windowed 的同一 exe，原本没有任何顶层窗口，收不到系统关闭通知，
    会被强制结束并记为 Application Hang（Quiesce）。挂一个隐藏窗口监听即可。
    """
    try:
        from ..win_lifecycle import LifecycleWindow
    except Exception:
        try:
            # 开发态 `python -m etax.runner` 以顶层包 etax 运行（cwd=backend），
            # 相对导入会越界；把项目根目录放进 sys.path 再按 backend.win_lifecycle 导入。
            _root = str(Path(__file__).resolve().parent.parent.parent)
            if _root not in sys.path:
                sys.path.insert(0, _root)
            from backend.win_lifecycle import LifecycleWindow  # type: ignore[no-redef]
        except Exception:
            return

    def on_close(reason: str) -> None:
        threading.Thread(target=_exit_for_system_close, args=(job, reason),
                         daemon=True, name="etax-quiesce-exit").start()

    try:
        LifecycleWindow(on_close, name="etax-lifecycle-window").start()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    # 子进程的 stdout 是文件，Python 默认块缓冲，崩溃时日志会整段丢失
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True, encoding="utf-8")
        except Exception:
            pass
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--opts", default="")
    args = parser.parse_args(argv)

    set_auto_mode(True)
    config.ensure_dirs()
    job_dir = Path(args.job)
    job = Job(job_dir)
    _start_heartbeat(job)
    _start_lifecycle_watcher(job)
    opts = {}
    if args.opts:
        try:
            opts = json.loads(Path(args.opts).read_text(encoding="utf-8"))
        except Exception:
            opts = {}
    if not opts:
        try:
            opts = json.loads((job_dir / "opts.json").read_text(encoding="utf-8"))
        except Exception:
            opts = {}

    kind = opts.get("kind") or "sync"
    if opts.get("identity_only"):
        job.update(identity_only=True)
    if kind == "selftest":
        return selftest(job)
    # 省级入口由主进程按税号解析后传入，供「回门户首页」等步骤复用
    if opts.get("home"):
        config.ETAX_HOME = opts["home"]
    # 密码不落盘：优先子进程环境变量，其次 DPAPI 已保存的凭据
    if not opts.get("password"):
        opts["password"] = os.environ.get("ETAX_PASSWORD") or ""
    if not opts.get("account"):
        opts["account"] = os.environ.get("ETAX_ACCOUNT") or ""
    if not opts.get("password"):
        try:
            from .secrets import load as _load_secret
            saved = _load_secret()
            opts["password"] = saved.get("password", "")
            opts["account"] = opts.get("account") or saved.get("account", "")
        except Exception:
            pass
    os.environ.pop("ETAX_PASSWORD", None)
    session = Session()
    try:
        job.update(stage="browser", message="正在启动浏览器…")
        avail = _available_memory_gb()
        if avail < 2.0:
            # 实测系统可用内存 < 2GB 时税局重页面会把 Chrome 压崩（Target closed）
            log(f"系统可用内存仅 {avail:.1f}GB，浏览器可能中途崩溃，建议先关闭其他应用")
            job.update(stage="browser",
                       message=f"正在启动浏览器…（系统可用内存仅 {avail:.1f}GB，不足时浏览器可能崩溃，建议先关闭其他应用）")
        # 同步任务用离屏窗口，避免打断用户手上的事；需要人工验证时由
        # do_login / _manual_login_fallback 把窗口搬到前台。
        session.start(home_url=opts.get("home") or config.ETAX_HOME,
                      offscreen=True, browser=opts.get("browser", ""),
                      browser_path=opts.get("browser_path", ""))
        # 任何阶段都允许用户点「查看税局窗口」把浏览器叫到前台
        _start_window_watcher(job, session)

        # 登录态失效时先走一次登录，登录完成后同一个任务继续采集，
        # 所以界面上只需要「开始同步」一个入口。
        if not opts.get("companies") and not session.looks_logged_in() and not session.ensure_portal(
                seconds=10, login_ready=_login_form_ready):
            if opts.get("password"):
                if not do_login(job, session, opts):
                    return 1
            elif _manual_login_fallback(job, session, session.page, "请重新登录电子税务局",
                                        opts.get("tax_id", "")) != "logged_in":
                return 1

        sync_companies(job, session, opts)
        job.check_running()
        res = job._data["result"] or {}
        if job._data.get("stage") == "error":
            return 1
        if opts.get("identity_only"):
            return 0
        total = sum(len(v or []) for v in res.values())
        items = job._data.get("items", [])
        if not total and items and all(item.get("status") == "failed" for item in items):
            job.update(stage="error", error="所选项目均未能完成，请查看各项失败原因", result=res)
            return 1
        job.update(stage="done",
                   message=("同步完成" if total or (items and all(
                       item.get("status") == "done" for item in items
                   )) else "同步结束：没有取到任何文件，请查看每一步的提示"),
                   result=res)
        return 0
    except SyncStalled:
        job.finish_stalled()
        return 1
    except KeyboardInterrupt:
        return _finish_cancelled(job)
    except Exception as exc:
        log(traceback.format_exc())
        if any((job._data["result"] or {}).values()):
            job.update(stage="done", message=f"同步中断，已取得的文件可继续入库（{human_error(exc)}）")
        else:
            job.update(stage="error", need_input=None, error=human_error(exc))
        return 1
    finally:
        try:
            session.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
