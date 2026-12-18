"""Company-scoped maintenance of rows owned by an import batch."""
import json
from pathlib import Path


LEDGERS = {'bank': 'bank_txns', 'invoice': 'invoice_rows', 'contract': 'contracts'}
LINK_SIDES = {
    'bank': (('contract_bank', 'right_id'), ('invoice_bank', 'right_id')),
    'invoice': (('contract_invoice', 'right_id'), ('invoice_bank', 'left_id')),
    'contract': (('contract_invoice', 'left_id'), ('contract_bank', 'left_id')),
}


def validate_bank_change(conn, company_id, row_id, direction, next_direction, amount):
    from .performance import allocated

    used = max(allocated(conn, company_id, relation, side, row_id) for relation, side in LINK_SIDES['bank'])
    if used and (next_direction != direction or amount < used - .001):
        raise ValueError('更新后的流水方向或金额与已关联记录冲突，请先调整履约匹配')


def _remove_rows(conn, company_id, kind, ids):
    table = LEDGERS[kind]
    conn.execute('CREATE TEMP TABLE IF NOT EXISTS batch_remove_ids(id INTEGER PRIMARY KEY)')
    conn.execute('DELETE FROM batch_remove_ids')
    conn.executemany('INSERT INTO batch_remove_ids VALUES(?)', ((row_id,) for row_id in ids))
    subset = 'IN (SELECT id FROM batch_remove_ids)'
    for relation, side in LINK_SIDES[kind]:
        conn.execute(f'DELETE FROM business_links WHERE company_id=? AND relation=? AND {side} {subset}',
                     (company_id, relation))
    if kind == 'bank':
        conn.execute(f'UPDATE documents SET bank_id=NULL,bank_manually_set=0 WHERE company_id=? AND bank_id {subset}', (company_id,))
    elif kind == 'invoice':
        conn.execute(f'DELETE FROM invoice_items WHERE company_id=? AND invoice_id {subset}', (company_id,))
        conn.execute(f'UPDATE documents SET invoice_id=NULL WHERE company_id=? AND invoice_id {subset}', (company_id,))
    else:
        for child in ('contract_events', 'contract_attachments', 'performance_nodes'):
            conn.execute(f'DELETE FROM {child} WHERE company_id=? AND contract_id {subset}', (company_id,))
    conn.execute(f'DELETE FROM {table} WHERE company_id=? AND id {subset}', (company_id,))


def remove_missing(conn, company_id, batch_id, kind, retained):
    table = LEDGERS[kind]
    ids = {r[0] for r in conn.execute(f'SELECT id FROM {table} WHERE company_id=? AND batch_id=?',
                                    (company_id, batch_id))} - retained
    if ids:
        _remove_rows(conn, company_id, kind, ids)


def get_batch(conn, company_id, batch_id):
    row = conn.execute('SELECT * FROM import_batches WHERE company_id=? AND id=?', (company_id, batch_id)).fetchone()
    if row is None:
        raise ValueError('当前公司的导入批次不存在')
    return dict(row)


def describe(conn, company_id, batch):
    kind, batch_id = batch['kind'], batch['id']
    if kind == 'bank':
        return 'bank'
    if kind == 'certified':
        return 'certified' if json.loads(batch['import_options'] or '{}').get('period') else ''
    if kind == 'receipt':
        return 'receipt' if conn.execute('SELECT 1 FROM documents WHERE company_id=? AND import_batch_id=?',
                                         (company_id, batch_id)).fetchone() or not batch['inserted'] else ''
    if kind in ('invoice', 'contract'):
        # A document import and a spreadsheet import have different update paths.
        suffix = Path(batch['file_name'] or '').suffix.lower()
        if suffix in {'.xls', '.xlsx', '.xlsm', '.csv'}:
            if kind == 'contract' and not conn.execute('SELECT 1 FROM contracts WHERE company_id=? AND batch_id=?',
                                                       (company_id, batch_id)).fetchone() and batch['inserted']:
                return ''
            return kind
        return kind + '_document' if conn.execute('SELECT 1 FROM documents WHERE company_id=? AND import_batch_id=?',
                                                 (company_id, batch_id)).fetchone() else ''
    return ''


