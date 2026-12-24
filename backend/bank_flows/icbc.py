"""中国工商银行企业网上银行（普及版）：按日期导出流水、对账单和逐张回单截图。

移植自「网银流水RPA」的 banks/icbc.py（v1.7.9 同步 2026-12-19/20 的对账单+回单流水号逻辑）：
  登录页 /frame/web/index.html（内嵌 logonentry.jsp）：卡号/用户名 + 密码 + 图形验证码 → 登录
  登录后进入 /ebankc/frame/jsp/index.jsp（左侧菜单 frameset）
  一、流水：左侧「历史明细」→ 选起止日期 → 查询 → 点「下载」，浏览器下载 historydetail*.dlt
      （历史明细没有交易后余额、也没有有效流水号）
  二、余额：左侧「电子对账单」→ 同一日期区间 → 下载 EXCEL(.csv)（eCompareBill*.csv，含每笔交易后余额）
        → 按交易顺序把「交易后余额」合并进历史明细；对账单凭证号固定全 0，不当流水号用。
  三、回单：左侧「回单查询」→ 选“回单生成日期”起止 → 查询 → 列表每行点「补打」
        → 回单明细页点打印图标（ShowElectricBill）→ 弹出 electricbill1.jsp 正式电子回单
        → 高清截图保存 PNG → 关闭弹窗 → 返回列表继续下一张
        回单正文里解析「交易流水号」「时间戳」「金额」「记账日期」写入回单清单，
        回单全部截完后按 交易日期+时间(±2 秒)+金额+对方账号/户名 回填到流水 CSV 的
        「交易流水号」列（银行对原支付/冲正会复用同一个业务流水号，重复号保持原样，
        由台账按冲正/去重规则处理，不能自行改写）。
  注意：历史明细/今日明细行末的“回单”图标只会生成尚未生成过的回单（点进去是电子回单
       打印/申请页）；已生成过的会提示“该回单信息已经存在，请进入回单查询页面进行查询或
       补打”。所以批量回单一律走「回单查询」；未生成过的回单不会出现在回单查询里，需先
       在历史明细该笔行末点「回单」生成（生成日期记当天），再重新同步。
  回单查询每页 20 条，页面 JS 写死翻到 Begin_pos>=40 就提示“这是最后一页”，因此日期区间
  一旦满 20 条就自动拆半重查，保证每段结果都完整。

登录限制（与中行图形验证码、成都银行密码控件同理）：
  密码框是 CFCA 安全控件（value 只回显掩码），只能真人输入；图形验证码也必须手输。
  助手只自动填卡号/用户名，密码和验证码由用户在网银窗口输入。
"""
from __future__ import annotations

import base64
import csv
import io
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .boc import split_range  # 日期切段逻辑通用
from .common import CHINA_TIME, tick_remember

BANK_NAME = "工商银行"
BASE_URL = "https://corporbank-simp.icbc.com.cn/"
LOGIN_URL = BASE_URL + "frame/web/index.html"
URL_KEYWORD = "corporbank-simp.icbc.com.cn"
# 登录页可安全自动填写的字段。密码框是 CFCA 安全控件（value 只回显掩码），
# 图形验证码也必须手输，所以密码和验证码由用户在浏览器里输入。
LOGIN_FIELDS = {"username": "#logonCardNum"}
MAX_MONTHS_PER_QUERY = 6      # 历史明细每次查询/下载跨度（实测 11.5 个月也能查，取 6 个月保守些）
RECEIPT_PAGE_SIZE = 20        # 回单查询每页 20 条
RECEIPT_CAP = 40              # 页面 JS 最多只能翻到 40 条（第 3 页会提示“这是最后一页”）
RECEIPT_SHOT_HEIGHT = 520     # 回单弹窗高 800，内容+按钮约 493px，下方是空白；截图裁到 520
RECEIPT_SHOT_SCALE = 2        # 2 倍高清截图（1500 x 1040）

# 标准流水 CSV 表头（导入端 bank_parsers 按这些列名归一化）
ICBC_CSV_HEADERS = ["交易日期", "交易时间", "借贷标志", "借方发生额", "贷方发生额",
                    "对方账号", "对方户名", "摘要", "用途", "附言", "对方行号", "渠道", "本方账号",
                    "交易后余额", "交易流水号"]


class IcbcError(RuntimeError):
    pass


