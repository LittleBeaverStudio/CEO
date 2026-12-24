"""成都银行企业网银：按日期导出交易明细 Excel 和全量回单 PDF。

操作路径（2026-12-08 手工录制，见 explore/bocd_recording）：
  首页账户卡片「交易明细」→ 设置起止日期 → 查询 → 每页条数改 50
  → 「全量回单Pdf下载」（直接下载 PDF） → 「交易明细Excel下载」（直接下载，扩展名 .xls，实际是 xlsx）
比中国银行简单：一次点击直接下载，没有下载中心，也没有 zip。
"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .boc import split_range  # 日期切段逻辑通用

CHINA_TIME = timezone(timedelta(hours=8))

BANK_NAME = "成都银行"
BASE_URL = "https://eweb.ibank.bocd.com.cn/ares-web-cebank/page/index/index.html"
LOGIN_URL = BASE_URL
URL_KEYWORD = "bocd.com.cn"
MAX_MONTHS_PER_QUERY = 3
DETAIL_HASH = "#!page/02/04/01/P020401&tab=02&pid=020401"
# 登录页上客户号/用户名/密码输入框，用于“点登录时自动记住登录信息”
LOGIN_FIELDS = {
    "core_no": "input.CORE_NO",
    "user_login_no": "#user_name_input",
    "password": "input.ui-input-pw",
}


class BocdError(RuntimeError):
    pass


# ---------------------------------------------------------------- 登录
def is_logged_in(page) -> bool:
    """登录后首页有账户卡片上的「交易明细」入口（data-event=toPageAcctMenu），
    或已经在交易明细页（layui 表格 / 日期控件）。

    v1.7.6：只认真正显示出来的元素。登录过程中 DOM 里可能已经渲染出隐藏的首页模板，
    count()>0 会把登录页误判成“已登录”，随后去点一个看不见的入口白白超时。
    """
    if URL_KEYWORD not in page.url:
        return False
    try:
        return page.locator('[data-event="toPageAcctMenu"]:visible, '
                            '.layui-table-view[lay-id="logTable"]:visible, '
                            'input.start.ui-date-input:visible').count() > 0
    except Exception:
        return False


def fill_login(page, creds: dict, log=print) -> bool:
    """自动填客户号和用户名；密码框不碰，由用户自己点一下再输入。

    实测成都银行密码控件（pgeCtrl + 本机 BOCDSecInput 服务）：
      - 程序合成输入（Playwright keyboard.type / fill / CDP insertText）会被识别并清空；
      - 控件在密码框 focus 时向本机服务「开启保护」并开始统计真实键盘输入，心跳每 800ms
        把框里的内容重写成「* × 统计到的位数」——统计到 0 就把刚敲进去的字符清空。

    v1.7.5：不再用 Playwright 的 fill("") 清密码框——它会走脚本改 value 并派发
    input/change 事件，之后控件再也录不进真实按键。
    v1.7.7：连「程序点一下密码框」这个动作也去掉了。2026-12-18 14:21
    用户反馈「密码刚录进去就被删掉」：这个 focus 是脚本在网银窗口还没到系统最前面时点的
    （Playwright 的 bring_to_front 不等于把窗口激活），保护常常开在错误的窗口上，之后
    用户亲手敲的键一位都统计不到，框里刚出现的字符每 800ms 被清空一次。把点密码框这一步
    还给用户——真人点击时窗口必在最前，focus 是真实操作触发的，保护/计数才正常。
    残留清空也一并去掉：程序完全不碰密码框。
    """
    core = page.locator("input.CORE_NO")
    try:
        if core.count() == 0 or not core.first.is_visible():
            return False
    except Exception:
        return False
    try:
        core.first.fill(creds["core_no"])
        page.locator("#user_name_input").fill(creds["user_login_no"])
        page.bring_to_front()
        return True
    except Exception as ex:
        log(f"  自动填写账号失败（{type(ex).__name__}），请手动输入账号密码。")
        return False


def login_form_blank(page) -> bool:
    """登录表单在、但客户号和用户名都是空的（页面刷新/重绘过）→ 可以重新自动填。"""
    try:
        core = page.locator("input.CORE_NO").first
        if not core.is_visible():
            return False
        name = page.locator("#user_name_input").first
        return not (core.input_value(timeout=800) or "").strip() and \
            not (name.input_value(timeout=800) or "").strip()
    except Exception:
        return False


def password_mask_len(page) -> int:
    """密码框里当前显示着几个字符：>0 = 掩码（安全控件在计数）；0 = 空；-1 = 读不到。"""
    try:
        el = page.locator("input.ui-input-pw").first
        if not el.count():
            return -1
        return len((el.input_value(timeout=800) or "").strip())
    except Exception:
        return -1


def wait_for_login(page, timeout_s: int = 300, log=print, creds: dict | None = None) -> None:
    if is_logged_in(page):
        return
    if URL_KEYWORD not in page.url:
        page.goto(LOGIN_URL)
    if creds and fill_login(page, creds, log):
        log("已自动填好客户号和用户名，请点一下密码框输入密码并点“登 录”，登录后程序自动继续……")
    else:
        log("请在浏览器里输入成都银行客户号、用户名和密码完成登录，登录后程序自动继续……")
    from .common import tick_remember
    page.wait_for_timeout(500)
    tick_remember(page, log)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if is_logged_in(page):
            page.wait_for_timeout(2000)
            return
        page.wait_for_timeout(1000)
    raise BocdError("等待登录超时")


# ---------------------------------------------------------------- 通用
def _wait_loading(page, timeout_ms: int = 30000) -> None:
    page.wait_for_timeout(500)
    end = time.time() + timeout_ms / 1000
    while time.time() < end:
        if page.locator(".ui-loading:visible, .ui-mask:visible, .layui-layer-loading:visible").count() == 0:
            return
        page.wait_for_timeout(300)


def dismiss_overlay(page, log=print) -> bool:
    """点掉挡住页面的“温馨提示”弹层（如“长时间未使用，将自动退出”倒计时，点确定即续期）。"""
    btn = page.locator('#contentMsgDiv:visible button[data-event="ok"]')
    try:
        if btn.count():
            text = page.locator("#contentMsgDiv .ui-msgbox-info").first.inner_text(timeout=1000).strip()
            short = re.sub(r"\s+", " ", text)[:40]
            log(f"  关闭提示：{short}")
            btn.first.click()
            page.wait_for_timeout(500)
            return True
    except Exception:
        pass
    return False


def _alert_text(page) -> str:
    """页面上弹出的提示（如查询报错）。"""
    loc = page.locator(".layui-layer-content:visible, .ui-dialog-content:visible, .ui-alert:visible")
    try:
        return loc.last.inner_text(timeout=500).strip() if loc.count() else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- 日期（layui laydate）
def _set_date(page, input_loc, d: date) -> None:
    target = d.strftime("%Y-%m-%d")
    if input_loc.input_value().strip() == target:
        return
    input_loc.click()
    panel = page.locator(".layui-laydate:visible").last
    panel.wait_for(state="visible", timeout=5000)

    # 年
    cur_year = int(re.sub(r"\D", "", panel.locator(".laydate-set-ym span").first.inner_text()) or 0)
    if cur_year != d.year:
        panel.locator(".laydate-set-ym span").first.click()
        item = panel.locator("ul.laydate-year-list li").filter(has_text=re.compile(rf"^\s*{d.year}\s*$"))
        if item.count() == 0:
            raise BocdError(f"日历里没有 {d.year} 年（可能超出允许的查询范围）")
        item.first.click()
        page.wait_for_timeout(150)
    # 月
    panel.locator(".laydate-set-ym span").nth(1).click()
    panel.locator("ul.laydate-month-list li").nth(d.month - 1).click()
    page.wait_for_timeout(150)
    # 日（lay-ymd 形如 2026-1-1，排除上/下月补位的格子）
    cell = panel.locator(f'td[lay-ymd="{d.year}-{d.month}-{d.day}"]:not(.laydate-day-prev):not(.laydate-day-next)')
    if cell.count() == 0:
        raise BocdError(f"日历里 {target} 不可选（可能超出允许的查询范围）")
    if "laydate-disabled" in (cell.first.get_attribute("class") or ""):
        raise BocdError(f"{target} 在日历里是灰色不可选（超出允许的查询范围）")
    cell.first.click()
    page.wait_for_timeout(300)
    got = input_loc.input_value().strip()
    if got != target:
        raise BocdError(f"日期没设上：想要 {target}，实际 {got}")


# ---------------------------------------------------------------- 查询
def _on_detail(page) -> bool:
    """当前 page 是否已经显示出交易明细查询页（起止日期控件可见）。"""
    try:
        return page.locator("input.start.ui-date-input").first.is_visible()
    except Exception:
        return False


def _detail_hash() -> str:
    return f"#!page/02/04/01/P020401&tab=02&pid=020401&t={int(time.time() * 1000)}"


def open_transactions(page, log=print, timeout_s: float = 60.0):
    """进入「交易明细」查询页，返回实际承载查询页的 page。

    v1.7.6：2026-12-18 成都银行登录后卡在这里 30 秒超时——点了首页「交易明细」后
    SPA 只把路由切到了 #!00，查询页并没有出来，老代码就干等
    input.start.ui-date-input。现在改成循环推进：
      1) 没到查询页、入口还看得见 → 再点一次（给页面路由一点时间）；
      2) 点了几次仍不动 / 入口点不到 → 直接把 hash 改到明细路由（带 t 时间戳，
         和人工点出来的地址一致）；
      3) 如果点击给新开了标签页，自动切到新页。
    """
    deadline = time.time() + timeout_s
    clicks = 0
    last_hash_set = 0.0
    while time.time() < deadline:
        if _on_detail(page):
            _wait_loading(page)
            return page
        # 点击入口偶尔会新开标签页：新页已经在查询页就直接用它
        try:
            for other in page.context.pages:
                if (other is not page and not other.is_closed()
                        and URL_KEYWORD in (other.url or "") and _on_detail(other)):
                    try:
                        other.bring_to_front()
                    except Exception:
                        pass
                    _wait_loading(other)
                    return other
        except Exception:
            pass
        dismiss_overlay(page, log)
        entry = page.locator('[data-event="toPageAcctMenu"][data-val="2"]')
        try:
            can_click = entry.count() > 0 and entry.first.is_visible()
        except Exception:
            can_click = False
        if can_click and clicks < 2:
            clicks += 1
            try:
                entry.first.click(timeout=3000)
            except Exception as exc:
                log(f"  点击「交易明细」没点动（{type(exc).__name__}），稍后重试")
            for _ in range(10):          # 给路由切换最多 4 秒
                if _on_detail(page):
                    _wait_loading(page)
                    return page
                page.wait_for_timeout(400)
            continue
        # 入口点不动，或点了多次仍没进查询页：直接改 hash 到交易明细路由
        if time.time() - last_hash_set > 6:
            last_hash_set = time.time()
            try:
                page.evaluate("h => { location.hash = h }", _detail_hash())
            except Exception:
                pass
        for _ in range(10):
            if _on_detail(page):
                _wait_loading(page)
                return page
            page.wait_for_timeout(400)
    raise BocdError("打开成都银行「交易明细」查询页超时：登录后页面没有进入交易明细，请重新点「打开网银并同步」再试一次")


def read_account(page) -> str:
    try:
        txt = page.locator('select[data-name="ACCT_INDEX"] option:checked').first.inner_text(timeout=3000)
        m = re.search(r"\d{9,}", txt)
        if m:
            return m.group(0)
    except Exception:
        pass
    try:
        txt = page.locator(".ui-select-dropdown-menu").first.inner_text(timeout=3000)
        m = re.search(r"\d{9,}", txt)
        return m.group(0) if m else "未知账号"
    except Exception:
        return "未知账号"


def read_total(page) -> int | None:
    try:
        txt = page.locator(".ui-pagenumbar").first.inner_text(timeout=3000)
        m = re.search(r"共\s*(\d+)\s*条", txt)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def query(page, start: date, end: date, log=print) -> int | None:
    dismiss_overlay(page, log)
    _set_date(page, page.locator("input.start.ui-date-input").first, start)
    _set_date(page, page.locator("input.end.ui-date-input").first, end)
    dismiss_overlay(page, log)
    page.locator("button.ui-btn-primary", has_text="查询").first.click()
    _wait_loading(page)
    page.wait_for_timeout(800)
    total = read_total(page)
    if total is None:
        msg = _alert_text(page)
        if msg:
            raise BocdError(f"查询失败：{msg[:100]}")
    return total


def set_page_size_50(page) -> None:
    sel = page.locator("select.queryPageSize").first
    if sel.count() == 0:
        return
    if sel.input_value() != "50":
        sel.select_option("50")
        _wait_loading(page)
        page.wait_for_timeout(500)


def _row_checks(page) -> tuple[int, int]:
    """返回（已勾选行数，总行数）。

    以主表体里隐藏 input 的 checked 为准——layui 导出时读的就是它；
    左侧固定列里另有一份复选框副本，只算可见状态会把行数算重。
    """
    got = page.evaluate(
        """() => {
            const view = document.querySelector('.layui-table-view[lay-id="logTable"]') || document;
            const main = view.querySelector('.layui-table-main') || view.querySelector('.layui-table-body');
            if (!main) return [0, 0];
            const inputs = Array.from(main.querySelectorAll('tbody input[type="checkbox"]'));
            return [inputs.filter(i => i.checked).length, inputs.length];
        }"""
    )
    return int(got[0]), int(got[1])


def select_all_rows(page, log=print) -> None:
    """勾上表格里的所有行。“交易明细Excel下载”不勾选就没有任何反应（实测）。

    v1.7.1：这张表开了左侧固定列（.layui-table-fixed-l），固定列的表头和单元格
    浮在主表格上面。Playwright 用真实鼠标点表头全选框时，命中检测落到固定列那层，
    直接报 "subtree intercepts pointer events"，点 30 秒也点不到——2026-12-15
    成都银行同步失败就卡在这里。改成三级兜底，每级都用真实勾选状态验收：
      1) 点固定列里的全选框——它才是露在最上面的那一个；
      2) 脚本对主表头全选框派发 click，绕开命中检测；
      3) 逐行点复选框。
    """
    checked, total = _row_checks(page)
    if total == 0:
        raise BocdError("表格里没有可勾选的行")
    if checked >= total:
        return

    # 1) 固定列里的全选框（被 layui-hide 收起时跳过）
    try:
        fixed = page.locator('.layui-table-view[lay-id="logTable"] .layui-table-fixed-l '
                             '.layui-table-header th .layui-form-checkbox')
        if fixed.count() == 0:
            fixed = page.locator(".layui-table-fixed-l .layui-table-header th .layui-form-checkbox")
        if fixed.count() and fixed.first.is_visible():
            fixed.first.click(timeout=2500)
            page.wait_for_timeout(400)
    except Exception:
        pass
    checked, _ = _row_checks(page)

    # 2) 脚本直接点主表头的全选框（固定列遮挡时真实鼠标到不了）
    if checked < total:
        try:
            page.evaluate(
                """() => {
                    const view = document.querySelector('.layui-table-view[lay-id="logTable"]') || document;
                    const box = view.querySelector('.layui-table-header th .layui-form-checkbox');
                    if (box) box.click();
                }"""
            )
            page.wait_for_timeout(400)
        except Exception:
            pass
        checked, _ = _row_checks(page)

    # 3) 逐行兜底
    if checked < total:
        try:
            page.evaluate(
                """() => {
                    const view = document.querySelector('.layui-table-view[lay-id="logTable"]') || document;
                    const main = view.querySelector('.layui-table-main') || view.querySelector('.layui-table-body');
                    if (!main) return;
                    main.querySelectorAll('tbody input[type="checkbox"]').forEach(input => {
                        if (input.checked) return;
                        const box = input.nextElementSibling;
                        (box && box.classList.contains('layui-form-checkbox') ? box : input).click();
                    });
                }"""
            )
            page.wait_for_timeout(500)
        except Exception:
            pass
        checked, _ = _row_checks(page)

    if checked < total:
        raise BocdError(f"表格全选没勾上（{checked}/{total} 行）")
    log(f"  已勾选 {checked} 行")


# ---------------------------------------------------------------- 下载
def _download(page, button_text: str, dest: Path, timeout_ms: int = 45000, attempts: int = 3, log=print) -> Path:
    """点下载按钮并保存。银行偶尔对紧接着的第二次点击没有响应（实测），所以超时后隔几秒重点一次。

    Edge 可能把下载交给自带下载管理器，Playwright 只能拿到 0 字节空壳；
    这时从浏览器下载目录找回本次新生成的文件。
    """
    from . import fallback as dlf

    exts = {".pdf"} if dest.suffix.lower() == ".pdf" else {".xls", ".xlsx"}
    last = None
    for i in range(1, attempts + 1):
        dismiss_overlay(page, log)
        page.wait_for_timeout(1500)
        if dest.exists():
            dest.unlink()
        started = time.time()
        try:
            with page.expect_download(timeout=timeout_ms) as info:
                page.locator("button.ui-btn-funcases", has_text=button_text).first.click()
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                info.value.save_as(str(dest))
            except Exception as ex:
                last = ex      # 让最后的重试失败信息带上真实原因，不再只剩一个「None」
                log(f"  浏览器没能直接保存「{button_text}」（{str(ex)[:60]}），改从下载目录找回")
        except Exception as ex:   # playwright TimeoutError
            last = ex
            log(f"  「{button_text}」第 {i} 次没有触发下载事件，{'尝试从下载目录找回' if i < attempts else '放弃'}……")

        if not dlf.is_valid(dest):
            dlf.copy_newest(dest, started, exts, log=log)
        if dlf.is_valid(dest):
            return dest
        if i < attempts:
            log(f"  「{button_text}」拿到的文件无效，重试……")
    raise BocdError(f"「{button_text}」连续 {attempts} 次没有拿到有效文件：{str(last)[:80]}")


def _check_excel(path: Path, log=print) -> int | None:
    """返回 Excel 里的“汇总笔数”。文件扩展名是 .xls，实际是 xlsx。"""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(path.read_bytes()))
    ws = wb.worksheets[0]
    for row in ws.iter_rows(min_row=1, max_row=6, values_only=True):
        for c in row:
            m = re.search(r"汇总笔数[:：]\s*(\d+)", str(c or ""))
            if m:
                return int(m.group(1))
    return None


def _check_pdf(path: Path) -> int:
    from .common import pdf_pages
    return pdf_pages(path) or 0


# ---------------------------------------------------------------- 入口
def export_range(page, start: date, end: date, out_root: Path, log=print, progress=None) -> list[Path]:
    report = progress or (lambda *args, **kwargs: None)
    end = min(end, datetime.now(CHINA_TIME).date())   # 用北京时间：本机时钟跑偏时不会多查一天
    if start > end:
        raise BocdError(f"开始日期 {start} 晚于结束日期 {end}")
    results: list[Path] = []
    for s, e in split_range(start, end, MAX_MONTHS_PER_QUERY):
        log(f"[{BANK_NAME}] 查询 {s:%Y/%m/%d} - {e:%Y/%m/%d}")
        report("statements", "running", f"查询 {s:%m-%d} 至 {e:%m-%d}")
        page = open_transactions(page, log)
        account = read_account(page)
        n = query(page, s, e, log)
        log(f"  账号 {account}" + (f"，查询结果 {n} 笔" if n is not None else ""))
        if n == 0:
            log("  这段时间没有交易，跳过下载。")
            continue
        set_page_size_50(page)
        select_all_rows(page, log)

        out_dir = out_root / BANK_NAME / account
        tag = f"{BANK_NAME}_{account}_{s:%Y%m%d}-{e:%Y%m%d}"
        report("receipts", "running", "正在下载回单 PDF")
        pdf = _download(page, "全量回单Pdf下载", out_dir / f"{tag}_回单.pdf")
        report("receipts", "done", "已下载回单 PDF")
        report("statements", "running", "正在下载交易明细 Excel")
        xls = _download(page, "交易明细Excel下载", out_dir / f"{tag}_流水.xlsx")
        report("statements", "done", "已下载交易明细 Excel")
        log(f"  已保存：{pdf}")
        log(f"  已保存：{xls}")

        try:
            excel_n = _check_excel(xls)
            pdf_n = _check_pdf(pdf)
            if excel_n is not None and n is not None and excel_n != n:
                log(f"  注意：页面显示 {n} 笔，Excel 汇总 {excel_n} 笔，请人工确认")
            elif excel_n is not None and excel_n != pdf_n:
                log(f"  注意：流水 {excel_n} 笔，回单 PDF {pdf_n} 页，数量不一致（若回单设成了一页多张属正常），请人工确认")
            else:
                log(f"  核对通过：流水 {excel_n} 笔，回单 {pdf_n} 页")
        except Exception as ex:
            log(f"  核对时出错：{ex}")
        results += [pdf, xls]
    statements = [p for p in results if p.suffix.lower() in {".xls", ".xlsx"}]
    receipts = [p for p in results if p.suffix.lower() == ".pdf"]
    report("statements", "done", f"{len(statements)} 份流水" if statements else "所选日期内没有交易")
    report("receipts", "done", f"{len(receipts)} 份回单" if receipts else "所选日期内没有交易")
    return results
