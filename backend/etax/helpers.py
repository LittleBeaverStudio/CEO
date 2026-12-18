"""通用交互工具：强健点击、自动/人工闸门、下载监听与归档。

AUTO_MODE=True（默认）：所有二次确认自动通过，菜单/查询/导出全自动；
只有登录仍在浏览器里由用户本人完成（见 session.py）。
用 python run.py --manual 可切回逐步人工确认。
"""
from __future__ import annotations

import filecmp
import re
import shutil
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from playwright.sync_api import Error as PlaywrightError, BrowserContext, Frame, Page

from . import config

AUTO_MODE = True

# 任务层拿不到 Job 对象，用这个钩子把"需要用户动手"的提示送到界面进度条上。
_PROGRESS_HOOK: Optional[Callable[[str], None]] = None


def set_progress_hook(fn: Optional[Callable[[str], None]]) -> None:
    global _PROGRESS_HOOK
    _PROGRESS_HOOK = fn


def report(message: str) -> None:
    if _PROGRESS_HOOK is not None:
        try:
            _PROGRESS_HOOK(message)
        except Exception:
            pass


def set_auto_mode(on: bool) -> None:
    global AUTO_MODE
    AUTO_MODE = on


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


_ERROR_HINTS = (
    ("timeout", "税局页面响应超时"),
    ("target closed", "税局窗口已被关闭"),
    ("target page, context or browser has been closed", "税局窗口已被关闭"),
    ("net::err", "网络连接失败"),
    ("execution context was destroyed", "税局页面正在跳转，请重试"),
    ("strict mode violation", "页面上匹配到多个相同元素"),
    ("element is not attached", "页面元素已刷新"),
    ("intercepts pointer events", "按钮被其他元素遮挡"),
    ("no such file", "文件不存在"),
    ("permission denied", "文件被占用或无权限"),
)


def human_error(exc: object) -> str:
    """把 Playwright/系统异常压成一句用户看得懂的中文。

    界面上不再出现 `TimeoutError: Locator.click: ...` 这类英文类名和调用栈，
    排障细节仍然完整写在任务的 log.txt 里。
    """
    text = str(exc or "").strip()
    low = text.lower()
    for key, hint in _ERROR_HINTS:
        if key in low:
            return hint
    text = re.sub(r"^[\w.]*(?:Error|Exception):\s*", "", text)
    text = text.split("Call log:")[0]
    text = text.splitlines()[0].strip() if text.strip() else ""
    text = re.sub(r"\s+", " ", text)
    return text[:120] or "未知错误"


def latest_page(page: Page, prefer: tuple[str, ...] | None = None) -> Page:
    """切换到目标标签页。

    prefer 给出 URL 关键词时优先匹配（税局会同时开「账户中心」等多个标签，
    盲取最后一个会跑错页面）。没匹配到再退回"最新的那个"。
    """
    return switch_page(page, prefer)


def activate_tab(page: Page) -> None:
    """静默占位：不激活标签、不动窗口焦点。

    早期用 CDP `Target.activateTarget`，实测在部分 Chrome 版本上会把整个浏览器
    窗口提到前台（用户 2.2.8 反馈「弹窗又多了」）。Playwright 的点击走 CDP 事件
    派发，不依赖标签是否处于激活状态，所以这里彻底不动窗口。
    """
    return


def switch_page(page: Page, prefer: Iterable[str] | None = None) -> Page:
    """切到目标标签页（只激活标签，不抢系统焦点）。"""
    try:
        pages = [p for p in page.context.pages if not p.is_closed()]
        if not pages:
            return page
        if prefer:
            cands = [p for p in pages if any(k in p.url for k in prefer)]
            if cands:
                target = cands[-1]
                if target is not page:
                    activate_tab(target)
                    log(f"切换到标签页：{target.url[:80]}")
                return target
            # 没有匹配就别乱跳，留在当前页
            return page
        newest = pages[-1]
        if newest is not page:
            activate_tab(newest)
            log(f"切换到新标签页：{newest.url[:80]}")
        return newest
    except Exception:
        pass
    return page



def dump_snapshot(page: Page, label: str = "诊断") -> Path:
    """把页面完整快照写到 logs/诊断/，供离线分析；返回报告路径。

    不采集任何登录凭据：只记录 URL、标题、可见文本、可点击元素与截图。
    密码框的值一律不写入。
    """
    config.ensure_dirs()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    lines: list[str] = [
        f"快照时间: {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"触发标签: {label}",
        f"当前页 URL: {page.url}",
        f"标签页数: {len(page.context.pages)}",
        "",
    ]
    try:
        lines.append(f"标题: {page.title()}")
    except Exception:
        pass

    for fi, frame in enumerate(page.frames):
        lines.append("=" * 70)
        lines.append(f"[Frame {fi}] name={frame.name or 'main'}  url={frame.url[:160]}")
        try:
            data = frame.evaluate(
                """() => {
                    const seen = new Set();
                    const clicks = [];
                    const sels = ['button','a','[role=button]','li','[class*=menu]','[class*=btn]'];
                    for (const s of sels) {
                      let i = 0;
                      for (const el of document.querySelectorAll(s)) {
                        if (i++ >= 150) break;
                        const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (t && t.length < 60 && !seen.has(t)) { seen.add(t); clicks.push('<' + s + '> ' + t); }
                      }
                    }
                    const inputs = [...document.querySelectorAll('input')].slice(0, 80).map(i => {
                      const m = [];
                      ['type','name','id','placeholder'].forEach(a => {
                        const v = i.getAttribute(a);
                        if (v) m.push(a + '=' + v.slice(0, 40));
                      });
                      return m.join(' ');
                    }).filter(Boolean);
                    return {
                      text: document.body ? document.body.innerText.slice(0, 2500) : '',
                      clicks: clicks,
                      inputs: inputs
                    };
                }"""
            )
            text = " ".join((data.get("text") or "").split())
            lines.append("--- 正文（前 2500 字）---")
            lines.append(text)
            lines.append("--- 可点击元素 ---")
            lines.extend("  " + c for c in data.get("clicks", []))
            lines.append("--- 输入框（不记录取值）---")
            lines.extend("  " + i for i in data.get("inputs", []))
        except Exception as exc:
            lines.append(f"[读取失败: {type(exc).__name__}: {exc}]")

    report = config.DIAG_DIR / f"{stamp}_{label}.txt"
    report.write_text("\n".join(lines), encoding="utf-8")
    # 截图：视口截图更快，失败忽略
    try:
        page.screenshot(path=str(config.DIAG_DIR / f"{stamp}_{label}.png"))
    except Exception:
        pass
    log(f"[诊断] 快照已写入：{report}")
    return report


