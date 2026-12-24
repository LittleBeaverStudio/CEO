"""中国银行企业网银（iGTB）：按日期导出交易明细 CSV 和逐笔回单 PDF。

操作路径（2026-12-08 手工录制，见 docs/boc_flow.md）：
  首页「中行账户与回单」→ 账户页「交易/回单」→ 设置交易起止日期 → 查询
  → 底部「下载余额及交易」→ 弹窗勾选「全部交易」「全部回单」、一页1张 → 确定
  → 提示框「去下载」→ 下载中心「文件获取」（切到列表模式）
  → 只认“本次提交之后生成”的两份文件 → 勾选 → 下 载（zip）
"""
from __future__ import annotations

import email.utils
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .popups import close_popups

BANK_NAME = "中国银行"
BASE_URL = "https://netc1.igtb.bankofchina.com/"
LOGIN_URL = BASE_URL + "#/login-page?redirect=%2Findex"
URL_KEYWORD = "bankofchina"
# 登录页上账号/密码输入框，用于“点登录时自动记住登录信息”
LOGIN_FIELDS = {
    "username": "form.bfe-form input.bfe-input__inner",
    "password": "#secpwd",
}
MAX_MONTHS_PER_QUERY = 3          # 单次查询跨度（录制时 1/1-3/31 可以）
WANT_CONTENT = ("全部交易", "全部回单")
FILE_TITLES = {"账户交易清单": "流水", "逐笔回单": "回单"}
BJ = timezone(timedelta(hours=8))  # 银行页面显示的是北京时间
GEN_TIME_TOLERANCE = timedelta(seconds=15)   # 生成时间允许比“提交时刻”早这么多（秒级取整误差）
PAIR_MAX_GAP = timedelta(minutes=5)          # 同一次导出的流水和回单，生成时间相差不应超过这个值


class BocError(RuntimeError):
    pass


# ---------------------------------------------------------------- 登录
def is_logged_in(page) -> bool:
    return URL_KEYWORD in page.url and "#/" in page.url and "login-page" not in page.url


def fill_login(page, creds: dict, log=print) -> bool:
    """在登录页自动填用户名和密码，验证码留给用户。返回是否填好。

    中行的密码框是安全控件（bfe-input-sec，禁粘贴、maxlength=20）。
    用原生 fill 清空，再逐字符敲键盘；长度对不上就再清一次用 fill 兜底。
    """
    try:
        close_popups(page, settle_ms=800, timeout_s=8, log=log)   # 登录页常弹“未安装扩展”等提示框
        form = page.locator("form.bfe-form").first
        form.wait_for(state="visible", timeout=15000)
        user = form.locator("input.bfe-input__inner").first
        user.click()
        user.fill(creds["username"])
        pwd = page.locator("#secpwd")
        pwd.click()
        try:
            pwd.fill("")                       # 清掉浏览器自动填充或上次残留
        except Exception:
            pass
        rest = pwd.input_value()
        if rest:
            for _ in range(len(rest) + 2):
                pwd.press("Backspace")
            page.wait_for_timeout(150)
        if pwd.input_value():
            log("  注意：密码框里有清不掉的内容，会在其后继续输入，请核对后再点登录。")

        pwd.press_sequentially(creds["password"], delay=60)
        typed = len(pwd.input_value())
        if typed != len(creds["password"]):
            log(f"  密码框里只有 {typed} 个字符（应为 {len(creds['password'])} 个），已重试。")
            try:
                pwd.fill("")
                pwd.fill(creds["password"])
                typed = len(pwd.input_value())
            except Exception:
                pass
            if typed != len(creds["password"]):
                log("  密码仍填不完整，请手动输入密码。")
                return False
        page.locator("input.bfe-input__inner").nth(1).click()   # 光标移到验证码框
        return True
    except Exception as ex:
        log(f"  自动填写登录信息失败（{type(ex).__name__}），请手动输入。")
        return False


def wait_for_login(page, timeout_s: int = 300, log=print, creds: dict | None = None) -> None:
    if is_logged_in(page):
        return
    if URL_KEYWORD not in page.url:
        page.goto(LOGIN_URL)
    if creds and "login-page" in page.url and fill_login(page, creds, log):
        log("已自动填好用户名和密码，请输入图形验证码并点“登录”，登录后程序自动继续……")
    else:
        log("请在浏览器里登录中国银行网银（输入图形验证码后点“登录”），登录后程序自动继续……")
    from .common import tick_remember
    page.wait_for_timeout(500)
    tick_remember(page, log)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if is_logged_in(page):
            page.wait_for_timeout(2000)
            return
        page.wait_for_timeout(1000)
    raise BocError("等待登录超时")


