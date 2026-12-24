"""中国银行 iGTB 查询和文件获取。通过用户当前登录的官方页面操作。"""
from __future__ import annotations

import calendar
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from playwright.sync_api import TimeoutError as BrowserTimeout

CHINA_TIME = timezone(timedelta(hours=8))
DATE_TEXT = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}")
GENERATED = re.compile(r"生成时间\s*[:：]\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s+(\d{2}:\d{2}:\d{2})")
FILE_TYPES = {"statement": "账户交易清单", "receipt": "逐笔回单"}
MODAL = ('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"], '
         '.bfe-dialog, .el-dialog, .bfe-message-box, .el-message-box')
MODAL_CLOSE = ('[data-dismiss="modal"], [data-bs-dismiss="modal"], '
               '[aria-label="关闭"], [title="关闭"], [aria-label="Close" i], [title="Close" i], '
               '.bfe-dialog__headerbtn, .el-dialog__headerbtn, '
               '.bfe-message-box__headerbtn, .el-message-box__headerbtn, '
               '.bfe-dialog__close, .el-dialog__close, .bfe-message-box__close, .el-message-box__close')
DISMISS_LABEL = re.compile(r"^\s*(?:关闭(?:弹窗|窗口|提示|对话框)?|取消|[×✕✖]|close|dismiss)\s*$", re.I)
ACK_LABEL = re.compile(r"^\s*(?:确定|我知道了|知道了|我已了解|好的|OK)\s*$", re.I)
RANGE_INPUTS = 'input.el-range-input:visible, input.bfe-range-input:visible, input[type=date]:visible'
DATE_PANEL = '.el-date-range-picker:visible, .bfe-date-range-picker:visible, [role=dialog]:visible'
ROWS = 'table, [role=table], .bfe-table, .el-table'


def validate_period(start: date, end: date, today: date) -> None:
    if start > end or end > today:
        raise ValueError("中国银行查询日期不能晚于今天，一次最多查询 6 个月")
    year, month = divmod(start.year * 12 + start.month - 1 + 6, 12)
    limit = date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))
    if end > limit:
        raise ValueError("中国银行查询日期不能晚于今天，一次最多查询 6 个月")


def as_date(text: str) -> date:
    return date(*map(int, re.split(r"[-/]", text)))


def exact(label: str):
    pattern = r"\s*".join(map(re.escape, label.split())).replace("/", r"\/")
    return re.compile(r"^\s*" + pattern + r"\s*$", re.I)


def visible(locator):
    return locator.filter(visible=True)


def unique(locator):
    matches = visible(locator)
    return matches.first if matches.count() == 1 else None


def click_label(scope, label: str, *, role: str = "button") -> bool:
    target = unique(scope.get_by_role(role, name=exact(label))) or unique(scope.get_by_text(exact(label)))
    if target is None or not target.is_enabled():
        return False
    target.click(timeout=1800, no_wait_after=True)
    return True


def set_choice(scope, role: str, label: str, checked: bool) -> bool:
    item = unique(scope.get_by_role(role, name=exact(label)))
    label_item = unique(scope.locator("label").filter(has_text=exact(label)))
    if item is None and label_item is not None:
        item = label_item.locator(f'input[type="{role}"], [role="{role}"]').first
        if not item.count():
            return False
    if item is None:
        return False
    if item.is_checked() != checked:
        (label_item if label_item is not None else item).click(timeout=1800)
    return item.is_checked() == checked


def range_inputs(scope):
    inputs = visible(scope.get_by_role("textbox", name=re.compile("开始日期|结束日期|起始日期|截止日期")))
    if inputs.count() != 2:
        inputs = scope.locator(RANGE_INPUTS)
    if inputs.count() == 2:
        return inputs
    # Some versions render both date editors as unlabelled text fields.
    matching = [
        item for item in visible(scope.locator("input")).all()
        if DATE_TEXT.fullmatch(item.input_value(timeout=1200))
    ]
    return matching if len(matching) == 2 else ()


def date_contents(inputs) -> tuple:
    return tuple(as_date(value) if DATE_TEXT.fullmatch(value) else None
                 for item in inputs for value in [item.input_value(timeout=1200)])


def calendar_pane(panel, target: date):
    return unique(panel.locator(".el-date-range-picker__content, .bfe-date-range-picker__content, [data-calendar-month]")
                  .filter(has_text=re.compile(rf"{target.year}\s*年\s*0?{target.month}\s*月")))