def diagnose(page: Page, label: str = "诊断") -> Path:
    """失败时打印 + 落盘页面诊断，便于离线按实际界面调整关键词。"""
    log("=== 页面诊断 ===")
    log(f"URL: {page.url}")
    try:
        log(f"标题: {page.title()}")
    except Exception:
        pass
    try:
        text = " ".join(page.locator("body").inner_text(timeout=3000).split())
        log(f"正文前 500 字: {text[:500]}")
    except Exception:
        log("正文读取失败")
    # 发票业务会开新标签，出错页往往不是当前页；把所有标签的 URL 都记下来，
    # 下次能直接看到税局把入口跳到了哪（dppt / znhd / digital-tax-account）。
    try:
        for idx, tab in enumerate(page.context.pages):
            try:
                if tab.is_closed():
                    continue
                snippet = " ".join(tab.locator("body").inner_text(timeout=1500).split())[:160]
                log(f"标签 {idx}: {tab.url} | {snippet}")
            except Exception:
                continue
    except Exception:
        pass
    report = dump_snapshot(page, label)
    log(f"=== 诊断结束（完整快照：{report.name}）===")
    return report


def confirm(prompt: str, default_yes: bool = True) -> bool:
    """自动模式下直接放行；人工模式下询问。登录不属于这里。"""
    if AUTO_MODE:
        log(f"自动通过：{prompt}")
        return True
    try:
        ans = input(f"{prompt} [{'Y/n' if default_yes else 'y/N'}] ").strip().lower()
    except EOFError:
        ans = ""
    if not ans:
        return default_yes
    return ans in ("y", "yes", "是")


def _norm(s: str) -> str:
    return "".join(s.split())


def _candidate_locators(frame, text: str, *, exact: bool = False):
    """产出同一 frame 内多种定位方式，按"最小匹配元素"优先。"""
    n = _norm(text)
    # 1) 精确/模糊文本
    yield ("text", frame.get_by_text(text, exact=exact))
    # 2) 角色
    for role in ("menuitem", "link", "button", "tab"):
        try:
            yield (f"role:{role}", frame.get_by_role(role, name=text, exact=exact))
        except Exception:
            pass
    if exact:
        return
    # 3) XPath：归一化文本包含，且不含更深的同名子元素（取叶子节点）
    xp = (
        f"//*[not(self::script) and not(self::style) and "
        f"normalize-space(.) != '' and contains(translate(normalize-space(.), "
        f"' \t\r\n', ''), '{n}')]"
    )
    try:
        yield ("xpath", frame.locator(xp))
    except Exception:
        pass


def select_by_item_label(page: Page, label: str, option: str) -> bool:
    """按表单项文案定位 TDesign 下拉框，并选中指定选项。

    例：select_by_item_label(page, "勾选状态", "已勾选")
    返回是否切换成功（会读回 input.value 校验）。
    """
    def _read() -> str:
        try:
            return page.evaluate(
                """() => {
                    const w = document.querySelector("[data-tax-select]");
                    const inp = w ? (w.tagName === 'INPUT' ? w : w.querySelector('input')) : null;
                    return inp ? (inp.value || '').trim() : '';
                }"""
            ) or ""
        except Exception:
            return ""

    before = page.evaluate(
        """([lbl]) => {
            document.querySelectorAll('[data-tax-select]').forEach(el => el.removeAttribute('data-tax-select'));
            const items = [...document.querySelectorAll('.t-form__item, [class*=form-item]')];
            const item = items.find(it => (it.innerText || '').includes(lbl));
            if (!item) return null;
            // 直接标在 input 上：TDesign 的点击热区是 input，不是外层 wrap
            const inp = item.querySelector('.t-select input, input');
            if (!inp) return null;
            inp.setAttribute('data-tax-select', '1');
            return (inp.value || '').trim();
        }""",
        [label],
    )
    if before is None:
        log(f"未找到表单项「{label}」")
        return False
    if before == option:
        log(f"「{label}」已是「{option}」，无需切换。")
        return True

    for attempt in range(3):
        try:
            page.locator("[data-tax-select='1']").first.click(timeout=5000)
        except Exception:
            try:
                page.evaluate(
                    """() => {
                        const el = document.querySelector("[data-tax-select='1']");
                        if (el) { el.focus(); el.click(); }
                    }"""
                )
            except Exception:
                pass
        page.wait_for_timeout(800)
        for sel in (".t-select__dropdown .t-option", ".t-popup .t-option",
                    ".t-select__dropdown li", ".t-popup li"):
            try:
                loc = page.locator(sel).filter(has_text=option)
                if not loc.count():
                    continue
                loc.first.click(timeout=4000)
                page.wait_for_timeout(1000)
                if _read() == option:
                    log(f"「{label}」已切换为「{option}」。")
                    return True
            except Exception:
                continue
        page.wait_for_timeout(500)

    now = _read()
    log(f"「{label}」未能切换（当前「{now}」）。")
    return False


