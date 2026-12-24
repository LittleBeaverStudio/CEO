"""录制并重放网银查询和下载操作。仅保存控件标识与相对日期。"""
from __future__ import annotations

import re
import time
from datetime import date

from .bank_sync_boc import choose_calendar_date

ACTION_NAME = re.compile(
    r"交易明细|流水|回单|对账单|账户查询|账户管理|账户信息|账户明细|账户服务|查询|下载|导出|重置|刷新|最近|近[一二三四五六七八九十\d]|全选|查询结果|网银首页|电子回单|资金管理|当日|今日|本月|上月|确定|Search|Query|Export|Download",
    re.I,
)
WRITE_NAME = re.compile(r"转账|汇款|支付|代发|扣款|签名|签约|授权|提交|发送|登录|退出|验证码|短信|密码|确认|审批|认证|Transfer|Payment|Submit|Authorize", re.I)
DATE_VALUE = re.compile(r"\d{4}([-/.]?)\d{2}\1\d{2}\Z")
LOGIN_FIELDS = 'input:visible:is([type=password],[autocomplete=new-password],[placeholder*="密码"],[placeholder*="验证码"])'
MAX_STEPS = 60
QUERY_NAME = re.compile(
    r"^(?:(?:查\s*询|搜\s*索|检\s*索)(?:交易明细|账户明细|明细|流水|对账单|回单)?|确\s*定|Search|Query)$", re.I)
EXPORT_FORMAT = r"(?:Excel(?:\s*[\(（]\.?(?:xlsx?|csv)[\)）])?|CSV|文本(?:\s*[\(（]\.?dlt[\)）])?)"
EXPORT_NAME = re.compile(rf"下载|导出|Download|Export|^{EXPORT_FORMAT}$", re.I)

