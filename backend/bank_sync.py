"""本机网银下载会话。独立浏览器上下文由用户登录，下载先进入待导入列表。

v1.6.1：本模块改为在独立子进程内运行（见 `bank_sync_runner.py`）。
`work_dir` / `on_state` 两个钩子是给子进程用的：
- `work_dir`：下载落盘目录改由外部指定，子进程退出后文件仍可导入
  （原来是 TemporaryDirectory，会话一结束文件就没了）
- `on_state`：每次状态变化回调，子进程据此把 state.json 落到磁盘
"""
from __future__ import annotations

import re
import json
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import Callable
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

from . import bank_flows, bank_parsers, config, receipt_parsers
from .bank_flows import browser as bank_browser
from .bank_flows import rpa_migrate
from .bank_sync_boc import BocSync
from .bank_sync_recording import (
    EXPORT_NAME, LOGIN_FIELDS, MAX_STEPS, QUERY_NAME, WATCH_ACTIONS,
    apply_step, date_text, query_dates, recorded_step, replay_locator,
)

PORTALS = {
    "bocd": "https://eweb.ibank.bocd.com.cn/ares-web-cebank/page/index/index.html",
    "boc": "https://netc1.igtb.bankofchina.com/#/login-page?redirect=%2Findex",
    # v1.7.3：工商银行（企业网银普及版）内置流程，移植自网银流水RPA 的 banks/icbc.py
    "icbc": "https://corporbank-simp.icbc.com.cn/frame/web/index.html",
    # 其余银行（北京银行、红塔等）统一归到「其他银行」，
    # 仍走「人工登录 + 示范 → 重放」的通用通道，不再假装支持。
}
# v1.6.2：工商银行「下载明细」还能导出 CSV / 文本(.dlt)，一并当流水接收
STATEMENTS = {".xls", ".xlsx", ".xlsm", ".csv", ".txt", ".dlt"}
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_FILES = 100
# 自动示范：收到下载后安静这么久就自动收尾（v1.6.4）
IDLE_SAVE_SECONDS = 180
BOC_USBKEY_NOTICE = "检测到您未安装浏览器扩展，无法使用 USBKey 确认或签名"
LOGIN_CHALLENGE = ('input:visible:is([placeholder*="验证码"],[aria-label*="验证码"],'
                   '[name*=captcha i],[id*=captcha i],[autocomplete=one-time-code]),'
                   'img:visible:is([alt*="验证码"],[src*=captcha i])')
LOGGER = logging.getLogger(__name__)
EXPORT_TEXT = re.compile(r"(?:批量|全部)?(?:下载|导出)(?:全部|选中|Excel|PDF|流水|交易|明细|回单|对账单|结果|文件|列表|数据|为|\s)*", re.I)
LOCK = Lock()


def step_desc(step: dict) -> str:
    """把一条录制/重放步骤说成人话，写进运行日志方便排查卡在哪一步（v1.7.7）。"""
    if not isinstance(step, dict):
        return ""
    action = step.get("action")
    if action == "click":
        return f'点击「{step.get("label", "")}」({step.get("role", "")})'
    if action == "select":
        return f'下拉选择「{step.get("label", "")}」'
    if action == "date":
        which = "结束" if step.get("end") else "开始"
        return f'{which}日期[{step.get("field", "")}={step.get("selector", "")}]'
    return str(action or "")


# v1.7.6：内置流程的阶段（抽屉里的进度条与步骤列表按这个顺序展示）。
# 前三个由子进程里的网银流程推进；「自动入账」「关闭网银浏览器」由主进程在任务结束后推进。
FLOW_PHASES = (
    ("login", "登录网银"),
    ("statements", "获取流水"),
    ("receipts", "获取回单"),
    ("import", "自动入账"),
    ("close", "关闭网银浏览器"),
)


def portal_url(bank: str, supplied: str) -> str:
    url = PORTALS.get(bank, supplied.strip())
    parsed = urlsplit(url)
    if bank not in {*PORTALS, "other"} or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("请选择银行或填写完整的 HTTPS 网银地址")
    return url


def page_key(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}#{parsed.fragment.partition('?')[0]}"


def same_page(left: str, right: str) -> bool:
    def parts(url: str):
        parsed = urlsplit(url)
        fragment = parsed.fragment.split("?", 1)[0].strip("/")
        return portal_origin(url), parsed.path.rstrip("/"), fragment
    return parts(left) == parts(right)


