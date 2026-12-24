"""电子税务局导出任务（北京站实测路径 + 无人值守友好）。

实测路径（登录后首页）：
  发票业务 → 发票查询统计 → 全量发票查询
  查询类型：开具发票 / 取得发票
  开票日期（起）/（止）→ 查询
  【明细 Excel】导出 → 导出全部
  【原件】20条/页改100条/页 → 表头全选 → 下载 → 下载选中 →
          文件下载类型弹窗「全选」(PDF/OFD/XML) → 确认；多页重复全选+下载

关键实现点：
- 日期是受控组件：必须真实键盘输入（fill_dates_real），JS 赋值会被组件状态回写。
- 下载走 download 事件捕获（install_download_capture），不依赖 downloads_path。
- 导出后要识别税局的异步提示（"任务已提交""请到批量导入导出进度查询"）。
- 无人值守：日期从 --from/--to 读，AUTO 模式不阻塞 input。
"""
from __future__ import annotations

import hashlib
import re
import shutil
import sys
import time
import zipfile
from calendar import monthrange
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, Frame, Page, Request, TimeoutError as PlaywrightTimeout, expect

from . import config
from .filing_versions import filing_version
from .helpers import (AUTO_MODE, _month_input, activate_tab, archive, captured_downloads,
                      click_button, click_first_of, click_text, human_error, month_value,
                      confirm, diagnose, dump_snapshot, fill_dates_js,
                      fill_dates_real, log, manual_step,
                      page_text, pick_dates_from_panel, pick_month, robust_click,
                      select_by_item_label,
                      snapshot_download_dir, snapshot_system_downloads,
                      expand_xml_zips, prefer_named, report, sniff_extension, wait_any_download)
from .sheet_names import resolve_sheet_name

_EXT_BY_FMT = {"PDF": ".pdf", "OFD": ".ofd", "XML": ".xml"}
_ACCEPT_BY_FMT = {"PDF": {".pdf"}, "OFD": {".ofd"}, "XML": {".xml", ".zip"}}


# ---------------------------------------------------------------------------
# 查询范围：优先命令行 --from/--to，其次环境变量，最后默认近一年
# ---------------------------------------------------------------------------
def _range_from_argv() -> tuple[str, str] | None:
    argv = sys.argv
    try:
        if "--from" in argv and "--to" in argv:
            return argv[argv.index("--from") + 1], argv[argv.index("--to") + 1]
    except (IndexError, ValueError):
        pass
    return None


MAX_SPAN_DAYS = 365   # 税局限制「间隔一年」：间隔 364 天（含首尾 365 天）可一次查完自然年


def _clamp_range(d1: str, d2: str) -> tuple[str, str]:
    """电子税务局硬限制：开票日期跨度不能超过 366 天，超出则把起始日往后推。"""
    try:
        a = date.fromisoformat(d1)
        b = date.fromisoformat(d2)
    except ValueError:
        return d1, d2
    if a > b:
        a, b = b, a
    if (b - a).days > MAX_SPAN_DAYS - 1:
        a = b - timedelta(days=MAX_SPAN_DAYS - 1)
        log(f"日期跨度超一年，起始日自动调整为 {a.isoformat()}")
    return a.isoformat(), b.isoformat()


def _default_year_range() -> tuple[str, str]:
    today = date.today()
    start = today - timedelta(days=MAX_SPAN_DAYS - 1)
    return (start.isoformat(), today.isoformat())


_RUNTIME_RANGE: tuple[str, str] | None = None


def set_range_override(d1: str, d2: str) -> tuple[str, str]:
    """由调用方（助手界面/子进程入口）设定查询区间，优先于命令行与默认值。"""
    global _RUNTIME_RANGE
    _RUNTIME_RANGE = tuple(sorted((date.fromisoformat(d1).isoformat(), date.fromisoformat(d2).isoformat())))
    log(f"查询区间已设定：{_RUNTIME_RANGE[0]} 至 {_RUNTIME_RANGE[1]}")
    return _RUNTIME_RANGE


def _ask_range() -> tuple[str, str]:
    if _RUNTIME_RANGE:
        return _RUNTIME_RANGE
    fixed = _range_from_argv()
    if fixed:
        fixed = _clamp_range(fixed[0], fixed[1])
        log(f"使用命令行范围：{fixed[0]} 至 {fixed[1]}")
        return fixed
    d1, d2 = _default_year_range()
    log(f"查询范围默认：{d1} 至 {d2}（电子税务局一次只能查一年，程序留 2 天余量）")
    if AUTO_MODE:
        return d1, d2
    try:
        raw = input("输入起止日期（YYYY-MM-DD,YYYY-MM-DD，回车用默认）: ").strip()
        if raw:
            parts = [p.strip() for p in re.split(r"[,，、\s]+", raw) if p.strip()]
            if len(parts) == 2:
                parts = list(_clamp_range(parts[0], parts[1]))
                log(f"使用指定范围：{parts[0]} 至 {parts[1]}")
                return parts[0], parts[1]
            log(f"日期格式未识别（识别到 {len(parts)} 段），使用默认范围。")
    except EOFError:
        pass
    return d1, d2


def _read_query_dates(page: Page, label: str = "开票日期") -> list[str]:
    """回读「起／止」两个日期框（统一成 YYYY-MM-DD），读不到时返回空表。"""
    values = []
    for loc in _query_date_controls(page, label):
        try:
            values.append(loc.input_value(timeout=1500).strip()
                          .replace("/", "-").replace(".", "-"))
        except PlaywrightError:
            return []
    return values


def _query_dates_are(page: Page, d1: str, d2: str, label: str = "开票日期") -> bool:
    return _read_query_dates(page, label) == [d1, d2]


def _dismiss_date_layers(page: Page) -> None:
    """收起日历面板与年/月下拉，避免残留浮层继续拦截后面的键盘输入。"""
    for _ in range(2):
        try:
            page.keyboard.press("Escape")
        except PlaywrightError:
            break
        page.wait_for_timeout(120)
    try:
        page.evaluate("() => { const el = document.activeElement; if (el && el.blur) el.blur(); }")
    except PlaywrightError:
        pass


def set_query_range(page: Page, d1: str, d2: str) -> bool:
    """填查询日期：日历点选 → 真实键盘输入 → JS 兜底 → 面板兜底。

    日历点选是「看得见但点不动」的高发区：固定表头克隆层、征纳互动气泡或
    残留的年/月下拉都会拦住鼠标事件，点完单元格组件状态不回写，回读还是
    税局默认值（2.6.3 北京实测：默认 11-30 ~ 12-16 连点三轮不变，且不抛
    任何 Playwright 异常）。所以点选失败后必须再走真实键盘输入，不能直接
    判死——键盘输入会同步受控组件内部状态。
    """
    if d2 < d1:
        log(f"查询起止日期相反（{d1} > {d2}），已自动对调")
        d1, d2 = d2, d1
    if _query_date_controls(page, "开票日期"):
        if _fill_query_dates(page, "开票日期", d1, d2):
            return True
        log("日历点选未改写日期，改用真实键盘输入兜底")
        _dismiss_date_layers(page)
        fill_dates_real(page, d1, d2)
        if _query_dates_are(page, d1, d2):
            log(f"「开票日期」已确认（键盘输入兜底）：{d1} 至 {d2}")
            return True
        log(f"键盘输入兜底未生效，日期框读回 {_read_query_dates(page)}，继续尝试 JS 赋值与日历面板。")
    elif fill_dates_real(page, d1, d2):
        return True
    log("真实输入未成功，尝试 JS 赋值兜底（可能被组件状态回写）。")
    if fill_dates_js(page, d1, d2):
        if not _query_date_controls(page, "开票日期") or _query_dates_are(page, d1, d2):
            return True
        log(f"JS 赋值后回读为 {_read_query_dates(page)}，未生效")
    log("尝试日历面板点选兜底。")
    if pick_dates_from_panel(page, d1, d2):
        return True
    if str(page.url).startswith(("http://", "https://")):
        try:
            dump_snapshot(page, "开票日期填写失败")
        except Exception:
            pass
    manual_step(page, f"请在页面手工选择日期 {d1} 至 {d2}")
    return False


# ---------------------------------------------------------------------------
# 导航
# ---------------------------------------------------------------------------
def _body_has(page: Page, *keywords: str) -> bool:
    body = page_text(page)
    return all(k in body for k in keywords)


def _expand_menu(page: Page, label: str, ready, *, seconds: int = 15) -> Page:
    """四川门户的两级抽屉在悬停时展开，其他站点使用点击。"""
    for frame in page.frames:
        for hit in frame.get_by_text(label, exact=True).all():
            if not hit.is_visible():
                continue
            try:
                hit.hover(timeout=2000)
            except Exception:
                continue
            # 新版门户的二级菜单是动画展开的，750ms 内经常还没铺开
            for _ in range(10):
                if ready(page):
                    return page
                page.wait_for_timeout(200)
            break
    return _menu_page(page, label, ready, seconds=seconds)


def _menu_page(page: Page, label: str, ready, *, seconds: int = 15,
               stall: float | None = None) -> Page:
    """等待当前页、新标签或本次导航复用的标签显示目标控件。"""
    previous = {p: p.url for p in page.context.pages}
    denied = {}

    def record_response(response):
        if response.request.is_navigation_request():
            try:
                if response.frame.parent_frame is None:
                    previous.pop(response.frame.page, None)
            except PlaywrightError:
                pass  # A new pop-up may not have a frame yet.
        host = urlsplit(response.url).hostname or ""
        if (host.startswith("dppt.") and host.endswith(".chinatax.gov.cn")
                and response.status in (401, 403, 511)
                and response.request.resource_type in ("document", "xhr", "fetch")):
            try:
                denied[response.frame.page] = response.status
            except Exception:
                pass

    ctx = page.context
    ctx.on("response", record_response)
    try:
        return _follow_menu(page, label, ready, previous, seconds, denied, stall)
    finally:
        ctx.remove_listener("response", record_response)


# 首页「热门服务」服务卡的强特征。这类卡片是功能直达链接，税局会做
# 「功能地址」校验；点它经常直接落到「企业基本信息」，或让新标签自己关掉
# （2.0.10 实测：明细查询报 Target page has been closed，原件逐页全失败）。
# 注意不能把裸的 `a.item` 也算成卡片：门户二级菜单项也用 `class="item"`。
_HOT_CARD = ("[class*=hotService],[class*=hot-service],[class*=quickEntry],"
             "[class*=quick-entry],[class*=quickNav]")
_NAV_SELECTOR = "nav,header,[class*=menu],[class*=Menu]"

# 在页面里找出「发票业务」的叶子节点并打标记。rank：0 导航菜单、1 普通文本、
# 2 热门服务卡。比逐个 get_by_text + inner_text 稳：后者遇到动画中的节点会
# 超时并跳过，最后只剩卡片可点。
_ENTRY_FIND_JS = r"""
(label) => {
    const HOT = '[class*=hotService],[class*=hot-service],[class*=quickEntry],[class*=quick-entry],[class*=quickNav]';
    const NAV = 'nav,header,[class*=menu],[class*=Menu]';
    const shown = el => {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    const hits = [...document.querySelectorAll('a,button,li,span,div,p,label,em,strong')].filter(el => {
        if ((el.innerText || '').trim() !== label || !shown(el)) return false;
        // 只保留最深的叶子节点，避免点到整块容器
        return ![...el.children].some(c => (c.innerText || '').trim() === label);
    });
    document.querySelectorAll('[data-tax-invoice-entry]').forEach(el => el.removeAttribute('data-tax-invoice-entry'));
    if (!hits.length) return null;
    const rank = el => {
        if (el.closest(HOT)) return 2;
        // 首页服务卡（a.item）和二级菜单项共用 class，只能靠是否在导航容器里区分
        const card = el.matches('a.item') || el.closest('a.item');
        if (card && !el.closest(NAV)) return 2;
        return el.closest(NAV) ? 0 : 1;
    };
    hits.sort((a, b) => rank(a) - rank(b));
    const hit = hits[0];
    hit.setAttribute('data-tax-invoice-entry', '1');
    return {rank: rank(hit), count: hits.length};
}
"""


def _invoice_menu_visible(page: Page) -> bool:
    """「发票业务」是否作为菜单项可见（排除首页热门服务卡）。

    首页卡片也叫「发票业务」，直接用 _menu_visible 判断会误以为菜单已经展开，
    于是跳过 hover，最后点到卡片上——正是 2.0.10 落到「企业基本信息」的路径。
    """
    for frame in page.frames:
        try:
            hits = frame.get_by_text("发票业务", exact=True).all()
        except PlaywrightError:
            continue
        for hit in hits:
            try:
                if not hit.is_visible():
                    continue
                skipped = hit.evaluate(
                    """el => {
                        if (el.closest('%s')) return true;
                        const card = el.matches('a.item') || el.closest('a.item');
                        return !!card && !el.closest('%s');
                    }""" % (_HOT_CARD, _NAV_SELECTOR))
                if skipped:
                    continue
                return True
            except PlaywrightError:
                continue
    return False


def _wait_portal_ready(page: Page, seconds: float = 12) -> bool:
    """等门户首页真正渲染出「我要办税 + 热门服务/我的待办」。"""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if _menu_visible(page, "我要办税") and (
                    _menu_visible(page, "热门服务") or _menu_visible(page, "我的待办")):
                return True
        except PlaywrightError:
            pass
        page.wait_for_timeout(300)
    return False


def _hover_invoice_menu(page: Page) -> bool:
    """只悬停「我要办税」等二级菜单展开，绝不点击。

    点击「我要办税」会让税局走一次 SSO，北京站会带 error=illegal 落到
    账户中心（企业基本信息）；悬停没有副作用，能展开就展开。
    """
    for frame in page.frames:
        try:
            hits = frame.get_by_text("我要办税", exact=True).all()
        except PlaywrightError:
            continue
        for hit in hits:
            try:
                if not hit.is_visible():
                    continue
                hit.hover(timeout=1500)
            except PlaywrightError:
                continue
            for _ in range(8):
                page.wait_for_timeout(200)
                try:
                    info = frame.evaluate(_ENTRY_FIND_JS, "发票业务")
                except PlaywrightError:
                    info = None
                if info and info["rank"] < 2:
                    return True
            break
    return False


def _fresh_portal_tab(page: Page) -> Page | None:
    """换一个新标签重新打开门户首页，丢掉旧标签里失效的 SSO 内存状态。

    实测（北京 2.1.1）：登录后复用旧标签点「发票业务」，税局会带
    error=illegal 跳到 tpass 账户中心；同一账号在新标签里点同一张卡片
    就正常。每个同步任务最多换两次，避免反复开标签。

    广东站（2.6.1 实测）：新标签有时直接落到 loginb 登录页（SSO 还没在这个
    标签里生效），此时再换一个新标签通常就正常。所以遇到登录页不急着返回，
    先换标签重试；两次都落到登录页才按「需要重新登录」处理——否则调用方会
    拿着登录页去点「发票业务」，白等一轮 10 秒超时，用户看到的就是「打不开」。
    四川站（2.7.0 日志）：/loginb/ 本身是登录态后的企业办税首页（路径带
    login），不能按 URL 里有没有 login 就丢掉——否则新标签永远打开公共首页，
    被误判成「落到登录页」并反复重试。
    """
    context = page.context
    login_tab = None
    for _ in range(2):
        count = getattr(context, "_etax_home_refresh_count", 0)
        if not isinstance(count, int) or count >= 2:
            break
        try:
            context._etax_home_refresh_count = count + 1
        except Exception:
            break
        address = config.ETAX_HOME
        try:
            url = page.url or ""
            host = (urlsplit(url).hostname or "").lower()
            if is_portal_home(page) and url and not host.startswith("tpass."):
                address = url
        except PlaywrightError:
            pass
        if not isinstance(address, str) or not address.startswith(("http://", "https://")):
            break
        try:
            tab = context.new_page()
        except Exception:
            break
        if not _goto_with_retry(tab, address, timeout=30000, attempts=1) or not _wait_portal_ready(tab):
            # 落到登录页的标签留着：用户可能直接在里面登录，别关掉再开
            if _can_reuse(tab) and _is_login_page(tab):
                login_tab = tab
                log("新标签落到了登录页（SSO 可能已失效），立刻换新标签重试")
                continue
            try:
                tab.close()
            except Exception:
                pass
            break
        if not _portal_matches_expected_company(tab):
            tab.close()
            raise RuntimeError("重新打开办税首页后，无法核验当前企业身份")
        log("已在新标签页重新打开办税首页")
        return tab
    if login_tab is not None:
        # 两个新标签都是登录页：交给上层按「需要重新登录」处理
        raise BusinessLoginRequired(login_tab, "发票业务")
    return None


def _full_query_signature(page: Page) -> str:
    """报告「全量发票查询」页三个特征各命中没有，用来判断是不是税局改版。

    判据（is_full_invoice_query）要求：有文字完全等于「查询」的按钮、正文有
    「开票日期」、正文有「查询类型」。改版后常见是其中某一条对不上，光看
    报错看不出来，这里把命中情况写进诊断日志。
    """
    hits = []
    for frame in page.frames[:4]:
        try:
            body = frame.locator("body").inner_text(timeout=600)
        except Exception:
            continue
        if not body:
            continue
        has_date = "开票日期" in body
        has_kind = "查询类型" in body
        try:
            buttons = frame.get_by_text("查询", exact=True)
            total = buttons.count()
            # 判据要求「按钮可见」，这里必须报可见数：只报总数会出现
            # 「三个特征都 True 却判定未加载目标页面」的自相矛盾（四川 2.6.1）。
            shown = sum(1 for index in range(min(total, 20)) if buttons.nth(index).is_visible())
        except Exception:
            total = shown = 0
        if has_date or has_kind or total:
            hits.append(f"开票日期={has_date} 查询类型={has_kind} "
                        f"查询按钮={shown}/{total}（可见/全部）")
    return "；".join(hits[:3]) or "三个特征都没命中"


def _page_forensics(page: Page, limit: int = 200) -> None:
    """把当前各标签的标题、地址、正文开头写进诊断日志。

    「认不出目标页」是税局改版后最常见的失败，只有一行报错根本看不出页面
    变成了什么样。这段现场能直接对上改版后的文案，不用再靠用户复现。
    """
    try:
        pages = [p for p in page.context.pages if not p.is_closed()]
    except PlaywrightError:
        pages = [page]
    # 限时 8 秒：页面卡死时 inner_text/title 会各自等到超时，别让取证本身把
    # 一次失败拖成好几分钟
    deadline = time.monotonic() + 8
    for target in pages[:3]:
        if time.monotonic() > deadline:
            break
        try:
            title = (target.title() or "")[:40]
        except Exception:
            title = ""
        try:
            url = (target.url or "")[:120]
        except Exception:
            url = ""
        try:
            body = page_text(target)[:limit]
        except Exception:
            body = ""
        log(f"页面现场：{title or '-'} | {url} | {body}")


def _log_open_tabs(page: Page) -> None:
    try:
        urls = [(p.url or "")[:100] for p in page.context.pages if not p.is_closed()]
    except Exception:
        return
    log("当前标签：" + " | ".join(urls))


def _click_invoice_entry(page: Page, *, allow_card: bool) -> bool:
    """按手工路径点「发票业务」：优先导航/二级菜单，服务卡可按需禁用。

    1.8.5 一直点的是「我要办税 → 发票业务」菜单项，能正常进数电票平台。
    改点热门服务卡之后，税局报「功能地址检查失败 requestId …」、落到企业
    基本信息，或新标签自行关闭。卡片只在找不到菜单项时才作兜底。
    """
    best = None
    for frame in page.frames:
        try:
            info = frame.evaluate(_ENTRY_FIND_JS, "发票业务")
        except PlaywrightError:
            continue
        if not info:
            continue
        if info["rank"] == 2 and not allow_card:
            continue
        if best is None or info["rank"] < best[0]:
            best = (info["rank"], frame)
    if best is None:
        return False
    rank, frame = best
    hit = frame.locator("[data-tax-invoice-entry='1']").first
    if rank == 2:
        # 服务卡是 window.open + SSO：JS click 不算用户手势，弹窗会被拦，
        # 或 SSO 拿不到 token 被税局带到账户中心。必须用真实鼠标点击。
        try:
            hit.scroll_into_view_if_needed(timeout=1500)
            hit.click(timeout=5000)
        except PlaywrightError:
            try:
                hit.evaluate("el => el.click()")
            except PlaywrightError:
                return False
        log("已点击「发票业务」服务卡入口")
        return True
    try:
        hit.scroll_into_view_if_needed(timeout=1500)
        hit.click(timeout=4000)
    except PlaywrightError:
        try:
            hit.evaluate("el => el.click()")
        except PlaywrightError:
            return False
    log(f"已点击「发票业务」{'菜单' if rank == 0 else '入口'}")
    return True


def _follow_menu(page, label, ready, previous, seconds, denied, stall=None):
    base_url = page.url
    if label == "发票业务":
        # 北京首页的「发票业务」就是热门服务卡；「我要办税」只是一级链接，
        # 点它会触发 SSO 并落到账户中心（error=illegal），绝不点击。
        clicked = _click_invoice_entry(page, allow_card=False)
        beijing = urlsplit(base_url).hostname == "etax.beijing.chinatax.gov.cn"
        if not clicked and beijing:
            clicked = _click_invoice_entry(page, allow_card=True)
        if not clicked and not beijing and _hover_invoice_menu(page):
            clicked = _click_invoice_entry(page, allow_card=False)
        if not clicked:
            try:
                page.mouse.move(1, 1)
            except PlaywrightError:
                pass
            clicked = _click_invoice_entry(page, allow_card=True)
    else:
        clicked = click_text(page, label, exact=True)
    if not clicked:
        log(f"当前标签里没有「{label}」入口，记录页面现场")
        _page_forensics(page)
        raise RuntimeError(f"当前页面找不到「{label}」入口")
    candidates = []
    wrong_account = False
    site_message = ""
    login_tab = None
    profile_tab = None
    profile_seen = False
    deadline = time.monotonic() + seconds
    started = time.monotonic()
    while time.monotonic() < deadline:
        pages = [p for p in page.context.pages if not p.is_closed()]
        candidates = [p for p in reversed(pages) if p is not page and previous.get(p) != p.url]
        if page in pages:
            candidates.append(page)
        navigated = set(candidates)
        candidates.extend(p for p in reversed(pages) if p not in navigated and _can_reuse(p))
        login_tab = None
        for candidate in candidates:
            try:
                if candidate in navigated and _is_login_page(candidate):
                    if login_tab is None:
                        # 广东站实测：点「发票业务」后被 SSO 踢回 loginb 登录页。
                        # 记一行现场，免得和「页面没加载」混在一起判断。
                        log(f"点「{label}」后税局把页面跳回了登录页：{candidate.url[:100]}")
                    login_tab = candidate
                    continue
                if not _can_reuse(candidate):
                    continue
                loaded = ready(candidate)
                if label == "发票业务" and candidate in navigated and not loaded and is_enterprise_profile(candidate):
                    profile_tab = candidate
                    profile_seen = True
                    if candidate is not page and not candidate.is_closed():
                        # 账户中心是这次点击落错的新标签，立刻关掉，别让它顶在最前面
                        try:
                            candidate.close()
                        except PlaywrightError:
                            pass
            except PlaywrightError:
                # A new pop-up passes through about:blank and SSO redirects.
                continue
            # 税局在新版里点「发票业务」默认就落在「税务数字账户」，页面顶部可能挂着
            # 「您不是用票试点纳税人」的提示条，但下面的菜单照样能用（1.8.5 就是这样
            # 正常导出的）。只有「菜单也出不来」才算真的失败，不能只看提示文案。
            if not loaded and label == "发票业务" and candidate in navigated:
                try:
                    visible = page_text(candidate)
                    path = urlsplit(candidate.url).path
                except PlaywrightError:
                    continue
                reason = next((msg for msg in ("功能地址检查失败", "无权操作税务数字账户")
                               if msg in visible), "")
                if reason:
                    ref = re.search(r"request\s*id\s*[:：]\s*([\w-]{6,80})", visible, re.I)
                    site_message = reason + (f"（requestId {ref[1]}）" if ref else "")
                    wrong_account = wrong_account or "税务数字账户" in reason
                elif "digital-tax-account" in path:
                    wrong_account = True
            if loaded:
                return candidate
        if stall and time.monotonic() - started >= stall and not site_message:
            try:
                unchanged = page.url == base_url
            except PlaywrightError:
                unchanged = False
            if unchanged:
                log(f"点击「{label}」后 {stall:g} 秒没有目标页/跳转，提前重试")
                break
        if not candidates:
            break
        try:
            candidates[0].wait_for_timeout(350)
        except PlaywrightError:
            if not candidates[0].is_closed():
                raise
    if profile_seen:
        raise RuntimeError("发票业务入口落到「企业基本信息」，正在恢复发票业务导航")
    if login_tab is not None:
        raise BusinessLoginRequired(login_tab, label)
    detail = f"；税局提示：{site_message}" if site_message else ""
    hint = "（可点「打开税务局窗口」手工核对，或在税局页面重新登录并选择企业）"
    # 认不出目标页时把现场留下来：税局改版后光看这一行报错没法定位差异
    _page_forensics(candidates[0] if candidates else page)
    if label == "全量发票查询":
        log(f"「全量发票查询」判据命中情况：{_full_query_signature(page)}")
    for target, status in denied.items():
        if target in candidates:
            raise RuntimeError(f"「{label}」业务页面未加载，发票平台返回 HTTP {status}{detail}{hint}")
    if wrong_account:
        raise RuntimeError(f"点击「发票业务」后税局转到「税务数字账户」{detail}{hint}")
    raise RuntimeError(f"点「{label}」后未加载目标页面{detail}{hint}")


def _menu_visible(page: Page, label: str) -> bool:
    return any(any(loc.is_visible() for loc in frame.get_by_text(label, exact=True).all())
               for frame in page.frames)


class BusinessLoginRequired(RuntimeError):
    def __init__(self, page: Page, label: str) -> None:
        super().__init__(f"进入「{label}」时税局要求重新登录，请在已打开的税务局窗口完成登录")
        self.page = page


_BUSINESS_PAGE_MENUS = ("我要办税", "税务数字账户", "账户查询", "查询条件",
                        "申报信息查询", "发票查询统计", "发票勾选确认")


def _is_login_page(page: Page) -> bool:
    address = urlsplit(page.url)
    for frame in page.frames:
        try:
            if frame.locator("input[type=password]:visible").count():
                return True
        except PlaywrightError:
            continue
    if is_enterprise_profile(page):
        return False
    host = (address.hostname or "").lower()
    if host.startswith("dppt."):
        # 发票平台子域没有登录页：真掉登录会跳到 tpass 域。刚打开的 dppt 页面
        # 在渲染完成前既没有业务菜单、也可能带「登录」字样，不能再按文本判定，
        # 否则第一步永远被判成「要求重新登录」，而下一步用同一个标签就正常
        # （2026-12-15 北京实测：明细·开具失败，明细·取得 95 秒成功）。
        return False
    if host.startswith("tpass."):
        return bool(re.search(r"login|choose|select", address.path + address.fragment, re.I))
    # 页头常驻一个「登录」链接，而「退出登录」要展开用户菜单才出现。只按
    # 这两个词判断，会把正常业务页判成登录页——四川 2.6.1 的申报信息查询页
    # 就这么被判成掉登录，白让用户重新登录了一次。先看有没有业务菜单。
    for label in _BUSINESS_PAGE_MENUS:
        if _menu_visible(page, label):
            return False
    return _menu_visible(page, "登录") and not _menu_visible(page, "退出登录")


def is_enterprise_profile(page: Page) -> bool:
    """企业基本信息 / 账户中心。

    登录后点错入口时，税局会带着 error=illegal 跳到
    tpass.<省>.../userCenter/baseInfoEE（账户中心 → 企业信息管理），
    左侧菜单里的「企业基本信息」常被 .el-menu 之类的祖先排除掉，
    所以同时认 URL 和「账户中心 + 企业信息管理」的组合。
    """
    try:
        url = page.url if isinstance(page.url, str) else ""
    except Exception:
        url = ""
    address = urlsplit(url)
    if "usercenter" in (address.path + address.fragment).lower():
        return True
    for frame in page.frames:
        try:
            title = frame.get_by_text("企业基本信息", exact=True)
            if any(hit.is_visible() and not hit.evaluate(
                "el => !!el.closest('nav,[role=navigation],[role=menu],.t-menu,.el-menu,.ant-menu')"
            ) for hit in title.all()):
                return True
        except PlaywrightError:
            continue
    try:
        if _body_has(page, "账户中心", "企业信息管理") and not _menu_visible(page, "我要办税"):
            return True
    except PlaywrightError:
        pass
    return False


def _close_profile_tabs(page: Page) -> int:
    """关掉税局自动打开的「企业基本信息/账户中心」标签。"""
    try:
        targets = list(page.context.pages)
    except PlaywrightError:
        return 0
    closed = 0
    excluded = getattr(page.context, "_etax_excluded_tabs", ())
    for target in targets:
        if target is page or target.is_closed() or target in excluded:
            continue
        try:
            if is_enterprise_profile(target):
                target.close()
                closed += 1
        except PlaywrightError:
            continue
    if closed:
        log(f"已关闭 {closed} 个企业基本信息标签")
    return closed


def tidy_tabs(page: Page, *, note: str = "") -> int:
    """关掉除「办税首页 / 登录页 / 当前操作页」之外的标签，并把操作页带到前台。

    同步过程税局与业务跳转会留下一串中间标签：攒多了占内存（用户机器内存
    紧张时浏览器直接崩）、也干扰「查找已登录的办税页面」的判断。首页是
    后续步骤的入口要保留；登录页属于流程的一部分，不动。
    """
    closed = 0
    excluded = getattr(page.context, "_etax_excluded_tabs", ())
    try:
        targets = list(page.context.pages)
    except PlaywrightError:
        return 0
    for target in targets:
        if target is page or target.is_closed() or target in excluded:
            continue
        try:
            if is_portal_home(target) or _is_login_page(target):
                continue
            target.close()
            closed += 1
        except PlaywrightError:
            continue
    if closed:
        log(f"已清理 {closed} 个多余标签" + (f"（{note}）" if note else ""))
    try:
        if not page.is_closed():
            activate_tab(page)   # 只激活标签，不把窗口抢到前台
    except PlaywrightError:
        pass
    return closed


def is_invoice_dashboard(page: Page) -> bool:
    """发票工作台：菜单在就算，页面顶部的提示条不影响使用。

    新版门户点「发票业务」默认落到「税务数字账户」，未开数电票试点的企业会在
    顶部挂一条「无权操作」提示，但下面的「发票查询统计」「发票勾选确认」照样
    能点。1.9.3 把这类页面整页否掉，导致三项取数全部卡在入口。
    """
    return (not _is_login_page(page)
            and not is_portal_home(page)
            and (_menu_visible(page, "发票查询统计") or _menu_visible(page, "发票勾选确认")))


_ENTERPRISE_SWITCH_LABELS = ("切换企业", "切换主体", "更换企业", "企业切换")


def _flat_company(value: str) -> str:
    """去掉空白和常见标点，避免「北京埃诺登 科技有限公司」与「北京埃诺登科技有限公司」不相等。"""
    return re.sub(r"[\s（）()【】\[\]·・,，.。:：-]", "", str(value or ""))


def portal_company_evidence(page: Page, company: str, tax_id: str) -> bool | None:
    """当前门户首页是否已经站在目标企业上。

    返回 True 命中、False 明确不是目标企业、None 页面取不到正文（无法判断）。

    税局门户右上角会显示当前登录企业，正文里能匹配到目标税号或企业名才算命中。
    命中不了就不允许继续查询：浏览器会话是「人」的，切公司后如果不换企业，
    查出来的会是上一家的发票，入库时还会按发票抬头归到上一家账上。
    """
    if page is None or page.is_closed():
        return None
    want_tax = re.sub(r"[\s-]", "", str(tax_id or "")).upper()
    want_name = _flat_company(company)
    if not want_tax and not want_name:
        return True
    try:
        text = page_text(page)
    except Exception:
        return None
    if not text.strip():
        # 页面还在加载或整页在 iframe 里取不到正文，无从判断，交给调用方放行
        return None
    return _matches_company(text, want_name, want_tax)


def _matches_company(body: str, name: str, tax_id: str) -> bool:
    return bool((tax_id and tax_id in re.sub(r"[\s-]", "", body).upper())
                or (name and name in _flat_company(body)))


def _visible_text(page: Page, label: str):
    for frame in page.frames:
        for hit in frame.get_by_text(label, exact=True).all():
            if hit.is_visible():
                return hit
    return None


_IDENTITY_ENTRY_LABELS = ("身份切换",)
_ENTERPRISE_TAB_LABELS = ("企业办税", "企业业务")
_ENTERPRISE_ACTION_LABELS = ("切换", "切换企业", "切换主体", "进入企业")

