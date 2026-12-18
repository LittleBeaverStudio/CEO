"""Local document storage and the three invoice ledger views (v1.1.3).

The CEO engine continues to read one invoice_rows record per invoice. Items and
auxiliary sheets are stored separately, so importing a tax workbook never counts
its summary and basic information twice.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import uuid
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from . import document_storage
from . import invoice_fields as f
from .config import CONTRACT_MAX_BYTES


def init_schema(conn):
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS invoice_items (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, invoice_id INTEGER,
            row_hash TEXT, payload TEXT, UNIQUE(company_id,invoice_id,row_hash));
        CREATE TABLE IF NOT EXISTS invoice_aux (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, kind TEXT,
            sheet_name TEXT, row_hash TEXT, payload TEXT,
            UNIQUE(company_id,kind,sheet_name,row_hash));
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, kind TEXT,
            file_name TEXT, stored_name TEXT, content_hash TEXT, fields_json TEXT,
            bank_id INTEGER, invoice_id INTEGER, created_at TEXT,
            UNIQUE(company_id,kind,content_hash));
        CREATE INDEX IF NOT EXISTS idx_documents_bank ON documents(company_id,bank_id);
        CREATE INDEX IF NOT EXISTS idx_items_invoice ON invoice_items(company_id,invoice_id);
        CREATE TABLE IF NOT EXISTS business_links (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, relation TEXT NOT NULL,
            left_id INTEGER NOT NULL, right_id INTEGER NOT NULL, amount REAL NOT NULL,
            created_at TEXT, UNIQUE(company_id,relation,left_id,right_id));
        CREATE TABLE IF NOT EXISTS performance_nodes (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, contract_id INTEGER NOT NULL,
            name TEXT NOT NULL, due_date TEXT, amount REAL NOT NULL, created_at TEXT);
        CREATE TABLE IF NOT EXISTS bank_accounts (
            company_id INTEGER NOT NULL, account_no TEXT NOT NULL, account_name TEXT NOT NULL,
            PRIMARY KEY(company_id, account_no));
        CREATE TABLE IF NOT EXISTS fund_categories (
            company_id INTEGER NOT NULL, category_key TEXT NOT NULL, name TEXT NOT NULL,
            needs_invoice INTEGER NOT NULL, PRIMARY KEY(company_id, category_key),
            UNIQUE(company_id, name));
        CREATE TABLE IF NOT EXISTS invoice_usage_periods (
            company_id INTEGER NOT NULL, period TEXT NOT NULL, PRIMARY KEY(company_id, period));
        CREATE TABLE IF NOT EXISTS invoice_usage_records (
            company_id INTEGER NOT NULL, period TEXT NOT NULL, match_key TEXT NOT NULL,
            invoice_date TEXT, confirm_date TEXT, deduct_tax REAL NOT NULL,
            PRIMARY KEY(company_id, period, match_key));
        CREATE TABLE IF NOT EXISTS contract_categories (
            company_id INTEGER NOT NULL, category_key TEXT NOT NULL, name TEXT NOT NULL,
            template TEXT NOT NULL, direction TEXT NOT NULL,
            PRIMARY KEY(company_id, category_key), UNIQUE(company_id,name));
        CREATE TABLE IF NOT EXISTS contract_attachments (
            company_id INTEGER NOT NULL, contract_id INTEGER NOT NULL, document_id INTEGER NOT NULL,
            PRIMARY KEY(company_id,contract_id,document_id));
        CREATE TABLE IF NOT EXISTS contract_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INTEGER NOT NULL, contract_id INTEGER NOT NULL,
            kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', title TEXT NOT NULL,
            signed_date TEXT, event_date TEXT, amount REAL NOT NULL, reason TEXT, content TEXT,
            attachment_ids TEXT NOT NULL DEFAULT '[]', reference_amount REAL, revoke_reason TEXT,
            created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_contract_events ON contract_events(company_id,contract_id,kind,status);
    ''')
    for table, column, ddl in [
        ('invoice_rows', 'detail_json', "TEXT DEFAULT '{}'"),
        ('contracts', 'document_id', 'INTEGER'),
        ('contracts', 'category_key', "TEXT DEFAULT ''"),
        ('contracts', 'terms_json', "TEXT DEFAULT '{}'"),
        ('contracts', 'product', "TEXT DEFAULT ''"),
        ('contracts', 'counterparty_tax', "TEXT DEFAULT ''"),
        ('contracts', 'tax_rate', 'REAL'),
        ('contracts', 'non_invoice_amount', 'REAL DEFAULT 0'),
        ('contracts', 'base_amount', 'REAL'),
        ('bank_txns', 'bank_name', "TEXT DEFAULT ''"),
        ('bank_txns', 'counterparty_account', "TEXT DEFAULT ''"),
        ('bank_txns', 'counterparty_edited', 'INTEGER DEFAULT 0'),
        ('bank_txns', 'category_key', "TEXT DEFAULT ''"),
        ('bank_txns', 'invoice_override', 'INTEGER'),
        ('documents', 'bank_manually_set', 'INTEGER DEFAULT 0'),
        ('documents', 'superseded', 'INTEGER DEFAULT 0'),
        ('performance_nodes', 'ratio', 'REAL'),
        ('performance_nodes', 'source', "TEXT DEFAULT ''"),
        ('performance_nodes', 'position', 'INTEGER DEFAULT 0'),
        ('performance_nodes', 'amount_pending', 'INTEGER DEFAULT 0'),
        ('contracts', 'batch_id', 'INTEGER'),
        ('documents', 'import_batch_id', 'INTEGER'),
        ('invoice_aux', 'batch_id', 'INTEGER'),
        ('import_batches', 'import_options', "TEXT DEFAULT '{}'"),
        ('import_batches', 'stored_name', "TEXT DEFAULT ''"),
    ]:
        if column not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}')


def clean_number(value, label='金额'):
    try:
        result = float(str(value).replace(',', '').replace('¥', '').replace('￥', ''))
    except (ValueError, TypeError):
        raise ValueError(f'{label}不是有效数字')
    if not math.isfinite(result):
        raise ValueError(f'{label}不是有效数字')
    return round(result, 2)


def dedup_invoice_originals(conn, *, company_ids=None) -> int:
    """v1.3.0：同一发票同一格式（PDF/OFD/XML）只保留最新一份原件。

    税局原件批量下载时同一张票可能被重复抓取（文件名带不同时间戳），
    入库后台账「原件」列会出现一串重复标记。这里把旧的同格式文档标记
    superseded=1（查询侧只显示 superseded=0），避免删除文件造成不可逆损失。
    返回被标记 superseded 的文档数。
    """
    query = '''
        SELECT id, company_id, invoice_id, file_name FROM documents
        WHERE kind='invoice' AND invoice_id IS NOT NULL AND COALESCE(superseded,0)=0
    '''
    companies = tuple(company_ids or ())
    if company_ids is not None:
        if not companies:
            return 0
        placeholders = ','.join('?' for _ in companies)
        query += f' AND company_id IN ({placeholders})'
    rows = conn.execute(query, companies)
    groups: dict[tuple, list] = {}
    for doc_id, company_id, invoice_id, file_name in rows:
        file_name = str(file_name or '')
        ext = file_name.rsplit('.', 1)[-1].upper() if '.' in file_name else ''
        if ext not in {'PDF', 'OFD', 'XML'}:
            continue
        groups.setdefault((company_id, invoice_id, ext), []).append(doc_id)
    marked = 0
    for ids in groups.values():
        if len(ids) <= 1:
            continue
        # 保留 id 最大（最新入库）的一份，其余标记 superseded
        for doc_id in sorted(ids)[:-1]:
            conn.execute('UPDATE documents SET superseded=1 WHERE id=?', (doc_id,))
            marked += 1
    return marked


def save_document(conn, home, company_id, kind, filename, raw, fields=None, content_hash=None):
    max_bytes = CONTRACT_MAX_BYTES if kind == 'contract' else 25 * 1024 * 1024
    if not raw or len(raw) > max_bytes:
        raise ValueError(f'请选择不超过 {max_bytes // (1024 * 1024)} MB 的文件')
    digest = content_hash or hashlib.sha256(raw).hexdigest()
    existing = conn.execute('SELECT id FROM documents WHERE company_id=? AND kind=? AND content_hash=?',
                            (company_id, kind, digest)).fetchone()
    if existing:
        return existing[0], False
    stored_uuid = uuid.uuid4().hex
    while True:
        stored = document_storage.relative_name(conn, company_id, kind, filename, stored_uuid[:8])
        target = document_storage.resolve(home, stored)
        if not target.exists():
            break
        stored_uuid = uuid.uuid4().hex
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    cur = conn.execute('''INSERT INTO documents
        (company_id,kind,file_name,stored_name,content_hash,fields_json,created_at)
        VALUES (?,?,?,?,?,?,?)''', (company_id, kind, filename, stored, digest,
                                  json.dumps(fields or {}, ensure_ascii=False), datetime.now().isoformat(timespec='seconds')))
    return cur.lastrowid, True


def _kind(record, company, default_kind, warn=None):
    """方向判定（照发票助手宽松口径）：购销任一方命中本公司即定方向；
    双方都不命中时不再整簿拒收，按默认方向入库并记一条强提醒，
    兼容公司改名、曾用名与多主体混合导出。"""
    from .importer import is_self_party
    if is_self_party(record.get('seller_name', ''), record.get('seller_tax_id', ''), company['name'], company['tax_no']):
        return 'issue'
    if is_self_party(record.get('buyer_name', ''), record.get('buyer_tax_id', ''), company['name'], company['tax_no']):
        return 'receive'
    if record.get('seller_name') and record.get('buyer_name') and warn is not None:
        warn(record)
    return default_kind or 'issue'


def _legacy_row(record, company, kind):
    cp = record.get('buyer_name') if kind == 'issue' else record.get('seller_name')
    no = record.get('invoice_identity') or record.get('digital_invoice_number') or record.get('invoice_number')
    return dict(kind=kind, inv_date=record['invoice_date'], counterparty=cp or record.get('counterparty', ''),
                amount=record.get('total_amount', 0), tax=record.get('tax_amount'), project=record.get('project', ''),
                inv_no=no, unique_key=f'inv:{kind}:{no}')


def read_tax_invoice_sheets(path):
    from . import bank_parsers as bp
    read = bp.read_sheets_xls if Path(path).suffix.lower() == '.xls' else bp.read_sheets_xlsx
    return read(path)


def tax_invoice_sheet_rows(rows):
    # Some exports have a title row before their actual field headers.
    start = next((i for i, row in enumerate(rows[:20]) if any('发票号码' in str(v or '') for v in row)), 0)
    headers = [f.clean_text(v) for v in (rows[start] if rows else [])]
    return [f.row_to_dict(headers, row) for row in rows[start + 1:] if any(v is not None for v in row)]


def tax_basic_invoice_rows(rows):
    return [row for row in tax_invoice_sheet_rows(rows)
            if f.invoice_identity(row) and f.parse_date(f.get_field(row, 'invoice_date'))]


def import_tax_workbook(db_path, path, default_kind, company_id, default_project='', target_batch=None, *, sheets=None):
    """Use the invoice assistant's normalizers for basic, item and auxiliary sheets."""
    from . import importer
    if sheets is None:
        sheets = read_tax_invoice_sheets(path)
    by_name = {name: rows for name, rows in sheets}
    if '发票基础信息' not in by_name:
        return None

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        company = dict(conn.execute('SELECT * FROM companies WHERE id=?', (company_id,)).fetchone())
        records, legacy, kinds = [], [], {}
        mismatched = []

        def note_mismatch(rec):
            label = rec.get('seller_name') or rec.get('buyer_name') or rec.get('invoice_identity') or ''
            if label and label not in mismatched:
                mismatched.append(label)

        for raw in tax_basic_invoice_rows(by_name['发票基础信息']):
            record = f.build_invoice_record('', raw, 0, company_id)
            for key in ('usage_status', 'usage_period', 'confirm_date'):
                record[key] = f.clean_text(f.get_field(raw, key))
            kind = _kind(record, company, default_kind, warn=note_mismatch)
            if not record['total_amount']:
                record['total_amount'] = round(record['amount'] + record['tax_amount'], 2)
            record['project'] = str(raw.get('项目名称') or raw.get('项目') or default_project)
            records.append(record)
            legacy.append(_legacy_row(record, company, kind))
            kinds[record['invoice_identity']] = kind
        if not legacy:
            raise ValueError('发票基础信息中没有有效的号码与开票日期')
        subject_warnings = []
        if mismatched:
            shown = '、'.join(mismatched[:3]) + ('等' if len(mismatched) > 3 else '')
            subject_warnings.append(
                f'强提醒：{len(mismatched)} 个购销主体（{shown}）与当前公司「{company["name"]}」的名称/税号均不一致，'
                '已按默认方向继续导入（兼容公司改名、曾用名与多主体混合导出），请核对是否选错公司')
        summary = importer.save_invoice_incremental(conn, dict(rows=legacy, source=Path(path).name,
                                                               warnings=subject_warnings),
                                                   default_kind or 'issue', company_id, target_batch)
        if target_batch:
            conn.execute('DELETE FROM invoice_aux WHERE company_id=? AND batch_id=?', (company_id, target_batch))
        id_by_no = {}
        for record, row in zip(records, legacy):
            inv_id = conn.execute('SELECT id FROM invoice_rows WHERE company_id=? AND unique_key=?',
                                  (company_id, row['unique_key'])).fetchone()[0]
            id_by_no[row['inv_no']] = inv_id
            conn.execute('UPDATE invoice_rows SET detail_json=? WHERE id=?', (json.dumps(record, ensure_ascii=False), inv_id))
        # Replace only the details of invoices present in this workbook. Reimports stay idempotent.
        for inv_id in id_by_no.values():
            conn.execute('DELETE FROM invoice_items WHERE company_id=? AND invoice_id=?', (company_id, inv_id))
        item_count = aux_count = 0
        for raw in tax_invoice_sheet_rows(by_name.get('信息汇总表', [])):
            if f.is_removed_summary_item(f.get_field(raw, 'item_name')):
                continue
            no = f.invoice_identity(raw)
            if no not in id_by_no:
                continue
            payload = f.build_item_record(kinds[no], raw, 0, id_by_no[no], company_id)
            if not payload['total_amount']:
                payload['total_amount'] = round(payload['amount'] + payload['tax_amount'], 2)
            # Identical product rows can legitimately occur twice on one invoice.
            payload['line_index'] = item_count
            conn.execute('INSERT INTO invoice_items(company_id,invoice_id,row_hash,payload) VALUES (?,?,?,?)',
                         (company_id, id_by_no[no], f.row_hash(payload), json.dumps(payload, ensure_ascii=False)))
            item_count += 1
        for name, rows in sheets:
            if name in {'发票基础信息', '信息汇总表'}:
                continue
            for raw in tax_invoice_sheet_rows(rows):
                kind = kinds.get(f.invoice_identity(raw), default_kind or 'issue')
                conn.execute('INSERT OR IGNORE INTO invoice_aux(company_id,kind,sheet_name,row_hash,payload,batch_id) VALUES (?,?,?,?,?,?)',
                             (company_id, kind, name, f.row_hash(raw), json.dumps(raw, ensure_ascii=False, default=str), summary['batch_id']))
                aux_count += 1
        summary.update(item_count=item_count, auxiliary_count=aux_count)
        return summary