# ---------------------------------------------------------------- 通用
def _wait_loading(page, timeout_ms: int = 30000) -> None:
    page.wait_for_timeout(500)
    end = time.time() + timeout_ms / 1000
    while time.time() < end:
        if page.locator(".bfe-loading-mask:visible").count() == 0:
            return
        page.wait_for_timeout(300)


def bank_now(page, log=print) -> datetime:
    """银行服务器的当前北京时间（用响应头 Date 校准本机时钟误差）。"""
    local = datetime.now(BJ)
    try:
        r = page.request.head(BASE_URL, timeout=10000)
        srv = email.utils.parsedate_to_datetime(r.headers["date"]).astimezone(BJ)
        skew = srv - local
        if abs(skew) > timedelta(seconds=5):
            log(f"  注意：本机时钟与银行服务器相差 {skew.total_seconds():+.0f} 秒，已按银行时间计算。")
        return (local + skew).replace(tzinfo=None)
    except Exception:
        return local.replace(tzinfo=None)


# ---------------------------------------------------------------- 日期
def split_range(start: date, end: date, max_months: int = MAX_MONTHS_PER_QUERY) -> list[tuple[date, date]]:
    """把日期区间切成不超过 max_months 个月的若干段。"""
    out = []
    s = start
    while s <= end:
        m = s.month - 1 + max_months
        limit = date(s.year + m // 12, m % 12 + 1, 1) - timedelta(days=1)
        if s.day != 1:
            try:
                limit = date(s.year + m // 12, m % 12 + 1, s.day) - timedelta(days=1)
            except ValueError:
                pass
        e = min(end, limit)
        out.append((s, e))
        s = e + timedelta(days=1)
    return out


def _set_date(page, input_loc, d: date) -> None:
    target = d.strftime("%Y/%m/%d")
    if input_loc.input_value().strip() == target:
        return
    input_loc.click()
    panel = page.locator(".bfe-picker-panel.bfe-date-picker:visible").last
    panel.wait_for(state="visible", timeout=5000)
    selects = panel.locator(".bfe-date-picker__header-select input")
    for _ in range(300):
        y = int(re.sub(r"\D", "", selects.nth(0).input_value()) or 0)
        m = int(re.sub(r"\D", "", selects.nth(1).input_value()) or 0)
        diff = (d.year - y) * 12 + (d.month - m)
        if diff == 0:
            break
        if diff >= 12:
            panel.locator("button.bfe-icon-d-arrow-right").click()
        elif diff <= -12:
            panel.locator("button.bfe-icon-d-arrow-left").click()
        elif diff > 0:
            panel.locator("button.bfe-icon-arrow-right").click()
        else:
            panel.locator("button.bfe-icon-arrow-left").click()
        page.wait_for_timeout(60)
    else:
        raise BocError(f"日历翻不到 {target}")
    cell = panel.locator("td.available").filter(has_text=re.compile(rf"^\s*{d.day}\s*$"))
    if cell.count() == 0:
        raise BocError(f"日历里 {target} 不可选（可能超出允许的查询范围）")
    cell.first.click()
    page.wait_for_timeout(300)
    got = input_loc.input_value().strip()
    if got != target:
        raise BocError(f"日期没设上：想要 {target}，实际 {got}")


# ---------------------------------------------------------------- 查询与提交
def open_transactions(page, log=print):
    """进入「交易/回单」，返回交易查询区域的 locator。"""
    if "account-check" not in page.url:
        tile = page.get_by_text("中行账户与回单", exact=True)
        if tile.count() and tile.first.is_visible():
            tile.first.click()
        else:
            page.goto(BASE_URL + "#/account-service/index")
        page.wait_for_url(re.compile(r"account-check"), timeout=30000)
        _wait_loading(page)
    close_popups(page, settle_ms=800, timeout_s=10, log=log)
    anchor = page.locator("ul.anchorPointMask a", has_text="交易/回单")
    if anchor.count():
        anchor.first.click()
    trans = page.locator("div.historyTrans").first
    trans.locator(".etbc-daterange").first.wait_for(state="visible", timeout=20000)
    return trans


def read_account(trans) -> str:
    try:
        txt = trans.locator(".pointLeft").first.inner_text(timeout=3000)
        m = re.search(r"\d{9,}", txt)
        return m.group(0) if m else "未知账号"
    except Exception:
        return "未知账号"


def query(page, trans, start: date, end: date, log=print) -> int | None:
    """设置日期并查询，返回结果笔数（读不到时返回 None）。"""
    rng = trans.locator(".etbc-daterange").first
    _set_date(page, rng.locator(".start-picker input"), start)
    _set_date(page, rng.locator(".end-picker input"), end)
    page.keyboard.press("Escape")
    trans.locator("button", has_text="查询").first.click()
    _wait_loading(page)
    err = trans.locator(".bfe-form-item__error:visible")
    if err.count():
        raise BocError(f"查询条件报错：{err.first.inner_text().strip()}")
    total = trans.locator(".accountTotal")
    if total.count():
        m = re.search(r"共计\s*(\d+)", total.first.inner_text())
        if m:
            return int(m.group(1))
    return None


def request_download(page, log=print) -> datetime:
    """点「下载余额及交易」，勾选全部交易+全部回单，确定，再点「去下载」。
    返回点“确定”那一刻的银行时间，用来识别本次生成的文件。"""
    page.get_by_role("button", name="下载余额及交易").click()
    dlg = page.locator(".bfe-dialog__wrapper:visible").filter(has_text="生成下载文件").last
    dlg.wait_for(state="visible", timeout=10000)

    labels = dlg.locator("label.bfe-checkbox")
    for _ in range(2):  # 第二遍复核（勾“全部”会联动其他项）
        for i in range(labels.count()):
            lab = labels.nth(i)
            text = lab.inner_text().strip()
            checked = lab.locator(".bfe-checkbox__input.is-checked").count() > 0
            if (text in WANT_CONTENT) != checked:
                lab.click()
                page.wait_for_timeout(150)
    radio = dlg.locator("label.bfe-radio", has_text="一页1张")
    if radio.count() and radio.first.locator(".is-checked").count() == 0:
        radio.first.click()

    submitted_at = bank_now(page, log)
    dlg.locator(".bfe-dialog__footer button", has_text="确定").first.click()

    box = page.locator(".bfe-message-box__wrapper:visible").last
    box.wait_for(state="visible", timeout=20000)
    go = box.locator("button", has_text="去下载")
    if go.count() == 0:
        raise BocError(f"提交下载后没有出现“去下载”：{box.inner_text().strip()[:100]}")
    go.first.click()
    page.wait_for_url(re.compile(r"file-gain"), timeout=30000)
    return submitted_at


# ---------------------------------------------------------------- 下载中心（列表模式）
ROWS_JS = r"""
(stamp) => {
  const vis = el => {
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden') return false;
    }
    return el.getBoundingClientRect().width > 0;
  };
  const out = [];
  let hasTable = false;
  for (const t of [...document.querySelectorAll('.bfe-table')].filter(vis)) {
    const heads = [...t.querySelectorAll('.bfe-table__header-wrapper th')].map(th => th.innerText.trim());
    if (!heads.includes('生成时间') || !heads.includes('文件名称')) continue;
    hasTable = true;
    t.querySelectorAll('.bfe-table__body-wrapper tr.bfe-table__row').forEach(tr => {
      const tds = [...tr.children];
      const row = {};
      heads.forEach((h, j) => { if (h && tds[j]) row[h] = tds[j].innerText.trim(); });
      const key = stamp + '_' + out.length;
      tr.setAttribute('data-rowkey', key);
      const cb = tr.querySelector('.bfe-checkbox__input');
      out.push({ key, row, checked: !!(cb && cb.classList.contains('is-checked')) });
    });
  }
  return { hasTable, rows: out };
}
"""


@dataclass
class FileRow:
    key: str
    title: str
    fmt: str
    account: str
    period: str
    gen_time: datetime | None
    status: str
    checked: bool

    @property
    def ident(self):
        return (self.title, self.account, self.period, self.gen_time)

    def __str__(self):
        g = self.gen_time.strftime("%Y/%m/%d %H:%M:%S") if self.gen_time else "?"
        return f"{self.title}（{self.period}，生成于 {g}，{self.status}）"


def read_rows(page) -> tuple[bool, list[FileRow]]:
    res = page.evaluate(ROWS_JS, f"r{int(time.time() * 1000)}")
    rows = []
    for r in res["rows"]:
        c = r["row"]
        gen = re.search(r"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d", c.get("生成时间", ""))
        rows.append(FileRow(
            key=r["key"], title=c.get("文件名称", "").strip(), fmt=c.get("文件格式", ""),
            account=c.get("账号", ""), period=c.get("统计日期", "").replace(" ", ""),
            gen_time=datetime.strptime(gen.group(0), "%Y/%m/%d %H:%M:%S") if gen else None,
            status=c.get("文件状态", ""), checked=r["checked"]))
    return res["hasTable"], rows


def ensure_list_mode(page) -> None:
    _wait_loading(page)
    for _ in range(3):
        has_table, _rows = read_rows(page)
        if has_table:
            return
        page.locator("label.igtb-switch_label").first.click()
        page.wait_for_timeout(1000)
        _wait_loading(page)
    raise BocError("下载中心切换不到列表模式")


def pick_new_files(rows: list[FileRow], account: str, period: str, submitted_at: datetime):
    """从列表里挑出本次提交生成的流水和回单。返回 (选中的, 被忽略的旧文件数)。"""
    since = submitted_at - GEN_TIME_TOLERANCE
    same = [r for r in rows if r.title in FILE_TITLES and r.period == period
            and (account == "未知账号" or r.account == account)]
    new = [r for r in same if r.gen_time and r.gen_time >= since]
    old = len(same) - len(new)
    chosen: dict[str, FileRow] = {}
    for r in sorted(new, key=lambda x: x.gen_time):   # 本次提交后最早生成的那份，才是本次的
        chosen.setdefault(r.title, r)
    return chosen, old


def wait_files(page, account: str, start: date, end: date, submitted_at: datetime,
               timeout_s: int = 300, log=print) -> list[FileRow]:
    period = f"{start:%Y/%m/%d}-{end:%Y/%m/%d}"
    ensure_list_mode(page)
    log(f"  只认生成时间不早于 {submitted_at - GEN_TIME_TOLERANCE:%Y/%m/%d %H:%M:%S} 的文件")
    deadline = time.time() + timeout_s
    reported_old = False
    while time.time() < deadline:
        _wait_loading(page)
        _has, rows = read_rows(page)
        chosen, old = pick_new_files(rows, account, period, submitted_at)
        if old and not reported_old:
            log(f"  忽略 {old} 个同日期区间的旧文件（生成时间早于本次提交）")
            reported_old = True
        failed = [r for r in chosen.values() if "失败" in r.status]
        if failed:
            raise BocError(f"银行生成文件失败：{[str(r) for r in failed]}")
        ready = [r for r in chosen.values() if r.status in ("未下载", "已下载")]
        if len(ready) == len(FILE_TITLES):
            times = [r.gen_time for r in ready]
            if max(times) - min(times) > PAIR_MAX_GAP:
                raise BocError("找到的流水和回单生成时间相差过大，可能不是同一次导出：" + "；".join(map(str, ready)))
            for r in ready:
                log(f"  本次文件：{r}")
            return ready
        log(f"  等待银行生成文件……（已就绪 {len(ready)}/{len(FILE_TITLES)}）")
        page.wait_for_timeout(3000)
        page.get_by_text("刷新", exact=True).first.click()
    raise BocError("等待下载中心生成文件超时")


def download_rows(page, targets: list[FileRow], dest_zip: Path, log=print) -> Path:
    want = {t.ident for t in targets}
    _has, rows = read_rows(page)
    for r in rows:
        if (r.ident in want) != r.checked:
            page.locator(f'tr[data-rowkey="{r.key}"] label.bfe-checkbox').first.click()
            page.wait_for_timeout(200)
    _has, rows = read_rows(page)
    picked = {r.ident for r in rows if r.checked}
    if picked != want:
        raise BocError(f"下载中心勾选不对：应选 {len(want)} 个，实际选中 {len(picked)} 个")

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    if dest_zip.exists():
        dest_zip.unlink()
    from . import fallback as dlf

    started = time.time()
    try:
        with page.expect_download(timeout=120000) as info:
            page.locator("button.download").first.click()
        try:
            info.value.save_as(str(dest_zip))
        except Exception as ex:
            log(f"  浏览器没能直接保存下载文件（{str(ex)[:60]}），改从下载目录找回")
    except Exception as ex:
        log(f"  没有捕获到下载事件（{str(ex)[:60]}），改从下载目录找回")

    if not dlf.is_valid(dest_zip):
        dlf.copy_newest(dest_zip, started, {".zip"}, log=log)
    if not dlf.is_valid(dest_zip):
        raise BocError("下载的压缩包是空文件或已损坏（浏览器下载管理器拦截了下载，下载目录里也没找到）。请重试一次。")
    return dest_zip


def unpack(zip_path: Path, out_dir: Path, account: str, start: date, end: date) -> list[Path]:
    """解压并重命名；同时核对压缩包里文件名中的日期区间，防止拿错文件。"""
    tag = f"{BANK_NAME}_{account}_{start:%Y%m%d}-{end:%Y%m%d}"
    span = f"{start:%Y%m%d}-{end:%Y%m%d}"
    files = []
    with zipfile.ZipFile(zip_path) as z:
        members = [i for i in z.infolist() if not i.is_dir()]
        for info in members:
            name = Path(info.filename).name
            m = re.search(r"(\d{8}-\d{8})", name)
            if m and m.group(1) != span:
                raise BocError(f"压缩包里的 {name} 日期区间是 {m.group(1)}，不是本次的 {span}")
        for info in members:
            name = Path(info.filename).name
            ext = Path(name).suffix.lower()
            if name.upper().startswith("HISQRY"):
                new = f"{tag}_流水{ext}"
            elif name.upper().startswith("RECEIPT"):
                new = f"{tag}_回单{ext}"
            else:
                new = f"{tag}_{name}"
            p = out_dir / new
            p.write_bytes(z.read(info))
            files.append(p)
    return files


def check_files(files: list[Path], log=print) -> None:
    """核对：流水 CSV 的“总笔数”和回单 PDF 的页数（一页1张时应一致）。"""
    csv_n = pdf_n = None
    for f in files:
        try:
            if f.suffix.lower() == ".csv":
                head = f.read_text(encoding="utf-8-sig", errors="replace")[:2000]
                m = re.search(r'总笔数[^,]*,"?(\d+)', head)
                csv_n = int(m.group(1)) if m else None
            elif f.suffix.lower() == ".pdf":
                from .common import pdf_pages
                pdf_n = pdf_pages(f)
        except Exception as ex:
            log(f"  核对 {f.name} 时出错：{ex}")
    if csv_n is not None and pdf_n is not None:
        if csv_n == pdf_n:
            log(f"  核对通过：流水 {csv_n} 笔，回单 {pdf_n} 张")
        else:
            log(f"  注意：流水 {csv_n} 笔，回单 {pdf_n} 张，数量不一致，请人工确认")


# ---------------------------------------------------------------- 入口
def export_range(page, start: date, end: date, out_root: Path, log=print, progress=None) -> list[Path]:
    """导出一段日期（会自动按 3 个月切分）。返回生成的文件。"""
    report = progress or (lambda *args, **kwargs: None)
    end = min(end, datetime.now(BJ).date())   # 用北京时间：本机时钟跑偏时不会多查一天
    if start > end:
        raise BocError(f"开始日期 {start} 晚于结束日期 {end}")
    results: list[Path] = []
    for s, e in split_range(start, end):
        log(f"[{BANK_NAME}] 查询 {s:%Y/%m/%d} - {e:%Y/%m/%d}")
        report("statements", "running", f"查询 {s:%m-%d} 至 {e:%m-%d}")
        trans = open_transactions(page, log)
        account = read_account(trans)
        n = query(page, trans, s, e, log)
        log(f"  账号 {account}" + (f"，查询结果 {n} 笔" if n is not None else ""))
        if n == 0:
            log("  这段时间没有交易，跳过下载。")
            continue
        submitted_at = request_download(page, log)
        log(f"  已提交生成（银行时间 {submitted_at:%H:%M:%S}），进入下载中心")
        report("statements", "running", "等待银行生成流水和回单…")
        report("receipts", "running", "等待银行生成流水和回单…")
        rows = wait_files(page, account, s, e, submitted_at, log=log)
        report("receipts", "running", "正在下载并解压文件…")
        out_dir = out_root / BANK_NAME / account
        zip_path = out_dir / "_zip" / f"{s:%Y%m%d}-{e:%Y%m%d}_{submitted_at:%H%M%S}.zip"
        download_rows(page, rows, zip_path)
        files = unpack(zip_path, out_dir, account, s, e)
        for f in files:
            log(f"  已保存：{f}")
        check_files(files, log)
        results += files
    statements = [p for p in results if p.suffix.lower() in {".csv", ".xls", ".xlsx", ".xlsm"}]
    receipts = [p for p in results if p.suffix.lower() == ".pdf"]
    report("statements", "done", f"{len(statements)} 份流水" if statements else "所选日期内没有交易")
    report("receipts", "done", f"{len(receipts)} 份回单" if receipts else "所选日期内没有交易")
    return results
