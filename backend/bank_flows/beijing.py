# -*- coding: utf-8 -*-
"""北京银行企业网银（9.0）自动取数流程（v1.8.2）。

替代“示范录制→重放”在这家银行上的脆弱链路：北京银行 9.0 的菜单/弹窗/日期控件是
Element Plus 单页应用，按钮文案、日期绑定和弹窗流程（生成回单要先选择方式，再刷新
轮询，等“回单已生成”后才出现下载）都不是简单一串点击能覆盖的。这里直接按页面结构
实现确定性流程：

  登录（人工完成图形验证码）→ 账户管理/明细查询 → 设日期范围 → 确定
  → 下载Excel → 弹窗“下载”（明细 Excel，含账号/日期/金额/余额，可直接入账）
  → 账户管理/电子回单 → 设日期范围 → 确定 → 全选 → 生成回单 → 确认（默认方式一）
  → 弹窗“回单生成中”点刷新直到“回单已生成” → 弹窗“下载”（电子回单压缩包）

注意：明细查询页的「下载对账单」导出的是盖章 PDF，而且银行不允许日期包含当日
（提示“下载对账单不支持当日、当日加历史”），不能用于资金助手自动入账；
「下载Excel」才是结构化流水，且支持包含当日的日期范围。

文件下载由 BankSession 提供的 capture 回调接管：收到下载后落盘并登记为待导入文件，
仍由主进程统一自动入账，不经过界面确认。
"""
from __future__ import annotations

import re
import time
from datetime import date
from urllib.parse import urlsplit

BANK_NAME = "北京银行"
URL_KEYWORD = "cbank.bankofbeijing.com.cn"
DETAIL_PATH = "/am/am2/tam2a01"
RECEIPT_PATH = "/am/am3/nam3001"


class BeijingError(RuntimeError):
    pass


def is_beijing_url(url: str) -> bool:
    return URL_KEYWORD in (url or "").lower()


def _path(page) -> str:
    try:
        return urlsplit(page.url or "").path.lower().rstrip("/")
    except Exception:
        return ""


def is_logged_in(page) -> bool:
    """登录后的网银首页/业务页才有左侧菜单；登录页（/login）不算。"""
    try:
        if URL_KEYWORD not in (page.url or "").lower():
            return False
        if "/login" in _path(page):
            return False
        if page.locator("input[type=password]:visible").count():
            return False
        if page.locator("aside").count() == 0:
            return False
        return page.get_by_text("账户管理", exact=True).count() > 0
    except Exception:
        return False