def account_text(account: str, *, masked: bool = False):
    separator = r"[\s\u200b-]*"
    shown = separator.join(map(re.escape, account))
    alternatives = [shown]
    if masked:
        tail = separator.join(map(re.escape, account[-4:]))
        head = separator.join(map(re.escape, account[:4]))
        alternatives.append(rf"(?:{head}{separator})?(?:[*＊•·xX]{separator}){{2,}}{tail}")
    return re.compile(r"(?<!\d)(?:" + "|".join(alternatives) + r")(?!\d)")


def account_link(scope, account: str):
    pattern = account_text(account)
    links = visible(scope.get_by_role("link", name=pattern))
    match = unique(links) or unique(scope.get_by_role("button", name=pattern))
    if match is not None:
        return match
    if links.count() > 1:
        return None
    match = unique(scope.get_by_text(pattern))
    if match is not None:
        return match
    masked = account_text(account, masked=True)
    return unique(scope.get_by_role("link", name=masked)) or unique(scope.get_by_role("button", name=masked))


def has_transaction_scope(scope, account: str) -> bool:
    return bool(visible(scope.get_by_text(account_text(account, masked=True))).count() and
                visible(scope.get_by_text(exact("交易类型"))).count())


def _el_pause(scope, milliseconds: int) -> None:
    try:
        scope.page.wait_for_timeout(milliseconds)
    except Exception:
        time.sleep(milliseconds / 1000.0)