def click_text(page: Page, text: str, *, exact: bool = False,
               timeout: int = config.STEP_TIMEOUT, index: int = 0) -> bool:
    """跨 iframe 强健点击：文本 / 角色 / XPath / JS.click / 悬停后点。

    自动模式下失败只记日志，不弹确认；人工模式可在调用方退化。
    """
    for frame in page.frames:
        # 单次点击给短超时：15 秒×多个候选/多次兜底会把整步拖成几分钟
        fast = min(timeout, 2500)
        for method, loc in _candidate_locators(frame, text, exact=exact):
            try:
                count = loc.count()
                if count <= index:
                    continue
                # 优先选文本最短的匹配（叶子菜单项），避免点到整块容器
                target = None
                best_len = 10**9
                for i in range(index, min(count, index + 12)):
                    cand = loc.nth(i)
                    try:
                        if not cand.is_visible():
                            continue
                        t = _norm(cand.inner_text(timeout=400))
                    except Exception:
                        continue
                    if len(t) < best_len and t:
                        best_len, target = len(t), cand
                if target is None:
                    continue
                try:
                    target.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                try:
                    target.click(timeout=fast, no_wait_after=True)
                except Exception:
                    try:
                        target.hover(timeout=1200)
                        page.wait_for_timeout(250)
                        target.click(timeout=fast, no_wait_after=True)
                    except Exception:
                        # 终极兜底：JS 触发 DOM click（绕过遮挡/可见性判断）
                        try:
                            target.evaluate("el => el.click()", timeout=fast)
                        except Exception:
                            continue
                log(f"点击「{text}」[{method}] ({frame.name or 'main'})")
                page.wait_for_timeout(500)
                return True
            except Exception:
                continue
    log(f"未找到可点击元素「{text}」")
    return False


def click_first_of(page: Page, texts: Iterable[str], *, timeout: int = config.STEP_TIMEOUT) -> bool:
    """按顺序尝试多个别名文案，命中即停。"""
    for t in texts:
        if click_text(page, t, timeout=timeout):
            return True
    return False


_BTN_CSS = ("button", "[role=button]", "a[class*=btn]", "[class*=ant-btn]",
            "[class*=el-button]", "[class*=btn]", "input[type=button]")


def click_button(page: Page, text: str, *, timeout: int = config.STEP_TIMEOUT) -> bool:
    """只点「按钮类」元素，避免误点页面上的说明文字/表头。

    税局前端多为 Element/Ant，按钮文案常带图标或前后空白，这里用
    has_text 包含匹配 + 取文本最短者（最精确的那个按钮）。
    """
    for frame in page.frames:
        for sel in _BTN_CSS:
            try:
                loc = frame.locator(sel).filter(has_text=text)
                n = loc.count()
                if not n:
                    continue
                best, best_len = None, 10**9
                for i in range(min(n, 10)):
                    cand = loc.nth(i)
                    try:
                        if not cand.is_visible(timeout=300):
                            continue
                        t = _norm(cand.inner_text(timeout=400))
                    except Exception:
                        continue
                    if t and len(t) < best_len:
                        best, best_len = cand, len(t)
                if best is None:
                    continue
                try:
                    best.click(timeout=timeout)
                except Exception:
                    try:
                        best.evaluate("el => el.click()")
                    except Exception:
                        continue
                log(f"点击按钮「{text}」[{sel}] ({frame.name or 'main'})")
                page.wait_for_timeout(500)
                return True
            except Exception:
                continue
    log(f"未找到按钮「{text}」，退回文本点击")
    return click_text(page, text, timeout=timeout)


def goto_menu(page: Page, path: Iterable[str], *, retries: int = 2) -> bool:
    """按菜单路径逐级点击；失败自动重试一次，仍失败则退化/跳过。"""
    for step in path:
        ok = False
        for attempt in range(retries + 1):
            if click_first_of(page, [step]):
                ok = True
                break
            if attempt < retries:
                page.wait_for_timeout(700)
        if not ok:
            log(f"菜单「{step}」自动定位失败（已重试 {retries} 次）。")
            if AUTO_MODE:
                log("自动模式：请人工在浏览器点击该菜单；若后续步骤也失败，用菜单 9 探测实际文案。")
                return False
            if not confirm(f"已手动点击「{step}」？"):
                return False
    return True


def fill_by_label(page: Page, label: str, value: str, *, index: int = 0) -> bool:
    """按标签文案定位输入框并填值（用于日期、号码等查询条件，绝不用于密码）。"""
    for frame in page.frames:
        try:
            lab = frame.get_by_text(label, exact=False)
            if lab.count() <= index:
                continue
            parent = lab.nth(index).locator("xpath=..")
            inp = parent.locator("input").first
            inp.fill(str(value), timeout=3000)
            log(f"填写「{label}」= {value}")
            return True
        except Exception:
            continue
    # 兜底：按 placeholder / name 含关键词
    for frame in page.frames:
        for sel in (f"input[placeholder*='{label}']", f"input[name*='{label}']"):
            try:
                loc = frame.locator(sel)
                if loc.count():
                    loc.first.fill(str(value), timeout=3000)
                    log(f"填写「{label}」= {value}（placeholder/name 兜底）")
                    return True
            except Exception:
                continue
    return False


def fill_dates_js(page: Page, d1: str, d2: str) -> bool:
    """【兜底】日期框为受控组件时，纯 JS 赋值往往被组件内部状态回写覆盖。

    仅在真实输入（fill_dates_real）失败时使用。
    """
    js = """
    ([v1, v2]) => {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype, 'value').set;
      const fire = (el, v) => {
        setter.call(el, v);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        el.dispatchEvent(new Event('blur', {bubbles: true}));
      };
      let inputs = [...document.querySelectorAll('input')]
        .filter(i => /^\\d{4}-\\d{2}-\\d{2}$/.test((i.value || '').trim()));
      if (inputs.length < 2) {
        inputs = [...document.querySelectorAll('input')]
          .filter(i => /日期|date/i.test((i.placeholder || '') + ' ' + (i.name || '') + ' ' + (i.id || '')));
      }
      if (inputs.length < 2) return false;
      fire(inputs[0], v1);
      fire(inputs[1], v2);
      return true;
    }
    """
    for frame in page.frames:
        try:
            if frame.evaluate(js, [d1, d2]):
                log(f"填写日期（JS 兜底）= {d1} ~ {d2} ({frame.name or 'main'})")
                return True
        except Exception:
            continue
    return False