def _layout_rows(items):
    """把带坐标的文字块还原成按行、按列排列的文本，便于按发票版式提取字段。"""
    rows = []
    for y, x, height, value in sorted(items, key=lambda item: (item[0], item[1])):
        text = re.sub(r'\s+', ' ', str(value or '')).strip()
        if not text:
            continue
        height = max(float(height or 1), 1.0)
        for row in rows:
            if abs(y - row['y']) <= max(2.0, min(height, row['height']) * .55):
                row['items'].append((x, text))
                break
        else:
            rows.append({'y': y, 'height': height, 'items': [(x, text)]})
    return '\n'.join('\t'.join(value for _, value in sorted(row['items'], key=lambda item: item[0]))
                     for row in sorted(rows, key=lambda row: row['y']))


def _pdf_invoice_text(raw):
    """数电票 PDF 的文字对象常按「标签区 + 数值区」分两段输出，按坐标重排回视觉行。"""
    try:
        import fitz
        with fitz.open(stream=raw, filetype='pdf') as doc:
            if len(doc) > 20:
                return ''
            pages = []
            for page in doc:
                items = []
                for x0, y0, x1, y1, value, *_ in page.get_text('words'):
                    if value and value.strip():
                        items.append(((y0 + y1) / 2, x0, max(y1 - y0, 1.0), value))
                if items:
                    pages.append(_layout_rows(items))
            return '\n'.join(pages)
    except Exception:
        return ''


