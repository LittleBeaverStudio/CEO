"""Contract categories, archived attachments, and confirmed amount changes."""
import json
from datetime import date, datetime
from uuid import uuid4

from .business_data import clean_number


TEMPLATES = {
    'sale': '销售合同', 'purchase': '采购合同', 'loan': '借款合同',
    'finance_lease': '融资租赁合同', 'lease': '租赁合同', 'tech_dev': '技术开发合同',
    'consult': '咨询服务合同', 'contract_work': '承揽合同', 'construction': '建设工程合同',
    'transport': '运输合同', 'other': '其他合同',
}


def categories(conn, company_id):
    result = {key: dict(category_key=key, name=name, template=key,
                        direction='sell' if key in ('sale', 'other') else 'buy', builtin=True)
              for key, name in TEMPLATES.items()}
    for row in conn.execute('SELECT category_key,name,template,direction FROM contract_categories WHERE company_id=? ORDER BY rowid',
                            (company_id,)):
        key, name, template, direction = row
        result[key] = dict(category_key=key, name=name, template=template, direction=direction, builtin=key in TEMPLATES)
    return result


def save_category(conn, company_id, payload):
    current = categories(conn, company_id)
    key = payload.get('category_key')
    name = str(payload.get('name') or '').strip()
    template, direction = payload.get('template'), payload.get('direction')
    if key and key not in current:
        raise ValueError('类别不存在')
    if not name or template not in TEMPLATES or direction not in ('sell', 'buy'):
        raise ValueError('请填写类别、表单模板和默认方向')
    if any(c['name'] == name and k != key for k, c in current.items()):
        raise ValueError('类别名称已存在')
    if key and current[key]['template'] != template and conn.execute(
            'SELECT 1 FROM contracts WHERE company_id=? AND category_key=? LIMIT 1', (company_id, key)).fetchone():
        raise ValueError('该类别已有合同，请新建类别以使用其他表单模板')
    conn.execute('''INSERT INTO contract_categories VALUES(?,?,?,?,?)
        ON CONFLICT(company_id,category_key) DO UPDATE SET name=excluded.name,template=excluded.template,direction=excluded.direction''',
        (company_id, key or uuid4().hex, name, template, direction))


def get_contract(conn, company_id, contract_id):
    row = conn.execute('SELECT * FROM contracts WHERE company_id=? AND id=?', (company_id, contract_id)).fetchone()
    if not row:
        raise ValueError('合同不存在')
    return dict(row)


def attachments(conn, company_id, contract):
    return [dict(row) for row in conn.execute('''SELECT id,file_name,created_at FROM documents
        WHERE company_id=? AND kind='contract' AND (id=? OR id IN (
            SELECT document_id FROM contract_attachments WHERE company_id=? AND contract_id=?))
        ORDER BY id''', (company_id, contract['document_id'], company_id, contract['id']))]


def attach(conn, company_id, contract_id, ids):
    ids = document_ids(ids)
    for doc_id in ids:
        if not conn.execute("SELECT 1 FROM documents WHERE company_id=? AND id=? AND kind='contract'", (company_id, doc_id)).fetchone():
            raise ValueError('合同附件不存在')
    conn.executemany('INSERT OR IGNORE INTO contract_attachments VALUES(?,?,?)',
                     [(company_id, contract_id, doc_id) for doc_id in ids])


def document_ids(values):
    if not isinstance(values, list):
        raise ValueError('附件列表无效')
    try:
        return list(dict.fromkeys(int(value) for value in values))
    except (TypeError, ValueError):
        raise ValueError('附件列表无效') from None


def detail(conn, company_id, contract):
    cid = contract['id']
    events = [dict(row) for row in conn.execute('SELECT * FROM contract_events WHERE company_id=? AND contract_id=? ORDER BY id DESC',
                                               (company_id, cid))]
    for event in events:
        event['attachment_ids'] = json.loads(event['attachment_ids'])
    base, amended, settlement = amounts(conn, company_id, contract)
    return dict(contract=contract, attachments=attachments(conn, company_id, contract), events=events,
                base_amount=base, amended_amount=amended, settlement_amount=settlement)


def replace_payment_plan(conn, company_id, contract, plan):
    if not isinstance(plan, list) or len(plan) > 30 or not all(isinstance(row, dict) for row in plan):
        raise ValueError('付款计划最多支持 30 项')
    values = []
    for position, row in enumerate(plan, 1):
        name = str(row.get('name') or '').strip()
        if not name or len(name) > 80:
            raise ValueError('请填写付款节点名称（最多 80 字）')
        ratio = clean_number(row['ratio'], '付款比例') if row.get('ratio') not in (None, '') else None
        if ratio is not None and not 0 < ratio <= 100:
            raise ValueError('付款比例须大于 0% 且不超过 100%')
        amount = clean_number(row['amount']) if row.get('amount') not in (None, '') else None
        if amount is not None and amount <= 0:
            raise ValueError('付款节点金额须大于零')
        values.append((company_id, contract['id'], name, event_date(row.get('due_date'), '应收付日期'),
                       amount or 0, datetime.now().isoformat(timespec='seconds'), ratio,
                       str(row.get('source') or '')[:1200], position, int(amount is None)))
    planned = sum(round(row[4] * 100) for row in values)
    total = round((contract['total_amount'] or 0) * 100)
    if values and (any(row[9] for row in values) or planned != total):
        raise ValueError(f'请填写各期金额，使计划合计 {planned / 100:,.2f} 元等于合同总额 {total / 100:,.2f} 元')
    conn.execute('DELETE FROM performance_nodes WHERE company_id=? AND contract_id=?', (company_id, contract['id']))
    conn.executemany('''INSERT INTO performance_nodes
        (company_id,contract_id,name,due_date,amount,created_at,ratio,source,position,amount_pending)
        VALUES (?,?,?,?,?,?,?,?,?,?)''', values)