def _month_input(page: Page):
    for frame in page.frames:
        tagged = frame.evaluate(
            """() => {
            document.querySelectorAll('[data-tax-month]').forEach(e => e.removeAttribute('data-tax-month'));
            const all = [...document.querySelectorAll('input')].filter(i => i.getClientRects().length && !i.disabled);
            let el = all.find(i => /请选择税款所属期/.test(i.placeholder || ''));
            if (!el) el = all.find(i => /^\\d{6}$/.test((i.value || '').trim()));
            if (!el) {
                const items = [...document.querySelectorAll('.t-form__item, [class*=form-item]')];
                const item = items.find(it => (it.innerText || '').includes('税款所属期'));
                if (item) el = item.querySelector('input');
            }
            if (!all.includes(el)) return false;
            el.setAttribute('data-tax-month', '1');
            return true;
            }"""
        )
        if tagged:
            return frame.locator("[data-tax-month='1']")
    return None


def month_value(locator) -> str:
    text = locator.input_value(timeout=1800).strip()
    match = re.fullmatch(r"(\d{4})\s*[-/.年]?\s*(\d{1,2})\s*月?", text)
    return f"{match[1]}{int(match[2]):02d}" if match else ""


# 广东站右下角挂「征纳互动」气泡，是 position:fixed 且贴着右边缘；它会拦掉
# 它覆盖区域内的点击（2.2.3 实测：税款所属期面板的月份格子点不动，报
# TimeoutError）。这里只把「贴右边 + 窄 + 命中互动/客服文案」的悬浮件设为
# 不可见且不吃点击，避免误伤日期面板本身。
_OVERLAY_CLEAR_JS = """() => {
    const hint = /征纳互动|智能互动|在线客服|纳税咨询|智能咨询/;
    const named = /znhd|zhengna|consult|kefu|service-bubble/i;
    const vw = window.innerWidth;
    let n = 0;
    for (const el of document.querySelectorAll('body div, body section, body aside, body iframe')) {
        const r = el.getBoundingClientRect();
        if (r.width < 40 || r.height < 40 || r.width > 420) continue;
        if (r.right < vw - 220) continue;
        const st = getComputedStyle(el);
        if (st.pointerEvents === 'none' && st.visibility === 'hidden') continue;
        const cls = (typeof el.className === 'string' ? el.className : '') || '';
        const text = (el.innerText || '').slice(0, 20);
        if (!named.test(cls) && !hint.test(text)) continue;
        if (el.querySelector('input, textarea')) continue;
        el.style.setProperty('pointer-events', 'none', 'important');
        el.style.setProperty('visibility', 'hidden', 'important');
        n++;
    }
    return n;
}"""


def dismiss_overlays(page: Page) -> int:
    """隐藏右下角「征纳互动」一类固定悬浮件，防止它拦截点击。"""
    total = 0
    for frame in page.frames:
        try:
            total += int(frame.evaluate(_OVERLAY_CLEAR_JS) or 0)
        except (PlaywrightError, ValueError):
            continue
    if total:
        log(f"已临时隐藏 {total} 个右侧悬浮组件（避免遮挡点击）")
    return total


def _script_click(locator) -> bool:
    """用脚本触发完整鼠标事件序列，不做「元素稳定/可命中」检查。

    只 dispatch 一个 click 对 TDesign 这类监听 mousedown 的组件不够，日期面板
    就是靠 mousedown 展开的，所以按真实指针顺序补全。
    """
    try:
        locator.evaluate(
            """el => {
                el.scrollIntoView({block: 'center'});
                if (el.focus) el.focus();
                const opts = {bubbles: true, cancelable: true, view: window};
                for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                    const Ctor = type.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent;
                    el.dispatchEvent(new Ctor(type, opts));
                }
            }"""
        )
        return True
    except PlaywrightError:
        return False


def robust_click(locator, timeout: int = 2500, what: str = "") -> None:
    """常规点击失败（被遮挡 / 元素一直不稳定）时改用脚本点击。"""
    try:
        locator.click(timeout=timeout)
        return
    except PlaywrightError as exc:
        if not _script_click(locator):
            raise
        log(f"「{what or '目标'}」常规点击被拦，改用脚本点击（{type(exc).__name__}）")