WATCH_ACTIONS = r"""(() => {
  if (window.__fundBankWatch) return;
  window.__fundBankWatch = true;
  const dateValue = /^\d{4}([-/.]?)\d{2}\1\d{2}$/;
  const login = () => [...document.querySelectorAll('input[type=password],input[autocomplete=new-password],input[autocomplete=one-time-code],input[placeholder*=密码],input[placeholder*=验证码]')].some(el => el.getClientRects().length);
  const describe = el => ({
    id: el.id || '', name: el.getAttribute('name') || '',
    placeholder: el.getAttribute('placeholder') || '',
    hint: [el.getAttribute('aria-label'), ...[...el.labels || []].map(label => label.innerText),
           el.closest('.el-form-item,.ant-form-item,.bfe-form-item')?.querySelector('label')?.innerText].join(' ').slice(0, 100),
  });
  const pairInfo = el => {
    for (const key of ['type', 'placeholder']) {
      const value = el.getAttribute(key);
      if (!value) continue;
      const peers = [...document.querySelectorAll('input')].filter(other =>
        other.getClientRects().length && other.getAttribute(key) === value);
      if (peers.length === 2 && peers.every(other => dateValue.test((other.value || '').trim()))) {
        return {pair_field: key, pair_value: value, pair_index: peers.indexOf(el)};
      }
    }
    return {};
  };
  const send = (action, el, kind, forcedLabel) => {
    if (login()) return;
    let label = forcedLabel || (action === 'date' ? (el.value || '')
      : (el.getAttribute('aria-label') || el.innerText || el.value || ''));
    label = (label || '').trim().replace(/\s+/g,' ');
    if(action === 'select') label = el.selectedOptions[0]?.textContent?.trim() || '';
    if(label && label.length <= 70) {
      let page = location.href;
      try { page = window.top.location.href; } catch (_) {}
      const compact = label.replace(/\s+/g,'');
      const dialogEl = el.closest ? el.closest('.el-dialog,.el-message-box,[role=dialog],[role=alertdialog],.modal') : null;
      const dialogText = dialogEl ? ((dialogEl.innerText || '').replace(/\s+/g,' ').trim().slice(0, 200)) : '';
      const dates = action === 'click' && /^(?:(?:查询|搜索|检索)(?:交易明细|账户明细|明细|流水|对账单|回单)?|确定|Search|Query)$/i.test(compact)
        ? [...document.querySelectorAll('input')].filter(input =>
            input.getClientRects().length && !input.disabled && dateValue.test((input.value || '').trim())
          ).slice(0, 12).map(input => {
            const fields = describe(input);
            const markers = ['type', 'placeholder'].filter(key => input.getAttribute(key) &&
              (key === 'placeholder' || input.type === 'date'));
            for (const key of markers) {
              const value = input.getAttribute(key);
              const peers = [...document.querySelectorAll('input')].filter(other =>
                other.getClientRects().length && other.getAttribute(key) === value);
              if (peers.length === 2 && peers.every(other => dateValue.test((other.value || '').trim()))) {
                return {...fields, label: input.value, pair_field: key, pair_value: value, pair_index: peers.indexOf(input)};
              }
            }
            return {...fields, label: input.value};
          })
        : [];
      const pair = action === 'date' ? pairInfo(el) : {};
      window.__fundBankAction({action, kind, label, ...describe(el), ...pair, dates, page, frame:location.href,
        in_dialog: !!dialogEl, dialog_text: dialogText}).catch(() => {});
    }
  };
  document.addEventListener('click', event => {
    if(!event.isTrusted) return;
    const headerBox = event.target.closest('.el-table__header label.el-checkbox, .el-table__header .el-checkbox');
    if(headerBox) { send('click', headerBox, 'button', '全选'); return; }
    let el = event.target.closest('button,a,[role=button],[role=link],[role=menuitem],[role=option],[role=tab],input[type=button],input[type=submit],[onclick],.el-menu-item,.el-tabs__item,.ant-menu-item,.ant-tabs-tab,[tabindex="0"]');
    if(!el) {
      // 部分网银的「查询」等按钮是 div/span + JS 事件，没有 role/onclick，退化按短文本找可点元素
      let node = event.target;
      for (let i = 0; i < 4 && node && node.nodeType === 1 && node !== document.body; i += 1, node = node.parentElement) {
        const text = (node.getAttribute('aria-label') || node.innerText || node.value || '').trim().replace(/\s+/g, ' ');
        const compactText = text.replace(/\s+/g, '');
        if (text && compactText.length <= 16 && /交易明细|流水|回单|对账单|账户查询|查询|下载|导出|重置|刷新|最近|全选|确定|Search|Query|Export|Download/i.test(compactText)) {
          el = node; break;
        }
      }
    }
    if(!el) return;
    send('click', el, el.getAttribute('role') || (el.tagName === 'A' ? 'link' : 'button'));
  }, true);
  document.addEventListener('change', event => {
    if(!event.isTrusted) return;
    const el = event.target;
    if(el.tagName === 'SELECT') { send('select', el, 'select'); return; }
    if(el.tagName === 'INPUT' && el.getClientRects().length && !el.disabled) {
      const value = (el.value || '').trim();
      if((el.type || '').toLowerCase() === 'date' || dateValue.test(value)) send('date', el, 'date');
    }
  }, true);
})();"""


def safe_field(value: object) -> str:
    text = str(value or "")
    return text if re.fullmatch(r"[\w. :\-\u4e00-\u9fff]{1,64}", text) else ""


def recorded_step(event: dict, page: str, frame: str, account_tail: str) -> dict | None:
    action = event.get("action")
    label = str(event.get("label") or "").strip()
    compact = re.sub(r"\s+", "", label)
    if not label or len(label) > 70:
        return None
    dialog_text = str(event.get("dialog_text") or "")
    # 北京银行/Element Plus 下载确认和回单生成方式弹窗的「确认」需要记录；
    # 资金交易类确认（转账/支付等）不包含这些关键字，仍会被拦下。
    safe_confirm = (action == "click" and compact == "确认" and bool(event.get("in_dialog"))
                    and bool(re.search(r"回单|下载|导出|生成|对账|流水|明细|打印", dialog_text)))
    if action == "click" and compact == "确定" and event.get("in_dialog"):
        return None      # 对话框的确定只用于关闭提示，不记成查询步骤
    if (WRITE_NAME.search(label) or WRITE_NAME.search(compact)) and not safe_confirm:
        return None
    step = {"action": action, "page": page, "frame": frame}
    if action == "click":
        role = event.get("kind")
        if role not in {"button", "link", "menuitem", "option", "tab"}:
            return None
        if (not safe_confirm and not ACTION_NAME.search(label) and not ACTION_NAME.search(compact)
                and not EXPORT_NAME.fullmatch(compact) and not (account_tail and account_tail in label)):
            return None
        target = {**step, "role": role, "label": label}
        if safe_field(event.get("id")):
            target["id"] = event["id"]
        return target
    if action not in {"select", "date"}:
        return None
    for field in ("id", "name", "placeholder"):
        value = safe_field(event.get(field))
        if value:
            step.update(field=field, selector=value)
            break
    else:
        if not event.get("pair_field"):
            return None
    pair_field = event.get("pair_field")
    pair_value = safe_field(event.get("pair_value"))
    pair_index = event.get("pair_index")
    if action == "date" and ("field" not in step or step.get("field") == pair_field == "placeholder"):
        if pair_field not in {"type", "placeholder"} or not pair_value or pair_index not in (0, 1):
            return None
        step.update(field=pair_field, selector=pair_value, index=pair_index)
    if action == "select":
        if not ACTION_NAME.search(label) and not (account_tail and account_tail in label):
            return None
        return {**step, "label": label}
    match = DATE_VALUE.fullmatch(label)
    if match:
        raw = re.sub(r"\D", "", label)
        try:
            value = date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
        except ValueError:
            return None
        field_names = " ".join(str(event.get(key) or "") for key in ("id", "name", "placeholder", "hint"))
        if re.search(r"end|结束|截止|截至|终止", field_names, re.I):
            end = True
        elif re.search(r"start|begin|开始|起始", field_names, re.I):
            end = False
        else:
            end = None
        return {**step, "separator": match[1], "end": end, "value": value}
    return None