# 税局登录后右上角用户菜单：只有把鼠标移到/点到用户名（各站写法不同，
# 有的站点是头像、有的是企业名）才会展开「身份切换」。用 JS 在页面上半部
# 右侧标出候选触发器，再逐个 hover/click，比猜固定 class 名可靠。
_USER_MENU_TRIGGER_JS = r"""
(hints) => {
    const norm = (value) => String(value || '').replace(/\s+/g, '');
    const wanted = (hints || []).map(norm).filter(Boolean);
    const vw = window.innerWidth || 1280;
    const selector = [
        'header *', '[class*=header] *', '[class*=user] *', '[class*=account] *',
        '[class*=avatar] *', '[class*=person] *', '[class*=profile] *', '[class*=name] *',
        '[aria-haspopup=menu]', '[aria-expanded]', '[id*=user] *'
    ].join(',');
    const nodes = [];
    const seen = new Set();
    let index = 0;
    for (const el of document.querySelectorAll(selector)) {
        if (!(el instanceof HTMLElement) || seen.has(el)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        if (rect.top > 220 || rect.left < vw * 0.42) continue;
        if (rect.width > vw * 0.55 && rect.height > 90) continue;
        const text = norm((el.innerText || '').slice(0, 40));
        const aria = norm(el.getAttribute('aria-label') || el.getAttribute('title') || '');
        const cls = typeof el.className === 'string' ? el.className : '';
        const likely = wanted.some(hint => text.includes(hint) || aria.includes(hint))
            || /user|account|avatar|person|name|dropdown/i.test(cls)
            || el.getAttribute('aria-haspopup') === 'menu'
            || el.hasAttribute('aria-expanded');
        if (!likely) continue;
        seen.add(el);
        el.setAttribute('data-etax-user-trigger', String(index));
        nodes.push({index, text: (el.innerText || '').slice(0, 30)});
        index += 1;
        if (nodes.length >= 15) break;
    }
    return nodes;
}
"""


def _visible_identity_entry(page: Page):
    """任意页面里可见的「身份切换」入口。"""
    for label in _IDENTITY_ENTRY_LABELS:
        try:
            hit = _visible_text(page, label)
        except PlaywrightError:
            hit = None
        if hit is not None:
            return hit
    return None


def _directory_page(page: Page) -> bool:
    """判断页面是不是账户中心（含「身份切换 → 企业办税」的页面）。"""
    if page is None:
        return False
    try:
        if page.is_closed():
            return False
        url = (page.url or "").lower()
        if "usercenter" in url or "user-center" in url:
            return True
        if is_enterprise_profile(page):
            return True
        if _visible_text(page, "账户中心") is not None:
            return True
        if _visible_text(page, "跨区域办税") is not None:
            return True
        if _visible_text(page, "企业办税") is not None:
            return True
    except PlaywrightError:
        return False
    return False


def _click_user_menu_entry(home: Page, hints: tuple[str, ...], on_step=None) -> bool:
    """展开右上角用户菜单并点击「身份切换」。成功返回 True。"""
    entry = _visible_identity_entry(home)
    if entry is not None:
        try:
            _notify(on_step, "正在打开税局「身份切换」")
            entry.click(timeout=3000, no_wait_after=True)
            return True
        except PlaywrightError:
            return False

    hints = tuple(dict.fromkeys(str(hint).strip() for hint in hints if str(hint or "").strip()))
    triggers = []
    for frame in home.frames:
        try:
            found = frame.evaluate(_USER_MENU_TRIGGER_JS, list(hints))
        except PlaywrightError:
            found = []
        if found:
            triggers.extend(found)
            break
    if not triggers:
        # 旧站点把入口直接写成文本链接，兜底按文本找
        for hint in hints:
            try:
                candidates = home.get_by_text(hint, exact=False).all()
            except PlaywrightError:
                candidates = []
            for candidate in candidates[:6]:
                try:
                    if candidate.is_visible() and _visible_identity_entry(home) is None:
                        candidate.hover(timeout=1200)
                        if _visible_identity_entry(home) is not None:
                            triggers = [{"index": -1}]
                            break
                except PlaywrightError:
                    continue
            if triggers:
                break

    for trigger in triggers:
        if trigger.get("index", -1) < 0:
            # 文本链接兜底：前面 hover 时入口已经展开，直接点
            entry = _visible_identity_entry(home)
            if entry is not None:
                try:
                    _notify(on_step, "正在打开税局「身份切换」")
                    entry.click(timeout=3000, no_wait_after=True)
                    return True
                except PlaywrightError:
                    pass
            continue
        try:
            control = home.locator(
                f"[data-etax-user-trigger='{trigger['index']}']:visible").first
        except PlaywrightError:
            control = None
        for action in ("hover", "click"):
            try:
                if action == "hover":
                    control.hover(timeout=1500)
                else:
                    control.click(timeout=1500, no_wait_after=True)
            except PlaywrightError:
                break
            entry = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                entry = _visible_identity_entry(home)
                if entry is not None:
                    break
                home.wait_for_timeout(200)
            if entry is not None:
                try:
                    _notify(on_step, "正在打开税局「身份切换」")
                    entry.click(timeout=3000, no_wait_after=True)
                    return True
                except PlaywrightError:
                    break
            if action == "click":
                try:
                    home.keyboard.press("Escape")
                except PlaywrightError:
                    pass
                home.wait_for_timeout(200)
    return False


def _tpass_base_url(home: Page) -> str:
    """从企业门户地址推出账户中心所在站点（北京：etax.* ↔ tpass.*）。"""
    try:
        parsed = urlsplit(home.url or "")
    except Exception:
        return ""
    netloc = parsed.netloc or ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    scheme = parsed.scheme or "https"
    if host.startswith("tpass."):
        return f"{scheme}://{netloc}"
    if host.startswith("etax."):
        return f"{scheme}://tpass.{netloc[5:]}"
    return ""


def _open_user_center_direct(home: Page, on_step=None) -> Page | None:
    """兜底：直接打开 tpass 账户中心的身份切换页。

    实测（北京 2.4.6）：账户中心的身份切换是 hash 路由
    `https://tpass.<省>:8443/#/identitySwitch/enterprise`，页面上直接是
    「企业办税」表格；点错入口时税局也会跳到 `/userCenter/baseInfoEE`。
    菜单入口找不到时按下面顺序直接开，未登录会被重定向到登录页，直接关掉。
    """
    base = _tpass_base_url(home)
    if not base:
        return None
    context = home.context
    paths = ("/#/identitySwitch/enterprise", "/userCenter/baseInfoEE", "/userCenter/")
    for path in paths:
        page = None
        try:
            page = context.new_page()
            _notify(on_step, "正在打开税局账户中心")
            if not _goto_with_retry(page, base + path, timeout=15000, attempts=1):
                continue
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if _is_login_page(page):
                    break
                if _directory_page(page):
                    return page
                page.wait_for_timeout(350)
        except PlaywrightError:
            pass
        finally:
            if page is not None and page.is_closed() is False and not _directory_page(page):
                try:
                    page.close()
                except PlaywrightError:
                    pass
    return None


def _open_identity_directory(home: Page, current_name: str, on_step=None,
                             hints: tuple[str, ...] = (), *, reopen: bool = False) -> Page | None:
    """打开账户中心的「企业办税」列表页。

    正常路径：右上角用户名菜单 → 身份切换 → 账户中心 → 企业办税。
    失败兜底：直接进 tpass 账户中心。
    """
    context = home.context
    expanded: set = set()
    all_hints = (*(hints or ()), current_name)
    prior_tabs = {page: page.url for page in context.pages if page is not home} if reopen else {}

    def directory():
        for target in reversed(context.pages):
            if target.is_closed() or not _can_reuse(target):
                continue
            if prior_tabs.get(target) == target.url:
                continue
            if not _directory_page(target):
                continue
            for label in _ENTERPRISE_TAB_LABELS:
                enterprise = _visible_text(target, label)
                if enterprise is not None:
                    return target, enterprise
            control = _visible_text(target, "身份切换")
            if control is not None and target not in expanded:
                try:
                    control.click(timeout=2000)
                    expanded.add(target)
                except PlaywrightError:
                    expanded.add(target)
        return None

    found = None if reopen else directory()
    if found is None and not reopen:
        # 账户中心的身份切换是固定 hash 路由（实测北京
        # tpass.../#/identitySwitch/enterprise），直接开比在 header 上展开
        # 用户菜单稳；各站路由不同时再退回菜单路径。
        direct = _open_user_center_direct(home, on_step)
        if direct is not None:
            found = directory()
    if found is None and _click_user_menu_entry(home, all_hints, on_step):
        deadline = time.monotonic() + 22
        while time.monotonic() < deadline:
            found = directory()
            if found is not None:
                break
            next((page for page in context.pages if not page.is_closed()), home).wait_for_timeout(300)
    if found is None:
        return None
    target, enterprise = found
    if any(row["action"] for row in _table_records(target, _ENTERPRISE_ACTION_LABELS)):
        _goto_first_page(target)
        return target
    before = set(context.pages)
    try:
        _notify(on_step, "正在打开账户中心「企业办税」")
        enterprise.click(timeout=4000, no_wait_after=True)
    except PlaywrightError:
        return None
    # 有的站点「企业办税」在同一个标签内换页，有的会新开标签，两种都等。
    table_page = None
    wait_until = time.monotonic() + 15
    while time.monotonic() < wait_until:
        candidates = [target, *(page for page in context.pages if page not in before and not page.is_closed())]
        for candidate in candidates:
            if candidate.is_closed():
                continue
            try:
                if _table_records(candidate, _ENTERPRISE_ACTION_LABELS):
                    table_page = candidate
                    break
            except PlaywrightError:
                continue
        if table_page is not None:
            break
        target.wait_for_timeout(400)
    if table_page is None:
        table_page = target if not target.is_closed() else None
    return table_page


def _enterprise_rows(directory: Page) -> list[dict]:
    taxpayers = []
    for row in _table_records(directory, _ENTERPRISE_ACTION_LABELS):
        cells, headings = row["cells"], row["columns"]
        values = dict(zip(headings, cells))
        tax_id = next((value for heading, value in values.items()
                       if any(label in heading for label in ("统一社会信用代码", "纳税人识别号"))), "")
        if not tax_id:
            tax_id = next((value for value in cells if re.fullmatch(r"[A-Z0-9]{15,20}", value.upper())), "")
        if not re.fullmatch(r"[A-Z0-9]{15,20}", tax_id.upper()):
            continue
        state = next((value for heading, value in values.items() if "状态" in heading), "")
        if not state and any("正常" in cell for cell in cells):
            state = "正常"
        # 停用/非正常/注销户点「切换」会被税局拒，提前过滤，别把用户拖进死路
        if state and any(word in state for word in ("非正常", "停用", "注销", "异常", "失效", "作废")):
            continue
        if state and "正常" not in state and "启用" not in state:
            continue
        taxpayers.append({"tax_id": tax_id.upper(), "row": row})
    return taxpayers


def _identity_pages(directory: Page, on_step=None):
    visited = set()
    for number in range(1, 101):
        _notify(on_step, f"正在核对企业办税身份（第 {number} 页）")
        rows = _enterprise_rows(directory)
        signature = tuple(tuple(entry["row"]["cells"]) for entry in rows)
        if signature and signature in visited:
            break
        visited.add(signature)
        yield rows
        if not goto_next_page(directory):
            break


def enterprise_directory(home: Page, current_name: str, on_step=None,
                         hints: tuple[str, ...] = ()) -> tuple[Page | None, set[str]]:
    if not is_portal_home(home):
        home = goto_portal_home(home)
    directory = _open_identity_directory(home, current_name, on_step, hints=hints)
    if directory is None:
        return None, set()
    return directory, {entry["tax_id"] for rows in _identity_pages(directory, on_step) for entry in rows}


def confirmed_enterprise_portal(page: Page, company: str, tax_id: str) -> bool:
    if page is None or page.is_closed() or not is_portal_home(page):
        return False
    return _confirmed_portal_identity(page, company, tax_id)


def _confirmed_portal_identity(page: Page, company: str, tax_id: str) -> bool:
    body = page_text(page)
    if "统一社会信用代码" in body and ("选择企业" in body or "企业办税" in body):
        return False
    want_tax = re.sub(r"[\s-]", "", tax_id).upper()
    want_name = _flat_company(company)
    return _matches_company(body, want_name, want_tax)


def _masked_identity_matches(text: str, expected: str, prefix_length: int,
                             suffix_length: int) -> bool:
    visible = re.sub(r"\s+", "", text or "").upper()
    value = re.sub(r"\s+", "", expected or "").upper()
    if len(value) < prefix_length + suffix_length:
        return False
    prefix = re.escape(value[:prefix_length])
    suffix = re.escape(value[-suffix_length:])
    return re.search(prefix + r".{0,24}" + suffix, visible) is not None


def account_center_matches_company(page: Page, company: str, tax_id: str) -> bool:
    """确认账户中心资料页展示的脱敏名称、税号都对应目标公司。"""
    if page is None or page.is_closed() or not is_enterprise_profile(page):
        return False
    body = page_text(page)
    if not body:
        return False
    name = _flat_company(company)
    tax = re.sub(r"[\s-]", "", tax_id).upper()
    exact_name = bool(name and name in _flat_company(body))
    exact_tax = bool(tax and tax in re.sub(r"[\s-]", "", body).upper())
    if exact_name and exact_tax:
        return True
    return (_masked_identity_matches(body, name, 4, 4)
            and _masked_identity_matches(body, tax, 6, 6))


def _returned_switched_portal(page: Page, company: str, tax_id: str) -> Page | None:
    """在切换后停留的账户中心点「返回」，并只接受目标企业首页。"""
    context = page.context
    for label in ("返回", "返回首页", "首页"):
        button = _visible_text(page, label)
        if button is None:
            continue
        previous = {target: target.url for target in context.pages if not target.is_closed()}
        try:
            button.click(timeout=1800, no_wait_after=True)
        except PlaywrightError:
            try:
                button.evaluate("element => element.click()", timeout=1000)
            except PlaywrightError:
                continue

        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            candidates = [page, *reversed(context.pages)]
            for target in candidates:
                try:
                    if (not target.is_closed() and (target is page or previous.get(target) != target.url)
                            and is_portal_home(target)
                            and confirmed_enterprise_portal(target, company, tax_id)):
                        return target
                except PlaywrightError:
                    continue
            if page.is_closed():
                break
            page.wait_for_timeout(200)
    return None


def _open_switched_portal_home(home: Page, company: str, tax_id: str) -> Page | None:
    """用当前浏览器会话新开门户首页，沿用税局刚切换的主体。"""
    context = home.context
    address = getattr(context, "_etax_portal_home_url", "") or home.url
    if not isinstance(address, str) or not address.startswith(("http://", "https://")):
        return None
    page = context.new_page()
    if not _goto_with_retry(page, address, timeout=12000, attempts=1):
        context._etax_excluded_tabs = set(getattr(context, "_etax_excluded_tabs", ())) | {page}
        return None
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            if is_portal_home(page) and confirmed_enterprise_portal(page, company, tax_id):
                return page
        except PlaywrightError:
            pass
        page.wait_for_timeout(200)
    context._etax_excluded_tabs = set(getattr(context, "_etax_excluded_tabs", ())) | {page}
    return None


def _portal_matches_expected_company(page: Page) -> bool:
    expected = getattr(page.context, "_etax_expected_company", None)
    return not isinstance(expected, tuple) or confirmed_enterprise_portal(page, *expected)


def reset_enterprise_tabs(portal: Page) -> None:
    context = portal.context
    excluded = set(getattr(context, "_etax_excluded_tabs", ()))
    excluded.update(target for target in context.pages if target is not portal and not target.is_closed())
    excluded.discard(portal)
    context._etax_excluded_tabs = excluded
    context._etax_portal_home_url = portal.url
    context._etax_invoice_entry_error = None
    context._etax_invoice_entry_url = None
    context._etax_home_refresh_count = 0
    # 切过主体的公司，入口失败时允许一次「换新标签重试」；每家公司只给一次，
    # 避免反复开标签，也避免把一次偶发失败直接升级成「请重新登录」。
    context._etax_switched_retry_done = False


def close_business_tabs(portal: Page) -> int:
    """切主体后关掉发票平台/数字账户的旧标签。

    税局的切换确认框写得很明白：「身份切换将导致…同时退出其他系统的登录」，
    所以切换后这些标签已经是掉线状态，还停在上一家的数据上（实测切换后
    申报页仍显示原企业的申报记录）。留着只会误导人，也容易被后续步骤当成
    可复用的页面。只关业务子域，门户和登录页不动。
    """
    closed = 0
    for target in list(portal.context.pages):
        if target is portal or target.is_closed():
            continue
        try:
            url = target.url or ""
        except PlaywrightError:
            continue
        host = (urlsplit(url).hostname or "").lower()
        if host.startswith("dppt.") or "/szzh/" in url:
            try:
                target.close()
                closed += 1
            except PlaywrightError:
                continue
    if closed:
        log(f"已关闭 {closed} 个上一家企业的发票/数字账户标签")
    return closed


def _confirm_identity_switch_dialog(page: Page) -> bool:
    """识别身份切换确认框并立即触发确认，避免 Playwright 等待整页导航。"""
    for frame in page.frames:
        try:
            result = frame.evaluate(
                """() => {
                    const visible = el => {
                        const rect = el.getBoundingClientRect();
                        const style = getComputedStyle(el);
                        return rect.width > 0 && rect.height > 0 &&
                            style.visibility !== 'hidden' && style.display !== 'none';
                    };
                    const dialogs = [...document.querySelectorAll(
                        '[role=dialog],.t-dialog,.t-dialog__ctx,.el-dialog,.ant-modal')];
                    const dialog = dialogs.find(node => visible(node) &&
                        /身份切换|切换.{0,8}(企业|身份)/.test(node.innerText || ''));
                    if (!dialog) return {found: false, clicked: false, label: ''};
                    const button = [...dialog.querySelectorAll(
                        'button,.t-button,.el-button,[role=button]')].find(node =>
                        visible(node) && /^(确定|确认切换|确认|是)$/.test(
                            (node.innerText || node.textContent || '').replace(/\\s+/g, '').trim()));
                    if (!button) return {found: true, clicked: false, label: ''};
                    const label = (button.innerText || button.textContent || '').trim();
                    button.click();
                    return {found: true, clicked: true, label};
                }"""
            )
        except PlaywrightError:
            continue
        if not result.get("found"):
            continue
        if result.get("clicked"):
            log(f"已触发身份切换确认框「{result.get('label') or '确定'}」")
            return True
        log("检测到身份切换确认框，但没有找到可点击的确定按钮")
        return False

    # 兜底支持不在标准弹窗容器中的省级页面实现。
    for frame in page.frames:
        for selector in ("[role=dialog]:visible", ".t-dialog:visible", ".el-dialog:visible",
                         ".ant-modal:visible", ".t-dialog__ctx:visible"):
            try:
                dialogs = frame.locator(selector)
                total = min(dialogs.count(), 5)
            except PlaywrightError:
                continue
            for index in range(total):
                dialog = dialogs.nth(index)
                try:
                    text = dialog.inner_text(timeout=1200)
                except PlaywrightError:
                    continue
                if "身份切换" not in text and not re.search(r"切换.{0,8}(企业|身份)", text):
                    continue
                buttons = dialog.locator(
                    "button:visible, .t-button:visible, .el-button:visible, [role=button]:visible")
                for label in ("确定", "确认切换", "确认", "是"):
                    button = buttons.filter(has_text=re.compile(rf"^\s*{label}\s*$")).last
                    try:
                        if button.count():
                            button.evaluate("element => element.click()", timeout=1000)
                            log(f"已触发身份切换确认框「{label}」")
                            return True
                    except PlaywrightError:
                        break
                # 定位器点不到时用 JS 直点（弹层可能在 iframe / 多层容器里）
                try:
                    clicked = frame.evaluate(
                        """() => {
                            const nodes = [...document.querySelectorAll(
                                '[role=dialog], .t-dialog, .el-dialog, .ant-modal, .t-dialog__ctx')];
                            const dialog = nodes.find(node => node.getClientRects().length &&
                                /身份切换|切换.{0,8}(企业|身份)/.test(node.innerText || ''));
                            if (!dialog) return '';
                            const button = [...dialog.querySelectorAll('button, .t-button, [role=button]')]
                                .find(item => item.getClientRects().length &&
                                    /^(确定|确认切换|确认|是)$/.test((item.innerText || '').trim()));
                            if (!button) return '';
                            button.click();
                            return (button.innerText || '').trim();
                        }"""
                    )
                    if clicked:
                        log(f"已点击身份切换确认框「{clicked}」")
                        return True
                except PlaywrightError:
                    continue
    return False


_IDENTITY_ROLE_ORDER = ("法定代表人", "财务负责人", "办税员", "开票员")
_IDENTITY_ROLE_TITLE = re.compile(r"^\s*身份类型(?:选择)?\s*$")
_IDENTITY_ROLE_BUTTON = re.compile(
    r"^\s*(?:确\s*定|确\s*认(?:\s*切\s*换)?|下\s*一\s*步|切\s*换|进\s*入)\s*$"
)


class IdentityRoleConfirmationRequired(RuntimeError):
    """身份选项弹窗需要手动点确定。"""

    def __init__(self, message: str, *, challenge: bool = False) -> None:
        super().__init__(message)
        self.challenge = challenge


def _identity_role_dialog(frame: Frame):
    return frame.locator(
        "[role=dialog]:visible,.t-dialog:visible,.t-dialog__ctx:visible,"
        ".el-dialog:visible,.ant-modal:visible"
    ).filter(has=frame.get_by_text(_IDENTITY_ROLE_TITLE)).last


def identity_role_pending(page: Page) -> bool:
    for frame in page.frames:
        try:
            if _identity_role_dialog(frame).is_visible():
                return True
        except PlaywrightError:
            continue
    return False


def _select_identity_role(page: Page) -> str:
    """税局切换企业后可能再弹「身份类型选择」：按权限从高到低自动选。

    返回选中的身份文案；没有该弹层返回空串。
    """
    if download_challenge_page(page) is not None:
        raise IdentityRoleConfirmationRequired(
            "检测到税局人机验证，需先由用户完成验证", challenge=True)
    for frame in page.frames:
        dialog = _identity_role_dialog(frame)
        try:
            if not dialog.is_visible():
                continue
            role = dialog.evaluate(
                """(dialog, roles) => {
                    const visible = (el) => {
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 &&
                            !el.closest(':disabled, [aria-disabled=true], .t-is-disabled, .is-disabled');
                    };
                    const nodes = [...dialog.querySelectorAll(
                        'label, .t-radio, .t-radio-button, .el-radio, [role=radio], input[type=radio]'
                    )].filter(visible);
                    const textOf = (el) => ((el.closest('label') || el).innerText || '').trim();
                    let chosen = null;
                    for (const role of roles) {
                        chosen = nodes.find(el => textOf(el) === role);
                        if (chosen) break;
                    }
                    if (!chosen) return null;
                    const input = chosen.matches('input[type=radio]') ? chosen
                        : (chosen.querySelector('input[type=radio]') ||
                           (chosen.closest('label') || {}).querySelector?.('input[type=radio]'));
                    if (input && !input.checked) (input.closest('label') || input).click();
                    if (!input && chosen.getAttribute('aria-checked') !== 'true') chosen.click();
                    return textOf(chosen);
                }""",
                list(_IDENTITY_ROLE_ORDER), timeout=1200,
            )
            if role is None:
                raise IdentityRoleConfirmationRequired("未识别到可用的办税身份选项")
            button = dialog.get_by_role("button", name=_IDENTITY_ROLE_BUTTON).last
            button.evaluate("el => el.click()", timeout=1200)
        except PlaywrightError as exc:
            if not page.is_closed() and identity_role_pending(page):
                raise IdentityRoleConfirmationRequired(
                    "未能点击「身份类型选择」的确定按钮") from exc
            continue
        log(f"已提交身份类型「{role or '默认选项'}」，正在等待税局切换")
        return role or "默认选项"
    return ""


def switch_enterprise(page: Page, company: str, tax_id: str, *, current_name: str = "",
                      on_step=None, hints: tuple[str, ...] = ()) -> Page | None:
    if page is None or page.is_closed() or not tax_id:
        return None
    home = goto_portal_home(page)
    switched, previous_home = _switch_enterprise_once(home, company, tax_id, current_name, on_step, hints)
    if switched is None and previous_home is not None and not previous_home.is_closed():
        _notify(on_step, f"税局仍显示原企业，正在从右上角重新切换到 {company}（再试一次）")
        switched, _ = _switch_enterprise_once(previous_home, company, tax_id, current_name,
                                              on_step, hints, reopen=True)
    return switched


def _switch_enterprise_once(home: Page, company: str, tax_id: str, current_name: str, on_step,
                            hints: tuple[str, ...], *, reopen: bool = False) -> tuple[Page | None, Page | None]:
    started = time.monotonic()
    directory = _open_identity_directory(home, current_name, on_step, hints=hints, reopen=reopen)
    if directory is None:
        return (_switch_enterprise_legacy(home, company, tax_id) if not reopen else None), None
    context = home.context
    want = tax_id.strip().upper()
    for rows in _identity_pages(directory, on_step):
        matches = [entry["row"] for entry in rows if entry["tax_id"] == want and entry["row"]["action"]]
        if len(matches) != 1:
            continue
        # 点击时再按税号定位，表格刷新或重新排序也不会点到另一行。
        fresh = [entry["row"] for entry in _enterprise_rows(directory)
                 if entry["tax_id"] == want and entry["row"]["action"]]
        if len(fresh) != 1:
            return None, None
        _notify(on_step, f"正在切换到 {company}")
        previous = {target: target.url for target in context.pages}
        # 账户中心是 Element UI：表格加载完的 .el-loading-mask 会以淡出态留在
        # DOM 上继续拦截点击（实测点「切换」报 intercepts pointer events）。
        # 先放开这类遮挡容器，再点。
        _clear_modal_blockers(directory)
        _row_action(fresh[0])
        break
    else:
        return None, None

    deadline = time.monotonic() + 40
    handled_roles: set[Page] = set()
    role_confirmation_needed = False
    return_attempted: set[Page] = set()
    submitted_at = None
    previous_home_seen_at = None
    previous_home = None
    new_home_attempted = False
    while time.monotonic() < deadline:
        pending = [target for target in reversed(context.pages)
                   if not target.is_closed() and (target is directory or previous.get(target) != target.url)]
        monitored = list(dict.fromkeys([*pending, home, directory]))
        excluded = set(context.pages) - set(monitored)
        challenge = next((candidate for candidate in monitored
                          if not candidate.is_closed() and download_challenge_page(
                              candidate, exclude_tabs=excluded, timeout=0.1)), None)
        if challenge is not None:
            _wait_download_verification(challenge, exclude_tabs=excluded)
            handled_roles.discard(challenge)
            continue
        for target in dict.fromkeys([*pending, home]):
            # 切换可能在当前账户中心标签内跳转，也可能新开标签；
            # 只按「新标签」找会漏掉同标签跳转，所以所有存活标签都检查。
            if target.is_closed():
                continue
            try:
                if is_portal_home(target):
                    if _confirmed_portal_identity(target, company, tax_id):
                        context._etax_switched_company = (company, tax_id)
                        log(f"已核验切换到 {company}（用时 {time.monotonic() - started:.1f} 秒）")
                        return target, None
                    if ((target in pending or submitted_at is not None) and current_name
                            and _confirmed_portal_identity(target, current_name, "")):
                        if previous_home is None or (target in pending and previous_home is home and target is not home):
                            previous_home_seen_at = time.monotonic()
                            previous_home = target
                if target not in pending:
                    continue
                if target not in handled_roles:
                    try:
                        if _select_identity_role(target):
                            handled_roles.add(target)
                            submitted_at = time.monotonic()
                            break
                    except IdentityRoleConfirmationRequired as exc:
                        if exc.challenge:
                            _wait_download_verification(target)
                            handled_roles.discard(target)
                            break
                        handled_roles.add(target)
                        role_confirmation_needed = True
                        deadline = max(deadline, time.monotonic() + 60)
                        log(f"{company}：{exc}")
                        _notify(on_step, f"请打开税局窗口，在「身份类型选择」中确认 {company} 的办税身份")
                        break
                if target in handled_roles and identity_role_pending(target):
                    continue
                if target not in handled_roles and _confirm_identity_switch_dialog(target):
                    submitted_at = time.monotonic()
                    break
                transitioned = (target not in previous or previous.get(target) != target.url)
                if _is_login_page(target) or any(
                    _menu_visible(target, label) for label in ("短信验证", "扫码验证", "请选择验证方式")
                ):
                    raise BusinessLoginRequired(target, "身份切换")
                # 单身份确认后可能直接跳转，多身份仍可能加载选择弹窗。
                if submitted_at is not None and time.monotonic() - submitted_at < 4:
                    continue
                if (target not in return_attempted
                        and ((transitioned or handled_roles or submitted_at is not None) and _directory_page(target)
                             or account_center_matches_company(target, company, tax_id))):
                    return_attempted.add(target)
                    switched = _returned_switched_portal(target, company, tax_id)
                    if switched is not None:
                        context._etax_switched_company = (company, tax_id)
                        log(f"从账户中心「返回」后已核验切换到 {company}")
                        return switched, None
                    if not new_home_attempted:
                        new_home_attempted = True
                        switched = _open_switched_portal_home(home, company, tax_id)
                        if switched is not None:
                            context._etax_switched_company = (company, tax_id)
                            log(f"新开办税首页后已核验切换到 {company}")
                            return switched, None
            except PlaywrightError:
                continue
        else:
            if pending:
                _wait_download_verification(pending[0], exclude_tabs=set(context.pages) - set(pending))
            if (previous_home_seen_at is not None
                    and previous_home is not home
                    and time.monotonic() - max(previous_home_seen_at, submitted_at or started) >= 5
                    and not any(identity_role_pending(target) for target in monitored if not target.is_closed())):
                return None, previous_home
        waiting = next((target for target in context.pages if not target.is_closed()), None)
        if waiting is None:
            break
        waiting.wait_for_timeout(250)
    if handled_roles:
        if any(not target.is_closed() and identity_role_pending(target) for target in handled_roles):
            raise RuntimeError(f"{company} 的办税身份确认未完成，请检查税局「身份类型选择」窗口")
        if previous_home is not None:
            return None, previous_home
        if role_confirmation_needed:
            raise RuntimeError(f"{company} 的办税身份确认未完成，请检查税局「身份类型选择」窗口")
        raise RuntimeError(f"已提交 {company} 的办税身份，税局未返回该企业的办税首页")
    return None, previous_home


def _switch_enterprise_legacy(page: Page, company: str, tax_id: str) -> Page | None:
    """在门户里点「切换企业」并选中目标税号。找不到入口或切不过去返回 None。"""
    if page is None or page.is_closed() or not tax_id:
        return None
    home = goto_portal_home(page)
    entry = None
    for label in _ENTERPRISE_SWITCH_LABELS:
        try:
            locator = home.get_by_text(label, exact=True).first
            if locator.count() and locator.is_visible():
                entry = locator
                break
        except PlaywrightError:
            continue
    if entry is None:
        return None
    try:
        entry.click(timeout=3000)
    except PlaywrightError:
        return None
    # 切换入口可能弹层或新开标签，等「选择企业」的表格出现
    deadline = time.time() + 12
    while time.time() < deadline:
        for target in [home, *home.context.pages]:
            if target.is_closed():
                continue
            try:
                body = page_text(target)
            except Exception:
                continue
            if "选择企业" in body and "统一社会信用代码" in body:
                try:
                    row = target.locator("tr").filter(has_text=tax_id).first
                    if not row.count():
                        return None
                    row.get_by_text("进入", exact=True).last.click(timeout=6000)
                    target.wait_for_timeout(1200)
                    if confirmed_enterprise_portal(target, company, tax_id):
                        return target
                except PlaywrightError:
                    return None
                break
        home.wait_for_timeout(400)
    return None


def logout_portal(page: Page) -> Page:
    """退出当前企业登录态，回到登录页。

    单公司同步按「换公司=退出旧企业+重新登录」处理（用户选的 B 方案）：
    比在账户中心里找身份切换稳，也不会把上一家的业务页留在浏览器里。
    返回可以用来登录的页面。
    """
    context = page.context
    home = page
    try:
        if not is_portal_home(home) and not is_enterprise_profile(home):
            home = goto_portal_home(home)
    except PlaywrightError:
        pass
    # 先试着点税局的「退出登录」；点不到再清 Cookie
    for label in ("退出登录", "退出"):
        try:
            hit = _visible_text(home, label)
        except PlaywrightError:
            hit = None
        if hit is not None:
            try:
                hit.click(timeout=3000)
                home.wait_for_timeout(1500)
                break
            except PlaywrightError:
                pass
    try:
        home.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }")
    except PlaywrightError:
        pass
    try:
        context.clear_cookies()
    except PlaywrightError:
        pass
    context._etax_expected_company = None
    context._etax_portal_home_url = ""
    context._etax_invoice_entry_error = None
    context._etax_invoice_entry_url = None
    keep = None
    for candidate in list(context.pages):
        if candidate.is_closed():
            continue
        if keep is None:
            keep = candidate
            continue
        try:
            candidate.close()
        except PlaywrightError:
            continue
    if keep is None:
        keep = context.new_page()
    try:
        _goto_with_retry(keep, config.ETAX_HOME, timeout=20000, attempts=1)
    except PlaywrightError:
        pass
    return keep


def scope_portal_tabs(page: Page, company: str, tax_id: str) -> None:
    """旧标签仅在正文标明本次所选企业时复用，后续由本次任务新开的标签可直接复用。"""
    excluded = set()
    for candidate in page.context.pages:
        if candidate is page or candidate.is_closed():
            continue
        body = page_text(candidate)
        if not any(s and s in body for s in (company, tax_id)):
            excluded.add(candidate)
    page.context._etax_excluded_tabs = excluded
    portal = _existing_tab(page, is_portal_home)
    page.context._etax_portal_home_url = portal.url if portal is not None else ""


def _can_reuse(page: Page) -> bool:
    return not page.is_closed() and page not in getattr(page.context, "_etax_excluded_tabs", ())


def _tab_foreign_company(page: Page) -> bool:
    """标签页里明确写着别的企业 → True。

    切企业后税局不会关掉上一家的 dppt 标签；这些页面结构完全正常，只按
    DOM 特征复用就会把上一家的发票/批次算到这一家头上（2.6.2 加的口径）。
    取不到正文时返回 False（放行），避免整页 iframe 的站点全部失效。
    """
    expected = getattr(page.context, "_etax_expected_company", None)
    if not isinstance(expected, tuple):
        return False
    if not isinstance(getattr(page.context, "_etax_switched_company", None), tuple):
        # 本次会话没真正切过主体时不做企业校验：多一层校验就多一次误伤
        # （页头没渲染出来时会被判成「别的企业」），单公司同步不该受影响。
        return False
    try:
        return portal_company_evidence(page, *expected) is False
    except Exception:
        return False