def pick_month(page: Page, period: str) -> bool:
    """实际点击税款所属期面板的年、月，并核对控件值。"""
    if not re.fullmatch(r"\d{4}(0[1-9]|1[0-2])", period):
        return False
    field = _month_input(page)
    if field is None:
        log("找不到「税款所属期」控件")
        return False
    previous = month_value(field)
    if previous == period:
        return True

    frame = field.element_handle(timeout=2000).owner_frame()
    year, month = int(period[:4]), int(period[4:])
    panel = frame.locator(".t-date-picker__panel:visible, .el-picker-panel:visible, "
                          ".ant-picker-panel:visible, [class*=month-picker-panel]:visible").last
    disabled = "[disabled], [aria-disabled=true], .is-disabled, .t-is-disabled, [class*=cell--disabled]"
    dismiss_overlays(page)
    stage = "打开面板"
    for _ in range(2):
        try:
            if not panel.is_visible():
                robust_click(field, 2500, "税款所属期")
            if not panel.is_visible():
                # TDesign 的 input 常是 readonly，点框体不展开；补点右侧日历图标
                suffix = frame.locator(".t-input__suffix:visible, [class*=suffix]:visible, "
                                       "[class*=calendar]:visible").first
                if suffix.count():
                    robust_click(suffix, 2000, "日历图标")
            stage = "面板未弹出"
            panel.wait_for(state="visible", timeout=3000)
            stage = "切换年份"
            header = panel.locator(".t-date-picker__header-controller-year, .el-date-picker__header-label, "
                                   ".ant-picker-year-btn, .t-select, [role=combobox]").first
            if not header.is_visible():
                header = panel.get_by_text(re.compile(r"^\s*\d{4}\s*年?\s*$")).first
            if header.is_visible():
                year_text = header.evaluate("el => el.value || el.querySelector('input')?.value || el.innerText")
                shown = re.search(r"\d{4}", year_text or "")
                if (shown[0] if shown else previous[:4]) != str(year):
                    robust_click(header, 2200, "年份")
                    choices = frame.locator(".t-select__dropdown:visible, .t-popup:visible, "
                                            ".el-picker-panel:visible, .ant-picker-panel:visible, "
                                            ".t-date-picker__panel:visible, [role=listbox]:visible")
                    option = choices.get_by_text(re.compile(rf"^\s*{year}\s*年?\s*$")).last
                    robust_click(option, 2600, "年份选项")
            stage = "点选月份"
            month_cells = panel.locator(".t-date-picker__cell:visible, .el-month-table td:visible, "
                                        ".ant-picker-cell:visible, [role=gridcell]:visible")
            choice = month_cells.filter(has_text=re.compile(rf"^\s*0?{month}\s*月?\s*$")).first
            if not choice.is_visible():
                choice = panel.get_by_text(re.compile(rf"^\s*0?{month}\s*月?\s*$")).first
            choice.wait_for(state="visible", timeout=2000)
            if choice.evaluate("(el, selector) => !!el.closest(selector)", disabled):
                log(f"税局将所属期 {period} 标为不可选")
                break
            stage = "点选月份（被遮挡）"
            if _covered(choice):
                dismiss_overlays(page)
            robust_click(choice, 2500, f"{period} 月份格子")
            stage = "核对控件值"
            for _ in range(8):
                current = _month_input(page)
                if current is not None and month_value(current) == period:
                    log(f"税款所属期已点选为 {period}")
                    return True
                page.wait_for_timeout(200)
        except PlaywrightError as exc:
            log(f"税款所属期 {period} 点选失败@{stage}：{type(exc).__name__}")
        finally:
            try:
                if panel.is_visible():
                    field.press("Escape", timeout=1500)
            except PlaywrightError:
                pass
    return False


def _covered(locator) -> bool:
    """判断元素中心点是否被别的元素盖住（征纳互动气泡这类浮层）。"""
    try:
        return bool(locator.evaluate(
            """el => {
                const r = el.getBoundingClientRect();
                const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return !!top && top !== el && !el.contains(top) && !top.contains(el);
            }"""
        ))
    except PlaywrightError:
        return False



def _date_input_index(frame: Frame) -> int | None:
    """标记日期输入框。优先按 placeholder 里的「起/止」（TDesign 控件最稳），
    退回"value 形如 YYYY-MM-DD 的前两个 input"。"""
    try:
        n = frame.evaluate(
            """() => {
                const all = [...document.querySelectorAll('input')];
                const byPh = (kw) => all.find(i => (i.placeholder||'').includes(kw));
                const a = byPh('起'), b = byPh('止');
                if (a && b && a !== b) {
                  a.setAttribute('data-tax-date-idx','0');
                  b.setAttribute('data-tax-date-idx','1');
                  return 2;
                }
                let ins = all.filter(i => /^\\d{4}-\\d{2}-\\d{2}$/.test((i.value||'').trim()));
                if (ins.length < 2) {
                  ins = all.filter(i => /日期|date/i.test((i.placeholder||'')+' '+(i.name||'')+' '+(i.id||'')));
                }
                if (ins.length < 2) return 0;
                ins.slice(0,2).forEach((el, idx) => el.setAttribute('data-tax-date-idx', String(idx)));
                return 2;
            }"""
        )
        return int(n) if n and int(n) >= 2 else None
    except Exception:
        return None


def fill_dates_real(page: Page, d1: str, d2: str) -> bool:
    """真实交互填写日期：点开输入框 → 清空 → 键盘输入 → Enter/Tab 确认。

    这是唯一能同步受控组件内部状态的方式。日期控件的 input 可能带 readonly，
    Playwright 的 type 会被拦；这里先移除 readonly（仅内存 DOM 属性，不改页面逻辑），
    再逐字输入，最后读回 value 校验。
    """
    for frame in page.frames:
        if _date_input_index(frame) is None:
            continue
        log(f"找到日期输入区（{frame.name or 'main'}），开始真实输入…")
        ok_all = True
        for idx, val in ((0, d1), (1, d2)):
            try:
                loc = frame.locator(f"input[data-tax-date-idx='{idx}']").first
                if not loc.count():
                    ok_all = False
                    break
                # 去掉 readonly / disabled 才能接收键盘
                loc.evaluate(
                    """el => {
                        el.removeAttribute('readonly');
                        el.removeAttribute('disabled');
                        el.focus();
                    }"""
                )
                page.wait_for_timeout(150)
                # 全选后逐字输入，触发组件自身的 keydown/keyup
                page.keyboard.press("Control+A")
                page.wait_for_timeout(80)
                page.keyboard.press("Delete")
                page.wait_for_timeout(80)
                page.keyboard.type(val, delay=45)
                page.wait_for_timeout(200)
                # Enter 确认（日历面板会收起并回写组件状态）
                page.keyboard.press("Enter")
                page.wait_for_timeout(300)
                got = ""
                try:
                    got = loc.input_value(timeout=1500)
                except Exception:
                    pass
                if got.strip() != val:
                    # 有些日历回车后格式不同（如 2026/01/01），接受等价形式
                    norm = got.strip().replace("/", "-").replace(".", "-")
                    if norm != val:
                        log(f"日期[{idx}] 读回不一致：期望 {val}，实际 {got!r}，改点日历面板")
                        ok_all = False
                        break
                log(f"日期[{idx}] = {val}（读回确认）")
            except Exception as exc:
                log(f"日期[{idx}] 输入异常：{type(exc).__name__}: {exc}")
                ok_all = False
                break
        if ok_all:
            # 点空白处让面板失焦，避免遮挡后续按钮
            try:
                page.mouse.click(5, 5)
            except Exception:
                pass
            return True
    return False