def _ofd_invoice_text(raw):
    """OFD 的标签与数值分属模板层/页面层，合并 TextObject 坐标后重排行文本。"""
    try:
        import io
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if sum(i.file_size for i in z.infolist()) > 80 * 1024 * 1024:
                raise ValueError('OFD 解压后过大')

            def items_for(name):
                items = []
                try:
                    root = ET.fromstring(z.read(name))
                except ET.ParseError:
                    return items
                for obj in root.iter():
                    if obj.tag.split('}')[-1] != 'TextObject':
                        continue
                    value = ''.join((c.text or '') for c in obj.iter() if c.tag.split('}')[-1] == 'TextCode').strip()
                    if not value:
                        continue
                    parts = (obj.get('Boundary') or '').split()
                    try:
                        x, y, _w, h = (float(part) for part in parts[:4])
                    except (TypeError, ValueError):
                        x, y, h = 0.0, 0.0, 3.0
                    items.append((y, x, max(h, 1.0), value))
                return items

            names = [n for n in z.namelist() if n.lower().endswith('.xml')]
            normalized = {n: n.replace('\\', '/').lower() for n in names}
            template_items = [item for name in names if '/tpls/' in normalized[name] and normalized[name].endswith('content.xml')
                              for item in items_for(name)]
            pages = sorted(name for name in names if '/pages/' in normalized[name] and normalized[name].endswith('content.xml'))
            if pages:
                output = []
                for name in pages:
                    merged = items_for(name) + template_items
                    if merged:
                        output.append(_layout_rows(merged))
                return '\n'.join(part for part in output if part)
            fallback = template_items or [item for name in names for item in items_for(name)]
            return _layout_rows(fallback) if fallback else ''
    except ValueError:
        raise
    except Exception:
        return ''