def amounts(conn, company_id, contract):
    base = contract['base_amount'] if contract['base_amount'] is not None else contract['total_amount']
    delta, settlement = conn.execute('''SELECT COALESCE(SUM(CASE WHEN kind='change' AND status='effective' THEN amount END),0),
        MAX(CASE WHEN kind='settlement' AND status='confirmed' THEN amount END)
        FROM contract_events WHERE company_id=? AND contract_id=?''', (company_id, contract['id'])).fetchone()
    return base, round(base + delta, 2), settlement


def has_effective_event(conn, company_id, contract_id):
    return conn.execute('''SELECT 1 FROM contract_events WHERE company_id=? AND contract_id=?
        AND status IN ('effective','confirmed') LIMIT 1''', (company_id, contract_id)).fetchone() is not None


def validate_amount(conn, company_id, contract_id, value, non_invoice):
    if value < 0 or non_invoice > value + .001:
        raise ValueError('合同金额不能为负，且不能小于不计开票基数金额')
    from .performance import allocated, contract_invoice_usage
    net, credit = contract_invoice_usage(conn, company_id).get(contract_id, (0, 0))
    cash = allocated(conn, company_id, 'contract_bank', 'left_id', contract_id)
    if max(net, credit, cash) > value + .001:
        raise ValueError('合同金额小于已匹配金额，请先调整履约匹配')


def event_date(value, label, required=False):
    value = str(value or '').strip()
    if value or required:
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            raise ValueError(f'请填写有效的{label}') from None
    return ''


def save_event(conn, company_id, contract, payload):
    cid = contract['id']
    kind = payload.get('kind')
    if kind not in ('change', 'settlement'):
        raise ValueError('合同事项无效')
    title = str(payload.get('title') or '').strip() if kind == 'change' else '合同结算'
    if not title:
        raise ValueError('请填写变更名称')
    amount = clean_number(payload.get('amount'), '金额')
    if kind == 'settlement' and amount < 0:
        raise ValueError('结算金额不能为负')
    signed = event_date(payload.get('signed_date'), '签署日期') if kind == 'change' else ''
    day = event_date(payload.get('event_date'), '生效日期' if kind == 'change' else '结算日期', kind == 'settlement')
    ids = document_ids(payload.get('attachment_ids', []))
    if set(ids) - {row['id'] for row in attachments(conn, company_id, contract)}:
        raise ValueError('请选择本合同已归档的附件')
    values = (title, signed, day, amount, str(payload.get('reason') or '').strip(),
              str(payload.get('content') or '').strip(), json.dumps(ids))
    if payload.get('id'):
        cursor = conn.execute('''UPDATE contract_events SET title=?, signed_date=?, event_date=?, amount=?,
            reason=?, content=?, attachment_ids=? WHERE company_id=? AND contract_id=? AND kind=? AND id=? AND status='draft' ''',
            (*values, company_id, cid, kind, payload['id']))
        if not cursor.rowcount:
            raise ValueError('草稿不存在或已确认')
    else:
        conn.execute('''INSERT INTO contract_events(title,signed_date,event_date,amount,reason,content,attachment_ids,company_id,contract_id,kind,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''', (*values, company_id, cid, kind, datetime.now().isoformat(timespec='seconds')))


def act_event(conn, company_id, contract, event_id, action, payload):
    cid = contract['id']
    event = conn.execute('SELECT * FROM contract_events WHERE company_id=? AND contract_id=? AND id=?',
                         (company_id, cid, event_id)).fetchone()
    if not event:
        raise ValueError('合同事项不存在')
    status, kind = event['status'], event['kind']
    if action == 'delete' and status == 'draft':
        conn.execute('DELETE FROM contract_events WHERE id=?', (event_id,))
        return
    base, amended, settlement = amounts(conn, company_id, contract)
    if contract['status'] == 'terminated' and action == 'confirm':
        raise ValueError('已终止合同无法确认变更或结算')
    if action == 'confirm' and status == 'draft':
        if kind == 'change':
            if settlement is not None:
                raise ValueError('已有确认的结算，请先撤销结算')
            event_date(event['event_date'], '生效日期', True)
            conn.execute("UPDATE contract_events SET status='effective' WHERE id=?", (event_id,))
        else:
            if (event['amount'] != amended or settlement is not None) and not event['reason']:
                raise ValueError('请填写结算差异或修订原因')
            conn.execute("UPDATE contract_events SET status='superseded' WHERE company_id=? AND contract_id=? AND kind='settlement' AND status='confirmed'",
                         (company_id, cid))
            conn.execute("UPDATE contract_events SET status='confirmed',reference_amount=? WHERE id=?", (amended, event_id))
    elif action == 'revoke' and status in ('effective', 'confirmed'):
        if kind == 'change' and settlement is not None:
            raise ValueError('已有确认的结算，请先撤销结算')
        reason = str(payload.get('reason') or '').strip()
        if not reason:
            raise ValueError('请填写撤销原因')
        conn.execute("UPDATE contract_events SET status='revoked',revoke_reason=? WHERE id=?", (reason, event_id))
    else:
        raise ValueError('合同事项状态已变化，请刷新详情')
    contract['base_amount'] = base
    _, amended, settlement = amounts(conn, company_id, contract)
    effective = amended if settlement is None else settlement
    validate_amount(conn, company_id, cid, effective, contract['non_invoice_amount'] or 0)
    conn.execute('UPDATE contracts SET base_amount=?,total_amount=?,updated_at=? WHERE id=? AND company_id=?',
                 (base, effective, datetime.now().isoformat(timespec='seconds'), cid, company_id))
