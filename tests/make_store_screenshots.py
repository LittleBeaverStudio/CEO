"""Regenerate Microsoft Store screenshots in LIGHT theme at 1920x1080.

Uses a temporary CEO_APP_HOME so the live user database is untouched.
Run: python tests/make_store_screenshots.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = Path(tempfile.mkdtemp(prefix='ceo_store_shots_'))
os.environ['CEO_APP_HOME'] = str(TEMP)
os.environ['CEO_API_PORT'] = '18889'

from openpyxl import Workbook
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
from backend.api_server import app

OUT = ROOT / 'microsoft_store_v1.0.9' / 'screenshots'
TODAY = date.today()
OWN = '火星探索科技有限公司'
TAX = '91110000123456789X'
PARTIES = [
    ('星际建设有限公司', '91110000987654321X'),
    ('深蓝信息技术有限公司', '91110000888888888X'),
    ('远景供应链有限公司', '91110000777777777X'),
    ('新纪元设备制造有限公司', '91110000666666666X'),
    ('恒信咨询服务有限公司', '91110000555555555X'),
    ('绿洲建材有限公司', '91110000444444444X'),
    ('北辰物流有限公司', '91110000333333333X'),
    ('启明星科技有限公司', '91110000222222222X'),
]


def d(offset):
    return (TODAY - timedelta(days=offset)).isoformat()


def invoice_wb(kind):
    """kind: issue = 我方开票(应收); receive = 取得发票(应付)."""
    wb = Workbook()
    ws = wb.active
    ws.title = '发票基础信息'
    heads = ['发票号码', '开票日期', '销方名称', '销方识别号', '购买方名称', '购方识别号',
             '金额', '税额', '价税合计', '发票状态', '发票票种', '是否正数发票']
    ws.append(heads)
    rows = []
    for i in range(46):
        party, party_tax = PARTIES[i % len(PARTIES)]
        amount = round(1800 + (i * 937) % 24000 + (i % 4) * 120.5, 2)
        tax = round(amount * 0.13, 2)
        total = round(amount + tax, 2)
        if kind == 'issue':
            seller, seller_tax, buyer, buyer_tax = OWN, TAX, party, party_tax
            no = f'ISSUE{2026000000000000 + i:010d}'
        else:
            seller, seller_tax, buyer, buyer_tax = party, party_tax, OWN, TAX
            no = f'RECV{2026000000000000 + i:010d}'
        rows.append([no, d(i * 4 + 3), seller, seller_tax, buyer, buyer_tax,
                     amount, tax, total, '正常', '增值税专用发票', '是'])
        ws.append(rows[-1])
    items = wb.create_sheet('信息汇总表')
    items.append(heads + ['货物或应税劳务名称', '数量', '单价', '规格型号', '税率'])
    for r in rows:
        items.append(r + ['设备及服务', 1, r[6], 'A', '13%'])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def bank_wb():
    wb = Workbook()
    ws = wb.active
    ws.append(['账户名称: ' + OWN])
    ws.append(['查询账号: 6222000011112222'])
    ws.append(['交易日期', '借贷标志', '借方金额', '贷方金额', '对方单位', '摘要', '交易后余额', '交易流水号'])
    balance = 3480000.0
    rows = []
    for i in range(72):
        party = PARTIES[i % len(PARTIES)][0]
        incoming = i % 3 != 0
        amount = round(1800 + (i * 1373) % 36000 + (i % 5) * 33.3, 2)
        if i % 11 == 0:
            party, amount, incoming = '工资社保专户', round(38000 + (i * 17) % 4000, 2), False
        elif i % 13 == 0:
            party, amount, incoming = '国家税务总局', round(9000 + (i * 23) % 3000, 2), False
        balance = balance + amount if incoming else balance - amount
        rows.append([d(i % 180), '贷' if incoming else '借', None if incoming else amount,
                     amount if incoming else None, party,
                     '销售回款' if incoming else ('工资发放' if '工资' in party else ('缴纳税款' if '税务' in party else '采购付款')),
                     round(balance, 2), f'REF-{i:04d}'])
        ws.append(rows[-1])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def post(client, path, payload):
    r = client.post(path, json=payload)
    assert r.status_code == 200 and r.get_json().get('success', True), (path, r.status_code, r.get_json())
    return r.get_json()


def upload(client, path, raw, filename, **fields):
    data = dict(company_id=str(cid), file=(io.BytesIO(raw), filename), **fields)
    r = client.post(path, data=data, content_type='multipart/form-data')
    assert r.status_code == 200 and r.get_json().get('success', True), (path, r.get_json())
    return r.get_json()


client = app.test_client()
created = client.post('/api/companies', json=dict(name=OWN, tax_no=TAX)).get_json()
cid = created['company']['id']

(TEMP / 'bank.xlsx').write_bytes(bank_wb())
upload(client, '/api/import/bank', (TEMP / 'bank.xlsx').read_bytes(), '银行流水.xlsx')
upload(client, '/api/import/invoice', invoice_wb('issue'), '开具发票.xlsx', kind='issue')
upload(client, '/api/import/invoice', invoice_wb('receive'), '取得发票.xlsx', kind='receive')

projects = ['火星基地一期', '深空探测设备', '恒星数据平台', '轨道实验室']
project_ids = {}
for name in projects:
    res = post(client, '/api/projects', dict(company_id=cid, name=name))
    project_ids[name] = res.get('project', {}).get('id') or res.get('id')

contracts = [
    ('火星基地建设总包', 'sell', '星际建设有限公司', 3860000, '火星基地一期', 'active'),
    ('深空探测仪采购', 'buy', '启明星科技有限公司', 1240000, '深空探测设备', 'active'),
    ('数据平台技术服务', 'sell', '深蓝信息技术有限公司', 960000, '恒星数据平台', 'active'),
    ('轨道实验室设备供应', 'sell', '新纪元设备制造有限公司', 2180000, '轨道实验室', 'active'),
    ('供应链年度框架', 'buy', '远景供应链有限公司', 730000, '火星基地一期', 'active'),
    ('咨询服务协议', 'buy', '恒信咨询服务有限公司', 380000, '恒星数据平台', 'done'),
]
for name, direction, party, amount, project, status in contracts:
    post(client, '/api/contracts', dict(company_id=cid, name=name, direction=direction, counterparty=party,
         total_amount=amount, project_id=project_ids.get(project), status=status,
         sign_date=d(120), period_start=d(115), period_end=d(-60)))

for name, amount, day in [('办公室租金', 18000, 5), ('员工薪酬', 96000, 10),
                          ('社保公积金', 26000, 15), ('水电物业', 4500, 8)]:
    post(client, '/api/config/fixed-expenses', dict(name=name, monthly_amount=amount, day_of_month=day))

server = make_server('127.0.0.1', 0, app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f'http://127.0.0.1:{server.server_port}'
OUT.mkdir(parents=True, exist_ok=True)

shots = [
    ('01-import.png', 'import', None),
    ('02-bank-ledger.png', 'bank-ledger', None),
    ('03-invoice-ledger.png', 'invoice-ledger', None),
    ('04-contract-ledger.png', 'contracts', None),
    ('06-ai-briefing.png', 'ai', None),
    ('08-cash-runway.png', 'dashboard', 0),
    ('09-receivables-aging.png', 'dashboard', 900),
    ('10-payables-spending.png', 'dashboard', 1750),
    ('11-spending-details.png', 'dashboard', 2600),
    ('13-settings.png', 'settings', None),
    ('14-help-skill.png', 'help', None),
]

print('DATA_READY url=' + url + ' cid=' + str(cid) + ' tmp=' + str(TEMP), flush=True)
# Keep the server alive until the Node screenshot client is done.
# Node client writes a DONE flag file.
flag = TEMP / 'SHOTS_DONE'
try:
    while not flag.exists():
        import time
        time.sleep(0.5)
finally:
    server.shutdown()
print('DONE')