# ---------------------------------------------------------------- 流水文件解析
def icbc_dlt_rows(text: str) -> list[dict]:
    """解析工商银行历史明细下载文件（.dlt，GBK 文本，旧式 ^ ~ 分隔）。

    每条记录 12 个字段：凭证号、本方账号、对方账号、交易时间'借/贷、
    借方发生额、贷方发生额、对方行号、摘要、用途、对方单位名称、附言、渠道。
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].strip().startswith("[HISTORYDETAIL]"):
        raise IcbcError("不是工商银行历史明细文件（缺少 [HISTORYDETAIL] 头）")
    out: list[dict] = []
    for ln in lines[1:]:
        if ln.lstrip().startswith("^凭证号"):
            continue
        toks = [v.strip() for _m, v in re.findall(r"([\^~])([^\^~]*)", ln)]
        if len(toks) < 12:
            continue
        m = re.match(r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2})[.:](\d{2})[.:](\d{2})\s*'?([借贷])", toks[3])
        if not m:
            continue
        out.append({
            "凭证号": toks[0],
            "本方账号": toks[1],
            "对方账号": toks[2],
            "交易日期": m.group(1),
            "交易时间": f"{int(m.group(2)):02d}:{m.group(3)}:{m.group(4)}",
            "借贷标志": m.group(5),
            "借方发生额": toks[4],
            "贷方发生额": toks[5],
            "对方行号": toks[6],
            "摘要": toks[7],
            "用途": toks[8],
            "对方户名": toks[9],
            "附言": toks[10],
            "渠道": toks[11],
            "交易后余额": "",
            "交易流水号": "",
        })
    return out


# ---------------------------------------------------------------- 电子对账单（交易后余额）
@dataclass
class IcbcStatement:
    """工商银行企业网银「电子对账单」导出（CSV，GBK/GB18030，前几行是账号等说明）。"""
    account: str = ""
    account_name: str = ""
    branch: str = ""
    currency: str = ""
    start: str = ""
    end: str = ""
    source: str = ""
    rows: list[dict] = field(default_factory=list)


_ICBC_STATEMENT_META = {"账号": "account", "户名": "account_name", "网点号": "branch", "币种": "currency"}


def _clean_text(value) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _money(value) -> float | None:
    text = re.sub(r"[,\s￥¥元]", "", str(value or ""))
    if not text or text in {"-", "--", "—"}:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    if text.startswith("-"):
        negative, text = not negative, text[1:]
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def _norm_date(value) -> str:
    m = re.match(r"\s*(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(value or ""))
    if not m:
        return ""
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _period_from_name(path: Path) -> tuple[str, str]:
    m = re.search(r"_(\d{8})-(\d{8})_", path.name)
    if not m:
        return "", ""
    return f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:]}", f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:]}"


def parse_icbc_statement_csv(path: Path) -> IcbcStatement:
    """解析工商银行「电子对账单」CSV 并校验余额链连续，返回每笔交易后余额。"""
    path = Path(path)
    raw = path.read_bytes()
    text = None
    for enc in ("gb18030", "utf-8-sig", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise IcbcError(f"对账单 {path.name} 编码无法识别")
    lines = text.splitlines()
    meta = {"account": "", "account_name": "", "branch": "", "currency": ""}
    header_idx = None
    for i, ln in enumerate(lines):
        s = ln.lstrip("\ufeff").strip()
        if s.startswith("日期,"):
            header_idx = i
            break
        try:
            cells = next(csv.reader([ln]))
        except Exception:
            cells = []
        if len(cells) >= 2:
            label = _clean_text(cells[0]).rstrip(":：").strip()
            if label in _ICBC_STATEMENT_META:
                meta[_ICBC_STATEMENT_META[label]] = _clean_text(cells[1])
    if header_idx is None:
        raise IcbcError(f"对账单 {path.name} 里找不到表头（日期,…余额）")
    reader = csv.reader(io.StringIO("\n".join(lines[header_idx:])))
    heads = [_clean_text(h).lstrip("\ufeff") for h in next(reader)]
    for need in ("日期", "借方发生额", "贷方发生额", "余额"):
        if need not in heads:
            raise IcbcError(f"对账单 {path.name} 缺少列：{need}")
    rows: list[dict] = []
    for vals in reader:
        if not any(_clean_text(v) for v in vals):
            continue
        d = {k: _clean_text(v) for k, v in zip(heads, vals)}
        booked = _norm_date(d.get("日期"))
        if not booked:
            continue
        debit = _money(d.get("借方发生额")) or 0.0
        credit = _money(d.get("贷方发生额")) or 0.0
        signed = round(credit - debit, 2)      # 借方为负数表示冲正入账，等价于收入
        if signed > 0:
            direction, amount = "收入", signed
        elif signed < 0:
            direction, amount = "支出", -signed
        else:
            direction, amount = "", 0.0
        balance = _money(d.get("余额"))
        if balance is None:
            raise IcbcError(f"对账单 {path.name} 第 {len(rows) + 1} 行缺少交易后余额")
        rows.append({
            "date": booked, "direction": direction, "amount": round(amount, 2), "balance": balance,
            "tx_type": d.get("交易类型", ""), "voucher_type": d.get("凭证种类", ""),
            "voucher_no": d.get("凭证号", ""), "counterparty": d.get("对方户名", ""),
            "counterparty_account": d.get("对方账号", ""), "summary": d.get("摘要", ""),
        })
    prev = None
    for i, r in enumerate(rows):
        if prev is not None and r["direction"]:
            expect = round(prev + (r["amount"] if r["direction"] == "收入" else -r["amount"]), 2)
            if abs(expect - r["balance"]) > 0.005:
                raise IcbcError(
                    f"对账单 {path.name} 第 {i + 1} 行余额不连续（{r['date']} 余额 {r['balance']:.2f}，"
                    f"按上笔余额及发生额应为 {expect:.2f}）")
        prev = r["balance"]
    start, end = _period_from_name(path)
    if not start and rows:
        start, end = rows[0]["date"], rows[-1]["date"]
    return IcbcStatement(account=meta["account"], account_name=meta["account_name"],
                         branch=meta["branch"], currency=meta["currency"],
                         start=start, end=end, source=path.name, rows=rows)


def _icbc_hist_dir_amount(d: dict) -> tuple[str, float]:
    debit = _money(d.get("借方发生额")) or 0.0
    credit = _money(d.get("贷方发生额")) or 0.0
    signed = credit - debit
    if signed > 0:
        return "收入", round(signed, 2)
    if signed < 0:
        return "支出", round(-signed, 2)
    return "", 0.0


def _icbc_account_compatible(a: str, b: str) -> bool:
    """对账单里部分对方账号会用 * 遮住尾部，做兼容判断。"""
    a, b = _clean_text(a), _clean_text(b)
    if not a or not b:
        return False
    if a == b:
        return True
    for raw, full in ((a, b), (b, a)):
        if "*" in raw:
            head = raw.split("*", 1)[0]
            return len(raw) == len(full) and bool(head) and full.startswith(head)
    return a.endswith(b) or b.endswith(a)


def merge_icbc_statement(rows: list[dict], stmt: IcbcStatement, log=print) -> dict:
    """把电子对账单的「交易后余额」按交易顺序合并进历史明细 rows（原地修改）。"""
    n = len(rows)
    for r in rows:
        r.setdefault("交易后余额", "")
    stats = {"total": n, "matched": 0, "unmatched": n}
    if not rows or not stmt.rows:
        return stats
    hkeys = []
    for r in rows:
        direction, amount = _icbc_hist_dir_amount(r)
        hkeys.append({
            "date": _norm_date(r.get("交易日期")), "direction": direction, "amount": amount,
            "cp_name": _clean_text(r.get("对方户名")), "cp_acct": _clean_text(r.get("对方账号")),
        })

    def key_eq(h: dict, s: dict) -> bool:
        return (h["date"] == s["date"] and h["direction"] == s["direction"]
                and abs(h["amount"] - s["amount"]) < 0.005)

    pairs: list[tuple[int, int]] = []
    if len(rows) == len(stmt.rows) and all(key_eq(h, s) for h, s in zip(hkeys, stmt.rows)):
        pairs = list(zip(range(n), range(len(stmt.rows))))
    else:
        buckets: dict = defaultdict(list)
        for j, s in enumerate(stmt.rows):
            buckets[(s["date"], s["direction"], round(s["amount"], 2))].append(j)
        used = set()
        for i, h in enumerate(hkeys):
            cand = [j for j in buckets.get((h["date"], h["direction"], round(h["amount"], 2)), [])
                    if j not in used]
            if not cand:
                continue
            pick = None
            for j in cand:
                s = stmt.rows[j]
                if _icbc_account_compatible(h["cp_acct"], s["counterparty_account"]) or (
                        h["cp_name"] and h["cp_name"] == s["counterparty"]):
                    pick = j
                    break
            if pick is None:
                pick = cand[0]
            used.add(pick)
            pairs.append((i, pick))
        log(f"  [对账单] 与历史明细顺序不一致或有缺失，已按键匹配 {len(pairs)}/{n} 笔")
    for i, j in pairs:
        rows[i]["交易后余额"] = f"{stmt.rows[j]['balance']:.2f}"
    stats["matched"] = len(pairs)
    stats["unmatched"] = n - len(pairs)
    return stats


def _norm_receipt_time(v) -> str:
    s = str(v or "").strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T-](\d{2})[.:](\d{2})[.:](\d{2})", s)
    if not m:
        return ""
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"


def _hms_seconds(v) -> int | None:
    m = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2})", _clean_text(v))
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def merge_icbc_receipt_serials(rows: list[dict], receipts: list[dict], log=print) -> dict:
    """把电子回单里提取到的「交易流水号」按 交易日期+时间(±2 秒)+金额 合并进历史明细 rows。"""
    for r in rows:
        r.setdefault("交易流水号", "")
    stats = {"total": len(rows), "matched": 0, "missing": 0, "duplicates": []}
    claimed: set[int] = set()
    seen: dict[str, list[int]] = {}
    for rec in receipts or []:
        serial = _clean_text(rec.get("交易流水号"))
        ts = _norm_receipt_time(rec.get("交易时间"))
        raw_amt = _clean_text(rec.get("金额"))
        if not serial or not ts or not raw_amt:
            continue
        try:
            amt = abs(_money(raw_amt) or 0.0)
        except ValueError:
            continue
        if not amt:
            continue
        date_part, tm = ts.split(" ")
        rec_sec = _hms_seconds(tm)
        if rec_sec is None:
            continue
        rec_acct = _clean_text(rec.get("对方账号"))
        rec_name = _clean_text(rec.get("对方户名"))
        cands = []
        for i, row in enumerate(rows):
            if i in claimed:
                continue
            if _norm_date(row.get("交易日期")) != date_part:
                continue
            row_sec = _hms_seconds(row.get("交易时间"))
            if row_sec is None or abs(row_sec - rec_sec) > 2:
                continue
            _direction, hamt = _icbc_hist_dir_amount(row)
            if abs(hamt - amt) > 0.005:
                continue
            cp_ok = _icbc_account_compatible(_clean_text(row.get("对方账号")), rec_acct) or (
                rec_name and _clean_text(row.get("对方户名")) == rec_name)
            if not cp_ok and (rec_acct or rec_name):
                continue
            cands.append(i)
        if len(cands) != 1:
            continue
        i = cands[0]
        if (rows[i].get("交易流水号") or "").strip():
            continue
        rows[i]["交易流水号"] = serial
        claimed.add(i)
        seen.setdefault(serial, []).append(i)
        stats["matched"] += 1
    stats["duplicates"] = [(s, idxs) for s, idxs in seen.items() if len(idxs) > 1]
    stats["missing"] = sum(1 for r in rows if not (r.get("交易流水号") or "").strip())
    return stats


def write_icbc_rows_csv(path: Path, rows: list[dict]) -> None:
    with Path(path).open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=ICBC_CSV_HEADERS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- 登录
def is_logged_in(page) -> bool:
    if URL_KEYWORD not in page.url:
        return False
    try:
        return any("leftframe.jsp" in f.url for f in page.frames)
    except Exception:
        return False


def _find_login_frame(page, timeout: float = 15.0):
    end = time.time() + timeout
    while time.time() < end:
        for fr in page.frames:
            try:
                if "logonentry.jsp" in fr.url and fr.locator("#logonCardNum").count():
                    return fr
            except Exception:
                pass
        try:
            if page.locator("#logonCardNum").count():
                return page.main_frame
        except Exception:
            pass
        page.wait_for_timeout(300)
    return None


LOGIN_TAB_TEXT = "普及版"


def _open_login_form(page, timeout: float = 15.0):
    """找到内嵌的登录表单（logonentry.jsp 帧）。

    登录首页默认停在「企业网银（U盾登录）」页签，要切到「普及版」才会加载
    卡号/密码登录表单（v1.7.4）。RPA 的老配置记住了页签选择所以没暴露这一步；
    资金助手用的是自己的新 Edge 配置，必须自己点过去。
    """
    frame = _find_login_frame(page, 3)
    if frame is not None:
        return frame
    try:
        tab = page.get_by_text(LOGIN_TAB_TEXT, exact=True).first
        if tab.count() and tab.is_visible():
            tab.click(timeout=3000)
    except Exception:
        pass
    return _find_login_frame(page, timeout)


def open_login_entry(page, log=print) -> bool:
    """没保存卡号/用户名时，至少把「普及版」登录表单切出来给用户手输。"""
    return _open_login_form(page, 8) is not None


def _fill_card_number(frame, user: str) -> bool:
    """填卡号/用户名。

    v1.7.4：登录 iframe 被页面按比例缩放时，Playwright 的 click() 会报
    "element is outside of the viewport"（缩放的 iframe 坐标换算对不上），
    直接 fill() 不需要点击坐标，能填进去；再不行用脚本赋值并派发事件兜底。
    """
    box = frame.locator("#logonCardNum")
    attempts = (
        lambda: (box.fill("", timeout=4000), box.fill(user, timeout=4000)),
        lambda: (box.click(timeout=2000), box.fill("", timeout=3000), box.fill(user, timeout=3000)),
        lambda: frame.evaluate(
            """([id, value]) => {
                const el = document.getElementById(id);
                if (!el) return false;
                el.value = value;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            }""", ["logonCardNum", user]),
    )
    for action in attempts:
        try:
            action()
            if box.input_value(timeout=800) == user:
                return True
        except Exception:
            continue
    return False


def fill_login(page, creds: dict, log=print) -> bool:
    """自动填卡号/用户名；密码框不碰，由用户自己点一下再输入。

    v1.7.8：密码框是 CFCA 安全控件（#safeEdit1 受控框，onfocus=activeObject 开保护，
    按键由控件扩展接管统计）。和成都银行同源的问题：脚本在网银窗口还没到系统最前时
    点了密码框，保护/计数开在错误窗口上，用户亲手敲的键一位都收不到——用户反馈
    「密码框无法写入」。现在程序完全不碰密码框，只填卡号/用户名并 bring_to_front。
    """
    try:
        frame = _open_login_form(page)
        if frame is None:
            return False       # 页面上没有登录表单（多半是已登录状态），安静地交给调用方等页面加载完
        user = (creds or {}).get("username") or ""
        if not user:
            return False
        if not _fill_card_number(frame, user):
            log("  自动填写卡号/用户名失败，请手动输入。")
            return False
        try:
            page.bring_to_front()
        except Exception:
            pass
        return True
    except Exception as ex:
        log(f"  自动填写登录信息失败（{type(ex).__name__}），请手动输入。")
        return False


def _quick_login_frame(page):
    """不等待，扫一遍现有 frame 找登录表单（logonentry.jsp 或内嵌 #logonCardNum）。"""
    try:
        for fr in page.frames:
            try:
                if "logonentry.jsp" in fr.url and fr.locator("#logonCardNum").count():
                    return fr
            except Exception:
                pass
        if page.locator("#logonCardNum").count():
            return page.main_frame
    except Exception:
        pass
    return None


