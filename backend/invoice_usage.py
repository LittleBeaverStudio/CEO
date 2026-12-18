"""Import the tax platform's 用途确认信息 and derive certification views."""
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path

from . import invoice_fields as fields


def identity(digital, code, number):
    digital, code, number = map(fields.clean_text, (digital, code, number))
    if digital:
        return 'D:' + digital
    if code and number:
        return f'C:{code}:{number}'
    if len(number) == 20 and number.isdigit():
        return 'D:' + number
    return ''


def ledger_identity(row):
    return identity(row.get('digital_invoice_number'), row.get('invoice_code'),
                    row.get('invoice_number') or row.get('inv_no'))


def usage_index(conn, company_id):
    by_invoice = defaultdict(list)
    for row in conn.execute('SELECT * FROM invoice_usage_records WHERE company_id=? ORDER BY period,confirm_date', (company_id,)):
        by_invoice[row['match_key']].append(dict(row))
    return by_invoice


def decorate(row, index):
    if row['kind'] != 'receive' or '作废' in str(row.get('status', '')):
        return
    records = index.get(ledger_identity(row))
    if records:
        row.update(usage_status='已勾选', usage_period=records[-1]['period'],
                   confirm_date=records[-1]['confirm_date'], deduct_tax=round(sum(r['deduct_tax'] for r in records), 2))
    elif '专用发票' in str(row.get('invoice_type', '')) and not row.get('usage_status'):
        row['usage_status'] = '未勾选'


def read_usage_workbook(path):
    from . import bank_parsers as sheets

    read = sheets.read_sheets_xls if Path(path).suffix.lower() == '.xls' else sheets.read_sheets_xlsx
    all_sheets = read(path)
    def headers_for(*keys):
        return {fields.normalize_header(label) for key in keys for label in
                (fields.FIELD_ALIASES[key], *fields.FIELD_ALIAS_OPTIONS.get(key, []))}

    number_headers = headers_for('digital_invoice_number', 'invoice_number')
    status_headers = headers_for('usage_status')
    body, pos = [], None
    ordered = sorted(all_sheets, key=lambda item: 0 if fields.normalize_header(item[0]) == '发票' else 1)
    for name, rows in ordered:
        for i, row in enumerate(rows[:15]):
            labels = {fields.normalize_header(v) for v in row}
            if status_headers & labels and number_headers & labels:
                body, pos = rows, i
                break
        if pos is not None:
            break
        if fields.normalize_header(name) == '发票':
            cells = [fields.clean_text(value) for row in rows for value in row if fields.clean_text(value)]
            if cells == ['发票清单']:
                return {}, None
    if pos is None:
        names = '、'.join(name for name, _ in all_sheets) or '（空文件）'
        raise ValueError(f'请上传电子税务局导出的「用途确认信息」：未找到同时含「勾选状态」与发票号码列的表头行。文件实际工作表：{names}')
    meta = {}
    for row in body[:pos]:
        for label, value in zip(row, row[1:]):
            if fields.clean_text(label).rstrip('：:') in ('税款所属期', '纳税人识别号', '纳税人名称'):
                meta[fields.clean_text(label).rstrip('：:')] = fields.clean_text(value)
    headers = [fields.clean_text(v) for v in body[pos]]
    return meta, [fields.row_to_dict(headers, row) for row in body[pos+1:]]


