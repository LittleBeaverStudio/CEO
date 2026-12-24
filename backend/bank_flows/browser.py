"""长驻网银浏览器（CDP 连接）与保活（v1.7.0）。

和「网银流水RPA」同一套做法：一个独立的 Edge 用户目录 + 远程调试端口常驻，
同步任务只是"连上去操作"，用完不关浏览器。两个实际收益：

1. 登录态（cookie、常用设备/信任设备标记）一直在。重开一次就重过一次验证码，
   中行还要过安全控件，代价远大于让一个后台浏览器常驻。
2. 中国银行登录后 15 分钟不向服务器发请求就签退。保活线程每 4 分钟刷新一次
   已登录的网银页即可续期，不必反复输密码。

端口默认 9343（避免与资金助手的 9333、网银流水助手的 9222 冲突）；可用 CEO_BANK_CDP_PORT 覆盖。
浏览器和下载目录都放在 config.get_bank_profile_dir() 下，不写进安装包。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .. import config
from . import BANKS

LOGGER = logging.getLogger(__name__)

PORT = int(os.environ.get("CEO_BANK_CDP_PORT") or 9343)
CDP_URL = f"http://127.0.0.1:{PORT}"
PROFILE_DIR = config.get_bank_profile_dir() / "edge-live"
DOWNLOAD_DIR = config.get_bank_profile_dir() / "downloads"

# v1.8.1：其他银行（北京银行等）改走普通 CDP 启动的 Edge，而不是 Playwright 的
# launch_persistent_context —— 后者默认带 --disable-extensions / --no-sandbox，还会令
# navigator.webdriver=true，既会让银行把浏览器当自动化并反复弹图形验证码，也会让 Edge 顶部
# 出现「您使用的是不受支持的命令行标志」。这里沿用原来的 bank-profile/edge 配置目录，
# 保留既有登录态与已安装扩展，用 9334 端口（避开内置银行的 9333）。
OTHER_PORT = int(os.environ.get("CEO_BANK_OTHER_CDP_PORT") or 9344)
OTHER_CDP_URL = f"http://127.0.0.1:{OTHER_PORT}"
OTHER_PROFILE_DIR = config.get_bank_profile_dir() / "edge"
# v1.8.3：其他银行的浏览器可选 自动（优先 Edge）/ Edge / Chrome / 自定义路径，
# 记住最近一次实际启动的浏览器与配置目录，切换浏览器时先收起旧窗口再启动。
OTHER_META = config.get_bank_profile_dir() / "other-browser.json"
_ACTIVE_OTHER_PROFILE: Path | None = None
_ACTIVE_OTHER_KIND = "edge"
BROWSER_CHOICES = ("", "edge", "chrome", "custom")

# v1.7.4：常驻网银浏览器用的独立 Edge 配置（edge-live）不会继承用户自己 Edge 或
# 网银流水RPA 里装过的扩展。工商银行登录页的密码框依赖 CFCA SecEditCtlAdv.ICBC
# 扩展（ldeoacaiflgllkpappifbdcimcklcfec）：扩展不在时，页面判定「Extension does
# not exist」，密码控件渲染不出来，还会 window.open 跳到 cfcaDriverDownload.html
# 「安全控件下载」页，登录根本走不下去（2026-12-16 21:22 工行任务失败的真因）。
# 做法：把扩展随程序打包，启动浏览器时用 --load-extension 加载。
EXTENSIONS = ("cfca_icbc",)
EXT_LIVE_DIR = config.get_bank_profile_dir() / "extensions"
EXT_MARKER = PROFILE_DIR / ".ceo_bank_extensions"      # 记录当前常驻浏览器加载了哪些扩展


def _extensions_source() -> Path:
    """随包携带的扩展目录：打包后在 _MEIPASS/backend/bank_flows/extensions，源码运行在包内。"""
    if config.is_frozen():
        return config.get_bundle_dir() / "backend" / "bank_flows" / "extensions"
    return Path(__file__).resolve().parent / "extensions"


def _same_tree(left: Path, right: Path) -> bool:
    try:
        a = {p.relative_to(left): p.stat().st_size for p in left.rglob("*") if p.is_file()}
        b = {p.relative_to(right): p.stat().st_size for p in right.rglob("*") if p.is_file()}
        if not a or a != b:
            return False
        return all((left / rel).read_bytes() == (right / rel).read_bytes() for rel in a)
    except OSError:
        return False


def prepare_extensions(log=print) -> list[Path]:
    """把随包扩展摊到 bank-profile/extensions 下，返回要交给 --load-extension 的目录列表。"""
    source = _extensions_source()
    ready: list[Path] = []
    for name in EXTENSIONS:
        src = source / name
        if not (src / "manifest.json").is_file():
            continue
        dst = EXT_LIVE_DIR / name
        try:
            if not _same_tree(src, dst):
                shutil.rmtree(dst, ignore_errors=True)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dst)
            ready.append(dst)
        except OSError as exc:
            LOGGER.info("prepare browser extension %s failed: %s", name, type(exc).__name__)
    return ready


def _marker_text(dirs: list[Path]) -> str:
    return "\n".join(str(d) for d in dirs)


def _browser_extensions_match(dirs: list[Path]) -> bool:
    """常驻浏览器是不是带着当前这批扩展启动的（旧版起的浏览器没有这个标记）。"""
    try:
        return EXT_MARKER.read_text(encoding="utf-8").strip() == _marker_text(dirs).strip()
    except OSError:
        return False


# 保活间隔：中行空闲签退是 15 分钟，4 分钟一次给了足够余量
KEEPALIVE_SECONDS = int(os.environ.get("CEO_BANK_KEEPALIVE_SECONDS") or 240)
EXPIRE_TEXTS = ("会话超时", "登录超时", "长时间未操作")

# 有同步任务在跑时保活要让路：页面被刷新会把正在点的按钮刷没
BUSY = threading.Event()


class BrowserError(RuntimeError):
    pass


def _alive(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(CDP_URL + "/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _browser_roots() -> list[Path]:
    roots: list[Path] = []
    for var, default in (("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                         ("PROGRAMFILES", r"C:\Program Files"),
                         ("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))):
        value = os.environ.get(var) or default
        if value:
            path = Path(value)
            if path not in roots:
                roots.append(path)
    return roots


def _registered_browser(executable: str) -> Path | None:
    """从 Windows 注册表 App Paths 找浏览器（Chrome/Edge 装在非默认盘也能找到）。"""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ | view) as key:
                    value, kind = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                raw = str(value).strip().strip('"')
                path = Path(os.path.expandvars(raw))
                if path.is_file() and path.name.lower() == executable.lower():
                    return path
    return None


def find_browser(preferred: str = "", browser_path: str = "") -> tuple[Path, str]:
    """解析网银浏览器：返回 (exe 路径, kind)，kind 为 edge / chrome / custom。

    preferred 空字符串表示自动选择（优先 Edge，其次 Chrome）；custom 时必须给 browser_path。
    找不到时抛出带可操作提示的 BrowserError，而不是让同步任务莫名没有窗口。
    """
    pref = (preferred or "").strip().lower()
    if pref not in BROWSER_CHOICES:
        raise BrowserError("不支持的网银浏览器选项，请重新选择。")
    if pref == "custom":
        raw = (browser_path or "").strip().strip('"')
        if not raw:
            raise BrowserError("已选择「自定义路径」，请填写浏览器 exe 的完整路径（例如 chrome.exe / msedge.exe / 360chrome.exe）。")
        path = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not path.is_absolute():
            located = shutil.which(raw)
            if located:
                path = Path(located)
        if not path.is_file():
            raise BrowserError(f"指定的浏览器不存在：{path}。请检查路径是否填对，或改选「自动选择 / Edge / Chrome」。")
        if path.suffix.lower() != ".exe":
            raise BrowserError(f"自定义浏览器需要指向 .exe 可执行文件：{path.name}")
        return path, "custom"
    kinds = ["edge", "chrome"] if not pref else [pref]
    for kind in kinds:
        executable = "msedge.exe" if kind == "edge" else "chrome.exe"
        registered = _registered_browser(executable)
        if registered:
            return registered, kind
        located = shutil.which(executable)
        if located:
            return Path(located), kind
        rel = (Path("Microsoft") / "Edge" / "Application" / "msedge.exe" if kind == "edge"
               else Path("Google") / "Chrome" / "Application" / "chrome.exe")
        for root in _browser_roots():
            path = root / rel
            if path.is_file():
                return path, kind
    if pref:
        name = "Microsoft Edge" if pref == "edge" else "Google Chrome"
        raise BrowserError(
            f"没有找到 {name}。请在「网银浏览器」改选「自动选择」，或选「自定义路径」"
            "指定本机浏览器 exe 的位置（360、QQ 等 Chromium 内核浏览器也可以试）。"
        )
    raise BrowserError(
        "没有找到 Microsoft Edge 或 Google Chrome。请安装其中一个；"
        "如果本机用的是 360、QQ 等 Chromium 内核浏览器，请在「网银浏览器」选「自定义路径」"
        "并填写它的 exe 完整路径。"
    )


def browser_exe() -> Path | None:
    """本机可用的 Edge / Chrome 可执行文件（自动优先 Edge，其次 Chrome）。"""
    try:
        return find_browser()[0]
    except BrowserError:
        return None


def launch(log=print, extensions: list[Path] | None = None) -> None:
    """启动常驻浏览器（已有则直接返回）。"""
    if _alive():
        return
    exe = browser_exe()
    if not exe:
        raise BrowserError("没找到 Edge 或 Chrome。请先安装其中一个，再点同步。")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    dirs = list(extensions or [])
    flags = [
        str(exe),
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--disable-popup-blocking",
        "--window-size=1440,900",
        # v1.8.1：Edge 对 --load-extension 会弹「您使用的是不受支持的命令行标志」提示条；
        # --test-type 让 Chromium 不再显示这条警告，不改变页面渲染与扩展能力。
        "--test-type",
    ]
    for directory in dirs:
        flags.append(f"--load-extension={directory}")
    creation = 0
    if os.name == "nt":
        creation = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    log("正在启动网银浏览器…")
    subprocess.Popen(flags, creationflags=creation, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 45
    while time.time() < deadline:
        if _alive():
            try:
                EXT_MARKER.write_text(_marker_text(dirs), encoding="utf-8")
            except OSError:
                pass
            log("网银浏览器已就绪（登录状态会一直保留）")
            return
        time.sleep(0.6)
    raise BrowserError("网银浏览器没有起来。请确认没有其他程序占用调试端口，或手动关掉残留的网银窗口后重试。")


def _close_cdp_url(cdp_url: str, seconds: float = 4.0) -> None:
    """在辅助线程里向指定调试端口的浏览器发 Browser.close（超时由调用方兜底）。"""
    import threading

    done = threading.Event()

    def worker() -> None:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                old = playwright.chromium.connect_over_cdp(
                    cdp_url, timeout=max(1000, int(seconds * 1000)))
                old.new_browser_cdp_session().send("Browser.close")
        except Exception:
            LOGGER.info("close cdp browser failed", exc_info=True)
        finally:
            done.set()

    threading.Thread(target=worker, name="bank-browser-close", daemon=True).start()
    done.wait(seconds)


def _close_via_cdp(seconds: float = 4.0) -> None:
    """在辅助线程里用一条新的 CDP 连接发 Browser.close，最多等 seconds 秒。

    v1.7.7：以前直接在同步 Playwright 连接上 send("Browser.close")，连接半死时这个调用
    会一直阻塞——2026-12-18 14:22 的成都银行任务就卡在「关闭网银浏览器」这一步，失败
    状态一直落不了盘（直到用户点「结束本次同步」被 taskkill）。现在关浏览器一律带超时，
    超时就走 kill_browser() 强杀兜底。
    """
    _close_cdp_url(CDP_URL, seconds)


def _kill_profile_browser(profile_dir: Path, timeout: float = 15.0) -> bool:
    """结束命令行里带指定 --user-data-dir 的浏览器进程（支持 Edge/Chrome/自定义 Chromium，不碰用户自己的浏览器）。"""
    profile = str(profile_dir).replace("'", "''")
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Name -ne 'powershell.exe' -and $_.Name -ne 'pwsh.exe' -and $_.CommandLine -like '*--user-data-dir=" + profile + "*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            LOGGER.info("kill bank browser failed", exc_info=True)
    return True


def kill_browser(timeout: float = 15.0) -> bool:
    """强杀兜底：只杀 --user-data-dir 指向本助手网银配置的 msedge，不碰用户自己的 Edge。"""
    if not _alive():
        return True
    _kill_profile_browser(PROFILE_DIR, timeout=timeout)
    deadline = time.time() + 5
    while time.time() < deadline and _alive():
        time.sleep(0.25)
    return not _alive()


def alive() -> bool:
    """常驻网银浏览器是否还开着（只看调试端口）。"""
    return _alive()


def shutdown_browser(wait: float = 10.0) -> bool:
    """关掉常驻网银浏览器（v1.7.6：自动入账完成后由主进程收尾调用；v1.7.7：带超时 + 强杀兜底）。

    只是退出浏览器进程；登录态 / 常用设备标记存在 edge-live 持久化目录里，下次启动仍在。
    返回浏览器是否已关闭。
    """
    if not _alive():
        return True
    _close_via_cdp(4.0)
    deadline = time.time() + wait
    while time.time() < deadline and _alive():
        time.sleep(0.3)
    if _alive():
        LOGGER.info("bank browser still alive after graceful close, killing")
        kill_browser()
    return not _alive()


# v1.7.5：--load-extension 装进来的未打包扩展，在没开「开发人员模式」的 Edge 配置里会被
# 直接停用（disable_reasons=16777216，DISABLE_UNSUPPORTED_DEVELOPER_EXTENSION，Chromium 138 起）。
# 文件明明在（marker 也对），可 service worker 不跑，工行登录页仍判定「Extension does not exist」
# 跳 CFCA 控件下载页——这就是 v1.7.4 装完还是失败的原因（RPA 的配置里扩展是商店正常安装的
# location=1，没有这个问题）。做法：连上浏览器后若扩展没在跑，就开一下 edge://extensions
# 把「开发人员模式」拨开——该开关一开扩展会被自动启用并写进配置，之后每次启动都有效。
EXT_IDS = {"cfca_icbc": "ldeoacaiflgllkpappifbdcimcklcfec"}
EXT_CARD_NAME = "CFCA"


def _extension_worker_running(browser) -> bool:
    """扩展的 service worker 正在跑 = 扩展确实启用（最快的判断）。"""
    ids = tuple(EXT_IDS.values())
    try:
        cdp = browser.new_browser_cdp_session()
        infos = cdp.send("Target.getTargets").get("targetInfos") or []
    except Exception:
        return False
    return any(t.get("type") == "service_worker" and any(eid in (t.get("url") or "") for eid in ids)
               for t in infos)


def _prefs_extension_enabled(profile_dir: Path | None = None) -> bool | None:
    """读指定 Edge 配置的 Secure Preferences：扩展条目存在且没记 disable_reasons → 启用。
    条目不存在返回 None（让调用方去扩展页看一眼）。"""
    ids = tuple(EXT_IDS.values())
    try:
        data = json.loads((Path(profile_dir or PROFILE_DIR) / "Default" / "Secure Preferences").read_text(encoding="utf-8"))
        settings = (data.get("extensions") or {}).get("settings") or {}
        found = False
        for eid in ids:
            entry = settings.get(eid)
            if not entry:
                continue
            found = True
            if entry.get("disable_reasons"):
                return False
        return True if found else None
    except Exception:
        return None


# edge://extensions 是 Edge 自己的 WebUI（<root-app> + 一层层 Shadow DOM），
# 开关和扩展卡片都得递归穿透 shadowRoot 才找得到。下面两段脚本都依赖 window.__fundDeep。
_EXT_PAGE_READ = r"""
() => {
  window.__fundDeep = window.__fundDeep || function (root, tag, acc) {
    acc = acc || [];
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName.toLowerCase() === tag) acc.push(el);
      if (el.shadowRoot) window.__fundDeep(el.shadowRoot, tag, acc);
    }
    return acc;
  };
  const app = document.querySelector('root-app');
  const sr = app && app.shadowRoot;
  if (!sr) return null;
  const dev = window.__fundDeep(sr, 'developer-mode-switch')[0];
  const cards = window.__fundDeep(sr, 'extension-card');
  if (!dev) return null;
  const devSw = dev.shadowRoot ? dev.shadowRoot.querySelector('fluent-switch') : null;
  return {
    dev: devSw ? !!devSw.checked : false,
    cards: cards.map((c, index) => {
      const sw = c.shadowRoot ? c.shadowRoot.querySelector('fluent-switch') : null;
      const name = ((c.shadowRoot ? c.shadowRoot.textContent : c.textContent) || '').replace(/\s+/g, ' ').trim();
      return {index, name: name.slice(0, 120), checked: sw ? !!sw.checked : null};
    }),
  };
}
"""

_EXT_SWITCH_CLICK = r"""
([dev, keyword, cardIndex]) => {
  const app = document.querySelector('root-app');
  const sr = app && app.shadowRoot;
  if (!sr || !window.__fundDeep) return false;
  if (dev) {
    const box = window.__fundDeep(sr, 'developer-mode-switch')[0];
    const sw = box && box.shadowRoot ? box.shadowRoot.querySelector('fluent-switch') : null;
    if (!sw || sw.checked) return false;
    sw.click();
    return true;
  }
  const cards = window.__fundDeep(sr, 'extension-card');
  const card = (typeof cardIndex === 'number' && cardIndex >= 0) ? cards[cardIndex]
    : cards.find(c => ((c.shadowRoot ? c.shadowRoot.textContent : c.textContent) || '').includes(keyword));
  const sw = card && card.shadowRoot ? card.shadowRoot.querySelector('fluent-switch') : null;
  if (!sw || sw.checked) return false;
  sw.click();
  return true;
}
"""


def _ext_page_state(page):
    try:
        return page.evaluate(_EXT_PAGE_READ)
    except Exception:
        return None


def _click_ext_switch(page, dev: bool, keyword: str = "", card_index: int | None = None) -> bool:
    try:
        return bool(page.evaluate(_EXT_SWITCH_CLICK, [dev, keyword, card_index]))
    except Exception:
        return False


def _wait_extension_worker(browser, timeout: float = 8.0) -> bool:
    """等扩展的 service worker 真的跑起来（扩展启用后一般几十毫秒，慢的时候要几秒）。"""
    deadline = time.time() + timeout
    while True:
        if _extension_worker_running(browser):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.3)


def _prefs_dev_mode_enabled(profile_dir: Path | None = None) -> bool | None:
    """Secure Preferences 里 extensions.ui.developer_mode 是否打开（读不到返回 None）。"""
    try:
        data = json.loads((Path(profile_dir or PROFILE_DIR) / "Default" / "Secure Preferences").read_text(encoding="utf-8"))
        return bool(((data.get("extensions") or {}).get("ui") or {}).get("developer_mode"))
    except Exception:
        return None


# 可能属于银行 UKey / 密码控件 / 网银助手的扩展卡片关键字（启用时只动这些，不碰迅雷等无关扩展）
BANK_CARD_RE = re.compile(
    r"CFCA|SecEdit|ICBC|工商银行|工行|网银|UKey|USB\s*Key|安全控件|密码控件|网银助手|银行|"
    r"捷德|飞天|握奇|天地融|文鼎创|融安|天诚", re.I)


def _enable_bank_cards(page, state: dict, log=print) -> tuple[dict, bool]:
    """把扩展页里属于银行/网银助手的停用卡片打开；返回 (最新状态, 是否点过开关)。"""
    changed = False
    current = state
    for pass_no in range(2):
        cards = current.get("cards") or []
        targets = [c for c in cards
                   if c.get("checked") is False and BANK_CARD_RE.search(c.get("name") or "")]
        if not targets:
            break
        clicked = False
        for card in targets:
            if _click_ext_switch(page, dev=False, card_index=card.get("index")):
                clicked = changed = True
                log(f"已自动启用银行扩展：{card.get('name', '')[:40]}")
        if not clicked:
            break
        page.wait_for_timeout(900)
        current = _ext_page_state(page) or current
    return current, changed


def ensure_extensions_enabled(browser, log=print) -> bool:
    """确认随包扩展真的启用；没启用就开 edge://extensions 把开发人员模式拨开。

    v1.7.7：不再「看到开关变绿就收工」。2026-12-18 14:24 工行任务日志说「已启用网银安全
    控件扩展」，登录页却照样跳到了 CFCA 控件下载页——扩展当时并没有真正起作用。现在以
    「CDP 能看到扩展的 service worker 在跑」为准：拨完开关等它起来，并等磁盘上的
    Secure Preferences 真的写成启用状态；都不成立就返回 False，由 ensure() 重启浏览器兜底。

    v1.8.0：Edge 159 上出现过「启动瞬间 service worker 在跑 → 误判已启用 → 随后被停用
    （disable_reasons=16777216，developer_mode 又变回 false）」的竞态，结果工行密码框
    又无法录入。改为以 Secure Preferences 里 developer_mode && 扩展启用 为准：
    只有落盘状态确实启用才直接返回 True；否则一律去扩展页确认/拨开关，并等到配置真正落盘。
    """
    if not EXTENSIONS:
        return True
    ctx = context_of(browser)
    page = None
    try:
        page = ctx.new_page()
        page.goto("edge://extensions/", timeout=20000)
        state = None
        for _ in range(40):          # 扩展页异步渲染，最多等 16 秒
            page.wait_for_timeout(400)
            state = _ext_page_state(page)
            if state:
                break
        if not state:
            LOGGER.info("extensions page did not render")
            return False
        card = next((c for c in state["cards"] if EXT_CARD_NAME in c["name"]), None)
        changed = False
        if not state["dev"] and _click_ext_switch(page, dev=True):
            changed = True
            page.wait_for_timeout(1200)
            state = _ext_page_state(page) or state
            card = next((c for c in state["cards"] if EXT_CARD_NAME in c["name"]), None)
        if card and not card["checked"] and _click_ext_switch(page, dev=False, keyword=EXT_CARD_NAME):
            changed = True
            page.wait_for_timeout(1200)
            state = _ext_page_state(page) or state
            card = next((c for c in state["cards"] if EXT_CARD_NAME in c["name"]), None)
        # v1.8.1：同一配置里如果还装了工行新版扩展 / UKey 扩展（本次实测扩展页有一张
        # 「1.0.3.0 ICBC new edge extension」是关闭的），一并自动打开，用户不用去手动设置。
        state, more = _enable_bank_cards(page, state, log)
        changed = changed or more
        working = _wait_extension_worker(browser, 8.0)
        # 等磁盘配置落盘（Edge 改 Secure Preferences 有延迟；没落盘的话下次重启又回到未启用）。
        # 不管 worker 是否已经在跑都等满：上次就是 worker 瞬时为真提前返回，随后扩展被停用。
        persisted = False
        deadline = time.time() + 8
        while True:
            if _prefs_dev_mode_enabled() is True and _prefs_extension_enabled() is True:
                persisted = True
                break
            if time.time() >= deadline:
                break
            time.sleep(0.4)
        ok = persisted
        LOGGER.info("extension ensure: changed=%s dev=%s card=%s working=%s persisted=%s",
                    changed, state.get("dev") if state else None,
                    card.get("checked") if card else None, working, persisted)
        if ok and changed:
            log("已启用网银安全控件扩展（打开开发人员模式）")
            for other in context_of(browser).pages:      # 已经打开的工行页面要刷新才认扩展
                try:
                    if "icbc.com.cn" in (other.url or ""):
                        other.reload(wait_until="domcontentloaded", timeout=20000)
                except Exception:
                    pass
        elif not ok:
            log("网银安全控件扩展没有生效（工行登录页可能跳到控件下载页），将重启网银浏览器重试")
        return ok
    except Exception as exc:
        LOGGER.info("ensure_extensions_enabled failed: %s", type(exc).__name__)
        return False
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def _set_download_dir(browser, target: Path) -> None:
    try:
        cdp = browser.new_browser_cdp_session()
        cdp.send("Browser.setDownloadBehavior",
                 {"behavior": "allow", "downloadPath": str(target), "eventsEnabled": True})
    except Exception:
        LOGGER.info("setDownloadBehavior failed", exc_info=True)


def ensure(playwright, download_dir: Path | None = None, log=print):
    """连上常驻浏览器，并把下载目录固定到本次任务的 files 目录。

    v1.7.4：浏览器若是在扩展随包之前启动的（没有扩展标记），先关掉重开一次，
    否则工行登录页会因为缺 CFCA 安全控件扩展跳到「控件下载」页。
    v1.7.5：连上以后还要确认扩展真的启用（开发人员模式没开时 --load-extension 会被停用）。
    v1.7.7：启用后按 service worker 验证；验证不过就把浏览器重启一次（开发人员模式已经
    写进配置的话，重启后扩展随启动加载）再验一次，结果写进运行日志。
    """
    extensions = prepare_extensions(log)
    if _alive() and extensions and not _browser_extensions_match(extensions):
        log("网银浏览器缺少安全控件扩展，正在重新打开…")
        _close_via_cdp(4.0)
        deadline = time.time() + 12
        while time.time() < deadline and _alive():
            time.sleep(0.3)
        if _alive():
            kill_browser()
    launch(log, extensions)
    try:
        browser = playwright.chromium.connect_over_cdp(CDP_URL, timeout=20000)
    except Exception as exc:
        raise BrowserError("无法连接网银浏览器，请重试一次。") from exc
    target = Path(download_dir) if download_dir else DOWNLOAD_DIR
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        target = DOWNLOAD_DIR
    _set_download_dir(browser, target)
    try:
        extension_ok = ensure_extensions_enabled(browser, log)
    except Exception:
        LOGGER.info("ensure_extensions_enabled failed", exc_info=True)
        extension_ok = False
    if extensions and not extension_ok:
        log("正在重启网银浏览器，让安全控件扩展随启动加载…")
        try:
            _close_via_cdp(4.0)
        except Exception:
            pass
        deadline = time.time() + 10
        while time.time() < deadline and _alive():
            time.sleep(0.3)
        if _alive():
            kill_browser()
        try:
            launch(log, extensions)
            browser = playwright.chromium.connect_over_cdp(CDP_URL, timeout=20000)
            _set_download_dir(browser, target)
            extension_ok = ensure_extensions_enabled(browser, log)
        except Exception:
            LOGGER.info("restart browser for extension failed", exc_info=True)
    if extensions:
        log("网银安全控件扩展已就绪" if extension_ok else
            "网银安全控件扩展未能启用：工商银行登录页可能会跳到控件下载页")
    return browser


def ensure_bank_extensions(browser, profile_dir: Path, log=print) -> bool:
    """其他银行专用配置：同步时自动打开开发人员模式，并把已安装的银行/网银助手扩展启用。

    返回是否确认开发人员模式已落盘。没有扩展也不报错，保证登录和取数流程不被阻断。
    """
    ctx = context_of(browser)
    page = None
    try:
        page = ctx.new_page()
        extensions_url = "edge://extensions/" if _ACTIVE_OTHER_KIND == "edge" else "chrome://extensions/"
        page.goto(extensions_url, timeout=20000)
        state = None
        for _ in range(30):
            page.wait_for_timeout(400)
            state = _ext_page_state(page)
            if state:
                break
        if not state:
            return _prefs_dev_mode_enabled(profile_dir) is True
        changed = False
        if not state.get("dev") and _click_ext_switch(page, dev=True):
            changed = True
            page.wait_for_timeout(1000)
            state = _ext_page_state(page) or state
        state, more = _enable_bank_cards(page, state, log)
        changed = changed or more
        persisted = False
        deadline = time.time() + 8
        while True:
            if _prefs_dev_mode_enabled(profile_dir) is True:
                persisted = True
                break
            if time.time() >= deadline:
                break
            time.sleep(0.4)
        if persisted and changed:
            log("已自动启用银行网银扩展（开发人员模式与银行扩展）")
        return persisted
    except Exception:
        LOGGER.info("ensure_bank_extensions failed", exc_info=True)
        return False
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def _url_alive(cdp_url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(cdp_url + "/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def other_alive(timeout: float = 1.5) -> bool:
    return _url_alive(OTHER_CDP_URL, timeout)


def _remove_profile_extension(profile_dir: Path, ext_id: str) -> None:
    """从指定 Edge 配置移除一个已安装扩展（只用于其他银行配置，清掉系统级 ICBC 扩展残留）。"""
    base = Path(profile_dir) / "Default"
    for sub in ("Extensions", "Local Extension Settings", "Sync Extension Settings"):
        try:
            shutil.rmtree(base / sub / ext_id, ignore_errors=True)
        except OSError:
            pass
    for filename in ("Secure Preferences", "Preferences"):
        prefs = base / filename
        if not prefs.exists():
            continue
        try:
            data = json.loads(prefs.read_text(encoding="utf-8"))
            settings = ((data.get("extensions") or {}).get("settings") or {})
            changed = False
            if ext_id in settings:
                settings.pop(ext_id, None)
                changed = True
            if changed:
                tmp = prefs.with_name(prefs.name + ".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(prefs)
        except Exception:
            LOGGER.info("remove extension %s from %s failed", ext_id, filename, exc_info=True)


def _same_path(left, right) -> bool:
    if not left or not right:
        return False
    try:
        return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))
    except Exception:
        return False


def _other_profile_for(kind: str, exe: Path) -> Path:
    """其他银行浏览器配置目录：Edge 沿用旧目录；Chrome/自定义浏览器用独立目录，避免配置冲突。"""
    if kind == "edge":
        return OTHER_PROFILE_DIR
    if kind == "chrome":
        return OTHER_PROFILE_DIR.with_name(OTHER_PROFILE_DIR.name + "-chrome")
    digest = hashlib.sha1(os.path.normcase(os.path.abspath(str(exe))).encode("utf-8")).hexdigest()[:8]
    return OTHER_PROFILE_DIR.with_name(f"{OTHER_PROFILE_DIR.name}-custom-{digest}")


def _read_browser_meta(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_browser_meta(path: Path, exe: Path, kind: str, profile: Path) -> None:
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps({"exe": str(exe), "kind": kind, "profile": str(profile)}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(target)
    except OSError:
        LOGGER.info("write browser meta failed", exc_info=True)


def ensure_other(playwright, download_dir: Path | None = None, log=print,
                 browser: str = "", browser_path: str = ""):
    """启动/连接其他银行用的普通 Chromium 浏览器（CDP，不用 Playwright 自动化启动参数）。

    v1.8.3：默认自动优先 Edge、没有 Edge 用 Chrome；也可显式选 Edge / Chrome /
    自定义路径（360、QQ 等 Chromium 内核浏览器）。找不到浏览器时给出明确原因，
    不再只报“无法启动网银浏览器”。
    """
    exe, kind = find_browser(browser, browser_path)
    profile_dir = _other_profile_for(kind, exe)
    global _ACTIVE_OTHER_PROFILE, _ACTIVE_OTHER_KIND
    _ACTIVE_OTHER_PROFILE = profile_dir
    _ACTIVE_OTHER_KIND = kind
    profile_dir.mkdir(parents=True, exist_ok=True)
    meta = _read_browser_meta(OTHER_META)
    # 已有实例：浏览器和配置目录都匹配才复用；否则先收起旧浏览器再启动新选的。
    if other_alive():
        matched = ((meta and _same_path(meta.get("exe"), exe) and _same_path(meta.get("profile"), profile_dir))
                   or (not meta and kind == "edge" and _same_path(profile_dir, OTHER_PROFILE_DIR)))
        if not matched:
            old_profile = Path(meta["profile"]) if meta.get("profile") else OTHER_PROFILE_DIR
            _close_cdp_url(OTHER_CDP_URL, 4.0)
            deadline = time.time() + 8
            while time.time() < deadline and other_alive():
                time.sleep(0.25)
            if other_alive():
                _kill_profile_browser(old_profile, timeout=12.0)
                deadline = time.time() + 4
                while time.time() < deadline and other_alive():
                    time.sleep(0.25)
    if not other_alive():
        # v1.8.2：系统里装了工行网银助手时会往注册表写 Edge 外部扩展（中国工商银行密码扩展），
        # 普通 Edge 启动会把它自动装进任何配置并弹「扩展已添加」——北京银行并不需要它，还会吓到用户。
        # 这里用 --disable-external-extensions 禁止自动安装，并清掉以前已经装进去的残留。
        if kind == "edge":
            _remove_profile_extension(profile_dir, "lkcpjhiihlemmaffnfhkmdhncpdpidgd")
        flags = [
            str(exe),
            f"--remote-debugging-port={OTHER_PORT}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate",
            "--disable-popup-blocking",
            "--window-size=1440,900",
            "--test-type",
            "--disable-external-extensions",
        ]
        log(f"正在启动网银浏览器（{exe.name}）…")
        creation = 0
        if os.name == "nt":
            creation = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(flags, creationflags=creation, close_fds=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 45
        while time.time() < deadline:
            if other_alive():
                break
            time.sleep(0.5)
        if not other_alive():
            raise BrowserError(
                f"网银浏览器没有起来（{exe.name}）。请确认这个浏览器能正常打开、没有其他程序占用调试端口，"
                "或换选其他浏览器/关闭残留的网银窗口后重试。"
            )
    _write_browser_meta(OTHER_META, exe, kind, profile_dir)
    try:
        browser_conn = playwright.chromium.connect_over_cdp(OTHER_CDP_URL, timeout=20000)
    except Exception as exc:
        raise BrowserError("无法连接网银浏览器，请重试一次。") from exc
    target = Path(download_dir) if download_dir else DOWNLOAD_DIR
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        target = DOWNLOAD_DIR
    _set_download_dir(browser_conn, target)
    try:
        if ensure_bank_extensions(browser_conn, profile_dir, log):
            log("网银浏览器已就绪（已检查银行扩展启用状态）")
    except Exception:
        LOGGER.info("ensure_bank_extensions outer failed", exc_info=True)
    return browser_conn


def shutdown_other(wait: float = 10.0) -> bool:
    """关闭其他银行专用 CDP 浏览器；关不掉按实际配置目录强杀兜底。"""
    if not other_alive():
        return True
    _close_cdp_url(OTHER_CDP_URL, min(4.0, wait))
    deadline = time.time() + max(0.2, wait - 4.0)
    while time.time() < deadline and other_alive():
        time.sleep(0.25)
    if other_alive():
        meta = _read_browser_meta(OTHER_META)
        profile = (_ACTIVE_OTHER_PROFILE or (Path(meta["profile"]) if meta.get("profile") else None)
                   or OTHER_PROFILE_DIR)
        _kill_profile_browser(profile, timeout=15.0)
        deadline = time.time() + 5
        while time.time() < deadline and other_alive():
            time.sleep(0.25)
    return not other_alive()


def context_of(browser):
    if browser.contexts:
        return browser.contexts[0]
    return browser.new_context()


def open_portal(browser, url: str, keyword: str, log=print):
    """挑/开一个网银标签页，尽量复用已有登录中的那个。"""
    ctx = context_of(browser)
    same = [page for page in ctx.pages if keyword in (page.url or "")]
    if same:
        page = same[-1]
        page.bring_to_front()
        return page
    blanks = [page for page in ctx.pages if (page.url or "") in ("about:blank", "")]
    page = blanks[0] if blanks else ctx.new_page()
    try:
        page.goto(url, wait_until="commit", timeout=30000)
    except Exception as exc:
        # 银行首页有重定向/埋点，ERR_ABORTED 很常见，只要域名对就当成功
        if keyword not in (page.url or ""):
            raise BrowserError(f"网银页面没打开：{str(exc)[:80]}") from exc
    page.bring_to_front()
    return page


# ---------------------------------------------------------------- 保活
def _looks_expired(page) -> bool:
    try:
        text = page.locator("body").inner_text(timeout=2500)
    except Exception:
        return False
    return any(key in text for key in EXPIRE_TEXTS)


def _job_running() -> bool:
    try:
        from .. import bank_job

        return bool(bank_job.current_job_id())
    except Exception:
        return False


def tick(log=print) -> str:
    """刷新一次已登录的网银页。返回动作说明，供日志排查用。"""
    if BUSY.is_set() or _job_running():
        return "busy"
    if not _alive():
        return "no-browser"
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(CDP_URL, timeout=4000)
        except Exception:
            return "no-browser"
        for code, module in BANKS.items():
            pages = [page for ctx in browser.contexts for page in ctx.pages
                     if module.URL_KEYWORD in (page.url or "")]
            if not pages:
                continue
            page = pages[-1]
            if not (module.is_logged_in(page) and not _looks_expired(page)):
                continue      # 没登录就不用刷，别把登录页刷成验证码
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1200)
                log(f"{module.BANK_NAME} 保活刷新完成")
            except Exception as exc:
                LOGGER.info("keepalive reload failed: %s", type(exc).__name__)
    return "ok"


class Keepalive(threading.Thread):
    """主进程里的保活线程：每 4 分钟检查一次，浏览器没开就什么都不做。"""

    def __init__(self, interval: int = KEEPALIVE_SECONDS) -> None:
        super().__init__(daemon=True, name="bank-keepalive")
        self.interval = max(60, interval)

    def run(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                if _alive():
                    tick(log=lambda msg: LOGGER.info(msg))
            except Exception:
                LOGGER.debug("keepalive tick failed", exc_info=True)


_keepalive_started = False


def start_keepalive() -> None:
    global _keepalive_started
    if _keepalive_started:
        return
    _keepalive_started = True
    Keepalive().start()
    LOGGER.info("bank keepalive started (every %ss)", KEEPALIVE_SECONDS)