def login_form_blank(page) -> bool:
    """登录表单在、但卡号/用户名框是空的（页面刷新/重绘过）→ 可以重新自动填。

    v1.7.8：有探针后 wait_login 不再因为 URL 变了就重填卡号——以前每变一次 URL 就
    再 fill 一遍，会从用户正在输入的密码框里把焦点抢走（「密码框无法写入」的另一半原因）。
    """
    try:
        frame = _quick_login_frame(page)
        if frame is None:
            return False
        box = frame.locator("#logonCardNum").first
        if not box.is_visible():
            return False
        return not (box.input_value(timeout=800) or "").strip()
    except Exception:
        return False


def password_mask_len(page) -> int:
    """密码框里当前显示着几个字符：>0 = 掩码（安全控件在计数）；0 = 空；-1 = 读不到。

    工行密码框是 CFCA 受控的 #safeEdit1：只读长度、不读内容；读不到返回 -1 不报警。
    """
    try:
        frame = _quick_login_frame(page)
        if frame is None:
            return -1
        el = frame.locator("input#safeEdit1").first
        if not el.count():
            return -1
        return len((el.input_value(timeout=800) or "").strip())
    except Exception:
        return -1


def _close_login_ads(page) -> None:
    """登录后工行常会弹广告/提示页（loginopen_ad.jsp 等），顺手关掉。"""
    try:
        for other in list(page.context.pages):
            if other is page:
                continue
            try:
                if URL_KEYWORD in other.url and ("loginopen" in other.url or "_ad.jsp" in other.url):
                    other.close()
            except Exception:
                pass
    except Exception:
        pass


