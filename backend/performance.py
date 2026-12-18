"""Company-scoped, amount-conserving contract/invoice/cash allocations."""
from __future__ import annotations

import math
import json
from collections import defaultdict
from datetime import date, datetime
from . import funds
from .invoice_fields import invoice_number_matches, stored_invoice_number

RELATIONS = {'contract_invoice': ('contracts', 'invoice_rows'),
             'invoice_bank': ('invoice_rows', 'bank_txns'),
             'contract_bank': ('contracts', 'bank_txns')}


def rows(conn, company_id):
    result = {name: [dict(r) for r in conn.execute(f'SELECT * FROM {name} WHERE company_id=?', (company_id,))]
              for name in ('contracts', 'invoice_rows', 'bank_txns')}
    for r in result['invoice_rows']:
        r['status'] = invoice_status(r)
        r['inv_no'] = stored_invoice_number(r['inv_no'], r['detail_json'])
    return result


def invoice_status(row):
    detail = json.loads(row.get('detail_json') or '{}')
    return str(detail.get('status') or detail.get('发票状态') or '').replace('作廢', '作废')


def signed_side(table, row, relation=None):
    if table == 'contracts':
        return row.get('direction') == 'sell'
    if table == 'invoice_rows':
        incoming = row.get('kind') == 'issue'
        return not incoming if relation == 'invoice_bank' and (row.get('amount') or 0) < 0 else incoming
    return row.get('direction') == 'in'


def total(table, row):
    return round(float(row.get('total_amount' if table == 'contracts' else 'amount') or 0), 2)


def allocated(conn, company_id, relation, column, row_id, excluding=None):
    sql = f'SELECT COALESCE(SUM(amount),0) FROM business_links WHERE company_id=? AND relation=? AND {column}=?'
    params = [company_id, relation, row_id]
    if excluding:
        sql += ' AND id<>?'
        params.append(excluding)
    return round(conn.execute(sql, params).fetchone()[0], 2)


def contract_invoice_usage(conn, company_id, excluding=None):
    return {row[0]: (round(row[1], 2), round(row[2], 2)) for row in conn.execute('''SELECT l.left_id,
        SUM(CASE WHEN i.amount<0 THEN -l.amount ELSE l.amount END),
        SUM(CASE WHEN i.amount<0 THEN l.amount ELSE 0 END)
        FROM business_links l JOIN invoice_rows i ON i.id=l.right_id AND i.company_id=l.company_id
        WHERE l.company_id=? AND l.relation='contract_invoice' AND l.id<>?
          AND instr(replace(COALESCE(NULLIF(json_extract(i.detail_json,'$.status'),''),json_extract(i.detail_json,'$.发票状态'),''),
                            '作廢','作废'),'作废')=0
        GROUP BY l.left_id''', (company_id, excluding or 0))}


def invoice_bank_usage(conn, company_id, excluding=None):
    """每笔流水已被发票解释的净额，以及红票冲抵占用的可冲减额度。"""
    result = {}
    for bank_id, amount, direction, kind, invoice_amount, detail_json in conn.execute('''
        SELECT l.right_id, l.amount, b.direction, i.kind, i.amount, i.detail_json
        FROM business_links l
        JOIN invoice_rows i ON i.id=l.left_id AND i.company_id=l.company_id
        JOIN bank_txns b ON b.id=l.right_id AND b.company_id=l.company_id
        WHERE l.company_id=? AND l.relation='invoice_bank' AND l.id<>?''', (company_id, excluding or 0)):
        if '作废' in invoice_status({'detail_json': detail_json}):
            continue
        invoice = {'kind': kind, 'amount': invoice_amount}
        same_side = signed_side('invoice_rows', invoice, 'invoice_bank') == (direction == 'in')
        net, credit = result.get(bank_id, (0.0, 0.0))
        if same_side:
            net += amount
        else:
            net -= amount
            credit += amount
        result[bank_id] = (net, credit)
    return {bank_id: (round(net, 2), round(credit, 2)) for bank_id, (net, credit) in result.items()}


def invoice_bank_compatible(invoice, bank):
    """正数发票须与流水收付方向一致；红字发票可冲抵同向收付款，也可对应反向退款流水。"""
    if (invoice.get('amount') or 0) < 0:
        return True
    return (invoice.get('kind') == 'issue') == (bank.get('direction') == 'in')