def import_certified(db_path, path, company_id, filename, target_batch=None, *, workbook=None):
    from .importer import replace_batch, _finish_batch, normalize_counterparty, split_tax_ids
    import json

    meta, rows = workbook if workbook is not None else read_usage_workbook(path)
    if rows is None:
        if target_batch:
            raise ValueError('空用途确认文件缺少税款所属期，无法更新原批次')
        return dict(empty=True, inserted=0, duplicated=0, updated=0, unmatched=0, warnings=[])
    period = re.sub(r'[\s\-/年月.]', '', meta.get('税款所属期', ''))
    if not re.fullmatch(r'\d{4}(0[1-9]|1[0-2])', period):
        raise ValueError(f'未识别到税款所属期（YYYYMM），当前取值：{meta.get("税款所属期") or "空"}')
    records, skipped = {}, 0
    for raw in rows:
        get = lambda field: fields.get_field(raw, field)
        if not any(fields.clean_text(v) for v in raw.values()) or '合计' in fields.clean_text(get('seq')):
            continue
        key = identity(get('digital_invoice_number'), get('invoice_code'), get('invoice_number'))
        status = fields.clean_text(get('usage_status'))
        if not key or status.startswith(('未', '撤销', '取消', '不抵扣')):
            skipped += 1
            continue
        records[key] = (fields.parse_date(get('invoice_date')), fields.parse_date(get('confirm_date')),
                        fields.money(get('deduct_tax')))
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        batch_id = replace_batch(conn, company_id, 'certified', target_batch, filename)
        if target_batch:
            info = conn.execute('SELECT import_options FROM import_batches WHERE id=?', (batch_id,)).fetchone()
            if json.loads(info[0] or '{}').get('period') != period:
                raise ValueError('请选择同一税款所属期的认证文件')
        own = conn.execute('SELECT name,tax_no FROM companies WHERE id=?', (company_id,)).fetchone()
        tax_ids = split_tax_ids(meta.get('纳税人识别号'))
        company_name = normalize_counterparty(meta.get('纳税人名称', ''))
        if not (tax_ids or company_name):
            raise ValueError('未识别到认证主体')
        if ((tax_ids and not tax_ids & split_tax_ids(own['tax_no'])) or
                (not tax_ids and company_name != normalize_counterparty(own['name']))):
            raise ValueError('认证主体与当前公司不一致')
        previous = {r['match_key']: (r['invoice_date'], r['confirm_date'], r['deduct_tax'])
                    for r in conn.execute('SELECT * FROM invoice_usage_records WHERE company_id=? AND period=?', (company_id, period))}
        inserted = sum(key not in previous for key in records)
        updated = sum(key in previous and previous[key] != value for key, value in records.items())
        duplicated = len(records) - inserted - updated
        # A tax period export is the source of truth for that period.
        conn.execute('INSERT OR IGNORE INTO invoice_usage_periods VALUES(?,?)', (company_id, period))
        conn.execute('DELETE FROM invoice_usage_records WHERE company_id=? AND period=?', (company_id, period))
        conn.executemany('INSERT INTO invoice_usage_records VALUES(?,?,?,?,?,?)',
                         [(company_id, period, key, *value) for key, value in records.items()])
        received = received_invoices(conn, company_id)
        matched = {ledger_identity(r) for r in received}
        unmatched = len(set(records) - matched)
        warnings = []
        if skipped:
            warnings.append(f'{skipped} 条记录未勾选或缺少发票标识')
        if unmatched:
            warnings.append(f'{unmatched} 条认证记录待匹配取得发票')
        if not records and not skipped:
            warnings.append('该属期导出为空（无勾选记录），已按 0 条入库')
        conn.execute('UPDATE import_batches SET import_options=? WHERE id=?', (json.dumps({'period':period}), batch_id))
        _finish_batch(conn, batch_id, raw_rows=len(records)+skipped, inserted=inserted,
                      duplicated=duplicated, updated=updated, suspicious=0, warnings=warnings)
    return dict(batch_id=batch_id, inserted=inserted, duplicated=duplicated, updated=updated,
                period=period, unmatched=unmatched, warnings=warnings)


def received_invoices(conn, company_id):
    import json

    result = []
    for row in conn.execute('SELECT inv_no,inv_date,tax,detail_json FROM invoice_rows WHERE company_id=? AND kind=?',
                            (company_id, 'receive')):
        details = json.loads(row['detail_json'] or '{}')
        if '作废' not in str(details.get('status', '')):
            result.append({**details, 'inv_no': row['inv_no'], 'inv_date': row['inv_date'], 'tax': row['tax'], 'kind': 'receive'})
    return result


def analysis(conn, company_id):
    dates = {r[0] for r in conn.execute('SELECT period FROM invoice_usage_periods WHERE company_id=?', (company_id,))}
    index = usage_index(conn, company_id)
    received = received_invoices(conn, company_id)
    by_period = defaultdict(list)
    for records in index.values():
        for record in records:
            by_period[record['period']].append(record['deduct_tax'])
    month_set = dates | {r['inv_date'][:7].replace('-', '') for r in received if r['inv_date']}
    months = sorted(p for p in month_set if re.fullmatch(r'\d{4}(0[1-9]|1[0-2])', p))
    coverage = []
    if months:
        first, last = (int(p[:4]) * 12 + int(p[4:]) - 1 for p in (months[0], months[-1]))
        for month in range(max(first, last - 119), last + 1):
            year, offset = divmod(month, 12)
            p = f'{year:04}{offset+1:02}'
            coverage.append(dict(period=p, imported=p in dates, count=len(by_period[p]), tax=round(sum(by_period[p]), 2)))
    today = date.today()
    buckets = [dict(label=label, count=0, tax=0) for label in ('≤1月', '2月', '3月', '4月', '≥5月')]
    audit = {status: dict(label=status, count=0, tax=0) for status in ('已勾选', '未勾选', '认证未匹配台账')}
    timing = defaultdict(lambda: dict(days=[], pending=0))
    for invoice in received:
        decorate(invoice, index)
        status = invoice.get('usage_status')
        if status not in ('已勾选', '未勾选'):
            continue
        value = invoice.get('tax') or 0
        audit[status]['count'] += 1
        audit[status]['tax'] += value
        try:
            issued = date.fromisoformat(invoice['inv_date'])
        except (TypeError, ValueError):
            continue
        month = timing[issued.strftime('%Y%m')]
        if status == '未勾选':
            month['pending'] += 1
            age = (today.year-issued.year)*12 + today.month-issued.month
            bucket = buckets[min(4, max(0, age-1))]
            bucket['count'] += 1
            bucket['tax'] += value
        elif invoice.get('confirm_date'):
            try:
                month['days'].append((date.fromisoformat(invoice['confirm_date']) - issued).days)
            except ValueError:
                pass
    matched = {ledger_identity(r) for r in received}
    unmatched = audit['认证未匹配台账']
    for key in index.keys() - matched:
        unmatched['count'] += len(index[key])
        unmatched['tax'] += sum(r['deduct_tax'] for r in index[key])
    return dict(coverage=coverage, pending=buckets, audit=list(audit.values()),
                timing=[dict(period=p, pending=r['pending'],
                             days=round(sum(r['days'])/len(r['days']), 1) if r['days'] else None)
                        for p, r in sorted(timing.items())])