def wait_for_login(page, timeout_s: int = 300, log=print, creds: dict | None = None) -> None:
    if is_logged_in(page):
        return
    if "frame/web/index.html" not in page.url:
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
    if creds and fill_login(page, creds, log):
        log("已自动填好卡号/用户名，请输入登录密码和图形验证码并点“登录”，登录后程序自动继续……")
    else:
        log("请在浏览器里登录工商银行企业网银（卡号/用户名、密码、图形验证码），登录后程序自动继续……")
    try:
        tick_remember(page, log)
    except Exception:
        pass
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if is_logged_in(page):
            page.wait_for_timeout(2000)
            _close_login_ads(page)
            return
        page.wait_for_timeout(1000)
    raise IcbcError("等待登录超时")


# ---------------------------------------------------------------- 页面/菜单
def _content_frame(page):
    """主页面右侧内容 frame（URL 在 /remit/ 或 /servlet/ 下）。"""
    cands = []
    try:
        for fr in page.frames:
            try:
                if "/remit/" in fr.url:
                    cands.append(fr)
            except Exception:
                pass
    except Exception:
        pass
    return cands[-1] if cands else None


def _text_of(frame) -> str:
    try:
        return frame.locator("body").inner_text(timeout=1500)
    except Exception:
        return ""


def _open_menu(page, link_id: str, url_key: str, log=print, timeout: float = 30.0):
    """点左侧菜单（link3=历史明细 / link4=回单查询 / link5=电子对账单），等新内容页加载完成。"""
    _close_login_ads(page)
    left = None
    end = time.time() + 20
    while time.time() < end and left is None:
        for fr in page.frames:
            try:
                if "leftframe.jsp" in fr.url:
                    left = fr
                    break
            except Exception:
                pass
        if left is None:
            page.wait_for_timeout(300)
    if left is None:
        raise IcbcError("找不到左侧菜单（可能登录已失效）")

    # 给旧内容页打个标记，避免目标页 URL 和当前页相同时误以为已经加载完
    old = _content_frame(page)
    if old is not None:
        try:
            old.evaluate("() => { window.__rpaOldPage = 1; }")
        except Exception:
            pass

    link = left.locator(f"a#{link_id}")
    link.wait_for(state="visible", timeout=15000)
    link.click()
    end = time.time() + timeout
    while time.time() < end:
        for fr in page.frames:
            try:
                if url_key in fr.url:
                    try:
                        if not fr.evaluate("() => !window.__rpaOldPage"):
                            continue
                        if fr.evaluate("() => document.readyState") != "complete":
                            continue
                        page.wait_for_timeout(150)
                        return fr
                    except Exception:
                        pass  # 正在导航，上下文切换中
            except Exception:
                pass
        page.wait_for_timeout(250)
    raise IcbcError(f"点击菜单后没进入目标页面（{url_key}）")


def _set_date_range(page, frame, start: date, end: date, log=print) -> None:
    pairs = [
        ("yearname1", f"{start.year:04d}"), ("monthname1", f"{start.month:02d}"), ("dayname1", f"{start.day:02d}"),
        ("yearname2", f"{end.year:04d}"), ("monthname2", f"{end.month:02d}"), ("dayname2", f"{end.day:02d}"),
    ]
    for name, val in pairs:
        sel = frame.locator(f'select[name="{name}"]')
        try:
            sel.first.wait_for(state="attached", timeout=15000)
        except Exception:
            raise IcbcError(f"查询页缺少日期下拉框 {name}")
        try:
            sel.first.select_option(val)
        except Exception as ex:
            raise IcbcError(f"日期框 {name} 设不上 {val}（可能超出银行允许的查询范围）：{str(ex)[:60]}")
        page.wait_for_timeout(80)
    bd = frame.locator('input[name="Begin_date"]').first.input_value()
    ed = frame.locator('input[name="End_date"]').first.input_value()
    if bd != start.strftime("%Y%m%d") or ed != end.strftime("%Y%m%d"):
        raise IcbcError(f"日期没设上：页面起止为 {bd}~{ed}，期望 {start:%Y%m%d}~{end:%Y%m%d}")


def _read_account(frame) -> str:
    try:
        el = frame.locator("input#acc_num")
        if el.count():
            v = (el.first.input_value() or "").strip()
            if re.fullmatch(r"\d{9,}", v):
                return v
    except Exception:
        pass
    text = _text_of(frame)
    m = re.search(r"账号\s*[:：]?\s*(\d{9,})", text)
    if m:
        return m.group(1)
    m = re.search(r"(\d{15,25})", text)
    return m.group(1) if m else "未知账号"


def read_account(page) -> str:
    """对外约定接口：读当前查询页的账号（没有查询页时返回「未知账号」）。"""
    frame = _content_frame(page)
    return _read_account(frame) if frame is not None else "未知账号"


NO_RESULT_MARKS = ("没有满足条件的记录", "没有符合条件的结果", "没有满足条件", "没有符合条件")


def _is_no_result(txt: str) -> bool:
    return any(k in txt for k in NO_RESULT_MARKS)


def _wait_result(page, need_any: tuple[str, ...], desc: str, timeout: float = 30.0):
    """等查询结果页（内容 frame 已从 servlet 返回并完整加载，出现结果表头或“无结果”提示）。"""
    end = time.time() + timeout
    last_txt = ""
    while time.time() < end:
        fr = _content_frame(page)
        if fr is not None and "/servlet/" in fr.url:
            try:
                if fr.evaluate("() => document.readyState") != "complete":
                    page.wait_for_timeout(200)
                    continue
            except Exception:
                page.wait_for_timeout(200)
                continue
            txt = _text_of(fr)
            last_txt = txt
            if _is_no_result(txt) or any(k in txt for k in need_any):
                page.wait_for_timeout(300)     # 留一点渲染/脚本收尾时间，防止只读到半截表格
                return fr, txt
        page.wait_for_timeout(200)
    raise IcbcError(f"等待查询结果超时：{desc}（页面内容：{last_txt[:80]}）")


# ---------------------------------------------------------------- 流水（历史明细 + 电子对账单）
def _download_dirs() -> list[Path]:
    from . import fallback as dlf

    dirs = list(dlf.dirs())
    sys_dl = dlf.system_download_dir()
    if sys_dl not in dirs:
        dirs.append(sys_dl)
    return dirs


def _snapshot_downloads(dl_dirs: list[Path], pattern: str) -> set:
    snap = set()
    for d in dl_dirs:
        try:
            for p in d.glob(pattern):
                try:
                    st = p.stat()
                    snap.add((p.name, st.st_mtime_ns, st.st_size))
                except Exception:
                    pass
        except Exception:
            pass
    return snap