def _invoice_type_from_text(text):
    compact = re.sub(r'\s+', '', text)
    if '铁路电子客票' in compact:
        return '数电发票（铁路电子客票）'
    if '航空运输电子客票行程单' in compact:
        return '数电发票（航空运输电子客票行程单）'
    if '通行费' in compact and '发票' in compact:
        return '数电发票（通行费发票）'
    match = re.search(r'电子发票\(([^)]{2,20})\)', compact)
    if match:
        kind = match.group(1)
        if '专用发票' in kind:
            return '数电发票（增值税专用发票）'
        if '普通发票' in kind:
            return '数电发票（普通发票）'
        return f'数电发票（{kind}）'
    if '增值税电子普通发票' in compact:
        return '增值税电子普通发票'
    if '增值税专用发票' in compact:
        return '增值税专用发票'
    if '增值税普通发票' in compact:
        return '增值税普通发票'
    # OCR 可能把抬头括号里的字识别残缺，但「电子发票」「专用发票」等关键词仍可区分
    if '电子发票' in compact or '数电' in compact:
        if '专用发票' in compact:
            return '数电发票（增值税专用发票）'
        return '数电发票（普通发票）'
    return ''


def _clean_party(value):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    text = re.split(r'(?:统一社会信用代码|纳税人识别号|地\s*址|开户行|电\s*话|账\s*号)', text)[0]
    return text.strip(' \t:：|').strip()