def save_link(conn, company_id, payload):
    relation = payload.get('relation')
    if relation not in RELATIONS:
        raise ValueError('未知匹配类型')
    try:
        left_id, right_id = int(payload.get('left_id')), int(payload.get('right_id'))
        amount = round(float(payload.get('amount')), 2)
    except (TypeError, ValueError):
        raise ValueError('请选择两侧记录并填写关联金额')
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError('关联金额必须大于零')
    pair = []
    for table, rid in zip(RELATIONS[relation], [left_id, right_id]):
        found = conn.execute(f'SELECT * FROM {table} WHERE id=? AND company_id=?', (rid, company_id)).fetchone()
        if found is None:
            raise ValueError('记录不存在或属于其他公司')
        pair.append(dict(found))
    if pair[0].get('status') == 'terminated':
        raise ValueError('已终止合同不能新增匹配')
    for table, row in zip(RELATIONS[relation], pair):
        if table == 'invoice_rows' and '作废' in invoice_status(row):
            raise ValueError('作废发票不能新增匹配')
    if relation == 'invoice_bank':
        if not invoice_bank_compatible(pair[0], pair[1]):
            raise ValueError('收付方向不一致，不能关联')
    elif signed_side(RELATIONS[relation][0], pair[0], relation) != signed_side(RELATIONS[relation][1], pair[1], relation):
        raise ValueError('收付方向不一致，不能关联')
    if relation == 'invoice_bank' and not funds.needs_invoice(pair[1], funds.categories(conn, company_id)):
        raise ValueError('此流水为无票业务，请先改为有票')
    existing = conn.execute('SELECT id FROM business_links WHERE company_id=? AND relation=? AND left_id=? AND right_id=?',
                            (company_id, relation, left_id, right_id)).fetchone()
    exclude = existing[0] if existing else None
    if existing and payload.get('add_amount'):
        amount = round(amount + conn.execute('SELECT amount FROM business_links WHERE id=?', (exclude,)).fetchone()[0], 2)
    for column, table, record, rid in zip(['left_id', 'right_id'], RELATIONS[relation], pair, [left_id, right_id]):
        balance = abs(total(table, record))
        if table == 'contracts' and relation == 'contract_invoice':
            net, credit = contract_invoice_usage(conn, company_id, exclude).get(rid, (0, 0))
            remaining = balance - (credit if pair[1]['amount'] < 0 else net)
        elif relation == 'invoice_bank' and column == 'right_id':
            net, credit = invoice_bank_usage(conn, company_id, exclude).get(rid, (0, 0))
            invoice = pair[0]
            netting_red = (invoice.get('amount') or 0) < 0 and signed_side('invoice_rows', invoice, relation) != signed_side('bank_txns', record, relation)
            remaining = balance - (credit if netting_red else net)
        else:
            remaining = balance - allocated(conn, company_id, relation, column, rid, exclude)
        if amount > remaining + 0.001:
            raise ValueError(f'关联金额超过可分摊余额（{remaining:,.2f} 元）')
    conn.execute('''INSERT INTO business_links(company_id,relation,left_id,right_id,amount,created_at)
        VALUES (?,?,?,?,?,?) ON CONFLICT(company_id,relation,left_id,right_id)
        DO UPDATE SET amount=excluded.amount''', (company_id, relation, left_id, right_id, amount, datetime.now().isoformat(timespec='seconds')))
    if relation == 'invoice_bank':
        conn.execute('UPDATE bank_txns SET invoice_override=1 WHERE company_id=? AND id=?', (company_id, right_id))