def _wait_download(page, dl_dirs: list[Path], pattern: str, before: set, started: float,
                   validate, log=print, timeout: float = 45.0) -> Path | None:
    """等浏览器把新下载的文件写完并校验格式（Edge 有时先出现 0 字节空壳）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        cands = []
        for d in dl_dirs:
            try:
                for p in d.glob(pattern):
                    try:
                        st = p.stat()
                    except Exception:
                        continue
                    if st.st_size < 20:
                        continue
                    if (p.name, st.st_mtime_ns, st.st_size) in before:
                        continue
                    if st.st_mtime < started - 5:
                        continue
                    cands.append((st.st_mtime, p))
            except Exception:
                continue
        if cands:
            cands.sort()
            cand = cands[-1][1]
            size0 = -1
            for _ in range(20):        # 等浏览器把文件写完
                try:
                    st = cand.stat()
                except Exception:
                    break
                if st.st_size == size0 and st.st_size > 20:
                    break
                size0 = st.st_size
                page.wait_for_timeout(200)
            try:
                if validate(cand):
                    return cand
            except Exception:
                pass
        page.wait_for_timeout(400)
    return None


def _is_dlt_file(p: Path) -> bool:
    try:
        return p.read_bytes()[:24].startswith(b"[HISTORYDETAIL]")
    except Exception:
        return False


def _is_compare_bill_file(p: Path) -> bool:
    try:
        text = p.read_bytes().decode("gb18030", errors="replace")
    except Exception:
        return False
    return "贷方发生额" in text and "余额" in text and "日期" in text


def _download_statement(page, res_frame, out_dir: Path, s: date, e: date, account: str, log=print) -> tuple[Path, list[dict]]:
    """点「下载」拿 historydetail*.dlt，解析成历史明细行并保留原始 .dlt。"""
    dl_dirs = _download_dirs()
    before = _snapshot_downloads(dl_dirs, "historydetail*.dlt")

    link = res_frame.locator("a#download")
    if link.count() == 0:
        raise IcbcError("历史明细查询结果页里找不到「下载」按钮")
    started = time.time()
    try:
        with page.expect_download(timeout=20000) as di:
            link.first.click()
        try:
            log(f"  下载事件：{di.value.suggested_filename}")
        except Exception:
            pass
    except Exception as ex:
        log(f"  没捕获到下载事件（{str(ex)[:50]}），改从下载目录找回")

    found = _wait_download(page, dl_dirs, "historydetail*.dlt", before, started, _is_dlt_file, log)
    if found is None:
        raise IcbcError("点击下载后没有拿到工商银行流水文件（historydetail*.dlt）")

    raw = found.read_bytes()
    rows = icbc_dlt_rows(raw.decode("gb18030", errors="replace"))
    if not rows:
        raise IcbcError("下载到的流水文件里没有交易记录")

    tag = f"{BANK_NAME}_{account}_{s:%Y%m%d}-{e:%Y%m%d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / f"{tag}_原始明细.dlt"
    raw_path.write_bytes(raw)
    csv_path = out_dir / f"{tag}_流水.csv"
    write_icbc_rows_csv(csv_path, rows)
    log(f"  原始明细：{raw_path.name}（{len(rows)} 笔）")
    return csv_path, rows


def _download_compare_bill(page, out_dir: Path, s: date, e: date, account: str, log=print) -> IcbcStatement:
    """从「电子对账单」按同一日期区间下载 CSV（含每笔交易后余额）并解析。"""
    dl_dirs = _download_dirs()
    frame = _open_menu(page, "link5", "e_CompareBill.jsp", log, timeout=90.0)
    _set_date_range(page, frame, s, e, log)
    frame.locator('input[type=radio][name="radiobutton"][value="0"]').first.check()
    sel = frame.locator('select[name="DownloadType"]').first
    sel.wait_for(state="attached", timeout=10000)
    sel.select_option("2")            # 2 = EXCEL格式（.csv）
    page.wait_for_timeout(200)

    before = _snapshot_downloads(dl_dirs, "eCompareBill*.csv")
    started = time.time()
    link = frame.locator('a:has(img[src*="download.gif"])')
    if link.count() == 0:
        raise IcbcError("电子对账单页面找不到「下载」按钮")
    try:
        with page.expect_download(timeout=20000) as di:
            link.first.click()
        try:
            log(f"  对账单下载事件：{di.value.suggested_filename}")
        except Exception:
            pass
    except Exception as ex:
        log(f"  没捕获到对账单下载事件（{str(ex)[:50]}），改从下载目录找回")

    found = _wait_download(page, dl_dirs, "eCompareBill*.csv", before, started,
                           _is_compare_bill_file, log)
    if found is None:
        raise IcbcError("点击下载后没有拿到工商银行电子对账单文件（eCompareBill*.csv）")
    raw = found.read_bytes()
    tag = f"{BANK_NAME}_{account}_{s:%Y%m%d}-{e:%Y%m%d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / f"{tag}_对账单.csv"
    raw_path.write_bytes(raw)
    stmt = parse_icbc_statement_csv(raw_path)
    if stmt.account and account and stmt.account != account:
        raise IcbcError(f"对账单账号 {stmt.account} 与当前查询账号 {account} 不一致")
    log(f"  电子对账单：{raw_path.name}（{len(stmt.rows)} 笔，含交易后余额）")
    return stmt


def _export_statements(page, start: date, end: date, out_root: Path, account_box: list, log=print) -> tuple[list[Path], list[dict]]:
    files: list[Path] = []
    flow_entries: list[dict] = []
    for s, e in split_range(start, end, MAX_MONTHS_PER_QUERY):
        log(f"[{BANK_NAME}] 流水查询 {s:%Y/%m/%d} - {e:%Y/%m/%d}")
        frame = _open_menu(page, "link3", "historydetail.jsp", log)
        account = _read_account(frame)
        if account and account != "未知账号":
            account_box[0] = account
        acct = account_box[0] or account
        _set_date_range(page, frame, s, e, log)
        frame.locator("a#query").first.click()
        res, txt = _wait_result(page, ("借贷标志",), f"历史明细 {s}~{e}")
        if _is_no_result(txt):
            log(f"  账号 {acct}，这段时间没有交易，跳过下载。")
            continue
        out_dir = out_root / BANK_NAME / acct
        csv_path, rows = _download_statement(page, res, out_dir, s, e, acct, log)
        try:
            stmt = _download_compare_bill(page, out_dir, s, e, acct, log)
            stats = merge_icbc_statement(rows, stmt, log)
            if stats["matched"] == stats["total"]:
                log(f"  对账单余额合并：{stats['matched']}/{stats['total']} 笔")
            else:
                log(f"  [警告] 对账单余额仅合并 {stats['matched']}/{stats['total']} 笔，其余余额留空")
        except Exception as ex:
            log(f"  [警告] 电子对账单获取/解析失败，本次余额留空：{str(ex)[:140]}")
        write_icbc_rows_csv(csv_path, rows)
        log(f"  已保存：{csv_path}")
        log(f"  账号 {acct}，流水入档 {len(rows)} 笔")
        files.append(csv_path)
        flow_entries.append({"path": csv_path, "rows": rows})
    return files, flow_entries


# ---------------------------------------------------------------- 回单（回单查询 → 补打 → 弹窗截图）
def _close_receipt_popups(page) -> None:
    try:
        for p in list(page.context.pages):
            if p is page:
                continue
            try:
                if "electricbill1.jsp" in p.url or "electricbill.jsp" in p.url:
                    p.close()
            except Exception:
                pass
    except Exception:
        pass


_RECEIPT_ROWS_JS = r"""() => {
  const t = [...document.querySelectorAll('table.commonTable')].find(t => /回单序列号/.test(t.innerText));
  if (!t) return null;
  const trs = [...t.querySelectorAll('tr')].slice(1);
  return trs.map(tr => [...tr.children].map(td => td.innerText.trim().replace(/\s+/g, ' ')));
}"""


def _read_receipt_rows(frame) -> list[dict]:
    raw = frame.evaluate(_RECEIPT_ROWS_JS) or []
    out = []
    for r in raw:
        if len(r) >= 9 and re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{4}", r[1] or ""):
            out.append({
                "serial": r[1], "account": r[2], "account_name": r[3],
                "cp_account": r[4], "cp_name": r[5],
                "apply_date": r[6], "apply_time": r[7], "reprint": r[8],
            })
    return out


def _query_receipt_page(page, s: date, e: date, log=print) -> list[dict]:
    frame = _open_menu(page, "link4", "queryEbill.jsp", log)
    _set_date_range(page, frame, s, e, log)
    frame.locator('a[href*="verifyit"]').first.click()
    res, txt = _wait_result(page, ("回单序列号",), f"回单查询 {s}~{e}")
    if _is_no_result(txt):
        return []
    return _read_receipt_rows(res)


def _detail_frame(page):
    """当前内容页如果是“回单明细页”，返回该 frame；否则 None（不等待）。"""
    fr = _content_frame(page)
    if fr is not None and "/servlet/" in fr.url:
        try:
            if fr.locator('a[href*="ShowElectricBill"]').count() > 0:
                return fr
        except Exception:
            pass
    return None


def _wait_detail(page, timeout: float = 25.0):
    end = time.time() + timeout
    while time.time() < end:
        fr = _detail_frame(page)
        if fr is not None:
            try:
                if fr.evaluate("() => document.readyState") in ("interactive", "complete"):
                    return fr
            except Exception:
                pass
        page.wait_for_timeout(200)
    cur = _content_frame(page)
    raise IcbcError(f"点击补打后没有进入回单明细页（当前：{(cur.title() if cur else '无内容页')}）")


def _wait_popup(page, timeout: float = 20.0):
    end = time.time() + timeout
    ctx = page.context
    while time.time() < end:
        for p in ctx.pages:
            if p is page:
                continue
            try:
                if not p.is_closed() and "electricbill1.jsp" in p.url:
                    return p
            except Exception:
                pass
        page.wait_for_timeout(200)
    raise IcbcError("点击回单打印图标后没有弹出电子回单窗口")


def _wait_receipt_body(popup, timeout: float = 20.0):
    """等电子回单正文加载出来。只认正文里的“电子回单号码”，不强求 readyState=complete
    （旧页面偶发某个图片/脚本资源卡住会让 readyState 停在 interactive，但正文已经可截）。"""
    end = time.time() + timeout
    while time.time() < end:
        for fr in popup.frames:
            try:
                if "electricbillbody" not in fr.url:
                    continue
                txt = fr.locator("body").inner_text(timeout=800)
                if txt and "电子回单号码" in txt:
                    for _ in range(8):      # 给印章/二维码图片一点加载时间，最多等 1.2s
                        try:
                            if fr.evaluate("() => document.readyState") == "complete":
                                break
                        except Exception:
                            pass
                        popup.wait_for_timeout(150)
                    return fr, txt
            except Exception:
                pass
        popup.wait_for_timeout(200)
    info = []
    try:
        for i, fr in enumerate(popup.frames):
            try:
                state = fr.evaluate("() => document.readyState")
                txt = fr.evaluate("() => (document.body && document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 40)")
                info.append(f"f{i}:{fr.url.split('/')[-1][:42]}:{state}:{txt}")
            except Exception:
                info.append(f"f{i}:读取失败")
    except Exception:
        pass
    raise IcbcError("电子回单窗口里没有加载出回单内容（" + "；".join(info)[:300] + "）")


def _crop_white_sides(png: bytes, pad: int = 28, threshold: int = 12) -> bytes:
    """裁掉回单截图四周（主要是两侧）的大块空白（v1.7.6）。

    回单弹窗宽 1440，正式回单正文只有约 640px 宽、居中显示；整窗截下来左右各有
    近 1/4 纯白，打印时很浪费纸。按「非白像素包围盒」裁到正文，四周留 pad 像素
    （2 倍图下的像素）呼吸边。
    """
    import io

    from PIL import Image, ImageChops

    im = Image.open(io.BytesIO(png)).convert("RGB")
    diff = ImageChops.difference(im, Image.new("RGB", im.size, (255, 255, 255))).convert("L")
    bbox = diff.point(lambda v: 255 if v > threshold else 0).getbbox()
    if not bbox:
        return png
    x0, y0, x1, y1 = bbox
    w, h = im.size
    x0, x1 = max(0, x0 - pad), min(w, x1 + pad)
    y0, y1 = max(0, y0 - pad), min(h, y1 + pad)
    if x1 - x0 < 80 or y1 - y0 < 80:      # 异常结果（几乎没有内容）时宁可不裁
        return png
    buf = io.BytesIO()
    im.crop((x0, y0, x1, y1)).save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _capture_popup(popup, dest: Path) -> None:
    """对回单弹窗做 2 倍高清截图（只截内容+打印按钮区域，并裁掉两侧空白）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    cdp = None
    try:
        cdp = popup.context.new_cdp_session(popup)
        w = int(popup.evaluate("() => window.innerWidth") or 750)
        h = int(popup.evaluate("() => window.innerHeight") or 800)
        clip_h = min(h, RECEIPT_SHOT_HEIGHT)
        shot = cdp.send("Page.captureScreenshot", {
            "format": "png",
            "clip": {"x": 0, "y": 0, "width": w, "height": clip_h, "scale": RECEIPT_SHOT_SCALE},
            "captureBeyondViewport": True,
        })
        data = base64.b64decode(shot["data"])
        try:
            data = _crop_white_sides(data)
        except Exception:
            pass      # 裁剪失败就保存原截图，不影响同步
        dest.write_bytes(data)
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def _parse_receipt_text(txt: str) -> dict:
    out: dict = {}
    m = re.search(r"第\s*(\d+)\s*次补打", txt)
    if m:
        out["reprint"] = int(m.group(1))
    m = re.search(r"[￥¥]\s*(-?)\s*([\d,]+(?:\.\d+)?)\s*元?", txt)
    if m:
        sign = "-" if m.group(1) else ""
        out["amount"] = sign + m.group(2).replace(",", "")
    m = re.search(r"记账日期\s*(\d{4}年\d{1,2}月\d{1,2}日)", txt)
    if m:
        out["book_date"] = m.group(1)
    m = re.search(r"交易流水号\s*[:：]?\s*([0-9A-Za-z-]+)", txt)
    if m:
        out["tx_serial"] = m.group(1)
    m = re.search(r"时间戳\s*[:：]?\s*(\d{4})-(\d{2})-(\d{2})[-.](\d{2})[.:](\d{2})[.:](\d{2})", txt)
    if m:
        out["tx_time"] = f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"
    return out