def _wait_panel_visible(scope, panels, timeout: float = 2.5):
    """等日期弹层真正可见（v1.8.7）。

    Element UI 弹层打开时有 el-zoom-in-top 缩放动画（scaleY 0→1），刚点完输入框时
    高度还是 0，立刻用 :visible 查会查不到，旧逻辑因此把「面板正在打开」误判成失败。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            panel = unique(panels)
            if panel is not None:
                return panel
        except Exception:
            pass
        _el_pause(scope, 120)
    return None


def _choose_element_plus_date(scope, panel, target: date) -> bool:
    """Element UI 双月范围选择器：按标题月份翻页并点对应日期（北京银行等使用）。

    北京银行（Element UI 2.15）的日期控件带 unlink-panels：左右两个日历各自独立翻页。
    先选「开始日期」时往往已经把左日历翻到了更早的月份，而右日历还停留在原处，
    两个标题之间会缺一个月（例如「2026 年 11 月 / 2027 年 1 月」）。
    旧实现只会翻「左侧」日历，遇到这种情况直接返回失败，导致「结束日期」永远设不上。
    这里按目标相对左右月份的位置分别翻左/右日历，含两个月份之间的空档。
    """
    try:
        headers = panel.locator(".el-date-range-picker__header")
        month_nodes = panel.locator(".el-date-range-picker__header > div")
        if headers.count() < 2:
            return False
        target_ym = (target.year, target.month)

        def months_now() -> list[tuple[int, int]]:
            parsed = []
            for text in month_nodes.all_inner_texts():
                match = re.search(r"(\d{4})\s*年\s*0?(\d{1,2})\s*月", text)
                if match:
                    parsed.append((int(match.group(1)), int(match.group(2))))
            return parsed

        def arrow(header_index: int, direction: str):
            header = headers.nth(header_index)
            selectors = {"left": "button.el-icon-arrow-left, button.arrow-left",
                         "right": "button.el-icon-arrow-right, button.arrow-right"}
            loc = header.locator(selectors[direction]).filter(visible=True)
            if not loc.count():
                return None
            item = loc.first
            try:
                if item.is_disabled():
                    return None
            except Exception:
                return None
            return item

        for _ in range(48):
            months = months_now()
            if len(months) < 2:
                return False
            if target_ym in months:
                side = "left" if months.index(target_ym) == 0 else "right"
                pane = panel.locator(f".el-date-range-picker__content.is-{side}")
                cells = pane.locator("td.available:not(.prev-month):not(.next-month)")
                for index in range(cells.count()):
                    cell = cells.nth(index)
                    try:
                        if (cell.inner_text() or "").strip() != str(target.day):
                            continue
                        if "disabled" in (cell.get_attribute("class") or ""):
                            continue
                        if not cell.is_visible():
                            continue
                        cell.click(timeout=1800)
                        _el_pause(scope, 250)
                        return True
                    except Exception:
                        continue
                return False
            if target_ym < months[0]:
                clicked = arrow(0, "left")
            elif target_ym > months[-1]:
                clicked = arrow(1, "right") or arrow(0, "right")
            elif target_ym < months[-1]:
                # 目标月份夹在左、右日历之间（unlink-panels 留下的空档）：把右日历往回翻
                clicked = arrow(1, "left") or arrow(0, "right")
            else:
                clicked = arrow(0, "right") or arrow(1, "left")
            if clicked is None:
                return False
            clicked.click(timeout=1800)
            _el_pause(scope, 200)
    except Exception:
        return False
    return False


def choose_calendar_date(scope, item, target: date) -> bool:
    if item.get_attribute("readonly") is None:
        value = item.input_value(timeout=1200)
        text = target.isoformat()
        if item.get_attribute("type") != "date" and "/" in value:
            text = target.strftime("%Y/%m/%d")
        item.fill(text, timeout=1800)
        item.press("Tab", timeout=1800)
        return True
    # The bank's readonly range picker controls its own state. Use the calendar only.
    panels = scope.locator(DATE_PANEL).filter(has=scope.locator("table, [role=grid]"))
    panel = unique(panels)
    if panel is None:
        try:
            item.click(timeout=1800)
        except Exception:
            try:
                item.click(timeout=1800, force=True)
            except Exception:
                return False
        # v1.8.7：必须等打开动画结束、弹层真正可见后再找面板
        panel = _wait_panel_visible(scope, panels)
    if panel is None:
        return False
    try:
        deadline = time.time() + 2.0
        while time.time() < deadline:
            classes = panel.get_attribute("class") or ""
            if "enter" not in classes and "leave" not in classes:
                break
            _el_pause(scope, 120)
    except Exception:
        pass
    if _choose_element_plus_date(scope, panel, target):
        return True
    for _ in range(14):
        cell = unique(panel.locator(f'[data-date="{target.isoformat()}"], [title="{target.isoformat()}"], '
                                    f'[aria-label="{target.year}年{target.month}月{target.day}日"]'))
        if cell is None:
            pane = calendar_pane(panel, target)
            if pane is not None:
                cell = unique(pane.locator("td.available, td[data-current-month=true]").filter(has_text=exact(str(target.day))))
        if cell is not None:
            cell.click(timeout=1800)
            return True
        previous = unique(panel.get_by_role("button", name=re.compile(r"^上个?月$|^Previous month$", re.I)))
        if previous is None:
            previous = panel.locator(".el-icon-arrow-left:visible, .bfe-icon-arrow-left:visible").first
        if not previous.count() or not previous.is_enabled():
            return False
        previous.click(timeout=1800)
    return False


def set_period(scope, start: date, end: date) -> bool:
    inputs = range_inputs(scope)
    if not isinstance(inputs, (tuple, list)):
        inputs = inputs.all()
    if len(inputs) != 2:
        return False
    if date_contents(inputs) == (start, end):
        return True
    if not choose_calendar_date(scope, inputs[0], start) or not choose_calendar_date(scope, inputs[1], end):
        return False
    return date_contents(inputs) == (start, end)


def select_grid(scope) -> bool:
    grid = unique(scope.locator(ROWS).filter(has=scope.get_by_text(exact("交易时间"))).filter(
        has=scope.get_by_text(exact("交易金额"))))
    if grid is None:
        grid = unique(scope.locator("table, [role=table]").filter(has=scope.get_by_text(exact("交易时间"))))
    if grid is None:
        return False
    select_all = unique(grid.get_by_role("checkbox", name=exact("全选")))
    if select_all is None:
        headers = grid.locator('thead, [role=columnheader], .bfe-table__header')
        select_all = unique(headers.get_by_role("checkbox"))
        if select_all is None:
            label = unique(headers.locator("label").filter(has=scope.locator('input[type=checkbox]')))
            if label is not None:
                if not label.locator('input[type=checkbox]').is_checked():
                    label.click(timeout=1800)
                return label.locator('input[type=checkbox]').is_checked()
    if select_all is None:
        return False
    if not select_all.is_checked():
        select_all.click(timeout=1800)
    return select_all.is_checked()


def dismiss_home_notice(scope) -> bool:
    for dialog in reversed(visible(scope.locator(MODAL)).all()):
        buttons = visible(dialog.get_by_role("button"))
        close_controls = dialog.get_by_role("button", name=DISMISS_LABEL).or_(dialog.locator(MODAL_CLOSE))
        # Announcements may only expose an acknowledgment button. Exclude forms
        # and dialogs with a separate action before treating it as dismissal.
        if buttons.count() == 1 and not visible(dialog.locator(
            'input:not([type="checkbox"]), textarea, select, [contenteditable="true"]'
        )).count():
            close_controls = close_controls.or_(dialog.get_by_role("button", name=ACK_LABEL))
        for control in visible(close_controls).all():
            if not control.is_enabled():
                continue
            try:
                control.click(timeout=1000, no_wait_after=True)
                return True
            except BrowserTimeout:
                continue  # Another stacked dialog may cover this control.
    return False


def open_account_service(scope) -> bool:
    names = re.compile(r"^\s*中行(?:网银)?账[户号](?:与|及)回单\s*$")
    menu = visible(scope.get_by_text(names))
    if not menu.count():
        info = unique(scope.get_by_text(exact("信息服务")))
        if info is not None:
            info.hover(timeout=1800)
    # The homepage card and the information-services menu can both point to
    # the same read-only entry. Prefer the link when both are displayed.
    links = visible(scope.get_by_role("link", name=names))
    target = links.first if links.count() else menu.first
    if not target.count() or not target.is_enabled():
        return False
    target.click(timeout=1800, no_wait_after=True)
    return True


def export_options(scope) -> bool:
    dialog = unique(scope.locator(MODAL).filter(has_text="生成下载文件"))
    if dialog is None:
        return False
    required = all(set_choice(dialog, "checkbox", name, True) for name in ("全部交易", "全部回单"))
    if not required:
        return False
    for option in ("今日余额", "历史余额", "已选交易回单", "账户基本信息"):
        if not set_choice(dialog, "checkbox", option, False):
            return False
    if not set_choice(dialog, "radio", "一页1张", True):
        return False
    excel = unique(dialog.get_by_role("combobox"))
    if excel is not None and excel.evaluate("element => element.tagName === 'SELECT'"):
        options = excel.locator("option").all_text_contents()
        label = next((value for value in options if value.strip().upper() == "EXCEL"), None)
        if label is None:
            return False
        excel.select_option(label=label, timeout=1800)
    else:
        editor = unique(dialog.locator('input:not([type=checkbox]):not([type=radio])'))
        if not visible(dialog.get_by_text(exact("EXCEL"))).count() and not (
            editor is not None and editor.input_value(timeout=1200).upper() == "EXCEL"
        ):
            option = unique(scope.get_by_role("option", name=exact("EXCEL")))
            if option is None and excel is not None:
                excel.click(timeout=1800)
                option = unique(scope.get_by_role("option", name=exact("EXCEL")))
            if option is None:
                return False
            option.click(timeout=1800)
    return click_label(dialog, "确定")


def matching_cards(scope, account: str, start: date, end: date, submitted: datetime):
    cards = {}
    account_line = re.compile(r"账[号戶户]\s*[:：]?\s*" + account_text(account).pattern)
    for kind, name in FILE_TYPES.items():
        for heading in visible(scope.get_by_text(exact(name))).all():
            card = heading.locator(
                "xpath=ancestor::*[contains(normalize-space(.),'统计日期') and "
                "contains(normalize-space(.),'生成时间') and "
                "(.//input[@type='checkbox'] or .//*[@role='checkbox'])][1]"
            )
            if not card.count():
                continue
            contents = card.inner_text(timeout=1300)
            if not account_line.search(contents) or not re.search(r"(?<!已)未下载", contents):
                continue
            dates = DATE_TEXT.findall(contents)
            when = GENERATED.search(contents)
            if len(dates) < 2 or not when or tuple(map(as_date, dates[:2])) != (start, end):
                continue
            generated = datetime.combine(as_date(when[1]), datetime.strptime(when[2], "%H:%M:%S").time(), CHINA_TIME)
            if generated < submitted:
                continue
            if kind not in cards or generated > cards[kind][0]:
                cards[kind] = generated, card
    return cards


@dataclass
class BocSync:
    account: str
    start: date
    end: date
    stage: str = "navigate"
    deadline: float = 0
    submitted: datetime | None = None
    refresh_at: float = 0
    query_ready_at: float = 0
    selected: bool = False
    opened_demand: bool = False

    def advance(self, stage: str, timeout: int = 25) -> None:
        self.stage, self.deadline = stage, time.monotonic() + timeout

    def tick(self, scope, received: set[str]) -> str:
        now = time.monotonic()
        if not self.deadline:
            self.deadline = now + 45
        if self.stage == "download" and FILE_TYPES.keys() <= received:
            self.stage = "complete"
            return "已收到本次流水和逐笔回单，正在核对文件并导入。"
        if now >= self.deadline:
            if self.stage in {"account", "transactions"}:
                raise ValueError(
                    f"未定位到中行尾号 {self.account[-4:]} 的交易页。请在网银打开该账户的「交易/回单」，再点「继续自动同步」。"
                )
            messages = {"navigate": "中行账户与回单",
                        "dates": "交易起止日期", "query": "交易查询结果或表头全选框",
                        "options": "生成下载文件的选项", "generation": "网银的生成确认",
                        "files": "本次账户和日期对应的未下载文件", "download": "本次流水和回单中的全部文件"}
            raise ValueError(f"中行同步暂停，未能确认{messages[self.stage]}。可以在网银窗口核对后继续。")
        if self.stage == "navigate":
            if dismiss_home_notice(scope):
                return "已关闭一条网银首页提示，正在进入中行账户与回单。"
            if has_transaction_scope(scope, self.account):
                self.advance("dates")
            elif visible(scope.get_by_text(account_text(self.account, masked=True))).count() and visible(scope.get_by_text(exact("交易/回单"))).count():
                self.advance("transactions")
            elif account_link(scope, self.account) is not None:
                self.advance("account")
            elif open_account_service(scope):
                self.advance("account")
                return "已进入中行账户与回单，正在核对目标账号。"
        elif self.stage == "account":
            account = account_link(scope, self.account)
            if has_transaction_scope(scope, self.account):
                self.advance("dates")
            elif visible(scope.get_by_text(account_text(self.account, masked=True))).count() and visible(scope.get_by_text(exact("交易/回单"))).count():
                self.advance("transactions")
            elif account is not None:
                account.click(timeout=1800, no_wait_after=True)
                self.advance("transactions")
            elif not self.opened_demand and click_label(scope, "活期账户", role="link"):
                self.opened_demand = True
        elif self.stage == "transactions":
            if has_transaction_scope(scope, self.account):
                self.advance("dates")
            elif visible(scope.get_by_text(account_text(self.account, masked=True))).count() and click_label(scope, "交易/回单", role="link"):
                self.advance("dates")
        elif self.stage == "dates":
            if has_transaction_scope(scope, self.account) and set_period(scope, self.start, self.end) and click_label(scope, "查询"):
                self.advance("query", 40)
                self.query_ready_at = now + 1.3
                return "已提交交易查询，正在等待结果。"
        elif self.stage == "query" and now >= self.query_ready_at:
            if visible(scope.locator('[aria-busy="true"], .el-loading-mask, .bfe-loading-mask')).count():
                return ""
            if visible(scope.get_by_text(re.compile(r"^暂无数据$|共计\s*0\s*(?:个结果|条)"))).count():
                self.stage = "empty"
                return "该账户在所选日期内没有交易。"
            self.selected = self.selected or select_grid(scope)
            if self.selected and click_label(scope, "下载余额及交易"):
                self.advance("options")
        elif self.stage == "options":
            # Set the cutoff immediately before clicking submit. Bank timestamps use seconds.
            submitted = datetime.now(CHINA_TIME).replace(microsecond=0)
            if export_options(scope):
                self.submitted = submitted
                self.advance("generation", 45)
                return "已请求生成全部交易 Excel 和逐笔回单 PDF。"
        elif self.stage == "generation":
            if click_label(scope, "去下载") or visible(scope.get_by_text(exact("文件获取"))).count():
                self.advance("files", 150)
                return "正在文件获取页等待本次流水和回单生成。"
        elif self.stage == "files":
            if self.submitted is None:
                raise ValueError("中行同步缺少本次文件生成时间，请重新开始同步。")
            cards = matching_cards(scope, self.account, self.start, self.end, self.submitted)
            if FILE_TYPES.keys() <= cards.keys():
                for _, card in cards.values():
                    checkbox = unique(card.get_by_role("checkbox"))
                    if checkbox is None:
                        label = unique(card.locator("label").filter(has=scope.locator('input[type=checkbox]')))
                        if label is None:
                            return ""
                        checkbox = label.locator('input[type=checkbox]')
                        if not checkbox.is_checked():
                            label.click(timeout=1800)
                    elif not checkbox.is_checked():
                        checkbox.click(timeout=1800)
                    if not checkbox.is_checked():
                        return ""
                selected_count = visible(scope.get_by_text(re.compile(r"已选择文件\s*\d+\s*个")))
                if selected_count.count() and not visible(scope.get_by_text(re.compile(r"已选择文件\s*2\s*个"))).count():
                    raise ValueError("文件获取页已勾选其他文件，请清除其他勾选后继续。")
                if click_label(scope, "下 载"):
                    self.advance("download", 120)
                    return "已选中本次生成的两项文件，正在下载。"
            elif now >= self.refresh_at:
                click_label(scope, "刷新", role="link")
                self.refresh_at = now + 4
        return ""
