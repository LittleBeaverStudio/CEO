"""浏览器会话：本机 Edge/Chrome + 独立用户目录，登录由用户本人完成一次。

不读取、不存储、不 OCR 验证码；持久化目录只保存浏览器自身的登录态。
同步时最小化浏览器，保留税局微前端需要的真实渲染。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from playwright.sync_api import (
    BrowserContext, Error as PlaywrightError, Page, TimeoutError as PlaywrightTimeout, sync_playwright,
)

from . import config

PORTAL_MENUS = ("我要办税", "我要查询", "发票业务", "税务数字账户")

# 只清缓存类目录：Cookies / Local Storage / Login Data 一律不动，登录态保留。
# 2.6.2：Service Worker 从清单里拿掉。tpass 的 SSO ticket 会挂在
# Service Worker / Cache Storage 里，清掉之后「登录态保留」但每个新标签
# 都拿不到 ticket（四川日志：清缓存后第一次进发票业务必掉一次登录）。
_CACHE_DIRS = ("Cache", "Code Cache", "GPUCache", "DawnCache",
               "ShaderCache", "GrShaderCache", "Media Cache")


def _clear_stale_cache(profile_dir: Path) -> None:
    """启动前清掉浏览器缓存，避免税局改版后旧资源/旧路由表继续生效。

    症状：手工打开电子税务局点「发票业务」正常，助手自己的浏览器却报
    「功能地址检查失败 requestId …」或「无权操作税务数字账户」。原因是助手
    复用的持久化 profile 里还留着旧版门户的静态资源与菜单配置；用户手工的
    浏览器早就换成新资源了。采集是低频任务，每次多几秒加载可以接受。
    """
    roots = [profile_dir]
    default = profile_dir / "Default"
    if default.exists():
        roots.append(default)
    removed = 0
    for root in roots:
        for name in _CACHE_DIRS:
            target = root / name
            if not target.exists():
                continue
            try:
                shutil.rmtree(target)
                removed += 1
            except OSError:
                # 浏览器没退干净时目录被占用，跳过即可，不影响本次采集
                pass
    if removed:
        try:
            from .helpers import log
            log(f"已清理 {removed} 个浏览器缓存目录（登录态保留）")
        except Exception:
            pass


def browser_windows() -> list[int]:
    """当前采集进程及 Playwright 驱动启动的 Chromium 窗口。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD), ("exe", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ProcessEntry),
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        return []
    parents = {}
    try:
        entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
        has_entry = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while has_entry:
            parents[entry.pid] = entry.parent
            has_entry = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)

    owner = os.getpid()
    user32 = ctypes.windll.user32
    windows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, name, len(name))
        if name.value != "Chrome_WidgetWin_1":
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        ancestor = pid.value
        visited = set()
        while ancestor and ancestor not in visited:
            if ancestor == owner:
                windows.append(hwnd)
                break
            visited.add(ancestor)
            ancestor = parents.get(ancestor)
        return True

    user32.EnumWindows(collect, 0)
    return windows


