"""Company-scoped fund categories and per-transaction invoice policy."""
from uuid import uuid4


BUILTINS = (
    ('sale', '销售收入', 1, ('销售回款', '销售货款')),
    ('purchase', '采购款', 1, ('采购款', '材料款')),
    ('service', '服务费', 1, ('服务费', '咨询费', '技术服务')),
    ('construction', '工程款', 1, ('工程款', '工程进度款')),
    ('rent', '租金', 1, ('租金', '房租')),
    ('payroll', '工资社保', 0, ('工资', '薪酬', '社保', '公积金')),
    ('tax', '税费', 0, ('国库', '税款', '税费', '缴税', '扣税')),
    ('interest', '利息收入', 0, ('结息', '利息收入', '存款利息')),
    ('transfer', '内部划转', 0, ('内部划转', '资金归集', '同名转账')),
    ('intercompany', '往来款', 0, ('往来款',)),
    ('deposit', '押金', 0, ('押金',)),
    ('retention', '质保金', 0, ('质保金',)),
    ('other', '其他', 1, ()),
)
CLASSIFICATION_RULES = sorted(BUILTINS, key=lambda rule: rule[2])


def categories(conn, company_id):
    result = {key: dict(category_key=key, name=name, needs_invoice=bool(needs), builtin=True)
              for key, name, needs, _ in BUILTINS}
    for row in conn.execute('SELECT category_key,name,needs_invoice FROM fund_categories WHERE company_id=? ORDER BY rowid',
                            (company_id,)):
        key, name, needs = row
        result[key] = dict(category_key=key, name=name, needs_invoice=bool(needs), builtin=key in result)
    return result


def save_category(conn, company_id, payload):
    name = str(payload.get('name') or '').strip()
    key = payload.get('category_key') or uuid4().hex
    needs = payload.get('needs_invoice')
    current = categories(conn, company_id)
    if not name or not isinstance(needs, bool):
        raise ValueError('请填写业务类别及发票默认值')
    if any(item['name'] == name and other != key for other, item in current.items()):
        raise ValueError('业务类别名称已存在')
    if payload.get('category_key') and key not in current:
        raise ValueError('业务类别不存在')
    conn.execute('''INSERT INTO fund_categories(company_id,category_key,name,needs_invoice)
        VALUES(?,?,?,?) ON CONFLICT(company_id,category_key)
        DO UPDATE SET name=excluded.name, needs_invoice=excluded.needs_invoice''',
        (company_id, key, name, int(needs)))


def category_key(row):
    return effective_category(row.get('category_key'), row.get('summary'))


def effective_category(key, summary):
    if key:
        return key
    summary = summary or ''
    # Guarantees take precedence over generic project or service wording.
    for key, _, _, words in CLASSIFICATION_RULES:
        if any(word in summary for word in words):
            return key
    return ''


def needs_invoice(row, category_map):
    override = row.get('invoice_override')
    if override is not None:
        return bool(override)
    return category_map.get(category_key(row), {}).get('needs_invoice', True)