def _existing_tab(page: Page, ready, *, same_company: bool = False):
    for target in dict.fromkeys([page, *reversed(page.context.pages)]):
        try:
            if not _can_reuse(target) or not ready(target):
                continue
            if same_company and _tab_foreign_company(target):
                log("跳过属于其他企业的旧业务页标签")
                continue
            return target
        except PlaywrightError:
            continue
    return None


def _account_center(page: Page, card: str, seconds: int = 12) -> Page | None:
    """从门户首页的「税务数字账户」进账户中心，再找发票菜单。

    广东站实测：首页「发票业务」卡片跳到 dppt 子站，SSO token 为空时报
    「无权操作税务数字账户」；「税务数字账户」是门户内路由，稳定可用
    （申报表取件一直走这条，日志里从没失败过）。账户中心里同样挂着发票
    查询/勾选的菜单，所以作为进不去发票业务时的兜底入口。
    """
    if not _menu_visible(page, "税务数字账户"):
        return None
    try:
        target = _menu_page(page, "税务数字账户",
                            lambda p: is_invoice_dashboard(p) and _menu_visible(p, card),
                            seconds=seconds)
    except RuntimeError:
        return None
    return target


def _manual_invoice_entry(page: Page, card: str, seconds: int = 60,
                          *, login_required: bool = False) -> Page | None:
    """自动入口全失败时，请用户手工点一次「发票业务」。

    广东站实测：同一个入口，程序点会落到 dppt 的权限错误页，用户手工点却正常
    （点击前的门户路由状态不同）。这里只发提示、不抢窗口焦点——窗口自己弹到
    最前会打断用户正在做的事；用户点浏览器图标或任务栏即可看到。
    """
    action = ("在税务局窗口完成登录、选择企业，再点首页「热门服务」里的「发票业务」"
              if login_required else "在税务局窗口点首页「热门服务」里的「发票业务」")
    report(f"请{action}（{seconds} 秒内，可点「查看税局窗口」把它调到最前）")
    end = time.time() + seconds
    while time.time() < end:
        try:
            pages = [p for p in page.context.pages if not p.is_closed()]
        except PlaywrightError:
            break
        for target in [page, *reversed(pages)]:
            try:
                if _can_reuse(target) and is_invoice_dashboard(target) and _menu_visible(target, card):
                    activate_tab(target)
                    log("已接管用户手工打开的发票业务页")
                    return target
            except PlaywrightError:
                continue
        if not pages:
            break
        try:
            pages[-1].wait_for_timeout(500)
        except PlaywrightError:
            # SSO 标签会在跳转后自行关闭，等不到就换下一页继续找
            time.sleep(0.5)
    return None


def _invoice_home(page: Page, card: str, *, reuse: bool = True) -> Page:
    """各项导出共用一个发票工作台。用可见菜单识别实际接管的页面。

    reuse=False 时跳过工作台复用，强制从办税首页重新点「发票业务」：申报表
    下载、税务数字账户等页面的左侧菜单只有文本、点不动，只能重进一次。
    """
    def ready(target):
        return is_invoice_dashboard(target) and _menu_visible(target, card)

    def switched_portal(target):
        identity = getattr(target.context, "_etax_switched_company", None)
        return isinstance(identity, tuple) and confirmed_enterprise_portal(target, *identity)

    # 记下进入本次入口前已有的标签：只有这次尝试里新冒出来的登录页才算
    # 「会话真的断了」，之前留着给人登录的登录页不算，免得每次失败都弹窗。
    known_pages = {target for target in page.context.pages}

    if not reuse:
        log("跳过旧发票工作台，回办税首页重新进入「发票业务」")

    if reuse:
        dashboard = _existing_tab(page, ready, same_company=True)
        if dashboard is not None:
            page.context._etax_invoice_entry_error = None
            return dashboard
        # 已有发票工作台（菜单没展开到目标项也算）优先复用：调用方会走
        # 「发票查询统计 / 发票勾选确认」菜单导航，不必再点首页卡片触发 SSO。
        dashboard = _existing_tab(page, is_invoice_dashboard, same_company=True)
        if dashboard is not None:
            page.context._etax_invoice_entry_error = None
            return dashboard
        previous_error = getattr(page.context, "_etax_invoice_entry_error", None)
        if previous_error is not None:
            raise previous_error

    _close_profile_tabs(page)
    portal = _existing_tab(page, is_portal_home)
    if portal is not None:
        page = portal
        # 登录后复用的旧标签可能还是登录前的内存状态：点「发票业务」会被
        # 税局带 error=illegal 跳到账户中心。首次进业务前换一个新标签。
        if not (reuse and switched_portal(page)):
            # 新标签落到登录页不代表会话失效（实测：旧门户标签点卡片反而正常）。
            # 这里吞掉「请重新登录」，继续用现有门户标签进业务，避免第一步被判死。
            try:
                fresh = _fresh_portal_tab(page)
            except BusinessLoginRequired:
                log("新标签落回登录页，改为在现有门户标签继续进入「发票业务」")
                fresh = None
            if fresh is not None:
                page = fresh
    else:
        page = goto_portal_home(page)
    if is_enterprise_profile(page):
        page = goto_portal_home(page)

    # 北京首页的「发票业务」就在热门服务里，直接点；不要再点「我要办税」，
    # 那一级链接没有发票子菜单，点了只会触发 SSO 落到账户中心。
    if (is_portal_home(page)
            and (_menu_visible(page, "热门服务") or _menu_visible(page, "我的待办"))
            and not _wait_portal_ready(page, 10)):
        log("办税首页未出现「我要办税 + 热门服务」，仍尝试入口")

    try:
        return _menu_page(page, "发票业务", ready, seconds=20, stall=10)
    except RuntimeError as exc:
        _log_open_tabs(page)
        portal = _existing_tab(page, is_portal_home)
        if portal is None and not isinstance(exc, BusinessLoginRequired):
            recovered = goto_portal_home(page)
            if is_portal_home(recovered):
                portal = recovered
        manual_page = exc.page if isinstance(exc, BusinessLoginRequired) else (portal or page)
        if portal is not None:
            # 先换新标签再试一次；还不行才退到税务数字账户/人工。
            # 切过主体的公司以前一律跳过这一步（switched_portal 为真），
            # 结果切完主体第一次点卡片失败就直接判「需要重新登录」，
            # 用户被白要求登录一次。现在给一次静默重试，仍失败才找人。
            retry = None
            if not switched_portal(portal) or not getattr(page.context, "_etax_switched_retry_done", False):
                if switched_portal(portal):
                    page.context._etax_switched_retry_done = True
                try:
                    retry = _fresh_portal_tab(portal)
                except BusinessLoginRequired:
                    # 新标签落到登录页不等于会话已死（2.6.1 北京/广东实测：
                    # 旧标签点卡片反而能进），先接着试账户中心，别急着找人。
                    log("新标签没拿到 SSO，继续用现有门户标签尝试「税务数字账户」")
                    retry = None
            if retry is not None:
                try:
                    return _menu_page(retry, "发票业务", ready, seconds=20, stall=10)
                except RuntimeError as again:
                    log(f"换新标签重试发票业务失败：{again}")
                    page = portal = manual_page = retry
            account = _account_center(portal, card)
            if account is not None:
                page.context._etax_invoice_entry_error = None
                return account
        log(str(exc))
        if not isinstance(exc, BusinessLoginRequired):
            # 这次尝试里税局新开了登录页 → 会话确实断了，交给上层一次性
            # 登录；否则按普通失败处理，不打扰用户。
            fresh_login = [target for target in page.context.pages
                           if target not in known_pages and not target.is_closed()
                           and _is_login_page(target)]
            if fresh_login:
                page.context._etax_invoice_entry_error = None
                raise BusinessLoginRequired(fresh_login[0], "发票业务")
        if isinstance(exc, BusinessLoginRequired):
            # 需要重新登录时，别再让用户在「发票业务」卡片上手工点一次：
            # 上层 runner.recover_login 会一次性完成「登录 + 进入企业」并
            # 自动重试本步（2.6.2）。这里只保留现场。
            page.context._etax_invoice_entry_error = None
            raise
        manual = _manual_invoice_entry(manual_page, card)
        if manual is not None:
            return manual
        # 入口失败后保留现场。下一项先找已就绪的工作台，避免再次打开登录页。
        page.context._etax_invoice_entry_error = exc
        raise


def is_full_invoice_query(page: Page) -> bool:
    for frame in page.frames:
        try:
            query = frame.get_by_text("查询", exact=True).filter(visible=True).first
            query.wait_for(state="visible", timeout=250)
            body = frame.locator("body").inner_text(timeout=400)
            if "开票日期" in body and ("查询类型" in body or frame.locator(
                    "[aria-label='查询类型']:visible").first.get_attribute("aria-label", timeout=250) == "查询类型"):
                return True
        except PlaywrightError:
            continue
    return False


def enter_full_query(page: Page) -> Page:
    """沿本次菜单导航接管全量查询页，包括子标签和 iframe。"""
    existing = _existing_tab(page, is_full_invoice_query, same_company=True)
    if existing is not None:
        return existing
    home = _invoice_home(page, "发票查询统计")
    if not _menu_visible(home, "全量发票查询"):
        home = _expand_menu(home, "发票查询统计", lambda p: _menu_visible(p, "全量发票查询"))
    return _menu_page(home, "全量发票查询", is_full_invoice_query, seconds=20)


def select_direction(page: Page, direction: str) -> Frame | None:
    """定位实际查询控件，确认选中的发票方向。"""
    wanted = f"{direction}发票"
    _clear_modal_blockers(page)
    for frame in page.frames:
        control = frame.locator(
            "input:visible, select:visible, [role=combobox]:visible"
        ).evaluate_all("""controls => {
            for (const el of controls) el.removeAttribute('data-tax-qtype');
            const value = /^(开具|取得)(的)?发票$/;
            const label = /查询类型|发票方向/;
            const hit = controls.find(el => value.test(el.value || '') ||
                label.test(el.getAttribute('aria-label') || '') ||
                label.test(el.closest('.t-form__item,.el-form-item,.ant-form-item')?.innerText || ''));
            if (!hit) return false;
            hit.setAttribute('data-tax-qtype', '1');
            return true;
        }""")
        if not control:
            continue
        locator = frame.locator("[data-tax-qtype='1']")
        def selected() -> str:
            return locator.evaluate("""el => el.selectedOptions?.[0]?.textContent ||
                el.value || el.innerText || ''""").strip().replace("的发票", "发票")
        if selected() == wanted:
            return frame
        options = re.compile(rf"^\s*{direction}的?发票\s*$")
        try:
            if locator.evaluate("el => el.tagName") == "SELECT":
                for option in locator.locator("option").all():
                    label = option.text_content() or ""
                    if options.fullmatch(label):
                        locator.select_option(label=label, timeout=2500)
                        if selected() == wanted:
                            return frame
                        break
            else:
                locator.click(timeout=4000)
                option = frame.locator(".t-option:visible, .el-select-dropdown__item:visible, "
                                       "[role=option]:visible").filter(has_text=options).first
                if not option.count():
                    option = frame.get_by_text(options).first
                robust_click(option, 3000, "发票方向")
                if selected() == wanted:
                    return frame
        except Exception as exc:
            log(f"切换发票方向失败：{type(exc).__name__}")
    return None


def _invoice_type_control(page: Page):
    for frame in page.frames:
        frame.evaluate("""() => {
                document.querySelectorAll('[data-tax-invoice-types]').forEach(el =>
                    el.removeAttribute('data-tax-invoice-types'));
                const shown = el => el && el.getClientRects().length &&
                    getComputedStyle(el).visibility !== 'hidden';
                const selector = '.t-select__wrap,.t-select,.el-select,.ant-select,select,[role=combobox],input:not([type=hidden])';
                for (const label of document.querySelectorAll('label,span,div,dt')) {
                    const text = [...label.childNodes].filter(node => node.nodeType === 3)
                        .map(node => node.textContent).join('').trim() || label.textContent.trim();
                    if (!/^(票种|发票票种|发票种类|发票类型)$/.test(text.replace(/[：:*＊]/g, '').trim()) ||
                        !shown(label) || label.closest('table,[role=dialog]')) continue;
                    const item = label.closest('.t-form__item,.el-form-item,.ant-form-item') || label;
                    let field = shown(label.control) ? label.control : [...item.querySelectorAll(selector)].find(shown);
                    if (!field) {
                        for (let box = label.parentElement, depth = 0; box && depth < 3; box = box.parentElement, depth++) {
                            const fields = [...box.querySelectorAll(selector)].filter(shown);
                            const roots = fields.filter(el => !fields.some(parent => parent !== el && parent.contains(el)));
                            if (roots.length !== 1) continue;
                            field = roots[0];
                            break;
                        }
                    }
                    if (field) {
                        field.setAttribute('data-tax-invoice-types', '1');
                        break;
                    }
                }
            }""")
        control = frame.locator("[data-tax-invoice-types]").first
        if control.is_visible():
            return frame, control
        # 表头的 aria-label 也可能叫「票种」，放在最后兜底
        control = frame.get_by_label(re.compile(r"^\s*(发票)?(票种|种类|类型)\s*[：:]?\s*$")).first
        if control.is_visible():
            return frame, control
    return None


def _filter_invoice_types(page: Page, *, digital: bool) -> bool:
    """设置全量查询表单的票种。原件查询紧接着提交筛选条件。"""
    # 验证弹窗（「请进行安全验证」）盖住页面时下拉点不开也读不到选项，
    # 先走一遍提醒链等用户完成，再操作控件
    try:
        if _wait_download_verification(page):
            page.wait_for_timeout(1200)
    except (OriginalDownloadRejected, PlaywrightError):
        pass
    field = _invoice_type_control(page)
    if field is None:
        for frame in page.frames:
            expand = frame.get_by_text(re.compile(r"^\s*(展开|展开筛选|展开查询条件|更多筛选|更多条件)\s*$"))
            expand = expand.and_(frame.locator(":visible")).first
            if expand.count():
                expand.click(timeout=2500)
                for _ in range(8):
                    field = _invoice_type_control(page)
                    if field is not None:
                        break
                    page.wait_for_timeout(200)
                if field is not None:
                    break
    if field is not None:
        frame, control = field
        if control.evaluate("el => el.tagName === 'SELECT'"):
            options = control.locator("option").evaluate_all(
                "items => items.map(el => ({label: el.textContent.trim(), value: el.value, disabled: el.disabled}))")
            multiple = control.evaluate("el => el.multiple")
            values = [item["value"] for item in options if not item["disabled"] and
                      ("数电发票" in item["label"] if digital else item["label"] in ("全部", "全选", "请选择", ""))]
            if (digital and not values) or (not multiple and len(values) != 1):
                raise RuntimeError("票种控件无法设置所需范围")
            control.select_option(value=values, timeout=4000)
            return True

        inner_input = control.locator("input:visible").first
        trigger = inner_input if inner_input.count() else control
        options = frame.locator(
            ".t-select-option:visible, .t-option:visible, .el-select-dropdown__item:visible, "
            ".ant-select-item-option:visible, [role=option]:visible, "
            ".t-select__dropdown label:visible, .t-select__list label:visible")

        def state():
            return options.evaluate_all(r"""items => {
                const rows = items.filter(el => !items.some(item => item !== el && item.contains(el)));
                return rows.flatMap(el => {
                    const label = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!label || /^(全部|全选|请选择)$/.test(label)) return [];
                    const checkbox = el.matches('input[type=checkbox]') ? el : el.querySelector('input[type=checkbox]');
                    const aria = el.matches('[role=checkbox]') ? el : el.querySelector('[role=checkbox]');
                    const checked = checkbox ? checkbox.checked : aria?.hasAttribute('aria-checked')
                        ? aria.getAttribute('aria-checked') === 'true'
                        : el.getAttribute('aria-selected') === 'true' ||
                          el.getAttribute('aria-checked') === 'true' ||
                          !!el.querySelector('.t-is-checked,.is-checked,[aria-checked=true]') ||
                          el.matches('.t-is-selected,.t-is-checked,.t-select-option--selected,.is-selected,' +
                                     '.selected,.ant-select-item-option-selected');
                    return [{label, selected: checked,
                             disabled: !!checkbox?.disabled || el.matches('[aria-disabled=true],.t-is-disabled,.is-disabled')}];
                });
            }""")

        def open_options():
            if not options.count():
                trigger.click(timeout=4000)
            options.first.wait_for(state="visible", timeout=4000)

        # 先关掉可能残留的下拉，免得读到别的控件的选项
        try:
            page.keyboard.press("Escape")
        except PlaywrightError:
            pass
        page.wait_for_timeout(150)
        open_options()

        def read_options(timeout: float = 6.0) -> dict:
            """票种选项是异步渲染的：等选项连续两次不变再返回，避免只读到第一项。"""
            end = time.monotonic() + timeout
            last: dict = {}
            stable = 0
            current: dict = {}
            while time.monotonic() < end:
                current = {option["label"]: option for option in state()
                           if not option["disabled"]}
                if current and set(current) == set(last):
                    stable += 1
                    if stable >= 2 and (not digital or any("数电发票" in label for label in current)):
                        return current
                else:
                    stable = 0
                last = current
                page.wait_for_timeout(250)
            return current

        current = read_options()
        wanted = {label for label in current if "数电发票" in label} if digital else set()
        if digital and not wanted:
            # 票种多时下拉框是虚拟列表，数电发票可能在可视区外没渲染；分几次滚到底
            for _ in range(6):
                moved = frame.evaluate("""() => {
                    const lists = [...document.querySelectorAll(
                        '.t-select__dropdown,.t-select__list,.t-select__popup,' +
                        '.el-select-dropdown,.ant-select-dropdown')]
                        .filter(el => el.getClientRects().length);
                    let moved = false;
                    for (const el of lists) {
                        if (el.scrollHeight > el.clientHeight + 4) {
                            el.scrollTop = el.scrollTop + el.clientHeight * 0.8;
                            moved = true;
                        }
                    }
                    return moved;
                }""")
                page.wait_for_timeout(250)
                current = {option["label"]: option for option in state()
                           if not option["disabled"]}
                wanted = {label for label in current if "数电发票" in label}
                if wanted or not moved:
                    break
        if digital and not wanted and inner_input.count():
            # 有些省份把数电票放在分组里，叶子文案不带「数电发票」；
            # 用下拉框自带的搜索框输入「数电」，过滤后剩下的就是数电票。
            try:
                inner_input.fill("数电")
                page.wait_for_timeout(700)
                filtered = {option["label"]: option for option in state()
                            if not option["disabled"]}
                if filtered:
                    log("票种按「数电」过滤后：" + "、".join(list(filtered)[:8]))
                    current = filtered
                    wanted = set(filtered)
            except PlaywrightError:
                pass
        if digital and not wanted:
            labels = list(current)
            log("票种下拉选项：" + ("、".join(labels[:12]) or "无"))
            try:
                page.keyboard.press("Escape")
            except PlaywrightError:
                pass
            dump_snapshot(page, "票种_未找到数电发票")
            raise RuntimeError("票种下拉框中未找到数电发票"
                               + (f"（当前选项：{'、'.join(labels[:6])}）" if labels else ""))
        log(f"票种筛选：选中 {len(wanted)}/{len(current)} 项"
            + ("（" + "、".join(sorted(wanted)[:6]) + "）" if wanted else ""))
        for label, option in current.items():
            if option["selected"] == (label in wanted):
                continue
            open_options()
            pattern = re.compile(r"^\s*" + r"\s+".join(map(re.escape, label.split())) + r"\s*$")
            choices = options.filter(has_text=pattern)
            checkbox_label = choices.locator("label:visible").first
            choice = checkbox_label if checkbox_label.count() else choices.last
            choice.click(timeout=3000)
        # 回读一次，确认该选的都选上了（票种控件若是单选，只会留下最后一项）
        try:
            open_options()
            final = {option["label"] for option in state()
                     if option["selected"] and not option["disabled"]}
            if final and not wanted <= final:
                log(f"票种实际选中 {len(final)} 项，少于预期 {len(wanted)} 项（控件可能是单选）")
        except PlaywrightError:
            pass
        try:
            page.keyboard.press("Escape")
        except PlaywrightError:
            pass
        return True
    return False


def _invoice_types_text(page: Page) -> str:
    field = _invoice_type_control(page)
    if field is None:
        return ""
    _, control = field
    try:
        if control.evaluate("el => el.tagName === 'SELECT'"):
            return " ".join(control.locator("option:checked").all_inner_texts())
        return control.evaluate(
            """el => {
                const item = el.closest('.t-form__item,.el-form-item,.ant-form-item') || el.parentElement;
                return ((item && item.innerText) || '').replace(/\\s+/g, ' ');
            }""") or ""
    except PlaywrightError:
        return ""


def _ensure_invoice_types(page: Page, *, digital: bool = True) -> bool:
    """确认票种筛选已经生效；已生效时不再开合下拉框。

    原件要「数电发票」，明细要「全部」。切查询类型后税局未必保留票种，
    所以每次查询前读一下当前已选项，只在不对时重设。
    """
    if not digital:
        return True
    if "数电发票" in _invoice_types_text(page):
        return True
    # 下拉偶发读不全（虚拟列表未渲染完/弹窗遮挡/页面刷新中），失败重开一次
    for attempt in range(2):
        try:
            return _filter_invoice_types(page, digital=True)
        except RuntimeError as exc:
            if attempt == 1:
                raise
            log(f"票种筛选失败，重试：{exc}")
            try:
                page.keyboard.press("Escape")
            except PlaywrightError:
                pass
            page.wait_for_timeout(1200)


_INVOICE_QUERY_TIMEOUT = 45
_INVOICE_QUERY_BUTTON = "button:visible, [role=button]:visible, a:visible, .t-button:visible, .el-button:visible"
_INVOICE_EMPTY_TEXT = r"^(?:暂无数据|暂无发票|没有数据|无数据|未查询到(?:相关|符合条件的)?(?:数据|发票|记录)|查询无数据|无符合条件的(?:数据|记录))[。！!]?$"

_WATCH_INVOICE_RESULT = r"""
emptyPattern => {
    window.__etaxInvoiceResult?.disconnect();
    const emptyText = new RegExp(emptyPattern);
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const loadingSelector = '.t-loading__overlay,.t-loading--full,.el-loading-mask,.ant-spin-spinning';
    const emptySelector = 'tbody td[colspan],.t-table__empty,.el-table__empty-text,.ant-empty-description,' +
        '[role=alert],.t-dialog__body,.el-dialog__body,.ant-modal-body';
    const totalSelector = '.t-pagination__total,.el-pagination__total,.ant-pagination-total-text';
    const errorSelector = '[role=alert],.t-message,.el-message,.ant-message-notice,.t-dialog,.el-dialog,.ant-modal';
    const anyVisible = selector => [...document.querySelectorAll(selector)].some(visible);
    const snapshot = () => {
        const rows = [...document.querySelectorAll('tbody tr')].filter(row =>
            row.cells.length > 1 && visible(row) &&
            !row.closest('.t-table__empty,.el-table__empty-block,.ant-table-placeholder'));
        const empty = [...document.querySelectorAll(emptySelector)].some(el =>
            visible(el) && emptyText.test((el.textContent || '').trim())) ||
            [...document.querySelectorAll(totalSelector)].some(el => visible(el) && /共\s*0\s*条/.test(el.textContent));
        return {
            first: rows[0],
            signature: rows.length + ':' + rows.slice(0, 3).map(row => row.textContent).join('|'),
            state: empty && !rows.length ? 'empty' : rows.length ? 'rows' : ''
        };
    };
    const before = snapshot();
    const oldMessages = new Set([...document.querySelectorAll(errorSelector)]
        .filter(visible).map(el => (el.textContent || '').trim()));
    let last = before;
    let loading = anyVisible(loadingSelector);
    let sawLoading = false;
    let changedAt = performance.now();
    let changed = false;
    const inspect = () => {
        const current = snapshot();
        const busy = anyVisible(loadingSelector);
        sawLoading ||= busy && !loading;
        if (current.first !== last.first || current.signature !== last.signature ||
            current.state !== last.state || busy !== loading) {
            changedAt = performance.now();
        }
        changed ||= current.first !== before.first || current.signature !== before.signature ||
            current.state !== before.state;
        last = current;
        loading = busy;
        const error = [...document.querySelectorAll(errorSelector)].find(el => {
            const text = (el.textContent || '').trim();
            return visible(el) && !oldMessages.has(text) &&
                /查询失败|查询超时|请求超时|系统繁忙|系统异常|服务异常/.test(text);
        });
        if (error) return 'error';
        return !loading && performance.now() - changedAt >= 300
            ? {state: current.state, fresh: changed || sawLoading} : false;
    };
    const observer = new MutationObserver(inspect);
    observer.observe(document.body, {subtree: true, childList: true, characterData: true,
        attributes: true, attributeFilter: ['class', 'style', 'hidden']});
    window.__etaxInvoiceResult = {
        inspect,
        disconnect: () => observer.disconnect()
    };
    return true;
}
"""


class InvoiceQueryTimeout(RuntimeError):
    """全量查询未产生本次请求的结果。"""


class _InvoiceQueryRequests:
    """跟踪查询提交之后，该表单发出的税局业务请求。"""

    def __init__(self, frame: Frame):
        self.frame = frame
        host = urlsplit(frame.url).hostname or ""
        self.remote = host.endswith(".chinatax.gov.cn")
        self.pending: set[Request] = set()
        self.succeeded = False
        self.completed_at = 0.0

    def start(self, request: Request) -> None:
        if request.resource_type not in {"xhr", "fetch"}:
            return
        address = urlsplit(request.url)
        if self.remote and not (address.hostname or "").endswith(".chinatax.gov.cn"):
            return
        try:
            if request.frame is self.frame:
                self.pending.add(request)
        except PlaywrightError:
            pass

    def finish(self, request: Request) -> None:
        if request in self.pending:
            self.pending.remove(request)
            self.completed_at = time.monotonic()
            response = request.existing_response
            self.succeeded |= request.failure is None and response is not None and response.ok


def _discard_invoice_tab(page: Page) -> None:
    """移除失去响应的查询页，保留门户和已经核验的企业身份。"""
    context = page.context
    if page.is_closed():
        return
    try:
        if len(context.pages) == 1:
            context.new_page()  # 持久化浏览器关闭最后一页时会退出
        page.close()
    except PlaywrightError:
        excluded = getattr(context, "_etax_excluded_tabs", ())
        context._etax_excluded_tabs = set(excluded) | {page}


def _wait_invoice_result(page: Page, frame: Frame, other_tabs: set[Page],
                         requests: _InvoiceQueryRequests) -> str:
    deadline = time.monotonic() + _INVOICE_QUERY_TIMEOUT
    check_verification_at = 0.0
    while time.monotonic() < deadline:
        try:
            handle = frame.wait_for_function(
                "() => window.__etaxInvoiceResult?.inspect() || false",
                polling=150, timeout=min(1200, max(1, (deadline - time.monotonic()) * 1000)))
            result = handle.json_value()
            handle.dispose()
        except PlaywrightTimeout:
            result = {}
        state = result if isinstance(result, str) else result.get("state")
        if state == "error":
            return state
        now = time.monotonic()
        settled = not requests.pending and now - requests.completed_at >= 0.35
        fresh = isinstance(result, dict) and result.get("fresh")
        if settled and state == "rows" and fresh:
            return state
        if settled and state == "empty" and (requests.succeeded or (fresh and not requests.remote)):
            return state
        if now >= check_verification_at and now < deadline:
            check_verification_at = now + 2.5
            if _wait_download_verification(page, preferred_frame=frame, exclude_tabs=other_tabs):
                deadline = time.monotonic() + _INVOICE_QUERY_TIMEOUT
        remaining = deadline - time.monotonic()
        if remaining > 0 and result:
            page.wait_for_timeout(min(180, remaining * 1000))
    raise InvoiceQueryTimeout(f"等待本次发票查询结果超时（{_INVOICE_QUERY_TIMEOUT:g} 秒）")


def do_query(page: Page, d1: str, d2: str, direction: str,
             *, digital_types: bool | None = None) -> Page | None:
    """查询指定方向与日期。

    digital_types=None：不碰票种（明细导出，空=全部）。
    digital_types=True：确保只筛「数电发票」（原件导出）。
    digital_types=False：恢复全部票种。

    查询类型/票种/日期确认失败时，先回办税首页重新进入「发票业务」再试一次
    （页面残留的弹层、失效的工作台标签都会导致控件确认失败，重进最有效）。
    """
    if page is None:
        return None
    for attempt in range(2):
        try:
            page = enter_full_query(page)
            frame = select_direction(page, direction)
            if frame is None:
                # 上一步的票种/日期下拉可能还开着，遮住了查询类型控件
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                except PlaywrightError:
                    pass
                frame = select_direction(page, direction)
                if frame is None:
                    raise RuntimeError(f"未能确认查询类型为「{direction}发票」")
            if digital_types is not None:
                _ensure_invoice_types(page, digital=digital_types)
            if not set_query_range(page, d1, d2):
                raise RuntimeError(f"未能确认发票查询日期为 {d1} 至 {d2}")
            break
        except BusinessLoginRequired:
            # 需要重新登录时，「回办税首页重进」只会再撞一次同样的墙；
            # 直接交给上层一次性完成登录+选企业（2.6.2）。
            raise
        except RuntimeError as exc:
            if attempt == 0:
                log(f"查询准备失败（{exc}），回办税首页重新进入「发票业务」后重试")
                try:
                    page = _invoice_home(page, "发票查询统计", reuse=False)
                except (RuntimeError, PlaywrightError) as home_exc:
                    log(f"回办税首页失败：{home_exc}")
                    raise
                continue
            raise
    other_tabs = set(page.context.pages) - {page}
    requests = _InvoiceQueryRequests(frame)
    listeners = {
        "request": requests.start, "requestfinished": requests.finish, "requestfailed": requests.finish,
    }
    watch_installed = False
    try:
        report(f"正在提交{direction}发票查询（{d1} 至 {d2}）")
        frame.wait_for_function(_WATCH_INVOICE_RESULT, arg=_INVOICE_EMPTY_TEXT, polling=150, timeout=2500).dispose()
        watch_installed = True
        query = frame.locator(_INVOICE_QUERY_BUTTON).filter(has_text=re.compile(r"^\s*查询\s*$")).first
        for event, handler in listeners.items():
            page.on(event, handler)
        query.click(timeout=4000, no_wait_after=True)
        report(f"已提交{direction}发票查询，正在等待本次结果")
        state = _wait_invoice_result(page, frame, other_tabs, requests)
        if state == "error":
            raise InvoiceQueryTimeout("税局提示本次发票查询失败或服务繁忙")
    except PlaywrightTimeout as exc:
        _discard_invoice_tab(page)
        raise InvoiceQueryTimeout(f"{direction}发票查询页未能提交请求") from exc
    except (InvoiceQueryTimeout, OriginalDownloadRejected, PlaywrightError):
        _discard_invoice_tab(page)
        raise
    finally:
        if watch_installed:
            for event, handler in listeners.items():
                page.remove_listener(event, handler)
            if not page.is_closed():
                try:
                    frame.wait_for_function("() => { window.__etaxInvoiceResult?.disconnect(); return true; }",
                                            timeout=1200).dispose()
                except PlaywrightError:
                    pass
    page._etax_invoice_result = (frame, state)
    report(f"{direction}发票查询完成" + ("，税局返回无数据" if state == "empty" else "，已取得结果表"))
    return page


# ---------------------------------------------------------------------------
# 导出收口：下载事件 + 目录兜底 + 异步提示识别
# ---------------------------------------------------------------------------
ASYNC_HINTS = ("任务已提交", "请到批量", "导入导出进度", "稍后", "下载中心", "导出中")
SUCCESS_HINTS = ("导出成功", "下载成功", "已导出")
# 页面已经明确表示「导不出来」时，别再白等 60 秒
EXPORT_FAIL_HINTS = ("导出失败", "导出异常", "请选择要导出", "没有可导出", "无可导出",
                     "请先查询", "查询无数据", "请点击导出")


def _export_fail_watch(page: Page, started: float, grace: float = 8.0, *, frame: Frame | None = None):
    """返回一个回调：点完导出 N 秒后仍无文件、且页面已提示失败 → True。"""
    cache = {"at": 0.0, "hit": False}

    def check() -> bool:
        now = time.time()
        if now - started < grace:
            return False
        if now - cache["at"] < 2.0:
            return cache["hit"]
        cache["at"] = now
        try:
            text = (frame or page).locator("body").inner_text(timeout=1200)
        except Exception:
            return False
        cache["hit"] = any(h in (text or "") for h in EXPORT_FAIL_HINTS)
        return cache["hit"]
    return check