def query_dates(event: dict, page: str, frame: str, period: tuple[date, date]) -> list[dict]:
    fields = []
    for item in event.get("dates") or []:
        if not isinstance(item, dict):
            continue
        step = recorded_step({**item, "action": "date"}, page, frame, "")
        if step:
            fields.append(step)
    selected = []
    for index, date_value in enumerate(period):
        matches = [step for step in fields if step["value"] == date_value and step["end"] in (None, bool(index))]
        explicit = [step for step in matches if step["end"] is bool(index)]
        matches = explicit or matches
        if len(matches) == 1 and matches[0] not in selected:
            selected.append(matches[0])
        else:
            selected = []
            break
    if len(selected) == 2 and not all(
            selected[0].get(key) == selected[1].get(key) for key in ("field", "selector", "index")):
        return [{**{key: value for key, value in step.items() if key != "value"}, "end": bool(index)}
                for index, step in enumerate(selected)]
    # v1.8.7：页面上的日期框当前值不一定等于本次同步区间（比如第一次示范时回单页还是默认的
    # 最近 7 天）。只要页面上明确有「开始日期 / 结束日期」两个日期框，就按字段名录成日期步骤，
    # 重放时助手会按新起止日期重新设置——不能因为演示时的值对不上就把日期步骤丢掉。
    fallback: dict[bool, dict] = {}
    for step in fields:
        role = step.get("end")
        name_text = str(step.get("selector") or step.get("placeholder") or "")
        if role not in (True, False):
            if re.search(r"结束|截止|截至|终止|end", name_text, re.I):
                role = True
            elif re.search(r"开始|起始|start", name_text, re.I):
                role = False
            else:
                continue
        flag = bool(role)
        if flag in fallback and fallback[flag] != step:
            return []
        fallback[flag] = step
    if True not in fallback or False not in fallback:
        return []
    if all(fallback[False].get(key) == fallback[True].get(key) for key in ("field", "selector", "index")):
        return []
    return [{**{key: value for key, value in fallback[flag].items() if key != "value"}, "end": flag}
            for flag in (False, True)]


def _advance_receipt_generation(scope) -> bool:
    """回单「生成中」弹窗里点刷新，直到出现「回单已生成」/下载按钮；多条重复刷新步骤会自动跳过。"""
    page = getattr(scope, "page", None)
    if page is None:
        return False
    handled = False
    deadline = time.time() + 45
    while time.time() < deadline:
        dialogs = page.locator(".el-dialog").filter(visible=True).all()
        target = None
        ready = False
        for dialog in dialogs:
            try:
                text = dialog.inner_text() or ""
            except Exception:
                continue
            if "回单已生成" in text:
                target, ready = dialog, True
                break
            if "回单生成中" in text:
                target = dialog
        if target is not None:
            handled = True
            if ready or target.get_by_role("button", name="下载", exact=True).filter(visible=True).count():
                return True
            refresh = target.get_by_role("button", name="刷新", exact=True).filter(visible=True)
            if refresh.count():
                refresh.first.click(timeout=3000)
            page.wait_for_timeout(900)
            continue
        return handled
    if handled:
        raise ValueError("等待网银回单生成超时，请核对页面后重试当前步骤。")
    return False