def pick_dates_from_panel(page: Page, d1: str, d2: str) -> bool:
    """终极兜底：点开日历面板，用「上一年/上一月」与日期单元格逐级点选。

    仅在键盘输入与 JS 赋值都失败时调用；不同版本日历结构差异大，
    这里只处理最常见的 Element/Ant 风格：面板顶部有 ‹ › 翻页箭头。
    """
    log("尝试日历面板点选（兜底）…")
    try:
        # 打开第一个日期框的面板
        for frame in page.frames:
            if _date_input_index(frame) is None:
                continue
            loc = frame.locator("input[data-tax-date-idx='0']").first
            loc.click()
            page.wait_for_timeout(600)
            # 面板里通常有「今天」按钮，先试它能否落到当月
            panel = frame.locator("[class*='picker-panel'], [class*='date-panel'], [class*='calendar']").first
            if panel.count() == 0:
                log("未识别到日历面板结构。")
                return False
            # 逐月回退到目标年月
            import re
            target_y, target_m, _ = (int(x) for x in re.split(r"[-/]", d1))
            for _ in range(120):
                header = panel.inner_text(timeout=1200)
                m = re.search(r"(\d{4})\s*[年\-/]\s*(\d{1,2})", header)
                if not m:
                    return False
                cur_y, cur_m = int(m.group(1)), int(m.group(2))
                if (cur_y, cur_m) == (target_y, target_m):
                    break
                # 点上一月
                prev = panel.locator("[class*='prev'], [aria-label*='prev'], button").first
                prev.click()
                page.wait_for_timeout(150)
            else:
                return False
            # 点目标日
            day = str(int(d1.split("-")[2]))
            cell = panel.locator(f"td:has-text('{day}'), [class*='cell']:has-text('{day}')").first
            cell.click()
            page.wait_for_timeout(400)
            log(f"日历面板已选 {d1}（结束日期请手工确认）")
            return True
    except Exception as exc:
        log(f"日历面板点选失败：{type(exc).__name__}: {exc}")
    return False


def check_all_checkboxes(page: Page) -> bool:
    """勾选表头序号前的全选框。"""
    for frame in page.frames:
        for sel in ("th input[type=checkbox]", "thead input[type=checkbox]",
                    "[class*='table'] input[type=checkbox]", "input[type=checkbox]"):
            try:
                boxes = frame.locator(sel)
                if boxes.count() == 0:
                    continue
                first = boxes.first
                first.check(timeout=2000)
                log(f"全选勾选框 [{sel}] ({frame.name or 'main'})")
                return True
            except Exception:
                continue
    return False


def select_page_size(page: Page, target: int = 100) -> bool:
    """把「20条/页」改为「100条/页」。"""
    if not click_text(page, "20条/页", exact=False):
        log("未找到「20条/页」，可能已是 100 条或界面不同。")
        return False
    page.wait_for_timeout(300)
    if click_text(page, f"{target}条/页", exact=False):
        log(f"每页条数改为 {target}")
        return True
    log(f"未找到「{target}条/页」选项。")
    return False


def snapshot_download_dir() -> set[str]:
    d = config.DOWNLOAD_DIR
    if not d.exists():
        return set()
    return {p.name for p in d.iterdir() if p.is_file()}


# ---------------------------------------------------------------------------
# 下载事件捕获：不依赖 downloads_path（persistent context 下常被 Chrome 自身
# 下载设置覆盖），直接监听 download 事件并 save_as 到我们的目录。
# ---------------------------------------------------------------------------
_CAPTURED: list[Path] = []


def page_text(page: Page, limit_frames: int = 6) -> str:
    """取所有 frame 可见正文拼接，用于判断页面状态。"""
    parts = []
    for f in page.frames[:limit_frames]:
        try:
            parts.append(f.locator("body").inner_text(timeout=1500))
        except Exception:
            continue
    return " ".join(" ".join(parts).split())


def find_hints(text: str, keywords: Iterable[str]) -> list[str]:
    return [k for k in keywords if k in text]