def _export_wait(page: Page, extensions: set[str], timeout: int = 120,
                 tag: str = "导出", captured_from: int = 0,
                 dir_before: set[str] | None = None,
                 sys_before: set[str] | None = None, *,
                 frame: Frame | None = None, other_tabs: set[Page] | None = None,
                 captured_files: list[Path] | None = None) -> list[Path]:
    """点完导出后统一收口：先等下载事件，再扫目录，最后识别异步提示。

    注意：captured_from / dir_before 必须在【点击导出之前】取，否则下载已完成，
    基准被抬高，永远等不到新文件。
    """
    started = time.time()
    last_check = {"at": 0.0}

    def check_verification() -> None:
        # 每 3 秒看一次，别让文本扫描拖慢下载等待
        now = time.monotonic()
        if now - last_check["at"] < 3:
            return
        last_check["at"] = now
        _wait_download_verification(page, preferred_frame=frame, exclude_tabs=other_tabs)

    files = wait_any_download(page, captured_from, dir_before or set(),
                              sys_before=sys_before, timeout=timeout, extensions=extensions,
                              abort=_export_fail_watch(page, started, frame=frame),
                              on_tick=check_verification, captured_files=captured_files)
    if files:
        return files

    if frame is not None:
        # 明细查询页可能已经失去响应，诊断快照会重新逐帧执行 JS。
        try:
            text = frame.locator("body").inner_text(timeout=1200)
        except PlaywrightError:
            text = ""
        if any(hint in text for hint in EXPORT_FAIL_HINTS):
            raise RuntimeError("税局提示发票明细导出失败")
        if any(hint in text for hint in ASYNC_HINTS):
            raise RuntimeError("税局提示发票明细已转入后台，本次未收到下载文件")
        raise RuntimeError("等待税局发票明细下载超时")

    text = page_text(page)
    hits_fail = [h for h in EXPORT_FAIL_HINTS if h in text]
    if hits_fail:
        log(f"页面提示导出失败（{'/'.join(hits_fail)}），已提前结束等待。")
        dump_snapshot(page, f"{tag}_导出失败")
        return []
    hits_async = [h for h in ASYNC_HINTS if h in text]
    if hits_async:
        log(f"检测到异步任务提示：{'/'.join(hits_async)}（导出可能进「批量导入导出进度查询」）")
        dump_snapshot(page, f"{tag}_异步提示")
    else:
        log("既无下载也无异步提示，落盘诊断快照。")
        dump_snapshot(page, f"{tag}_无响应")
    return []


# ---------------------------------------------------------------------------
# 任务 1/2：发票明细 Excel
# ---------------------------------------------------------------------------
def export_invoice_detail(page: Page, direction: str = "开具", on_step=None) -> list[Path]:
    """导出明细。票种保持默认「全部」——不选就是全选，别在这里开合下拉框。"""
    log(f"=== 导出发票明细：{direction}发票 ===")
    files = []
    empty_windows: list[str] = []
    errors: list[str] = []
    windows = list(_date_windows(*_ask_range()))
    for idx, (d1, d2) in enumerate(windows):
        _notify(on_step, f"正在查询{direction}发票（{d1} 至 {d2}）{span_note(windows, idx)}")
        pending = deque([(d1, d2, direction == "取得")])
        while pending:
            start, end, retry = pending.popleft()
            try:
                queried = do_query(page, start, end, direction)
                if queried is None:
                    raise RuntimeError("未进入全量发票查询结果页")
                page = queried
                files.extend(_export_invoice_detail_window(page, direction, start, end, on_step))
            except InvoiceNoData:
                empty_windows.append(f"{start} 至 {end}")
            except BusinessLoginRequired:
                # 不能吞成「某区间失败」：上层要靠这个异常类型去触发一次登录恢复
                # （2026-12-15 实测：被包成 RuntimeError 后，第一步直接失败 28 秒，
                # 后面的步骤反而正常——其实根本不需要登录）。
                raise
            except (PlaywrightError, RuntimeError, OSError) as exc:
                if retry and isinstance(exc, InvoiceQueryTimeout):
                    first, last = date.fromisoformat(start), date.fromisoformat(end)
                    if (last - first).days >= 90:
                        middle = first + (last - first) // 2
                        pending.extend(((start, middle.isoformat(), False),
                                        ((middle + timedelta(days=1)).isoformat(), end, False)))
                        _notify(on_step, f"{start} 至 {end} 查询未完成，改用新页面分两段重试")
                    else:
                        pending.append((start, end, False))
                        _notify(on_step, f"{start} 至 {end} 查询未完成，改用新页面重试一次")
                    continue
                message = f"{start} 至 {end}：{human_error(exc)}"
                errors.append(message)
                _notify(on_step, message, warning=True)
    if not files and errors:
        raise RuntimeError(errors[-1])
    if not files and empty_windows:
        raise InvoiceNoData(
            f"{'、'.join(empty_windows)} 未查询到{direction}发票，该期间没有开票记录，无需导出")
    return files


def _export_invoice_detail_window(page: Page, direction: str, d1: str, d2: str,
                                 on_step=None) -> list[Path]:
    frame, state = page._etax_invoice_result
    if state == "empty":
        raise InvoiceNoData(f"{d1} 至 {d2} 未查询到{direction}发票（该期间没有开票记录）")

    _notify(on_step, f"正在提交{direction}发票明细导出（{d1} 至 {d2}）")
    other_tabs = set(page.context.pages) - {page}
    captured_files: list[Path] = []
    page._etax_detail_downloads = captured_files
    try:
        export = frame.locator(_INVOICE_QUERY_BUTTON).filter(has_text=re.compile(r"^\s*导出(?:明细)?\s*$")).first
        export.click(timeout=4500, no_wait_after=True)
        all_rows = frame.get_by_text(re.compile(r"^\s*(导出全部|全部导出|导出所有)\s*$")).filter(visible=True).first
        try:
            all_rows.wait_for(state="visible", timeout=1500)
        except PlaywrightTimeout:
            log("未显示「导出全部」，等待直接导出的下载")
        else:
            all_rows.click(timeout=3500, no_wait_after=True)
        _notify(on_step, f"正在等待税局返回{direction}发票明细文件")
        files = _export_wait(page, {".xlsx", ".xls", ".zip"}, timeout=150,
                             frame=frame, other_tabs=other_tabs, captured_files=captured_files)
    except (PlaywrightError, RuntimeError, OSError):
        _discard_invoice_tab(page)
        raise
    finally:
        page._etax_detail_downloads = None
    files = prefer_named(files)
    named: list[Path] = []
    for f in files:
        target = f.with_name(f"发票明细_{direction}_{d1}_{d2}{f.suffix}")
        try:
            if target != f:
                f.rename(target)
        except Exception:
            target = f
        named.append(target)
    return archive(named, f"发票明细-{direction}", tag=direction)


# ---------------------------------------------------------------------------
# 任务 3/4/5：电子发票原件 PDF / OFD / XML
# ---------------------------------------------------------------------------
def select_all_rows(page: Page) -> int:
    """点表头 label.t-checkbox 真正全选（直接改 input.checked 不会触发行选中）。"""
    for attempt in range(3):
        for frame in page.frames:
            try:
                # JS 直点，避免定位器在重渲染时白等 6 秒
                hit = frame.evaluate(
                    """() => {
                        const cands = [...document.querySelectorAll(
                            'thead label.t-checkbox, thead label.el-checkbox, thead label.ant-checkbox-wrapper, ' +
                            'thead input[type=checkbox], thead [role=checkbox]')];
                        const el = cands.find(x => {
                            const r = x.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        });
                        if (!el) return false;
                        const input = el.matches('input') ? el : el.querySelector('input');
                        if (el.getAttribute('aria-checked') !== 'true' &&
                            (!input?.checked || input.indeterminate)) el.click();
                        // label 的 JS click 在部分框架里只改原生 checked，不触发
                        // TDesign 的 change 处理器，表头看着勾上了但行没选中。
                        // 补发 input/change，让表格按框架自己的逻辑重算选中行。
                        const box = input || el.querySelector('input');
                        if (box) {
                            box.checked = true;
                            box.dispatchEvent(new Event('input', {bubbles: true}));
                            box.dispatchEvent(new Event('change', {bubbles: true}));
                        }
                        return true;
                    }"""
                )
                if not hit:
                    continue
                for _ in range(10):
                    n = frame.evaluate(
                        """() => new Set([...document.querySelectorAll(
                            'tbody input[type=checkbox]:checked, tbody [role=checkbox][aria-checked=true]'
                        )].map(el => el.closest('tr')).filter(tr => tr?.getClientRects().length)).size"""
                    )
                    if n:
                        log(f"已全选当前页 {n} 行。")
                        return int(n)
                    page.wait_for_timeout(250)
            except Exception:
                continue
        page.wait_for_timeout(400)
    log("全选失败。")
    return 0


def _click_dialog_confirm(page: Page) -> bool:
    """在「文件下载类型」弹窗内部点确认（JS 直点，避免定位器超时）。"""
    js = """
    () => {
        const btns = [...document.querySelectorAll('button, .t-button, [role=button]')];
        const cands = btns.filter(b => {
            const t = (b.innerText || '').trim();
            const r = b.getBoundingClientRect();
            return (t === '确认' || t === '确定') && r.width > 0 && r.height > 0;
        });
        // 弹窗按钮通常在视口中下部：取 y 最大的那个（最靠下的可见确认）
        cands.sort((a, b) => b.getBoundingClientRect().top - a.getBoundingClientRect().top);
        for (const b of cands.slice(0, 3)) {
            let p = b, ok = false;
            for (let i = 0; i < 6 && p; i++) {
                if ((p.innerText || '').includes('PDF文件')) { ok = true; break; }
                p = p.parentElement;
            }
            if (ok) { b.click(); return 'ok'; }
        }
        return '';
    }
    """
    for _ in range(3):
        # 方案 0：Playwright 定位器 + force 点击（跳过可点击性检查，直接派发真实鼠标事件）
        try:
            dlg = page.locator(".t-dialog").filter(has_text="文件下载类型").last
            if dlg.count():
                btn = dlg.get_by_role("button", name="确认").first
                if btn.count():
                    btn.click(force=True, timeout=5000)
                    page.wait_for_timeout(1500)
                    try:
                        still = "文件下载类型" in page.evaluate("() => document.body.innerText")
                    except Exception:
                        still = False
                    if not still:
                        log("下载弹窗已关闭（force 点击）。")
                        return True
                    log("force 点击后弹窗仍在。")
        except Exception as exc:
            log(f"force 点击失败：{type(exc).__name__}")

        # 方案 1：聚焦后回车
        box = None
        try:
            box = page.evaluate(
                """() => {
                    const btns = [...document.querySelectorAll('button, .t-button, [role=button]')];
                    const c = btns.filter(b => {
                        const t = (b.innerText || '').trim();
                        const r = b.getBoundingClientRect();
                        return (t === '确认' || t === '确定') && r.width > 0 && r.height > 0;
                    });
                    if (!c.length) return null;
                    c.sort((a, b) => b.getBoundingClientRect().top - a.getBoundingClientRect().top);
                    for (const b of c.slice(0, 3)) {
                        let p = b, ok = false;
                        for (let i = 0; i < 6 && p; i++) {
                            if ((p.innerText || '').includes('PDF文件')) { ok = true; break; }
                            p = p.parentElement;
                        }
                        if (ok) {
                            const r = b.getBoundingClientRect();
                            return {x: r.left + r.width / 2, y: r.top + r.height / 2};
                        }
                    }
                    return null;
                }"""
            )
        except Exception:
            box = None
        if box:
            # 方案 1：让按钮获得焦点后按回车（绕开坐标/遮挡问题）
            try:
                focused = page.evaluate(
                    """() => {
                        const btns = [...document.querySelectorAll('button, .t-button, [role=button]')];
                        const c = btns.filter(b => {
                            const t = (b.innerText || '').trim();
                            const r = b.getBoundingClientRect();
                            return (t === '确认' || t === '确定') && r.width > 0 && r.height > 0;
                        });
                        c.sort((a, b) => b.getBoundingClientRect().top - a.getBoundingClientRect().top);
                        if (!c.length) return false;
                        c[0].focus();
                        return document.activeElement === c[0];
                    }"""
                )
                if focused:
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(1200)
            except Exception:
                pass
            # 方案 2：真实鼠标点击
            try:
                page.mouse.click(box["x"], box["y"])
                log(f"已鼠标点击弹窗确认 ({box['x']:.0f},{box['y']:.0f})")
            except Exception as exc:
                log(f"鼠标点击失败：{type(exc).__name__}")
        else:
            try:
                page.evaluate(js)
            except Exception:
                pass
        page.wait_for_timeout(1600)
        try:
            still = "文件下载类型" in page.evaluate("() => document.body.innerText")
        except Exception:
            still = False
        if not still:
            log("下载弹窗已关闭。")
            return True
        log("弹窗未关闭，重试。")
        page.wait_for_timeout(500)
    return False


_DLG_FIND_JS = r"""
() => {
    const visible = (el) => {
        if (!el) return false;
        // checkVisibility 会连带检查祖先的 display/visibility/opacity：
        // 税局关弹窗用的是父层淡出，只查自身 computedStyle 会误判为仍可见。
        try {
            if (el.checkVisibility && !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
        } catch (e) { /* 老内核走下面的兜底判断 */ }
        if (!el.getClientRects().length) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
        const r = el.getBoundingClientRect();
        if (r.width < 80 || r.height < 35) return false;
        if (r.right <= 0 || r.bottom <= 0 || r.left >= innerWidth || r.top >= innerHeight) return false;
        return true;
    };
    const cands = [...document.querySelectorAll(
        '.t-dialog, .el-dialog, .ant-modal, .layui-layer, [role=dialog], [aria-modal=true]'
    )].filter(d => visible(d) && [...d.querySelectorAll('label')].some(label =>
        /^(PDF|OFD|XML)(\s*文件|\s*格式)?$/i.test((label.innerText || '').trim())
    ));
    document.querySelectorAll('[data-etax-dlg]').forEach(x => x.removeAttribute('data-etax-dlg'));
    const d = cands[cands.length - 1];
    if (!d) return null;
    d.setAttribute('data-etax-dlg', '1');
    const r = d.getBoundingClientRect();
    return { w: Math.round(r.width), h: Math.round(r.height) };
}
"""


def _find_download_dialog(page: Page):
    """只认「可见且包含文件下载类型」的最上层弹窗，并打上标记供后续操作。"""
    try:
        for frame in page.frames:
            if info := frame.evaluate(_DLG_FIND_JS):
                return {**info, "frame": frame}
    except Exception:
        return None


def _dlg_click(page: Page, text: str) -> bool:
    try:
        info = _find_download_dialog(page)
        return bool(info and info["frame"].evaluate(
            """([t]) => {
                const d = document.querySelector('[data-etax-dlg]');
                if (!d) return false;
                const nodes = [...d.querySelectorAll('label, button, .t-button, [role=button], span')];
                const el = nodes.find(x => x.getClientRects().length &&
                    !x.closest(':disabled, [aria-disabled=true], .t-is-disabled, .is-disabled') &&
                    (x.innerText || '').trim() === t);
                if (!el) return false;
                el.click();
                return true;
            }""",
            [text],
        ))
    except Exception:
        return False


def _dlg_state(page: Page) -> list[dict]:
    try:
        info = _find_download_dialog(page)
        return (info and info["frame"].evaluate(
            """() => {
                const d = document.querySelector('[data-etax-dlg]');
                if (!d) return [];
                return [...d.querySelectorAll('label')]
                  .map(l => ({t:(l.innerText||'').trim(), c: !!(l.querySelector('input')||{}).checked}))
                  .filter(x => x.t);
            }"""
        )) or []
    except Exception:
        return []


_SUBMIT_OK_JS = """
() => {
    const nodes = [...document.querySelectorAll(
      '.t-dialog, .el-dialog, .ant-modal, [role=dialog], .t-message, .el-message, .ant-message-notice, [role=alert]'
    )];
    return nodes.some(d => {
        try {
            if (d.checkVisibility && !d.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
        } catch (e) { /* 兜底 */ }
        const r = d.getBoundingClientRect();
        if (!r.width || !r.height) return false;
        return /提交成功|已(?:自动)?转入后台处理|请.{0,16}批量导入导出进度查询/.test(d.innerText || '');
    });
}
"""


def _submit_ok(page: Page) -> bool:
    """税局提交成功后弹「提交成功，已转入后台处理」，这是最可靠的胜利条件。"""
    try:
        return any(frame.evaluate(_SUBMIT_OK_JS) for frame in page.frames)
    except Exception:
        return False


def _dlg_primary(page: Page) -> bool:
    """兜底点弹窗主按钮：文案不是「确认/确定」时（如「确认下载」）也能提交。"""
    try:
        info = _find_download_dialog(page)
        return bool(info and info["frame"].evaluate(
            """() => {
                const d = document.querySelector('[data-etax-dlg]');
                if (!d) return false;
                const btns = [...d.querySelectorAll('button, .t-button, [role=button]')]
                  .filter(b => {
                      const r = b.getBoundingClientRect();
                      return r.width > 0 && r.height > 0 && !b.disabled;
                  });
                const hit = btns.find(b => /确认|确定|提交|下载/.test((b.innerText || '').trim()))
                         || btns[btns.length - 1];
                if (!hit) return false;
                hit.click();
                return true;
            }"""
        ))
    except Exception:
        return False


def _dismiss_submit_notice(page: Page) -> None:
    """关掉「提交成功」提示，否则它会盖住下一步的「下载」按钮。"""
    if not _submit_ok(page):
        return
    for text in ("我知道了", "确定"):
        if click_text(page, text, exact=True):
            page.wait_for_timeout(400)
            if not _submit_ok(page):
                return
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    page.wait_for_timeout(300)


def _clear_modal_blockers(page: Page) -> tuple[int, int]:
    """清掉上一步下载遗留的弹窗与全屏遮罩。

    广东站提交成功后的 dialog 容器（.t-dialog__position）在主弹窗淡出后仍留在
    DOM 里覆盖全屏，Playwright 点任何按钮都会报
    「<div class="t-dialog__position ..."> intercepts pointer events」
    （2.2.3 实测：开具原件 6 月那页整页没提交，切换发票方向也超时）。
    有内容的提示弹窗尽量点掉，无内容的容器直接放开事件。
    """
    clicked = masked = 0
    for frame in page.frames:
        try:
            result = frame.evaluate(
                """() => {
                const vis = (el) => {
                    try {
                        if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}))
                            return false;
                    } catch (e) { /* 老内核 */ }
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const hint = /提交成功|导出成功|下载成功|已受理|已转入后台|下载任务|温馨提示/;
                let clicked = 0, masked = 0;
                const boxes = document.querySelectorAll(
                    '.t-dialog__position, .t-dialog__mask, .el-overlay, .ant-modal-mask, .ant-modal-root,'
                    + '.el-loading-mask, [class*=loading-mask],'
                    + '[class*=statistics-infobox], [class*=info-box], [class*=float-panel],'
                    + '[class*=guide-mask], [class*=page-guide]');
                for (const pos of boxes) {
                    if (!vis(pos)) continue;
                    // 统计卡片/引导浮层：不点、只放开事件，避免挡住下拉与按钮
                    if (!pos.classList.contains('t-dialog__position')
                        && !pos.classList.contains('t-dialog__mask')
                        && !pos.classList.contains('el-overlay')
                        && !pos.classList.contains('ant-modal-mask')
                        && !pos.classList.contains('ant-modal-root')) {
                        pos.style.setProperty('pointer-events', 'none', 'important');
                        masked++;
                        continue;
                    }
                    const dlg = pos.querySelector('.t-dialog, .el-dialog, .ant-modal, [role=dialog]');
                    const alive = dlg && vis(dlg);
                    const text = alive ? ((dlg.innerText || '').slice(0, 200)) : '';
                    if (alive && hint.test(text)) {
                        const btn = [...dlg.querySelectorAll('button, .t-button, [role=button], span, a')]
                            .find(b => b.getClientRects().length &&
                                  /^(我知道了|确定|关闭|知道了|取消)$/.test((b.innerText || '').trim()));
                        if (btn) { btn.click(); clicked++; continue; }
                    }
                    if (text.trim()) continue;   // 有内容的弹窗不动
                    pos.style.setProperty('pointer-events', 'none', 'important');
                    masked++;
                }
                return [clicked, masked];
                }"""
            )
            if result:
                clicked += int(result[0] or 0)
                masked += int(result[1] or 0)
        except (PlaywrightError, TypeError, ValueError):
            continue
    if clicked or masked:
        log(f"清理上一步遗留弹窗：点掉 {clicked} 个、放开遮挡容器 {masked} 个")
    return clicked, masked


def _dlg_confirm(page: Page) -> bool:
    before = _submit_ok(page)
    if not (_dlg_click(page, "确认") or _dlg_click(page, "确定") or _dlg_primary(page)):
        return False
    deadline = time.monotonic() + 9
    while time.monotonic() < deadline:
        if not _find_download_dialog(page) or (not before and _submit_ok(page)):
            return True
        page.wait_for_timeout(400)
    return False


class OriginalDownloadUnconfirmed(RuntimeError):
    pass


class OriginalDownloadRejected(RuntimeError):
    pass


_DOWNLOAD_CHALLENGE = re.compile(
    r"(?<!已完成)(?:人机验证|人机校验|安全验证)(?!已完成)|"
    r"依次点击|按顺序点击|拖动.{0,8}滑块|滑动验证|滑块拼图|完成拼图|点击.{0,6}(?:进行验证|识别框)|"
    r"请.{0,8}完成.{0,8}(?:安全验证|验证后)|验证后.{0,6}(?:下载|重试)|"
    r"请在下图中点击|请在下图.{0,6}依次|请.{0,12}点击.{0,10}(?:图片|汉字|文字|字符)"
)


def download_challenge_page(page: Page, *, preferred_frame: Frame | None = None,
                            exclude_tabs: set[Page] | None = None,
                            timeout: float = 0.5) -> Page | None:
    deadline = time.monotonic() + timeout
    for target in dict.fromkeys([page, *page.context.pages]):
        if target in (exclude_tabs or ()) or not _can_reuse(target):
            continue
        frames = target.frames
        if target is page and preferred_frame is not None:
            frames = list(dict.fromkeys([preferred_frame, *frames]))
        for frame in frames:
            remaining = (deadline - time.monotonic()) * 1000
            if remaining <= 0:
                return None
            try:
                frame.get_by_text(_DOWNLOAD_CHALLENGE).filter(visible=True).first.wait_for(
                    state="visible", timeout=min(100, remaining))
                return target
            except PlaywrightError:
                try:
                    frame.locator(
                        ".slide-verify .drag:visible,.slide-verify [role=slider]:visible,"
                        ".geetest_slider_button:visible,.nc_iconfont.btn_slide:visible"
                    ).first.wait_for(state="visible", timeout=min(100, remaining))
                    return target
                except PlaywrightError:
                    continue
    return None


def _wait_download_verification(page: Page, *, preferred_frame: Frame | None = None,
                                exclude_tabs: set[Page] | None = None) -> bool:
    target = download_challenge_page(page, preferred_frame=preferred_frame, exclude_tabs=exclude_tabs)
    if target is None:
        return False
    handler = getattr(page.context, "_etax_download_verification", None)
    if handler is None:
        raise OriginalDownloadRejected("税局要求人工验证，请在税局窗口完成验证")
    handler(target)
    return True


def _open_download_dialog(page: Page, frame: Frame, fmt: str, capture: int) -> bool:
    """点击结果区下载，识别格式选择、直接下载或后台受理。"""
    toolbar = _download_toolbar(frame, allow_batch_label=True)
    if toolbar is None:
        raise RuntimeError("发票表格已选中，未找到结果区「下载」按钮")
    menu = frame.get_by_text(re.compile(r"^\s*(下载选中(?:发票|数据)?|选中下载|下载所选(?:发票)?)\s*$"))
    response = frame.locator(".t-dialog:visible, .el-dialog:visible, .ant-modal:visible, "
                             ".t-message:visible, .el-message:visible, .ant-message-notice:visible, "
                             "[role=alert]:visible").filter(has_text=re.compile(
                                 r"下载失败|不可下载|不支持下载|请选择.{0,10}发票|最多.{0,12}(张|条)|"
                                 r"操作过于频繁|仅支持.{0,12}数电发票"))
    robust_click(toolbar, 5000, "结果区下载")
    deadline = time.monotonic() + 10
    clicked_menu = False
    verified = False
    retried_after_verification = False
    while time.monotonic() < deadline:
        if _wait_download_verification(page):
            verified = True
            deadline = time.monotonic() + 10
        if _submit_ok(page):
            _dismiss_submit_notice(page)
            return True
        if len(captured_downloads()) > capture:
            return False
        if response.count():
            message = " ".join(response.last.inner_text(timeout=2000).split())[:80]
            raise OriginalDownloadRejected(message)
        if _find_download_dialog(page):
            break
        option = menu.and_(frame.locator(":visible")).last
        if not clicked_menu and option.count():
            robust_click(option, 3000, "下载选中")
            clicked_menu = True
        if verified and not retried_after_verification and time.monotonic() >= deadline - 7:
            if toolbar.is_visible() and not option.is_visible():
                robust_click(toolbar, 4000, "结果区下载")
                clicked_menu = False
                retried_after_verification = True
        page.wait_for_timeout(250)
    info = _find_download_dialog(page)
    if not info:
        action = "下载选中" if clicked_menu else "下载"
        raise OriginalDownloadUnconfirmed(f"点击「{action}」后未收到格式选择、下载文件或后台受理提示")
    log(f"下载弹窗已打开（{info['w']}×{info['h']}）")

    state = _dlg_state(page)
    options = {x["t"]: x["c"] for x in state
               if re.fullmatch(r"(PDF|OFD|XML)\s*(文件|格式)?", x["t"], re.I)}
    wanted = {label for label in options if fmt == "ALL" or label.upper().startswith(fmt)}
    if not wanted:
        raise RuntimeError("未找到可下载的原件格式")
    for label, checked in options.items():
        if checked != (label in wanted):
            _dlg_click(page, label)
            page.wait_for_timeout(250)
    checked = {x["t"] for x in _dlg_state(page) if x["c"] and x["t"] in options}
    if checked != wanted:
        raise RuntimeError("未能选中所需的原件格式")

    if not _dlg_confirm(page):
        if _wait_download_verification(page) and not _find_download_dialog(page):
            return _submit_ok(page)
        raise RuntimeError("文件下载类型弹窗未确认提交")
    page.wait_for_timeout(600)
    _wait_download_verification(page)
    queued = _submit_ok(page)
    log(f"已确认下载原件（{'、'.join(sorted(wanted))}）")
    _dismiss_submit_notice(page)
    _clear_modal_blockers(page)
    return queued


_PAGE_SIZE_CONTROL = (".t-pagination__select, .t-pagination__page-size, .el-pagination__sizes, "
                      ".ant-pagination-options-size-changer, [aria-label='每页条数'], "
                      "[aria-label='每页行数']")
_PAGE_SIZE_TEXT = re.compile(r"^\s*(?:(\d+)\s*(?:条|行)\s*[/／]\s*[页頁]|每页\s*(\d+)\s*(?:条|行))\s*$")


def _page_size_value(value: str) -> int:
    match = _PAGE_SIZE_TEXT.fullmatch(value)
    return int(match[1] or match[2]) if match else int(value) if value.isdecimal() else 0


def select_page_size(page: Page, target: int = 100) -> bool:
    """把结果表设成「不超过 target 的最大每页条数」。

    各页面给的选项并不一致：全量发票查询是 10/20/50/100，批量导入导出进度
    查询只有 10/20/50。以前只认 100 条/页，在后一种页面上点空、固定吃两次
    Timeout（四川 2.6.1 日志里的「改每页条数失败：TimeoutError」就是它）。
    """
    seen = {"control": 0, "current": 0}
    for frame in page.frames:
        try:
            select = frame.locator(_PAGE_SIZE_CONTROL).and_(frame.locator(":visible")).first
            if not select.count():
                frame.locator("input:visible").evaluate_all(r"""fields => {
                    fields.forEach(el => el.removeAttribute('data-tax-page-size'));
                    const field = fields.find(el => /(?:条|行)\s*[/／]\s*[页頁]|每页\s*\d+/.test(el.value));
                    if (field) field.setAttribute('data-tax-page-size', '1');
                }""")
                select = frame.locator("[data-tax-page-size]").first
            if not select.count():
                continue
            seen["control"] += 1
            native = select if select.evaluate("el => el.matches('select')") else select.locator("select:visible").first
            if native.count():
                options = native.locator("option").evaluate_all(
                    "items => items.map(el => ({label: el.textContent.trim(), value: el.value, enabled: !el.disabled}))")
                usable = [(size, item) for item in options if item["enabled"]
                          and (size := (_page_size_value(item["label"])
                                        or _page_size_value(str(item["value"]))))]
                if not usable:
                    continue
                best = max((size for size, _ in usable if size <= target), default=0) \
                    or max(size for size, _ in usable)
                value = next(item["value"] for size, item in usable if size == best)
                if _page_size_value(native.input_value()) != best:
                    native.select_option(value=value, timeout=3000)
                    _wait_table(page)
                return _page_size_value(native.input_value()) == best

            def current_size():
                values = select.evaluate("""el => [
                    el.value || '',
                    ...[...el.querySelectorAll('input')].map(input => input.value || ''),
                    ...[...el.querySelectorAll('.ant-select-selection-item,.el-select__selected-item,.t-select__single')]
                        .map(item => item.innerText || ''),
                    el.innerText || ''
                ]""")
                return next((size for value in values if (size := _page_size_value(value.strip()))), 0)

            current = current_size()
            if current >= target:
                return True
            seen["current"] = current
            field = select.locator("input:visible").first
            control = field if field.count() else select
            try:
                control.click(timeout=3500)
            except PlaywrightError:
                control.click(timeout=1500, force=True)
            # 选项挂在 body 末尾的 popup 里，按可见项取文本，再挑一个不超过
            # target 的最大值（100 没有就退 50，50 没有就退 20）。
            options_loc = frame.locator(
                ".t-select__dropdown:visible .t-select-option, .t-select__list:visible li, "
                ".t-option:visible, .el-select-dropdown__item:visible, "
                ".ant-select-item-option:visible, [role=option]:visible")
            try:
                options_loc.first.wait_for(state="visible", timeout=2500)
            except PlaywrightError:
                # 点输入框没展开，改点外层 select 容器
                try:
                    select.locator("xpath=ancestor-or-self::*[contains(@class,'t-select')][1]").first.click(timeout=2000)
                    options_loc.first.wait_for(state="visible", timeout=2000)
                except PlaywrightError:
                    log(f"每页条数下拉没展开（目标 {target} 条/页，当前 {current or '未读到'}）")
                    page.keyboard.press("Escape")
                    continue
            texts = [text.strip() for text in options_loc.all_inner_texts()]
            sizes = [(size, text) for text in texts if (size := _page_size_value(text))]
            if not sizes:
                log(f"每页条数下拉里没有可识别的选项：{texts[:6]}")
                page.keyboard.press("Escape")
                continue
            best = max((size for size, _ in sizes if size <= target), default=0) \
                or max(size for size, _ in sizes)
            if best <= current:
                page.keyboard.press("Escape")
                return current > 0
            text = next(label for size, label in sizes if size == best)
            option = options_loc.filter(has_text=re.compile(rf"^\s*{re.escape(text)}\s*$")).first
            if not option.count():
                option = options_loc.filter(has_text=str(best)).first
            option.click(timeout=3000)
            _wait_table(page)
            if current_size() == best:
                log(f"每页条数已设为 {best} 条/页"
                    + ("" if best == target else f"（该页最大 {best}）"))
                return True
            seen["current"] = current_size()
        except PlaywrightError as exc:
            # 换省时这条是唯一线索：把目标值、控件识别情况、当前值都打出来，
            # 下次不用再猜是没找到控件还是下拉没展开。
            log(f"改每页条数失败：{type(exc).__name__}（目标 {target} 条/页，"
                f"识别到控件 {seen['control']} 个，当前值 {seen['current'] or '未读到'}）")
            try:
                page.keyboard.press("Escape")
            except PlaywrightError:
                pass
    if not seen["control"]:
        log(f"改每页条数：页面上没有找到每页条数控件（目标 {target} 条/页）")
    return False


def _max_pages() -> int:
    argv = sys.argv
    if "--max-pages" in argv:
        try:
            return max(1, int(argv[argv.index("--max-pages") + 1]))
        except (IndexError, ValueError):
            pass
    return 100


def goto_next_page(page: Page) -> bool:
    """识别 TDesign、Element 和 Ant Design 分页。"""
    for frame in page.frames:
        button = frame.locator(
            ".t-pagination__btn-next:visible, .el-pagination .btn-next:visible, "
            ".ant-pagination-next:visible, [aria-label='下一页']:visible, [title='下一页']:visible, "
            "[aria-label='Next Page' i]:visible, [title='Next Page' i]:visible, "
            ".t-pagination button:has(svg.t-icon-chevron-right):visible"
        ).first
        if not button.count():
            pagination = frame.locator(".t-pagination:visible,.el-pagination:visible,.ant-pagination:visible").first
            if pagination.count():
                button = pagination.get_by_text("下一页", exact=True).first
                if not button.count():
                    current = pagination.locator("[aria-current=page], .t-is-current, .t-is-active, "
                                                ".el-pager .is-active, .ant-pagination-item-active").first
                    value = current.inner_text(timeout=2000).strip() if current.count() else ""
                    if value.isdecimal():
                        button = pagination.locator(".t-pagination__number,.el-pager .number,.ant-pagination-item").filter(
                            has_text=re.compile(rf"^\s*{int(value) + 1}\s*$")).first
        if not button.count():
            continue
        if button.is_disabled() or button.evaluate("""el => !!el.closest(
            '[aria-disabled=true],[disabled],.disabled,.is-disabled,.t-is-disabled,.ant-pagination-disabled'
        )"""):
            return False
        button.click(timeout=5000)
        _wait_table(page)
        return True
    return False


def _max_invoices() -> int:
    argv = sys.argv
    for flag in ("--max-invoices",):
        if flag in argv:
            try:
                return max(1, int(argv[argv.index(flag) + 1]))
            except (IndexError, ValueError):
                pass
    return 30


def _panel_open(page: Page) -> bool:
    try:
        body = page.evaluate("() => document.body.innerText")
    except Exception:
        return False
    return any(k in body for k in ("发票下载PDF", "发票下载OFD", "下载为XML", "发票打印"))