def fund_invoices(conn, company_id, bank, args):
    from .business_data import clean_number

    conn.create_function('stored_invoice_number', 2, stored_invoice_number, deterministic=True)
    conn.create_function('invoice_number_matches', 3, invoice_number_matches, deterministic=True)

    try:
        page = max(1, int(args.get('page', 1)))
        size = min(100, max(10, int(args.get('page_size', 20))))
    except (TypeError, ValueError):
        raise ValueError('页码或每页数量无效')
    filters, values = [], []
    if unit := args.get('unit', '').strip():
        filters.append('instr(lower(i.counterparty), lower(?)) > 0')
        values.append(unit)
    if invoice_no := args.get('inv_no', '').strip():
        filters.append('invoice_number_matches(i.inv_no, i.detail_json, ?)')
        values.append(invoice_no)
    for key, column, operator in [('date_from', 'inv_date', '>='), ('date_to', 'inv_date', '<='),
                                  ('amount_min', 'amount', '>='), ('amount_max', 'amount', '<=')]:
        value = args.get(key, '').strip()
        if value:
            filters.append(f'i.{column} {operator} ?')
            values.append(clean_number(value) if column == 'amount' else value)

    # Sum explicit allocations across all bank transactions for each company invoice.
    base = """WITH usage AS (
        SELECT left_id, SUM(amount) AS used FROM business_links
        WHERE company_id=? AND relation='invoice_bank' GROUP BY left_id
    )
    SELECT i.id, stored_invoice_number(i.inv_no, i.detail_json) AS inv_no, i.inv_date, i.counterparty, i.amount, i.tax,
           COALESCE(p.name, i.project, '') AS project_name, ROUND(ABS(i.amount) - COALESCE(u.used, 0), 2) AS remaining
    FROM invoice_rows i LEFT JOIN usage u ON u.left_id=i.id
    LEFT JOIN projects p ON p.id=i.project_id AND p.company_id=i.company_id
    WHERE i.company_id=? AND ((i.kind=? AND i.amount >= 0.01) OR (i.kind=? AND i.amount <= -0.01))
      AND instr(replace(COALESCE(NULLIF(json_extract(i.detail_json,'$.status'),''),json_extract(i.detail_json,'$.发票状态'),''),
                        '作廢','作废'),'作废')=0"""
    incoming = bank['direction'] == 'in'
    params = [company_id, company_id, 'issue' if incoming else 'receive', 'receive' if incoming else 'issue']
    links = [dict(link) for link in conn.execute('''SELECT l.id, l.left_id, l.amount, i.kind, i.amount AS invoice_amount,
        stored_invoice_number(i.inv_no, i.detail_json) AS inv_no,
        i.counterparty, i.inv_date, ROUND(ABS(i.amount) - COALESCE(u.used, 0) + l.amount, 2) AS maximum
        FROM business_links l JOIN invoice_rows i ON i.id=l.left_id AND i.company_id=l.company_id
        LEFT JOIN (SELECT left_id, SUM(amount) AS used FROM business_links
                   WHERE company_id=? AND relation='invoice_bank' GROUP BY left_id) u ON u.left_id=l.left_id
        WHERE l.company_id=? AND l.relation='invoice_bank' AND l.right_id=? ORDER BY i.inv_date DESC, l.id DESC''',
        (company_id, company_id, bank['id']))]
    candidates = base + """ AND ROUND(ABS(i.amount) - COALESCE(u.used, 0), 2) >= 0.01
        AND NOT EXISTS(SELECT 1 FROM business_links l WHERE l.company_id=i.company_id
            AND l.relation='invoice_bank' AND l.left_id=i.id AND l.right_id=?)"""
    if filters:
        candidates += ' AND ' + ' AND '.join(filters)
    params.extend([bank['id'], *values])
    count = conn.execute(f'SELECT COUNT(*) FROM ({candidates})', params).fetchone()[0]
    pages = max(1, (count + size - 1) // size)
    page = min(page, pages)
    invoices = []
    for record in conn.execute(candidates + ' ORDER BY i.inv_date DESC, i.id DESC LIMIT ? OFFSET ?',
                               [*params, size, (page - 1) * size]):
        invoice = dict(record)
        invoice['net_amount'] = round(invoice['amount'] - (invoice['tax'] or 0), 2)
        invoices.append(invoice)
    bank_side = bank['direction'] == 'in'
    used = 0
    for link in links:
        same_side = signed_side('invoice_rows', {'kind': link['kind'], 'amount': link['invoice_amount']}, 'invoice_bank') == bank_side
        link['signed_amount'] = link['amount'] if same_side else -link['amount']
        used += link['signed_amount']
    return dict(success=True, rows=invoices, links=links, bank_amount=bank['amount'],
                remaining=max(0, round(bank['amount'] - used, 2)), total=count, page=page, pages=pages, page_size=size)


def suggest_links(left, right, relation, alias_map):
    from .engine import canonical_name

    def group(records, requires_invoice=False):
        groups = defaultdict(list)
        for row in records:
            if (row['remaining'] <= 0 or row['status'] == 'terminated' or '作废' in row['status']
                    or requires_invoice and not row['needs_invoice']):
                continue
            identity = canonical_name(row['counterparty'], alias_map)
            if identity:
                groups[identity, row['side']].append(row)
        return groups

    left_groups = group(left)
    right_groups = group(right, requires_invoice=relation == 'invoice_bank')
    candidates = []
    for key, left_rows in left_groups.items():
        right_rows = right_groups.get(key, [])
        if not right_rows:
            continue
        right_by_amount = defaultdict(list)
        for row in right_rows:
            right_by_amount[row['remaining']].append(row)
        exact = defaultdict(list)
        for a in left_rows:
            compatible = [b for b in right_by_amount[a['remaining']]
                          if not (a['project_id'] and b['project_id'] and a['project_id'] != b['project_id'])]
            if len(compatible) == 1:
                exact[compatible[0]['id']].append(a)
        used_left, used_right = set(), set()
        for right_id, matches in exact.items():
            if len(matches) == 1:
                a = matches[0]
                candidates.append(dict(left_id=a['id'], right_id=right_id, amount=a['remaining'], reason='余额一致'))
                used_left.add(a['id'])
                used_right.add(right_id)
        left_rows = [r for r in left_rows if r['id'] not in used_left]
        right_rows = [r for r in right_rows if r['id'] not in used_right]
        if not left_rows or not right_rows:
            continue
        projects = {r['project_id'] for r in left_rows + right_rows if r['project_id']}
        if len(projects) > 1:
            continue
        if len(left_rows) == len(right_rows) == 1:
            a, b = left_rows[0], right_rows[0]
            candidates.append(dict(left_id=a['id'], right_id=b['id'],
                                   amount=min(a['remaining'], b['remaining']), reason='同一往来单位，按余额部分关联'))
            continue
        ordered = lambda records: sorted(records, key=lambda r: (r['date'] or '9999-12-31', r['id']))
        left_queue, right_queue = ordered(left_rows), ordered(right_rows)
        left_cents = [round(r['remaining'] * 100) for r in left_queue]
        right_cents = [round(r['remaining'] * 100) for r in right_queue]
        if sum(left_cents) != sum(right_cents):
            continue
        i = j = 0
        while i < len(left_queue) and j < len(right_queue):
            amount = min(left_cents[i], right_cents[j])
            candidates.append(dict(left_id=left_queue[i]['id'], right_id=right_queue[j]['id'],
                                   amount=amount / 100, reason='同一往来单位，合计余额一致，按日期分摊'))
            left_cents[i] -= amount
            right_cents[j] -= amount
            if not left_cents[i]:
                i += 1
            if not right_cents[j]:
                j += 1
    return candidates


def contract_path_suggestions(links, left, right):
    """发票—资金建议：同一合同的合同—发票与合同—资金均已关联时，推导票款对应关系。"""
    left_rows = {r['id']: r for r in left
                 if r['remaining'] > 0 and r['status'] != 'terminated' and '作废' not in r['status']}
    right_rows = {r['id']: r for r in right
                  if r['remaining'] > 0 and r.get('needs_invoice') and r['status'] != 'terminated'
                  and '作废' not in r['status']}
    contract_invoices, contract_banks = defaultdict(set), defaultdict(set)
    for link in links:
        if link['relation'] == 'contract_invoice':
            contract_invoices[link['left_id']].add(link['right_id'])
        elif link['relation'] == 'contract_bank':
            contract_banks[link['left_id']].add(link['right_id'])
    proposals = []
    for contract_id, invoice_ids in contract_invoices.items():
        bank_ids = contract_banks.get(contract_id)
        if not bank_ids:
            continue
        invoices = [left_rows[i] for i in invoice_ids if i in left_rows]
        banks = [right_rows[b] for b in bank_ids if b in right_rows]
        compatible = [(a, b) for a in invoices for b in banks
                      if a['side'] == b['side'] and not (a['project_id'] and b['project_id']
                                                        and a['project_id'] != b['project_id'])]
        if not compatible:
            continue
        left_ids = {a['id'] for a, _ in compatible}
        right_ids = {b['id'] for _, b in compatible}
        if len(left_ids) == 1 and len(right_ids) == 1:
            a, b = compatible[0]
            proposals.append(dict(left_id=a['id'], right_id=b['id'],
                                  amount=round(min(a['remaining'], b['remaining']), 2),
                                  reason='合同路径一致：同一合同已关联该发票与流水'))
            continue
        for a, b in compatible:
            if abs(a['remaining'] - b['remaining']) > .005:
                continue
            same_invoice = [x for x, y in compatible if abs(x['remaining'] - a['remaining']) <= .005
                            and x['side'] == a['side']]
            same_bank = [y for x, y in compatible if abs(y['remaining'] - a['remaining']) <= .005
                         and y['side'] == b['side']]
            if len({x['id'] for x in same_invoice}) == 1 and len({y['id'] for y in same_bank}) == 1:
                proposals.append(dict(left_id=a['id'], right_id=b['id'], amount=a['remaining'],
                                      reason='合同路径一致：余额相等'))
    # 同一发票或流水被多条路径指向时视为冲突，全部不推荐。
    counts = defaultdict(int)
    for item in proposals:
        counts['left', item['left_id']] += 1
        counts['right', item['right_id']] += 1
    unique, seen = [], set()
    for item in proposals:
        key = (item['left_id'], item['right_id'], item['amount'])
        if key in seen or counts['left', item['left_id']] > 1 or counts['right', item['right_id']] > 1:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def workspace(conn, company_id, args):
    from .engine import load_counterparty_aliases
    data = rows(conn, company_id)
    relation = args.get('relation', 'contract_invoice')
    if relation not in RELATIONS:
        raise ValueError('未知匹配类型')
    links = [dict(r) for r in conn.execute('SELECT * FROM business_links WHERE company_id=? ORDER BY id DESC', (company_id,))]
    left_table, right_table = RELATIONS[relation]
    alias_map = load_counterparty_aliases(conn, company_id)
    category_map = funds.categories(conn, company_id)
    filters = {table: args.get(key, '').strip().casefold() for table, key in
               (('contracts', 'contract_name'), ('invoice_rows', 'invoice_name'), ('bank_txns', 'bank_name'))}
    prefixes = {'contracts': 'contract', 'invoice_rows': 'invoice', 'bank_txns': 'bank'}
    fields = {
        'contracts': {'title':'name', 'number':'contract_no', 'party':'counterparty'},
        'invoice_rows': {'number':'inv_no', 'party':'counterparty'},
        'bank_txns': {'summary':'summary', 'reference':'txn_ref', 'party':'counterparty'},
    }
    usage = defaultdict(float)
    credit_usage = defaultdict(float)
    invoice_by_id = {r['id']: r for r in data['invoice_rows']} if relation == 'invoice_bank' else {}
    bank_by_id = {r['id']: r for r in data['bank_txns']} if relation == 'invoice_bank' else {}
    for link in links:
        if link['relation'] != relation:
            continue
        if relation == 'invoice_bank':
            invoice, bank = invoice_by_id.get(link['left_id']), bank_by_id.get(link['right_id'])
            if not invoice or not bank or '作废' in invoice.get('status', ''):
                continue
            usage['left_id', link['left_id']] += link['amount']
            same_side = signed_side('invoice_rows', invoice, relation) == signed_side('bank_txns', bank, relation)
            usage['right_id', link['right_id']] += link['amount'] if same_side else -link['amount']
            if not same_side:
                credit_usage[link['right_id']] += link['amount']
        else:
            for column in ('left_id', 'right_id'):
                usage[column, link[column]] += link['amount']
    contract_usage = contract_invoice_usage(conn, company_id) if relation == 'contract_invoice' else {}

    def decorate(table, raw, column):
        result = []
        prefix = prefixes[table]
        contains = [(field, args.get(f'{prefix}_{key}', '').strip().casefold())
                    for key, field in fields[table].items()]
        low_date, high_date = args.get(prefix+'_date_from'), args.get(prefix+'_date_to')
        from .business_data import clean_number
        low_amount, high_amount = (clean_number(args[key]) if args.get(key) else None
                                   for key in (prefix+'_amount_min', prefix+'_amount_max'))
        for row in raw:
            amount = total(table, row)
            if table == 'invoice_rows' and '作废' in row['status']:
                continue
            used = round(usage[column, row['id']], 2)
            credit_remaining = 0
            if table == 'contracts' and relation == 'contract_invoice':
                net, credit = contract_usage.get(row['id'], (0, 0))
                used = net
                credit_remaining = round(max(0, amount - credit), 2)
            elif table == 'bank_txns' and relation == 'invoice_bank':
                credit_remaining = round(max(0, amount - credit_usage[row['id']]), 2)
            remaining = round(abs(amount) - (max(0, used) if table == 'contracts' and relation == 'contract_invoice' else used), 2)
            title = row.get('name') or row.get('inv_no') or row.get('summary') or str(row['id'])
            item = dict(id=row['id'], name=title, counterparty=row.get('counterparty') or '',
                        summary=row.get('summary') or '',
                        amount=amount, matched=used, remaining=remaining, project_id=row.get('project_id'),
                        credit_remaining=credit_remaining,
                        date=row.get('inv_date') or row.get('txn_date') or row.get('sign_date') or '',
                        number=row.get('contract_no') or row.get('inv_no') or row.get('txn_ref') or '',
                        side=signed_side(table, row, relation), status=row.get('status', ''),
                        needs_invoice=table != 'bank_txns' or funds.needs_invoice(row, category_map))
            kw = filters[table] or args.get('keyword', '').strip().casefold()
            if kw and kw not in (title + ' ' + item['counterparty']).casefold():
                continue
            if any(value and (not invoice_number_matches(row['inv_no'], row['detail_json'], value)
                              if table == 'invoice_rows' and field == 'inv_no'
                              else value not in str(row.get(field) or '').casefold()) for field, value in contains):
                continue
            if low_date and item['date'] < low_date or high_date and item['date'] > high_date:
                continue
            if low_amount is not None and amount < low_amount or high_amount is not None and amount > high_amount:
                continue
            if args.get('direction') and item['side'] != (args['direction'] == 'in'):
                continue
            state = args.get('state')
            if state == 'unmatched':
                if relation == 'contract_invoice' and table == 'contracts':
                    if max(remaining, credit_remaining) <= .001:
                        continue
                elif remaining <= .001:
                    continue
            elif state == 'matched' and not used:
                continue
            result.append(item)
        return result
    left = decorate(left_table, data[left_table], 'left_id')
    right = decorate(right_table, data[right_table], 'right_id')
    if relation == 'contract_invoice' and not any(r['amount'] < 0 and r['remaining'] > 0 for r in right):
        left = [r for r in left if r['remaining'] > 0 or args.get('state') != 'unmatched']
    eligible = [r for r in right if r['amount'] > 0] if relation == 'contract_invoice' else right
    candidates = suggest_links(left, eligible, relation, alias_map)
    if relation == 'invoice_bank':
        existing = {(c['left_id'], c['right_id']) for c in candidates}
        for item in contract_path_suggestions(links, left, right):
            if (item['left_id'], item['right_id']) not in existing:
                candidates.append(item)
                existing.add((item['left_id'], item['right_id']))
    left_lookup = {r['id']: r for r in data[left_table]}
    right_lookup = {r['id']: r for r in data[right_table]}
    relation_links = []
    for link in links:
        if link['relation'] == relation:
            for side, lookup, column in [('left',left_lookup,'left_id'),('right',right_lookup,'right_id')]:
                r = lookup.get(link[column], {})
                link[side+'_name'] = r.get('name') or r.get('inv_no') or r.get('summary') or '#' + str(link[column])
                link[side+'_party'] = r.get('counterparty') or ''
                link[side+'_date'] = r.get('sign_date') or r.get('inv_date') or r.get('txn_date') or ''
                link[side+'_number'] = r.get('contract_no') or r.get('inv_no') or r.get('txn_ref') or ''
            link['side'] = signed_side(left_table, left_lookup.get(link['left_id'], {}), relation)
            invoice = (left_lookup.get(link['left_id']) if relation == 'invoice_bank'
                       else right_lookup.get(link['right_id']) if relation == 'contract_invoice' else None)
            link['display_amount'] = -link['amount'] if invoice and invoice['amount'] < 0 else link['amount']
            relation_links.append(link)

    def link_arg(key):
        return args.get(key, '').strip()

    from .business_data import clean_number
    link_filters = {
        'left': link_arg('link_left').casefold(), 'left_party': link_arg('link_left_party').casefold(),
        'right': link_arg('link_right').casefold(), 'right_party': link_arg('link_right_party').casefold(),
        'left_date_from': link_arg('link_left_date_from'), 'left_date_to': link_arg('link_left_date_to'),
        'right_date_from': link_arg('link_right_date_from'), 'right_date_to': link_arg('link_right_date_to'),
        'side': link_arg('link_side'),
        'amount_min': clean_number(link_arg('link_amount_min')) if link_arg('link_amount_min') else None,
        'amount_max': clean_number(link_arg('link_amount_max')) if link_arg('link_amount_max') else None,
        'created_from': link_arg('link_created_from'), 'created_to': link_arg('link_created_to'),
    }

    def link_matches(link):
        if link_filters['left'] and link_filters['left'] not in (link['left_name'] + ' ' + link['left_number']).casefold():
            return False
        if link_filters['left_party'] and link_filters['left_party'] not in link['left_party'].casefold():
            return False
        if link_filters['left_date_from'] and (not link['left_date'] or link['left_date'] < link_filters['left_date_from']):
            return False
        if link_filters['left_date_to'] and (not link['left_date'] or link['left_date'] > link_filters['left_date_to']):
            return False
        if link_filters['right'] and link_filters['right'] not in (link['right_name'] + ' ' + link['right_number']).casefold():
            return False
        if link_filters['right_party'] and link_filters['right_party'] not in link['right_party'].casefold():
            return False
        if link_filters['right_date_from'] and (not link['right_date'] or link['right_date'] < link_filters['right_date_from']):
            return False
        if link_filters['right_date_to'] and (not link['right_date'] or link['right_date'] > link_filters['right_date_to']):
            return False
        if link_filters['side'] and link['side'] != (link_filters['side'] == 'in'):
            return False
        if link_filters['amount_min'] is not None and link['display_amount'] < link_filters['amount_min']:
            return False
        if link_filters['amount_max'] is not None and link['display_amount'] > link_filters['amount_max']:
            return False
        created = (link.get('created_at') or '')[:10]
        if link_filters['created_from'] and (not created or created < link_filters['created_from']):
            return False
        if link_filters['created_to'] and (not created or created > link_filters['created_to']):
            return False
        return True

    visible_links = [link for link in relation_links if link_matches(link)]
    by_contract = {c['id']: c for c in data['contracts']}
    coverage = allocation_snapshot(data, links, category_map)['contracts']
    nodes = payment_nodes(conn, company_id, by_contract, coverage)
    all_left = [a for a in left if a['status'] != 'terminated' and '作废' not in a['status']]
    pending = lambda a: 0 if a['remaining'] <= 0 else (a['remaining'] if a['amount'] >= 0 else -a['remaining'])
    return dict(success=True, left=left, right=right, links=visible_links,
                candidates=candidates, nodes=nodes, contracts=[dict(id=c['id'], name=c['name'], total_amount=c['total_amount']) for c in data['contracts']],
                summary=dict(linked=sum(l['display_amount'] for l in relation_links),
                             unmatched=sum(pending(a) for a in all_left), overdue=sum(n['state'] == '已逾期' for n in nodes)))


def payment_nodes(conn, company_id, contracts, coverage, contract_id=None):
    sql = 'SELECT * FROM performance_nodes WHERE company_id=?'
    params = [company_id]
    if contract_id is not None:
        sql += ' AND contract_id=?'
        params.append(contract_id)
    sql += " ORDER BY COALESCE(due_date,'')='', due_date, position, id"
    today = date.today().isoformat()
    balances, nodes = {}, []
    for record in conn.execute(sql, params):
        node = dict(record)
        cid = node['contract_id']
        contract = contracts.get(cid)
        if not contract:
            continue
        cash = balances.setdefault(cid, max(0, coverage[cid]['cash']))
        node['covered'] = round(min(node['amount'], cash), 2)
        balances[cid] = max(0, round(cash - node['covered'], 2))
        node['remaining'] = round(node['amount'] - node['covered'], 2)
        node['contract_name'] = contract['name']
        if contract['status'] == 'terminated':
            node['state'] = '已终止'
        elif node['amount_pending']:
            node['amount'] = None
            node['state'] = '待补金额'
        elif not node['remaining']:
            node['state'] = '已完成'
        elif not node['due_date']:
            node['state'] = '待补日期'
        else:
            node['state'] = '已逾期' if node['due_date'] < today else '待履约'
        nodes.append(node)
    return sorted(nodes, key=lambda node: (node['contract_id'], node['position'], node['id'])) if contract_id else nodes


def allocation_snapshot(data, links, category_map):
    """Direct contract allocation has priority when a payment uses both matching paths."""
    invoices = {i['id']: i for i in data['invoice_rows'] if '作废' not in i['status'] and i['amount']}
    contracts = {c['id']: c for c in data['contracts'] if c['status'] != 'terminated'}
    banks = {b['id']: b for b in data['bank_txns']}
    by_invoice, by_bank, direct = defaultdict(list), defaultdict(list), defaultdict(list)
    bank_invoice_net = defaultdict(float)
    coverage = defaultdict(lambda: dict(invoice=0, cash=0, no_invoice=0))
    paid = defaultdict(float)
    for link in links:
        left, right, amount = link['left_id'], link['right_id'], link['amount']
        if link['relation'] == 'contract_invoice' and left in contracts and right in invoices:
            by_invoice[right].append((left, amount))
            coverage[left]['invoice'] += amount if invoices[right]['amount'] > 0 else -amount
        elif link['relation'] == 'contract_bank' and left in contracts and right in banks:
            direct[right].append((left, amount))
            coverage[left]['cash'] += amount
            if not funds.needs_invoice(banks[right], category_map):
                coverage[left]['no_invoice'] += amount
        elif link['relation'] == 'invoice_bank' and left in invoices and right in banks and funds.needs_invoice(banks[right], category_map):
            by_bank[right].append((left, amount))
            same_side = signed_side('invoice_rows', invoices[left], 'invoice_bank') == signed_side('bank_txns', banks[right], 'invoice_bank')
            bank_invoice_net[right] += amount if same_side else -amount
            paid[left] += amount
    remainder = {}
    for bank_id, bank in banks.items():
        available = max(0, bank['amount'] - sum(amount for _, amount in direct[bank_id]))
        invoice_paid = bank_invoice_net[bank_id]
        scale = min(1, available / invoice_paid) if invoice_paid > 0 else 0
        remainder[bank_id] = scale
        for invoice_id, amount in by_bank[bank_id]:
            for contract_id, covered in by_invoice[invoice_id]:
                coverage[contract_id]['cash'] += amount * scale * covered / invoices[invoice_id]['amount']
    return dict(contracts=coverage, invoice_contracts=by_invoice, bank_contracts=direct,
                bank_invoices=by_bank, bank_invoice_net=dict(bank_invoice_net), bank_scale=remainder, paid=paid)


def contract_coverage(conn, company_id, contract_id):
    links = conn.execute('SELECT * FROM business_links WHERE company_id=?', (company_id,))
    snapshot = allocation_snapshot(rows(conn, company_id), links, funds.categories(conn, company_id))
    result = snapshot['contracts'][contract_id]
    return dict(invoice=round(result['invoice'], 2), cash=round(result['cash'], 2))


def reconciliation(conn, company_id, matched_invoices=()):
    data = rows(conn, company_id)
    categories = funds.categories(conn, company_id)
    links = [dict(r) for r in conn.execute('SELECT * FROM business_links WHERE company_id=?', (company_id,))]
    snapshot = allocation_snapshot(data, links, categories)
    inferred = [(invoice['id'], payment) for invoice in matched_invoices for payment in invoice.get('matched_payments', ())
                if not snapshot['paid'][invoice['id']]]
    inferred_bank = {p['id']: p['amount'] for _, p in inferred}
    inferred_invoice = {invoice_id: p['amount'] for invoice_id, p in inferred}
    details = dict(contracts=[], bank=[], invoices=[])
    for contract in data['contracts']:
        if contract['status'] == 'terminated':
            continue
        item = snapshot['contracts'][contract['id']]
        excluded = max(item['no_invoice'], contract.get('non_invoice_amount') or 0)
        missing = max(0, contract['total_amount'] - item['invoice'] - excluded)
        unpaid = max(0, contract['total_amount'] - item['cash'])
        details['contracts'].append(dict(id=contract['id'], name=contract['name'], side=contract['direction'],
                                         missing=round(missing, 2), unpaid=round(unpaid, 2)))
    for bank in data['bank_txns']:
        if not funds.needs_invoice(bank, categories):
            continue
        rid = bank['id']
        direct = sum(amount for _, amount in snapshot['bank_contracts'][rid])
        invoiced = snapshot['bank_invoice_net'].get(rid, 0) + inferred_bank.get(rid, 0)
        missing = round(max(0, bank['amount'] - max(direct, invoiced)), 2)
        if missing:
            details['bank'].append(dict(id=rid, name=bank['counterparty'] or bank['summary'] or bank['txn_date'], counterparty=bank['counterparty'],
                                        date=bank['txn_date'], side=bank['direction'], missing=missing))
    for invoice in data['invoice_rows']:
        amount = invoice['amount']
        if amount <= 0 or '作废' in invoice['status']:
            continue
        rid = invoice['id']
        contractual = sum(value for _, value in snapshot['invoice_contracts'][rid])
        paid = snapshot['paid'][rid] + inferred_invoice.get(rid, 0)
        unpaid = round(max(0, amount - paid) * max(0, amount - contractual) / amount, 2)
        if unpaid:
            details['invoices'].append(dict(id=rid, name=invoice['counterparty'], invoice_no=invoice['inv_no'],
                                            date=invoice['inv_date'], side=invoice['kind'], unpaid=unpaid))
    return details


def project_allocations(conn, company_id):
    """Derived project allocations; explicit ledger project overrides all links."""
    data = rows(conn, company_id)
    contracts = {c['id']: c for c in data['contracts']}
    invoices = {i['id']: i for i in data['invoice_rows']}
    result = {'invoice': {}, 'bank': {}}
    links = conn.execute('SELECT * FROM business_links WHERE company_id=?', (company_id,))
    snapshot = allocation_snapshot(data, links, funds.categories(conn, company_id))
    for inv in invoices.values():
        result['invoice'][inv['id']] = [(contracts[cid].get('project_id'), amount if inv['amount'] > 0 else -amount)
                                        for cid, amount in snapshot['invoice_contracts'][inv['id']]]
    for bank in data['bank_txns']:
        rid = bank['id']
        allocations = [(contracts[cid].get('project_id'), amount) for cid, amount in snapshot['bank_contracts'][rid]]
        for inv_id, used in snapshot['bank_invoices'][rid]:
            inv = invoices[inv_id]
            amount = used * snapshot['bank_scale'][rid]
            if signed_side('invoice_rows', inv, 'invoice_bank') != signed_side('bank_txns', bank, 'invoice_bank'):
                amount = -amount
            if not amount:
                continue
            invoice_project = inv['project_id'] or inv.get('project')
            if invoice_project:
                allocations.append((invoice_project, amount))
            else:
                fractions = [(pid, amount * value / inv['amount']) for pid, value in result['invoice'][inv_id]]
                allocations.extend(fractions)
                unassigned = amount - sum(value for _, value in fractions)
                if abs(unassigned) > .001:
                    allocations.append((None, unassigned))
        if allocations:
            result['bank'][bank['id']] = allocations
    return result


def match_invoices(invoice_rows, bank_rows, direction, conn=None, company_id=1):
    """Explicit allocations take priority; unallocated records retain legacy matching."""
    from .engine import _name_similar, AMOUNT_TOLERANCE, MATCH_WINDOW_DAYS
    links = [dict(r) for r in conn.execute('SELECT * FROM business_links WHERE company_id=?', (company_id,))] if conn is not None else []
    manual_bank = {l['right_id'] for l in links if l['relation'] in {'invoice_bank', 'contract_bank'}}
    category_map = funds.categories(conn, company_id) if conn is not None else {}
    bank_map = {b['id']: b for b in bank_rows if funds.needs_invoice(b, category_map)}
    used, matched_total = set(manual_bank), 0
    for inv in invoice_rows:
        payments = [(bank_map[l['right_id']], l['amount']) for l in links
                    if l['relation'] == 'invoice_bank' and l['left_id'] == inv['id'] and l['right_id'] in bank_map]
        # Once explicitly handled, even a partial payment must not be counted again by heuristics.
        if not payments and inv['amount'] > 0:
            for b in bank_map.values():
                if b['id'] in used or b['direction'] != direction:
                    continue
                if abs(b['amount'] - inv['amount']) > AMOUNT_TOLERANCE or not _name_similar(inv['counterparty'], b['counterparty'] or ''):
                    continue
                try:
                    near = abs((date.fromisoformat(inv['inv_date']) - date.fromisoformat(b['txn_date'])).days) <= MATCH_WINDOW_DAYS
                except (ValueError, TypeError):
                    continue
                if near:
                    payments = [(b, min(b['amount'], inv['amount']))]
                    used.add(b['id'])
                    break
        paid = min(abs(inv['amount']), sum(p[1] for p in payments))
        if inv['amount'] < 0:
            paid = -paid
        inv['matched_amount'] = round(paid, 2)
        inv['remaining_amount'] = round(inv['amount'] - paid, 2)
        inv['matched'] = bool(paid and abs(inv['remaining_amount']) <= .01)
        inv['matched_payments'] = [dict(id=b['id'], date=b['txn_date'], amount=amount) for b, amount in payments]
        if payments:
            inv['matched_txn_id'], inv['matched_txn_date'] = payments[0][0]['id'], payments[0][0]['txn_date']
        matched_total += paid
    return invoice_rows, round(matched_total, 2)