def replay_locator(frame, step: dict):
    if step["action"] == "click":
        compact = re.sub(r"\s+", "", str(step.get("label") or ""))
        if compact == "全选":
            header = frame.locator(".el-table__header label.el-checkbox, .el-table__header .el-checkbox")
            visible_header = header.filter(visible=True)
            if visible_header.count():
                return visible_header
        if step.get("id"):
            fixed = frame.locator(f'[id="{step["id"]}"]')
            for item in fixed.all():
                if item.is_visible() and " ".join(item.evaluate(
                    "(el) => el.getAttribute('aria-label') || el.innerText || el.value || ''"
                ).split()) == step["label"]:
                    return fixed
        by_role = frame.get_by_role(step["role"], name=step["label"], exact=True)
        visible_role = by_role.filter(visible=True)
        try:
            # v1.8.7：弹窗里的按钮优先。北京银行回单页的「回单已生成」弹窗里有一个「下载」，
            # 背后的主页面工具栏也有一个「下载」；不优先弹窗会匹配到两个控件，重放最后一步卡住。
            if visible_role.count() > 1:
                dialogs = frame.locator(
                    ".el-dialog:visible, .el-message-box:visible, [role=dialog]:visible")
                for index in range(dialogs.count()):
                    in_dialog = dialogs.nth(index).get_by_role(
                        step["role"], name=step["label"], exact=True).filter(visible=True)
                    if in_dialog.count() == 1:
                        return in_dialog
        except Exception:
            pass
        if visible_role.count():
            return visible_role
        return frame.get_by_text(step["label"], exact=True)
    locator = frame.locator(f'[{step["field"]}="{step["selector"]}"]')
    if "index" in step:
        visible = locator.filter(visible=True)
        return visible.nth(step["index"]) if visible.count() == 2 else visible.nth(2)
    return locator


def _wait_input_value(locator, expected: str, timeout: float = 1.5) -> str:
    deadline = time.time() + timeout
    actual = ""
    while time.time() < deadline:
        try:
            actual = locator.input_value(timeout=800)
            if actual == expected:
                return actual
        except Exception:
            pass
        time.sleep(0.12)
    try:
        actual = locator.input_value(timeout=800)
    except Exception:
        pass
    return actual


def apply_step(scope, locator, step: dict, start: date, end: date) -> None:
    if step["action"] == "click":
        label = re.sub(r"\s+", "", str(step.get("label") or ""))
        if label == "刷新" and _advance_receipt_generation(scope):
            return
        page = getattr(scope, "page", None)
        if page is not None:
            try:
                if page.locator(".el-date-range-picker:visible").count():
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(150)
            except Exception:
                pass
        locator.click(timeout=3000, no_wait_after=True)
    elif step["action"] == "select":
        locator.select_option(label=step["label"], timeout=3000)
    else:
        value = end if step["end"] else start
        expected = date_text(locator, step, value)
        if locator.input_value(timeout=3000) != expected:
            if locator.get_attribute("readonly") is not None:
                if not choose_calendar_date(scope, locator, value):
                    raise ValueError("无法操作网银日历。请填写本次起止日期，再重试当前步骤。")
                page = getattr(scope, "page", None)
                if page is not None:
                    page.wait_for_timeout(200)
            else:
                locator.fill(expected, timeout=3000)
                locator.blur(timeout=3000)
            # 范围选择器在选完第二个日期后才会把整段日期写回输入框；
            # 所以只在「结束日期」这一步做校验，设不上时给出可读原因（而不是悄悄继续）。
            if step.get("end"):
                actual = _wait_input_value(locator, expected)
                if actual != expected:
                    which = "结束日期" if step.get("selector") and "结束" in str(step.get("selector")) else "日期"
                    raise ValueError(
                        f"网银{which}没有设置成功（当前显示「{actual or '空'}」，期望「{expected}」）。"
                        "请核对网银日期控件后重试当前步骤。")


def date_text(locator, step, value):
    separator = "-" if locator.get_attribute("type") == "date" else step["separator"]
    return separator.join((f"{value.year:04d}", f"{value.month:02d}", f"{value.day:02d}"))