def _close_detail_panel(page: Page) -> bool:
    """关闭发票详情侧栏：Escape → 返回按钮 → 关闭图标。返回是否已关闭。"""
    for attempt in range(3):
        if not _panel_open(page):
            return True
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(700)
        except Exception:
            pass
        if not _panel_open(page):
            return True
        try:
            hit = page.evaluate(
                """() => {
                    const cands = [...document.querySelectorAll('button,a,span,[class*=close]')];
                    const el = cands.find(x => {
                        const t = (x.innerText || '').trim();
                        return t === '返回' || t === '关闭' || t === '×';
                    });
                    if (!el) return false;
                    el.click();
                    return true;
                }"""
            )
            page.wait_for_timeout(900)
            if hit and not _panel_open(page):
                return True
        except Exception:
            pass
    return not _panel_open(page)


def _open_row_action(page: Page, idx: int) -> bool:
    """打开某行的详情/下载入口：先按 Escape 清掉可能残留的遮罩，再点击，失败用 JS 兜底。"""
    for attempt in range(3):
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(350)
        except Exception:
            pass
        try:
            page.locator("[data-tax-rowdl='1']").first.click(timeout=6000)
            return True
        except Exception:
            pass
        try:
            ok = page.evaluate(
                """() => {
                    const el = document.querySelector("[data-tax-rowdl='1']");
                    if (!el) return false;
                    el.click();
                    return true;
                }"""
            )
            if ok:
                page.wait_for_timeout(1800)
                return True
        except Exception:
            pass
        # 重新打标记（表格可能已重绘）
        try:
            page.evaluate(
                """([i]) => {
                    document.querySelectorAll('[data-tax-rowdl]').forEach(el => el.removeAttribute('data-tax-rowdl'));
                    const tr = document.querySelectorAll('tbody tr')[i];
                    if (!tr) return;
                    const labels = ['下载', '详情', '预览'];
                    const el = [...tr.querySelectorAll('a,button,span')]
                      .find(x => labels.includes((x.innerText || '').trim()));
                    if (el) el.setAttribute('data-tax-rowdl', '1');
                }""",
                [idx],
            )
        except Exception:
            pass
        page.wait_for_timeout(600)
    return False


def _rename_with_invoice(files: list[Path], inv_no: str, counterparty: str) -> list[Path]:
    """把 UUID 文件名改成「dzfp_发票号_对方名称.扩展名」，便于和发票台账勾稽。"""
    out: list[Path] = []
    for p in files:
        stem = f"dzfp_{inv_no}" if inv_no else "dzfp"
        if counterparty:
            stem += f"_{_safe_name(counterparty, 24)}"
        target = p.with_name(stem + p.suffix)
        n = 1
        while target.exists() and target != p:
            target = p.with_name(f"{stem}_{n}{p.suffix}")
            n += 1
        if target != p:
            try:
                p.rename(target)
                p = target
            except Exception:
                pass
        out.append(p)
    return out


_LOADING_MASK_SELECTOR = ("div.t-loading__overlay:visible, div.t-loading--full:visible, "
                           "div.el-loading-mask:visible, .ant-spin-spinning:visible")


def _wait_table(page: Page) -> None:
    """给税局表格一个固定的渲染窗口，不再逐个 frame 探测遮罩。

    之前按 frame 调 `locator.is_visible()`/`wait_for(hidden, 20s)`，在税局
    查询页同时存在多个 iframe 时，单个调用可能卡住几十秒，叠起来就是 8~10
    分钟，看门狗只能把整个任务杀掉。这里最多只等 1.2 秒，结果是否加载由
    `do_query` 的有超时结果轮询判断。
    """
    report("正在等待税局页面加载…")
    page.wait_for_timeout(1200)
    report("税局页面已加载")


def _result_total(page: Page) -> int:
    """读结果表底部的「共 N 条」，用于确认票种筛选没有漏票。"""
    try:
        match = re.search(r"共\s*(\d+)\s*条", page_text(page))
        return int(match[1]) if match else 0
    except Exception:
        return 0


def _query_table(page: Page) -> None:
    if not click_text(page, "查询", exact=True):
        raise RuntimeError("未找到「查询」按钮")
    _wait_table(page)
    _goto_first_page(page)


def _goto_first_page(page: Page) -> bool:
    for frame in page.frames:
        first = frame.locator(".t-pagination__number:visible, .el-pager .number:visible, "
                              ".ant-pagination-item:visible,[aria-label='第1页']:visible,"
                              "[aria-label='Page 1' i]:visible").filter(has_text=re.compile(r"^\s*1\s*$")).first
        if not first.count():
            continue
        if not re.search(r"is-current|is-active|--(?:active|current)|ant-pagination-item-active",
                         first.get_attribute("class") or "") and first.get_attribute("aria-current") != "page":
            first.click(timeout=4000)
            _wait_table(page)
        return True
    return False


def _table_records(page: Page, label: str | tuple[str, ...]) -> list[dict]:
    """取可见表格的数据行及其行内操作，支持跨页和重新渲染后的重新定位。

    label 可以是单个文案或一组候选文案（账户中心的「切换」就有「切换企业/切换主体」
    等几种写法），只有命中候选的行才会带 data-tax-row-action。
    """
    labels = (label,) if isinstance(label, str) else tuple(label)
    for frame in page.frames:
        rows = frame.evaluate(
            """labels => {
                const wanted = new Set((Array.isArray(labels) ? labels : [labels])
                    .map(value => String(value).trim()).filter(Boolean));
                return [...document.querySelectorAll('tbody tr')].map((tr, index) => {
                if (!tr.getClientRects().length) return null;
                tr.querySelectorAll('[data-tax-row-action]').forEach(el => el.removeAttribute('data-tax-row-action'));
                const cells = [...tr.cells].map(c => (c.innerText || '').trim());
                if (cells.length < 3) return null;
                const header = tr.closest('table')?.tHead?.rows;
                const columns = header?.length ? [...header[header.length - 1].cells]
                    .map(c => (c.innerText || '').trim()) : [];
                const action = [...tr.querySelectorAll('a,button,[role=button],span')]
                    .find(el => el.getClientRects().length &&
                        !el.closest(':disabled, [aria-disabled=true], .t-is-disabled, .is-disabled') &&
                        wanted.has((el.innerText || '').trim()));
                tr.setAttribute('data-tax-table-row', String(index));
                if (action) action.setAttribute('data-tax-row-action', String(index));
                return {index, cells, columns, action: !!action,
                        id: tr.getAttribute('data-row-key') || tr.getAttribute('data-key') || ''};
                }).filter(Boolean);
            }""",
            list(labels),
        )
        if rows:
            for row in rows:
                row["frame"] = frame
            return rows
    return []


def _row_action(row: dict) -> None:
    target = row["frame"].locator(f"[data-tax-row-action='{row['index']}']:visible").first
    try:
        target.click(timeout=5000)
        return
    except PlaywrightError as exc:
        # 进度页的固定分页栏会拦截行内「下载」点击（实测 22 批里总会卡住 1 批）。
        # 普通点击失败后用 JS 直点，绕过分页层/浮层拦截。
        log(f"行内按钮常规点击被拦，改用脚本点击（{type(exc).__name__}）")
    try:
        target.evaluate("el => el.click()")
    except PlaywrightError:
        target.click(timeout=3000, force=True)


def _download_toolbar(frame, *, allow_batch_label=False, result_heading=False):
    name = re.compile(r"^\s*(下载|批量下载)\s*$" if allow_batch_label else r"^\s*下载\s*$")
    candidates = frame.locator("button:visible, [role=button]:visible, a:visible, "
                               ".t-button:visible, .el-button:visible").filter(has_text=name)
    buttons = [button for button in candidates.all() if not button.evaluate(
        """el => !!el.closest('table, [role=dialog], .t-dialog, .el-dialog, .ant-modal, [role=menu]')"""
    )]
    if result_heading:
        for button in buttons:
            if button.evaluate("""el => {
                let parent = el.parentElement;
                for (let i = 0; parent && i < 4; i++, parent = parent.parentElement) {
                    if (parent.querySelector('table')) return false;
                    if ([...parent.querySelectorAll('*')].some(node => node.getClientRects().length &&
                        (node.innerText || '').trim() === '查询结果')) return true;
                }
                return false;
            }"""):
                return button
    return buttons[0] if len(buttons) == 1 or (buttons and not result_heading) else None


_SELECT_ROWS_JS = r"""
([wanted]) => {
    const any = document.querySelector('tr[data-tax-table-row]');
    const table = any && any.closest('table');
    if (!table) return {ok: false, total: 0, reason: 'no-table'};
    const rows = [...table.querySelectorAll('tbody tr')]
        .filter(tr => tr.hasAttribute('data-tax-table-row'));
    let total = 0;
    const failed = [];
    for (const tr of rows) {
        const box = tr.querySelector('input[type=checkbox]');
        if (!box) continue;
        total += 1;
        const key = tr.getAttribute('data-tax-table-row');
        const want = wanted.includes(key);
        if (!!box.checked !== want && !box.disabled) {
            try { box.click(); } catch (e) { failed.push(key); }
        }
    }
    return {ok: !failed.length, total, reason: failed.join(',')};
}
"""

# 表头全选：必须用 JS 触发。TDesign 的固定表头是滚动容器的克隆层，
# Playwright 的坐标点击会被克隆层里的 span.t-checkbox__input 拦下。
_HEADER_CHECK_JS = """() => {
    const any = document.querySelector('tr[data-tax-table-row]');
    const table = any && any.closest('table');
    if (!table) return false;
    const shown = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const cands = [...table.querySelectorAll(
        'thead input[type=checkbox], thead label, thead [role=checkbox]')].filter(shown);
    if (!cands.length) return false;
    const label = cands.find(el => el.matches('label'));
    const el = cands[0];
    const input = el.matches('input') ? el : (el.querySelector('input') || label?.querySelector('input'));
    if (!input || (input.checked && !input.indeterminate)) return false;
    el.click();
    return true;
}"""

_CHECKED_ROWS_JS = """() => {
    const any = document.querySelector('tr[data-tax-table-row]');
    const table = any && any.closest('table');
    if (!table) return [];
    return [...table.querySelectorAll('tbody tr')]
        .filter(tr => tr.hasAttribute('data-tax-table-row'))
        .filter(tr => {
            const box = tr.querySelector('input[type=checkbox]');
            return !!box && box.checked;
        })
        .map(tr => tr.getAttribute('data-tax-table-row'));
}"""


def _checked_row_keys(frame) -> set[str]:
    return set(frame.evaluate(_CHECKED_ROWS_JS))


def _select_table_rows(rows: list[dict], *, use_header: bool = False) -> None:
    """勾选指定行并核验实际选中集合。

    不能点表头 checkbox：TDesign 的固定表头是滚动容器的克隆层，Playwright
    的坐标点击会被克隆层里的 span.t-checkbox__input 拦下（报
    Locator.click: Timeout 2500ms exceeded），逐页提交原件因此全失败。
    这里用 JS 点表头/每行原生 input，再回读 checked 状态核对。
    """
    frame = rows[0]["frame"]
    wanted = {str(row["index"]) for row in rows}
    if use_header:
        try:
            frame.evaluate(_HEADER_CHECK_JS)
        except PlaywrightError:
            pass
        for _ in range(6):
            if _checked_row_keys(frame):
                break
            frame.wait_for_timeout(150)
    for _ in range(3):
        frame.evaluate(_SELECT_ROWS_JS, [sorted(wanted)])
        try:
            if _checked_row_keys(frame) == wanted:
                return
        except PlaywrightError:
            pass
        time.sleep(0.25)
    # 框架没响应原生 click 时，退回 Playwright 强点击（force 跳过遮挡层）
    for row in rows:
        box = frame.locator(f"tr[data-tax-table-row='{row['index']}'] input[type=checkbox]").first
        try:
            if box.count() and not box.is_checked():
                box.check(force=True, timeout=1500)
        except PlaywrightError:
            continue
    for _ in range(3):
        if _checked_row_keys(frame) == wanted:
            return
        frame.wait_for_timeout(200)
    actual = _checked_row_keys(frame)
    raise RuntimeError(f"结果区实际勾选 {len(actual)} 行，预期 {len(wanted)} 行")


def _column(row: dict, *labels: str) -> str:
    cells, columns = row["cells"], row["columns"]
    for label in labels:
        for title, value in zip(columns, cells):
            if label in title:
                return value
    return ""


def _row_key(row: dict) -> tuple[str, ...]:
    if row.get("id"):
        return (row["id"],)
    cells = row["cells"]
    return tuple(cells[1:-1] if cells[0].isdigit() else cells[:-1])


def _notify(callback, message: str, *, warning: bool = False) -> None:
    log(message)
    if callback:
        callback(message, warning=warning)


def _parse_stamp(text: str):
    """把「2026-11-25 18:38:54」解析成 datetime；失败返回 None。"""
    raw = " ".join((text or "").replace("/", "-").replace("T", " ").split())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _portal_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None, microsecond=0)


def _open_progress_from(home: Page, label: str, ready) -> Page:
    if not _menu_visible(home, label):
        home = _expand_menu(home, "发票查询统计", lambda p: _menu_visible(p, label))
    return _menu_page(home, label, ready, seconds=25)


def enter_progress_page(page: Page) -> Page:
    """从发票工作台进入批量任务列表并清除默认功能筛选。"""
    label = "批量导入导出进度查询"

    def ready(target):
        return _body_has(target, "任务所属功能", "任务状态") and _menu_visible(target, "查询")

    progress = _existing_tab(page, ready, same_company=True)
    if progress is None:
        home = _invoice_home(page, "发票查询统计")
        try:
            progress = _open_progress_from(home, label, ready)
        except (RuntimeError, PlaywrightError) as exc:
            # 申报表单下载、税务数字账户等页面的左侧菜单只是文本、点不动。
            # 先关掉这个没用的旧工作台（不是当前页才关），再回办税首页重进。
            log(f"当前页进入「{label}」失败：{exc}，回办税首页重新进入发票业务")
            try:
                if home is not page and not home.is_closed():
                    home.close()
                    log("已关闭菜单不可用的旧发票工作台标签")
            except PlaywrightError:
                pass
            try:
                if page.is_closed():
                    page = page.context.new_page()
                    log("原标签已关闭，已新开标签重进取件入口")
            except PlaywrightError:
                pass
            home = _invoice_home(page, "发票查询统计", reuse=False)
            progress = _open_progress_from(home, label, ready)
    if click_text(progress, "重置", exact=True):
        _wait_table(progress)
    tidy_tabs(progress, note="取件前")
    return progress


def _progress_task(row: dict) -> tuple[tuple, datetime, str] | None:
    cells = row["cells"]
    if len(cells) < 7 and not row["columns"]:
        return None
    function = _column(row, "任务所属功能") or (cells[1] if len(cells) >= 7 else "")
    if "发票批量下载" not in function:
        return None
    stamp_text = _column(row, "任务提交时间", "提交时间") or (cells[4] if len(cells) >= 7 else "")
    stamp = _parse_stamp(stamp_text)
    if stamp is None:
        return None
    owner = _column(row, "任务提交人") or (cells[2] if len(cells) >= 7 else "")
    source = _column(row, "导入文件名") or (cells[3] if len(cells) >= 7 else "")
    status = " ".join(filter(None, (_column(row, "处理结果"), _column(row, "任务状态"))))
    status = status or (cells[6] if len(cells) >= 7 else "")
    count = _column(row, "处理总条数") or (cells[7] if len(cells) >= 10 else "")
    return (row.get("id") or "", function, owner, source, stamp, count), stamp, status


def fetch_batch_zips(page: Page, submitted: list[tuple[datetime, datetime]],
                     timeout_min: int = 15, on_step=None, *,
                     unconfirmed: list[tuple[datetime, datetime]] | None = None,
                     by_window: dict[tuple[datetime, datetime], list[Path]] | None = None) -> list[Path]:
    """按任务提交日期查询，再逐页查找本轮提交时间内的已完成任务。"""
    unconfirmed = unconfirmed or []
    windows = sorted(submitted + unconfirmed)
    if not windows:
        return []
    # 配对区间改为互斥段：起点提前 15 秒（点击「下载选中」与税局建任务有秒级
    # 时差，实测按精确时间配对会把大量已下载的 zip 判成窗口外而丢弃），
    # 终点为下一窗口起点，避免行时间落在重叠区时反复认领/重复下载。
    spans: list[tuple[datetime, datetime, tuple[datetime, datetime]]] = []
    for idx, window in enumerate(windows):
        span_start = window[0] - timedelta(seconds=15)
        span_end = (windows[idx + 1][0] - timedelta(seconds=1)) if idx + 1 < len(windows) else window[1]
        spans.append((span_start, span_end, window))
    first_day = windows[0][0].date().isoformat()
    last_day = max(end for _, end in windows).date().isoformat()
    try:
        date_label = next((label for label in ("提交日期", "任务提交日期", "提交时间", "任务提交时间")
                           if _query_date_controls(page, label)), None)
        if not date_label or not _fill_query_dates(page, date_label, first_day, last_day):
            _notify(on_step, "提交日期控件未能设置，使用进度页当前条件核对本轮任务")
    except PlaywrightError:
        _notify(on_step, "提交日期控件未能设置，使用进度页当前条件核对本轮任务")
    select_page_size(page, 100)

    deadline = time.monotonic() + timeout_min * 60
    capture_base = len(captured_downloads())
    taken: set[tuple] = set()
    failures: set[tuple] = set()
    resolved: set[tuple[datetime, datetime]] = set()
    lookup_deadline = None
    got: list[Path] = []
    pending = 0
    while time.monotonic() < deadline:
        # 取件页同样会弹人机验证（遮挡时列表读不到、点不了下载）：
        # 每轮先走一遍提醒链，等用户完成后本轮继续
        try:
            if _wait_download_verification(page):
                _notify(on_step, "取件阶段需要人工验证，已完成验证，继续核对批量任务")
        except (OriginalDownloadRejected, PlaywrightError):
            pass
        _notify(on_step, f"批量下载已取 {len(taken)} 个任务，待核对 {len(set(windows) - resolved)} 批")
        pending = 0
        try:
            _query_table(page)
            visited: set[tuple] = set()
            while time.monotonic() < deadline:
                rows = _table_records(page, "下载")
                signature = tuple(_row_key(row) for row in rows)
                if signature in visited:
                    break
                visited.add(signature)
                for row in rows:
                    if time.monotonic() >= deadline:
                        break
                    task = _progress_task(row)
                    if task is None:
                        continue
                    key, stamp, status = task
                    if key in taken or key in failures:
                        continue
                    window = next((w for span_start, span_end, w in spans
                                   if span_start <= stamp <= span_end), None)
                    if window is None:
                        continue
                    if "失败" in status and not row["action"]:
                        failures.add(key)
                        resolved.add(window)
                        continue
                    if not any(word in status for word in ("完成", "成功")) or not row["action"]:
                        pending += 1
                        continue
                    fresh = next((r for r in _table_records(page, "下载")
                                  if r["action"] and _progress_task(r) == task), None)
                    if fresh is None:
                        pending += 1
                        continue
                    _notify(on_step, f"正在领取原件批次（已取回 {len(taken)} 个任务）")
                    files = _download_row(page, fresh, {".zip", ".pdf", ".ofd", ".xml"}, deadline,
                                          on_step=on_step)
                    if files:
                        got.extend(files)
                        taken.add(key)
                        resolved.add(window)
                        if by_window is not None:
                            by_window.setdefault(window, []).extend(files)
                    else:
                        pending += 1
                if not rows or not goto_next_page(page):
                    break
        except Exception as exc:
            log(f"批量取件列表查询失败：{type(exc).__name__}: {exc}")
        if not pending and set(submitted) <= resolved:
            if set(windows) <= resolved:
                break
            lookup_deadline = lookup_deadline or (time.monotonic() + 30)
            if time.monotonic() >= lookup_deadline:
                break
        page.wait_for_timeout(min(8000, max(0, int((deadline - time.monotonic()) * 1000))))

    if failures or not set(windows) <= resolved or pending:
        unresolved = len(set(windows) - resolved)
        parts = [f"已取回 {len(resolved)}/{len(windows)} 个原件任务"]
        if unresolved:
            parts.append(f"还有 {unresolved} 批未取回（税局未生成或下载入口未出现，不是取件失败）")
        if failures:
            parts.append(f"税局明确报告失败 {len(failures)} 个")
        if pending:
            parts.append(f"{pending} 个任务仍在生成中")
        parts.append("未取回的批次可在下次同步时自动补齐")
        _notify(on_step, "；".join(parts), warning=True)
    # 收口：本轮全局捕获到的所有原件文件（含等待超时后税局才生成完毕的 zip）
    # 全部返回，未配对部分由 retrieve 的兜底按发票号归档，避免下载了却被丢弃
    captured = [p for p in captured_downloads()[capture_base:]
                if p.suffix.lower() in {".zip", ".pdf", ".ofd", ".xml"}]
    all_files = list(got) + [p for p in captured if p not in set(got)]
    if len(all_files) > len(got):
        log(f"另有 {len(all_files) - len(got)} 个本轮捕获的文件纳入归档（含等待超时后才生成的）")
    return all_files


def _download_row(page: Page, row: dict, extensions: set[str], deadline: float, *, on_step=None) -> list[Path]:
    timeout = min(90, int(deadline - time.monotonic()))
    if timeout <= 0:
        return []
    before, count = snapshot_download_dir(), len(captured_downloads())
    next_update = time.monotonic() + 20

    def tick():
        nonlocal next_update
        if time.monotonic() >= next_update:
            _notify(on_step, "税局正在生成原件下载文件")
            next_update = time.monotonic() + 20
        _wait_download_verification(page)

    try:
        _row_action(row)
        return wait_any_download(page, count, before, timeout=timeout, extensions=extensions,
                                 on_tick=tick)
    except Exception as exc:
        log(f"行内下载失败：{type(exc).__name__}: {exc}")
        return []


def extract_batch_zip(zip_path: Path, out_dir: Path, extensions: set[str]) -> list[Path]:
    """解包批量下载的 zip（平面结构，dzfp_<发票号>_<对方>_<时间>.<ext>）。"""
    out: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = Path(info.filename.replace("\\", "/")).name
                if not name or name.startswith(".") or Path(name).suffix.lower() not in extensions:
                    continue
                stem, suffix = _safe_name(Path(name).stem, 150), Path(name).suffix
                target = out_dir / f"{stem}{suffix}"
                counter = 2
                while target.exists():
                    target = out_dir / f"{stem}_{counter}{suffix}"
                    counter += 1
                with zf.open(info) as src, open(target, "wb") as dst:
                    try:
                        shutil.copyfileobj(src, dst)
                    except Exception:
                        dst.close()
                        target.unlink(missing_ok=True)
                        raise
                out.append(target)
    except Exception as exc:
        log(f"解包失败 {zip_path.name}：{type(exc).__name__}: {exc}")
    return out


@dataclass
class OriginalSubmission:
    page: Page
    batches: list[tuple[datetime, datetime]]
    files: list[Path]
    unconfirmed: list[tuple[datetime, datetime]] = field(default_factory=list)
    missing_batches: int = 0


_MONTH_TAB_TEXT = re.compile(r"^\s*(\d{4})年(\d{1,2})月\s*$")


def submit_invoice_originals(page: Page, fmt: str, direction: str, max_pages: int | None,
                             on_step, *, filter_types: bool = True) -> OriginalSubmission:
    """从已经查询好的同一张结果表提交原件下载。

    filter_types=True 时自己筛「数电发票」并重新查询；调用方已经筛过并查好
    结果（两个方向共用一次票种筛选）时传 False，只翻页提交。

    广东等站点跨期查询时结果按月分页签展示（「全选→下载选中」只作用于当前
    激活月份，跨期会大量漏票），检测到分月页签就逐月点击激活再提交；北京等
    无分月页签的站点保持整段提交。
    """
    submission = OriginalSubmission(page, [], [])
    if not filter_types and getattr(page, "_etax_invoice_result", (None, None))[1] == "empty":
        _notify(on_step, f"该期间没有{direction}发票，无需提交原件")
        return submission
    extensions = {".zip", ".pdf", ".ofd", ".xml"}
    page_no = 0
    if filter_types and is_full_invoice_query(page):
        try:
            if not _ensure_invoice_types(page, digital=True):
                raise RuntimeError("全量发票查询找不到「票种」筛选框")
        except PlaywrightError as exc:
            log(f"选择数电发票票种失败：{exc}")
            raise RuntimeError("选择数电发票票种时，税局页面无响应") from exc
        _notify(on_step, f"已选择数电发票票种，正在重新查询{direction}原件")
        try:
            _query_table(page)
        except PlaywrightError as exc:
            log(f"查询数电发票原件失败：{exc}")
            raise RuntimeError("已选择数电发票票种，税局查询结果加载超时") from exc
    total = _result_total(page)
    if total:
        log(f"{direction}原件查询结果：{total} 条" + ("（已筛票种）" if filter_types else ""))
    if total == 0 and not _table_records(page, "下载"):
        _notify(on_step, f"该期间没有{direction}发票，无需提交原件")
        return submission
    if select_page_size(page, target=100):
        _notify(on_step, f"已按页面允许的最大条数分页，开始逐页提交{direction}原件")
        _goto_first_page(page)
    elif _table_records(page, "下载"):
        # 每页条数只是「少翻几页」的性能优化，不影响取回的完整性，不该拉高
        # 整步状态。是否警告由后面的台账对账（missing > 0）决定。
        _notify(on_step, "税局页面未能调整每页条数，将按当前每页条数逐页提交原件")
    seen_pages: set[tuple] = set()
    submitted = {"n": 0}

    def submit(frame):
        _clear_modal_blockers(page)
        before, capture = snapshot_download_dir(), len(captured_downloads())
        stamp = _portal_now()
        try:
            queued = _open_download_dialog(page, frame, fmt, capture)
        except OriginalDownloadUnconfirmed:
            submission.unconfirmed.append((stamp, _portal_now()))
            _notify(on_step, "未收到即时受理提示，稍后到批量进度页核对")
            return
        direct = ([p for p in captured_downloads()[capture:] if p.suffix.lower() in extensions]
                  if queued else wait_any_download(page, capture, before, timeout=8, extensions=extensions))
        submission.files.extend(direct)
        if queued or not direct:
            submission.batches.append((stamp, _portal_now()))
        submitted["n"] += 1
        # 原件是异步生成，逐页「直接取回 0 个文件」会让人误以为没取到；
        # 改成第几批 + 稍后领取，一眼就能看出进度。
        log(f"第 {submitted['n']} 批已提交下载任务（{stamp:%H:%M:%S}）"
            + (f"，直接取回 {len(direct)} 个文件" if direct else "，稍后到批量进度页领取"))

    def submit_current_view():
        """对当前展示的结果表逐页全选提交（复用原有翻页/拆批逻辑）。"""
        nonlocal page_no
        while True:
            page_no += 1
            _notify(on_step, f"准备提交第 {page_no} 页「{direction}」发票原件")
            rows = _table_records(page, "下载")
            signature = tuple(tuple(row["cells"][:-1]) for row in rows)
            if signature and signature in seen_pages:
                _notify(on_step, f"第 {page_no} 页未成功翻页", warning=True)
                break
            seen_pages.add(signature)
            if not rows:
                break
            try:
                _select_table_rows(rows, use_header=True)
                submit(rows[0]["frame"])
            except OriginalDownloadRejected as exc:
                cap = re.search(r"最多[^\d]{0,12}(\d+)\s*(?:张|条)", str(exc))
                limit = int(cap[1]) if cap else 0
                if not 0 < limit < len(rows):
                    _notify(on_step, f"第 {page_no} 页：{human_error(exc)}", warning=True)
                else:
                    _notify(on_step, f"税局提示每批最多 {limit} 张，按提示拆分第 {page_no} 页")
                    for start in range(0, len(rows), limit):
                        _notify(on_step, f"正在提交第 {page_no} 页第 {start // limit + 1} 批原件")
                        try:
                            page.keyboard.press("Escape")
                            group = rows[start:start + limit]
                            _select_table_rows(group)
                            submit(group[0]["frame"])
                        except (PlaywrightError, RuntimeError) as retry_error:
                            _notify(on_step, f"第 {page_no} 页第 {start // limit + 1} 批：{retry_error}", warning=True)
            except (PlaywrightError, RuntimeError) as exc:
                _notify(on_step, f"第 {page_no} 页：{human_error(exc)}", warning=True)
            try:
                if max_pages is not None and page_no >= max_pages:
                    _notify(on_step, f"已达到指定的 {max_pages} 页提交上限", warning=True)
                    break
                if not goto_next_page(page):
                    break
            except Exception as exc:
                _notify(on_step, f"第 {page_no} 页后翻页失败：{human_error(exc)}", warning=True)
                break

    tabs = _month_tab_candidates(page)
    if len(tabs) >= 2:
        _notify(on_step,
                f"税局查询结果按月展示（{tabs[0]['t']} 至 {tabs[-1]['t']}），逐月提交{direction}原件")
        for tab in tabs:
            before = tuple(tuple(row["cells"][:-1]) for row in _table_records(page, "下载"))
            if not _click_month_tab(page, tab["t"]):
                _notify(on_step, f"点击月份页签「{tab['t']}」失败，跳过该月", warning=True)
                continue
            if not _wait_month_switch(page, before):
                log(f"月份页签「{tab['t']}」点击后结果未变化，按当前表继续")
            if select_page_size(page, target=100):
                _goto_first_page(page)
            rows = _wait_rows_ready(page)
            if not rows:
                # 切月瞬间表格会先清空再回填，重点一次页签再等，避免整月被误判为空
                log(f"{tab['t']} 首次未读到结果行，重点一次月份页签后重试")
                if _click_month_tab(page, tab["t"]):
                    if select_page_size(page, target=100):
                        _goto_first_page(page)
                    rows = _wait_rows_ready(page, timeout_s=8)
            if not rows:
                log(f"{tab['t']} 无发票数据，跳过")
                continue
            _notify(on_step, f"正在提交 {tab['t']} 的{direction}原件")
            submit_current_view()
    else:
        submit_current_view()

    return submission


def _month_tab_candidates(page: Page) -> list[dict]:
    """识别查询结果区的分月页签（广东站按月展示；北京无页签返回空）。

    判定：同一水平行上 ≥2 个可见叶子元素的文本恰好是「X年X月」。只认一行
    聚类，避免误伤表格里偶然出现的年月文本。
    """
    hits: list[dict] = []
    for frame in page.frames:
        try:
            raw = frame.evaluate(
                """() => {
                    const re = /^\\s*(\\d{4})年(\\d{1,2})月\\s*$/;
                    const out = [];
                    for (const el of document.querySelectorAll('body *')) {
                        if (el.children.length) continue;
                        const m = re.exec((el.textContent || '').trim());
                        if (!m) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        out.push({t: m[1] + '年' + m[2] + '月', y: Math.round(r.top)});
                    }
                    return out;
                }"""
            )
        except PlaywrightError:
            continue
        hits.extend(raw or [])
    if len(hits) < 2:
        return []
    # 按 y 聚类（相邻 15px 内算同一行），取元素最多的一行
    hits.sort(key=lambda h: h["y"])
    rows: list[list[dict]] = []
    for hit in hits:
        if rows and hit["y"] - rows[-1][-1]["y"] <= 15:
            rows[-1].append(hit)
        else:
            rows.append([hit])
    best = max(rows, key=len)
    if len(best) < 2:
        return []

    def sort_key(item: dict) -> tuple[int, int]:
        m = _MONTH_TAB_TEXT.match(item["t"])
        return (int(m[1]), int(m[2])) if m else (0, 0)

    dedup = {item["t"]: item for item in best}
    return sorted(dedup.values(), key=sort_key)


def _click_month_tab(page: Page, text: str) -> bool:
    """点击分月页签。页签可点元素往往是包着文本的外层，点文本叶子靠冒泡触发。"""
    for frame in page.frames:
        try:
            hit = frame.evaluate(
                """(want) => {
                    const re = new RegExp('^\\\\s*' + want.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&') + '\\\\s*$');
                    const els = [...document.querySelectorAll('body *')].filter(
                        el => !el.children.length && re.test((el.textContent || '').trim()));
                    const el = els.find(e => {
                        const r = e.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    if (!el) return false;
                    el.scrollIntoView({block: 'center'});
                    el.click();
                    return true;
                }""", text)
        except PlaywrightError:
            continue
        if hit:
            return True
    return False