def save_page_as_pdf(context: BrowserContext, page: Page, out_path: Path,
                     *, expand_scroll: bool = True) -> Optional[Path]:
    """用 CDP Page.printToPDF 把当前页存成 PDF（headed 模式也可用）。

    税局的表单页常把内容放在 height:900px;overflow:auto 的容器里，
    直接打印只会得到一页，所以先把滚动容器撑开再打。
    """
    import base64

    if expand_scroll:
        try:
            page.evaluate(
                """() => {
                    const force = (el) => {
                        el.style.setProperty('height', 'auto', 'important');
                        el.style.setProperty('max-height', 'none', 'important');
                        el.style.setProperty('overflow', 'visible', 'important');
                    };
                    // 1) 所有"内容比可视高"的滚动容器
                    document.querySelectorAll('*').forEach(el => {
                        const cs = getComputedStyle(el);
                        const scrollable = el.scrollHeight - el.clientHeight > 40;
                        const fixedH = cs.height && cs.height !== 'auto'
                                       && parseFloat(cs.height) > 0;
                        if (scrollable && fixedH
                            && (cs.overflowY === 'auto' || cs.overflowY === 'scroll'
                                || cs.overflow === 'hidden')) {
                            force(el);
                        }
                    });
                    // 2) 沿滚动容器的祖先链一路撑开（html/body 常被设成 100% + hidden）
                    let el = document.querySelector('.scroll-box')
                             || document.querySelector('.app-box');
                    while (el) {
                        force(el);
                        el = el.parentElement;
                    }
                    document.documentElement.style.setProperty('height', 'auto', 'important');
                    document.documentElement.style.setProperty('overflow', 'visible', 'important');
                    document.body.style.setProperty('height', 'auto', 'important');
                    document.body.style.setProperty('overflow', 'visible', 'important');
                    window.scrollTo(0, 0);
                }"""
            )
            page.wait_for_timeout(1200)
            sh = page.evaluate("() => document.documentElement.scrollHeight")
            log(f"[PDF] 展开后页面高度：{sh}px")
        except Exception:
            pass

    try:
        cdp = context.new_cdp_session(page)
        res = cdp.send("Page.printToPDF", {
            "printBackground": True,
            "paperWidth": 8.27,
            "paperHeight": 11.69,
            "marginTop": 0.35,
            "marginBottom": 0.35,
            "marginLeft": 0.3,
            "marginRight": 0.3,
            "preferCSSPageSize": False,
            "scale": 0.92,
        })
        data = base64.b64decode(res["data"])
        if not data.startswith(b"%PDF"):
            log(f"[PDF] 打印结果不是 PDF（{len(data)} 字节）")
            return None
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        log(f"[PDF] 已保存：{out_path.name}（{len(data)} 字节）")
        return out_path
    except Exception as exc:
        log(f"[PDF] 打印失败：{type(exc).__name__}")
        return None


def install_download_capture(context: BrowserContext) -> None:
    """给现有及未来所有页面挂 download 监听，文件落盘到 DOWNLOAD_DIR。"""
    if getattr(context, "_etax_download_capture", False):
        return

    def _on_download(download) -> None:
        try:
            detail_downloads = getattr(download.page, "_etax_detail_downloads", None)
            suggested = download.suggested_filename or "download.bin"
            safe = "".join(c for c in suggested if c not in '\\/:*?"<>|').strip() or "download.bin"
            if "." not in safe:
                safe += ".bin"
            target = config.DOWNLOAD_DIR / safe
            stem, suffix = target.stem, target.suffix
            n = 1
            while target.exists():
                target = config.DOWNLOAD_DIR / f"{stem}_{n}{suffix}"
                n += 1
            try:
                download.save_as(str(target))
            except Exception:
                # save_as 偶发失败（Chrome 已消费临时文件），退回 copy 临时路径
                src = None
                try:
                    src = download.path()
                except Exception:
                    pass
                if src and Path(src).exists():
                    shutil.copy2(src, target)
            if not target.exists() or target.stat().st_size == 0:
                return
            # 无意义扩展名（.bin/UUID）按文件头纠正
            if target.suffix.lower() in (".bin", ""):
                ext = sniff_extension(target)
                if ext:
                    newp = target.with_name(f"{target.name}{ext}")
                    try:
                        target.rename(newp)
                        target = newp
                    except Exception:
                        pass
            _CAPTURED.append(target)
            if detail_downloads is not None:
                detail_downloads.append(target)
            checkpoint = getattr(download.page, "_etax_original_checkpoint", None)
            if checkpoint:
                checkpoint(target)
            log(f"[下载] 已捕获：{target.name}（{target.stat().st_size} 字节）")
        except Exception as exc:
            log(f"[下载] 事件处理跳过：{type(exc).__name__}")

    def _attach(page) -> None:
        try:
            page.on("download", _on_download)
        except Exception:
            pass

    context.on("page", _attach)
    context._etax_download_capture = True
    for p in context.pages:
        _attach(p)


def captured_downloads() -> list[Path]:
    return list(_CAPTURED)


def scan_system_downloads(before: set[str],
                          extensions: Optional[set[str]] = None) -> list[Path]:
    """兜底：扫系统「下载」目录里本次新增的文件（浏览器没走我们的 downloads 时）。"""
    d = config.SYSTEM_DOWNLOAD_DIR
    if not d.exists():
        return []
    out = []
    for p in d.iterdir():
        if not p.is_file() or p.name in before:
            continue
        if p.name.endswith((".crdownload", ".tmp", ".part")):
            continue
        if extensions and p.suffix.lower() not in extensions:
            continue
        out.append(p)
    return out


def snapshot_system_downloads() -> set[str]:
    d = config.SYSTEM_DOWNLOAD_DIR
    if not d.exists():
        return set()
    return {p.name for p in d.iterdir() if p.is_file()}


def sniff_extension(p: Path) -> str:
    """按文件头判断类型：税局下载的文件名常是 UUID 无后缀。"""
    try:
        with p.open("rb") as stream:
            head = stream.read(8)
    except Exception:
        return ""
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"PK"):
        try:
            import zipfile
            with zipfile.ZipFile(p) as z:
                names = [n.lower() for n in z.namelist()[:200]]
            if any(n.startswith("xl/") for n in names):
                return ".xlsx"
            if any(n == "ofd.xml" or n.endswith("/ofd.xml") for n in names):
                return ".ofd"
            return ".zip"
        except Exception:
            return ".zip"
    s = head.lstrip()
    if s.startswith(b"<?xml") or s.startswith(b"<"):
        return ".xml"
    return ""


def expand_xml_zips(files: Iterable[Path]) -> list[Path]:
    """税局的「下载为XML」实际下发 zip（内含 dzfp_xxx.xml），解包取 xml。"""
    out: list[Path] = []
    for p in files:
        if p.suffix.lower() != ".zip":
            out.append(p)
            continue
        try:
            with zipfile.ZipFile(p) as z:
                for name in z.namelist():
                    if not name.lower().endswith(".xml"):
                        continue
                    data = z.read(name)
                    target = config.DOWNLOAD_DIR / Path(name).name
                    n = 1
                    while target.exists():
                        target = config.DOWNLOAD_DIR / f"{Path(name).stem}_{n}.xml"
                        n += 1
                    target.write_bytes(data)
                    log(f"[下载] 解包 -> {target.name}（{len(data)} 字节）")
                    out.append(target)
        except Exception as exc:
            log(f"[下载] 解包失败：{type(exc).__name__}")
    return out