def _wait_for(page, fn, timeout: float = 12.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception:
            pass
        page.wait_for_timeout(200)
    return None


def _visible_buttons(root, name: str):
    try:
        return root.get_by_role("button", name=name, exact=True).filter(visible=True)
    except Exception:
        return root.get_by_role("button", name=name, exact=True)


def _button(root, name: str):
    loc = _visible_buttons(root, name)
    try:
        if loc.count():
            return loc.first
    except Exception:
        pass
    try:
        texts = root.get_by_text(name, exact=True).filter(visible=True)
        if texts.count():
            return texts.first
    except Exception:
        pass
    return None


def _aside(page):
    aside = page.locator("aside").first
    if not _wait_for(page, lambda: aside.count() > 0, 20):
        if "/login" in _path(page) or page.locator("input[type=password]:visible").count():
            raise BeijingError("北京银行登录状态已失效，请重新登录后再试")
        raise BeijingError("北京银行登录后的页面没有加载出左侧菜单，请确认已登录")
    return aside


def _safe_url(page) -> str:
    try:
        return page.url or ""
    except Exception:
        return ""


def _page_diag(page) -> str:
    parts = [f"当前页面 {_safe_url(page)}"]
    try:
        for box in page.locator(".el-message-box__wrapper").filter(visible=True).all()[:2]:
            text = " ".join((box.inner_text() or "").split())
            if text:
                parts.append(f"提示框「{text[:80]}」")
    except Exception:
        pass
    try:
        for dialog in page.locator(".el-dialog").filter(visible=True).all()[:2]:
            text = " ".join((dialog.inner_text() or "").split())
            if text:
                parts.append(f"弹窗「{text[:80]}」")
    except Exception:
        pass
    return "；".join(parts)


def _dismiss_overlays(page, log=print) -> None:
    """关闭登录后常见的通知/公告弹窗，避免遮罩挡住左侧菜单悬停（不点业务确认里的取消）。"""
    for _ in range(4):
        closed = False
        for box in page.locator(".el-message-box__wrapper").filter(visible=True).all():
            try:
                text = " ".join((box.inner_text() or "").split())
            except Exception:
                continue
            for label in ("确定", "我知道了", "关闭"):
                btn = _button(box, label)
                if btn is not None:
                    try:
                        if text:
                            log(f"  关闭提示框：{text[:60]}")
                        btn.click(timeout=3000)
                        page.wait_for_timeout(350)
                        closed = True
                    except Exception:
                        pass
                    break
            if closed:
                break
        if closed:
            continue
        for dialog in page.locator(".el-dialog").filter(visible=True).all():
            try:
                text = " ".join((dialog.inner_text() or "").split())
            except Exception:
                continue
            close = dialog.locator(".el-dialog__headerbtn").filter(visible=True)
            if close.count():
                try:
                    if text:
                        log(f"  关闭弹窗：{text[:60]}")
                    close.first.click(timeout=3000)
                    page.wait_for_timeout(350)
                    closed = True
                    break
                except Exception:
                    pass
            for label in ("我知道了", "知道了", "关闭"):
                btn = _button(dialog, label)
                if btn is not None:
                    try:
                        if text:
                            log(f"  关闭弹窗：{text[:60]}")
                        btn.click(timeout=3000)
                        page.wait_for_timeout(350)
                        closed = True
                        break
                    except Exception:
                        pass
            if closed:
                break
        if not closed:
            break


def _open_menu_item(page, name: str, log=print) -> bool:
    """展开「账户管理」悬停菜单并点击子菜单（明细查询 / 电子回单）。"""
    aside = _aside(page)
    _wait_for(page, lambda: aside.get_by_text("账户管理", exact=True).filter(visible=True).count() > 0, 15)
    last_note = ""
    for attempt in range(4):
        _dismiss_overlays(page, log)
        acct = aside.get_by_text("账户管理", exact=True).filter(visible=True)
        if acct.count() == 0:
            acct = page.get_by_text("账户管理", exact=True).filter(visible=True)
        if acct.count() == 0:
            last_note = "没有找到「账户管理」菜单"
            page.wait_for_timeout(700)
            continue
        try:
            acct.first.hover(timeout=4000)
            page.wait_for_timeout(500)
        except Exception as exc:
            last_note = f"悬停「账户管理」失败（{type(exc).__name__}）"
        item = aside.get_by_text(name, exact=True).filter(visible=True)
        if item.count() == 0:
            item = page.get_by_text(name, exact=True).filter(visible=True)
        if item.count():
            try:
                item.first.click(timeout=5000)
                page.wait_for_timeout(900)
                target_path = DETAIL_PATH if name == "明细查询" else RECEIPT_PATH
                marker = "下载Excel" if name == "明细查询" else "生成回单"
                ok = _wait_for(page, lambda: (
                    _button(page, marker)
                    or (target_path in _path(page) and "/login" not in _path(page)
                        and page.locator("input[type=password]:visible").count() == 0)), 10)
                if ok:
                    return True
                last_note = "点击后没有进入目标页面"
            except Exception as exc:
                last_note = f"点击「{name}」失败（{type(exc).__name__}）"
        else:
            last_note = f"悬停后没有出现「{name}」"
        try:
            acct.first.click(timeout=1500)
            page.wait_for_timeout(400)
        except Exception:
            pass
        log(f"  菜单导航第 {attempt + 1}/4 次未成功：{last_note}；{_page_diag(page)}")
    raise BeijingError(f"网银菜单中没找到「{name}」（{last_note}；{_page_diag(page)}）")


def _direct_open(page, path: str, marker: str, log=print) -> None:
    url = f"https://cbank.bankofbeijing.com.cn{path}"
    log(f"  改用直达地址打开：{url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        raise BeijingError(f"北京银行页面打开失败：{str(exc)[:100]}") from exc
    page.wait_for_timeout(900)
    if "/login" in _path(page) or page.locator("input[type=password]:visible").count():
        raise BeijingError("北京银行登录状态已失效，请重新登录后再试")
    if not _wait_for(page, lambda: _button(page, marker), 20):
        raise BeijingError(f"北京银行页面没有加载出查询表单（{_page_diag(page)}）")


def _open_page(page, name: str, path: str, marker: str, log=print) -> None:
    reached = False
    try:
        reached = _open_menu_item(page, name, log)
    except Exception as exc:
        log(f"  菜单导航失败：{exc}")
    if reached and _wait_for(page, lambda: _button(page, marker), 20):
        return
    _direct_open(page, path, marker, log)


def _parse_month(text: str) -> tuple[int, int] | None:
    match = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", text or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def _click_day(panel, side: str, target: date) -> bool:
    content = panel.locator(f".el-date-range-picker__content.is-{side} .el-date-table")
    cells = content.locator("td.available:not(.prev-month):not(.next-month)")
    for index in range(cells.count()):
        cell = cells.nth(index)
        try:
            if (cell.inner_text() or "").strip() == str(target.day):
                cell.click()
                return True
        except Exception:
            continue
    return False


def _set_date_range(page, start: date, end: date) -> None:
    """设置 Element Plus 日期范围：开始日期 / 结束日期两个只读输入框。"""
    inputs = page.locator("input.el-range-input:visible")
    if inputs.count() < 2:
        raise BeijingError("北京银行页面找不到查询日期范围控件")
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
    except Exception:
        pass
    inputs.first.click(force=True)
    panel = page.locator(".el-picker-panel.el-date-range-picker").last
    if not _wait_for(page, lambda: panel.locator(".el-date-range-picker__header > div").count() >= 2, 5):
        raise BeijingError("北京银行日期选择弹层没有打开")

    # 1) 左日历翻到开始日期所在月份
    start_ym = (start.year, start.month)
    for _ in range(240):
        headers = panel.locator(".el-date-range-picker__header > div").all_inner_texts()
        left = _parse_month(headers[0]) if headers else None
        if left == start_ym:
            break
        if left and left > start_ym:
            panel.locator(".el-date-range-picker__header").first.locator(
                "button.el-icon-arrow-left").click()
        else:
            panel.locator(".el-date-range-picker__header").last.locator(
                "button.el-icon-arrow-right").click()
        page.wait_for_timeout(180)
    if not _click_day(panel, "left", start):
        raise BeijingError(f"北京银行日期控件里点不到开始日期 {start:%Y-%m-%d}（支持范围可能受限）")
    page.wait_for_timeout(300)

    # 2) 翻到结束日期所在月份（在左/右哪个月就点对应表格）
    end_ym = (end.year, end.month)
    for _ in range(240):
        headers = panel.locator(".el-date-range-picker__header > div").all_inner_texts()
        months = [_parse_month(h) for h in headers]
        months = [m for m in months if m]
        if end_ym in months:
            break
        if months and max(months) < end_ym:
            panel.locator(".el-date-range-picker__header").last.locator(
                "button.el-icon-arrow-right").click()
            page.wait_for_timeout(180)
        elif months and min(months) > end_ym:
            panel.locator(".el-date-range-picker__header").first.locator(
                "button.el-icon-arrow-left").click()
            page.wait_for_timeout(180)
        else:
            break
    headers = panel.locator(".el-date-range-picker__header > div").all_inner_texts()
    months = [_parse_month(h) for h in headers]
    side = "left" if months and months[0] == end_ym else "right"
    if not _click_day(panel, side, end):
        raise BeijingError(f"北京银行日期控件里点不到结束日期 {end:%Y-%m-%d}")
    page.wait_for_timeout(400)
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    start_txt = inputs.nth(0).input_value()
    end_txt = inputs.nth(1).input_value()
    if start_txt != start.isoformat() or end_txt != end.isoformat():
        raise BeijingError(f"日期设置没有生效（当前 {start_txt} 至 {end_txt}，期望 {start:%Y-%m-%d} 至 {end:%Y-%m-%d}）")


def _wait_loading_gone(page, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if page.locator(".el-loading-mask").filter(visible=True).count() == 0:
                page.wait_for_timeout(350)
                return
        except Exception:
            pass
        page.wait_for_timeout(200)
    page.wait_for_timeout(300)


def _row_count(page) -> int:
    try:
        return page.locator(".el-table__body tbody tr.el-table__row").count()
    except Exception:
        return page.locator(".el-table__body tbody tr").count()


def _no_data(page) -> bool:
    try:
        return page.get_by_text(re.compile(r"无交易流水记录|暂无数据|无回单|暂无回单")).count() > 0
    except Exception:
        return False


def _query(page) -> int:
    ok = _button(page, "确定")
    if ok is None:
        raise BeijingError("北京银行查询页找不到「确定」按钮")
    ok.click(timeout=8000)
    page.wait_for_timeout(500)
    _wait_loading_gone(page)
    page.wait_for_timeout(500)
    if _no_data(page):
        return 0
    return _row_count(page)


def _wait_dialog(page, text: str, timeout: float = 10.0):
    return _wait_for(page, lambda: next(
        (d for d in page.locator(".el-dialog").filter(visible=True).all()
         if text in (d.inner_text() or "")), None), timeout)


def _visible_message_box_text(page) -> str:
    for box in page.locator(".el-message-box__wrapper").filter(visible=True).all():
        try:
            text = (box.inner_text() or "").strip()
        except Exception:
            continue
        if text:
            return " ".join(text.split())
    return ""


def _dismiss_message_box(page) -> None:
    for box in page.locator(".el-message-box__wrapper").filter(visible=True).all():
        try:
            ok = _button(box, "确定")
            if ok is not None:
                ok.click(timeout=3000)
                page.wait_for_timeout(300)
        except Exception:
            pass


def _wait_confirm_dialog(page, text: str, timeout: float = 8.0):
    """等待确认弹窗；若弹出的是提示消息框（比如“不支持当日”），直接转成可读错误。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        notice = _visible_message_box_text(page)
        if notice:
            raise BeijingError(notice[:180])
        dialog = _wait_dialog(page, text, 0.25)
        if dialog is not None:
            return dialog
        page.wait_for_timeout(200)
    return None


def _receive_statement(page, capture, log=print) -> list[dict]:
    # 注意：「下载对账单」导出的是 PDF 盖章版，且银行不允许日期含当日；资金助手入账需要
    # 「下载Excel」导出的明细表（含账号/日期/金额/余额），会自动按流水解析入账。
    btn = _button(page, "下载Excel")
    if btn is None:
        raise BeijingError("北京银行明细查询页找不到「下载Excel」按钮")
    btn.click(timeout=8000)
    dlg = _wait_confirm_dialog(page, "请确定是否下载Excel", 8)
    if dlg is None:
        raise BeijingError("点击「下载Excel」后没有出现确认下载弹窗")
    confirm = _button(dlg, "下载")
    if confirm is None:
        raise BeijingError("「下载Excel」确认弹窗里找不到「下载」按钮")
    items = capture(lambda: confirm.click(timeout=8000))
    log(f"  流水 Excel 下载完成：{len(items)} 个文件")
    return items


def _receive_receipts(page, capture, log=print) -> list[dict]:
    header = page.locator(".el-table__header label.el-checkbox").filter(visible=True)
    if header.count() == 0:
        header = page.locator(".el-table__header .el-checkbox").filter(visible=True)
    if header.count() == 0:
        raise BeijingError("北京银行电子回单列表找不到全选控件")
    header.first.click(timeout=5000)
    page.wait_for_timeout(350)

    gen = _button(page, "生成回单")
    if gen is None:
        raise BeijingError("北京银行电子回单页找不到「生成回单」按钮")
    gen.click(timeout=8000)
    mode_dlg = _wait_dialog(page, "请选择生成方式", 10)
    if mode_dlg is None:
        raise BeijingError("点击「生成回单」后没有出现生成方式选择框")
    confirm = _button(mode_dlg, "确认")
    if confirm is None:
        raise BeijingError("回单生成方式弹窗里找不到「确认」按钮")
    confirm.click(timeout=8000)

    deadline = time.time() + 45
    gen_dlg = None
    ready = False
    while time.time() < deadline:
        dialogs = page.locator(".el-dialog").filter(visible=True).all()
        current = None
        for dialog in dialogs:
            try:
                text = dialog.inner_text() or ""
            except Exception:
                continue
            if "回单已生成" in text:
                current = dialog
                ready = True
                break
            if "回单生成中" in text:
                current = dialog
        if ready:
            gen_dlg = current
            break
        if current is not None:
            refresh = _button(current, "刷新")
            if refresh is not None:
                refresh.click(timeout=5000)
        page.wait_for_timeout(1000)
    if not ready or gen_dlg is None:
        raise BeijingError("北京银行回单生成超时（等待「回单已生成」超过 45 秒）")
    download = _button(gen_dlg, "下载")
    if download is None:
        raise BeijingError("「回单已生成」弹窗里找不到「下载」按钮")
    items = capture(lambda: download.click(timeout=8000))
    log(f"  电子回单压缩包下载完成：{len(items)} 个文件")
    return items


def export_range(page, start: date, end: date, capture, log=print) -> list[dict]:
    """北京银行自动导出：流水 Excel + 电子回单。capture(trigger) 负责接住下载并登记文件。"""
    _aside(page)
    _dismiss_overlays(page, log)
    log(f"[{BANK_NAME}] 开始自动取数 {start:%Y-%m-%d} 至 {end:%Y-%m-%d}（当前页面 {_safe_url(page)}）")
    if DETAIL_PATH not in _path(page) or _button(page, "下载Excel") is None:
        if not (DETAIL_PATH in _path(page) and _wait_for(page, lambda: _button(page, "下载Excel"), 15)):
            _open_page(page, "明细查询", DETAIL_PATH, "下载Excel", log)
    if not _wait_for(page, lambda: _button(page, "下载Excel"), 20):
        raise BeijingError(f"北京银行明细查询页没有加载出查询表单（{_page_diag(page)}）")

    _set_date_range(page, start, end)
    log("  明细查询：已设置日期并点击确定")
    rows = _query(page)
    log(f"  明细查询：{rows} 条记录")
    if rows == 0:
        log("  所选日期内没有交易流水，跳过下载流水和电子回单")
        return []

    files = _receive_statement(page, capture, log)

    log("  正在切换到电子回单…")
    _open_page(page, "电子回单", RECEIPT_PATH, "生成回单", log)
    if not _wait_for(page, lambda: _button(page, "生成回单"), 20):
        raise BeijingError(f"北京银行电子回单页没有加载完成（{_page_diag(page)}）")
    _set_date_range(page, start, end)
    rows = _query(page)
    log(f"  电子回单：{rows} 条记录")
    if rows == 0:
        log("  所选日期内没有电子回单，只下载流水")
        return files
    files.extend(_receive_receipts(page, capture, log))
    return files