def _wait_month_switch(page: Page, before: tuple, timeout_s: float = 8.0) -> bool:
    """等月签切换后的结果表刷新（行集变化或清空）。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(500)
        rows = _table_records(page, "下载")
        if tuple(tuple(row["cells"][:-1]) for row in rows) != before:
            return True
    return False


def _wait_rows_ready(page: Page, timeout_s: float = 10.0) -> list[dict]:
    """等切换月份后结果表真正加载完：出现过数据行，且行集连续 800ms 不再变化。

    切月瞬间表格会先被清空再异步回填，只读一次很容易读到空态，把整月误判成
    「无发票数据」（2.2.3 实测：2024年6月 107 张数电票就是这样被跳过的）。
    """
    deadline = time.monotonic() + timeout_s
    last: tuple | None = None
    stable_since: float | None = None
    while time.monotonic() < deadline:
        rows = _table_records(page, "下载")
        signature = tuple(tuple(row["cells"][:-1]) for row in rows)
        now = time.monotonic()
        if not signature:
            last, stable_since = None, None
        elif signature == last:
            if stable_since is not None and now - stable_since >= 0.8:
                return rows
        else:
            last, stable_since = signature, now
        page.wait_for_timeout(400)
    return _table_records(page, "下载")



def friendly_browser_error(exc_text: str) -> str:
    """浏览器进程中途退出时，把 Playwright 原文翻成可行动的提示。"""
    low = (exc_text or "").lower()
    if "target page, context or browser" in low or "browser has been closed" in low:
        return (f"{exc_text}（浏览器中途退出——多半是系统内存不足导致崩溃，"
                "请先关闭其他占内存的应用后重新同步）")
    return exc_text


def _invoice_number(path: Path) -> str:
    match = re.match(r"^dzfp_(\d+)_", path.name, re.I)
    return match[1] if match else ""


def retrieve_invoice_submissions(page: Page, submissions: list[OriginalSubmission], on_step=None,
                                 *, on_file=None, unassigned: list[Path] | None = None) -> None:
    """在同一个进度页领取本轮全部原件批次，并按提交区间归回各方向。"""
    submitted = [window for task in submissions for window in task.batches]
    unconfirmed = [window for task in submissions for window in task.unconfirmed]
    if not submitted and not unconfirmed:
        return
    by_window: dict[tuple[datetime, datetime], list[Path]] = {}
    fetched: list[Path] = []
    try:
        log(f"取件前所在页面：{(page.url or '')[:140]}")
    except PlaywrightError:
        log("取件前所在页面已关闭")
    if page.is_closed():
        # 申报表步骤可能把原标签带走；新开一个标签，入口会自己回办税首页
        page = page.context.new_page()
        log("已新开标签用于取件")
    capture_start = len(captured_downloads())
    progress = None
    try:
        _notify(on_step, "正在打开批量下载进度页")
        progress = enter_progress_page(page)
        progress._etax_original_checkpoint = on_file
        fetched = fetch_batch_zips(progress, submitted, on_step=on_step,
                                   unconfirmed=unconfirmed, by_window=by_window)
    finally:
        if progress is not None:
            progress._etax_original_checkpoint = None
        captured = [p for p in captured_downloads()[capture_start:]
                    if p.suffix.lower() in {".zip", ".pdf", ".ofd", ".xml"}]
        # 兜底：按提交窗口没配对上的 zip（税局生成慢、等待超时后重试的重复捕获）
        # 也要归档——原件按 dzfp_<发票号> 命名，入库 reconcile 按发票号匹配台账，
        # 不依赖方向，绝不能把已经下载到磁盘的原件丢掉。
        paired = {p.resolve() for files in by_window.values() for p in files}
        orphans = [p for p in dict.fromkeys(fetched + captured) if p.resolve() not in paired]
        if orphans:
            log(f"{len(orphans)} 个 zip 未按提交窗口配对，按发票号直接归档入库")
            if unassigned is not None:
                unassigned.extend(orphans)
            elif submissions:
                submissions[0].files.extend(orphans)
        for task in submissions:
            windows = set(task.batches + task.unconfirmed)
            task.missing_batches = len(windows - by_window.keys())
            for window in sorted(windows):
                task.files.extend(by_window.get(window, ()))


def _electronic_invoice_dates(detail_files: list[Path]) -> dict[str, str] | None:
    """读取同一批明细里的电子票号码和开票日，用于核对批量取件。"""
    import openpyxl
    try:
        from ..openpyxl_compat import patch_openpyxl_filter_tolerance
    except ImportError:
        from openpyxl_compat import patch_openpyxl_filter_tolerance
    patch_openpyxl_filter_tolerance()

    dates = {}
    read_sheet = False
    for path in detail_files:
        try:
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                sheet_name = resolve_sheet_name(workbook.sheetnames, "发票基础信息", "信息汇总表")
                sheet = workbook[sheet_name] if sheet_name else None
                if sheet is None:
                    continue
                rows = sheet.values
                for row in rows:
                    names = {str(value or "").strip(): idx for idx, value in enumerate(row)}
                    if "开票日期" in names and ("数电发票号码" in names or "发票号码" in names):
                        break
                else:
                    continue
                read_sheet = True
                for row in rows:
                    def value(name):
                        return row[names[name]] if name in names else None

                    digital = str(value("数电发票号码") or "").strip()
                    kind = str(value("发票票种") or value("发票类型") or "")
                    number = digital or (str(value("发票号码") or "").strip() if "电子" in kind else "")
                    if not number.isdigit():
                        continue
                    try:
                        parts = re.match(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})",
                                         str(value("开票日期")).strip())
                        if not parts:
                            continue
                        day = date(*map(int, parts.groups()))
                    except ValueError:
                        continue
                    dates[number] = day.isoformat()
            finally:
                workbook.close()
        except Exception as exc:
            log(f"暂无法读取发票明细作原件核对：{type(exc).__name__}")
    return dates if read_sheet else None


_REQUIRED_VERSIONS = {"pdf", "ofd"}


def _missing_versions(files: dict[tuple[str, str], Path],
                      dates: dict[str, str]) -> dict[str, set[str]]:
    """找出「已经有原件、但少了某个版式」的数电发票。

    税局批量打包偶发漏一个版式文件（约每 100 张漏 1 个），常见是 PDF 或 OFD。
    完全没有文件的发票不在这里处理——那属于整个批次没取回，由对账提示。
    """
    have: dict[str, set[str]] = {}
    for number, ext in files:
        if number in dates:
            have.setdefault(number, set()).add(ext.lstrip("."))
    missing = {}
    for number, formats in have.items():
        if not formats:
            continue
        lacking = _REQUIRED_VERSIONS - formats
        if lacking:
            missing[number] = lacking
    return missing


def _version_windows(days: list[str]) -> list[tuple[str, str]]:
    """缺版式的发票按开票日归并：日期相近就并成一次下载，否则逐日重下。

    原来只取前 3 天，跨月的大区间永远只能补到最早那几天（2.2.3 实测：
    9 个开票日补了 3 天，剩下的重跑几次才轮得到）。现在全列出来，靠
    `_refetch_versions` 的时间预算兜住总耗时。
    """
    if not days:
        return []
    first, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    if (last - first).days <= 7:
        return [(days[0], days[-1])]
    return [(day, day) for day in days]


def _refetch_versions(page: Page, direction: str, archive_dir: Path, out_dir: Path,
                      wanted: dict[str, set[str]], dates: dict[str, str],
                      extensions: set[str], on_step,
                      files_seen: set[tuple[str, str]],
                      budget_s: float = 300.0) -> dict[tuple[str, str], Path]:
    """按开票日重新下载，只保留缺失的版式文件。"""
    days = sorted({dates[number] for number in wanted if dates.get(number)})
    windows = _version_windows(days)
    deadline = time.monotonic() + budget_s
    skipped = 0
    added: dict[tuple[str, str], Path] = {}
    for start, end in windows:
        if time.monotonic() >= deadline:
            skipped += 1
            continue
        _notify(on_step, f"税局批量包缺版式文件，正在按开票日期 {start} 重新下载…")
        try:
            queried = do_query(page, start, end, direction, digital_types=True)
            if queried is None:
                raise RuntimeError("未进入全量发票查询结果页")
            page = queried
            submission = submit_invoice_originals(queried, "ALL", direction, None, on_step,
                                                  filter_types=False)
            retrieve_invoice_submissions(submission.page, [submission], on_step)
        except BusinessLoginRequired:
            raise
        except (PlaywrightError, RuntimeError, OSError) as exc:
            _notify(on_step, f"{start} 缺版式补下失败：{human_error(exc)}", warning=True)
            continue
        tmp = Path(mkdtemp(prefix="versions_", dir=archive_dir))
        try:
            for download in dict.fromkeys(submission.files):
                if download.suffix.lower() == ".zip":
                    got = extract_batch_zip(download, tmp, extensions)
                elif download.suffix.lower() in extensions:
                    got = [download]
                else:
                    continue
                for file in got:
                    number = _invoice_number(file)
                    ext = file.suffix.lower()
                    if number not in wanted or ext.lstrip(".") not in wanted[number]:
                        continue
                    key = (number, ext)
                    if key in files_seen:
                        continue
                    target = out_dir / file.name
                    if target.exists():
                        target = out_dir / f"{file.stem}_补{file.suffix}"
                    shutil.copy2(file, target)
                    added[key] = target
                    files_seen.add(key)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if skipped:
        _notify(on_step, f"补版式超出本次时间预算，还有 {skipped} 个开票日未尝试，"
                         "稍后重跑原件可继续补", warning=True)
    return added


def export_invoice_files(page: Page, fmt: str = "ALL", direction: str = "取得",
                         d1: str | None = None, d2: str | None = None,
                         max_pages: int | None = None, on_step=None,
                         detail_files: list[Path] | None = None,
                         reconcile_in_ledger: bool = False,
                         prepared: dict[tuple[str, str], OriginalSubmission] | None = None,
                         *, collect_only: bool = False) -> list[Path]:
    """按选定区间提交各页下载，轮询已提交的批次并核对结果。"""
    d1, d2 = tuple(sorted((d1, d2))) if d1 and d2 else _ask_range()
    log(f"=== 电子发票原件（批量）：{direction}，{d1} 至 {d2} ===")
    need_detail = not reconcile_in_ledger and detail_files is None
    detail_files = list(detail_files or [])
    archive_dir = config.ARCHIVE_DIR / "03_originals"
    archive_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(mkdtemp(prefix=f"{direction}_", dir=archive_dir))
    extensions = {".pdf", ".ofd", ".xml"} if fmt == "ALL" else {_EXT_BY_FMT[fmt]}
    files: dict[tuple[str, str], Path] = {}
    covered: set[str] = set()
    submissions: list[OriginalSubmission] = []
    for start, end in _date_windows(d1, d2):
        submission = (prepared or {}).get((start, end))
        if submission is None:
            if collect_only:
                continue
            _notify(on_step, f"按开票日期查询{direction}原件（{start} 至 {end}）")
            try:
                queried = do_query(page, start, end, direction)
                if queried is None:
                    raise RuntimeError("未进入全量发票查询结果页")
                page = queried
                if need_detail:
                    try:
                        detail_files.extend(_export_invoice_detail_window(page, direction,
                                                                            start, end, on_step))
                    except BusinessLoginRequired:
                        raise
                    except (PlaywrightError, RuntimeError, OSError) as exc:
                        log(f"{start} 至 {end} 原件对账明细未取得：{exc}")
                submission = submit_invoice_originals(page, fmt, direction, max_pages, on_step)
            except BusinessLoginRequired:
                raise
            except (PlaywrightError, RuntimeError, OSError) as exc:
                _notify(on_step, f"{start} 至 {end} 原件查询或提交失败：{human_error(exc)}", warning=True)
                continue
        page = submission.page
        submissions.append(submission)
    if not collect_only:
        try:
            retrieve_invoice_submissions(page, submissions, on_step)
        except BusinessLoginRequired:
            raise
        except (PlaywrightError, RuntimeError) as exc:
            _notify(on_step, f"原件取件未完成：{human_error(exc)}", warning=True)
    downloads = [file for submission in submissions for file in submission.files]
    for download in dict.fromkeys(downloads):
        if download.suffix.lower() == ".zip":
            originals = extract_batch_zip(download, out_dir, extensions)
        elif download.suffix.lower() in extensions:
            originals = [download]
        else:
            continue
        for file in originals:
            number = _invoice_number(file)
            key = (number or file.name, file.suffix.lower())
            if key in files:
                if file.parent == out_dir:
                    file.unlink()
                continue
            if file.parent != out_dir:
                target = out_dir / file.name
                if target.exists():
                    target = out_dir / f"{file.stem}_direct{file.suffix}"
                shutil.copy2(file, target)
                file = target
            files[key] = file
            if number:
                covered.add(number)
    # 税局批量包偶尔漏一个版式（常见 PDF / OFD）：按开票日重下一次，只补缺的文件
    if fmt == "ALL" and detail_files:
        try:
            number_days = _electronic_invoice_dates(detail_files)
        except Exception as exc:
            log(f"缺版式检查读取明细失败：{type(exc).__name__}")
            number_days = None
        if number_days:
            number_days = {number: day for number, day in number_days.items()
                           if d1 <= day <= d2}
            wanted = _missing_versions(files, number_days)
            if wanted:
                lacking = sorted({fmt for formats in wanted.values() for fmt in formats})
                _notify(on_step, f"税局批量包缺 {len(wanted)} 张发票的"
                                 f"{'/'.join(fmt.upper() for fmt in lacking)} 版式，准备补下")
                added = _refetch_versions(page, direction, archive_dir, out_dir, wanted,
                                          number_days, extensions, on_step, set(files))
                files.update(added)
                covered.update(number for number, _ in added)
                left = sorted(number for number in wanted
                              if any((number, "." + fmt) not in files
                                     for fmt in wanted[number]))
                if left:
                    preview = "、".join(left[:3])
                    more = f" 等 {len(left)} 张" if len(left) > 3 else ""
                    _notify(on_step, f"缺版式补下 {len(added)} 个文件；另有 {len(left)} 张在本轮下载中"
                                     f"未取到 {'/'.join(fmt.upper() for fmt in lacking)} 版式"
                                     f"（{preview}{more}）。已入库的以台账为准，仍缺的可再重跑原件",
                            warning=True)
                else:
                    _notify(on_step, f"缺版式已补齐：新增 {len(added)} 个文件")
    elif fmt == "ALL":
        log("未选发票明细，跳过缺版式检查")

    if downloads and not files:
        _notify(on_step, "税局返回的文件中未找到可归档的电子发票原件", warning=True)
    expected = None if reconcile_in_ledger else _electronic_invoice_dates(detail_files)
    if expected is not None:
        expected = {number: day for number, day in expected.items() if d1 <= day <= d2}
    if reconcile_in_ledger:
        batches = sum(len(submission.batches) for submission in submissions)
        submitted_note = f"已提交 {batches} 批、" if batches and not files else ""
        _notify(on_step, f"{submitted_note}本次取回 {len(covered)} 张、{len(files)} 个文件，"
                "入库后按发票台账核对")
    elif expected is None:
        _notify(on_step, f"已取回 {len(covered)} 张、{len(files)} 个文件，缺少发票明细，无法核对完整性",
                warning=True)
    else:
        missing = len(expected.keys() - covered)
        _notify(on_step, f"原件对账 {len(expected) - missing} / {len(expected)} 张，已取得 {len(files)} 个文件"
                         + (f"，仍缺 {missing} 张" if missing else ""),
                warning=bool(missing))
    return list(files.values())


def _enter_deduction(page: Page) -> Page:
    label = "抵扣类勾选"
    home = _invoice_home(page, "发票勾选确认")
    if not _menu_visible(home, "发票勾选确认"):
        # 全量查询页/工作台的左侧菜单可能收在「发票业务」一级菜单里，
        # 先展开父菜单；点不到再退回直接找「发票勾选确认」。
        try:
            home = _expand_menu(home, "发票业务",
                                lambda p: _menu_visible(p, "发票勾选确认"))
        except RuntimeError as exc:
            log(f"展开「发票业务」菜单未完成：{exc}")
    if not _menu_visible(home, label):
        home = _expand_menu(home, "发票勾选确认", lambda p: _menu_visible(p, label))
    return _menu_page(home, label, lambda p: _body_has(p, "勾选状态")
                      or _menu_visible(p, "税款所属期"), seconds=20)


def export_deduction_detail(page: Page, status: str | None = None) -> list[Path]:
    """进项勾选明细：发票业务 → 发票勾选确认 → 抵扣类勾选 →
    勾选状态（已勾选/未勾选）→ 查询 → 导出。"""
    log("=== 导出进项勾选明细（用途确认信息表）===")

    page = _enter_deduction(page)

    # 「已勾选」是「勾选状态」下拉的取值，不是页签
    status = status or _ded_status()
    if not select_by_item_label(page, "勾选状态", status):
        log(f"「勾选状态」未能切到「{status}」，继续导出当前列表。")
    page.wait_for_timeout(1500)

    if not (click_button(page, "查询") or click_text(page, "查询", exact=True)):
        manual_step(page, "请点击「查询」")
    page.wait_for_timeout(3500)
    rows = page.evaluate(
        """() => [...document.querySelectorAll('tbody tr')]
                 .filter(tr => tr.innerText && !tr.innerText.includes('暂无数据')).length"""
    )
    log(f"{status}列表：{rows} 行")
    if rows == 0:
        log(f"提示：本期没有「{status}」发票（可能尚未做勾选或统计确认）。")
    dump_snapshot(page, "勾选查询结果")

    captured_from = len(captured_downloads())
    dir_before = snapshot_download_dir()
    sys_before = snapshot_system_downloads()

    if not (click_button(page, "导出") or click_text(page, "导出", exact=True)):
        manual_step(page, "请点击「导出」")
        return []
    page.wait_for_timeout(1000)
    click_first_of(page, ["导出全部", "全部导出", "导出明细", "导出选中"])

    files = _export_wait(page, {".xlsx", ".xls", ".zip"}, timeout=120, tag="勾选明细",
                         captured_from=captured_from, dir_before=dir_before,
                         sys_before=sys_before)
    if not files:
        return []
    return archive(files, "进项勾选明细", tag=status)


# ---------------------------------------------------------------------------
# 任务 7/8：纳税申报表（两阶段）
# ---------------------------------------------------------------------------
_QUERY_DATE_TAG_JS = """
label => {
    document.querySelectorAll('[data-tax-query-date]').forEach(e => e.removeAttribute('data-tax-query-date'));
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const read = el => (el.textContent || '').replace(/[\\s＊*：:（）()]/g, '');
    const fields = new Map();
    for (const title of document.querySelectorAll('label, div, span')) {
        const text = read(title);
        if (!text.startsWith(label) || !visible(title)) continue;
        const suffix = text.slice(label.length);
        if (!/^(起始|开始|结束|截止|起|止)?$/.test(suffix)) continue;
        for (let box = title, depth = 0; box && depth < 5; box = box.parentElement, depth++) {
            const inputs = title.control ? [title.control] : [...box.querySelectorAll('input')]
                .filter(i => i.type !== 'hidden' && visible(i));
            if (!inputs.length) continue;
            if (suffix && inputs.length === 1) {
                fields.set(/止|结束|截止/.test(suffix) ? 1 : 0, inputs[0]);
            } else if (!suffix && inputs.length === 2 && box.querySelector(
                '.t-range-input, .el-date-editor--daterange, .ant-picker-range, [class*=date-range]'
            )) {
                // 按视觉位置排序，不能按 DOM 顺序：北京门户的起/止输入框
                // DOM 顺序与显示顺序相反，按 DOM 写会把起止日期写反
                // （实测「起 2025-04-01 / 止 2024-06-30」）。
                const ordered = inputs.slice().sort((a, b) => {
                    const ra = a.getBoundingClientRect();
                    const rb = b.getBoundingClientRect();
                    if (Math.abs(ra.top - rb.top) > 4) return ra.top - rb.top;
                    return ra.left - rb.left;
                });
                fields.set(0, ordered[0]);
                fields.set(1, ordered[1]);
            }
            break;
        }
        if (fields.size === 2) break;
    }
    if (fields.size === 2 && fields.get(0) !== fields.get(1)) {
        fields.forEach((el, i) => el.setAttribute('data-tax-query-date', String(i)));
        return 2;
    }
    return 0;
}
"""


def _query_date_controls(page: Page, label: str):
    for frame in page.frames:
        try:
            if frame.is_detached():
                continue
            # frame.evaluate 没有超时参数：页面卡死（内存不足时常见）会一直挂住，
            # 整步被心跳判死、日志停在上一行看不出卡在哪。先用带超时的 wait_for
            # 探一下该 frame 是否还响应，不响应就直接跳过。
            frame.locator("body").wait_for(state="attached", timeout=2000)
        except PlaywrightError:
            continue
        try:
            tagged = frame.evaluate(_QUERY_DATE_TAG_JS, label)
        except PlaywrightError:
            continue
        if tagged == 2:
            return [frame.locator(f"[data-tax-query-date='{idx}']") for idx in range(2)]
    return []


def _fill_query_dates(page: Page, label: str, d1: str, d2: str) -> bool:
    """按字段标签设置日期，并在失焦后读回核验。"""
    # 税局不认「起 > 止」，宁可就地对调也不要静默查出空结果
    if d2 < d1:
        d1, d2 = d2, d1
    fields = _query_date_controls(page, label)
    if not fields:
        log(f"未识别「{label}起／止」控件")
        return False
    def read_values():
        return _read_query_dates(page, label)

    values = read_values()
    if len(values) != 2:
        log(f"「{label}」起／止控件读回 {len(values)} 个，无法校验")
        return False
    if any(loc.evaluate("el => !!el.closest('.t-date-picker')") for loc in fields):
        # 三期：税局的日期面板偶发「点开是空面板」，上一轮还会把浮层留在
        # 打开状态。多给一轮，每轮开始先把浮层关掉再点（四川 2.6.1 实测：
        # 同一控件第一次超时、30 秒后同一条路径就成功了）。
        for attempt in range(3):
            if attempt:
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)
                except PlaywrightError:
                    pass
            order = (1, 0) if values[1] and values[1] < d1 else (0, 1)
            for idx in order:
                value = (d1, d2)[idx]
                fields = _query_date_controls(page, label)
                if not fields:
                    return False
                if values[idx] != value and not _select_calendar_day(page, fields[idx], value):
                    break
            values = read_values()
            if values == [d1, d2]:
                log(f"「{label}」已确认：{d1} 至 {d2}")
                return True
            if len(values) != 2:
                break
            log(f"第 {attempt + 1} 轮点选后回读：{values}（期望 {d1} 至 {d2}）")
        log(f"未能点选「{label}」{d1} 至 {d2}，页面当前日期：{values}")
        return False
    for method in ("keyboard", "fill", "calendar"):
        order = (1, 0) if len(values) == 2 and values[1] and values[1] < d1 else (0, 1)
        for idx in order:
            value = (d1, d2)[idx]
            fields = _query_date_controls(page, label)
            if not fields:
                break
            loc = fields[idx]
            try:
                current = loc.input_value(timeout=2000).strip()
                if current.replace("/", "-").replace(".", "-") == value:
                    continue
                if method == "calendar":
                    _select_calendar_day(page, loc, value)
                    continue
                input_type = loc.evaluate("el => el.type")
                loc.evaluate("el => el.removeAttribute('readonly')")
                if method == "keyboard" and input_type == "text":
                    loc.press("Control+a", timeout=2500)
                    loc.press("Backspace", timeout=2500)
                    loc.press_sequentially(value, delay=35, timeout=2500)
                    loc.press("Enter", timeout=2500)
                else:
                    loc.fill(value, timeout=2500)
                loc.evaluate("""el => {
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    el.blur();
                }""")
                page.wait_for_timeout(200)
            except Exception as exc:
                log(f"{label}输入失败：{type(exc).__name__}")
                break
        values = read_values()
        if values == [d1, d2]:
            log(f"「{label}」已确认：{d1} 至 {d2}")
            return True
    log(f"{label}读回为 {values}，期望 {d1} 至 {d2}")
    return False


_DAY_PANEL = ".t-date-picker__panel:visible"
_DAY_OPTIONS = ".t-select__dropdown:visible, .t-select__list:visible, [role=listbox]:visible"
_DISABLED_DATE = "[disabled], [aria-disabled=true], .t-is-disabled, [class*=cell--disabled]"


def _calendar_click(control) -> None:
    """点选可用的日期控件，处理离屏浏览器中日历与页签的叠层。"""
    try:
        control.click(timeout=1100)
    except PlaywrightError as exc:
        if not control.is_visible() or control.evaluate(
            "(el, selector) => !!el.closest(selector)", _DISABLED_DATE, timeout=1200
        ):
            raise
        # 鼠标点击被遮挡时 Playwright 会超时；改用 JS 事件能穿过浮层，但组件
        # 若绑的是 mousedown/mouseup，这次点选就会「静默失败」。把遮挡原因
        # 写进日志，下次看到「点击未回写组件」就能直接对上。
        log(f"日期控件鼠标点击被遮挡，改用 JS 事件：{human_error(exc)}")
        control.dispatch_event("click", timeout=1500)


def _log_visible_options(shown_options, part: str, target: int, exc: Exception) -> None:
    """年份/月份下拉没点中时，把实际可见选项写进日志，下次不用再猜。"""
    try:
        texts = shown_options.locator(
            ".t-select-option:visible, li:visible, [role=option]:visible"
        ).all_inner_texts()[:12]
    except PlaywrightError:
        texts = []
    log(f"「{part}」下拉未选中 {target}（{type(exc).__name__}），可见选项：{texts or '无'}")


def _type_calendar_part(picker, target: int) -> bool:
    """年/月控制器直接输入数字（下拉点不开时的兜底）。

    四川站实测：点 header 里的月 input 后下拉根本没渲染出来（日志里
    「可见选项：无」），但控制器本身就是可编辑 input，敲进去就能生效。
    """
    try:
        picker.click(timeout=1200)
    except PlaywrightError:
        pass
    try:
        picker.evaluate("el => el.removeAttribute('readonly')")
        picker.fill(str(target), timeout=1500)
        picker.press("Enter", timeout=1500)
        return True
    except PlaywrightError:
        return False


def _select_calendar_day(page: Page, field, value: str) -> bool:
    """操作日期面板并读回已提交的日期，退出时关闭浮层。"""
    frame = field.element_handle(timeout=2000).owner_frame()
    panel = frame.locator(_DAY_PANEL).last
    shown_options = frame.locator(_DAY_OPTIONS)
    year, month, day = map(int, value.split("-"))
    try:
        if panel.is_visible():
            frame.locator("body").press("Escape", timeout=1000)
            field.evaluate("el => el.blur()", timeout=1000)
        # 这里不能用 scroll_into_view_if_needed：选完起日期后页面常有动画/重排，
        # 元素一直「不稳定」会直接超时（2.2.8 实测：申报日期止框必挂）。
        # 只要元素可见就够了，滚动失败不影响点击。
        try:
            field.scroll_into_view_if_needed(timeout=1200)
        except PlaywrightError:
            pass
        _calendar_click(field)
        panel.wait_for(state="visible", timeout=1700)
        for part, target in (("year", year), ("month", month)):
            picker = panel.locator(f".t-date-picker__header-controller-{part} input:visible").first
            if not picker.count():
                inputs = panel.locator(".t-date-picker__header .t-select input:visible").all()
                picker = next((el for el in inputs if bool(re.search(r"\d{4}", el.input_value(timeout=1000)))
                               == (part == "year")), None)
                if picker is None:
                    log(f"日期面板未找到「{part}」控制器（面板结构可能已改版）")
                    return False
            if re.sub(r"\D", "", picker.input_value(timeout=1200)).lstrip("0") == str(target):
                continue
            # TDesign 的年/月控制器是 readOnly input：点 input 不会展开下拉，
            # 必须点外层 .t-select-input 容器（北京 2.6.2 实测：点容器必出
            # 「1 月…12 月」；点 input 在部分站点毫无反应，正是四川那次的
            # 「可见选项：无」）。
            opener = picker.locator("xpath=ancestor::*[contains(@class,'t-select-input')][1]")
            if not opener.count():
                opener = picker.locator("xpath=ancestor::*[contains(@class,'t-select')][1]")
            _calendar_click(opener.first if opener.count() else picker)
            # 年份/月份选项在 TDesign 里是 li.t-select-option 包一层 span，两层文本一样。
            # 原来用 get_by_text(...).last：湖北站实测会解析到不可见的克隆节点，
            # wait_for 一直超时（日志里能看到 "locator resolved to visible <span>2024</span>"
            # 却仍报 Timeout）。改成只在可见选项里找，且取第一个。
            pattern = re.compile(rf"^\s*0?{target}\s*[年月]?\s*$")
            option = shown_options.locator(
                ".t-select-option:visible, li:visible, [role=option]:visible"
            ).filter(has_text=pattern).first
            if not option.count():
                # 容器也没展开，退回点 input 再试一次
                try:
                    _calendar_click(picker)
                except PlaywrightError:
                    pass
                option = shown_options.locator(
                    ".t-select-option:visible, li:visible, [role=option]:visible"
                ).filter(has_text=pattern).first
            if not option.count():
                option = shown_options.get_by_text(pattern).first
            if option.count():
                try:
                    option.wait_for(state="visible", timeout=2400)
                    _calendar_click(option)
                except PlaywrightError as exc:
                    _log_visible_options(shown_options, part, target, exc)
            try:
                changed = (re.sub(r"\D", "", picker.input_value(timeout=1200)).lstrip("0")
                           != str(target))
            except PlaywrightError:
                # 选完选项后面板会重排，旧 locator 可能已脱离文档；这不算失败，
                # 交给下面的回读循环判断（原逻辑就是这么兜的）。
                changed = False
            if changed:
                # 选项始终点不到：直接把数字敲进控制器
                if not _type_calendar_part(picker, target):
                    _log_visible_options(shown_options, part, target, TimeoutError("选项不可点"))
                    return False
            for _ in range(8):
                if re.sub(r"\D", "", picker.input_value(timeout=1200)).lstrip("0") == str(target):
                    break
                page.wait_for_timeout(120)
            else:
                try:
                    shown = picker.input_value(timeout=800)
                except PlaywrightError:
                    shown = "?"
                log(f"「{part}」未能切到 {target}，控制器仍显示 {shown!r}")
                return False
        # 年/月确定后下拉可能还开着，挡住下面的日期格；万一 Escape 把整个
        # 面板也关了，就重新点开
        try:
            if shown_options.count():
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
                if not panel.is_visible():
                    _calendar_click(field)
                    panel.wait_for(state="visible", timeout=1500)
        except PlaywrightError:
            pass
        cell = panel.locator(f"[title='{value}']:visible, [data-date='{value}']:visible").first
        try:
            # 切完年/月后日期格是重新渲染的，is_visible() 当场判断会误判成
            # 「不存在」，退到按日号找格后点到别的月份上。
            cell.wait_for(state="visible", timeout=900)
        except PlaywrightError:
            cell = panel.locator(
                ".t-date-picker__cell:not([class*=disabled]):not([class*=additional]):visible"
            ).filter(has_text=re.compile(rf"^\s*{day}\s*$")).first
        try:
            cell.wait_for(state="visible", timeout=1700)
        except PlaywrightError:
            log(f"日历面板里没有 {value} 的日期格（面板可能停在其它月份）")
            return False
        if cell.evaluate("(el, selector) => !!el.closest(selector)", _DISABLED_DATE, timeout=1200):
            log(f"{value} 的日期格处于禁用状态，无法点选")
            return False
        _calendar_click(cell)
        selected = ""
        for _ in range(8):
            selected = field.input_value(timeout=1200).strip().replace("/", "-").replace(".", "-")
            if selected == value:
                return True
            page.wait_for_timeout(120)
        log(f"点选 {value} 后日期框仍显示 {selected!r}，单元格点击未回写组件")
    except PlaywrightError as exc:
        log(f"日历点选 {value} 失败：{exc}")
    finally:
        try:
            if panel.is_visible():
                page.keyboard.press("Escape")
                field.evaluate("el => el.blur()", timeout=1000)
        except PlaywrightError:
            pass
    return False


_ISO_DAY = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}")


def _filing_period(row: dict) -> tuple[str, str] | None:
    text = " ".join(filter(None, (
        _column(row, "所属期起", "所属期开始"),
        _column(row, "所属期止", "所属期结束"),
    ))) or _column(row, "税款所属期", "所属期")
    days = [day.replace("/", "-") for day in _ISO_DAY.findall(text)]
    return (days[0], days[1]) if len(days) >= 2 else None


def _filing_type(row: dict) -> str:
    name = _column(row, "申报表种类", "申报表名称", "税（费）种", "税种", "表单名称")
    text = " ".join(row["cells"])
    if "增值税" in text:
        return "增值税"
    if "企业所得税" in text:
        return "企业所得税"
    return name


def _date_windows(start: str, end: str):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    while first <= last:
        stop = min(first + timedelta(days=MAX_SPAN_DAYS - 1), last)
        yield first.isoformat(), stop.isoformat()
        first = stop + timedelta(days=1)


def span_note(windows: list[tuple[str, str]], index: int) -> str:
    """多段查询时的进度说明：税局单次限一年，超长区间必须拆段。

    平年（365 天）一段查完；闰年（366 天）或跨年区间会拆出末段，
    例如 2024-01-01~12-31 会拆出 12-31 单独一段，不是程序算错日期。
    """
    if len(windows) <= 1:
        return ""
    d1, d2 = windows[index]
    span = (date.fromisoformat(d2) - date.fromisoformat(d1)).days + 1
    return f"（税局单次限一年，第 {index + 1}/{len(windows)} 段，本段 {span} 天）"


def _month_range(d1: str, d2: str) -> tuple[str, str]:
    first, last = sorted(map(date.fromisoformat, (d1, d2)))
    return (first.replace(day=1).isoformat(),
            last.replace(day=monthrange(last.year, last.month)[1]).isoformat())


def _filed_day(row: dict) -> str:
    for label in ("申报日期", "申报时间"):
        day = _ISO_DAY.search(_column(row, label).replace("/", "-"))
        if day:
            return day[0]
    return ""


def _filing_revision(row: dict) -> str:
    day = _filed_day(row)
    if not day:
        return ""
    filed = _column(row, "申报时间") + " " + _column(row, "申报日期")
    clock = re.search(r"(\d{2}):(\d{2})(?::(\d{2}))?", filed)
    correction = _column(row, "更正类型", "申报类型")
    corrected = ("更正后" in correction or correction in ("更正", "更正申报", "更正表"))
    return f"{day.replace('-', '')}-{int(corrected)}-{''.join(clock.groups('00')) if clock else '000000'}"


def _latest_filing_rows(page, start, end, *, action="导出"):
    """先遍历所选窗口的结果，再提交最新版，以免同日旧表也进入取件队列。"""
    winners = {}
    pages_seen = set()
    while True:
        rows = _table_records(page, action)
        signature = tuple(_filing_row_key(row) for row in rows)
        if signature in pages_seen:
            raise RuntimeError("申报记录翻页后未刷新")
        pages_seen.add(signature)
        for row in rows:
            day = _filed_day(row)
            period = _filing_period(row)
            if not period or not start <= day <= end or not _ISO_DAY.fullmatch(day):
                continue
            if _column(row, "作废标志") in ("已作废", "作废", "是"):
                continue
            title = (_column(row, "表单名称", "申报表种类", "申报表名称") if action == "下载"
                     else _column(row, "申报表种类", "申报表名称", "表单名称"))
            key = (title or _filing_row_key(row), period)
            revision = _filing_revision(row)
            if key not in winners or revision >= winners[key][0]:
                winners[key] = (revision, (len(pages_seen), row["index"], *_filing_row_key(row)))
        if not rows or not goto_next_page(page):
            break
    if len(pages_seen) > 1 and not _goto_first_page(page):
        raise RuntimeError("申报记录无法返回第一页")
    return {row_key for _, row_key in winners.values()}


def request_tax_return_export(page: Page, d1: str, d2: str, on_step=None, on_login=None):
    """按申报日期查记录，税款所属期用于核对取件并标记归档。"""
    _notify(on_step, "正在打开申报信息查询")
    page = _with_filing_login(page, _enter_filing_query, on_login)
    if page is None:
        raise RuntimeError("未进入申报信息查询")

    period_controls = _query_date_controls(page, "税款所属期")
    if any(field.input_value().strip() for field in period_controls):
        if not click_text(page, "重置", exact=True):
            raise RuntimeError("未能清除页面上已有的税款所属期筛选")
        _wait_table(page)
        if any(field.input_value().strip() for field in _query_date_controls(page, "税款所属期")):
            raise RuntimeError("税款所属期筛选仍有值，无法仅按申报日期查询")
    start, end = _month_range(d1, d2)
    _notify(on_step, f"正在查询申报日期 {start} 至 {end}")
    if not _fill_query_dates(page, "申报日期", start, end):
        # 再给一次机会：重新进一次申报信息查询（页面残留浮层时，就地重试
        # 基本无效）。仍不行就按页面当前区间继续并把风险说清楚——一次控件
        # 抽风不该让整家企业一份申报表都拿不到（四川 2.6.1 就是这么丢的）。
        log(f"申报日期控件未接受 {start} 至 {end}，重新进入申报信息查询后重试")
        try:
            page = _with_filing_login(page, _enter_filing_query, on_login) or page
            if not _fill_query_dates(page, "申报日期", start, end):
                current = [field.input_value() for field in _query_date_controls(page, "申报日期")]
                _notify(on_step, f"申报日期控件未能设为 {start} 至 {end}"
                                 f"（页面当前 {current}），按当前区间继续，可能只导出部分申报表",
                        warning=True)
        except (PlaywrightError, RuntimeError) as exc:
            _notify(on_step, f"申报日期控件未能设置（{human_error(exc)}），按页面当前区间继续",
                    warning=True)
    _query_table(page)
    selected = _latest_filing_rows(page, start, end)
    started = _portal_now()
    requested: dict[tuple, tuple[str, tuple[str, str] | None]] = {}
    attempted: set[tuple] = set()
    direct: set[tuple] = set()
    downloaded: list[Path] = []
    try:
        visited: set[tuple] = set()
        while True:
            rows = _table_records(page, "导出")
            signature = tuple(_filing_row_key(row) for row in rows)
            if signature in visited:
                _notify(on_step, "申报记录翻页后未刷新", warning=True)
                break
            visited.add(signature)
            for row in rows:
                key = (len(visited), row["index"], *_filing_row_key(row))
                period = _filing_period(row)
                filed = _filed_day(row)
                if not period or not _ISO_DAY.fullmatch(filed) or not (start <= filed <= end):
                    continue
                if key not in selected or key in attempted:
                    continue
                attempted.add(key)
                if not row["action"]:
                    _notify(on_step, f"{filed} 的最新申报记录缺少导出按钮", warning=True)
                    continue
                _notify(on_step, f"正在导出申报日期 {filed} 的记录（税款所属期 {period[0]} 至 {period[1]}）")
                fresh = next((r for r in _table_records(page, "导出")
                              if r["action"] and r["index"] == row["index"] and _filing_row_key(r) == key[2:]
                              and _filed_day(r) == filed
                              and _filing_period(r) == period), None)
                if fresh is None:
                    _notify(on_step, "有申报记录的导出按钮在刷新后未找到", warning=True)
                    continue
                capture = len(captured_downloads())
                try:
                    _row_action(fresh)
                    page.wait_for_timeout(700)
                    _dialog_click(page, "确定", "确认", "是", purpose="导出")
                    page.wait_for_timeout(800)
                except Exception as exc:
                    _notify(on_step, f"有申报记录无法提交导出：{human_error(exc)}", warning=True)
                    continue
                revision = _filing_revision(row)
                request_id = (filed, revision, *key)
                requested[request_id] = (_filing_type(row), period)
                files = _filing_pdfs(captured_downloads()[capture:], period, revision,
                                     _column(row, "申报表种类", "申报表名称"))
                if files:
                    direct.add(request_id)
                    downloaded.extend(files)
            if not rows or not goto_next_page(page):
                break
    except Exception as exc:
        _notify(on_step, f"申报记录查询未完成：{human_error(exc)}", warning=True)

    if selected and not requested:
        _notify(on_step, "找到申报记录，但未成功提交导出，请查看采集日志", warning=True)
    elif not requested:
        _notify(on_step, f"查询结果中没有申报日期在 {start} 至 {end} 的可导出记录")
    return page, started, {k: v for k, v in requested.items() if k not in direct}, downloaded


def _filing_form_matches(row: dict, requested: dict) -> set[tuple]:
    period, kind = _filing_period(row), _filing_type(row)
    filed = _filed_day(row)
    if not period:
        return set()
    matches = {key for key, (expected_kind, expected_period) in requested.items()
            if (not filed or not _ISO_DAY.fullmatch(key[0]) or key[0] == filed)
            and period == expected_period and (not kind or not expected_kind
                                               or kind in expected_kind or expected_kind in kind)}
    if not matches or not filed:
        return matches
    revision = _filing_revision(row)
    has_type = bool(_column(row, "更正类型"))
    has_time = bool(re.search(r"\d{2}:\d{2}", _column(row, "申报时间") + _column(row, "申报日期")))
    return {key for key in matches if len(key) < 2
            or (not has_type or revision[9] == key[1][9])
            and (not has_time or key[1][-6:] == "000000" or revision[-6:] == key[1][-6:])}


def _filing_row_key(row: dict) -> tuple:
    # 翻页或重新查询可能复用行号和 DOM id，附表必须同时匹配名称和实际属期。
    cells = row["cells"]
    data = cells[1:-1] if cells and cells[0].isdigit() else cells[:-1]
    return (*data, row.get("id", ""))


def _filing_download_page(page: Page) -> Page | None:
    return _find_filing_page(page, is_filing_download_page, download=True)


def is_filing_download_page(page: Page) -> bool:
    return (not _is_login_page(page) and _menu_visible(page, "查询")
            and ("sbbdxz" in page.url or _body_has(page, "申报表单下载", "表单名称")))


def fetch_tax_returns(page: Page, requested: dict, since: datetime, wait_minutes: int = 15,
                      on_step=None, on_login=None,
                      *, date_range: tuple[str, str] | None = None) -> list[Path]:
    """固定申报日期范围，只在税局尚未生成表单时刷新取件列表。"""
    _notify(on_step, "正在打开申报表单下载页")
    page = _with_filing_login(page, _filing_download_page, on_login)
    if page is None:
        _notify(on_step, f"已提交 {len(requested)} 条申报记录，未能进入申报表单下载", warning=True)
        return []

    def set_download_range(target) -> bool:
        # 取件页的日期筛选只影响「取件列表的默认区间」，清不掉/设不上
        # 不该让整步失败：记一条提示，按页面当前条件继续核对即可。
        if not (date_range and _query_date_controls(target, "申报日期")):
            return False
        if any(field.input_value().strip() for field in _query_date_controls(target, "税款所属期")):
            if not click_text(target, "重置", exact=True):
                _notify(on_step, "取件页的税款所属期筛选没能清掉，按当前条件继续", warning=True)
                return False
            _wait_table(target)
            if any(field.input_value().strip() for field in _query_date_controls(target, "税款所属期")):
                _notify(on_step, "取件页的税款所属期筛选仍有值，按当前条件继续", warning=True)
                return False
        if not _fill_query_dates(target, "申报日期", *date_range):
            _notify(on_step, f"取件页未能设置申报日期 {date_range[0]} 至 {date_range[1]}，按当前条件继续",
                    warning=True)
            return False
        return True

    if date_range is None:
        days = [key[0] for key in requested if _ISO_DAY.fullmatch(key[0])]
        if days:
            date_range = _month_range(min(days), max(days))
    set_download_range(page)
    deadline = time.monotonic() + wait_minutes * 60
    matched: set[tuple] = set()
    done: set[tuple] = set()
    files: list[Path] = []
    last_error = ""
    stall = {"count": 0, "mark": (-1, -1), "page_size": True}
    while time.monotonic() < deadline:
        _notify(on_step, f"正在取回申报表，已匹配 {len(matched)} / {len(requested)} 条申报记录"
                         f"，已下载 {len(files)} 份 PDF")
        try:
            pending = _scan_filing_downloads(page, requested, since, deadline, on_step, done, matched, files,
                                             stall=stall)
            if not pending and requested.keys() <= matched:
                return files
        except (PlaywrightError, RuntimeError, OSError) as exc:
            last_error = f"取件页查询或下载未完成（{type(exc).__name__}）"
            log(f"{last_error}：{exc}")
            if page.is_closed() or _is_login_page(page):
                try:
                    page = _with_filing_login(page, _filing_download_page, on_login)
                    if page is None:
                        raise RuntimeError("未进入申报表单下载")
                    set_download_range(page)
                except (PlaywrightError, RuntimeError) as recovery_error:
                    last_error = f"申报表单下载页恢复失败（{type(recovery_error).__name__}）"
                    log(f"{last_error}：{recovery_error}")
                    break
        # 税局某条申报记录一直「生成中/无下载入口」时，这里会空转到 15 分钟
        # （2.2.4 实测：北京年报一条记录卡了 941 秒）。连续 4 轮没有新增就收手。
        progress = (len(matched), len(files))
        if progress == stall["mark"]:
            stall["count"] += 1
            if stall["count"] >= 4:
                left = _filing_missing_note(requested, matched)
                _notify(on_step, f"连续 4 轮没有新增申报表，提前结束取件。未取到：{left}",
                        warning=True)
                break
        else:
            stall["count"] = 0
            stall["mark"] = progress
        page.wait_for_timeout(min(8000, max(0, (deadline - time.monotonic()) * 1000)))
    left = _filing_missing_note(requested, matched)
    _notify(on_step, f"申报表取件未齐，已匹配 {len(matched)} / {len(requested)} 条申报记录，"
                     f"已下载 {len(files)} 份 PDF" + (f" · 未取到：{left}" if left else "")
                     + (f" · {last_error}" if last_error else ""), warning=True)
    return files


def _filing_missing_note(requested: dict, matched: set[tuple]) -> str:
    """把没取到表单的申报记录列成「申报日期 属期」可读文本。"""
    notes = []
    for key, (_, period) in requested.items():
        if key in matched:
            continue
        day = key[0] if _ISO_DAY.fullmatch(key[0]) else str(key[0])
        notes.append(f"{day} 属期 {period}")
    if not notes:
        return ""
    head = "、".join(notes[:3])
    return head + (f" 等 {len(notes)} 条" if len(notes) > 3 else "")


def _scan_filing_downloads(page, requested, since, deadline, on_step, done, matched, files,
                           stall: dict | None = None) -> bool:
    """查询并翻页一轮，保留本次已下载的表单和申报记录。"""
    _query_table(page)
    if stall is not None and not stall.get("page_size", True):
        pass  # 上一轮已经确认这个页面改不了每页条数，不再重复试（每次白等 7 秒）
    elif select_page_size(page, 50):
        _goto_first_page(page)
    else:
        log("申报表单下载页未能调整每页条数，按当前条数逐页下载")
        if stall is not None:
            stall["page_size"] = False
    visited: set[tuple] = set()
    pending = False
    while time.monotonic() < deadline:
        rows = _table_records(page, "下载")
        signature = tuple(_filing_row_key(row) for row in rows)
        if signature in visited:
            return True
        visited.add(signature)
        ready = []
        for row in rows:
            if time.monotonic() >= deadline:
                return True
            key = _filing_row_key(row)
            if key in done:
                continue
            stamp_text = _column(row, "申请时间", "提交时间", "导出时间", "申请日期", "提交日期", "导出日期")
            stamp = _parse_stamp(stamp_text)
            earliest = since if re.search(r"\d{2}:\d{2}:\d{2}", stamp_text) else since.replace(second=0)
            if stamp is not None and stamp < earliest:
                continue
            matches = _filing_form_matches(row, requested)
            if not matches:
                continue
            revisions = {k[1] for k in matches if len(k) > 1
                         and re.fullmatch(r"\d{8}-[01]-\d{6}", k[1])}
            if len(revisions) > 1:
                _notify(on_step, "下载行匹配到多个申报版本，无法确定该 PDF 对应哪一份", warning=True)
                done.add(key)
                continue
            status = _column(row, "报表状态", "生成状态")
            if "生成失败" in status:
                continue
            if re.search(r"生成中|待生成|处理中", status) or (not row["action"] and status != "生成成功"):
                pending = True
                if stall is not None:
                    seen = stall.setdefault("seen", set())
                    if key not in seen and len(seen) < 12:
                        seen.add(key)
                        log(f"待生成：属期 {_filing_period(row) or '?'} "
                            f"{_column(row, '表单名称') or '?'} 状态={status or '空'}"
                            f"{'（无行内下载入口）' if not row['action'] else ''}")
                continue
            ready.append((row, key, matches, next(iter(revisions), "")))

        batch = {}
        if ready and time.monotonic() < deadline:
            _notify(on_step, f"正在批量下载第 {len(visited)} 页的 {len(ready)} 份申报表")
            try:
                batch = _download_filing_batch(page, [(row, revision) for row, _, _, revision in ready], deadline)
            except (PlaywrightError, RuntimeError, OSError) as exc:
                log(f"申报表批量下载失败：{exc}")
            if len(batch) < len(ready):
                _notify(on_step, "正在逐条下载本页批量未取回的申报表")
        for row, key, matches, revision in ready:
            if pdfs := batch.get(key):
                files.extend(pdfs)
                done.add(key)
                matched.update(matches)
                continue
            if time.monotonic() >= deadline:
                return True
            title = _column(row, "表单名称")
            _notify(on_step, f"正在下载{title or '申报表单'}，已下载 {len(files)} 个文件")
            fresh = next((r for r in _table_records(page, "下载")
                          if r["index"] == row["index"] and _filing_row_key(r) == key), None)
            if fresh is None:
                pending = True
                continue
            got = _download_filing_row(page, fresh, deadline)
            pdfs = _filing_pdfs(got, _filing_period(row), revision, title)
            if not pdfs:
                pending = True
                continue
            files.extend(pdfs)
            done.add(key)
            matched.update(matches)
        if not rows or not goto_next_page(page):
            return pending
    return True


def _download_filing_row(page: Page, row: dict, deadline: float) -> list[Path]:
    """下载就绪行。行内入口无响应时，验证勾选后走结果区下载。"""
    before = snapshot_download_dir()
    count = len(captured_downloads())
    confirmed = False

    def confirm_download():
        nonlocal confirmed
        if not confirmed:
            confirmed = _dialog_click(page, "下载", "确定", "确认", purpose="下载")

    def receive(seconds):
        return wait_any_download(page, count, before,
                                 timeout=min(seconds, deadline - time.monotonic()),
                                 extensions={".pdf", ".zip"}, on_tick=confirm_download)

    if row["action"] and time.monotonic() < deadline:
        try:
            _row_action(row)
            files = receive(12)
            if files:
                return files
        except PlaywrightError as exc:
            log(f"申报表行内下载失败：{type(exc).__name__}")
    if time.monotonic() >= deadline:
        return []

    frame = row["frame"]
    try:
        toolbar = _download_toolbar(frame)
        if toolbar is None:
            return []
        _select_table_rows([row])
        confirmed = False
        toolbar.click(timeout=4000)
        return receive(16)
    except (PlaywrightError, RuntimeError) as exc:
        log(f"申报表结果区下载失败：{type(exc).__name__}")
        return []


_FILING_FILE_PERIOD = re.compile(r"(\d{4}-\d{2}-\d{2})\s*[-~至到—_～]\s*(\d{4}-\d{2}-\d{2})")


def _filing_file_title(stem: str) -> str:
    official = re.search(r"《(.+?)》", stem)
    if official:
        return official[1]
    title = re.sub(r"[（(]?\d{4}-\d{2}-\d{2}.*$", "", stem)
    return re.sub(r"_\d+$", "", title.strip(" _（）()"))


def _filing_pdfs(files: list[Path], period: tuple[str, str] | None = None,
                 revision: str = "", row_title: str = "") -> list[Path]:
    pdfs = [p for p in files if p.suffix.lower() == ".pdf"]
    for path in files:
        if path.suffix.lower() == ".zip":
            out_dir = Path(mkdtemp(prefix="filing_", dir=config.DOWNLOAD_DIR))
            pdfs.extend(extract_batch_zip(path, out_dir, {".pdf"}))
    pdfs = [pdf for pdf in pdfs if sniff_extension(pdf) == ".pdf"]
    if not period:
        return pdfs
    named: list[Path] = []
    for pdf in pdfs:
        # 年度主表的简版 PDF 有时只在文件名提供税款所属期。
        dates = _FILING_FILE_PERIOD.search(pdf.stem)
        if dates and dates.groups() != period:
            log(f"跳过文件名所属期与导出记录不符的 PDF（期望 {period[0]} 至 {period[1]}）")
            continue
        stamp = "-".join(period)
        # 保留未截短的原始表名用于识别两张不同的附表。
        title = _filing_file_title(pdf.stem)
        if not title or title in ("申报表", "下载") or re.fullmatch(r"[\da-fA-F-]{32,36}", title):
            title = (row_title if len(pdfs) == 1 else "") or pdf.stem
        form_id = hashlib.sha256(re.sub(r"\s+", "", title).encode()).hexdigest()[:12]
        marker = f"申报{revision}_{form_id}_" if revision else ""
        target = pdf.with_name(f"({stamp})_{marker}{_safe_name(title, 40)}.pdf")
        if target != pdf and target.exists():
            out_dir = Path(mkdtemp(prefix="filing_", dir=config.DOWNLOAD_DIR))
            target = out_dir / target.name
        if target != pdf:
            pdf.rename(target)
        named.append(target)
    return named


def _goto_with_retry(page: Page, url: str, *, timeout: int = 45000,
                     attempts: int = 3) -> bool:
    """goto 的健壮版：一次失败可能只是被上一次的 chrome-error 抢了导航。

    实测（四川 8443）：ERR_EMPTY_RESPONSE 之后页面会停在 chrome-error，
    紧接着的 goto 立即抛 "Navigation ... interrupted by another navigation to
    chrome-error://chromewebdata/"，等 0.8 秒再试一次就正常。
    """
    last = ""
    for i in range(attempts):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return True
        except Exception as exc:
            last = type(exc).__name__
            page.wait_for_timeout(800)
    log(f"打开 {url[:60]} 连续 {attempts} 次失败：{last}")
    return False


def is_portal_home(page: Page) -> bool:
    """识别已登录门户首页的一级菜单。"""
    return ((_menu_visible(page, "我要办税") or _menu_visible(page, "我要查询"))
            and not is_enterprise_profile(page)
            and not _is_login_page(page))


def goto_portal_home(page: Page) -> Page:
    """优先复用企业首页，恢复时保留正在取数的标签。"""
    portal = _existing_tab(page, is_portal_home)
    if portal is not None:
        return portal
    if is_enterprise_profile(page):
        # 账户中心右上角是「返回」，门户首页是「返回首页/首页」
        for label in ("返回首页", "首页", "返回"):
            if not _menu_visible(page, label):
                continue
            try:
                return _menu_page(page, label, is_portal_home, seconds=6)
            except RuntimeError as exc:
                log(f"从企业基本信息返回首页未完成：{exc}")
            break
    context = page.context
    address = getattr(context, "_etax_portal_home_url", "") or config.ETAX_HOME
    tab = context.new_page()
    if _goto_with_retry(tab, address, timeout=15000, attempts=1):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if is_portal_home(tab) and _portal_matches_expected_company(tab):
                context._etax_portal_home_url = tab.url
                return tab
            tab.wait_for_timeout(350)
    tab.close()
    log("未能恢复已登录的企业门户")
    return page


def _open_portal_page(page: Page, path: str, marker: str, hints: tuple[str, ...] = (),
                      timeout: int = 45000, settle: float = 10.0, login_label: str = "") -> bool:
    """按 443 / 8443 两个候选打开门户内页，URL 命中 marker 且正文出现 hints 才算成功。

    三个坑（实测）：
    - 端口不统一：北京/上海/广东内页只在 :8443，四川只在 443（8443 空响应）。
    - 深链先落到 .../loading 再由前端路由跳转；地址虽然带着目标 path，正文还没出来，
      判太早会误以为失败而退回菜单（菜单反而进不去）。
    - 四川这类站的深链会永远卡在 /loading（未登录也不路由），早退省 10 秒。
    """
    for url in config.portal_urls(path):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except Exception as exc:
            log(f"打开 {url[:70]} 失败：{type(exc).__name__}")
            page.wait_for_timeout(800)   # 让 chrome-error 落定，别把下一次导航顶掉
            continue
        if resp is not None and resp.status >= 400:
            log(f"{url[:70]} 返回 HTTP {resp.status}，换下一个候选")
            continue
        end = time.time() + settle
        loading_since = 0.0
        login_since = 0.0
        while time.time() < end:
            current = page.url or ""
            if current.startswith("chrome-error"):
                break
            if marker in current and (not hints or _body_has(page, *hints)):
                return True
            if login_label and _is_login_page(page):
                login_since = login_since or time.monotonic()
                if time.monotonic() - login_since >= 2:
                    raise BusinessLoginRequired(page, login_label)
            else:
                login_since = 0.0
            if "/loading" in current:
                loading_since = loading_since or time.time()
                if time.time() - loading_since > 4:
                    log("深链停在 /loading（该省不支持直接跳内页），改走菜单")
                    break
            else:
                loading_since = 0.0
            page.wait_for_timeout(500)
        log(f"{url[:70]} 未落到 {marker}（{(page.url or '')[:60]}）")
    return False


def _filing_menu(page: Page, ready, download: bool) -> Page:
    if download:
        path = config.MENUS["申报表单下载"]
        for label, child in zip(path, path[1:]):
            if _menu_visible(page, child) and not is_portal_home(page):
                continue
            page = _expand_menu(page, label, lambda target: _menu_visible(target, child))
        return _menu_page(page, path[-1], ready)
    if not _menu_visible(page, "申报信息查询"):
        page = _expand_menu(page, "我要查询", lambda p: _menu_visible(p, "一户式查询")
                            or _menu_visible(p, "申报信息查询"))
    if not _menu_visible(page, "申报信息查询"):
        page = _expand_menu(page, "一户式查询", lambda p: _menu_visible(p, "申报信息查询"))
    return _menu_page(page, "申报信息查询", ready)


def _find_filing_page(page: Page, ready, *, download: bool) -> Page:
    """优先使用当前会话的企业门户或业务菜单，避免导航到公共首页。"""
    # 注意：这里不能加企业校验。申报子页（szzh/zhcx/sbxx/...）的页头只显示
    # 登录人和「返回 / 税务数字账户 / 账户查询」面包屑，**不显示企业名称**，
    # 按企业校验会把它一律判成「别家页面」，每次都重新导航一遍。
    # 跨企业的旧标签由 reset_enterprise_tabs 的排除列表兜住。
    existing = _existing_tab(page, ready)
    if existing is not None:
        return existing
    portal = _existing_tab(page, is_portal_home)
    enterprise_url = getattr(page.context, "_etax_portal_home_url", "")
    address = urlsplit(config.ETAX_HOME)
    if not enterprise_url and address.hostname == "etax.guangdong.chinatax.gov.cn":
        enterprise_url = f"https://{address.hostname}:8443/loginb/"
    if portal is None and enterprise_url:
        tab = page.context.new_page()
        if _goto_with_retry(tab, enterprise_url, timeout=12000, attempts=1):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if is_portal_home(tab):
                    portal = tab
                    break
                tab.wait_for_timeout(300)
        if portal is None:
            if _is_login_page(tab):
                # 内页可能仍能走企业会话。保留已经打开的登录页，供需要验证时接管。
                existing_login = tab
            else:
                tab.close()
                existing_login = None
        else:
            existing_login = None
    else:
        existing_login = None
    menu = ("税务数字账户", "账户查询", "申报表单下载") if download else ("申报信息查询", "我要查询")
    source = portal or _existing_tab(page, lambda p: not _is_login_page(p)
                                     and any(_menu_visible(p, label) for label in menu))
    label = "申报表单下载" if download else "申报信息查询"
    menu_error = None
    if source is not None:
        try:
            if download and _menu_visible(source, label) and not is_portal_home(source):
                return _menu_page(source, label, ready)
            return _filing_menu(source, ready, download)
        except BusinessLoginRequired:
            raise
        except RuntimeError as exc:
            menu_error = exc
            log(f"「{label}」菜单暂不可用，尝试企业业务内页")
    if existing_login is not None:
        raise BusinessLoginRequired(existing_login, label)
    tab = page.context.new_page()
    marker = "sbbdxz" if download else "sbxxcx"
    path = config.PATH_FILING_DOWNLOAD if download else config.PATH_FILING_QUERY
    if _open_portal_page(tab, path, marker, ("表单名称",) if download else ("申报日期", "查询"),
                         timeout=12000, login_label=label) and ready(tab):
        return tab
    tab.close()
    # 税务数字账户是独立会话：残留标签里的会话失效后，从它点菜单会一直失败
    # （页面提示「数字账户登录失效，请关闭页面重新进入数字账户」）。回门户
    # 首页重新走一次菜单，等于人工「关掉重进」，能重新拿到会话。
    if menu_error is not None:
        try:
            fresh_portal = goto_portal_home(page)
            if is_portal_home(fresh_portal):
                log(f"「{label}」改从门户首页重新进入（{human_error(menu_error)}）")
                return _filing_menu(fresh_portal, ready, download)
        except BusinessLoginRequired:
            raise
        except (RuntimeError, PlaywrightError) as exc:
            log(f"回门户重进「{label}」仍失败：{human_error(exc)}")
    raise RuntimeError(f"未找到可用的「{label}」企业页面") from menu_error


def is_filing_query_page(page: Page) -> bool:
    return (not _is_login_page(page) and not is_filing_download_page(page)
            and bool(_query_date_controls(page, "申报日期")) and _menu_visible(page, "查询"))


def _enter_filing_query(page: Page) -> Page:
    return _find_filing_page(page, is_filing_query_page, download=False)


def _with_filing_login(page: Page, enter, on_login):
    try:
        return enter(page)
    except BusinessLoginRequired as exc:
        if on_login is None:
            raise
        return enter(on_login(exc))


def _ded_status() -> str:
    """进项勾选明细取哪种状态：已勾选（默认）/ 未勾选。税局只提供这两项。"""
    argv = sys.argv
    if "--ded-status" in argv:
        idx = argv.index("--ded-status")
        if idx + 1 < len(argv) and argv[idx + 1] in ("已勾选", "未勾选"):
            return argv[idx + 1]
    return "已勾选"


def _safe_name(s: str, limit: int = 40) -> str:
    bad = '\\/:*?"<>|\n\r\t'
    out = "".join("_" if c in bad else c for c in s).strip()
    return out[:limit] or "未命名"


def _period_from_argv() -> str:
    """用途确认信息表的税款所属期（YYYYMM），默认取上一个月。"""
    argv = sys.argv
    if "--period" in argv:
        idx = argv.index("--period")
        if idx + 1 < len(argv) and re.fullmatch(r"\d{6}", argv[idx + 1]):
            return argv[idx + 1]
    today = date.today()
    year, month = today.year, today.month - 1
    if month == 0:
        year, month = year - 1, 12
    return f"{year}{month:02d}"


def _dialog_click(page: Page, *names: str, purpose: str) -> bool:
    """在可见弹窗里点按钮（按名称顺序尝试）。"""
    for frame in page.frames:
        for name in names:
            try:
                dialogs = frame.locator(".t-dialog:visible, .el-dialog:visible, [role=dialog]:visible, "
                                        ".ant-modal:visible").filter(
                    has_text=purpose, has_not_text=re.compile(r"申请统计|确认统计|确认抵扣|确认申报"))
                for dialog in dialogs.all():
                    button = dialog.locator("button:visible, a:visible, [role=button]:visible, "
                                            ".t-button:visible").filter(
                        has_text=re.compile(rf"^\s*{re.escape(name)}\s*$")).first
                    if button.is_visible() and button.is_enabled():
                        button.click(timeout=2000)
                        log(f"弹窗点「{name}」")
                        return True
            except PlaywrightError:
                continue
    return False


def _usage_periods(start: str, end: str) -> list[str]:
    first, month = sorted(date.fromisoformat(day).replace(day=1) for day in (start, end))
    periods = []
    while month >= first:
        periods.append(month.strftime("%Y%m"))
        if month == first:
            break
        month = (month - timedelta(days=1)).replace(day=1)
    return periods


class UsageNoData(RuntimeError):
    """新路径确认该区间没有抵扣信息（不是故障，不必回退旧路径）。"""


class UsageNotApplicable(RuntimeError):
    """税局确认当前企业无法使用用途确认查询。"""


_USAGE_NOT_APPLICABLE = "非增值税一般纳税人，无法查询用途确认信息"
_USAGE_TAXPAYER_NOTICE = re.compile(r"仅支持\s*增值税一般纳税人|非\s*增值税一般纳税人.{0,20}(?:无法|不能|不支持)", re.S)


def _usage_taxpayer_notice(page: Page):
    for frame in page.frames:
        try:
            notice = frame.locator(
                "[role=dialog]:visible,.t-dialog:visible,.t-dialog__ctx:visible,.el-dialog:visible,"
                ".ant-modal:visible,.el-message-box:visible"
            ).filter(has_text=_USAGE_TAXPAYER_NOTICE).last
            if notice.is_visible():
                return notice
        except PlaywrightError:
            continue
    return None


def _check_usage_taxpayer_notice(page: Page) -> None:
    notice = _usage_taxpayer_notice(page)
    if notice is None:
        return
    close = notice.get_by_role("button", name=re.compile(r"^\s*关\s*闭\s*$")).first
    if close.is_visible():
        try:
            close.click(timeout=1500)
        except PlaywrightError:
            pass
    raise UsageNotApplicable(_USAGE_NOT_APPLICABLE)


def _skip_small_scale_usage(page: Page) -> None:
    expected = getattr(page.context, "_etax_expected_company", None)
    if not isinstance(expected, tuple):
        return
    company, tax_id = expected
    for target in dict.fromkeys([page, *reversed(page.context.pages)]):
        try:
            if (_can_reuse(target) and _menu_visible(target, "发票业务") and _menu_visible(target, "账户查询")
                    and _menu_visible(target, "小规模纳税人")
                    and portal_company_evidence(target, company, tax_id) is True):
                raise UsageNotApplicable(_USAGE_NOT_APPLICABLE)
        except PlaywrightError:
            continue


class InvoiceNoData(RuntimeError):
    """该期间税局确认没有对应发票（开票/取得），不是查询失败。"""


def export_usage_confirm(page: Page, period: str | None = None,
                         on_step=None, *, start: str | None = None,
                         end: str | None = None) -> list[Path]:
    """按起止属期导出历史抵扣明细，单独指定属期时使用旧入口。"""
    _skip_small_scale_usage(page)
    if start or end:
        return _export_usage_via_history(page, start or end, end or start, on_step)
    return _export_usage_confirm_legacy(page, period, on_step)


_USAGE_RANGE_JS = r"""() => {
    const marker = 'data-tax-usage-period';
    document.querySelectorAll('[' + marker + ']').forEach(el => el.removeAttribute(marker));
    const visible = el => el.getClientRects().length && !el.disabled;
    const inputs = [...document.querySelectorAll('input:not([type=hidden]):not([type=checkbox])')]
        .filter(visible);
    const find = (label, alternative) => inputs.find(input => {
        if (label.test(input.placeholder || '')) return true;
        const item = input.closest('.t-form__item, [class*=form-item]');
        const text = item?.querySelector('label')?.textContent || item?.innerText || '';
        return label.test(text) || alternative.test(text);
    });
    let start = find(/所属期\s*起/, /起始\s*(税款)?所属期/);
    let end = find(/所属期\s*止/, /终止\s*(税款)?所属期/);
    if (!start || !end || start === end) {
        const months = inputs.filter(input =>
            input.type === 'month' || /所属期/.test(input.placeholder || '') ||
            /^\d{4}-?\d{2}$/.test(input.value.trim()));
        if (months.length !== 2) return false;
        months.sort((a, b) => {
            const first = a.getBoundingClientRect(), second = b.getBoundingClientRect();
            return (Math.round(first.top) - Math.round(second.top)) || (first.left - second.left);
        });
        [start, end] = months;
    }
    start.setAttribute(marker, '0');
    end.setAttribute(marker, '1');
    return true;
}"""


def _type_into_month(field, value: str) -> str:
    """直接录入属期并在失焦后读回控件值。"""
    try:
        current = field.input_value(timeout=1500)
        separated = "-" in current or field.get_attribute("type") == "month"
        field.fill(f"{value[:4]}-{value[4:]}" if separated else value, timeout=2500)
        field.press("Tab", timeout=2500)
        return re.sub(r"\D", "", field.input_value(timeout=1500))[:6]
    except PlaywrightError:
        return ""


def _fill_usage_range(frame: Frame, first: str, last: str) -> None:
    """选择起止月份，并核对两个控件最后显示的值。"""
    start = frame.locator("[data-tax-usage-period='0']")
    end = frame.locator("[data-tax-usage-period='1']")
    fields = [("起", start, first), ("止", end, last)]
    # 若新区间完全在当前区间之后，先选止月，避免出现起月大于止月。
    current_end = month_value(end)
    if current_end and first > current_end:
        fields.reverse()
    for label, field, expected in fields:
        if month_value(field) == expected:
            continue
        if field.get_attribute("readonly") is not None or _type_into_month(field, expected) != expected:
            try:
                _pick_period_via_panel(frame, field, expected)
            except (PlaywrightError, RuntimeError, AssertionError) as exc:
                reason = str(exc) if isinstance(exc, RuntimeError) else str(exc).splitlines()[0]
                log(f"税款所属期{label}选择 {expected} 失败：{reason}")
                raise RuntimeError(f"税款所属期{label}未能选择 {expected}，请查看税局月份面板") from exc
        log(f"税款所属期{label} = {expected}")

    actual = (month_value(start), month_value(end))
    if actual != (first, last):
        raise RuntimeError(f"税局月份读回 {actual[0] or '空'} 至 {actual[1] or '空'}，"
                           f"预期 {first} 至 {last}")


def _pick_period_via_panel(frame: Frame, field, period: str) -> None:
    """用税局月份面板选择年月，逐次确认面板切到了目标年。"""
    year, month = int(period[:4]), int(period[4:])
    panel = frame.locator(".t-date-picker__panel:visible, .el-picker-panel:visible, "
                          ".ant-picker-panel:visible").last
    if panel.is_visible():
        field.press("Escape", timeout=1500)
        if panel.is_visible():
            field.press("Tab", timeout=1500)
    robust_click(field, 2500, "税款所属期")
    panel.wait_for(state="visible", timeout=3000)
    header = panel.locator(".t-date-picker__header-controller-year, .el-date-picker__header-label, "
                           ".ant-picker-year-btn, .t-select, [role=combobox]").first
    year_input = header.locator("input").first
    if year_input.is_visible():
        current = int(year_input.input_value(timeout=2000))
        offset = year - current
        arrow = panel.get_by_role("button", name="上一年" if offset < 0 else "下一年", exact=True)
        if offset and abs(offset) <= 5 and arrow.is_visible():
            step = -1 if offset < 0 else 1
            for shown in range(current + step, year + step, step):
                robust_click(arrow, 2500, "切换年份")
                expect(year_input).to_have_value(str(shown), timeout=2500)
        elif offset:
            robust_click(header, 2200, "年份")
            frame.locator(".t-select__dropdown:visible, .t-popup:visible, [role=listbox]:visible") \
                .get_by_text(re.compile(rf"^\s*{year}\s*年?\s*$")).last.click(timeout=3500)
            expect(year_input).to_have_value(str(year), timeout=2500)
    elif header.is_visible():
        shown = re.search(r"\d{4}", header.inner_text(timeout=1500))
        if shown and int(shown[0]) != year:
            robust_click(header, 2200, "年份")
            frame.locator(".el-picker-panel:visible, .ant-picker-panel:visible, [role=listbox]:visible") \
                .get_by_text(re.compile(rf"^\s*{year}\s*年?\s*$")).last.click(timeout=3500)

    month_name = re.compile(rf"^\s*0?{month}\s*月?\s*$")
    cell = panel.locator(".t-date-picker__cell:visible, .el-month-table td:visible, "
                         ".ant-picker-cell:visible, [role=gridcell]:visible").filter(has_text=month_name).first
    if not cell.is_visible():
        cell = panel.get_by_text(month_name).first
    cell.wait_for(state="visible", timeout=2500)
    if cell.evaluate("el => !!el.closest('[disabled], [aria-disabled=true], .t-is-disabled, [class*=cell--disabled]')"):
        raise RuntimeError(f"税局的 {year} 年 {month} 月为不可选状态")
    robust_click(cell, 2500, f"{period} 月份")
    expect(field).to_have_value(re.compile(rf"^{year}\s*[-/.年]?\s*0?{month}\s*月?$"), timeout=2500)


def _usage_range_frame(page: Page) -> Frame | None:
    for frame in page.frames:
        try:
            if (frame.get_by_role("button", name="查询", exact=True).first.is_visible()
                    and frame.evaluate(_USAGE_RANGE_JS)):
                return frame
        except PlaywrightError:
            continue
    return None


def _open_usage_history_page(page: Page) -> Page:
    """发票查询统计 → 历史抵扣信息查询（已在该页则直接复用）。"""

    def ready(target):
        return _usage_taxpayer_notice(target) is not None or _usage_range_frame(target) is not None

    work = _existing_tab(page, ready)
    if work is None:
        home = _invoice_home(page, "发票查询统计")
        _skip_small_scale_usage(home)
        if not _menu_visible(home, "历史抵扣信息查询"):
            home = _expand_menu(home, "发票查询统计", lambda p: _menu_visible(p, "历史抵扣信息查询"))
        work = _menu_page(home, "历史抵扣信息查询", ready, seconds=25)
    _close_promo(work, check_notice=_check_usage_taxpayer_notice)
    return work


def _usage_history_export(page: Page, first: str, last: str, on_step) -> list[Path]:
    """查询起止属期，点击「导出全部」，返回下载的工作簿。"""
    _check_usage_taxpayer_notice(page)
    frame = _usage_range_frame(page)
    if frame is None:
        raise RuntimeError("未找到历史抵扣查询页的「税款所属期起／止」控件")
    _fill_usage_range(frame, first, last)
    query = frame.get_by_role("button", name="查询", exact=True).first
    if not query.is_visible():
        raise RuntimeError("未找到历史抵扣信息查询按钮")
    query.click(timeout=5000)
    _wait_download_verification(page)
    _wait_table(page)
    _check_usage_taxpayer_notice(page)

    if frame.get_by_text(
        re.compile(r"^\s*(暂无数据|暂无记录|无数据|未查询到数据|没有查询到数据)\s*$")
    ).and_(frame.locator(":visible")).count():
        raise UsageNoData(f"{first} 至 {last} 没有历史抵扣信息")

    toolbar = frame.get_by_role("button", name="导出", exact=True).and_(
        frame.locator(":visible:not(table *):not([role=dialog] *):not(.t-dialog *):not(.el-dialog *):not(.ant-modal *)"))
    if toolbar.count() != 1:
        raise RuntimeError("未定位到历史抵扣查询结果上方的「导出」按钮")
    toolbar.click(timeout=5000)

    export_all = frame.get_by_text("导出全部", exact=True).and_(frame.locator(":visible"))
    before, capture = snapshot_download_dir(), len(captured_downloads())
    try:
        export_all.click(timeout=5000)
    except PlaywrightError as exc:
        raise RuntimeError("历史抵扣信息的「导出全部」未能点击，请查看税局导出菜单") from exc

    _notify(on_step, f"已点击「导出全部」，正在等待 {first} 至 {last} 的下载")
    extensions = {".xlsx", ".xlsm", ".zip"}

    def observe_download():
        if len(captured_downloads()) > capture:
            return
        _wait_download_verification(page)
        notices = frame.locator(
            "[role=alert]:visible, [role=dialog]:visible, "
            ".t-message:visible, .t-dialog:visible, .el-dialog:visible, "
            ".el-message:visible, .ant-modal:visible, .ant-message-notice:visible")
        for notice in notices.filter(has_text=re.compile(r"导出失败|下载失败|导出异常|没有可导出的数据")).all():
            try:
                message = " ".join(notice.inner_text(timeout=750).split())
            except PlaywrightError:
                continue
            raise RuntimeError(f"税局提示：{message[:75]}")

    files = wait_any_download(page, capture, before, timeout=90, extensions=extensions,
                              on_tick=observe_download)
    if not files:
        raise RuntimeError(f"已点击「导出全部」（{first} 至 {last}），90 秒内未收到下载文件")
    workbooks = [f for f in files if f.suffix.lower() in {".xlsx", ".xlsm"}]
    for f in files:
        if f.suffix.lower() == ".zip":
            out_dir = Path(mkdtemp(prefix="usage_", dir=config.DOWNLOAD_DIR))
            workbooks.extend(extract_batch_zip(f, out_dir, {".xlsx", ".xlsm"}))
    if not workbooks:
        raise RuntimeError("历史抵扣导出压缩包中没有 Excel 工作簿")
    return workbooks


def _export_usage_via_history(page: Page, start: str, end: str, on_step=None) -> list[Path]:
    start_date, end_date = sorted(date.fromisoformat(day) for day in (start, end))
    if (end_date.year - start_date.year) * 12 + end_date.month - start_date.month > 12:
        raise RuntimeError("历史抵扣信息查询限一年内，请缩短起止日期后重试")
    first, last = start_date.strftime("%Y%m"), end_date.strftime("%Y%m")
    _notify(on_step, f"正在查询历史抵扣信息（{first} 至 {last}）")
    work = _open_usage_history_page(page)
    files = _usage_history_export(work, first, last, on_step)
    return archive(files, "用途确认信息表", tag=f"{first}-{last}")


def _close_promo(page: Page, *, check_notice=None) -> None:
    for kw in ("我知道了", "知道了", "关闭", "确定"):
        if check_notice is not None:
            check_notice(page)
        try:
            if click_text(page, kw, exact=True):
                page.wait_for_timeout(600)
                return
        except PlaywrightError:
            continue


def _export_usage_confirm_legacy(page: Page, period: str | None = None,
                                 on_step=None, *, start: str | None = None,
                                 end: str | None = None) -> list[Path]:
    """进项「用途确认信息表」（Excel，含发票/海关缴款书/代扣代缴/农产品/异常发票页签）：

    发票业务 → 发票勾选确认 → 抵扣类勾选 → 统计确认 → 查看历史确认信息 → 逐月选税款所属期 → 下载。
    """
    page = _enter_deduction(page)

    # 关掉「待处理农产品发票」浮层，避免遮挡
    for kw in ("当天不再弹出", "暂不处理"):
        if click_text(page, kw):
            log(f"关闭提示：{kw}")
            page.wait_for_timeout(1200)
            break

    # 页签：待处理农产品发票 / 抵扣勾选 / 统计确认
    tab = next((tab for frame in page.frames if (tab := frame.locator(
        ".t-tabs__item:visible, [role=tab]:visible, .el-tabs__item:visible"
    ).filter(has_text=re.compile(r"^\s*统计确认")).first).is_visible()), None)
    if tab is not None:
        tab.click(timeout=5000)
    elif not click_text(page, "统计确认", exact=True):
        raise RuntimeError("未找到「统计确认」页签")
    _wait_table(page)
    periods = _usage_periods(start, end or start) if start else [period or _period_from_argv()]
    log(f"=== 导出用途确认信息表（{'、'.join(periods)}）===")

    def history_ready(target):
        return _month_input(target) is not None and _body_has(target, "回到当期", "下载")

    if _menu_visible(page, "查看历史确认信息") or not history_ready(page):
        page = _menu_page(page, "查看历史确认信息", history_ready, seconds=20)

    out: list[Path] = []
    missing: dict[str, list[str]] = {}
    def mark_missing(reason: str, period: str) -> None:
        missing.setdefault(reason, []).append(period)

    for idx, p in enumerate(periods, 1):
        _notify(on_step, f"正在读取税款所属期 {p}（{idx}/{len(periods)}）")
        try:
            if not pick_month(page, p):
                mark_missing("月份不可选或未切换", p)
                continue
            loc = _month_input(page)
            if loc is None:
                mark_missing("历史确认页面未就绪", p)
                continue
            frame = loc.element_handle(timeout=2000).owner_frame()
            query = frame.get_by_role("button", name="查询", exact=True).first
            if query.is_visible():
                query.click(timeout=5000)
            _wait_table(page)
            loc = _month_input(page)
            if loc is None or month_value(loc) != p:
                mark_missing("刷新后属期不符", p)
                continue
            download = frame.locator(
                "button:visible, a:visible, [role=button]:visible, .t-button:visible"
            ).filter(has_text=re.compile(r"^\s*下载\s*$")).last
            if not download.count() or download.is_disabled():
                mark_missing("下载按钮不可用", p)
                continue
        except Exception as exc:
            log(f"属期 {p} 未就绪：{type(exc).__name__}")
            mark_missing("历史确认页面未就绪", p)
            continue
        before, capture = snapshot_download_dir(), len(captured_downloads())
        try:
            download.click(timeout=5000)
            page.wait_for_timeout(600)
            _dialog_click(page, "下载", "确定", "确认", purpose="下载")
            files = wait_any_download(page, capture, before, timeout=35,
                                      extensions={".xlsx", ".xlsm", ".zip"})
        except Exception as exc:
            log(f"属期 {p} 下载失败：{type(exc).__name__}")
            files = []
        workbooks = [f for f in files if f.suffix.lower() in {".xlsx", ".xlsm"}]
        for f in files:
            if f.suffix.lower() == ".zip":
                out_dir = Path(mkdtemp(prefix="usage_", dir=config.DOWNLOAD_DIR))
                workbooks.extend(extract_batch_zip(f, out_dir, {".xlsx", ".xlsm"}))
        if not workbooks:
            mark_missing("未收到用途确认 Excel", p)
            continue
        out.extend(archive(workbooks, "用途确认信息表", tag=p))

    for reason, months in missing.items():
        _notify(on_step, f"{reason}（{'、'.join(months)}）", warning=True)
    log(f"用途确认导出完成：{len(out)} 个文件 / {len(periods)} 个属期")
    return out


def _download_filing_batch(page: Page, ready: list[tuple[dict, str]], deadline: float) -> dict[tuple, list[Path]]:
    rows = [row for row, _ in ready]
    toolbar = _download_toolbar(rows[0]["frame"], allow_batch_label=True, result_heading=True)
    if toolbar is None:
        raise RuntimeError("未找到「查询结果」旁的批量下载按钮")
    before, capture = snapshot_download_dir(), len(captured_downloads())
    confirmed = False

    def confirm_download():
        nonlocal confirmed
        if not confirmed:
            confirmed = _dialog_click(page, "下载", "确定", "确认", purpose="下载")

    try:
        _select_table_rows(rows, use_header=True)
        toolbar.click(timeout=4000)
        downloads = wait_any_download(page, capture, before, timeout=min(18, deadline - time.monotonic()),
                                      extensions={".pdf", ".zip"}, on_tick=confirm_download)
    except (PlaywrightError, RuntimeError) as exc:
        log(f"申报表批量下载未完成：{exc}")
        raise RuntimeError("「查询结果」批量下载未完成") from exc

    if len(ready) == 1:
        row, revision = ready[0]
        pdfs = _filing_pdfs(downloads, _filing_period(row), revision, _column(row, "表单名称"))
        return {_filing_row_key(row): pdfs} if pdfs else {}

    def normalized(title):
        return re.sub(r"[^\w]|_", "", title).casefold()

    by_title: dict[str, list[tuple[dict, str]]] = {}
    for row, revision in ready:
        title = _column(row, "表单名称", "申报表名称", "申报表种类")
        by_title.setdefault(normalized(title), []).append((row, revision))
    files: dict[tuple, list[Path]] = {}
    for pdf in _filing_pdfs(downloads):
        title = normalized(_filing_file_title(pdf.stem))
        period = _FILING_FILE_PERIOD.search(pdf.stem)
        candidates = by_title.get(title, []) if title else []
        if period:
            candidates = [(row, revision) for row, revision in candidates if _filing_period(row) == period.groups()]
        if len(candidates) != 1:
            continue
        row, revision = candidates[0]
        pdfs = _filing_pdfs([pdf], _filing_period(row), revision, _column(row, "表单名称"))
        if pdfs:
            files.setdefault(_filing_row_key(row), []).extend(pdfs)
    return files


def export_tax_return_files(page: Page, on_step=None, d1: str | None = None,
                            d2: str | None = None, on_login=None) -> list[Path]:
    """逐条申请导出，再到下载页批量取件。"""
    log("=== 纳税申报表：申请导出后下载 ===")
    start, end = _month_range(d1, d2) if d1 and d2 else _month_range(*_ask_range())
    page, submitted, requested, files = request_tax_return_export(page, start, end, on_step, on_login)
    if requested:
        try:
            files.extend(fetch_tax_returns(
                page, requested, submitted, on_step=on_step, on_login=on_login, date_range=(start, end)))
        except (PlaywrightError, RuntimeError) as exc:
            if not files:
                raise
            _notify(on_step, f"部分申报表取件未完成：{human_error(exc)}", warning=True)
    unique = {}
    for file in files:
        period = re.match(r"^\(\d{4}-\d{2}-\d{2}-\d{4}-\d{2}-\d{2}\)", file.name)
        revision, form_id = filing_version(file.name)
        if not form_id:
            with file.open("rb") as stream:
                form_id = hashlib.file_digest(stream, "sha256").hexdigest()
        key = (period[0] if period else "", form_id)
        if key not in unique or revision >= unique[key][0]:
            unique[key] = (revision, file)
    if len(unique) < len(files):
        _notify(on_step, f"同表同属期已保留最后申报版本，合并 {len(files) - len(unique)} 份重复表单")
    return archive([file for _, file in unique.values()], "纳税申报表", tag="申报表")


# ---------------------------------------------------------------------------
# 任务 9：财务报表报送（季报 / 年报）
# 北京站 2026-12-17 实测路径：
#   我要查询 → 一户式查询 → 财务报表申报信息查询（/szc/szzh/sbss/view/#/zhcx/cwbbxxcx）
#   查询条件：财务报表小类（默认全部）/ 报表所属期起止 / 录入日期起止（都必填）
#   税局限制：两个日期区间起止跨度都不能超过一年，且止日不能晚于今天
#   结果表：序号 / 财务报表种类 / 报表所属期起 / 报表所属期止 / 录入日期
#   点「财务报表种类」打开详情页（#/zhcx/cwbbxxcxxq?...）→ 右上角「导出」直接下载 PDF
# ---------------------------------------------------------------------------
_FIN_QUERY_LABEL = "财务报表申报信息查询"


class FinancialReportNoData(RuntimeError):
    """所选期间内没有财务报表报送记录（不是故障，按完成处理）。"""


def is_fin_report_query_page(page: Page) -> bool:
    return (not _is_login_page(page)
            and _body_has(page, "财务报表小类", "报表所属期", "录入日期")
            and _menu_visible(page, "查询"))


def _fin_report_menu(page: Page, ready) -> Page:
    if not _menu_visible(page, _FIN_QUERY_LABEL):
        page = _expand_menu(page, "我要查询", lambda p: _menu_visible(p, "一户式查询")
                            or _menu_visible(p, _FIN_QUERY_LABEL))
    if not _menu_visible(page, _FIN_QUERY_LABEL):
        page = _expand_menu(page, "一户式查询", lambda p: _menu_visible(p, _FIN_QUERY_LABEL))
    return _menu_page(page, _FIN_QUERY_LABEL, ready, seconds=25)


def _find_fin_report_page(page: Page, ready) -> Page:
    """到「财务报表申报信息查询」页：优先复用现有标签/门户菜单，失败再用深链。"""
    existing = _existing_tab(page, ready)
    if existing is not None:
        return existing
    portal = _existing_tab(page, is_portal_home)
    if portal is None:
        try:
            portal = goto_portal_home(page)
        except (RuntimeError, PlaywrightError) as exc:
            log(f"查找企业门户失败：{human_error(exc)}")
            portal = None
    login_page = None
    if portal is not None:
        if _is_login_page(portal):
            login_page = portal
        else:
            try:
                return _fin_report_menu(portal, ready)
            except BusinessLoginRequired:
                raise
            except (RuntimeError, PlaywrightError) as exc:
                log(f"「{_FIN_QUERY_LABEL}」菜单暂不可用：{human_error(exc)}")
    tab = page.context.new_page()
    try:
        opened = _open_portal_page(
            tab, config.PATH_FIN_REPORT_QUERY, "cwbbxxcx",
            ("财务报表小类", "报表所属期", "录入日期"),
            timeout=15000, settle=10, login_label=_FIN_QUERY_LABEL)
    except BusinessLoginRequired:
        tab.close()
        raise
    if opened and ready(tab):
        return tab
    tab.close()
    if login_page is not None:
        raise BusinessLoginRequired(login_page, _FIN_QUERY_LABEL)
    raise RuntimeError(f"未找到可用的「{_FIN_QUERY_LABEL}」企业页面")


def _enter_fin_report_query(page: Page) -> Page:
    return _find_fin_report_page(page, is_fin_report_query_page)


def _fin_close_message(page: Page) -> str:
    """关掉税局的提示弹窗（如「起止跨度不能超过一年」），返回弹窗文案。"""
    for frame in page.frames:
        try:
            dialogs = frame.locator(".t-dialog:visible, .el-dialog:visible, "
                                    "[role=dialog]:visible, .ant-modal:visible")
            for dialog in dialogs.all():
                try:
                    text = " ".join(dialog.inner_text(timeout=1200).split())
                except PlaywrightError:
                    continue
                if not text:
                    continue
                button = dialog.locator("button:visible, [role=button]:visible").filter(
                    has_text=re.compile(r"^\s*(确定|知道了|关闭|是)\s*$")).first
                try:
                    if button.count():
                        button.click(timeout=2000)
                    else:
                        page.keyboard.press("Escape")
                except PlaywrightError:
                    pass
                page.wait_for_timeout(300)
                return text
        except PlaywrightError:
            continue
    return ""


def _fin_query_windows(d1: str, d2: str, today: str | date | None = None) -> list[dict]:
    """把查询区间拆成税局允许的窗口：所属期、录入日期各自跨度 ≤ 365 天且不晚于今天。

    - 所属期：用户所选 [d1, d2]，超一年按 365 天拆段；
    - 录入日期：财务报表可能在所属期结束后数月才报送/更正，所以每段所属期都要把
      录入日期从该段起始日查到今天（税局限一年，同样按 365 天拆段）。
    """
    if isinstance(today, date):
        today_day = today
    elif today:
        today_day = date.fromisoformat(today)
    else:
        today_day = date.today()
    first = date.fromisoformat(d1)
    last = min(date.fromisoformat(d2), today_day)
    if first > last:
        return []
    windows: list[dict] = []
    for ps, pe in _date_windows(first.isoformat(), last.isoformat()):
        for es, ee in _date_windows(ps, today_day.isoformat()):
            windows.append({"period_start": ps, "period_end": pe,
                            "entry_start": es, "entry_end": ee})
    return windows


def _fin_row_fields(row: dict) -> dict | None:
    """把财务报表查询结果的一行转成字段；不是数据行（如「暂无数据」）返回 None。"""
    cells = [str(c or "").strip() for c in (row.get("cells") or [])]
    columns = [str(c or "") for c in (row.get("columns") or [])]
    if not cells:
        return None
    serial = bool(re.fullmatch(r"\d+", cells[0])) and len(cells) >= 5
    offset = 1 if serial else 0
    if len(cells) < offset + 4:
        return None
    kind, ps, pe, filed = (cells[offset + i] for i in range(4))
    ps, pe = ps.replace("/", "-"), pe.replace("/", "-")
    if not (_ISO_DAY.fullmatch(ps) and _ISO_DAY.fullmatch(pe)) or ps > pe:
        return None
    match = _ISO_DAY.search(filed.replace("/", "-"))
    kind_col = next((i for i, name in enumerate(columns) if "种类" in name), offset)
    return {"kind": kind, "period_start": ps, "period_end": pe,
            "filed": match[0] if match else "", "kind_col": kind_col}


def _fin_read_rows(page: Page, d1: str, d2: str) -> list[tuple[dict, dict]]:
    out: list[tuple[dict, dict]] = []
    for row in _table_records(page, ("查看", "详情", "导出")):
        fields = _fin_row_fields(row)
        if not fields:
            continue
        if fields["period_start"] < d1 or fields["period_end"] > d2:
            continue
        out.append((row, fields))
    return out


def _fin_fill_dates(page: Page, label: str, d1: str, d2: str) -> bool:
    """设置财务报表查询页的日期区间（起/止各自独立的 TDesign 单日期控件）。

    北京实测：两个日期框都会校验「起止跨度不能超过一年」，且改一个框时若整体不合法，
    税局会弹提示并把这个框清空（例：当前 起 2026-12-01 / 止 2026-12-17，直接改 起
    到 2025-01-01 会弹「跨度不能超过一年」且 起 被清空）；先把「止」改到目标日，
    TDesign 会顺带清掉旧的「起」，再依次补齐「起」「止」即可稳定落地。
    """
    if d2 < d1:
        d1, d2 = d2, d1
    for _ in range(3):
        values = _read_query_dates(page, label)
        if len(values) != 2:
            return False
        if values == [d1, d2]:
            return True
        if values[1] != d2:
            fields = _query_date_controls(page, label)
            if len(fields) != 2:
                return False
            _select_calendar_day(page, fields[1], d2)
            page.wait_for_timeout(300)
            _fin_close_message(page)
            values = _read_query_dates(page, label)
            if values == [d1, d2]:
                return True
        if len(values) == 2 and values[0] != d1:
            fields = _query_date_controls(page, label)
            if len(fields) != 2:
                return False
            _select_calendar_day(page, fields[0], d1)
            page.wait_for_timeout(300)
            _fin_close_message(page)
            values = _read_query_dates(page, label)
            if values == [d1, d2]:
                return True
        if len(values) == 2 and values[0] == d1 and values[1] != d2:
            fields = _query_date_controls(page, label)
            if len(fields) != 2:
                return False
            _select_calendar_day(page, fields[1], d2)
            page.wait_for_timeout(300)
            _fin_close_message(page)
            values = _read_query_dates(page, label)
            if values == [d1, d2]:
                return True
    log(f"「{label}」未能设为 {d1} 至 {d2}，页面当前：{_read_query_dates(page, label)}")
    return False


def _fin_collect_window(page: Page, win: dict, on_step=None) -> bool:
    """设置一个查询窗口的日期并点「查询」。返回 False 表示控件未接受（已提示）。"""
    _notify(on_step, f"正在查询财务报表：所属期 {win['period_start']} 至 {win['period_end']}，"
                     f"录入日期 {win['entry_start']} 至 {win['entry_end']}")
    _fin_close_message(page)
    if not _fin_fill_dates(page, "报表所属期", win["period_start"], win["period_end"]):
        message = _fin_close_message(page)
        _notify(on_step, f"报表所属期未能设为 {win['period_start']} 至 {win['period_end']}"
                         + (f"（{message}）" if message else ""), warning=True)
        return False
    if not _fin_fill_dates(page, "录入日期", win["entry_start"], win["entry_end"]):
        message = _fin_close_message(page)
        _notify(on_step, f"录入日期未能设为 {win['entry_start']} 至 {win['entry_end']}"
                         + (f"（{message}）" if message else ""), warning=True)
        return False
    if not (click_button(page, "查询") or click_text(page, "查询", exact=True)):
        raise RuntimeError("未找到「查询」按钮")
    _wait_table(page)
    page.wait_for_timeout(2000)
    message = _fin_close_message(page)
    if message:
        _notify(on_step, f"财务报表查询提示：{message}", warning=True)
        return False
    return True


def _fin_click_row(page: Page, row: dict, fields: dict) -> None:
    frame = row.get("frame") or page
    tr = frame.locator(f"tr[data-tax-table-row='{row['index']}']").first
    cell = tr.locator("td").nth(fields["kind_col"])
    target = cell.locator("a,button,[role=button],span").first
    if target.count():
        target.click(timeout=5000)
    else:
        cell.click(timeout=5000)


def _fin_wait_detail(page: Page, before_pages: set):
    """点击报表种类后返回 (详情页, 是否同标签打开)。"""
    deadline = time.time() + 15
    while time.time() < deadline:
        for candidate in page.context.pages:
            try:
                if candidate.is_closed() or candidate in before_pages:
                    continue
                if "cwbbxxcxxq" in (candidate.url or ""):
                    return candidate, False
            except PlaywrightError:
                continue
        try:
            if "cwbbxxcxxq" in (page.url or ""):
                return page, True
        except PlaywrightError:
            pass
        page.wait_for_timeout(300)
    return None, False


def _fin_export_button(detail: Page):
    for frame in detail.frames:
        try:
            hits = frame.locator("button:visible, [role=button]:visible, .t-button:visible, a:visible").filter(
                has_text=re.compile(r"^\s*导出\s*$"))
            for index in range(hits.count()):
                button = hits.nth(index)
                if button.is_visible() and button.is_enabled():
                    return button
        except PlaywrightError:
            continue
    return None


def _fin_download_from_detail(detail: Page, fields: dict, on_step=None) -> list[Path]:
    deadline = time.time() + 25
    button = None
    while time.time() < deadline:
        message = _fin_close_message(detail)
        if message:
            log(f"财务报表详情页提示：{message}")
        button = _fin_export_button(detail)
        if button is not None:
            break
        detail.wait_for_timeout(400)
    label = f"{fields['kind']}（{fields['period_start']} 至 {fields['period_end']}）"
    if button is None:
        _notify(on_step, f"{label} 详情页未找到「导出」按钮", warning=True)
        return []
    before = len(captured_downloads())
    try:
        button.click(timeout=6000)
    except PlaywrightError as exc:
        _notify(on_step, f"{label}「导出」点击失败：{human_error(exc)}", warning=True)
        return []
    detail.wait_for_timeout(600)
    _dialog_click(detail, "确定", "确认", "是", purpose="导出")
    files: list[Path] = []
    deadline = time.time() + 90
    while time.time() < deadline:
        detail.wait_for_timeout(400)
        fresh = [p for p in captured_downloads()[before:] if p.exists() and p.stat().st_size > 0]
        if fresh:
            sizes = [p.stat().st_size for p in fresh]
            detail.wait_for_timeout(500)
            if all(p.exists() and p.stat().st_size == size for p, size in zip(fresh, sizes)):
                files = fresh
                break
    if not files:
        _notify(on_step, f"{label} 导出后未等到文件", warning=True)
        return []
    pdfs = _filing_pdfs(files, (fields["period_start"], fields["period_end"]),
                        row_title=fields["kind"])
    return [p for p in pdfs if p.exists() and sniff_extension(p) == ".pdf"]


def export_financial_reports(page: Page, on_step=None, d1: str | None = None,
                             d2: str | None = None, on_login=None) -> list[Path]:
    """财务报表报送（季报/年报）：查询 → 逐份打开报表 → 导出 PDF → 归档。"""
    log("=== 财务报表报送：查询并导出 ===")
    start, end = sorted((d1, d2)) if d1 and d2 else _ask_range()
    windows = _fin_query_windows(start, end)
    if not windows:
        raise FinancialReportNoData(f"查询期间（{start} 至 {end}）内没有财务报表报送记录")
    _notify(on_step, "正在打开财务报表申报信息查询")
    page = _with_filing_login(page, _enter_fin_report_query, on_login)
    if page is None:
        raise RuntimeError("未进入财务报表申报信息查询")

    seen_rows = False
    exported: dict[tuple[str, str, str], tuple[str, list[Path]]] = {}
    for win in windows:
        if not is_fin_report_query_page(page):
            page = _with_filing_login(page, _enter_fin_report_query, on_login) or page
        if not _fin_collect_window(page, win, on_step):
            continue
        visited_pages = 0
        while True:
            pairs = _fin_read_rows(page, start, end)
            if pairs:
                seen_rows = True
            restart = False
            for row, fields in pairs:
                key = (fields["kind"], fields["period_start"], fields["period_end"])
                already = exported.get(key)
                if already and already[0] >= fields["filed"]:
                    continue
                _notify(on_step, f"正在打开 {fields['kind']}（{fields['period_start']} 至 {fields['period_end']}）")
                before_pages = {p for p in page.context.pages if not p.is_closed()}
                try:
                    _fin_click_row(page, row, fields)
                except PlaywrightError as exc:
                    _notify(on_step, f"打开 {fields['kind']}（{fields['period_start']}）失败："
                                     f"{human_error(exc)}", warning=True)
                    continue
                detail, same_tab = _fin_wait_detail(page, before_pages)
                if detail is None:
                    _notify(on_step, f"未打开 {fields['kind']}（{fields['period_start']} 至 "
                                     f"{fields['period_end']}）的详情页", warning=True)
                    try:
                        page.wait_for_timeout(800)
                    except PlaywrightError:
                        pass
                    continue
                try:
                    detail.wait_for_timeout(600)
                    pdfs = _fin_download_from_detail(detail, fields, on_step)
                finally:
                    if same_tab:
                        try:
                            page.go_back(wait_until="domcontentloaded", timeout=8000)
                            page.wait_for_timeout(1200)
                        except PlaywrightError:
                            pass
                    else:
                        try:
                            detail.close()
                        except PlaywrightError:
                            pass
                if pdfs:
                    exported[key] = (fields["filed"], pdfs)
                    _notify(on_step, f"已导出 {fields['kind']}（{fields['period_start']} 至 {fields['period_end']}）")
                if same_tab:
                    page = _with_filing_login(page, _enter_fin_report_query, on_login) or page
                    restart = True
                    break
            if restart:
                continue
            visited_pages += 1
            if visited_pages >= 20 or not goto_next_page(page):
                break
    if not exported:
        if seen_rows:
            _notify(on_step, "查到财务报表记录，但没有成功导出 PDF", warning=True)
            return []
        raise FinancialReportNoData(f"查询期间（{start} 至 {end}）内没有财务报表报送记录")
    files = [p for _, pdfs in exported.values() for p in pdfs]
    archived = archive(files, "纳税申报表", tag="财务报表")
    _notify(on_step, f"已导出 {len(archived)} 份财务报表")
    return archived