def delete_batch(conn, company_id, batch):
    batch_id = batch['id']
    mode = describe(conn, company_id, batch)
    if not mode:
        raise ValueError('历史批次缺少可唯一确认的归属，请在对应台账处理记录')
    kind = batch['kind']
    if kind in LEDGERS:
        remove_missing(conn, company_id, batch_id, kind, set())
    if kind == 'invoice':
        conn.execute('DELETE FROM invoice_aux WHERE company_id=? AND batch_id=?', (company_id, batch_id))
    if kind == 'certified':
        period = json.loads(batch['import_options'])['period']
        latest = conn.execute("""SELECT id FROM import_batches WHERE company_id=? AND kind='certified'
            AND json_extract(import_options,'$.period')=? ORDER BY imported_at DESC,id DESC LIMIT 1""", (company_id, period)).fetchone()
        if latest and latest[0] == batch_id:
            for table in ('invoice_usage_records', 'invoice_usage_periods'):
                conn.execute(f'DELETE FROM {table} WHERE company_id=? AND period=?', (company_id, period))
    if kind == 'receipt':
        conn.execute('UPDATE documents SET bank_id=NULL,superseded=1 WHERE company_id=? AND import_batch_id=?',
                     (company_id, batch_id))
    elif mode == 'invoice_document':
        conn.execute('UPDATE documents SET invoice_id=NULL WHERE company_id=? AND import_batch_id=?', (company_id, batch_id))
    conn.execute('DELETE FROM import_batches WHERE company_id=? AND id=?', (company_id, batch_id))


def backfill_document_batches(conn):
    batches = conn.execute("""SELECT id,company_id,kind,file_name,imported_at FROM import_batches
        WHERE kind IN ('contract','invoice','receipt') ORDER BY imported_at,id""").fetchall()
    for batch_id, company_id, kind, name, imported_at in batches:
        suffix = Path(name or '').suffix.lower()
        if suffix in {'.xls', '.xlsx', '.xlsm', '.csv'}:
            continue
        if kind == 'contract':
            candidates = conn.execute("""SELECT c.id,d.id FROM contracts c JOIN documents d
                ON d.id=c.document_id AND d.company_id=c.company_id
                WHERE c.company_id=? AND c.batch_id IS NULL AND d.file_name=? AND c.created_at=?""",
                (company_id, name, imported_at)).fetchall()
            if len(candidates) == 1:
                contract, document = candidates[0]
                conn.execute('UPDATE contracts SET batch_id=? WHERE id=?', (batch_id, contract))
                conn.execute('UPDATE documents SET import_batch_id=? WHERE id=? AND import_batch_id IS NULL', (batch_id, document))
        elif kind == 'invoice':
            conn.execute("""UPDATE documents SET import_batch_id=? WHERE company_id=? AND kind='invoice'
                AND import_batch_id IS NULL AND file_name=? AND created_at=?""", (batch_id, company_id, name, imported_at))
        else:
            stem, ext = Path(name or '').stem, Path(name or '').suffix
            page_prefix = stem.removesuffix('）') + '·' if stem.endswith('页）') else stem + '（'
            conn.execute("""UPDATE documents SET import_batch_id=? WHERE company_id=? AND kind='receipt' AND import_batch_id IS NULL
                AND (file_name=? OR (substr(file_name,1,length(?))=? AND substr(file_name,-length(?))=?))
                AND unixepoch(created_at) BETWEEN unixepoch(?)-15 AND unixepoch(?)""",
                (batch_id, company_id, name, page_prefix, page_prefix, ext, ext, imported_at, imported_at))
