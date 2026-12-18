"""Recognize payment milestones with their original clauses and explicit dates."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import re
import unicodedata

from .contract_document_fields import number


STAGE = (
    r'首期款|首付款|首款|预付款(?!保函)|到货款|交货款|发货款|最终验收款|验收款|安装款|调试款|'
    r'第[一二三四五六七八九十\d]+(?:次|期|阶段)(?:付款|支付|款项|款)?|进度款|结算款|尾款|质保金|质量保证金'
)
STAGE_HEADER = re.compile(
    rf'(?:^|[。;；])\s*(?:第[一二三四五六七八九十\d]+条\s*|[（(]?[一二三四五六七八九十\d]+[)）.、．]\s*)?({STAGE})'
    r'\s*(?=[:：、,，]|\(|为|占|于|应|须|支付|货到|验收|合同|人民币|\d)', re.MULTILINE
)
FULL_DATE = r'(20\d{2})[\s_]*[年./-][\s_]*(\d{1,2})[\s_]*[月./-][\s_]*(\d{1,2})(?!\d)[\s_]*日?'
PAYMENT = r'(?:支付|预付|付清|应付(?!款)|金额为)'
RATIO = r'(\d{1,3}(?:\.\d+)?)\s*%'


def _payment_name(clause, fallback='合同款'):
    """Name prose-style payment clauses from their conditions."""
    compact = re.sub(r'\s+', '', clause)
    explicit = re.search(r'第[一二三四五六七八九十百\d]+(?:次|期|阶段)(?:付款|支付|款项|款)', compact)
    if explicit:
        return explicit[0]
    if re.search(r'合同签[订定]后', compact) and re.search(r'预付款', compact):
        return '预付款'
    if re.search(r'首付款', compact):
        return '首付款'
    if re.search(r'首款', compact):
        return '首款'
    if re.search(r'质保金|质量保证金', compact):
        return '质保金'
    if re.search(r'到货款|货到|设备到货|至蜡蹋', compact):
        return '到货款'
    if re.search(r'发货款|发货前', compact):
        return '发货款'
    if re.search(r'预付款|预付|首付款|首款|合同签订后|合同签定后', compact):
        return '预付款'
    if re.search(r'验收款|验收后|验收合格', compact):
        return '验收款'
    return fallback


def _normalise_payment_text(text):
    """Normalise common PDF/OCR variants without changing the source clause meaning."""
    # NFKC converts the OCR enclosed glyph "⒛" to "20." before ordinary
    # replacements run, so fix this known OCR variant first.
    text = str(text or '').replace('⒛', '30')
    text = unicodedata.normalize('NFKC', text)
    text = text.replace('台同', '合同').replace('含同', '合同').replace('含同', '合同')
    text = text.replace('`', '').replace('′', "'")
    text = text.replace('．', '.').replace('。00元', '.00元')
    text = re.sub(r'(?<=\d)\s+(?=[,，]\s*\d)', '', text)
    text = re.sub(r'(?<=[,，])\s+(?=\d)', '', text)
    return text


def _payment_section(text):
    """Return the likely settlement section and whether a heading was found."""
    heading = re.search(
        r'(?m)^[^\n]{0,100}?(?:付款方式|结算方式(?:及期限)?|付款计划|付款条款|支付)(?:\s*(?:及期限|方式|计划|条款))?\s*[:：]?',
        text,
    )
    if not heading:
        return text, False
    section = text[heading.end():]
    stop_pattern = r'第[一二三四五六七八九十百\d]+条|[一二三四五六七八九十百]+、'
    if re.match(r'\s*\d+[.、)]', heading.group(0)):
        stop_pattern += r'|\d+[.、)]'
    following = re.search(rf'(?m)^\s*(?:{stop_pattern})|(?<!\w)第[一二三四五六七八九十百\d]+条(?=\s|[:：])', section)
    if following:
        section = section[:following.start()]
    return section, True


def _payment_chunks(section):
    """Split prose payment clauses while retaining enough context for naming."""
    flat = re.sub(r'\s+', '', section)
    split_before = (
        r'(?<!\d)(?=\d+[.、)](?!\d))|'
        r'(?=合同签[订定]后)|(?=发货前)|(?=发货后)|(?=到货后)|(?=货到)|'
        r'(?=验收后)|(?=质保期满)|(?=剩余(?:款项|款|金额)?[¥￥]?\d)|'
        r'(?=第[一二三四五六七八九十百\d]+(?:次|期|阶段)(?:付款|支付|款项|款))|'
        r'(?=质保金|质量保证金)'
    )
    chunks = re.split(split_before, flat)
    merged = []
    pending = ''
    for chunk in chunks:
        clean = chunk.strip(' \t\r\n:：、,，;；')
        if not clean:
            continue
        if re.fullmatch(r'第[一二三四五六七八九十百\d]+(?:次|期|阶段)(?:付款|支付|款项|款)', clean):
            pending = clean
            continue
        if pending:
            clean = pending + clean
            pending = ''
        if (re.match(r'质保金|质量保证金|质保期满', clean) and merged
                and re.search(r'(?:作为|合同金额|剩余[¥￥]?\d|质保金)', merged[-1])):
            merged[-1] += clean
        else:
            merged.append(clean)
    if pending:
        merged.append(pending)
    return merged


def _amount_matches(clause):
    pattern = (
        r'(?:人民币)?[¥￥]?\s*'
        r'(\d[\d,，\' ]*(?:[.。]\d{1,4})?)\s*(万元|万|元)'
        # 「4.5元/平方米」「3825元/月」是单价，不是某一期的应付金额。
        r'(?!\s*/\s*(?:平|㎡|m|M|人|台|套|月|年|天|日|次|度))'
    )
    matches = []
    for found in re.finditer(pattern, clause):
        raw = re.sub(r'[\s,，\'`]', '', found[1]).replace('。', '.')
        amount = number(raw)
        if amount is None:
            continue
        if found[2] in {'万元', '万'}:
            amount *= 10000
        matches.append((found, amount))
    return matches


INSTALLMENT_ROW = re.compile(r'^(?:第[一二三四五六七八九十百\d]+(?:期|次|笔|阶段)|[（(]?\d+[)）.、]\s*期)$')
DATE_CELL = re.compile(r'(20\d{2})[\s_]*[.年/-][\s_]*(\d{1,2})[\s_]*[.月/-][\s_]*(\d{1,2})(?!\d)[\s_]*日?')


def _cell_money(cell):
    value = re.sub(r'[\s,，¥￥]', '', cell or '').removesuffix('元')
    if not re.fullmatch(r'\d+(?:\.\d{1,4})?', value):
        return None
    amount = number(value)
    return amount if amount and 0 < amount < 1e14 else None


def installment_rows(text):
    """期数表（`第一期 8.5 450 2027.1.1 22950 否`）逐行取期次、金额、付款日。

    列顺序各合同不一，故不按表头定位：有日期取日期右侧首个金额，无日期取行内最后一个金额。
    """
    rows = []
    for line in str(text or '').splitlines():
        cells = [cell.strip() for cell in line.split('\t')]
        if len(cells) < 3 or not INSTALLMENT_ROW.match(cells[0]):
            continue
        name = re.sub(r'\s+', '', cells[0])
        date_index, due = None, ''
        for index, cell in enumerate(cells):
            found = DATE_CELL.fullmatch(cell)
            if found:
                try:
                    due = date(*map(int, found.groups())).isoformat()
                except ValueError:
                    due = ''
                date_index = index
                break
        amount = None
        if date_index is not None:
            for cell in cells[date_index + 1:]:
                amount = _cell_money(cell)
                if amount is not None:
                    break
        if amount is None:
            for cell in reversed(cells[1:]):
                amount = _cell_money(cell)
                if amount is not None:
                    break
        if amount is None:
            continue
        rows.append(dict(name=name, amount=float(amount), ratio=None, due_date=due, source=line[:1200]))
    return rows


FEE_HEADING = re.compile(r'(?m)^\s*[（(]([一二三四五六七八九十百\d]+)[）)]\s*([^\n\t，。；:：]{1,12})\s*$')
FEE_CYCLE = re.compile(r'每\s*[\[【]?(\d{1,2})[\]】]?\s*个月\s*(?:为|是)?\s*(?:一个)?\s*(?:支付|付款|结算)\s*周期')
FEE_AMOUNT = re.compile(r'每(?:个)?\s*周期\s*(?:应|需)?\s*支付\s*[\[【]?([\d,，.]+)[\]】]?\s*元')
FEE_DATE = (r'[\[【]?(20\d{2})\s*[\]】]?[\s_]*[年./-][\s_]*[\[【]?(\d{1,2})\s*[\]】]?[\s_]*[月./-]'
            r'[\s_]*[\[【]?(\d{1,2})\s*[\]】]?[\s_]*日?')


def _fee_sections(text):
    """按「（一）租金」「（二）物业费」这类小标题切段，返回 [(标题, 段正文)]。"""
    marks = list(FEE_HEADING.finditer(text))
    sections = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        sections.append((mark[2].strip(), text[mark.end():end]))
    return sections


def _add_months(start, months):
    month = start.month - 1 + months
    year, month = start.year + month // 12, month % 12 + 1
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return date(year, month, min(start.day, days[month - 1]))


def _add_workdays(start, days):
    current = start
    while days > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days -= 1
    return current


DEPOSIT_AMOUNT = re.compile(
    r'(?:租赁保证金|履约保证金|装修保证金|保证金|押金)'
    r'[^。；\n]{0,40}?(?:人民币|金额为|为|[:：])\s*[\[【]?([\d,，.]+)[\]】]?\s*元')
DEPOSIT_DUE = re.compile(r'签订(?:之|后)?\s*[\[【]?(\d{1,2})[\]】]?\s*个?\s*工作日')


def deposit_plan(text, sign_date=None):
    """可退担保（租赁/履约保证金、押金）单独成节点：不计入合同额，体检不参与「合同额=Σ节点额」。

    质量保证金/质保金属价款、定金抵作价款，都不在此列。
    """
    found = DEPOSIT_AMOUNT.search(text or '')
    if not found or re.search(r'质量保证金|质保金|定金', found[0]):
        return []
    value = number(re.sub(r'[,，]', '', found[1]))
    if not value or not 0 < value < 1e14:
        return []
    due = ''
    workdays = DEPOSIT_DUE.search(text or '')
    if workdays and sign_date:
        try:
            due = _add_workdays(date.fromisoformat(sign_date), int(workdays[1])).isoformat()
        except ValueError:
            due = ''
    return [dict(name='保证金', amount=float(value), ratio=None, due_date=due,
                 source='保证金条款：' + re.sub(r'\s+', '', found[0])[:300])]


def recurring_fee_plan(text, period_start=None, period_end=None):
    """周期性费用（物业费等）：「每 6 个月为一个支付周期 … 每个周期支付 3600 元」→ 按期生成节点。

    期数 = 合同期间月数 / 周期月数；起始日优先取条款里的「计费日自…起算」，否则取合同期间起点。
    """
    try:
        start, end = date.fromisoformat(period_start or ''), date.fromisoformat(period_end or '')
    except ValueError:
        return []
    if start > end:
        return []
    total_months = (end.year - start.year) * 12 + end.month - start.month + 1
    rows = []
    for title, body in _fee_sections(text):
        cycle, amount = FEE_CYCLE.search(body), FEE_AMOUNT.search(body)
        if not cycle or not amount:
            continue
        months = int(cycle[1])
        value = number(re.sub(r'[,，]', '', amount[1]))
        if not 1 <= months <= 60 or not value or not 0 < value < 1e14:
            continue
        count = total_months // months
        if count < 1:
            continue
        begin = start
        found = re.search(r'(?:计费日|起算日|计费起始日?)\s*(?:自|从)?\s*' + FEE_DATE, body)
        if found:
            try:
                begin = date(*map(int, found.groups()))
            except ValueError:
                begin = start
        for index in range(min(count, 30)):
            due = _add_months(begin, index * months)
            if due > end:
                break
            rows.append(dict(name=f'{title}第{index + 1}期', amount=float(value), ratio=None,
                             due_date=due.isoformat(), source=f'{title}：' + re.sub(r'\s+', '', body)[:300]))
    return rows


def _payment_ratio(clause):
    """Choose the ratio tied to payment, ignoring invoice-only ratios."""
    payment = r'(?:支付|预付|付清|应付(?!款)|付款)'
    ratio = r'(\d{1,3}(?:\.\d+)?)\s*%'
    candidates = []
    for found in re.finditer(rf'{payment}[^。！？；;]{{0,60}}?{ratio}', clause):
        candidates.append((found, Decimal(found[1])))
    for found in re.finditer(rf'(?:合同(?:总?金额|价款|价)|合同总额|合同款)的?{ratio}[^。！？；;]{{0,30}}?(?:预付款|首付款|尾款|质保金|{payment})', clause):
        candidates.append((found, Decimal(found[1])))
    if candidates:
        return candidates[0][1], candidates[0][0]
    found = re.search(ratio, clause)
    return (Decimal(found[1]), found) if found else (None, None)


def extract_payment_plan(text, total_amount, period_start=None, period_end=None, sign_date=None):
    text = _normalise_payment_text(text)
    fee_plan = recurring_fee_plan(text, period_start, period_end)
    deposit = deposit_plan(text, sign_date)
    table_plan = installment_rows(text)
    if len(table_plan) >= 2:
        # 表格已把期次/日期/金额列清楚，优于按散文条款猜测；周期费与保证金另按条款补齐。
        return (table_plan + fee_plan + deposit)[:30]
    section, has_heading = _payment_section(text)
    section = re.sub(r'(?m)^\s*[-—]\s*\d+\s*[-—]\s*$', '', section)
    chunks = _payment_chunks(section)
    total = Decimal(str(total_amount)) if total_amount else None
    plan, previous_ratio = [], Decimal(0)
    for raw in chunks:
        clause = re.split(r'预付款保函[:：]|履约(?:保函|担保)[:：]|(?:甲|乙)方的银行账户|开户行|备件及工具', raw, maxsplit=1)[0]
        clause = clause.strip(' \t\n:：、,，;；')
        compact = re.sub(r'\s+', '', clause)
        if not compact or re.search(r'违约金|支付利息', compact) and not re.search(r'合同(?:总?金额|价款|价)的?\d+%', compact):
            continue
        amounts = _amount_matches(compact)
        ratio, ratio_match = _payment_ratio(compact)
        payment_signal = re.search(r'支付|预付|付清|应付(?!款)|付款|剩余(?:款项|款|金额)', compact)
        ratio_tied_to_payment = re.search(r'(?:支付|预付|付清|应付(?!款)|付款)[^。！？；;]{0,60}\d{1,3}(?:\.\d+)?\s*%', compact)
        if (re.search(r'(?:提供|开具).*发票', compact) and ratio is not None
                and not ratio_tied_to_payment and '剩余' not in compact):
            continue
        if not payment_signal and not amounts and ratio is None:
            continue
        name = _payment_name(clause)
        explicit_stage = re.search(
            r'首付款|首款|预付款|发货款|到货款|交货款|验收款|进度款|结算款|尾款|质保金|质量保证金|至蜡蹋|'
            r'第[一二三四五六七八九十百\d]+(?:次|期|阶段)(?:付款|支付|款项|款)', compact
        )
        if not payment_signal and not explicit_stage:
            continue
        if '保函' in compact and not payment_signal:
            continue
        if name == '质量保证金':
            name = '质保金'
        if not has_heading and not payment_signal and not ratio_match:
            continue
        # Prefer an amount close to a payment verb, then the final amount in the clause.
        money = None
        if amounts:
            with_signal = [item for item in amounts if re.search(r'(?:支付|预付|付清|应付|剩余)', compact[max(0, item[0].start() - 12):item[0].start()])]
            money = (with_signal or amounts)[-1][1]
        amount = money
        if ratio is not None and re.search(r'支付至|付清至', compact):
            ratio -= previous_ratio
        if ratio is not None and not 0 < ratio <= 100:
            ratio = None
        if ratio is not None:
            previous_ratio += ratio
        if amount is None and ratio is not None and total is not None:
            amount = (total * ratio / 100).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        if amount is None and re.search(r'剩余(?:款项|款|金额)', compact) and total is not None:
            remaining = total - sum(Decimal(str(row['amount'])) for row in plan if row['amount'] is not None)
            if remaining > 0:
                amount = remaining.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        dates = set()
        for found in re.finditer(
            rf'(?:付款日期|支付日期|到期日|付款日)[为:：]?{FULL_DATE}|(?:不迟于|最迟于|于|在){FULL_DATE}(?:前|之前|支付|付清|付款)',
            compact,
        ):
            try:
                dates.add(date(*map(int, (part for part in found.groups() if part))).isoformat())
            except ValueError:
                pass
        due_date = next(iter(dates)) if len(dates) == 1 else ''
        if amount is None and ratio is None and not due_date:
            continue
        duplicate = any(row['name'] == name and row['amount'] == (float(amount) if amount is not None else None)
                        and row['ratio'] == (float(ratio) if ratio is not None else None) for row in plan)
        if duplicate:
            continue
        plan.append(dict(name=name, amount=float(amount) if amount is not None else None,
                         ratio=float(ratio) if ratio is not None else None, due_date=due_date, source=clause[:1200]))
    # Reconcile rounding cents when the contract specifies a complete percentage schedule.
    if total is not None and plan and all(row['ratio'] is not None and row['amount'] is not None for row in plan):
        if sum(Decimal(str(row['ratio'])) for row in plan) == 100:
            delta = total - sum(Decimal(str(row['amount'])) for row in plan)
            if abs(delta) <= Decimal('.01') * len(plan) and delta:
                plan[-1]['amount'] = round(plan[-1]['amount'] + float(delta), 2)
    if deposit:
        # 散文路径常把「支付…保证金 3825 元」当成一期合同款，同额条目剔除后再补保证金节点。
        plan = [row for row in plan if not (row['name'] == '合同款'
                                            and row['amount'] is not None
                                            and abs(row['amount'] - deposit[0]['amount']) < 0.01)]
        plan += deposit
    return plan[:30]