def _wait_list_again(page, serial: str, timeout: float = 25.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        fr = _content_frame(page)
        if fr is not None and "/servlet/" in fr.url:
            try:
                if fr.evaluate("() => document.readyState") != "complete":
                    page.wait_for_timeout(200)
                    continue
                has_table = fr.evaluate("""() => [...document.querySelectorAll('table.commonTable')]
                    .some(t => /回单序列号/.test(t.innerText))""")
                if has_table and fr.locator(f'a[href*="{serial}"]').count() > 0:
                    page.wait_for_timeout(250)
                    return
            except Exception:
                pass
        page.wait_for_timeout(200)
    raise IcbcError(f"返回回单列表超时（{serial}）")


MANIFEST_COLS = ["序号", "文件名", "回单序列号", "交易流水号", "交易时间", "回单申请日期", "回单申请时间",
                 "补打次数", "本次补打次数", "金额", "记账日期", "对方账号", "对方户名", "截图时间"]


def _write_manifest(info: dict) -> Path | None:
    if not info.get("manifest"):
        return None
    out_dir = Path(info["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    mpath = out_dir / f"{BANK_NAME}_{info['account']}_{info['start']:%Y%m%d}-{info['end']:%Y%m%d}_回单清单.csv"
    tmp = mpath.with_name(mpath.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=MANIFEST_COLS)
        w.writeheader()
        w.writerows(info["manifest"])
    tmp.replace(mpath)
    return mpath


def _process_receipt_rows(page, rows: list[dict], info: dict, log=print, report=None) -> None:
    existing = info.get("existing") or {}
    for row in rows:
        serial = row["serial"]
        t0 = time.time()
        info["seq"] += 1
        seq = info["seq"]
        log(f"  回单 {seq}：{serial}（{row['apply_date']} {row['apply_time']}，{row.get('cp_name') or '—'}）")
        # v1.8.1：同步 RPA 的增量跳过逻辑——系统里已经入过库的回单不再点「补打」重复截图
        # （重复补打还会让工行页面上的补打次数一直往上涨）；旧回单的流水号/时间/金额元数据
        # 继续参与流水 CSV 的交易流水号回填。
        prev = existing.get(serial)
        if prev is not None:
            info.setdefault("skipped", []).append(serial)
            info.setdefault("reused", []).append(prev)
            log(f"    系统已有该回单，跳过补打/截图（已跳过 {len(info['skipped'])} 张）")
            if report is not None:
                report("receipts", "running", f"已有回单跳过 {len(info['skipped'])} 张（{serial}）")
            continue

        def _expired_msg() -> str:
            return "工商银行登录会话已过期，需要重新登录后再获取"

        # 1) 点「补打」进入回单明细页（偶发慢/点击无效时重试）
        detail = None
        for attempt in range(1, 4):
            detail = _detail_frame(page)
            if detail is not None:
                break
            fr = _content_frame(page)
            link = None
            if fr is not None and "/servlet/" in fr.url:
                link = fr.locator(f'a[href*="on_sub"][href*="{serial}"]')
                if link.count() == 0:
                    link = fr.locator(f'a[href*="{serial}"]')
                if link.count() == 0:
                    link = None
            if link is None:
                if not is_logged_in(page):
                    raise IcbcError(_expired_msg())
                page.wait_for_timeout(800)
                continue
            try:
                link.first.click(timeout=15000)
            except Exception as ex:
                log(f"    点击补打异常，重试 {attempt}/3：{str(ex)[:80]}")
            try:
                detail = _wait_detail(page, timeout=20)
                break
            except IcbcError as ex:
                detail = None
                if not is_logged_in(page):
                    raise IcbcError(_expired_msg()) from ex
                if attempt >= 3:
                    raise IcbcError(f"进入回单明细页失败（{serial}）：{ex}") from ex
                log(f"    回单明细页加载慢，重试 {attempt}/3：{str(ex)[:90]}")
                page.wait_for_timeout(1200)
        if detail is None:
            raise IcbcError(f"点击补打后没有进入回单明细页（{serial}）")

        # 2) 点打印图标弹正式回单 → 等正文 → 高清截图；任何一步失败都关弹窗重试（明细页还在）
        fname = f"{BANK_NAME}_{info['account']}_{info['start']:%Y%m%d}-{info['end']:%Y%m%d}_回单_{seq:03d}_{serial}.png"
        dest = info["out_dir"] / fname
        txt = ""
        ok = False
        st: dict[str, float] = {}
        for attempt in range(1, 4):
            popup = None
            try:
                detail = _detail_frame(page)
                if detail is None:
                    if not is_logged_in(page):
                        raise IcbcError(_expired_msg())
                    detail = _wait_detail(page, timeout=5)
                show = detail.locator('a[href*="ShowElectricBill"]').first
                show.wait_for(state="visible", timeout=10000)
                t1 = time.time()
                show.click(timeout=15000)
                st["点打印"] = time.time() - t1
                t1 = time.time()
                popup = _wait_popup(page, timeout=20)
                st["等弹窗"] = time.time() - t1
                t1 = time.time()
                _body, txt = _wait_receipt_body(popup, timeout=20)
                st["等正文"] = time.time() - t1
                popup.wait_for_timeout(450)      # 等二维码/印章图片渲染
                t1 = time.time()
                _capture_popup(popup, dest)
                st["截图"] = time.time() - t1
                ok = True
                try:
                    popup.close()
                except Exception:
                    pass
                break
            except Exception as ex:
                if popup is not None:
                    try:
                        popup.close()
                    except Exception:
                        pass
                _close_receipt_popups(page)
                if not is_logged_in(page):
                    raise IcbcError(_expired_msg()) from ex
                if attempt >= 3:
                    raise IcbcError(f"回单截图失败（{serial}）：{ex}") from ex
                log(f"    回单窗口打开/截图异常，重试 {attempt}/3：{str(ex)[:110]}")
                page.wait_for_timeout(1500)
        if not ok:
            raise IcbcError(f"回单截图失败（{serial}）")

        meta = _parse_receipt_text(txt)
        info["manifest"].append({
            "序号": seq,
            "文件名": fname,
            "回单序列号": serial,
            "交易流水号": meta.get("tx_serial", ""),
            "交易时间": meta.get("tx_time", ""),
            "回单申请日期": row.get("apply_date", ""),
            "回单申请时间": row.get("apply_time", ""),
            "补打次数": row.get("reprint", ""),
            "本次补打次数": meta.get("reprint", ""),
            "金额": meta.get("amount", ""),
            "记账日期": meta.get("book_date", ""),
            "对方账号": row.get("cp_account", ""),
            "对方户名": row.get("cp_name", ""),
            "截图时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        info["files"].append(dest)
        cost = time.time() - t0
        extra = ""
        if cost > 8 and st:
            extra = "；耗时：" + "、".join(f"{k} {v:.0f}s" for k, v in st.items() if v >= 0.8)
        log(f"    ✓ 已截图：{fname}（{dest.stat().st_size // 1024} KB，{cost:.1f}s{extra}）")
        if report is not None:
            report("receipts", "running", f"已获取回单 {seq} 张（{serial}）")

        # 3) 返回回单列表，继续下一张
        fr = _content_frame(page)
        if fr is None:
            raise IcbcError("回单明细页消失了")
        back = fr.locator('a[href*="history.go(-1)"]')
        if back.count() == 0:
            raise IcbcError(f"回单明细页找不到返回按钮（{serial}）")
        back.first.click()
        _wait_list_again(page, serial)


def _process_rows_with_paging(page, rows: list[dict], info: dict, log=print, report=None) -> None:
    """处理当前列表页的回单；单日回单超过一页时继续翻页（最多 2 页 = 40 条）。"""
    seen = {r["serial"] for r in rows}
    cur = rows
    while cur:
        _process_receipt_rows(page, cur, info, log, report)
        fr = _content_frame(page)
        nxt = fr.locator('a[href*="onNextPage"]')
        if nxt.count() == 0:
            break
        pos_raw = fr.locator('input[name="Begin_pos"]').first.input_value()
        if int(pos_raw or "0") >= RECEIPT_CAP - RECEIPT_PAGE_SIZE:
            log(f"  注意：该日回单数达到银行页面翻页上限（{RECEIPT_CAP} 条），可能有回单未展示")
            break
        nxt.first.click()
        new = None
        end = time.time() + 20
        while time.time() < end:
            fr = _content_frame(page)
            try:
                rr = _read_receipt_rows(fr)
            except Exception:
                rr = None
            if rr and rr[0]["serial"] not in seen:
                new = rr
                break
            page.wait_for_timeout(300)
        if not new:
            raise IcbcError("回单查询翻页失败")
        seen.update(r["serial"] for r in new)
        cur = new


def _collect_receipts(page, s: date, e: date, info: dict, log=print, report=None) -> None:
    rows = _query_receipt_page(page, s, e, log)
    if not rows:
        log(f"  回单 {s:%Y/%m/%d}-{e:%Y/%m/%d}：没有回单")
        return
    if info["account"] in ("", "未知账号") and rows[0].get("account"):
        info["account"] = rows[0]["account"]
    if len(rows) >= RECEIPT_PAGE_SIZE and s < e:
        mid = s + timedelta(days=(e - s).days // 2)
        log(f"  回单 {s:%Y/%m/%d}-{e:%Y/%m/%d} 查到 {len(rows)} 条（满一页，可能还有更多），拆成两段分别查")
        _collect_receipts(page, s, mid, info, log, report)
        _collect_receipts(page, mid + timedelta(days=1), e, info, log, report)
        return
    log(f"  回单 {s:%Y/%m/%d}-{e:%Y/%m/%d}：{len(rows)} 条")
    if report is not None:
        report("receipts", "running", f"查询到 {len(rows)} 条回单，开始逐张截图")
    _process_rows_with_paging(page, rows, info, log, report)


# ---------------------------------------------------------------- 入口
def _apply_receipt_serials(entries: list[dict], manifest: list[dict], log=print) -> dict:
    """把回单里提取的交易流水号回填进本次流水 CSV（按回单时间戳精确匹配）。"""
    summary = {"total": 0, "matched": 0, "missing": 0, "duplicates": []}
    for ent in entries:
        stats = merge_icbc_receipt_serials(ent["rows"], manifest, log)
        summary["total"] += stats["total"]
        summary["matched"] += stats["matched"]
        summary["missing"] += stats["missing"]
        summary["duplicates"].extend(stats["duplicates"])
        if stats["matched"]:
            write_icbc_rows_csv(ent["path"], ent["rows"])
    if summary["total"]:
        msg = f"  回单交易流水号合并：{summary['matched']}/{summary['total']} 笔"
        if summary["missing"]:
            msg += f"，{summary['missing']} 笔无回单流水号（保留空）"
        log(msg)
        if summary["missing"]:
            log("  提示：回单查询只列出已生成过的回单；未生成过的回单需先在「历史明细」"
                "该笔行末点「回单」生成（回单生成日期记当天），之后再同步即可补上。")
        if summary["duplicates"]:
            log(f"  [警告] 回单交易流水号出现重复：{len(summary['duplicates'])} 组")
    return summary


def export_range(page, start: date, end: date, out_root: Path, log=print, progress=None,
                 existing_receipts: dict[str, dict] | None = None, stats: dict | None = None) -> list[Path]:
    """导出一段日期：历史明细 + 电子对账单（补余额）+ 回单截图，合并后保存标准流水 CSV。

    existing_receipts: 系统 bank_receipts 里已有的回单（回单序列号 -> 清单行），已存在的
    回单跳过补打/截图；stats 可选，回填本次新截图/跳过的数量。
    """
    report = progress or (lambda *args, **kwargs: None)
    end = min(end, datetime.now(CHINA_TIME).date())   # 用北京时间：本机时钟跑偏时不会多查一天
    if start > end:
        raise IcbcError(f"开始日期 {start} 晚于结束日期 {end}")
    for _ in range(10):
        if is_logged_in(page):
            break
        page.wait_for_timeout(300)
    if not is_logged_in(page):
        raise IcbcError("工商银行未登录或登录会话已过期，请重新登录后再获取")
    _close_receipt_popups(page)

    account_box = [""]
    report("statements", "running", f"查询 {start:%m-%d} 至 {end:%m-%d}")
    files, flow_entries = _export_statements(page, start, end, out_root, account_box, log)
    account = account_box[0] or "未知账号"
    out_dir = out_root / BANK_NAME / account
    report("statements", "done", f"已下载 {len(files)} 份流水")

    log(f"[{BANK_NAME}] 回单查询截图 {start:%Y/%m/%d} - {end:%Y/%m/%d}")
    report("receipts", "running", "正在查询回单列表…")
    info = {"account": account, "start": start, "end": end, "out_dir": out_dir,
            "seq": 0, "files": [], "manifest": [], "existing": existing_receipts or {},
            "reused": [], "skipped": []}
    _collect_receipts(page, start, end, info, log, report)

    _write_manifest(info)      # 清单留在临时目录随 out_root 清理，界面只列真正要导入的文件
    # 新截图 + 系统已有回单的元数据一起参与交易流水号回填（已有回单不再重复补打）
    _apply_receipt_serials(flow_entries, info["manifest"] + info["reused"], log)

    skipped_n = len(info["skipped"])
    if stats is not None:
        stats["new_receipts"] = len(info["files"])
        stats["skipped_receipts"] = skipped_n
    msg = f"[{BANK_NAME}] 本次完成：流水文件 {len(files)} 个，新截图回单 {len(info['files'])} 张"
    if skipped_n:
        msg += f"，系统已有回单 {skipped_n} 张已跳过（不重复补打）"
    log(msg)
    detail = f"新截图 {len(info['files'])} 张" if info["files"] else "没有新回单"
    if skipped_n:
        detail += f"，已有 {skipped_n} 张跳过"
    report("receipts", "done", detail if (info["files"] or skipped_n) else "没有回单")
    return files + info["files"]