def _valid_party_name(value):
    if not value or len(value) < 2 or len(value) > 80:
        return False
    if re.fullmatch(r'[\d\s\-/:：.]+', value):
        return False
    if any(key in value for key in ('统一社会信用代码', '纳税人识别号', '项目名称', '规格型号', '货物或应税')):
        return False
    return bool(re.search(r'[\u4e00-\u9fffA-Za-z]', value))


def _parties_from_text(text):
    seller = buyer = seller_tax = buyer_tax = ''
    default_names, tax_ids = [], []
    for line in text.splitlines():
        cells = [cell.strip() for cell in re.split(r'\t+', line) if cell.strip()]
        role = None
        for index, cell in enumerate(cells):
            compact = re.sub(r'\s+', '', cell)
            if compact in ('购', '购方', '购方信息', '购买方', '购买方信息'):
                role = 'buyer'
                continue
            if compact in ('销', '销方', '销方信息', '销售方', '销售方信息'):
                role = 'seller'
                continue
            name_match = re.search(r'名\s*称\s*[:：]?\s*(.*)$', cell)
            if name_match:
                name = name_match.group(1).strip()
                if not name and index + 1 < len(cells):
                    name = cells[index + 1]
                name = _clean_party(name)
                if _valid_party_name(name):
                    if role == 'buyer' and not buyer:
                        buyer = name
                    elif role == 'seller' and not seller:
                        seller = name
                    else:
                        default_names.append(name)
                continue
            tax_cell = cell.replace('×', 'X').replace('✕', 'X')
            tax_match = re.search(r'(?:统一社会信用代码(?:/纳税人识别号)?|纳税人识别号)\s*[:：]?\s*([0-9A-Za-z]{15,20})', tax_cell)
            if not tax_match and ('统一社会信用代码' in compact or '纳税人识别号' in compact) and index + 1 < len(cells):
                tax_match = re.search(r'([0-9A-Za-z]{15,20})', cells[index + 1].replace('×', 'X').replace('✕', 'X'))
            if tax_match:
                tax_ids.append(tax_match.group(1).upper())
    if not buyer and not seller and len(default_names) >= 2:
        buyer, seller = default_names[0], default_names[1]
    elif default_names:
        if not buyer:
            buyer = default_names[0]
        elif not seller:
            seller = default_names.pop(0)
    if tax_ids:
        if len(tax_ids) == 1 and seller and not buyer:
            seller_tax = tax_ids[0]
        else:
            buyer_tax = tax_ids[0]
            if len(tax_ids) > 1:
                seller_tax = tax_ids[1]
    return dict(buyer_name=buyer, seller_name=seller, buyer_tax_id=buyer_tax, seller_tax_id=seller_tax)


