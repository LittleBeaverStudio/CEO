"""Regression coverage for real documents, invoice views, allocations and UI.

Run as a standalone script, like the existing smoke/e2e suites. All writes use
a temporary CEO_APP_HOME; the user's live database and the sibling apps are untouched.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = Path(tempfile.mkdtemp(prefix='ceo_workbench_'))
os.environ['CEO_APP_HOME'] = str(TEMP)
os.environ['CEO_API_PORT'] = '18879'
from openpyxl import Workbook
from backend.api_server import app, DB_PATH
from backend import engine
from backend.config import APP_VERSION

ARTIFACTS = ROOT / 'tests/artifacts' / ('v' + APP_VERSION)
TODAY = date.today().isoformat()
OWN = '火星探索科技有限公司'
PARTY = '星际建设有限公司'


def workbook():
    wb = Workbook()
    ws = wb.active; ws.title = '发票基础信息'
    heads = ['发票号码','开票日期','销方名称','销方识别号','购买方名称','购方识别号','金额','税额','价税合计','发票状态','发票票种','是否正数发票']
    ws.append(heads)
    ws.append(['20260000000000000001',TODAY,OWN,'91110000123456789X',PARTY,'91110000987654321X',1000,130,1130,'正常','增值税专用发票','是'])
    ws.append(['20260000000000000002',TODAY,OWN,'91110000123456789X',PARTY,'91110000987654321X',-100,-13,-113,'正常','增值税专用发票','否'])
    items = wb.create_sheet('信息汇总表')
    items.append(heads + ['货物或应税劳务名称','数量','单价','规格型号','税率'])
    for amount, tax, name in [(600,78,'设备'),(400,52,'服务')]:
        items.append(['20260000000000000001',TODAY,OWN,'91110000123456789X',PARTY,'91110000987654321X',amount,tax,amount+tax,'正常','增值税专用发票','是',name,1,amount,'A','13%'])
    aux = wb.create_sheet('运输服务信息')
    aux.append(['发票号码','开票日期','运输工具种类','起运地','目的地'])
    aux.append(['20260000000000000001',TODAY,'公路','北京','上海'])
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def bank_workbook():
    wb = Workbook(); ws = wb.active
    ws.append(['账户名称: ' + OWN]); ws.append(['查询账号: 6222000011112222'])
    ws.append(['交易日期','借贷标志','借方金额','贷方金额','对方单位','摘要','交易后余额','交易流水号'])
    ws.append([TODAY,'贷',None,600,PARTY,'首款',600,'REF-001'])
    ws.append([TODAY,'贷',None,530,PARTY,'尾款',1130,'REF-002'])
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def contract_docx():
    lines = ['设备销售合同','合同编号：HT-2026-001','甲方（买方）：' + PARTY,'乙方（卖方）：' + OWN,
             '合同总金额：人民币 1130.00 元','签订日期：'+TODAY,'甲方应付乙方上述合同款。']
    xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
    xml += ''.join('<w:p><w:r><w:t>'+line+'</w:t></w:r></w:p>' for line in lines)
    xml += '</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,'w') as z: z.writestr('word/document.xml',xml)
    return buf.getvalue()


def receipt_pdf():
    import fitz
    doc = fitz.open(); page = doc.new_page()
    lines = ['中国工商银行 网上银行电子回单','交易流水号：REF-001','交易日期：'+TODAY,
             '付款人名称：'+PARTY,'收款人名称：'+OWN,'金额：600.00','用途：设备款']
    page.insert_text((50,70),'\n'.join(lines),fontname='china-s',fontsize=12)
    raw = doc.tobytes(); doc.close(); return raw


def invoice_xml():
    return f'''<Invoice><InvoiceNo>20260000000000000003</InvoiceNo><IssueDate>{TODAY}</IssueDate>
        <SellerName>{OWN}</SellerName><BuyerName>{PARTY}</BuyerName><TotalAmount>100</TotalAmount><TotalTax>13</TotalTax><TotalWithTax>113</TotalWithTax>
        <Item><ItemName>咨询服务</ItemName><Amount>100</Amount><TaxAmount>13</TaxAmount><Quantity>1</Quantity></Item></Invoice>'''.encode()


def certified_workbook(status='已勾选'):
    book = Workbook()
    sheet = book.active
    sheet.title = '发票'
    sheet.append(['用途确认信息'])
    sheet.append(['纳税人名称', OWN, '纳税人识别号', '91110000123456789X', '税款所属期', TODAY[:7].replace('-', '')])
    sheet.append(['数电发票号码', '勾选状态', '开票日期', '勾选时间', '有效抵扣税额'])
    sheet.append(['20260000000000000009', status, TODAY, TODAY, 26])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        response = self.client.post('/api/companies',json=dict(name=OWN,tax_no='91110000123456789X'))
        self.cid = response.json['company']['id']

    def post(self,path,payload,expected=200):
        response = self.client.post(path,json=dict(company_id=self.cid,**payload))
        self.assertEqual(response.status_code,expected,response.get_json())
        return response.get_json()

    def get(self,path,**params):
        response = self.client.get(path,query_string=dict(company_id=self.cid,**params))
        self.assertEqual(response.status_code,200,response.get_json())
        return response.get_json()

    def upload(self,path,raw,filename,**fields):
        response = self.client.post(path,data=dict(company_id=str(self.cid),file=(io.BytesIO(raw),filename),**fields))
        self.assertEqual(response.status_code,200,response.get_json())
        return response.get_json()

    def seed(self):
        self.upload('/api/import/invoice',workbook(),'发票清单.xlsx',kind='issue')
        self.upload('/api/import/bank',bank_workbook(),'银行流水.xlsx')
        return self.get('/api/ledger/invoice',sign='positive')['rows'][0],self.get('/api/ledger/bank')['rows']

    def test_invoice_views_and_reimport(self):
        self.upload('/api/import/invoice',workbook(),'税务导出.xlsx',kind='issue')
        master = self.get('/api/ledger/invoice')
        self.assertEqual(master['total'],2)
        self.assertEqual(master['summary']['issue']['amount'],1017)
        # 票种/状态必须跟号码一样从明细台账取到，不能留空
        self.assertTrue(all(r['invoice_type'] == '增值税专用发票' and r['status'] == '正常'
                            for r in master['rows']))
        self.assertEqual(self.get('/api/ledger/invoice', invoice_type='增值税专用发票')['total'],2)
        items = self.get('/api/ledger/invoice',mode='items')
        self.assertEqual(items['total'],2)
        self.assertEqual(sum(r['amount'] for r in items['rows']),1130)
        self.assertEqual(self.get('/api/ledger/invoice',mode='items',item_name='设备')['total'],1)
        raw = self.get('/api/ledger/invoice',mode='raw')
        self.assertEqual(raw['rows'][0]['raw']['起运地'],'北京')
        self.assertEqual(self.get('/api/ledger/invoice',mode='raw',sheet_name='运输服务信息')['total'],1)
        self.assertEqual(self.get('/api/ledger/invoice',sign='negative')['rows'][0]['amount'],-113)
        self.assertEqual(self.get('/api/ledger/invoice',net_min=900)['total'],1)
        self.upload('/api/import/invoice',workbook(),'税务导出.xlsx',kind='issue')
        self.assertEqual(self.get('/api/ledger/invoice')['total'],2)
        self.assertEqual(self.get('/api/ledger/invoice',mode='items')['total'],2)
        self.assertEqual(self.get('/api/ledger/invoice',mode='raw')['total'],1)

    def test_same_page_receipts_and_counterparty(self):
        import fitz

        project = self.post('/api/projects', {'name': '收款项目'})['project']
        account = '6222000011112222'
        self.post('/api/bank/accounts', {'account_no': account, 'account_name': '北京银行'})
        source = f'交易日期,贷方金额,对手方账号,对手方,交易流水号\n{TODAY},600,10000000001,{PARTY},REF-001\n{TODAY},530,10000000001,{PARTY},REF-002'
        self.upload('/api/import/bank', source.encode('utf-8-sig'), '流水.csv', account_no=account, project_id=str(project['id']))
        banks = self.get('/api/ledger/bank')['rows']
        self.assertTrue(all(r['counterparty'] == PARTY and r['account_name'] == '北京银行' and r['project_id'] == project['id'] for r in banks))

        with fitz.open() as doc:
            page = doc.new_page()
            for y, ref, amount in [(60, 'REF-001', 600), (310, 'REF-002', 530)]:
                page.insert_text((50, y), '\n'.join(['北京银行电子回单', f'交易流水号：{ref}', f'交易日期：{TODAY}',
                                 f'付款人名称：{PARTY}', f'收款人名称：{OWN}', f'金额：{amount:.2f}',
                                 '提示：电子回单仅作参考使用']), fontname='china-s', fontsize=12)
            raw = doc.tobytes()
        result = self.upload('/api/documents/receipt/import', raw, '一页两笔.pdf')['summary']
        self.assertEqual((result['inserted'], result['matched']), (2, 2))
        self.assertEqual(self.upload('/api/documents/receipt/import', raw, '一页两笔.pdf')['summary']['duplicated'], 2)
        self.assertTrue(all(len(r['receipts']) == 1 for r in self.get('/api/ledger/bank')['rows']))

    def test_contract_events_recalculate_effective_amount(self):
        project = self.post('/api/projects', {'name':'工程项目'})['project']
        self.post('/api/contract-categories', {'name':'装修改造','template':'construction','direction':'buy'})
        category = next(c for c in self.get('/api/contract-categories')['categories'] if c['name'] == '装修改造')
        name = '变更附件.txt'
        upload = self.upload('/api/documents/contract/attachment', b'change agreement', name)
        contract = self.post('/api/contracts', {'name':'办公室改造','direction':'buy','total_amount':1000,
                    'project_id':project['id'], 'category_key':category['category_key'], 'attachment_ids':[upload['document_id']],
                    'terms': {'cost': '1000', 'duration_days': '30'}, 'non_invoice_amount':100})['contract']
        path = f"/api/contracts/{contract['id']}"
        self.post(path + '/events', {'kind':'change','title':'补充协议','event_date':TODAY,'amount':200,
                                    'attachment_ids':[upload['document_id']]})
        detail = self.get(path + '/detail')
        self.assertEqual(detail['contract']['total_amount'], 1000)
        event = detail['events'][0]
        self.assertEqual(detail['attachments'][0]['file_name'], name)
        self.post(path + f"/events/{event['id']}/confirm", {})
        self.assertEqual(self.get(path + '/detail')['amended_amount'], 1200)
        self.post(path + '/events', {'kind':'settlement','event_date':TODAY,'amount':1100,'reason':'核减工程量'})
        settlement = self.get(path + '/detail')['events'][0]
        self.post(path + f"/events/{settlement['id']}/confirm", {})
        self.assertEqual(self.get(path + '/detail')['contract']['total_amount'], 1100)
        self.assertEqual(self.get('/api/dashboard')['dashboard']['reconciliation']['contracts'][0]['missing'], 1000)
        self.assertEqual(self.get('/api/project-stats')['stats']['projects'][0]['contract_buy'], 1100)
        self.post(path + f"/events/{settlement['id']}/revoke", {'reason':'待复核'})
        self.assertEqual(self.get(path + '/detail')['contract']['total_amount'], 1200)

    def test_certification_import_before_invoice(self):
        summary = self.upload('/api/import/invoice', certified_workbook(), '用途确认信息.xlsx', kind='certified')['summary']
        self.assertEqual((summary['inserted'], summary['unmatched']), (1, 1))
        self.assertEqual(self.get('/api/ledger/invoice')['total'], 0)
        wb = Workbook()
        ws = wb.active
        ws.title = '发票基础信息'
        ws.append(['数电发票号码', '开票日期', '销方名称', '购买方名称', '价税合计', '税额', '发票状态', '发票票种'])
        ws.append(['20260000000000000009', TODAY, PARTY, OWN, 226, 26, '正常', '增值税专用发票'])
        output = io.BytesIO()
        wb.save(output)
        self.upload('/api/import/invoice', output.getvalue(), '取得发票.xlsx', kind='receive')
        row = self.get('/api/ledger/invoice', usage_state='已勾选')['rows'][0]
        self.assertEqual(row['deduct_tax'], 26)
        view = self.get('/api/dashboard')['dashboard']['invoice_usage']
        self.assertEqual(view['coverage'][-1]['tax'], 26)
        self.assertEqual(view['timing'][-1]['days'], 0)
        self.assertEqual([r['count'] for r in view['audit']], [1, 0, 0])
        self.upload('/api/import/invoice', certified_workbook('未勾选'), '用途确认信息.xlsx', kind='certified')
        self.assertEqual(self.get('/api/ledger/invoice', usage_state='未勾选')['total'], 1)

    def test_fund_categories_and_party_filters(self):
        inv, banks = self.seed()
        bank = banks[0]
        contract = self.post('/api/contracts', dict(name='设备合同', direction='sell', counterparty='百度公司', total_amount=1130))['contract']
        self.post('/api/funds/' + str(bank['id']), {'counterparty': '北京百度网讯科技有限公司', 'category_key': 'deposit'})
        ws = self.get('/api/performance', relation='invoice_bank', invoice_name=PARTY, bank_name='北京百度网讯')
        self.assertEqual({r['id'] for r in ws['right']}, {bank['id']})
        self.assertIn(inv['id'], {r['id'] for r in ws['left']})
        self.assertFalse(ws['right'][0]['needs_invoice'])
        filtered = self.get('/api/performance', relation='invoice_bank', invoice_number=inv['inv_no'],
                            invoice_party=PARTY, bank_party='北京百度网讯', bank_date_from=TODAY,
                            bank_date_to=TODAY, bank_amount_min=str(bank['amount']), bank_amount_max=str(bank['amount']))
        self.assertEqual([row['id'] for row in filtered['left']], [inv['id']])
        self.assertEqual([row['id'] for row in filtered['right']], [bank['id']])
        self.assertEqual(self.get('/api/performance', relation='invoice_bank', bank_party='北京百度网讯',
                                  bank_amount_min=str(bank['amount'] + 1))['right'], [])
        allocation = dict(relation='invoice_bank', left_id=inv['id'], right_id=bank['id'], amount=bank['amount'])
        self.post('/api/performance', allocation, 400)
        self.post('/api/funds/' + str(bank['id']), {'invoice_override': 1})
        self.post('/api/performance', allocation)
        ws = self.get('/api/performance', relation='contract_invoice', contract_name='百度公司', invoice_name=PARTY)
        self.assertEqual(ws['left'][0]['id'], contract['id'])
        self.post('/api/funds/' + str(bank['id']), {'invoice_override': 0}, 400)
        self.post('/api/funds/' + str(bank['id']), {'invoice_override': 0, 'clear_invoice_links': True})
        row = next(r for r in self.get('/api/ledger/bank')['rows'] if r['id'] == bank['id'])
        self.assertFalse(row['needs_invoice'])
        self.assertFalse(row['invoice_links'])
        self.assertNotIn(bank['id'], {r['id'] for r in self.get('/api/dashboard')['dashboard']['reconciliation']['bank']})

    def test_multi_page_receipts(self):
        import fitz
        original = fitz.open(stream=receipt_pdf(),filetype='pdf')
        original.insert_pdf(fitz.open(stream=receipt_pdf(),filetype='pdf'))
        raw = original.tobytes(); original.close()
        response = self.upload('/api/documents/receipt/import',raw,'合并回单.pdf')
        self.assertEqual(response['summary']['inserted'],2)
        self.assertEqual(len(self.get('/api/receipts')['rows']),2)
        self.assertEqual(self.upload('/api/documents/receipt/import',raw,'合并回单.pdf')['summary']['duplicated'],2)

    def test_image_receipt_ocr(self):
        import fitz
        self.upload('/api/import/bank',bank_workbook(),'流水.xlsx')
        with fitz.open(stream=receipt_pdf(),filetype='pdf') as doc:
            image = doc[0].get_pixmap(matrix=fitz.Matrix(3,3)).tobytes('png')
        parsed = self.upload('/api/documents/receipt/import',image,'回单图片.png')
        self.assertEqual(parsed['fields']['amount'],600)
        self.assertEqual(parsed['summary']['matched'],1)

    def test_payment_plan_recognition_and_detail(self):
        from backend.contract_payments import extract_payment_plan
        plan = extract_payment_plan('\n'.join([
            '10.付款方式',
            '首付款：于2025年3月10日前支付合同金额的30%。',
            '第二次付款：验收后30天内支付至合同金额的75%。',
            '第三次付款：付款日期：2027-05-01，支付人民币200元。',
            '质保金：合同金额的5%作为质量保证金。',
            '11.附则',
        ]), 1000)
        self.assertEqual([(r['name'], r['amount'], r['due_date']) for r in plan],
                         [('首付款', 300, '2025-03-10'), ('第二次付款', 450, ''),
                          ('第三次付款', 200, '2027-05-01'), ('质保金', 50, '')])
        contract = self.post('/api/contracts', dict(name='验收合同', direction='sell', total_amount=1000,
                                                   counterparty=PARTY, payment_plan=plan))['contract']
        path = f"/api/contracts/{contract['id']}"
        detail = self.get(path + '/detail')
        self.assertEqual(detail['overdue_amount'], 300)
        self.assertEqual(detail['payment_plan'][1]['state'], '待补日期')
        plan[1]['due_date'] = '2025-04-01'
        self.post(path + '/payment-plan', {'payment_plan': plan})
        self.assertEqual(self.get(path + '/detail')['overdue_amount'], 750)
        self.post(path + '/payment-plan', {'payment_plan': [dict(name='超额', amount=1001)]}, 400)
        self.assertEqual(len(self.get(path + '/detail')['payment_plan']), 4)

    def test_prose_payment_plan_recognition(self):
        from backend.contract_payments import extract_payment_plan

        auto = extract_payment_plan(
            '六、结算方式：合同签订后供方向需方提供金额为￥30,000.00元的发票，'
            '需方收到发票后预付￥30,000.00元。发货前供方向需方提供金额为￥74,000.00元的发票，'
            '需方收到发票后支付￥70,000.00元。剩余￥4,000.00元作为产品质保金，在质保期满后支付。'
            '七、售后服务：设备出现故障时及时处理。',
            104000,
        )
        self.assertEqual([(row['name'], row['amount']) for row in auto],
                         [('预付款', 30000), ('发货款', 70000), ('质保金', 4000)])

        haodun = extract_payment_plan(
            '第三条 支付 1.预付款合同总额10%，折合￥830,000.00元，合同生效后支付。'
            '2.发货款：合同总额70%，折合￥5,810,000.00元，发货前支付。'
            '3.至蜡蹋：合同总额20%，折合￥1,660,000.00元，设备到货后支付。'
            '卖方收到发货款后提供合同总额100%的发票。第四条 质量标准',
            8300000,
        )
        self.assertEqual([(row['name'], row['amount'], row['ratio']) for row in haodun],
                         [('预付款', 830000, 10), ('发货款', 5810000, 70), ('到货款', 1660000, 20)])

        kaersi = extract_payment_plan(
            '第十二条：结算方式及期限：合同签定后卖方提供合同金额30%的发票，'
            '买方收到发票后三个工作日内支付合同金额⒛%的预付款，发货前提供合同金额70%的发票，'
            '买方收到发票后一次性付清合同剩余款项。第十三条：发票开具类型。',
            278656,
        )
        self.assertEqual([(row['name'], row['amount'], row['ratio']) for row in kaersi],
                         [('预付款', 83596.8, 30), ('发货款', 195059.2, 70)])

    def test_invoice_numbers_and_bank_filters(self):
        import sqlite3
        from backend.importer import parse_invoice_workbook

        book = Workbook()
        sheet = book.active
        sheet.append(['开票日期', '对方单位', '价税合计', '发票号码', '数电发票号码'])
        sheet.append([TODAY, PARTY, 100, '00000012', '—'])
        sheet.append([TODAY, PARTY, 200, '', '26091000000000000021'])
        sheet.append([TODAY, PARTY, 300, '00000013', '26091000000000000022'])
        path = TEMP / 'two-invoice-number-columns.xlsx'
        book.save(path)
        self.assertEqual([r['inv_no'] for r in parse_invoice_workbook(path)['rows']],
                         ['00000012', '26091000000000000021', '26091000000000000022'])
        _, banks = self.seed()
        bank = next(r for r in banks if r['summary'] == '首款')
        project = self.post('/api/projects', {'name': '测试工程'})['project']
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute('UPDATE bank_txns SET project_id=?,summary=? WHERE id=?', (project['id'], '工程款', bank['id']))
            conn.execute("UPDATE invoice_rows SET inv_no='',detail_json=? WHERE company_id=? AND kind='issue' AND amount>0",
                         (json.dumps({'发票号码': '00000025', '数电发票号码': '0'}, ensure_ascii=False), self.cid))
        result = self.get('/api/ledger/bank', project_id=project['id'], category_key='construction')
        self.assertEqual([r['id'] for r in result['rows']], [bank['id']])
        self.assertEqual(result['summary']['in']['amount'], 600)
        self.assertFalse(self.get('/api/ledger/bank', project_id='none', category_key='construction', export=1)['rows'])
        picker = self.get(f"/api/funds/{bank['id']}/invoices", inv_no='00000025')
        self.assertEqual([r['inv_no'] for r in picker['rows']], ['00000025'])
        # 台账本身也要显示/搜到恢复出来的号码（canonical inv_no 为空时回退 detail_json）
        ledger = self.get('/api/ledger/invoice')
        positive_issue = [r for r in ledger['rows'] if r['kind'] == 'issue' and r['amount'] > 0]
        self.assertTrue(positive_issue)
        self.assertTrue(all(r['inv_no'] == '00000025' for r in positive_issue))
        self.assertEqual(self.get('/api/ledger/invoice', inv_no='00000025')['total'], len(positive_issue))

    def test_negative_and_void_invoices_in_performance(self):
        import sqlite3
        invoice, banks = self.seed()
        contract = self.post('/api/contracts', dict(name='红字冲减测试', direction='sell', total_amount=1130,
                                                   counterparty=PARTY))['contract']
        with sqlite3.connect(DB_PATH) as conn:
            red = conn.execute("SELECT id FROM invoice_rows WHERE company_id=? AND amount<0", (self.cid,)).fetchone()[0]
            void = conn.execute('''INSERT INTO invoice_rows(company_id,kind,amount,inv_no,detail_json)
                VALUES(?,'issue',99,'VOID-119',?)''', (self.cid, json.dumps({'发票状态':'已作废'}))).lastrowid
            refund = conn.execute("INSERT INTO bank_txns(company_id,direction,amount) VALUES(?,'out',100)", (self.cid,)).lastrowid
        def link(relation, left, right, amount, status=200):
            return self.post('/api/performance', dict(relation=relation,left_id=left,right_id=right,amount=amount), status)
        data = self.get('/api/performance', relation='contract_invoice', state='unmatched')
        self.assertEqual({row['id'] for row in data['right']}, {red, invoice['id']})
        self.assertTrue(any(r['amount'] == -113 and r['remaining'] == 113 for r in data['right']))
        link('contract_invoice', contract['id'], invoice['id'], 1130)
        data = self.get('/api/performance', relation='contract_invoice', state='unmatched')
        self.assertEqual(data['left'][0]['credit_remaining'], 1130)
        link('contract_invoice', contract['id'], red, 100)
        self.assertEqual(self.get(f"/api/contracts/{contract['id']}/detail")['coverage']['invoice'], 1030)
        link('contract_invoice', contract['id'], void, 20, 400)
        data = self.get('/api/performance', relation='invoice_bank', direction='out', state='unmatched')
        self.assertEqual([row['id'] for row in data['left']], [red])
        link('invoice_bank', red, refund, 100)
        self.assertEqual(self.get(f"/api/contracts/{contract['id']}/detail")['coverage']['cash'], -88.5)
        self.assertFalse(any(r['id'] == red for r in self.get(f'/api/funds/{banks[0]["id"]}/invoices')['rows']))

    def test_contract_invoice_mixed_sign_batch(self):
        import sqlite3
        inv, _ = self.seed()
        contract = self.post('/api/contracts', dict(name='正负合并测试', direction='sell', total_amount=1130,
                                                   counterparty=PARTY))['contract']
        with sqlite3.connect(DB_PATH) as conn:
            red = conn.execute("SELECT id FROM invoice_rows WHERE company_id=? AND amount<0", (self.cid,)).fetchone()[0]
        self.post('/api/performance', dict(relation='contract_invoice', allocations=[
            dict(left_id=contract['id'], right_id=red, amount=113),
            dict(left_id=contract['id'], right_id=inv['id'], amount=1130)]))
        self.assertEqual(self.get(f"/api/contracts/{contract['id']}/detail")['coverage']['invoice'], 1017)
        data = self.get('/api/performance', relation='contract_invoice', state='unmatched', contract_name='正负合并测试')
        contract_row = next(row for row in data['left'] if row['id'] == contract['id'])
        self.assertEqual((contract_row['remaining'], contract_row['credit_remaining']), (113, 1017))

    def test_invoice_bank_contract_path_suggestion(self):
        import sqlite3
        inv, _ = self.seed()
        contract = self.post('/api/contracts', dict(name='票款推导合同', direction='sell', total_amount=1130,
                                                   counterparty=PARTY))['contract']
        with sqlite3.connect(DB_PATH) as conn:
            bank_id = conn.execute("INSERT INTO bank_txns(company_id,direction,amount,counterparty,summary,txn_date) "
                                   "VALUES(?,'in',1130,'简称不一致的回款方','全额回款',?)", (self.cid, TODAY)).lastrowid
        self.post('/api/performance', dict(relation='contract_invoice', left_id=contract['id'],
                                           right_id=inv['id'], amount=1130))
        self.post('/api/performance', dict(relation='contract_bank', left_id=contract['id'],
                                           right_id=bank_id, amount=1130))
        workspace = self.get('/api/performance', relation='invoice_bank', state='unmatched')
        suggestion = next(c for c in workspace['candidates']
                          if c['left_id'] == inv['id'] and c['right_id'] == bank_id)
        self.assertEqual(suggestion['amount'], 1130)
        self.assertIn('合同路径一致', suggestion['reason'])
        self.post('/api/performance/auto', dict(relation='invoice_bank', state='unmatched',
                                                allocations=[suggestion]))
        self.assertEqual(self.get(f"/api/contracts/{contract['id']}/detail")['coverage']['cash'], 1130)
        self.assertFalse(any(c['left_id'] == inv['id'] and c['right_id'] == bank_id
                             for c in self.get('/api/performance', relation='invoice_bank',
                                               state='unmatched')['candidates']))

    def test_invoice_bank_mixed_sign_netting(self):
        import sqlite3
        inv, banks = self.seed()
        contract = self.post('/api/contracts', dict(name='票款正负合并', direction='sell', total_amount=1017,
                                                   counterparty=PARTY))['contract']
        with sqlite3.connect(DB_PATH) as conn:
            red = conn.execute("SELECT id FROM invoice_rows WHERE company_id=? AND amount<0", (self.cid,)).fetchone()[0]
            extra = conn.execute("INSERT INTO bank_txns(company_id,direction,amount,counterparty,summary,txn_date) "
                                 "VALUES(?,'in',417,?,?,?)", (self.cid, PARTY, '尾款净额', TODAY)).lastrowid
        bank600 = next(b['id'] for b in banks if abs(b['amount'] - 600) < .01)
        self.post('/api/performance', dict(relation='contract_invoice', allocations=[
            dict(left_id=contract['id'], right_id=red, amount=113),
            dict(left_id=contract['id'], right_id=inv['id'], amount=1130)]))
        self.assertEqual(self.get(f"/api/contracts/{contract['id']}/detail")['coverage']['invoice'], 1017)
        workspace = self.get('/api/performance', relation='invoice_bank', state='unmatched')
        red_row = next(r for r in workspace['left'] if r['id'] == red)
        self.assertEqual(red_row['remaining'], 113)
        self.assertEqual(workspace['summary']['unmatched'], 1017)
        self.assertTrue(all(r['credit_remaining'] == r['amount'] for r in workspace['right']))
        # 先红冲后正票：红票冲减后，正票可用额度包含红票释放的额度（1130 可跨两笔流水分摊）
        self.post('/api/performance', dict(relation='invoice_bank', allocations=[
            dict(left_id=red, right_id=bank600, amount=113),
            dict(left_id=inv['id'], right_id=bank600, amount=713),
            dict(left_id=inv['id'], right_id=extra, amount=417)]))
        detail = self.get(f"/api/contracts/{contract['id']}/detail")
        self.assertEqual(detail['coverage'], dict(invoice=1017, cash=1017))
        linked = self.get('/api/performance', relation='invoice_bank', state='unmatched', invoice_name=PARTY, bank_name=PARTY)
        self.assertEqual(linked['summary']['linked'], 1017)
        self.assertEqual(linked['summary']['unmatched'], 0)
        self.assertEqual(sum(l['display_amount'] for l in linked['links']), 1017)
        self.assertFalse(any(r['id'] in {inv['id'], red} for r in linked['left']))
        ledger = self.get('/api/ledger/bank')
        by_id = {b['id']: b for b in ledger['rows']}
        self.assertEqual(sum(l['signed_amount'] for l in by_id[bank600]['invoice_links']), 600)
        self.assertEqual(sum(l['signed_amount'] for l in by_id[extra]['invoice_links']), 417)
        picker = self.get(f'/api/funds/{bank600}/invoices')
        self.assertEqual(picker['remaining'], 0)
        self.assertTrue(all(l['signed_amount'] == (-l['amount'] if l['invoice_amount'] < 0 else l['amount'])
                            for l in picker['links']))

    def test_contract_recognition_and_original(self):
        raw = contract_docx()
        recognized = self.upload('/api/documents/contract/recognize',raw,'销售合同.docx')
        fields = recognized['result']['fields']
        self.assertEqual(fields['total_amount'],1130)
        self.assertEqual(fields['counterparty_name'],PARTY)
        self.assertEqual(fields['direction'],'销售')
        contract = self.post('/api/contracts',dict(name=fields['name'],direction='sell',total_amount=fields['total_amount'],counterparty=fields['counterparty_name'],document_id=recognized['document_id']))
        self.assertEqual(contract['contract']['document_id'],recognized['document_id'])
        original = self.client.get(f"/api/documents/{recognized['document_id']}?company_id={self.cid}")
        self.assertEqual(original.data,raw)
        original.close()
        self.assertEqual(self.client.get(f"/api/documents/{recognized['document_id']}?company_id=1").status_code,404)

    def test_contract_ledger_export_all_with_original_path(self):
        raw = contract_docx()
        recognized = self.upload('/api/documents/contract/recognize', raw, '销售合同.docx')
        self.post('/api/contracts', dict(name='导出合同', direction='sell', total_amount=1130,
                                         counterparty=PARTY, document_id=recognized['document_id']))
        self.post('/api/contracts', dict(name='无原件合同', direction='buy', total_amount=200))
        normal = self.get('/api/contracts', page=1, page_size=10)
        exported = self.get('/api/contracts', export=1, page=2, page_size=10)
        self.assertEqual(len(normal['contracts']), 2)
        self.assertNotIn('document_path', normal['contracts'][0])
        self.assertEqual((normal['total'], normal['page'], normal['page_size']), (2, 1, 10))
        self.assertEqual(exported['total'], 2)
        self.assertEqual(len(exported['contracts']), 2)
        by_name = {c['name']: c for c in exported['contracts']}
        with_original = by_name['导出合同']
        self.assertEqual(with_original['document_file_name'], '销售合同.docx')
        path = Path(with_original['document_path'])
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(by_name['无原件合同']['document_path'], '')

    def test_contract_ledger_pagination(self):
        created = [self.post('/api/contracts', dict(name=f'分页合同{i:02d}', direction='sell', total_amount=100 + i))['contract']['id']
                   for i in range(12)]
        first = self.get('/api/contracts', page=1, page_size=10)
        second = self.get('/api/contracts', page=2, page_size=10)
        self.assertEqual(first['total'], 12)
        self.assertEqual((first['page'], first['page_size']), (1, 10))
        self.assertEqual((second['page'], second['page_size']), (2, 10))
        self.assertEqual(len(first['contracts']), 10)
        self.assertEqual(len(second['contracts']), 2)
        self.assertTrue({c['id'] for c in first['contracts']}.isdisjoint({c['id'] for c in second['contracts']}))
        exported = self.get('/api/contracts', export=1)
        self.assertEqual(len(exported['contracts']), 12)
        self.assertEqual({c['id'] for c in exported['contracts']}, set(created))

    def test_document_storage_grouped_by_kind_and_company(self):
        import sqlite3
        from backend import document_storage

        recognized = self.upload('/api/documents/contract/recognize', contract_docx(), '销售合同.docx')
        with sqlite3.connect(DB_PATH) as conn:
            stored_name, = conn.execute('SELECT stored_name FROM documents WHERE id=?', (recognized['document_id'],)).fetchone()
        contract_id = self.post('/api/contracts', dict(
            name='归档测试合同', direction='sell', total_amount=1130, counterparty=PARTY,
            document_id=recognized['document_id']))['contract']['id']
        self.assertEqual(stored_name.split('/')[:2], ['合同', OWN])
        self.assertTrue(stored_name.endswith('.docx'))
        contract_file = document_storage.resolve(TEMP, stored_name)
        self.assertTrue(contract_file.is_file())
        # 导出合同台账时给出的「原件位置」应指向分类后的真实路径
        exported = {c['id']: c for c in self.get('/api/contracts', export=1)['contracts']}
        self.assertEqual(Path(exported[contract_id]['document_path']), contract_file)
        # 旧版平铺文件在迁移后按 类别/公司 归档，重复执行幂等，接口仍可取回原件
        legacy_name = 'f' * 32 + '.pdf'
        legacy_file = document_storage.documents_root(TEMP) / legacy_name
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_file.write_bytes(b'%PDF-legacy')
        conn = sqlite3.connect(DB_PATH)
        cur = conn.execute('''INSERT INTO documents (company_id, kind, file_name, stored_name, content_hash, fields_json, created_at)
                              VALUES (?, 'invoice', '历史发票.pdf', ?, 'legacy-hash-001', '{}', ?)''',
                           (self.cid, legacy_name, TODAY))
        legacy_row = cur.lastrowid
        conn.commit()
        stats = document_storage.migrate_flat_files(conn, TEMP)
        self.assertEqual(stats['moved'], 1)
        new_name, = conn.execute('SELECT stored_name FROM documents WHERE id=?', (legacy_row,)).fetchone()
        self.assertEqual(document_storage.migrate_flat_files(conn, TEMP)['moved'], 0)
        conn.close()
        self.assertFalse(legacy_file.exists())
        self.assertEqual(new_name, f'发票/{OWN}/历史发票_{legacy_name[:8]}.pdf')
        self.assertEqual(document_storage.resolve(TEMP, new_name).read_bytes(), b'%PDF-legacy')
        response = self.client.get(f'/api/documents/{legacy_row}?company_id={self.cid}')
        self.assertEqual(response.data, b'%PDF-legacy')
        response.close()

    def test_scanned_contract_fields_and_party_direction(self):
        from backend.contract_recognition import parse_fields

        content = '\n'.join([
            '月面供水扩建工程',
            '循环泵（追加）设备采购合同',
            '合同编号：EQ_P-2022-009',
            '签订时间：2022年3月',
            f'买方（甲方）：{PARTY}住所地：月球基地',
            f'卖方（乙方）：{OWN}',
            '乙方：火',
            '本合同总价（大写）：陆拾陆万元整（小写）：￥660000.00 元',
            '开具增值税专用发票（税 率 13%），验收后支付合同金额的95%。',
            '本合同于_2022年_3_月_31_日签订，经双方盖章后生效。',
        ])
        seller = parse_fields(content, {'name': OWN})
        buyer = parse_fields(content, {'name': PARTY})
        self.assertEqual(seller['fields'], {
            'name': '月面供水扩建工程循环泵(追加)设备采购合同',
            'contract_no': 'EQ_P-2022-009',
            'counterparty_name': PARTY,
            'direction': '销售',
            'product_service_name': '循环泵(追加)设备',
            'tax_rate': 13.0,
            'total_amount': 660000.0,
            'sign_date': '2022-03-31',
        })
        self.assertEqual(len(seller['parties']), 2)
        self.assertEqual(seller['suggested_kind'], 'sale')
        self.assertEqual(buyer['fields']['counterparty_name'], OWN)
        self.assertEqual(buyer['fields']['direction'], '采购')
        self.assertEqual(buyer['suggested_kind'], 'purchase')
        self.assertNotIn('sign_date', parse_fields(content.rsplit('\n', 1)[0], {'name': OWN})['fields'])
        conflicting = content.replace('660000.00', '690000.00')
        self.assertNotIn('total_amount', parse_fields(conflicting, {'name': OWN})['fields'])

    def test_contract_total_ignores_payment_amounts_and_prefers_tax_inclusive_total(self):
        from backend.contract_recognition import parse_fields

        content = '\n'.join([
            f'买方（甲方）：{PARTY}',
            f'卖方（乙方）：{OWN}',
            '设备的总价为RMB8,300,000.00（大写为：人民币捌佰叁拾万圆整）',
            '预付款折合¥830,000.00元，发货款折合¥5,810,000.00元',
            '到货款折合¥1,660,000.00元',
        ])
        result = parse_fields(content, {'name': OWN})
        self.assertEqual(result['fields']['total_amount'], 8300000.0)
        self.assertEqual(result['fields']['counterparty_name'], PARTY)

    def test_contract_party_aliases_and_signing_date_labels(self):
        from backend.contract_recognition import parse_fields

        content = '\n'.join([
            f'需方：{OWN}',
            f'供方：{PARTY}',
            f'买方：{OWN}\t卖方：{PARTY}',
            '签单日期：2023.4.24',
            '价税合计人民币（大写）：贰拾柒万捌仟陆佰伍拾陆元整',
            '说明：本合同合计不含税金额：246598.23元',
        ])
        result = parse_fields(content, {'name': OWN})
        self.assertEqual(result['fields']['counterparty_name'], PARTY)
        self.assertEqual(result['fields']['total_amount'], 278656.0)
        self.assertEqual(result['fields']['sign_date'], '2023-04-24')

    def test_electronic_invoice_and_attachment(self):
        d = self.upload('/api/documents/invoice/recognize',invoice_xml(),'电子发票.xml',kind='issue')
        self.assertEqual(d['result']['total_amount'],113)
        self.post('/api/documents/invoice/confirm',dict(document_id=d['document_id'],kind='issue',inv_no='20260000000000000003',inv_date=TODAY,counterparty=PARTY,amount=113,tax=13))
        self.assertEqual(self.get('/api/ledger/invoice')['rows'][0]['amount'],113)
        self.assertEqual(self.get('/api/ledger/invoice',mode='items')['rows'][0]['item_name'],'咨询服务')
        again = self.upload('/api/documents/invoice/recognize',invoice_xml(),'电子发票.xml',kind='issue')
        self.assertTrue(again['attached'])
        self.assertEqual(self.get('/api/ledger/invoice')['total'],1)

    def test_receipt_match_and_duplicate(self):
        raw = receipt_pdf()
        d = self.upload('/api/documents/receipt/import',raw,'回单.pdf')
        self.assertEqual(d['summary']['inserted'],1)
        self.assertEqual(self.get('/api/ledger/bank')['total'],0)
        self.upload('/api/import/bank',bank_workbook(),'流水.xlsx')
        self.assertEqual(self.get('/api/ledger/bank',receipt='attached')['total'],1)
        self.assertEqual(self.get('/api/ledger/bank',receipt='missing')['total'],1)
        again = self.upload('/api/documents/receipt/import',raw,'回单.pdf')
        self.assertEqual(again['summary']['duplicated'],1)
        self.assertEqual(self.get('/api/ledger/bank')['total'],2)

    def test_partial_allocations_and_project_conservation(self):
        inv,banks = self.seed()
        project = self.post('/api/projects',dict(name='月球基地'))['project']
        ct = self.post('/api/contracts',dict(name='设备合同',direction='sell',counterparty=PARTY,total_amount=1130,project_id=project['id'],sign_date=TODAY))['contract']
        self.post('/api/performance',dict(relation='contract_invoice',left_id=ct['id'],right_id=inv['id'],amount=1130))
        b = next(b for b in banks if b['amount'] == 600)
        self.post('/api/performance',dict(relation='invoice_bank',left_id=inv['id'],right_id=b['id'],amount=600))
        dash = self.get('/api/dashboard')['dashboard']
        self.assertEqual(dash['aging']['matched_total'],600)
        # Positive invoice residual 530 plus the red invoice -113.
        self.assertEqual(dash['aging']['total_receivable'],417)
        stats = self.get('/api/project-stats',project='月球基地')['stats']
        p = next(p for p in stats['projects'] if p['name'] == '月球基地')
        self.assertEqual(p['cash_in'],600)
        self.assertEqual(p['invoiced_issue'],1130)
        self.post('/api/performance',dict(relation='invoice_bank',left_id=inv['id'],right_id=b['id'],amount=601),400)
        self.post('/api/performance',dict(relation='contract_bank',left_id=ct['id'],right_id=b['id'],amount=600))
        self.assertEqual(self.get('/api/dashboard')['dashboard']['reconciliation']['contracts'][0]['unpaid'], 530)
        self.assertEqual(sum(p['cash_in'] for p in self.get('/api/project-stats')['stats']['projects']), 600)
        other = next(x for x in banks if x['amount'] == 530)
        self.post('/api/performance',dict(relation='invoice_bank',left_id=inv['id'],right_id=other['id'],amount=530))
        self.assertEqual(self.get('/api/dashboard')['dashboard']['aging']['matched_total'],1130)
        self.post('/api/performance/nodes',dict(contract_id=ct['id'],name='交付',due_date=TODAY,amount=1130))
        workspace = self.get('/api/performance',relation='contract_invoice')
        self.assertEqual(workspace['nodes'][0]['covered'],1130)
        self.assertEqual(workspace['nodes'][0]['state'],'已完成')
        link = self.get('/api/performance',relation='invoice_bank')['links'][0]
        result = self.client.delete('/api/performance',json=dict(company_id=self.cid,id=link['id']))
        self.assertEqual(result.status_code,200)
        self.assertEqual(self.get('/api/dashboard')['dashboard']['aging']['matched_total'],600)
        self.post('/api/performance',dict(relation='invoice_bank',left_id=inv['id'],right_id=999999,amount=100),400)

    def test_many_to_many_split_and_company_boundary(self):
        inv,banks = self.seed()
        p1 = self.post('/api/projects',dict(name='基地一'))['project']
        p2 = self.post('/api/projects',dict(name='基地二'))['project']
        c1 = self.post('/api/contracts',dict(name='一期',direction='sell',counterparty=PARTY,total_amount=700,project_id=p1['id'],sign_date=TODAY))['contract']
        c2 = self.post('/api/contracts',dict(name='二期',direction='sell',counterparty=PARTY,total_amount=430,project_id=p2['id'],sign_date=TODAY))['contract']
        for ct in [c1,c2]:
            self.post('/api/performance',dict(relation='contract_invoice',left_id=ct['id'],right_id=inv['id'],amount=ct['total_amount']))
        for bank in banks:
            self.post('/api/performance',dict(relation='invoice_bank',left_id=inv['id'],right_id=bank['id'],amount=bank['amount']))
        stats = self.get('/api/project-stats')['stats']['projects']
        self.assertEqual(sum(p['cash_in'] for p in stats),1130)
        self.assertEqual({p['name']:p['cash_in'] for p in stats},{'基地一':700,'基地二':430})
        for name in ['基地一','基地二']:
            detail = self.get('/api/project-stats',project=name)['stats']
            self.assertEqual(sum(m['cash_in'] for m in detail['monthly']),next(p['cash_in'] for p in stats if p['name'] == name))
        self.post('/api/contracts',dict(id=c1['id'],name='一期',direction='sell',total_amount=699),400)
        self.post('/api/contracts',dict(id=c1['id'],name='一期',direction='buy',total_amount=700),400)
        other = self.client.post('/api/companies',json=dict(name='其他组织',tax_no='91110000999999999X')).json['company']['id']
        foreign = self.client.post('/api/contracts',json=dict(company_id=other,name='别家公司合同',direction='sell',total_amount=100)).json['contract']['id']
        self.post('/api/performance',dict(relation='contract_invoice',left_id=foreign,right_id=inv['id'],amount=1),400)

    def test_pdf_ofd_and_void_invoices(self):
        import fitz
        doc = fitz.open(); page = doc.new_page()
        page.insert_text((40,70),f'发票号码：20260000000000000004\n开票日期：{TODAY}\n购买方名称：{PARTY}\n销售方名称：{OWN}\n价税合计：113.00',fontname='china-s',fontsize=12)
        pdf = doc.tobytes(); doc.close()
        d = self.upload('/api/documents/invoice/recognize',pdf,'电子发票.pdf',kind='issue')
        self.assertEqual(d['result']['invoice_number'],'20260000000000000004')
        self.assertEqual(d['result']['counterparty'],PARTY)
        self.assertEqual(d['result']['total_amount'],113)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:
            z.writestr('Doc_0/Pages/Page_0/Content.xml',f'<Page><TextCode>发票号码：20260000000000000005</TextCode><TextCode>开票日期：{TODAY}</TextCode><TextCode>价税合计：113.00</TextCode></Page>')
        ofd = self.upload('/api/documents/invoice/recognize',buf.getvalue(),'电子发票.ofd',kind='issue')
        self.assertEqual(ofd['result']['invoice_number'],'20260000000000000005')
        self.post('/api/documents/invoice/confirm',dict(document_id=d['document_id'],kind='issue',inv_no='20260000000000000004',inv_date=TODAY,counterparty=PARTY,amount=113,tax=13,status='已作废'))
        self.assertEqual(self.get('/api/ledger/invoice',status='作废')['total'],1)
        self.assertEqual(self.get('/api/dashboard')['dashboard']['aging']['total_issued'],0)

    def test_established_links_query_and_filtered_batch_unlink(self):
        inv, banks = self.seed()
        c1 = self.post('/api/contracts', dict(name='关联甲合同', direction='sell', counterparty=PARTY, total_amount=500, sign_date=TODAY))['contract']
        c2 = self.post('/api/contracts', dict(name='关联乙合同', direction='sell', counterparty=PARTY, total_amount=300, sign_date=TODAY))['contract']
        self.post('/api/performance', dict(relation='contract_invoice', left_id=c1['id'], right_id=inv['id'], amount=500))
        self.post('/api/performance', dict(relation='contract_invoice', left_id=c2['id'], right_id=inv['id'], amount=300))
        bank600 = next(b for b in banks if abs(b['amount'] - 600) < .01)
        bank530 = next(b for b in banks if abs(b['amount'] - 530) < .01)
        self.post('/api/performance', dict(relation='invoice_bank', left_id=inv['id'], right_id=bank600['id'], amount=600))
        self.post('/api/performance', dict(relation='invoice_bank', left_id=inv['id'], right_id=bank530['id'], amount=530))
        # 已建立关联查询：左侧名称、右侧摘要、单位、日期、收付方向、关联金额、建立日期
        data = self.get('/api/performance', relation='contract_invoice', link_left='关联甲')
        self.assertEqual([l['left_name'] for l in data['links']], ['关联甲合同'])
        self.assertEqual(data['links'][0]['amount'], 500)
        data = self.get('/api/performance', relation='invoice_bank', link_right='首款')
        self.assertEqual([l['right_name'] for l in data['links']], ['首款'])
        self.assertEqual(data['links'][0]['amount'], 600)
        self.assertEqual(len(self.get('/api/performance', relation='invoice_bank', link_left_party=PARTY[:2],
                                     link_left_date_from=TODAY, link_created_from=TODAY, link_side='in')['links']), 2)
        self.assertEqual(self.get('/api/performance', relation='invoice_bank', link_side='out')['links'], [])
        filtered = self.get('/api/performance', relation='invoice_bank', link_amount_min=550, link_amount_max=650)
        self.assertEqual([l['amount'] for l in filtered['links']], [600])
        link_id = filtered['links'][0]['id']
        # 只解除查询筛选出的记录；relation 不匹配时不会误删
        wrong = self.client.delete('/api/performance', json=dict(company_id=self.cid, ids=[link_id], relation='contract_bank'))
        self.assertEqual(wrong.status_code, 200)
        self.assertEqual(wrong.json['deleted'], 0)
        self.assertEqual(len(self.get('/api/performance', relation='invoice_bank')['links']), 2)
        removed = self.client.delete('/api/performance', json=dict(company_id=self.cid, ids=[link_id], relation='invoice_bank'))
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json['deleted'], 1)
        remaining = self.get('/api/performance', relation='invoice_bank')['links']
        self.assertEqual([l['amount'] for l in remaining], [530])
        self.assertEqual(len(self.get('/api/performance', relation='contract_invoice')['links']), 2)
        empty = self.client.delete('/api/performance', json=dict(company_id=self.cid, ids=[], relation='invoice_bank'))
        self.assertEqual(empty.status_code, 400)

    def test_electronic_invoice_ocr_and_layout_fields(self):
        import fitz
        # 图片 OCR：传统版式发票，价税合计 / 税额 / 票种 / 购销双方都应识别出来
        doc = fitz.open(); page = doc.new_page(width=760, height=420)
        lines = [
            ('增值税普通发票', 20, 280), ('发票号码：16091182', 12, 100), ('开票日期：2022年04月19日', 12, 100),
            ('购买方  名称：' + OWN + '  统一社会信用代码/纳税人识别号：91110000123456789X', 11, 50),
            ('销售方  名称：湖北瀚能环保工程有限公司  统一社会信用代码/纳税人识别号：91420000MA00000001', 11, 50),
            ('货物或应税劳务名称  规格型号  单位  数量  单价  金额  税率  税额', 11, 50),
            ('*设备*测试设备  台  1  100.00  100.00  13%  13.00', 11, 50),
            ('合  计  ￥100.00  ￥13.00', 12, 100),
            ('价税合计（大写）  壹佰壹拾叁圆整  （小写）￥113.00', 12, 70),
        ]
        y = 50
        for text, size, x in lines:
            page.insert_text((x, y), text, fontname='china-s', fontsize=size)
            y += 36
        png = page.get_pixmap(matrix=fitz.Matrix(2.5, 2.5)).tobytes('png')
        doc.close()
        d = self.upload('/api/documents/invoice/recognize', png, '湖北瀚能环保工程有限公司.png', kind='receive')
        r = d['result']
        self.assertEqual(r['invoice_number'], '16091182')
        self.assertEqual(r['invoice_date'], '2022-04-19')
        self.assertEqual(r['amount'], 100)
        self.assertEqual(r['tax_amount'], 13)
        self.assertEqual(r['total_amount'], 113)
        self.assertEqual(r['invoice_type'], '增值税普通发票')
        self.assertEqual(r['buyer_name'], OWN)
        self.assertEqual(r['seller_name'], '湖北瀚能环保工程有限公司')
        self.assertEqual(r['counterparty'], '湖北瀚能环保工程有限公司')
        # PDF 坐标版式：购买方在左、销售方在右，合计与价税合计分行
        doc = fitz.open(); page = doc.new_page(width=820, height=320)
        page.insert_text((40, 40), '电子发票（普通发票）', fontname='china-s', fontsize=14)
        page.insert_text((350, 40), '发票号码：26117000001557442067', fontname='china-s', fontsize=9)
        page.insert_text((350, 56), '开票日期：2026年10月09日', fontname='china-s', fontsize=9)
        page.insert_text((40, 88), '名称：北京卓美医联科技有限公司', fontname='china-s', fontsize=9)
        page.insert_text((360, 88), '名称：北京京东弘健健康有限公司', fontname='china-s', fontsize=9)
        page.insert_text((40, 104), '统一社会信用代码/纳税人识别号：91110105MACT3FPQ4P', fontname='china-s', fontsize=9)
        page.insert_text((360, 104), '统一社会信用代码/纳税人识别号：91110302MA01LR25XA', fontname='china-s', fontsize=9)
        page.insert_text((40, 140), '合 计 ¥21.99 ¥2.85', fontname='china-s', fontsize=9)
        page.insert_text((40, 160), '价税合计（大写） 贰拾肆圆捌角肆分 （小写）¥24.84', fontname='china-s', fontsize=9)
        pdf = doc.tobytes(); doc.close()
        d = self.upload('/api/documents/invoice/recognize', pdf, '电子发票.pdf', kind='receive')
        r = d['result']
        self.assertEqual(r['invoice_number'], '26117000001557442067')
        self.assertEqual(r['invoice_date'], '2026-10-09')
        self.assertEqual(r['buyer_name'], '北京卓美医联科技有限公司')
        self.assertEqual(r['seller_name'], '北京京东弘健健康有限公司')
        self.assertEqual(r['buyer_tax_id'], '91110105MACT3FPQ4P')
        self.assertEqual(r['seller_tax_id'], '91110302MA01LR25XA')
        self.assertEqual((r['amount'], r['tax_amount'], r['total_amount']), (21.99, 2.85, 24.84))
        self.assertEqual(r['invoice_type'], '数电发票（普通发票）')

    def test_z_browser_flow(self):
        from werkzeug.serving import make_server
        from playwright.sync_api import sync_playwright
        self.post('/api/companies',dict(id=self.cid,name='浏览器验收公司',tax_no='91110000123456789X'))
        # The fixture header must match the selected company.
        self.post('/api/companies',dict(id=self.cid,name=OWN,tax_no='91110000123456789X'))
        server = make_server('127.0.0.1',0,app,threaded=True)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        ARTIFACTS.mkdir(parents=True,exist_ok=True)
        (TEMP/'bank.xlsx').write_bytes(bank_workbook()); (TEMP/'invoice.xlsx').write_bytes(workbook())
        (TEMP/'contract.docx').write_bytes(contract_docx()); (TEMP/'receipt.pdf').write_bytes(receipt_pdf())
        (TEMP/'contract-again.docx').write_bytes((TEMP/'contract.docx').read_bytes())
        (TEMP/'invoice.xml').write_bytes(invoice_xml())
        (TEMP/'certification.xlsx').write_bytes(certified_workbook())
        errors = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page(viewport=dict(width=1440,height=1000),device_scale_factor=1)
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.goto(url,wait_until='domcontentloaded')
                page.locator('#companySelectDash').select_option(str(self.cid))
                page.locator('[data-tab="import"]').click()
                self.assertEqual(page.get_by_text('未选择文件', exact=True).count(), 0)
                page.locator('#importAccountAdd').click()
                page.locator('#importAccountDialog [name="account_name"]').fill('北京银行')
                page.locator('#importAccountDialog [name="account_no"]').fill('6222000011112222')
                page.locator('#importAccountDialog button:last-child').last.click()
                page.locator('#importAccountDialog').wait_for(state='hidden')
                page.locator('#importProjectAdd').click()
                page.locator('#importProjectDialog [name="name"]').fill('测试项目')
                page.locator('#importProjectDialog button:last-child').last.click()
                page.locator('#importProjectDialog').wait_for(state='hidden')
                page.locator('#importProjectEdit').click()
                page.locator('#importProjectDialog [name="name"]').fill('测试项目改名')
                page.locator('#importProjectDialog button:last-child').last.click()
                page.locator('#importProjectDialog').wait_for(state='hidden')
                page.locator('#bankUploadFiles').set_input_files(str(TEMP/'bank.xlsx'))
                page.locator('#bankUploadRun').click()
                page.locator('#importResult').get_by_text('已处理 1 个文件',exact=False).wait_for()
                page.locator('#invoiceUploadFiles').set_input_files(str(TEMP/'invoice.xlsx'))
                page.locator('#invoiceUploadRun').click()
                page.locator('#invoiceUploadRun').filter(has_text='导入发票').wait_for()
                page.locator('#contractUploadFiles').set_input_files([str(TEMP/'contract.docx'),str(TEMP/'contract-again.docx')])
                page.locator('#contractUploadRun').click()
                page.locator('#contractModal.open').wait_for()
                self.assertEqual(page.locator('#contractNameInput').input_value(),'设备销售合同')
                page.locator('#contractNewProject').fill('月球基地')
                page.locator('#contractRecognitionConfirmed').check()
                page.locator('#saveContractBtn').click()
                # Next file is reviewed only after the first is saved. The same
                # original opens the saved contract rather than adding a duplicate.
                page.wait_for_function("document.querySelector('#contractModal').classList.contains('open') && document.querySelector('#contractIdInput').value !== ''")
                page.locator('#cancelContractBtn').click()
                page.locator('#contractModal.open').wait_for(state='hidden')
                page.locator('#contractUploadRun').filter(has_text='添加合同').wait_for()
                page.screenshot(path=str(ARTIFACTS/'import.png'),full_page=True)
                page.locator('[data-source="bank"][data-mode="receipt"]').click()
                page.locator('#bankUploadFiles').set_input_files(str(TEMP/'receipt.pdf'))
                page.locator('#bankUploadRun').click()
                page.locator('#bankUploadRun').filter(has_text='导入资金').wait_for()
                page.locator('[data-tab="invoice-ledger"]').click()
                page.locator('#invLedgerRows tr').filter(has_text='20260000000000000001').wait_for()
                self.assertNotIn('导入时间',page.locator('#invLedgerTable thead').inner_text())
                page.locator('#invoiceLedgerMode').select_option('items')
                page.locator('#invLedgerRows').get_by_text('设备',exact=True).wait_for()
                page.screenshot(path=str(ARTIFACTS/'invoice-items.png'),full_page=True)
                page.locator('#invoiceLedgerMode').select_option('raw')
                page.locator('#invLedgerRows').get_by_text('北京',exact=True).wait_for()
                page.locator('[data-tab="import"]').click()
                page.locator('[data-source="invoice"][data-mode="electronic"]').click()
                page.locator('#invoiceUploadFiles').set_input_files(str(TEMP/'invoice.xml'))
                page.locator('#invoiceUploadRun').click()
                page.locator('#electronicInvoiceModal').wait_for()
                page.locator('#invoiceDraftForm [type="submit"]').click()
                page.locator('#electronicInvoiceModal').wait_for(state='hidden')
                page.locator('[data-source="invoice"][data-mode="certified"]').click()
                page.locator('#invoiceUploadFiles').set_input_files(str(TEMP/'certification.xlsx'))
                page.locator('#invoiceUploadRun').click()
                page.locator('#batchRows').get_by_text('certification.xlsx',exact=True).wait_for()
                page.locator('[data-tab="invoice-ledger"]').click()
                page.locator('#invoiceLedgerMode').select_option('invoices')
                page.locator('#invLedgerRows').get_by_role('link',name='XML',exact=True).wait_for()
                page.locator('[data-tab="bank-ledger"]').click()
                fund = page.locator('#bankLedgerRows tr').filter(has_text='首款')
                fund.get_by_text('北京银行',exact=True).wait_for()
                fund.get_by_role('button',name='标无票',exact=True).click()
                fund.get_by_role('button',name='标有票',exact=True).click()
                fund.get_by_role('button',name='关联发票',exact=True).click()
                page.locator('#fundInvoiceRows').get_by_role('checkbox', name='选择发票 20260000000000000001').check()
                page.locator('#fundInvoiceSave').click()
                page.locator('#fundCurrentLinks').get_by_text('20260000000000000001',exact=False).wait_for()
                page.locator('#fundInvoiceDialog').get_by_role('button',name='关闭').click()
                page.locator('[data-tab="settings"]').click()
                page.locator('#matchLeftRows').get_by_text('设备销售合同',exact=True).wait_for()
                self.assertEqual(page.locator('#matchFilters input[type="date"]').count(), 4)
                self.assertEqual(page.locator('#matchFilters').get_by_text('起始日期', exact=True).count(), 0)
                start_date = page.locator('#matchFilters [name="invoice_date_from"]')
                start_date.fill('2099-01-01')
                page.locator('#matchQuery').click()
                page.locator('#matchRightRows').get_by_text('暂无待匹配记录').wait_for()
                start_date.fill(TODAY)
                page.locator('#matchFilters [name="invoice_date_to"]').fill(TODAY)
                page.locator('#matchQuery').click()
                page.locator('#matchRightRows').get_by_text('20260000000000000001',exact=True).wait_for()
                page.locator('#matchLeftRows input').first.check()
                page.locator('#matchRightRows tr').filter(has_text='20260000000000000001').locator('input').check()
                page.locator('#matchSave').click()
                page.locator('#matchLinkRows').get_by_text('20260000000000000001',exact=True).wait_for()
                self.assertEqual(page.locator('#matchRightRows').get_by_text('20260000000000000001',exact=True).count(), 0)
                page.screenshot(path=str(ARTIFACTS/'matching.png'),full_page=True)
                for group in ['parameters','matching']:
                    page.locator(f'[data-config="{group}"]').click()
                    if group == 'parameters':
                        page.locator('#categoryRows').get_by_role('rowheader',name='工资社保').wait_for()
                        self.assertGreater(page.locator('.category-panel').bounding_box()['width'], 500)
                        page.locator('#themeToggle').click()
                        page.screenshot(path=str(ARTIFACTS/'business-parameters.png'),full_page=True)
                        for width in (1440, 1060, 920, 640):
                            page.set_viewport_size(dict(width=width,height=1000))
                            bounds = page.locator('.alias-form').bounding_box()
                            button = page.locator('#cpAdd').bounding_box()
                            self.assertLessEqual(button['x'] + button['width'], bounds['x'] + bounds['width'] + 1)
                        page.set_viewport_size(dict(width=1440,height=1000))
                        page.locator('#themeToggle').click()
                page.locator('[data-tab="dashboard"]').click()
                page.locator('#usageCoverageChart canvas').wait_for()
                page.locator('#contractGapChart canvas').wait_for()
                page.screenshot(path=str(ARTIFACTS/'dashboard.png'),full_page=True)
                page.locator('#projStatsSelect').select_option('月球基地')
                page.locator('#projTriadChart canvas').wait_for()
                page.screenshot(path=str(ARTIFACTS/'dashboard-project.png'),full_page=True)
                page.locator('[data-tab="contracts"]').click()
                page.locator('#uploadContractRecognitionBtn').click()
                recognition = page.locator('#contractRecognitionDialog')
                recognized = contract_docx()
                input_xml = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(recognized)) as old, zipfile.ZipFile(input_xml,'w') as new:
                    new.writestr('word/document.xml', old.read('word/document.xml').replace('设备销售合同'.encode(),'补充销售合同'.encode()))
                supplement = io.BytesIO()
                with zipfile.ZipFile(supplement,'w') as archive:
                    archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                                     '<w:p><w:r><w:t>税率：13% 按约定办理。</w:t></w:r></w:p></w:body></w:document>')
                docx_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
                page.locator('#contractRecognitionFiles').set_input_files([
                    {'name':'new-contract.docx','mimeType':docx_type,'buffer':input_xml.getvalue()},
                    {'name':'tax-supplement.docx','mimeType':docx_type,'buffer':supplement.getvalue()},
                ])
                recognition.get_by_role('button',name='开始识别').click()
                page.locator('#contractRecognitionReview').wait_for()
                self.assertEqual(page.locator('#contractCategoryInput').input_value(), 'sale')
                self.assertEqual(page.locator('#contractTaxRateInput').input_value(), '13')
                page.locator('#saveContractBtn').click()
                page.locator('#contractFormError').get_by_text('请核对合同并勾选',exact=False).wait_for()
                page.locator('#contractRecognitionReview summary').filter(has_text='识别原文').click()
                page.locator('#contractRecognitionReview textarea').wait_for()
                page.locator('#contractRecognitionConfirmed').check()
                page.locator('#contractModal .contract-editor').evaluate('(panel) => panel.scrollTop = 0')
                page.screenshot(path=str(ARTIFACTS/'contract-recognition.png'),full_page=True)
                page.locator('#saveContractBtn').click()
                page.locator('#ctRows tr').filter(has_text='补充销售合同').get_by_role('button',name='详情').click()
                page.locator('#contractDetailDialog').get_by_role('link',name='tax-supplement.docx').wait_for()
                page.locator('#contractDetailDialog').get_by_role('button',name='关闭',exact=True).click()
                page.locator('#addContractBtn').click()
                page.locator('#contractPicker').wait_for()
                self.assertEqual(page.locator('#contractPicker').get_by_role('button',name='上传识别合同').count(), 0)
                page.locator('#pickerCategoryManage').click()
                manager = page.locator('#contractCategoryManager')
                manager.locator('input[name="name"]').fill('装修合同')
                manager.locator('select[name="template"]').select_option('construction')
                manager.locator('select[name="direction"]').select_option('buy')
                manager.get_by_role('button',name='保存类别').click()
                manager.get_by_role('cell',name='装修合同',exact=True).wait_for()
                manager.get_by_role('button',name='完成').click()
                page.locator('#contractPicker').get_by_role('button',name='装修合同',exact=True).click()
                page.locator('#contractNameInput').fill('办公区装修')
                page.locator('#contractCounterpartyInput').fill(PARTY)
                page.locator('#contractAmountInput').fill('3000')
                page.locator('#contractTermsWrap summary').click()
                page.locator('[data-term="duration_days"]').fill('40')
                page.locator('#contractAttachmentsInput').set_input_files({'name':'agreement.txt','mimeType':'text/plain','buffer':b'agreement'})
                page.locator('#saveContractBtn').click()
                page.locator('#ctRows tr').filter(has_text='办公区装修').get_by_role('button',name='详情').click()
                detail = page.locator('#contractDetailDialog')
                detail.get_by_role('link',name='agreement.txt').wait_for()
                detail.locator('[data-new-event="change"]').click()
                event = page.locator('#contractEventDialog')
                event.locator('[name="title"]').fill('增加隔断')
                event.locator('[name="event_date"]').fill(TODAY)
                event.locator('[name="amount"]').fill('250')
                event.get_by_role('checkbox').check()
                event.get_by_role('button',name='保存草稿').click()
                event.wait_for(state='hidden')
                page.once('dialog',lambda dialog: dialog.accept())
                detail.locator('[data-event-action="confirm"]').click()
                detail.get_by_text('3,250.00',exact=True).wait_for()
                detail.locator('[data-new-event="settlement"]').click()
                event.get_by_role('button',name='保存草稿').click()
                event.wait_for(state='hidden')
                page.once('dialog',lambda dialog: dialog.accept())
                detail.locator('[data-event-action="confirm"]').click()
                detail.get_by_text('已确认',exact=True).wait_for()
                page.screenshot(path=str(ARTIFACTS/'contract-detail.png'),full_page=True)
                detail.get_by_role('button',name='关闭',exact=True).click()
                page.locator('#assistantLauncher').click()
                page.locator('[data-assistant-tab="assistantConfig"]').click()
                page.locator('#aiProvider option').first.wait_for(state='attached')
                page.locator('#assistantClose').click()
                for tab in ['bank-ledger','contracts','help','import']:
                    page.locator(f'[data-tab="{tab}"]').click()
                page.locator('#themeToggle').click()
                page.screenshot(path=str(ARTIFACTS/'import-light.png'),full_page=True)
                page.set_viewport_size(dict(width=920,height=900))
                page.wait_for_timeout(250)
                page.screenshot(path=str(ARTIFACTS/'import-narrow.png'),full_page=True)
                browser.close()
        finally:
            server.shutdown()
        self.assertEqual(errors,[])


if __name__ == '__main__':
    unittest.main(verbosity=2)