def wait_any_download(page: Page, before_count: int, dir_before: set[str], *,
                      timeout: int = 150,
                      extensions: Optional[set[str]] = None,
                      sys_before: Optional[set[str]] = None,
                      abort: Optional[Callable[[], bool]] = None,
                      on_tick: Optional[Callable[[], None]] = None,
                      captured_files: list[Path] | None = None) -> list[Path]:
    """等待本次下载。传入专用捕获列表时，只接收归属于该操作的文件。"""
    end = time.monotonic() + timeout
    changed = time.monotonic()
    previous: dict[Path, int] = {}
    ready: list[Path] = []
    while time.monotonic() < end:
        if on_tick:
            on_tick()
        captured = [path for path in (_CAPTURED[before_count:] if captured_files is None else captured_files)
                    if path.is_file()
                    and (not extensions or path.suffix.lower() in extensions)]
        candidates = set(captured)
        active = False
        if captured_files is None:
            for path in config.DOWNLOAD_DIR.iterdir():
                if path.name in dir_before or not path.is_file():
                    continue
                if path.suffix.lower() in {".crdownload", ".tmp", ".part"}:
                    active = True
                    continue
                if not extensions or not path.suffix or path.suffix.lower() in extensions:
                    candidates.add(path)
            if not captured and sys_before is not None:
                candidates.update(scan_system_downloads(sys_before, extensions=extensions))
        sizes = {}
        for path in candidates:
            try:
                sizes[path] = path.stat().st_size
            except FileNotFoundError:
                continue
        if sizes != previous:
            changed = time.monotonic()
        if not active and sizes and time.monotonic() - changed >= 2:
            for path, size in sizes.items():
                if size <= 0:
                    continue
                if not path.suffix and (ext := sniff_extension(path)):
                    target = path.with_suffix(ext)
                    if not target.exists():
                        path.rename(target)
                        path = target
                if not extensions or path.suffix.lower() in extensions:
                    ready.append(path)
            if ready:
                return prefer_named(ready)
        if not sizes and not active and abort and abort():
            return []
        previous = sizes
        page.wait_for_timeout(min(300, max(0, (end - time.monotonic()) * 1000)))
    return ready


def wait_new_files(before: set[str], timeout: int = config.DOWNLOAD_TIMEOUT,
                   extensions: Optional[set[str]] = None,
                   on_tick: Optional[Callable[[], None]] = None) -> list[Path]:
    """轮询下载目录，等待出现新文件（排除 .crdownload 临时文件）。"""
    end = time.time() + timeout
    last_sizes: dict[str, int] = {}
    while time.time() < end:
        if on_tick:
            on_tick()
        current = {}
        for p in config.DOWNLOAD_DIR.iterdir():
            if not p.is_file() or p.name in before:
                continue
            if p.name.endswith((".crdownload", ".tmp", ".part")):
                continue
            if extensions and p.suffix.lower() not in extensions:
                continue
            current[p.name] = p.stat().st_size
        if current:
            stable = all(current[n] == last_sizes.get(n) for n in current)
            if stable and all(s > 0 for s in current.values()):
                log(f"检测到 {len(current)} 个新文件，开始归档。")
                return [config.DOWNLOAD_DIR / n for n in current]
            last_sizes = dict(current)
        time.sleep(1.5)
    return []


def prefer_named(files: list[Path]) -> list[Path]:
    """同一次下载常留两个副本：UUID 名（Chrome 直存）和税局原名（save_as 存）。

    仅在内容相同的无名副本与原名文件之间去重。
    """
    import re as _re
    uuid_re = _re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", _re.I)
    names: dict[int, list[Path]] = {}
    out: list[Path] = []
    unnamed: list[Path] = []
    for f in dict.fromkeys(files):
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if uuid_re.fullmatch(f.stem):
            unnamed.append(f)
        else:
            names.setdefault(size, []).append(f)
            out.append(f)
    for f in unnamed:
        if any(filecmp.cmp(f, named, shallow=False) for named in names.get(f.stat().st_size, ())):
            dup_dir = config.DOWNLOAD_DIR / "_重复副本"
            try:
                dup_dir.mkdir(parents=True, exist_ok=True)
                f.rename(dup_dir / f.name)
            except Exception:
                pass
        else:
            out.append(f)
    return out


def archive(files: list[Path], category: str, *, tag: str = "") -> list[Path]:
    """把下载文件移动/复制到分类目录并重命名为可读名称。"""
    import re as _re
    target_dir = config.CATEGORY_DIRS[category]
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []
    for i, f in enumerate(sorted(files), start=1):
        prefix = f"{stamp}{('_' + tag) if tag else ''}_{i:02d}"
        stem = f.stem
        # 税局下载名常是 UUID，换成可读名称
        if _re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", stem):
            stem = "导出结果"
        limit = 100 if category == "纳税申报表" else 60
        safe = "".join(c for c in stem if c not in '\\/:*?"<>|')[:limit]
        dest = target_dir / f"{prefix}_{safe}{f.suffix.lower()}"
        if f.exists():
            shutil.copy2(f, dest)
            f.unlink(missing_ok=True)
            log(f"归档 -> {dest.name}")
            results.append(dest)
    return results


def manual_step(page: Page, description: str, *, checker: Optional[Callable[[], bool]] = None) -> None:
    """人工闸门；自动模式下只记录，不阻塞。"""
    log(description)
    if not AUTO_MODE:
        confirm("完成后按回车继续（输入 n 中止本任务）")