def _amounts_from_text(text, compact):
    def number(value):
        cleaned = re.sub(r'[,，]', '', str(value or '')).replace('￥', '').replace('¥', '').replace('−', '-')
        try:
            return round(float(cleaned), 2)
        except (TypeError, ValueError):
            return 0.0

    dec = r'-?\d[\d,]*\.\d{1,2}'
    amount = tax = total = 0.0
    # 合计行：金额 税额（排除「价税合计」）
    for match in re.finditer(r'(?<!价税)合计[:：]?[¥￥]?(' + dec + r')[¥￥]?(' + dec + r')?', compact):
        first = number(match.group(1))
        second = number(match.group(2)) if match.group(2) else 0.0
        if first or second:
            amount, tax = first, second
            break
    if not amount and not tax:
        # 部分 OFD 把数值层排在版式标签层之前，金额税额出现在「合计」左侧
        match = re.search(r'[¥￥]?(' + dec + r')[¥￥]?(' + dec + r')[¥￥]?(?<!价税)合计', compact)
        if match:
            amount, tax = number(match.group(1)), number(match.group(2))
    for pattern in (
        r'\(?小写\)?[:：]?[¥￥]?(' + dec + r')',
        r'价税合计(?:\(大写\))?[:：]?[^\d]{0,60}?(' + dec + r')',
        r'价税合计[）)]?[:：]?[¥￥]?(' + dec + r')',
    ):
        match = re.search(pattern, compact)
        if match:
            total = number(match.group(1))
            if total:
                break
    if not total:
        for line in text.splitlines():
            if re.search(r'[零壹贰叁肆伍陆柒捌玖拾佰仟万亿].*[圆元]', re.sub(r'\s+', '', line)):
                found = re.findall(dec, line)
                if found:
                    total = number(found[-1])
                    break
    if not total:
        # 铁路电子客票使用「票价」，没有单独的合计行
        match = re.search(r'票价[:：]?[¥￥]?(' + dec + r')', compact)
        if match:
            total = amount = number(match.group(1))
    if total and amount and not tax:
        tax = round(total - amount, 2)
    elif total and tax and not amount:
        amount = round(total - tax, 2)
    elif amount and tax and not total:
        total = round(amount + tax, 2)
    return amount, tax, total