class Session:
    def __init__(self) -> None:
        self.pw = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.browser_path = ""
        self.browser_kind = ""
        self.profile_dir = config.PROFILE_DIR
        self.state_file = config.SESSION_STATE
        # 已登录的门户标签。税局会同时开「公共首页 / tpass 登录页 / 企业门户」多个
        # 标签，按 URL 猜很容易抓到没登录的公共首页，所以认准这一个。
        self.portal_page = None
        self.silent = False

    # -- 生命周期 ---------------------------------------------------------
    def start(self, home_url: str = config.ETAX_HOME, headless: bool = False,
              offscreen: bool = True, browser: str = "", browser_path: str = "") -> Page:
        config.ensure_dirs()
        custom = Path(browser_path).expanduser() if browser_path else None
        if custom is not None:
            if not custom.is_file():
                raise RuntimeError(f"指定的浏览器不存在：{custom}")
            found = (str(custom), "自定义")
        else:
            found = config.find_browser(browser)
        if not found:
            if browser:
                raise RuntimeError(
                    f"未找到所选浏览器（{browser}）。请在同步面板改选「自动选择」，"
                    "或选「自定义路径」指定 chrome.exe / msedge.exe 的位置。")
            raise RuntimeError(
                "未找到可用的浏览器。Windows 10/11 自带 Microsoft Edge，"
                "如果被卸载或屏蔽，请安装 Edge / Chrome，"
                "或在同步面板的「办税浏览器 → 自定义路径」里指定一个 Chromium 内核浏览器的 exe。")
        self.browser_path, self.browser_kind = found
        self.profile_dir = config.PROFILE_DIR
        self.state_file = config.SESSION_STATE
        if browser == "chrome":
            self.profile_dir = config.PROFILE_DIR.with_name("browser_profile_chrome")
            self.state_file = config.SESSION_STATE.with_name("session_state_chrome.json")

        _clear_stale_cache(self.profile_dir)
        self.pw = sync_playwright().start()
        args = [
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion,UseEcoQoSForBackgroundProcess",
            # 湖北等站用瑞数动态防护：不关掉这个特性，navigator.webdriver 由内核
            # 原生置为 true，且 getter 是 native code，无法用 JS 覆盖绕过。
            # 关掉后内核不再设置该属性，页面读到 undefined，瑞数判定为普通浏览器。
            "--disable-blink-features=AutomationControlled",
            # 上面那个开关属于 Chromium 的「不受支持命令行标记」，Edge/Chrome 会在
            # 顶部挂黄条「您用的是不受支持的命令行标记」。--test-type 是官方抑制
            # 手段（bad_flags_prompt.cc 里见 kTestType 直接 return），不影响
            # navigator.webdriver，也不改变瑞数的判定。
            "--test-type",
            "--window-size=1600,900",
        ]
        self.silent = offscreen and not headless
        if self.silent:
            # 不要把窗口最小化：新版 Edge 在最小化/遮挡时会暂停渲染线程，
            # Playwright 的点击/查询会一直等到用户把窗口打开（实测取得明细
            # 570 秒、开具 54 秒）。放到屏幕外但保持正常窗口状态即可。
            args += ["--window-position=-3200,0"]

        self.context = self._launch(args, headless)
        if not headless:
            self.context.on("page", self._minimize_page)
            if self.silent:
                self.minimize_windows()
        # 注意：这里**不要**再用 add_init_script 覆盖 navigator.webdriver。
        # 瑞数（湖北/安徽）会检测该属性 getter 是否为原生函数，JS 覆盖反而暴露
        # 自动化环境，导致挑战页 412 之后直接 400，页面永远进不去。
        # 正确做法是上面的 --disable-blink-features=AutomationControlled，
        # 由内核层面不设置该属性。
        pages = self.context.pages
        self.page = pages[0] if pages else self.context.new_page()
        # 持久化用户目录会把上次没关的标签一起恢复（实测重装后同时挂着 9 个税局
        # 标签）。这些标签既占内存，又会让后续步骤在旧页面上找控件、点不动。
        # 启动时只留一个标签，其余关掉。
        try:
            from .helpers import log as _log
        except Exception:  # pragma: no cover
            _log = lambda *_a, **_k: None  # noqa: E731
        closed = 0
        for extra in list(self.context.pages):
            if extra is self.page or extra.is_closed():
                continue
            try:
                extra.close()
                closed += 1
            except PlaywrightError:
                continue
        if closed:
            _log(f"已关闭 {closed} 个上次遗留的浏览器标签")
        self.restore_state()
        try:
            from .helpers import install_download_capture
            install_download_capture(self.context)
        except Exception:
            pass
        self._open_home(self.page, home_url)
        return self.page

    def _open_home(self, page: Page, address: str, _retried: bool = False) -> None:
        from .helpers import log

        def main_document(response):
            return (response.request.is_navigation_request()
                    and response.frame == page.main_frame
                    and not 300 <= response.status < 400)

        documents = []

        def record(response):
            if main_document(response):
                documents.append(response)

        log(f"使用 {self.browser_kind} 打开电子税务局入口 {address}")
        page.on("response", record)
        try:
            response = page.goto(address, wait_until="domcontentloaded", timeout=45000)
            if response is not None and response.status == 412:
                # 湖北入口首次返回 412，页面可自行重新加载，等待浏览器完成该次导航。
                log("入口暂时返回 HTTP 412，等待浏览器完成页面跳转")
                if len(documents) < 2:
                    try:
                        page.wait_for_event("response", predicate=main_document, timeout=8000)
                    except PlaywrightTimeout:
                        pass
                if documents:
                    response = documents[-1]
        except PlaywrightTimeout as exc:
            if not documents or not documents[-1].ok:
                raise RuntimeError(f"打开电子税务局超时（{address}）") from exc
            log("入口已经响应，等待页面加载超时，继续检查门户和登录页")
            return
        except PlaywrightError as exc:
            # 税局重定向到登录页时，浏览器可能取消原导航。
            code = re.search(r"net::ERR_[A-Z0-9_]+", str(exc))
            if code and code[0] != "net::ERR_ABORTED":
                raise RuntimeError(f"无法打开电子税务局（{address}，{code[0]}）") from exc
            log(f"入口导航中断，继续检查页面：{str(exc).splitlines()[0]}")
            return
        finally:
            page.remove_listener("response", record)
        if response is not None and response.status >= 400:
            status_path = " → ".join(str(doc.status) for doc in documents) or str(response.status)
            # 瑞数动态防护（湖北/安徽）在挑战失败后会把「异常」写进站点存储，
            # 之后每次访问连挑战页都不给，直接 400；清缓存目录无效，因为
            # Local Storage 不在 _CACHE_DIRS 里。清掉该 origin 的站点存储
            # 再试一次即可恢复，Cookies 不动，登录态保留。
            if not _retried and self._reset_site_storage(address):
                from .helpers import log
                log(f"入口返回 HTTP {status_path}，已清除该站点存储，重试一次")
                return self._open_home(page, address, _retried=True)
            raise RuntimeError(f"电子税务局首页返回 HTTP {status_path}（{address}），尚未到达登录页")

    def _reset_site_storage(self, address: str) -> bool:
        """清掉该 origin 的本地站点存储（不含 Cookie），解除瑞数 400 死循环。"""
        if self.context is None or self.page is None:
            return False
        parts = urlsplit(address)
        if not parts.scheme or not parts.netloc:
            return False
        origin = f"{parts.scheme}://{parts.netloc}"
        try:
            cdp = self.context.new_cdp_session(self.page)
        except PlaywrightError:
            return False
        try:
            cdp.send("Storage.clearDataForOrigin", {
                "origin": origin,
                "storageTypes": "local_storage,session_storage,indexeddb,websql,cache_storage",
            })
            return True
        except PlaywrightError:
            return False
        finally:
            try:
                cdp.detach()
            except PlaywrightError:
                pass

    def _launch(self, args: list[str], headless: bool = False) -> BrowserContext:
        """保持浏览器沙箱启用，避免触发 --no-sandbox 启动提示。

        profile 被上一次崩溃残留的浏览器进程锁住时，Playwright 只会抛
        「Target page, context or browser has been closed」，用户完全无从下手。
        这里先清掉只属于本程序的残留进程再重试一次。
        """
        try:
            return self._spawn(args, headless)
        except PlaywrightError as exc:
            if not self._kill_stale_browsers():
                raise self._launch_error(exc) from exc
            try:
                return self._spawn(args, headless)
            except PlaywrightError as exc2:
                raise self._launch_error(exc2) from exc2

    def _spawn(self, args: list[str], headless: bool) -> BrowserContext:
        return self.pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            executable_path=self.browser_path,
            headless=headless,
            accept_downloads=True,
            downloads_path=str(config.DOWNLOAD_DIR),
            viewport={"width": 1600, "height": 900},
            args=args,
            # Playwright 默认追加 --enable-automation，会触发「正受到自动
            # 测试软件的控制」信息栏并被瑞数识别；必须显式移除。
            ignore_default_args=["--enable-automation"],
            chromium_sandbox=True,
        )

    def _launch_error(self, exc: Exception) -> RuntimeError:
        # 原始异常必须带出来：外地用户报「启动失败」时，光看这句中文无法判断
        # 是杀软拦截、权限不足还是浏览器版本不兼容。
        detail = str(exc).strip().splitlines()
        detail = detail[0][:300] if detail else type(exc).__name__
        return RuntimeError(
            f"办税浏览器启动失败（{Path(self.browser_path).name}）：{detail}"
            "；请关闭助手打开的浏览器窗口后重试，或选择另一款浏览器"
        )

    def _kill_stale_browsers(self) -> int:
        """结束仍占用本 profile 的残留浏览器进程，返回清理数量。

        只认命令行里带本 profile 绝对路径的进程，用户自己开的浏览器不受影响。
        """
        if os.name != "nt":
            return 0
        marker = str(self.profile_dir).replace("'", "''")
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
            f"Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains('{marker}') }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            return 0
        # 等进程真正退出并放开 profile 锁，否则紧接着重试仍会失败
        lock = self.profile_dir / "lockfile"
        for _ in range(20):
            if not lock.exists():
                break
            time.sleep(0.15)
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass
        return 1

    def _minimize_page(self, page: Page) -> None:
        if not self.silent or page.is_closed():
            return
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            HWND = wintypes.HWND
            for hwnd in browser_windows():
                # 最小化会让 Chromium 暂停渲染；改成移到屏幕外，保持窗口“正常”
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
                user32.SetWindowPos(HWND(hwnd), HWND(0), -3200, 0, 0, 0,
                                    0x0001 | 0x0004 | 0x0010)  # NOSIZE|NOZORDER|NOACTIVATE
            return
        try:
            cdp = page.context.new_cdp_session(page)
            try:
                window = cdp.send("Browser.getWindowForTarget")
                cdp.send("Browser.setWindowBounds", {
                    "windowId": window["windowId"],
                    "bounds": {"left": -3200, "top": 0},
                })
            finally:
                cdp.detach()
        except PlaywrightError:
            # 新开标签可能在导航时被税局立即关闭。
            pass

    def minimize_windows(self) -> None:
        self.silent = True
        if self.context is not None:
            for page in self.context.pages:
                self._minimize_page(page)

    def close(self) -> None:
        for obj, meth in ((self.context, "close"), (self.pw, "stop")):
            try:
                if obj:
                    getattr(obj, meth)()
            except Exception:
                pass
        self.context = None
        self.pw = None

    # -- 登录态 -----------------------------------------------------------
    def restore_state(self) -> int:
        p = self.state_file
        if not p.exists():
            return 0
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            cookies = data.get("cookies") or []
            if cookies:
                self.context.add_cookies(cookies)
                return len(cookies)
        except Exception:
            pass
        return 0

    def save_state(self) -> bool:
        try:
            assert self.context is not None
            self.context.storage_state(path=str(self.state_file))
            return True
        except Exception:
            return False

    def looks_logged_in(self, page: Optional[Page] = None) -> bool:
        if page is not None:
            return self._page_looks_logged_in(page)

        candidates = []
        if self.context is not None:
            try:
                candidates = [p for p in self.context.pages if not p.is_closed()]
            except Exception:
                candidates = []
        if self.page is not None and self.page not in candidates:
            try:
                if not self.page.is_closed():
                    candidates.insert(0, self.page)
            except Exception:
                pass
        if self.page in candidates:
            candidates.remove(self.page)
            candidates.insert(0, self.page)

        for candidate in candidates:
            if self._page_looks_logged_in(candidate):
                self.page = candidate
                self.portal_page = candidate
                return True
        self.portal_page = None
        return False

    @staticmethod
    def _page_looks_logged_in(page: Page) -> bool:
        try:
            url = page.url or ""
            if "tpass." in url or "error=illegal" in url or url.startswith("chrome-error:"):
                return False
            frames = list(page.frames)
        except Exception:
            return False

        visible: set[str] = set()
        labels = (*PORTAL_MENUS, "登录", "退出登录", "发票查询统计", "发票勾选确认",
                  "开票日期", "查询类型", "账户查询", "申报信息查询", "申报日期起")
        for frame in frames:
            try:
                for label in labels:
                    if any(hit.is_visible() for hit in frame.get_by_text(label, exact=True).all()):
                        visible.add(label)
            except Exception:
                continue
        if "登录" in visible and "退出登录" not in visible:
            return False
        return (len(visible.intersection(PORTAL_MENUS)) >= 2
                or {"发票查询统计", "发票勾选确认"} <= visible
                or {"开票日期", "查询类型"} <= visible
                or {"账户查询", "申报信息查询", "申报日期起"} <= visible
                or ("退出登录" in visible and bool(visible.intersection(PORTAL_MENUS))))

    def select_enterprise(self, tax_id: str, seconds: int = 30) -> bool | None:
        """Select the requested taxpayer when login leaves the browser on the enterprise chooser."""
        if not tax_id or self.context is None:
            return None
        chooser = None
        for page in self.context.pages:
            if page.is_closed():
                continue
            for frame in page.frames:
                try:
                    body = frame.locator("body").inner_text(timeout=1500)
                except Exception:
                    continue
                if "选择企业" in body and "统一社会信用代码" in body:
                    chooser = (page, frame)
                    break
            if chooser:
                break
        if not chooser:
            return None

        page, frame = chooser
        try:
            row = frame.locator("tr").filter(has_text=tax_id).first
            if not row.count():
                return False
            enter = row.get_by_text("进入", exact=True).last
            if not enter.count():
                return False
            enter.click(timeout=8000)
        except Exception:
            return False

        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.looks_logged_in():
                return True
            if self.context.pages:
                self.context.pages[-1].wait_for_timeout(500)
        return False

    # -- 门户 -------------------------------------------------------------
    def ensure_portal(self, seconds: int = 20, *, login_ready=None) -> Optional[Page]:
        """确保进入企业业务门户。登录态有效时点「登录」会走 SSO 直接进。"""
        from .helpers import log
        page = self.page
        if page is None:
            return None
        try:
            for p in list(page.context.pages):
                if "error=illegal" in (p.url or ""):
                    p.close()
        except Exception:
            pass
        if page.is_closed():
            page = page.context.pages[0]
            self.page = page

        deadline = time.monotonic() + seconds
        clicked = set()
        while time.monotonic() < deadline:
            if self.looks_logged_in():
                return self.portal_page
            pages = [p for p in page.context.pages if not p.is_closed()]
            if not pages:
                break
            for target in reversed(pages):
                if login_ready is not None and login_ready(target):
                    self.page = target
                    return None
                if target in clicked or "tpass." in (target.url or ""):
                    continue
                for frame in target.frames:
                    try:
                        notice = frame.get_by_text("我知道了", exact=True).first
                        if notice.is_visible():
                            notice.click(timeout=750)
                        login = frame.get_by_text("登录", exact=True).first
                        if login.is_visible():
                            login.click(timeout=1000)
                            clicked.add(target)
                            break
                    except PlaywrightError:
                        continue
            self.page = next((p for p in reversed(pages) if not p.is_closed()), self.page)
            if self.page is None or self.page.is_closed():
                break
            self.page.wait_for_timeout(200)
        log("未能进入企业业务门户（登录态可能已失效）")
        return None