def portal_origin(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def incremental_sync_dates(last_txn_date: str, today: date, fallback_days: int = 7,
                           overlap_days: int = 1) -> tuple[date, date]:
    """参考 RPA incremental_range：从最后一次流水日期往前重叠 overlap_days 天到今天。"""
    cursor = (last_txn_date or "").strip()[:10]
    try:
        cursor_date = date.fromisoformat(cursor) if cursor else None
    except ValueError:
        cursor_date = None
    if cursor_date is not None:
        start = cursor_date - timedelta(days=max(0, overlap_days))
    else:
        start = today - timedelta(days=max(1, fallback_days) - 1)
    if start > today:
        start = today
    return (min(start, today), today)


def credential_target(url: str, account_key) -> str:
    """凭据目标名：CEO 与资金助手分开存（不共用同一套账户编号）。"""
    if url not in PORTALS.values():
        raise ValueError("仅内置网银可保存凭据")
    return f"LittleBeaver/CeoAssistant/{portal_origin(url)}/{account_key}"


def write_credentials(url: str, account_id: int, client_no: str, username: str, password: str) -> None:
    import win32cred

    target = credential_target(url, account_id)
    code = next((key for key, value in PORTALS.items() if value == url), "")
    # v1.7.3：工行密码框是 CFCA 安全控件，只保存卡号/用户名；其余两家仍要求密码
    if not username or len(username) > 128 or len(client_no) > 128 or len(password) > 256:
        raise ValueError("请输入卡号或用户名" if code == "icbc" else "请输入用户名和密码")
    if code != "icbc" and not password:
        raise ValueError("请输入用户名和密码")
    if url == PORTALS["bocd"] and not client_no:
        raise ValueError("请输入成都银行客户号")
    blob = json.dumps([client_no, password], ensure_ascii=False)
    win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": target, "UserName": username,
                        "CredentialBlob": blob, "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)


def read_credentials(url: str, account_id: int) -> tuple[str, str, str] | None:
    if url not in PORTALS.values():
        return None
    import win32cred
    import pywintypes

    try:
        credential = win32cred.CredRead(credential_target(url, account_id), win32cred.CRED_TYPE_GENERIC, 0)
    except (pywintypes.error, OSError) as exc:
        if getattr(exc, "winerror", None) == 1168:
            return None
        raise
    blob = credential["CredentialBlob"]
    client_no, password = json.loads(blob.decode("utf-16-le") if isinstance(blob, bytes) else blob)
    username = credential["UserName"]
    if not all(isinstance(value, str) for value in (client_no, username, password)) or not username:
        raise ValueError("invalid bank credentials")
    if url != PORTALS["icbc"] and not password:
        raise ValueError("invalid bank credentials")
    return client_no, username, password


def forget_credentials(url: str, account_id: int) -> None:
    import win32cred
    import pywintypes

    try:
        win32cred.CredDelete(credential_target(url, account_id), win32cred.CRED_TYPE_GENERIC, 0)
    except (OSError, pywintypes.error) as exc:
        if getattr(exc, "winerror", None) != 1168:
            raise


def credentials_for_flow(url: str, account_id: int, bank: str, log=None) -> dict:
    """给内置流程准备登录字段。

    本机凭据管理器里没有时，顺手从「网银流水RPA」搬一次（DPAPI 同用户可解）。
    只搬一次：搬完就写进小河狸自己的凭据，之后两边各存各的，不再互相依赖。
    """
    try:
        stored = read_credentials(url, account_id)
    except Exception as exc:      # 凭据管理器不可用不该挡住同步：大不了手工登录
        LOGGER.info("read credentials failed: %s", type(exc).__name__)
        stored = None
    if stored is None:
        migrated = rpa_migrate.load(bank)
        need_password = bank != "icbc"
        if migrated.get("username") and (migrated.get("password") or not need_password):
            try:
                write_credentials(url, account_id, migrated.get("client_no", ""),
                                  migrated["username"], migrated.get("password", ""))
                stored = (migrated.get("client_no", ""), migrated["username"], migrated.get("password", ""))
                if log:
                    log(f"已从「网银流水助手」导入{bank_flows.label(bank)}的登录信息（只搬这一次）")
            except Exception as exc:
                LOGGER.info("migrate credentials failed: %s", type(exc).__name__)
                stored = None
    if stored is None:
        return {}
    client_no, username, password = stored
    if bank == "bocd":
        return {"core_no": client_no or "", "user_login_no": username, "password": password}
    if bank == "icbc":
        return {"username": username}
    return {"username": username, "password": password}


def download_members(path: Path, name: str):
    if Path(name).suffix.lower() != ".zip":
        yield name, path
        return
    with ZipFile(path) as archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        if len(members) > MAX_FILES or sum(member.file_size for member in members) > MAX_FILE_BYTES:
            raise ValueError("ZIP 超过单次下载限制，请在网银分批导出")
        for member in members:
            member_name = Path(member.filename.replace("\\", "/")).name
            if Path(member_name).suffix.lower() not in STATEMENTS | receipt_parsers.RECEIPT_FILE_TYPES:
                continue
            target = path.parent / f"{uuid4().hex}{Path(member_name).suffix.lower()}"
            with archive.open(member) as src, target.open("wb") as dst:
                while block := src.read(1024 * 1024):
                    dst.write(block)
            yield member_name, target


@dataclass
class BankSession:
    url: str
    company_id: int
    account_id: str | int
    account_no: str
    rule: dict = field(default_factory=dict)
    days: int = 7
    manual: bool = False
    period: tuple[date, date] | None = None
    sync_dates: tuple[date, date] | None = None
    bank: str = ""
    # v1.8.3：其他银行浏览器选择（""自动 / edge / chrome / custom）与自定义 exe 路径
    browser: str = ""
    browser_path: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "starting"
    message: str = "正在打开网银窗口"
    portal_retry: bool = False
    login_status: str = "pending"
    login_attempts: int = 0
    password_manual: bool = False
    login_diag: str = ""
    replay_status: str = "idle"
    replay_outcome: str = ""
    workflow_id: str = ""
    files: dict = field(default_factory=dict)
    # v1.7.6：阶段进度（见 FLOW_PHASES），每项 {"key","label","status","detail"}
    phases: list = field(default_factory=list)
    recording: bool = False
    entry: str = ""
    steps: list = field(default_factory=list)
    checkpoints: list = field(default_factory=list)
    commands: Queue = field(default_factory=lambda: Queue(maxsize=1))
    stop: Event = field(default_factory=Event)
    # 子进程模式：落盘目录与状态回调（源码运行时可都不传，行为与旧版一致）
    work_dir: Path | None = None
    on_state: Callable | None = None
    # v1.6.4：示范全自动——一登录就开录，拿到下载就自动保存，不用用户点按钮
    persist: Callable | None = None
    rule_saved: bool = False
    recording_issue: str = ""
    # v1.8.7：最近一次收到的流水为什么没通过账号/日期核验（示范未保存时直接告诉用户具体原因）
    last_statement_issue: str = ""
    last_step_at: float = 0.0
    _work: tempfile.TemporaryDirectory | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.work_dir is not None:
            self.work_path.mkdir(parents=True, exist_ok=True)
        else:
            self._work = tempfile.TemporaryDirectory(prefix="ceo-bank-sync-")

    @property
    def work_path(self) -> Path:
        return Path(self.work_dir) if self.work_dir is not None else Path(self._work.name)

    def notify(self) -> None:
        """状态变化回调。子进程用它写 state.json；出错不能打死同步。"""
        if self.on_state is None:
            return
        try:
            self.on_state(self)
        except Exception:
            LOGGER.warning("bank sync state callback failed", exc_info=True)

    def snapshot(self) -> dict:
        with LOCK:
            return {"id": self.id, "state": self.state, "message": self.message,
                    "files": [info for _, info in self.files.values()],
                    "phases": [dict(phase) for phase in self.phases],
                    "recording": self.recording, "recorded_exports": list(self.checkpoints),
                    "portal_retry": self.portal_retry, "login_status": self.login_status,
                    "replay_status": self.replay_status, "bank": self.bank,
                    "company_id": self.company_id, "account_id": self.account_id,
                    "account_tail": self.account_no[-4:] if self.account_no else ""}

    def file_map(self) -> dict:
        """file_id → 磁盘文件名（主进程据此提供下载）。"""
        with LOCK:
            return {file_id: path.name for file_id, (path, _) in self.files.items()}

    def set_status(self, state: str, message: str) -> None:
        with LOCK:
            self.state, self.message = state, message
        self.notify()

    # ------------------------------------------------------------ 阶段进度（v1.7.6）
    def init_phases(self) -> None:
        with LOCK:
            if not self.phases:
                self.phases = [{"key": key, "label": label, "status": "pending", "detail": ""}
                               for key, label in FLOW_PHASES]
        self.notify()

    def set_phase(self, key: str, status: str, detail: str | None = None) -> None:
        """更新某个阶段的状态（pending/running/done/warning/failed）并落盘。"""
        with LOCK:
            for phase in self.phases:
                if phase["key"] == key:
                    phase["status"] = status
                    if detail is not None:
                        phase["detail"] = detail
                    break
        self.notify()

    def report_progress(self, key: str, status: str = "running", detail: str = "") -> None:
        """给内置网银流程的 progress 回调。"""
        self.set_phase(key, status, detail)

    def fail_running_phase(self, detail: str = "") -> None:
        """把当前正在跑的阶段标成失败（错误详情截短给界面看，完整栈在日志里）。"""
        with LOCK:
            for phase in reversed(self.phases):
                if phase["status"] == "running":
                    phase["status"] = "failed"
                    if detail:
                        phase["detail"] = detail
                    break
        self.notify()

    def add_file(self, name: str, path: Path) -> None:
        suffix = path.suffix.lower()
        if suffix not in STATEMENTS | receipt_parsers.RECEIPT_FILE_TYPES:
            return
        info = {"id": uuid4().hex, "name": name, "bytes": path.stat().st_size,
                "kind": "statement" if suffix in STATEMENTS else "receipt", "error": ""}
        if suffix in STATEMENTS:
            try:
                sheets = [s for s in bank_parsers.parse_bank_workbook(path) if s["records"]]
                records = [row for sheet in sheets for row in sheet["records"]]
                dates = [row["txn_date"] for row in records]
                expected = bank_parsers.statement_account_no(self.account_no)
                observed = {bank_parsers.statement_account_no(s["account"]["account_no"]) for s in sheets}
                row_accounts = {number for sheet in sheets for number in sheet["account"].get("row_account_numbers", [])}
                if not records:
                    info["error"] = "未识别到流水，请检查网银导出格式"
                elif expected and any(number and number != expected for number in observed | row_accounts):
                    info["error"] = "文件账号与本次选择的账户不符"
                elif len(sheets) > 1 and (not expected or observed != {expected}):
                    info["error"] = "文件包含多张账户不明确的工作表，请使用普通导入逐表核对"
                if dates:
                    info.update(rows=len(dates), start=min(dates), end=max(dates),
                                checked_account=bool(expected and observed == {expected} and row_accounts <= {expected}))
            except Exception:
                LOGGER.exception("Could not parse downloaded bank workbook (suffix %s)", suffix)
                info["error"] = "无法读取工作簿，请在网银重新导出 Excel"
        with LOCK:
            if len(self.files) >= MAX_FILES:
                raise ValueError("本次会话达到文件上限，请先导入现有文件")
            self.files[info["id"]] = (path, info)
        self.notify()

    def observe(self, source, event) -> None:
        if not self.recording or not isinstance(event, dict) or len(self.steps) >= MAX_STEPS:
            return
        self.last_step_at = time.monotonic()
        page, frame = source["page"], source["frame"]
        if not self.same_portal(page.url) or not self.same_portal(frame.url):
            return
        page_url = event.get("page") or page.url
        frame_url = event.get("frame") or frame.url
        if not all(isinstance(url, str) and self.same_portal(url) for url in (page_url, frame_url)):
            return
        top_key, frame_key = page_key(page_url), page_key(frame_url)
        step = recorded_step(event, top_key, frame_key, self.account_no[-4:])
        if step:
            added: list = []
            with LOCK:
                if not self.recording:
                    return
                before = len(self.steps)
                compact = re.sub(r"\s+", "", step.get("label", ""))
                if self.sync_dates and step["action"] == "click" and QUERY_NAME.fullmatch(compact):
                    dates = query_dates(event, top_key, frame_key, self.sync_dates)
                    if dates:
                        # 日期绑定步骤必须在查询按钮前面：用户先改日期再点查询时，中间若还改过日期，
                        # 只保留紧挨查询按钮前的那两份（回放时按 step_index-2 / -1 校验）。
                        if self.steps[-len(dates):] != dates:
                            self.steps = [item for item in self.steps if item not in dates]
                            self.steps.extend(dates)
                    step["bound_dates"] = bool(dates) and all(date_step in self.steps for date_step in dates)
                if not self.steps or step != self.steps[-1]:
                    self.steps.append(step)
                added = list(self.steps[before:])
            for index, item in enumerate(added, start=before + 1):
                self.flow_log(f"[录制] 第 {index} 步：{step_desc(item)}")

    def same_portal(self, url: str) -> bool:
        return portal_origin(url) == portal_origin(self.url)

    def eligible_pages(self, context):
        return [page for page in context.pages if not page.is_closed() and self.same_portal(page.url)
                and not self.on_login_page(page)]

    def on_login_page(self, page) -> bool:
        if self.url == PORTALS["boc"] and "login-page" in urlsplit(page.url).fragment.lower():
            return True
        # v1.8.1：其它银行登录页 URL 本身也带 /login（北京银行就是 /login# 或
        # /login?version=query）。以前只查密码框，页面刚跳转、密码框还没渲染出来时会被误判为
        # 「已登录」，25 秒找不到「明细查询」就自动暂停——用户还在输验证码，下次自然不自动跑。
        parsed = urlsplit(page.url)
        path = parsed.path.lower().rstrip("/")
        fragment = parsed.fragment.lower().lstrip("/")
        if re.search(r"(?:^|/)(?:login|logon|signin|userlogin)(?:/|$|\.)", path) \
                or fragment.startswith(("login", "logon", "signin")):
            return True
        # 登录框可能在跨域 iframe 里，必须逐帧查（成都银行就是这样），
        # 否则会把登录页当成"已登录"，在登录页上就开始自动示范。
        try:
            if page.locator(LOGIN_FIELDS).count():
                return True
        except Exception:
            pass
        for frame in page.frames:
            try:
                if frame.locator(LOGIN_FIELDS).count():
                    return True
            except Exception:
                continue
        return False

    def receipt_generation_ready(self, pages) -> bool:
        """回单已生成弹窗是否已经出现（用于跳过录制时多点的一次「刷新」步骤）。"""
        for page in pages:
            try:
                for dialog in page.locator(".el-dialog").filter(visible=True).all():
                    if "回单已生成" in (dialog.inner_text() or ""):
                        return True
            except Exception:
                continue
        return False

    def reveal_hover_menu(self, pages, step) -> bool:
        """重放时子菜单项不可见（需先悬停父菜单，例如北京银行「账户管理」），尝试展开父菜单。"""
        if step.get("action") != "click":
            return False
        label = re.sub(r"\s+", "", str(step.get("label") or ""))
        if not label or "下载" in label or "导出" in label:
            return False
        if label in {"确定", "查询", "刷新", "确认", "全选", "打印", "重置"}:
            return False
        if not re.search(r"明细|回单|对账|账户|余额|流水", label):
            return False
        for page in pages:
            for frame in page.frames:
                if not self.same_portal(frame.url):
                    continue
                for parent in ("账户管理", "账户服务", "查询服务", "资金管理", "账户查询"):
                    try:
                        candidates = frame.locator("aside").get_by_text(parent, exact=True).filter(visible=True)
                        if not candidates.count():
                            candidates = frame.get_by_text(parent, exact=True).filter(visible=True)
                        for index in range(min(candidates.count(), 3)):
                            try:
                                candidates.nth(index).hover(timeout=1200)
                                page.wait_for_timeout(280)
                                return True
                            except Exception:
                                continue
                    except Exception:
                        continue
        return False

    def resolve_step(self, pages, step, *, first=False):
        matches = []
        home_matches = []
        allow_other_home = (first and self.url in PORTALS.values() and step["action"] == "click"
                            and step["role"] in {"link", "menuitem", "tab", "button"}
                            and re.search(r"明细|流水|回单|对账|账户查询", step["label"])
                            and not re.search(r"下载|导出|全选", step["label"]))
        for page in pages:
            same_top = same_page(page.url, step["page"])
            if not same_top and not allow_other_home:
                continue
            for frame in page.frames:
                home_frame = allow_other_home and frame == page.main_frame and same_page(step["frame"], step["page"])
                if not self.same_portal(frame.url):
                    continue
                exact = same_top and same_page(frame.url, step["frame"])
                if exact or home_frame:
                    target = matches if exact else home_matches
                    target.extend((frame, item) for item in replay_locator(frame, step).all()
                                  if item.is_visible() and item.is_enabled())
        matches = matches or home_matches
        if (not matches or len(matches) > 1) and first and step["action"] == "click":
            # v1.7.9：登录后跳转地址和示范时记录的地址路径不同（常见于单页应用）时，
            # 第一步在整个网银门户里找同名控件。
            # v1.8.1：页面上可能有多个同名入口（顶部快捷入口 + 左侧菜单），优先取与示范
            # 记录同路径 frame / 主 frame 里的控件；仍多个且同名同角色就取第一个可见控件，
            # 不再因为「不唯一」直接卡死第一步。
            fallback = []
            for page in pages:
                for frame in page.frames:
                    if not self.same_portal(frame.url):
                        continue
                    try:
                        fallback.extend((frame, item) for item in replay_locator(frame, step).all()
                                        if item.is_visible() and item.is_enabled())
                    except Exception:
                        continue
            if fallback:
                step_path = urlsplit(step.get("frame") or step.get("page") or "").path.rstrip("/")
                same_path = [m for m in fallback if urlsplit(m[0].url).path.rstrip("/") == step_path]
                main_frames = [m for m in fallback if m[0] == m[0].page.main_frame]
                chosen = same_path if len(same_path) == 1 else (main_frames if len(main_frames) == 1 else fallback)
                matches = [chosen[0]]
        return matches[0] if len(matches) == 1 else None

    def _statement_issue(self, items, start: date, end: date) -> str:
        """流水没通过核验时的具体原因（v1.8.7：给出实际收到的日期/账号问题，别只说“需核验”）。"""
        item = next((entry for entry in items if not entry.get("error") and entry.get("checked_account")), None) or items[0]
        if item.get("error"):
            return f"收到的流水文件没有通过核验：{item['error']}。请按上方所选起止日期重新查询并导出流水。"
        if not item.get("checked_account"):
            return "收到的流水账号与所选账户不一致，请核对网银登录的账号后再按所选日期导出流水。"
        got_start, got_end = str(item.get("start") or ""), str(item.get("end") or "")
        if got_start and got_end and not (start.isoformat() <= got_start and got_end <= end.isoformat()):
            return (f"收到的流水日期是 {got_start} 至 {got_end}，不在本次同步范围 "
                    f"{start.isoformat()} 至 {end.isoformat()} 内；请按上方所选起止日期重新查询并导出流水。")
        return (f"收到的流水未能通过账号或日期核验（日期需要在 {start.isoformat()} 至 {end.isoformat()} 内）。"
                "请按上方所选起止日期重新查询并导出流水。")

    def _page_date_inputs(self, pages):
        """找到当前页面上「开始日期 / 结束日期」两个日期框（电子回单页也有自己的一套查询日期）。"""
        for page in pages:
            for frame in page.frames:
                if not self.same_portal(frame.url):
                    continue
                try:
                    # 回单页地址是 /am/am3/nam3001；「生成回单」按钮在无数据时会隐藏，不能只靠它判断
                    is_receipt_page = ("nam3001" in (frame.url or "").lower()
                                       or frame.get_by_role("button", name="生成回单", exact=True)
                                       .filter(visible=True).count() > 0)
                    if not is_receipt_page:
                        continue
                    start_input = frame.locator('input[placeholder="开始日期"]')
                    end_input = frame.locator('input[placeholder="结束日期"]')
                    if start_input.count() == 1 and end_input.count() == 1 \
                            and start_input.is_visible() and end_input.is_visible():
                        return page, frame
                except Exception:
                    continue
        return None, None

    def _wait_loading_done(self, page, timeout: float = 8.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if page.locator(".el-loading-mask").filter(visible=True).count() == 0:
                    break
            except Exception:
                break
            page.wait_for_timeout(200)
        try:
            page.wait_for_timeout(350)
        except Exception:
            pass

    def ensure_page_dates(self, pages, start: date, end: date) -> bool:
        """v1.8.7：给当前查询页（电子回单页）补设本次起止日期并点「确定」。

        电子回单页默认查最近 7 天；旧版 12 步流程是在默认日期正好等于当次同步区间时录下的，
        没有回单页的日期步骤，换一段日期重放就会导出错区间的回单（或查不到）。
        重放到「全选 / 生成回单」前发现页面日期不是本次区间时，按当前页面结构补设一次日期。
        """
        page, frame = self._page_date_inputs(pages)
        if frame is None:
            return False
        try:
            start_input = frame.locator('input[placeholder="开始日期"]')
            end_input = frame.locator('input[placeholder="结束日期"]')
            current = (start_input.input_value(timeout=1200), end_input.input_value(timeout=1200))
            expected = (start.isoformat(), end.isoformat())
            if current == expected:
                return False
            for step in (
                {"action": "date", "field": "placeholder", "selector": "开始日期", "separator": "-", "end": False},
                {"action": "date", "field": "placeholder", "selector": "结束日期", "separator": "-", "end": True},
            ):
                apply_step(frame, frame.locator(f'[placeholder="{step["selector"]}"]'), step, start, end)
            confirm = frame.get_by_role("button", name="确定", exact=True).filter(visible=True)
            if confirm.count() == 1:
                confirm.click(timeout=3000, no_wait_after=True)
                self._wait_loading_done(page)
                self.flow_log(f"[自动执行] 已将电子回单页查询日期设为 {start:%Y-%m-%d} 至 {end:%Y-%m-%d}")
                return True
            self.flow_log(f"[自动执行] 已设置电子回单页查询日期 {start:%Y-%m-%d} 至 {end:%Y-%m-%d}（未找到「确定」按钮）")
            return True
        except Exception as exc:
            self.flow_log(f"[自动执行] 设置电子回单页查询日期失败：{type(exc).__name__}: {exc}")
            return False

    def save_recording(self, persist) -> None:
        with LOCK:
            if not self.recording or not self.checkpoints:
                raise ValueError("请先在网银完成至少一次可识别的文件下载。")
            rule = {"entry": self.entry, "steps": self.steps[:self.checkpoints[-1]["after"]],
                    "checkpoints": list(self.checkpoints)}
            persist(rule)
            self.rule = rule
            self.recording = False
            self.state, self.message = "waiting", "已保存查询和下载流程，下次登录后将自动运行。"
        self.flow_log(f"[流程] 已保存示范流程：{len(rule['steps'])} 步，下载检查点 {len(rule['checkpoints'])} 个")
        self.notify()

    def autosave_rule(self) -> bool:
        """把当前已记录到的操作存成流程（v1.6.4）。

        自动示范每次收到下载就调一次：用户不需要点「保存」，也不需要知道"什么时候该结束"。
        反复调用是安全的——后来的记录会覆盖前一次，主进程按最新的一份入库。
        """
        if self.persist is None or not self.checkpoints:
            return False
        with LOCK:
            rule = {"entry": self.entry, "steps": self.steps[:self.checkpoints[-1]["after"]],
                    "checkpoints": list(self.checkpoints)}
        if self.sync_dates:
            steps = rule["steps"]
            queries = [step for step in steps if step["action"] == "click"
                       and QUERY_NAME.fullmatch(re.sub(r"\s+", "", str(step.get("label") or "")))]
            if not queries:
                self.recording_issue = "没有记录到网银的查询按钮（已按记录到的导出步骤保存，下次自动执行导出）。"
                self.flow_log("[流程] 注意：没有记录到网银的查询按钮，本次按已记录的导出步骤保存流程")
            elif not all(step.get("bound_dates") for step in queries):
                self.recording_issue = "查询日期没有绑定到流程（已按记录步骤保存，日期不对时请重新示范）。"
                self.flow_log("[流程] 注意：没有识别到查询时的两个日期控件，本次按已记录步骤保存流程")
            if not EXPORT_NAME.search(str(steps[-1].get("label", "")).replace(" ", "")):
                self.recording_issue = "文件已收到，但未识别到触发下载的控件。"
                return False
            if not any("statement" in item["kinds"] for item in rule["checkpoints"]):
                self.recording_issue = self.last_statement_issue or (
                    "需要一份账号与日期均通过核验的流水。请在网银按上方所选起止日期查询并导出流水。")
                self.flow_log(f"[流程] 未保存自动流程：{self.recording_issue}")
                return False
            rule["version"] = 2
        try:
            self.persist(rule)
        except Exception:
            LOGGER.warning("bank sync autosave failed", exc_info=True)
            return False
        with LOCK:
            self.rule = rule
            self.rule_saved = True
            self.recording_issue = ""
        self.flow_log(f"[流程] 已自动保存示范流程：{len(rule['steps'])} 步，下载检查点 {len(rule['checkpoints'])} 个")
        self.notify()
        return True

    def dismiss_optional_notice(self, page) -> None:
        if self.url != PORTALS["boc"] or not same_page(page.url, self.url):
            return
        dialog = page.get_by_role("dialog").filter(has=page.get_by_text(BOC_USBKEY_NOTICE, exact=True))
        button = dialog.get_by_role("button", name="确定", exact=True)
        if button.count() == 1 and button.is_visible():
            button.click(timeout=1200)

    def fill_login(self, page, credentials: tuple[str, str, str]) -> bool:
        if not self.same_portal(page.url) or not same_page(page.url, self.url):
            return False
        client_no, username, password = credentials
        password_field = None
        if self.url == PORTALS["bocd"]:
            # 成都银行：客户号/用户名照常自动填；密码框单独用多策略试一次，
            # 试不进去就把证据写进 login_diag（页面属性 + 是否挂了安全控件），
            # 交给用户手动输入，绝不再自动点「登录」。
            fields = [(page.get_by_placeholder(label, exact=True), value) for label, value in (
                ("请输入客户号", client_no), ("请输入用户名", username))]
            password_field = page.get_by_placeholder("请输入密码", exact=True)
            if password_field.count() == 0:
                password_field = page.locator("input[type=password]:visible")
            password_field = password_field if password_field.count() == 1 else None
            self.password_manual = True
        else:
            self.password_manual = False
            password_field = page.locator("#secpwd:visible")
            form = page.locator("form").filter(has=password_field)
            user_field = form.locator(".bfe-form-item").filter(has_text=re.compile(r"^\s*用户名\s*[:：]?\s*$")).locator("input:visible")
            if not user_field.count():
                user_field = form.locator('input:visible:is([autocomplete=username],[name*=user i],[placeholder*="用户名"])')
            fields = [(user_field, username), (password_field, password)]
        if not all(locator.count() == 1 and locator.is_visible() and locator.is_editable() for locator, _ in fields):
            return False
        for locator, value in fields:
            # v1.6.3：成都银行的密码框不认"逐字键入"（页面组件只监听 input/change 事件），
            # 旧写法 press_sequentially 之后页面仍显示「请输入密码」。先用 fill() 赋值并触发事件，
            # 不行再退回逐字键入 + 手动派发 input/change。
            try:
                if locator.input_value(timeout=800) == value:
                    continue
            except Exception:
                pass
            try:
                locator.click(timeout=1500)
                locator.fill("", timeout=1500)
                locator.fill(value, timeout=4000)
            except Exception:
                pass
            try:
                if not locator.input_value(timeout=800):
                    locator.press_sequentially(value, delay=25, timeout=8000)
                    locator.evaluate("el => el.dispatchEvent(new Event('input',{bubbles:true}))")
                    locator.evaluate("el => el.dispatchEvent(new Event('change',{bubbles:true}))")
            except Exception:
                pass
        base_ok = all(locator.input_value(timeout=1200) == value for locator, value in fields)
        # 成都银行的密码单独试：四种方式都失败就把页面实情写进 login_diag
        if base_ok and password_field is not None and password:
            self.login_diag = self.fill_password(page, password_field, password)
        return base_ok

    def fill_password(self, page, locator, value: str) -> str:
        """多策略填密码，返回诊断文本（v1.6.5）。

        这家登录页的密码框对外部输入极不友好：fill 赋值、逐字键入、CDP 插入都试过。
        与其猜，不如逐个试一遍并把结果记下来——成功就自动填好，失败就给出可核对的证据
        （字段属性 + 是否挂了安全控件），用户拿着这句就能判断要不要装控件。
        """
        attempts: list[tuple[str, callable]] = [
            ("赋值", lambda: (locator.click(timeout=1200), locator.fill(value, timeout=3000))),
            ("键入", lambda: (locator.click(timeout=1200), page.keyboard.type(value, delay=45))),
            ("逐字", lambda: (locator.click(timeout=1200), locator.press_sequentially(value, delay=45))),
            ("脚本", lambda: locator.evaluate(
                """(el, v) => { el.focus(); el.value = v;
                   el.dispatchEvent(new Event('input', {bubbles: true}));
                   el.dispatchEvent(new Event('change', {bubbles: true})); }""", value)),
        ]
        for name, action in attempts:
            try:
                action()
                page.wait_for_timeout(150)
                if locator.input_value(timeout=600) == value:
                    return f"已自动填入密码（{name}）"
            except Exception:
                continue
        try:
            info = locator.evaluate(
                """el => ({type: el.type || '', ro: !!el.readOnly, dis: !!el.disabled,
                           ml: el.maxLength, cls: (el.className || '').slice(0, 30)})""")
        except Exception:
            info = {}
        try:
            control = bool(page.evaluate(
                "() => !!document.querySelector('object,embed,[class*=safe],[id*=safe],[class*=plugin],[id*=plugin]')"))
        except Exception:
            control = False
        return (f"密码无法自动填入（type={info.get('type') or '?'}，只读={info.get('ro')}，"
                f"禁用={info.get('dis')}，maxLength={info.get('ml')}，"
                f"安全控件={'检测到' if control else '未检测到'}；已试 4 种方式）")

    def try_submit_chengdu(self, page) -> bool:
        if self.url != PORTALS["bocd"] or not same_page(page.url, self.url) or page.locator(LOGIN_CHALLENGE).count():
            return False
        if page.get_by_text(re.compile(r"验证码|动态口令|短信验证|安全验证")).filter(visible=True).count():
            return False
        login = page.get_by_role("button", name=re.compile(r"^(企业网银)?登\s*录$")).filter(visible=True)
        if login.count() != 1 or not login.is_enabled():
            return False
        login.click(timeout=2500, no_wait_after=True)
        return True

    def open_portal(self, page, error_type) -> bool:
        for attempt in range(2):
            if self.stop.is_set() or page.is_closed():
                return False
            self.set_status("starting", "正在加载官方网银" if not attempt else "网银首次加载较慢，正在重试")
            try:
                page.goto(self.url, wait_until="commit", timeout=18000)
                return True
            except error_type as exc:
                code = re.search(r"(?:net::)?ERR_[A-Z0-9_]+", str(exc))
                LOGGER.info("bank sync portal navigation attempt %s: %s", attempt + 1,
                            code.group(0) if code else type(exc).__name__)
                if code and code.group(0).endswith("ERR_ABORTED") and self.same_portal(page.url):
                    return True
        return False

    def launch_context(self, playwright, error_type):
        """启动其他银行（北京银行、红塔等）专用普通 Edge（v1.8.1）。

        原来用 Playwright launch_persistent_context：默认带 --disable-extensions、
        --no-sandbox，且 navigator.webdriver=true，既会让 Edge 弹「您使用的是不受支持的命令行
        标志」，也容易被北京银行风控判定为自动化而反复要求图形验证码。现在改为普通 Edge +
        CDP（9334 端口，配置目录仍是 bank-profile/edge，原有登录态/扩展都保留）。

        测试里会把本方法替换成自己的 persistent_context，所以返回的仍是 BrowserContext。
        """
        self._other_browser = None
        try:
            dl_dir = self.work_path / "_downloads_other"
            dl_dir.mkdir(parents=True, exist_ok=True)
            browser = bank_browser.ensure_other(playwright, dl_dir, log=self.flow_log,
                                                browser=self.browser, browser_path=self.browser_path)
            self._other_browser = browser
            return bank_browser.context_of(browser)
        except bank_browser.BrowserError as exc:
            self.flow_log(f"[浏览器] {exc}")
            raise RuntimeError(str(exc)) from exc
        except Exception as exc:
            last_error = exc
            LOGGER.info("bank sync launch other failed: %s", type(exc).__name__)
            raise RuntimeError(
                "无法启动网银浏览器。请在「网银浏览器」改选 Chrome / 自定义路径"
                "（指定本机浏览器 exe），或关闭上次残留的网银窗口后重试。"
            ) from last_error

    # ---------------------------------------------------------------- 内置流程
    # v1.7.0：中国银行 / 成都银行走这里。与下面那条"录制/重放"通用通道的区别：
    # 每一步都对着真实页面结构写死（来自网银流水RPA 的实测流程），没有控件猜测，
    # 失败就明确报错；浏览器常驻不关，登录态留着下次直接用。
    def flow_module(self):
        """该会话是否走内置流程；没有查询日期就不走（内置流程必须有起止日期）。"""
        if not self.sync_dates:
            return None
        return bank_flows.get(self.bank)

    def flow_log(self, message: str) -> None:
        # 子进程的 stdout 会落到 <job>/log.txt，界面「运行日志」读的就是它
        print(message, flush=True)

    @staticmethod
    def _snapshot_download_dir(directory: Path) -> dict:
        files = {}
        try:
            for path in Path(directory).iterdir():
                if path.is_file():
                    try:
                        st = path.stat()
                        files[path.name] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        pass
        except OSError:
            pass
        return files

    @staticmethod
    def _wait_download_file(directory: Path, name: str, before: dict | None = None,
                            timeout: float = 20.0) -> Path | None:
        """等浏览器把下载目录里的文件写完（大小为 0 或还在写都不算完成）。"""
        deadline = time.time() + timeout
        stable_name, stable_size, stable_count = "", 0, 0
        while time.time() < deadline:
            entries = []
            try:
                for path in Path(directory).iterdir():
                    if not path.is_file():
                        continue
                    lower = path.name.lower()
                    if lower.endswith((".crdownload", ".tmp", ".part")):
                        continue
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    if st.st_size > 0:
                        entries.append((path, st.st_size, st.st_mtime_ns))
            except OSError:
                entries = []
            if entries:
                def changed(entry):
                    if before is None:
                        return True
                    old = before.get(entry[0].name)
                    return old is None or old != (entry[1], entry[2])

                picked = next((entry for entry in entries if entry[0].name == name and changed(entry)), None)
                if picked is None:
                    pool = [entry for entry in entries if changed(entry)]
                    if not pool and before is None:
                        pool = entries
                    picked = max(pool, key=lambda entry: entry[2]) if pool else None
                if picked is not None:
                    if picked[0].name == stable_name and picked[1] == stable_size:
                        stable_count += 1
                        if stable_count >= 2:
                            return picked[0]
                    else:
                        stable_name, stable_size, stable_count = picked[0].name, picked[1], 1
            time.sleep(0.25)
        return None

    def _take_other_download(self, download, name: str, suffix: str,
                             before: dict | None = None, timeout: float = 20.0) -> Path:
        """其他银行浏览器直接写下载目录（Browser.setDownloadBehavior）；取回真实文件。

        v1.8.4：通过 connect_over_cdp + Browser.setDownloadBehavior(allow) 时，Playwright 的
        download.save_as() 会在下载刚触发时读到 0 字节（实际文件随后完整落进 _downloads_other）。
        这里优先等下载目录里的真实文件写完再复制；拿不到目录文件时才回退 save_as。
        """
        directory = self.work_path / "_downloads_other"
        path = self.work_path / f"{uuid4().hex}{suffix}"
        source = None
        if directory.is_dir():
            source = self._wait_download_file(directory, name, before=before, timeout=timeout)
        if source is not None:
            shutil.copy2(source, path)
            try:
                source.unlink()
            except OSError:
                pass
            if path.stat().st_size > 0:
                return path
        download.save_as(str(path))
        if path.stat().st_size == 0 and directory.is_dir():
            source = self._wait_download_file(directory, name, before=before, timeout=8.0)
            if source is not None:
                shutil.copy2(source, path)
                try:
                    source.unlink()
                except OSError:
                    pass
        if path.stat().st_size == 0:
            raise ValueError(f"网银下载的文件是空文件（{name}），请重试")
        return path

    def _existing_icbc_receipts(self) -> dict[str, dict]:
        """从本机台账读已入过库的工行回单（回单序列号 -> 清单行），供增量跳过补打。

        CEO 的回单存在 documents(kind='receipt') 的 fields_json 里（没有资金助手的 bank_receipts 表）。
        """
        import sqlite3

        db = config.get_db_path()
        if not db.exists():
            return {}
        index: dict[str, dict] = {}
        try:
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT file_name, fields_json FROM documents "
                "WHERE company_id=? AND kind='receipt' AND COALESCE(superseded,0)=0",
                (self.company_id,),
            ).fetchall()
            conn.close()
        except Exception:
            LOGGER.info("load existing icbc receipts failed", exc_info=True)
            return {}
        for row in rows:
            try:
                parsed = json.loads(row["fields_json"] or "{}")
            except (ValueError, TypeError):
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            serial = str(parsed.get("receipt_no") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{4}", serial):
                continue
            if "工商银行" not in str(row["file_name"] or "") and "工商银行" not in str(
                    parsed.get("issuing_bank") or parsed.get("bank_hint") or ""):
                continue
            summary = str(parsed.get("summary") or "")
            match = re.search(
                r"时间戳\s*[:：]?\s*(\d{4})-(\d{2})-(\d{2})[-.](\d{2})[.:](\d{2})[.:](\d{2})", summary)
            tx_time = (f"{match.group(1)}-{match.group(2)}-{match.group(3)} "
                       f"{match.group(4)}:{match.group(5)}:{match.group(6)}") if match else ""
            amount = parsed.get("amount")
            index[serial] = {
                "回单序列号": serial,
                "交易流水号": str(parsed.get("txn_ref") or "").strip(),
                "交易时间": tx_time,
                "金额": (f"{float(amount):.2f}" if amount is not None else ""),
                "记账日期": str(parsed.get("receipt_date") or "").strip(),
                "对方账号": "",
                "对方户名": str(parsed.get("counterparty_name") or "").strip(),
            }
        return index

    @staticmethod
    def _window_closed(exc: Exception) -> bool:
        """网银窗口被关掉后 Playwright 抛 TargetClosedError，翻成用户看得懂的话。"""
        return "TargetClosed" in type(exc).__name__ or "has been closed" in str(exc)

    @staticmethod
    def _on_cfca_download(page) -> bool:
        """工行缺 CFCA 安全控件扩展时会弹 cfcaDriverDownload.html「控件下载」页。"""
        try:
            return any("cfcaDriverDownload" in (other.url or "")
                       for other in page.context.pages if not other.is_closed())
        except Exception:
            return False

    def _login_form_needs_fill(self, module, page, filled_url: str) -> bool:
        """要不要再调一次 fill_login。

        v1.7.7：有 login_form_blank 探针的内置流程（成都银行）只认「账号框空着了」——
        以前只要 page.url 变了（比如页面加个 hash）就重新填一遍，会把用户刚敲进密码框的
        内容全选删掉（「刚录进去就被删掉」）。没有探针的银行保持原逻辑（URL 变了就重填）。
        """
        if not filled_url:
            return True
        probe = getattr(module, "login_form_blank", None)
        if probe is None:
            return filled_url != page.url
        try:
            return bool(probe(page))
        except Exception:
            return False

    def wait_login(self, page, module, creds: dict) -> None:
        """等用户完成登录。能自动填的先填好，剩下的（验证码/密码控件）留给用户。"""
        closed_message = "网银窗口已关闭，本次同步已中止。请重新点「打开网银并同步」。"
        try:
            logged = module.is_logged_in(page)
        except Exception as exc:
            if self._window_closed(exc):
                raise bank_flows.browser.BrowserError(closed_message) from exc
            raise
        if logged:
            self.login_status = "ready"
            return
        filled_url = ""
        hints = {
            "boc": f"已自动填好{module.BANK_NAME}用户名和密码，请输入图形验证码并点「登录」",
            "bocd": f"已自动填好{module.BANK_NAME}客户号和用户名；请点一下密码框，再手动输入密码（银行安全控件只认人工输入）后点「登录」",
            "icbc": f"已自动填好{module.BANK_NAME}卡号/用户名；请点一下密码框输入密码（安全控件只认人工输入），再输入图形验证码后点「登录」",
        }
        hint = hints.get(self.bank, f"已自动填好{module.BANK_NAME}登录信息，请按页面提示完成登录")
        wipe_hint = ("密码没有录进去（被安全控件清空了）：请先用鼠标点一下网银窗口，"
                     "再重新点一下密码框输入密码。")
        deadline = time.monotonic() + 1800
        cfca_recovered = False
        # v1.7.7：成都银行密码框监测（安全控件正常时框里是 * 掩码，位数 = 控件统计到的输入位数；
        # 被清空成 0 说明刚才敲的键没被安全控件统计到——以前这种情况用户完全看不到线索）
        mask_probe = getattr(module, "password_mask_len", None)
        pwd_seen = 0
        zero_streak = 0
        pwd_warn_at = 0.0
        while not self.stop.is_set():
            try:
                logged = module.is_logged_in(page)
            except Exception as exc:
                if self._window_closed(exc):
                    raise bank_flows.browser.BrowserError(closed_message) from exc
                raise
            if logged:
                self.login_status = "ready"
                self.set_phase("login", "done", "已登录")
                self.set_status("waiting", f"{module.BANK_NAME}已登录，正在自动查询并导出")
                return
            if self._on_cfca_download(page):
                # v1.7.7：先自愈一次——重新确认扩展是否真的跑起来，关掉下载页，重载登录页再试
                if not cfca_recovered:
                    cfca_recovered = True
                    self.flow_log("工商银行登录页跳到了「CFCA 安全控件」下载页：正在重新启用安全控件扩展并重载登录页…")
                    ok = False
                    browser_obj = getattr(page.context, "browser", None)
                    if browser_obj is not None:
                        try:
                            ok = bank_flows.browser.ensure_extensions_enabled(browser_obj, self.flow_log)
                        except Exception:
                            ok = False
                    if ok:
                        try:
                            for other in list(page.context.pages):
                                if other is not page and "cfcaDriverDownload" in (other.url or ""):
                                    other.close()
                        except Exception:
                            pass
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                            page.bring_to_front()
                            filled_url = ""
                            self.login_status = "waiting"
                            self.flow_log("安全控件扩展已确认，已重新加载工商银行登录页")
                            continue
                        except Exception:
                            LOGGER.info("reload icbc login after cfca recovery failed", exc_info=True)
                raise bank_flows.browser.BrowserError(
                    "工商银行登录页跳到了「CFCA 安全控件」下载页：网银浏览器没有加载安全控件扩展。"
                    "请关闭网银窗口后重新点「打开网银并同步」。")
            # 页面刷新过（验证码输错重来）就要重新填：否则账号框是空的，用户白等
            if creds:
                if self._login_form_needs_fill(module, page, filled_url):
                    try:
                        if module.fill_login(page, creds, self.flow_log):
                            first_fill = not filled_url
                            filled_url = page.url
                            self.login_status = "filled"
                            self.set_phase("login", "running", hint)
                            self.set_status("waiting", hint)
                            if first_fill:
                                self.flow_log(f"已自动填好{module.BANK_NAME}登录信息，等待手动完成登录")
                    except Exception as exc:
                        if self._window_closed(exc):
                            raise bank_flows.browser.BrowserError(closed_message) from exc
                        LOGGER.info("fill_login failed: %s", type(exc).__name__)
            else:
                # 没有保存登录信息时也要让负责「切到登录页签」的流程（如工行点「普及版」）跑一次
                opener = getattr(module, "open_login_entry", None)
                if opener is not None and filled_url != page.url:
                    try:
                        if opener(page, self.flow_log):
                            filled_url = page.url
                    except Exception as exc:
                        if self._window_closed(exc):
                            raise bank_flows.browser.BrowserError(closed_message) from exc
                wait_text = f"请在网银窗口登录{module.BANK_NAME}，登录后会自动继续"
                self.set_phase("login", "running", wait_text)
                self.set_status("waiting", wait_text)
            if mask_probe is not None and filled_url:
                try:
                    digits = int(mask_probe(page))
                except Exception:
                    digits = -1
                if digits > 0:
                    pwd_seen = digits
                    zero_streak = 0
                    if pwd_warn_at:
                        pwd_warn_at = 0.0
                        self.set_status("waiting", hint)
                elif digits == 0 and pwd_seen > 0:
                    zero_streak += 1
                    if zero_streak >= 2:          # 连续两次都空 → 不是瞬时重写，是真被清了
                        zero_streak = 0
                        pwd_seen = 0
                        now_m = time.monotonic()
                        if now_m - pwd_warn_at > 12:
                            pwd_warn_at = now_m
                            self.flow_log("检测到密码框里的内容被清空了：银行安全控件没有接收到刚才的按键。"
                                          "请先用鼠标点一下网银窗口的空白处，再重新点一下密码框输入密码。")
                            self.set_status("waiting", wipe_hint)
                elif digits < 0:
                    zero_streak = 0
            if time.monotonic() > deadline:
                raise bank_flows.browser.BrowserError(f"等待{module.BANK_NAME}登录超时（30 分钟），请重新发起同步")
            try:
                page.wait_for_timeout(1500)
            except Exception as exc:
                if self._window_closed(exc):
                    raise bank_flows.browser.BrowserError(closed_message) from exc
                raise
        raise bank_flows.browser.BrowserError("已取消本次网银同步")

    def collect_files(self, files, out_root: Path) -> int:
        """把流程导出的文件搬进任务目录并登记。文件名保留银行给的（含日期区间）。"""
        moved = 0
        for path in files:
            path = Path(path)
            if not path.is_file():
                continue
            target = self.work_path / f"{uuid4().hex}{path.suffix.lower()}"
            try:
                shutil.move(str(path), str(target))
            except OSError as exc:
                LOGGER.info("move %s failed: %s", path.name, type(exc).__name__)
                continue
            self.add_file(path.name, target)
            moved += 1
        shutil.rmtree(out_root, ignore_errors=True)
        return moved

    def _close_flow_browser(self) -> None:
        """把本次用到的常驻网银浏览器关掉（登录态仍保存在 edge-live 持久化目录里）。

        v1.7.7：关闭动作全部带超时（browser.shutdown_browser 内部：辅助线程里发 CDP
        Browser.close，等不到就按配置目录强杀），不再直接拿着可能已半死的 Playwright
        连接去 send —— 2026-12-18 14:22 的成都银行任务就是卡死在这里，任务一直停在
        waiting +「正在关闭网银浏览器」，失败原因写不出去。
        """
        self.set_phase("close", "running", "正在关闭网银浏览器")
        closed = False
        try:
            closed = bool(bank_browser.shutdown_browser())
        except Exception:
            LOGGER.info("close flow browser failed", exc_info=True)
        if closed:
            self.set_phase("close", "done", "已关闭")
        else:
            self.set_phase("close", "warning", "网银浏览器未能关闭，可手动关掉网银窗口")

    @staticmethod
    def _friendly_flow_error(exc: Exception, message: str) -> str:
        """把 Playwright 的英文异常换成用户看得懂的一句话（完整栈仍写在运行日志里）。"""
        if (type(exc).__module__ or "").startswith("playwright"):
            if "Timeout" in type(exc).__name__:
                m = re.search(r'waiting for locator\("([^"]+)"\)', message)
                hint = f"（{m.group(1)}）" if m else ""
                return f"网银页面响应超时：没等到预期的页面元素{hint}，请重试一次"
            return "网银页面操作失败，请重试一次"
        return message

    def run_flow(self, module) -> None:
        from playwright.sync_api import sync_playwright

        start, end = self.sync_dates
        creds = credentials_for_flow(self.url, self.account_id, self.bank, self.flow_log)
        self.replay_status = "running"
        self.init_phases()
        browser = None
        with sync_playwright() as playwright:
            bank_browser.BUSY.set()      # 保活线程让路：刷新页面会把手上的按钮刷没
            try:
                self.set_phase("login", "running", "正在启动网银浏览器")
                self.set_status("starting", f"正在启动{module.BANK_NAME}网银浏览器")
                out_root = self.work_path / "_flow"
                # v1.7.3：下载统一落到本次任务的 _flow/_downloads，并登记为下载兜底目录。
                # 之前下载直接落进 job/files 且从未 dlf.configure()：成都银行回单 PDF 其实已经
                # 下到任务目录（69KB 的「成都银行电子银行交易凭证…pdf」），但兜底目录是空的，
                # copy_newest 永远找不到 → 3 次后误报「没有拿到有效文件」。
                from .bank_flows import fallback as dlf

                dl_dir = out_root / "_downloads"
                dl_dir.mkdir(parents=True, exist_ok=True)
                dlf.configure([dl_dir, dlf.system_download_dir()])
                dlf.cleanup()
                browser = bank_browser.ensure(playwright, dl_dir, log=self.flow_log)
                self.set_phase("login", "running", "正在打开网银页面")
                self.set_status("starting", f"正在打开{module.BANK_NAME}网银")
                page = bank_browser.open_portal(browser, module.LOGIN_URL, module.URL_KEYWORD,
                                                log=self.flow_log)
                self.portal_retry = False
                self.wait_login(page, module, creds)
                self.set_phase("login", "done", "已登录")
                self.set_phase("statements", "running", f"查询 {start:%m-%d} 至 {end:%m-%d}")
                self.set_status("waiting", f"正在按 {start:%Y-%m-%d} 至 {end:%Y-%m-%d} 查询并导出")
                export_stats: dict = {}
                if self.bank == "icbc":
                    files = module.export_range(page, start, end, out_root, log=self.flow_log,
                                                progress=self.report_progress,
                                                existing_receipts=self._existing_icbc_receipts(),
                                                stats=export_stats)
                else:
                    files = module.export_range(page, start, end, out_root, log=self.flow_log,
                                                progress=self.report_progress)
                moved = self.collect_files(files, out_root)
                with LOCK:
                    infos = [info for _, info in self.files.values()]
                statements = [info for info in infos if info["kind"] == "statement" and not info.get("error")]
                receipts = [info for info in infos if info["kind"] == "receipt" and not info.get("error")]
                errors = [f'{info["name"]}（{info["error"]}）' for info in infos if info.get("error")]
                row_total = sum(int(info.get("rows") or 0) for info in statements)
                if not moved:
                    self.replay_outcome = "empty"
                    self.set_phase("statements", "done", "所选日期内没有交易")
                    self.set_phase("receipts", "done", "所选日期内没有交易")
                    self.set_status("finished", "所选日期内没有交易。")
                elif not statements:
                    self.replay_outcome = "failure"
                    self.set_phase("statements", "failed", "下载到的文件不能作为流水导入")
                    self.set_status("failed", "下载到文件但无法作为流水导入："
                                    + ("；".join(errors[:3]) if errors else "请检查导出格式"))
                else:
                    self.replay_outcome = "success"
                    self.replay_status = "complete"
                    stmt_detail = f"{len(statements)} 份流水" + (f" · {row_total} 笔" if row_total else "")
                    self.set_phase("statements", "done", stmt_detail)
                    skipped_receipts = int(export_stats.get("skipped_receipts") or 0)
                    receipt_detail = (f"{len(receipts)} 张回单" if receipts else "没有回单")
                    if skipped_receipts:
                        receipt_detail = ((f"{len(receipts)} 张新回单" if receipts else "没有新回单")
                                          + f"，已有 {skipped_receipts} 张跳过")
                    self.set_phase("receipts", "done", receipt_detail)
                    note = f"{module.BANK_NAME}导出完成：{len(statements)} 份流水"
                    if len(infos) > len(statements):
                        note += f"、{len(infos) - len(statements)} 份回单"
                    if skipped_receipts:
                        note += f"，跳过已有回单 {skipped_receipts} 张"
                    if errors:
                        note += "；" + "；".join(errors[:3])
                    self.set_status("finished", note + "。")
            finally:
                bank_browser.BUSY.clear()
                # v1.7.6：成功结束先不关浏览器——等主进程把文件自动入账完，再作为流程最后一步
                # 关掉（见 bank_sync_import.reconcile）。
                # v1.7.7：失败/取消时的关闭挪到 run_flow_guarded 的 finally（等失败状态先落盘、
                # 退出 Playwright 上下文之后再关），并有超时兜底，不会再卡在「关闭网银浏览器」。

    def run_flow_guarded(self, module) -> None:
        import traceback

        try:
            self.run_flow(module)
        except Exception as exc:
            traceback.print_exc()
            LOGGER.warning("builtin bank flow failed: %s", type(exc).__name__)
            message = str(exc) or "网银自动同步失败，请重试。"
            if self._window_closed(exc):
                message = "网银窗口已关闭，本次同步已中止。请重新点「打开网银并同步」。"
            else:
                message = self._friendly_flow_error(exc, message)
            self.replay_outcome = "failure"
            self.replay_status = "paused"
            if self.phases:
                self.fail_running_phase(message if len(message) <= 42 else message[:40] + "…")
            self.set_status("failed", message)
        finally:
            # 失败/取消没有入账可等，直接收掉网银浏览器，不留一个孤零零的窗口。
            # 放在失败状态落盘之后、带超时兜底：无论关闭顺不顺利，任务都一定会走到终态。
            if self.state != "finished":
                try:
                    self._close_flow_browser()
                except Exception:
                    LOGGER.info("close flow browser step failed", exc_info=True)

    def run(self) -> None:
        module = self.flow_module()
        if module is not None:
            self.run_flow_guarded(module)
            return
        stage = "browser"
        try:
            from playwright.sync_api import Error, sync_playwright

            with sync_playwright() as playwright:
                context = self.launch_context(playwright, Error)
                context.expose_binding("__fundBankAction", self.observe)
                context.add_init_script(WATCH_ACTIONS)
                pending = []

                def watch_download(target):
                    target.on("download", lambda download: pending.append(
                        (target.url, download, len(self.steps) if self.recording else 0)))

                # 持久化上下文启动时已有一个标签页：它同样要挂下载监听，
                # 否则第一次下载拿不到文件（旧版 new_page() 不会踩到）
                existing = list(context.pages)
                for target in existing:
                    watch_download(target)
                context.on("page", watch_download)
                page = existing[0] if existing else context.new_page()
                for extra in existing[1:]:
                    try:
                        extra.close()
                    except Error:
                        pass
                stage = "portal"
                portal_ready = self.open_portal(page, Error)
                self.portal_retry = not portal_ready
                if not page.is_closed():
                    try:
                        page.bring_to_front()
                    except Error:
                        pass
                boc = BocSync(self.account_no, *self.period) if self.period and self.url == PORTALS["boc"] else None
                if portal_ready:
                    instruction = ("已载入下载流程，完成网银登录后将开始执行。" if self.rule
                                   else "请在网银窗口登录，再按本次起止日期查询并下载一份流水。")
                else:
                    instruction = "浏览器已打开，但网银页面没加载出来。点右下角「重新加载网银」，或在网银窗口里手动刷新。"
                self.set_status("waiting", instruction)
                stage = "session"
                deadline = time.monotonic() + 1800
                replay_steps = self.rule.get("steps", [])
                boc_received: set[str] = set()
                self.replay_status = "armed" if replay_steps or boc else "idle"
                credentials = None
                if boc:
                    self.login_status = "manual"
                    if portal_ready:
                        self.set_status("waiting", "请在中国银行页面手填密码和验证码并登录，登录后会自动查询并下载。")
                elif not self.manual and self.url in PORTALS.values():
                    try:
                        credentials = read_credentials(self.url, self.account_id)
                        self.login_status = "ready" if credentials else "missing"
                        if not credentials:
                            self.set_status("waiting", "当前账户没有已保存的登录凭据。完成网银登录后会继续当前会话。")
                    except Exception as exc:
                        LOGGER.warning("bank sync could not read credentials: %s%s", type(exc).__name__,
                                       f" ({exc.name})" if isinstance(exc, ModuleNotFoundError) else "")
                        self.login_status = "unavailable"
                        self.set_status("waiting", "本机未能读取保存的网银凭据。窗口仍可使用，也可结束会话后重新保存凭据。")
                else:
                    self.login_status = "manual"
                login_attempt_at = 0.0
                checkpoints = {item["after"]: set(item["kinds"]) for item in self.rule.get("checkpoints", [])}
                # v1.6.4：没有保存过流程时自动示范，用户不用点「开始示范」
                auto_record = not self.rule.get("steps") and boc is None
                step_index = 0
                step_deadline = 0.0
                remaining_kinds: set[str] = set()
                auto_dates: set[int] = set()
                replay_paused = False
                entry_message = False
                captcha_hint_shown = False
                last_reveal = 0.0
                end = date.today()
                start = end - timedelta(days=self.days - 1)
                if self.sync_dates:
                    start, end = self.sync_dates
                while not self.stop.is_set() and context.pages and time.monotonic() < deadline:
                    try:
                        current_page = context.pages[-1]
                        current_page.wait_for_timeout(220)
                    except Error:
                        continue
                    now = time.monotonic()
                    # 其他银行登录页出现图形验证码时给明确指引；验证码必须由用户手动完成，不自动破解
                    if self.bank == "other" and not captcha_hint_shown:
                        try:
                            if self.on_login_page(current_page):
                                body_text = current_page.locator("body").inner_text(timeout=600)
                                if "图形验证码" in body_text or "滑动" in body_text:
                                    captcha_hint_shown = True
                                    label = "北京银行" if "bankofbeijing" in self.url else "该网银"
                                    self.set_status("waiting",
                                                    f"{label}登录需要图形验证码：请手动拖动滑块完成验证后点「登录」"
                                                    "（验证码需本人操作，软件不会自动破解）；登录成功后会自动继续。")
                        except Exception:
                            pass
                    # 自动示范：登录后（页面上已经没有密码框）自动开始记录
                    if auto_record and portal_ready and not self.recording and not self.rule_saved:
                        try:
                            pages = self.eligible_pages(context)
                        except Error:
                            pages = []
                        if pages:
                            with LOCK:
                                self.recording = True
                                self.entry = page_key(pages[-1].url)
                                self.steps, self.checkpoints = [], []
                            self.last_step_at = now
                            self.set_status("waiting", "已自动开始记录操作。请按本次起止日期查询并下载流水或回单，流程会自动保存。")
                    # 示范收尾：有一段时间没有新动作就自动结束并保存，用户不用点「结束示范」
                    # 收尾阈值给得宽一点（180 秒）：先下流水、再切去下回单，中间翻页面很容易超过 1 分钟
                    if self.recording and self.checkpoints and now - self.last_step_at > IDLE_SAVE_SECONDS:
                        self.recording = False
                        if self.autosave_rule():
                            self.set_status("waiting", "示范已自动结束，查询和下载流程已保存。下次登录会自动执行。")
                    if now >= login_attempt_at and any(self.same_portal(page.url) for page in context.pages):
                        login_attempt_at = now + 0.85
                        try:
                            for login_page in context.pages:
                                self.dismiss_optional_notice(login_page)
                                if not credentials or not self.on_login_page(login_page):
                                    continue
                                if self.fill_login(login_page, credentials):
                                    credentials = None
                                    self.login_status = "filled"
                                    if self.password_manual:
                                        if self.login_diag.startswith("已自动填入密码"):
                                            self.set_status("waiting", "客户号、用户名和密码都已自动填好，"
                                                                        "请点网银的「登录」（验证码/短信照常由你完成）。")
                                        else:
                                            self.set_status("waiting",
                                                            "客户号和用户名已自动填好；"
                                                            + (self.login_diag or "密码需要手动输入")
                                                            + "。请在网银窗口手动输入密码后点「登录」，登录成功后会自动继续。")
                                    else:
                                        self.set_status("waiting", "账号和密码已自动填入。请在网银完成验证码或登录确认。")
                                        if self.try_submit_chengdu(login_page):
                                            self.login_status = "submitted"
                                            self.set_status("waiting", "账号和密码已自动提交，正在等待网银登录结果。")
                                    break
                                # v1.6.4：成都银行密码框极度敏感，试 2 次就停手；
                                # 别家给 3 次。停手后把焦点还给用户，不再每 0.85 秒抢输入框。
                                self.login_attempts += 1
                                limit = 2 if self.url == PORTALS["bocd"] else 3
                                if self.login_attempts >= limit:
                                    credentials = None
                                    self.login_status = "manual"
                                    self.set_status("waiting", "自动填写没有生效（银行登录页可能有安全控件）。"
                                                                "请点一下网银窗口里的密码框，手动输入密码并登录；登录后会自动继续，"
                                                                "本次不会再自动填。")
                                    break
                        except Error:
                            pass  # 银行页面重绘或弹窗切换后继续探测
                    if pending:
                        download_page_url, download, recorded_after = pending.pop(0)
                        try:
                            if not self.same_portal(download_page_url):
                                continue
                            name = Path(download.suggested_filename.replace("\\", "/")).name
                            suffix = Path(name).suffix.lower()
                            if suffix not in STATEMENTS | receipt_parsers.RECEIPT_FILE_TYPES | {".zip"}:
                                raise ValueError("网银文件格式未识别，请导出 Excel、PDF、图片或 ZIP")
                            path = self._take_other_download(download, name, suffix)
                            self.set_status("downloading", "正在接收网银下载")
                            if path.stat().st_size > MAX_FILE_BYTES:
                                raise ValueError("文件超过 100 MB，请在网银分批导出")
                            self.flow_log(f"[下载] 收到 {name}（{path.stat().st_size} 字节）")
                            with LOCK:
                                previous_ids = set(self.files)
                            for member_name, member_path in download_members(path, name):
                                self.add_file(member_name, member_path)
                            with LOCK:
                                new_items = [info for file_id, (_, info) in self.files.items() if file_id not in previous_ids]
                            if not new_items:
                                raise ValueError("ZIP 里未找到可导入的文件")
                            kinds = {item["kind"] for item in new_items if not item["error"]}
                            statement_items = [item for item in new_items if item["kind"] == "statement"]
                            verified = any(
                                item["kind"] == "statement" and not item["error"] and item.get("checked_account")
                                and start.isoformat() <= item.get("start", "") <= item.get("end", "") <= end.isoformat()
                                for item in new_items
                            )
                            if self.sync_dates:
                                if verified:
                                    self.last_statement_issue = ""
                                elif statement_items:
                                    self.last_statement_issue = self._statement_issue(statement_items, start, end)
                                if not verified:
                                    kinds.discard("statement")
                            if boc and boc.stage == "download":
                                boc_received.update(kinds)
                            if self.recording and recorded_after and kinds:
                                with LOCK:
                                    if self.checkpoints and self.checkpoints[-1]["after"] == recorded_after:
                                        kinds.update(self.checkpoints.pop()["kinds"])
                                    self.checkpoints.append({"after": recorded_after, "kinds": sorted(kinds)})
                            if remaining_kinds:
                                remaining_kinds -= kinds
                                if not remaining_kinds:
                                    step_deadline = now + 15
                                elif self.sync_dates and statement_items:
                                    replay_paused = True
                                    self.replay_status = "paused"
                                    self.replay_outcome = "failure"
                                    self.set_status("waiting", self.last_statement_issue
                                                    or "下载的流水未能通过账号或日期核验。")
                                    continue
                            if self.recording:
                                # 一收到下载就先把流程存下来：用户不必知道"什么时候该点保存"
                                self.last_step_at = now
                                saved = self.autosave_rule()
                                issue = self.recording_issue or "需要一份账号与日期均通过核验的流水。"
                                self.set_status("waiting", "已保存下载流程。可继续导出回单，完成后关闭网银窗口。" if saved else
                                                "已收到文件，自动流程未保存。" + issue)
                            else:
                                self.set_status("waiting", "已收到下载，请核对待导入文件。")
                        except Exception as exc:
                            message = str(exc) if isinstance(exc, ValueError) else "下载无法读取，请在网银重试。"
                            self.set_status("waiting", message)
                    try:
                        command = self.commands.get_nowait()
                    except Empty:
                        command = None
                    try:
                        if command:
                            action = command["action"]
                            if action == "focus":
                                current_page.bring_to_front()
                            elif action == "retry_portal":
                                portal_ready = self.open_portal(current_page, Error)
                                self.portal_retry = not portal_ready
                                login_attempt_at = 0.0
                                if portal_ready and self.login_status == "filled":
                                    try:
                                        credentials = read_credentials(self.url, self.account_id)
                                    except (ImportError, OSError, ValueError):
                                        self.login_status = "unavailable"
                                self.set_status("waiting", "网银页面已重新加载，请登录。" if portal_ready else
                                                "官方网银仍未加载，请检查网络或在网银窗口刷新。")
                            elif action == "replay":
                                if boc:
                                    boc.deadline = time.monotonic() + (150 if boc.stage in {"files", "download"} else 45)
                                    self.replay_status = "armed"
                                    continue
                                if not self.rule.get("steps"):
                                    raise ValueError("这个账户还没有已保存流程，请先示范并保存。")
                                replay_steps = self.rule["steps"]
                                checkpoints = {item["after"]: set(item["kinds"]) for item in self.rule["checkpoints"]}
                                if remaining_kinds:
                                    step_index -= 1
                                elif step_index >= len(replay_steps):
                                    step_index = 0
                                step_deadline = time.monotonic() + 15 if step_index else 0.0
                                remaining_kinds.clear()
                                auto_dates.clear()
                                replay_paused = entry_message = False
                                self.replay_status = "armed"
                                self.set_status("waiting", "自动下载已就绪，网银登录完成后继续执行。")
                            elif action == "record":
                                pages = self.eligible_pages(context)
                                if not pages:
                                    raise ValueError("请先登录网银，并从登录后的首页开始示范。")
                                replay_steps = []
                                auto_record = False
                                self.replay_status = "idle"
                                remaining_kinds.clear()
                                auto_dates.clear()
                                with LOCK:
                                    self.recording = True
                                    self.entry = page_key(pages[-1].url)
                                    self.steps, self.checkpoints = [], []
                                    # v1.8.7：重新示范时不能还拿上一次的旧流程/旧失败原因做判断
                                    self.rule = {}
                                    self.rule_saved = False
                                    self.recording_issue = ""
                                    self.last_statement_issue = ""
                                pages[-1].bring_to_front()
                                self.set_status("waiting", "正在记录。请按本次起止日期查询并下载流水和电子回单。")
                            elif action == "export":
                                self.export(context, command)
                                self.set_status("waiting", "已点网银导出按钮，等待下载。")
                        if boc:
                            if self.replay_status == "paused" or boc.stage in {"empty", "complete"}:
                                continue
                            pages = self.eligible_pages(context)
                            if not pages:
                                continue
                            scope = pages[-1]
                            message = boc.tick(scope, boc_received)
                            self.replay_status = "complete" if boc.stage in {"complete", "empty"} else "running"
                            if message:
                                self.set_status("waiting", message)
                            if boc.stage in {"complete", "empty"} and self.sync_dates:
                                self.replay_outcome = boc.stage
                                break
                            continue
                        if not replay_steps or replay_paused:
                            continue
                        try:
                            pages = self.eligible_pages(context)
                        except Error:
                            continue  # 登录跳转期间 frame 可能重建，保留已排队的重放
                        if not pages:
                            # v1.8.1：还在登录页（或页面跳回登录页）时不能开始计算第一步超时，
                            # 否则用户还没完成图形验证码/登录，重放就被判成「第 1 步没等到控件」暂停。
                            if step_index == 0:
                                step_deadline = 0.0
                                entry_message = False
                            continue
                        if step_index >= len(replay_steps) and not remaining_kinds:
                            replay_steps = []
                            self.replay_status = "complete"
                            self.replay_outcome = "success"
                            self.set_status("waiting", "自动下载已完成，正在核对文件并入账。")
                            if self.sync_dates:
                                break
                            continue
                        if step_deadline and now >= step_deadline:
                            replay_paused = True
                            self.replay_status = "paused"
                            self.replay_outcome = "failure"
                            failed_step = step_index if remaining_kinds else step_index + 1
                            expected = "下载文件" if remaining_kinds else "页面或控件"
                            stuck = (replay_steps[failed_step - 1]
                                     if 0 <= failed_step - 1 < len(replay_steps) else {})
                            self.flow_log(f"[自动执行] 停在第 {failed_step}/{len(replay_steps)} 步：没等到{expected}"
                                          f"（{step_desc(stuck)}）；当前页面 {page_key(current_page.url)}")
                            self.set_status("waiting", f"自动下载停在第 {failed_step} 步，没等到{expected}。切到网银核对页面后，点「重试当前步骤」。")
                        if replay_paused or remaining_kinds:
                            continue
                        step = replay_steps[step_index]
                        target = self.resolve_step(pages, step, first=step_index == 0)
                        if target is None:
                            if (step.get("action") == "click"
                                    and re.sub(r"\s+", "", str(step.get("label") or "")) == "刷新"
                                    and self.receipt_generation_ready(pages)):
                                step_index += 1
                                remaining_kinds = set(checkpoints.get(step_index, ()))
                                step_deadline = now + (60 if remaining_kinds else 15)
                                continue
                            if now - last_reveal >= 2.0 and self.reveal_hover_menu(pages, step):
                                last_reveal = now
                                continue
                            if step_index == 0 and not entry_message:
                                entry_message = True
                                step_deadline = time.monotonic() + 45
                                self.set_status("waiting", "网银登录成功，正在定位示范流程的第一个控件。")
                            continue
                        if step.get("bound_dates"):
                            date_steps = replay_steps[step_index - 2:step_index]
                            for binding in date_steps:
                                control = self.resolve_step(pages, binding)
                                value = end if binding["end"] else start
                                if control is None or control[1].input_value(timeout=3000) != date_text(control[1], binding, value):
                                    raise ValueError("查询日期与本次同步范围不一致。请在网银核对起止日期，再重试。")
                        compact_step_label = (re.sub(r"\s+", "", str(step.get("label") or ""))
                                              if step.get("action") == "click" else "")
                        if (self.sync_dates and compact_step_label in {"全选", "生成回单"}
                                and step_index not in auto_dates):
                            auto_dates.add(step_index)
                            # v1.8.7：电子回单页默认查最近 7 天，旧流程没录回单页日期步骤时在这里补设
                            self.ensure_page_dates(pages, start, end)
                        self.flow_log(f"[自动执行] 第 {step_index + 1}/{len(replay_steps)} 步：{step_desc(step)}")
                        apply_step(*target, step, start, end)
                        self.replay_status = "running"
                        step_index += 1
                        remaining_kinds = set(checkpoints.get(step_index, ()))
                        step_deadline = now + (60 if remaining_kinds else 15)
                        self.set_status("waiting", f"正在自动查询或下载（{step_index}/{len(replay_steps)}）")
                    except ValueError as exc:
                        if boc and command is None:
                            self.replay_status = "paused"
                        elif replay_steps and command is None:
                            replay_paused = True
                            self.replay_status = "paused"
                            self.replay_outcome = "failure"
                        self.set_status("waiting", str(exc))
                    except Error:
                        if boc and command is None:
                            continue
                        if replay_steps and command is None:
                            if not step_deadline:
                                step_deadline = time.monotonic() + 25
                            continue  # 页面切换或控件暂时不可用时，在当前步骤等待
                        self.set_status("waiting", "网银页面正在切换，稍后可重试当前操作。")
                try:
                    if getattr(self, "_other_browser", None) is not None:
                        bank_browser.shutdown_other()
                    else:
                        context.close()
                except Exception:
                    pass  # 用户手动关掉网银窗口后 close 可能报错，不影响已下载文件
            self.recording = False
            self.set_status("finished",
                            "所选日期内没有交易。" if self.replay_outcome == "empty" else "网银窗口已关闭。")
        except Exception as exc:
            # 打包版无控制台：栈打到 stdout（子进程重定向到 job/log.txt），
            # 界面消息也带上模块名——v1.5.8 那次「网银会话异常中断」查了一整晚
            # 就是因为这里只显示用户话术，没留 exc.name。
            import traceback

            traceback.print_exc()
            missing = exc.name if isinstance(exc, ModuleNotFoundError) else ""
            LOGGER.warning("bank sync stopped during %s: %s%s", stage, type(exc).__name__,
                           f" ({exc.name})" if isinstance(exc, ModuleNotFoundError) else "")
            message = {"browser": "无法启动网银浏览器。请确认 Edge 或 Chrome 能正常打开。",
                       "portal": "浏览器已启动，但网银页面未能打开。请重试。",
                       "session": "网银会话异常中断。已下载的文件仍可确认导入。"}[stage]
            if stage == "browser" and isinstance(exc, RuntimeError) and str(exc):
                message = str(exc)  # 已带可操作提示（关闭残留窗口 / 装浏览器）
            elif isinstance(exc, ValueError) and str(exc):
                message = str(exc)
            if missing:
                message += f"（缺少运行组件：{missing}，请安装当前版本）"
            if getattr(self, "_other_browser", None) is not None:
                try:
                    bank_browser.shutdown_other(wait=6.0)
                except Exception:
                    LOGGER.info("shutdown other browser after failure failed", exc_info=True)
            self.set_status("failed", message)

    def export(self, context, command: dict) -> dict:
        label = command["label"]
        matches = []
        for page in context.pages:
            portal = urlsplit(self.url)
            if urlsplit(page.url).netloc != portal.netloc or not page.url.startswith("https://"):
                continue
            key = page_key(page.url)
            if command.get("page") and key != command["page"]:
                continue
            for frame in page.frames:
                if urlsplit(frame.url).netloc != portal.netloc:
                    continue
                for role in ("button", "link"):
                    matches.extend((key, item) for item in frame.get_by_role(role, name=label, exact=True).all() if item.is_visible())
        if len(matches) != 1:
            raise ValueError("导出按钮不唯一")
        key, button = matches[0]
        button.click(timeout=3500, no_wait_after=True)
        return {"label": label, "page": key}