def parse_einvoice(raw, filename):
    """Extract common electronic invoice XML and visible PDF/OFD fields for review."""
    suffix = Path(filename).suffix.lower()
    record, items = {}, []
    aliases = {
        'invoice_number': ['InvoiceNumber', 'InvoiceNo', 'DigitalInvoiceNumber', '数电发票号码', '发票号码'],
        'invoice_date': ['IssueDate', 'InvoiceDate', '开票日期'],
        'seller_name': ['SellerName', '销方名称', '销售方名称'],
        'buyer_name': ['BuyerName', '购买方名称', '购方名称'],
        'seller_tax_id': ['SellerTaxID', 'SellerTaxNo', '销方识别号'],
        'buyer_tax_id': ['BuyerTaxID', 'BuyerTaxNo', '购方识别号'],
        'amount': ['TotalAmount', 'TotalAmWithoutTax', 'TotalWithoutTax', '合计金额'],
        'tax_amount': ['TotalTax', 'TaxAmount', 'TotalTaxAm', '合计税额'],
        'total_amount': ['TotalTax-includedAmount', 'TotalTaxIncludedAmount', 'TotalWithTax', 'TotalAmWithTax', '价税合计'],
        'invoice_type': ['InvoiceType', '发票票种'],
    }
    text = ''
    if suffix == '.xml':
        if len(raw) > 25 * 1024 * 1024 or b'<!ENTITY' in raw.upper() or b'<!DOCTYPE' in raw.upper():
            raise ValueError('XML 内容不受支持')
        root = ET.fromstring(raw)
        values = {node.tag.split('}')[-1].lower(): (node.text or '').strip() for node in root.iter() if node.text and node.text.strip()}
        for field, keys in aliases.items():
            record[field] = next((values[k.lower()] for k in keys if values.get(k.lower())), '')
        # Standard e-invoice XML often nests the name/tax ID under SellerInformation/BuyerInformation.
        for role in ('seller', 'buyer'):
            section = next((n for n in root.iter() if n.tag.split('}')[-1].lower() in {role, role + 'information', role + 'info'}), None)
            if section is not None:
                data = {n.tag.split('}')[-1].lower(): (n.text or '').strip() for n in section.iter()}
                record[role + '_name'] = record.get(role + '_name') or data.get(role + 'name') or data.get('name', '')
                record[role + '_tax_id'] = record.get(role + '_tax_id') or data.get('taxid') or data.get('taxpayerid', '')
        for node in root.iter():
            values_item = {n.tag.split('}')[-1].lower(): (n.text or '').strip() for n in node if n.text}
            name = values_item.get('itemname') or values_item.get('goodsname')
            if name:
                items.append(dict(item_name=name, amount=f.money(values_item.get('amount')), tax_amount=f.money(values_item.get('taxamount')),
                                  quantity=f.number_or_none(values_item.get('quantity')), unit=values_item.get('unit', ''),
                                  specification=values_item.get('specification', ''), tax_rate=values_item.get('taxrate', '')))
        text = '\n'.join((n.text or '').strip() for n in root.iter() if n.text)
    elif suffix == '.ofd':
        import io
        text = _ofd_invoice_text(raw)
        if not text.strip():
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if sum(i.file_size for i in z.infolist()) > 80 * 1024 * 1024:
                    raise ValueError('OFD 解压后过大')
                text = '\n'.join((n.text or '') for name in z.namelist() if name.lower().endswith('.xml')
                                 for n in ET.fromstring(z.read(name)).iter() if n.tag.endswith('TextCode'))
    else:
        text = _pdf_invoice_text(raw) if suffix == '.pdf' else ''
        if not text.strip() or len(re.sub(r'\s', '', text)) < 20:
            from .contract_recognition import extract_file
            result = extract_file(raw, filename, pdf_mode='text_first')
            text = result['text'] if isinstance(result, dict) else result[0]
    text = unicodedata.normalize('NFKC', text).replace('−', '-')
    compact = re.sub(r'\s+', '', text)
    if not record.get('invoice_type'):
        record['invoice_type'] = _invoice_type_from_text(text)
    parties = _parties_from_text(text)
    for field in ('seller_name', 'buyer_name', 'seller_tax_id', 'buyer_tax_id'):
        if not record.get(field) and parties.get(field):
            record[field] = parties[field]
    for role, labels in [('seller', '销方名称|销售方名称'), ('buyer', '购方名称|购买方名称')]:
        match = re.search(r'(?:' + labels + r')\s*[:：]?\s*([^\t\n]{2,100})', text)
        if match and not record.get(role + '_name'):
            record[role + '_name'] = _clean_party(match[1])
    if not record.get('seller_name') and '铁路电子客票' in (record.get('invoice_type') or ''):
        parts = Path(filename).stem.split('_')
        candidate = next((part for part in parts if '铁路' in part or '公司' in part), '')
        if candidate:
            record['seller_name'] = candidate
    if not record.get('invoice_number'):
        match = re.search(r'(?:发票号码|数电发票号码|数电票号码|发票号)[:：]?(\d{8,20})', compact)
        if not match:
            match = re.search(r'(?<!\d)(\d{20})(?!\d)', text)
        if match:
            record['invoice_number'] = match[1]
    if not record.get('invoice_date'):
        match = re.search(r'开票日期[:：]?(20\d{2})[年/.-](\d{1,2})[月/.-](\d{1,2})', compact)
        if not match:
            match = re.search(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', compact)
        if match:
            record['invoice_date'] = f'{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}'
    amount, tax, total = _amounts_from_text(text, compact)
    if not record.get('amount') and amount:
        record['amount'] = amount
    if not record.get('tax_amount') and tax:
        record['tax_amount'] = tax
    if not record.get('total_amount') and total:
        record['total_amount'] = total
    record['invoice_date'] = f.parse_date(record.get('invoice_date', ''))
    for key in ('amount', 'tax_amount', 'total_amount'):
        record[key] = f.money(record.get(key))
    if not record['total_amount'] and record['amount']:
        record['total_amount'] = round(record['amount'] + record['tax_amount'], 2)
    if record['total_amount'] and record['amount'] and not record['tax_amount']:
        record['tax_amount'] = round(record['total_amount'] - record['amount'], 2)
    elif record['total_amount'] and record['tax_amount'] and not record['amount']:
        record['amount'] = round(record['total_amount'] - record['tax_amount'], 2)
    record.update(items=items, status='正常', text=text[:60000])
    return record


def invoice_view(conn, company_id, args):
    from . import invoice_usage
    mode = args.get('mode', 'invoices')
    if mode not in {'invoices', 'items', 'raw'}:
        raise ValueError('未知台账模式')
    base = [dict(r) for r in conn.execute('SELECT * FROM invoice_rows WHERE company_id=?', (company_id,))]
    parents = {r['id']: r for r in base}
    usage = invoice_usage.usage_index(conn, company_id)
    docs = {}
    projects = dict(conn.execute('SELECT id,name FROM projects WHERE company_id=?', (company_id,)))
    # v1.3.0：只显示未取代的原件；同发票同格式的旧下载件已由 dedup 标记 superseded
    for d in conn.execute('SELECT id,invoice_id,file_name FROM documents WHERE company_id=? AND kind="invoice" AND COALESCE(superseded,0)=0', (company_id,)):
        docs.setdefault(d['invoice_id'], []).append(dict(d))
    for row in base:
        detail_text = row.pop('detail_json', '{}') or '{}'
        detail = json.loads(detail_text)
        canonical = {k: row[k] for k in ('id', 'company_id', 'kind', 'amount', 'tax', 'project_id', 'inv_date', 'inv_no')}
        row.update(detail)
        row.update(canonical)
        # The financial totals always come from the canonical row.
        # 历史批次（数电票拆分明细导入）的号码只写进 detail_json.archived_invoice_number，
        # canonical 的 inv_no 为空会把台账号码抹成空白。这里按号码优先级兜底展示。
        if not row.get('inv_no'):
            row['inv_no'] = f.stored_invoice_number('', detail_text)
        # 票种/状态与发票助手台账同口径：英文键优先，兼容中文原始键。
        if not row.get('invoice_type'):
            row['invoice_type'] = f.clean_text(detail.get('invoice_type') or detail.get('发票票种')
                                               or detail.get('票种') or detail.get('发票种类'))
        if not row.get('status'):
            row['status'] = f.clean_text(detail.get('status') or detail.get('发票状态'))
        row['attachments'] = docs.get(row['id'], [])
        row['total_amount'] = row['amount']
        row['project_name'] = projects.get(row['project_id'], '')
        invoice_usage.decorate(row, usage)
    if mode == 'items':
        rows = []
        for r in conn.execute('SELECT * FROM invoice_items WHERE company_id=?', (company_id,)):
            parent = parents.get(r['invoice_id'])
            if parent:
                item = json.loads(r['payload'])
                rows.append({**parent, **item, 'id': parent['id'], 'item_id': r['id'],
                             'amount': item.get('total_amount', 0), 'tax': item.get('tax_amount', 0), 'kind': parent['kind']})
    elif mode == 'raw':
        rows = []
        for r in conn.execute('SELECT * FROM invoice_aux WHERE company_id=?', (company_id,)):
            raw = json.loads(r['payload'])
            no = f.invoice_identity(raw)
            parent = next((p for p in base if p['inv_no'] == no and p['kind'] == r['kind']), {})
            row = {**parent, 'raw': raw, 'sheet_name': r['sheet_name'], 'kind': r['kind'],
                   'inv_no': no, 'inv_date': f.parse_date(f.get_field(raw, 'invoice_date')) or parent.get('inv_date', ''),
                   'amount': f.money(f.get_field(raw, 'total_amount')), 'tax': f.money(f.get_field(raw, 'tax_amount'))}
            rows.append(row)
    else:
        rows = base

    def matches(row):
        raw = row.get('raw', {})
        search = {**raw, **row}
        def has(param, *keys):
            v = args.get(param, '').strip()
            return not v or any(v.casefold() in str(search.get(k, '')).casefold() for k in keys)
        if args.get('kind') and row.get('kind') != args['kind']:
            return False
        if args.get('date_from') and row.get('inv_date', '') < args['date_from']:
            return False
        if args.get('date_to') and row.get('inv_date', '') > args['date_to']:
            return False
        if not has('inv_no', 'inv_no') or not has('unit', 'counterparty', 'buyer_name', 'seller_name', '购买方名称', '销方名称'):
            return False
        if not has('keyword', 'project', 'counterparty') or not has('project', 'project', 'project_name') or not has('item_name', 'item_name', '货物或应税劳务名称'):
            return False
        for param, key in [('status', 'status'), ('invoice_type', 'invoice_type'), ('sheet_name', 'sheet_name'),
                           ('usage_state', 'usage_status'), ('risk_level', 'risk_level')]:
            if args.get(param) and args[param] not in str(search.get(key, raw.get(f.FIELD_ALIASES.get(key, ''), ''))):
                return False
        amount, tax = float(row.get('amount') or 0), float(row.get('tax') or 0)
        if args.get('sign') == 'positive' and amount < 0 or args.get('sign') == 'negative' and amount >= 0:
            return False
        for prefix, value in [('amount', amount), ('tax', tax), ('net', amount - tax)]:
            for suffix, valid in [('min', lambda x: value >= x), ('max', lambda x: value <= x)]:
                if args.get(prefix + '_' + suffix) and not valid(clean_number(args[prefix + '_' + suffix])):
                    return False
        for param, key in [('usage_period_from', 'usage_period'), ('usage_date_from', 'confirm_date')]:
            v = str(search.get(key) or raw.get(f.FIELD_ALIASES.get(key, ''), '') or '')
            if args.get(param) and v < args[param]:
                return False
            to = param.replace('_from', '_to')
            if args.get(to) and v > args[to]:
                return False
        if args.get('attachment') == 'missing' and row.get('attachments') or args.get('attachment') == 'attached' and not row.get('attachments'):
            return False
        return True

    filtered = sorted([r for r in rows if matches(r)], key=lambda r: (r.get('inv_date') or '', r.get('id') or 0), reverse=True)
    summary = {}
    for r in filtered:
        s = summary.setdefault(r['kind'], dict(count=0, amount=0, tax=0))
        s['count'] += 1
        s['amount'] += float(r.get('amount') or 0)
        s['tax'] += float(r.get('tax') or 0)
    page = max(1, int(args.get('page', 1)))
    size = min(200, max(10, int(args.get('page_size', 50))))
    return dict(success=True, rows=filtered if args.get('export') == '1' else filtered[(page-1)*size:page*size],
                page=page, page_size=size, total=len(filtered), summary=summary,
                sheets=sorted({r[0] for r in conn.execute('SELECT DISTINCT sheet_name FROM invoice_aux WHERE company_id=?', (company_id,))}),
                types=sorted({r.get('invoice_type', '') for r in base} - {''}), mode=mode)
