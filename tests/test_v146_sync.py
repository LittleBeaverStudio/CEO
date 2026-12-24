# -*- coding: utf-8 -*-
"""v1.4.6 回归：申报表归档库台账化（对齐发票助手 2.7.1）+ 网银同步自动入账（对齐资金助手 1.8.7）。"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = Path(tempfile.mkdtemp(prefix='ceo_v146_'))
os.environ['CEO_APP_HOME'] = str(TEMP)
os.environ['CEO_API_PORT'] = '18880'

from openpyxl import Workbook
from backend.api_server import app, DB_PATH, _bank_conn
from backend import bank_job, bank_sync_import
from backend.config import APP_VERSION

SAMPLES = ROOT / 'tests' / 'samples' / '申报表'
TAX_NO = '91510112MACGELHN3Y'
OWN = '火星探索科技有限公司'
PARTY = '星际建设有限公司'
ACCOUNT = '6222000011112222'
TODAY = date.today().isoformat()


def bank_workbook(account: str = ACCOUNT, day: str = TODAY):
    wb = Workbook()
    ws = wb.active
    ws.append(['账户名称: ' + OWN])
    ws.append(['查询账号: ' + account])
    ws.append(['交易日期', '借贷标志', '借方金额', '贷方金额', '对方单位', '摘要', '交易后余额', '交易流水号'])
    ws.append([day, '贷', None, 600, PARTY, '首款', 600, 'REF-001'])
    ws.append([day, '贷', None, 530, PARTY, '尾款', 1130, 'REF-002'])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def receipt_pdf(payer_account: str = '6222000099998888', payee_account: str = ACCOUNT):
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    lines = ['中国工商银行 网上银行电子回单', '交易流水号：REF-001', '交易日期：' + TODAY,
             '付款人名称：' + PARTY, '付款人账号：' + payer_account,
             '收款人名称：' + OWN, '收款人账号：' + payee_account,
             '金额：600.00', '用途：设备款']
    page.insert_text((50, 70), '\n'.join(lines), fontname='china-s', fontsize=12)
    raw = doc.tobytes()
    doc.close()
    return raw


class V146Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample_company_id = None

    def setUp(self):
        self.client = app.test_client()

    # ------------------------------------------------------------------ helpers
    def _company(self, name=OWN, tax_no='91110000123456789X'):
        response = self.client.post('/api/companies', json=dict(name=name, tax_no=tax_no))
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['company']['id']

    def _post(self, path, payload, cid, expected=200):
        response = self.client.post(path, json=dict(company_id=cid, **payload))
        self.assertEqual(response.status_code, expected, response.get_json())
        return response.get_json()

    def _upload(self, path, raw, filename, cid, expected=200):
        response = self.client.post(path, data=dict(company_id=str(cid), file=(io.BytesIO(raw), filename)))
        self.assertEqual(response.status_code, expected, response.get_json())
        return response.get_json()

    # ------------------------------------------------------------------ 申报表
    def test_tax_filing_ledger_dual_view_and_merged_original(self):
        # 样例 PDF 分属 3 个税号（发票助手测试样例），按税号各自建公司导入；
        # 文件名保留「(起-止)」日期段 —— 附列资料、A100000、财产行为税表内无属期行，属期靠文件名兜底。
        company_a = self._company('小规模样例公司', '91110105MACT3FPQ4P')
        company_b = self._company('财报样例公司', '9111010808968222XJ')
        company_c = self._company('一般纳税人样例公司', '91440101MA5AW2TN8Q')
        plan = [
            (company_a, SAMPLES / '《增值税及附加税费申报表（小规模纳税人适用）》(2026-04-01-2026-06-30).pdf',
             'vat_small_(2026-04-01-2026-06-30).pdf'),
            (company_a, SAMPLES / '《增值税及附加税费申报表（小规模纳税人适用）附列资料（二）（附加税费情况表）》(2026-04-01-2026-06-30).pdf',
             'vat_small_appendix2_(2026-04-01-2026-06-30).pdf'),
            (company_a, SAMPLES / '《中华人民共和国企业所得税年度纳税申报表（A类）》（A100000）(2025-01-01-2025-12-31).pdf',
             'cit_annual_(2025-01-01-2025-12-31).pdf'),
            (company_b, SAMPLES / '财务报表' / '财务报表报送与信息采集（企业会计准则一般企业）.pdf',
             'fs_general.pdf'),
            (company_b, SAMPLES / '《财产和行为税纳税申报表》(2022-11-30-2022-11-30).pdf',
             'property_(2022-11-30-2022-11-30).pdf'),
            (company_c, SAMPLES / '一般纳税人' / '《增值税及附加税费申报表（一般纳税人适用）》(2026-01-01-2026-01-31).pdf',
             'vat_general_(2026-01-01-2026-01-31).pdf'),
        ]
        for cid, sample, filename in plan:
            data = self._upload('/api/tax-filings/import', sample.read_bytes(), filename, cid)
            self.assertTrue(data['success'], data)
        cid = company_a

        # 内置官方表单目录：种类齐全，小规模/一般纳税人的共享附表名称不同
        catalog = self.client.get('/api/tax-filings/catalog').get_json()['data']
        families = {entry['family']: entry for entry in catalog}
        self.assertIn('vat_small', families)
        self.assertIn('fs_general', families)
        names = {form['form_code']: form['name'] for form in families['vat_small']['forms']}
        self.assertIn('vat_small_main', names)
        self.assertIn('vat_general_appendix1', names)
        self.assertEqual({form['form_code'] for form in families['fs_general']['forms']} >= {'fs_bs_general', 'fs_is_general'}, True)

        # 台账（合并视图）：小规模主表 + 附二合成一张；A100000 单独一张；财务报表（2 表）合成一张
        decls = self.client.get('/api/tax-filings/declarations', query_string=dict(company_id=company_a)).get_json()['data']
        by_family = {(d['period_key'], d['form_family']): d for d in decls}
        vat_small = by_family[('2026Q2', 'vat_small')]
        self.assertEqual(vat_small['form_count'], 2)
        self.assertEqual(sorted(vat_small['form_codes']), ['vat_small_appendix2', 'vat_small_main'])
        self.assertIn('附列资料（二）附加税费情况表', vat_small['form_names'])
        self.assertEqual(vat_small['due_amount'], 4245.76)
        self.assertIn(('2025', 'cit_annual'), by_family)
        decls_b = self.client.get('/api/tax-filings/declarations', query_string=dict(company_id=company_b)).get_json()['data']
        by_family_b = {(d['period_key'], d['form_family']): d for d in decls_b}
        fs = by_family_b[('2026Q3', 'fs_general')]
        self.assertEqual(fs['form_count'], 2)
        self.assertEqual(fs['form_names'], ['资产负债表', '利润表'])
        self.assertIn(('2022-11', 'property'), by_family_b)
        decls_c = self.client.get('/api/tax-filings/declarations', query_string=dict(company_id=company_c)).get_json()['data']
        self.assertIn(('2026-01', 'vat_general'), {(d['period_key'], d['form_family']) for d in decls_c})

        # 单表单视图：只有选具体表单才返回单表行
        single = self.client.get('/api/tax-filings', query_string=dict(
            company_id=cid, family='vat_small', form_code='vat_small_main')).get_json()['data']
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0]['form_family'], 'vat_small')
        self.assertEqual(single[0]['form_title'], '增值税及附加税费申报表（小规模纳税人适用）')

        # 合并数据视图：主表 + 附表按顺序拼成连续页面流
        merged = self.client.get('/api/tax-filings/merged-form', query_string=dict(
            company_id=cid, declaration_id=vat_small['id'])).get_json()['data']
        self.assertEqual(merged['form_family'], 'vat_small')
        self.assertEqual([g['form_code'] for g in merged['groups']], ['vat_small_main', 'vat_small_appendix2'])
        self.assertGreaterEqual(merged['page_count'], 2)
        self.assertTrue(all(g['source'] == 'pdf' and g['pages'] for g in merged['groups']))

        # 合并原件 PDF：整张申报表一个文件
        pdf_resp = self.client.get('/api/tax-filings/merged-file', query_string=dict(
            company_id=cid, declaration_id=vat_small['id']))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.mimetype, 'application/pdf')
        from pypdf import PdfReader
        merged_pages = len(PdfReader(io.BytesIO(pdf_resp.data)).pages)
        self.assertEqual(merged_pages, merged['page_count'])

        # 单表单原件：只包含该表单的页，不混入同档其他表单
        filing_id = single[0]['id']
        single_pdf = self.client.get(f'/api/tax-filings/{filing_id}/file', query_string=dict(company_id=cid))
        self.assertEqual(single_pdf.status_code, 200)
        single_pages = len(PdfReader(io.BytesIO(single_pdf.data)).pages)
        self.assertGreaterEqual(single_pages, 1)
        self.assertLessEqual(single_pages, merged_pages)

        # 删除整张申报表（其下表单一起删）
        deleted = self.client.delete(f'/api/tax-filings/declarations/{vat_small["id"]}',
                                     query_string=dict(company_id=cid))
        self.assertEqual(deleted.status_code, 200, deleted.get_json())
        self.assertEqual(deleted.get_json()['data']['deleted_forms'], 2)
        left = self.client.get('/api/tax-filings', query_string=dict(
            company_id=cid, family='vat_small')).get_json()['data']
        self.assertEqual(left, [])

        # 财务报表不进纳税申报看板的「最近属期」（避免把最近属期顶成空值）
        dash = self.client.get('/api/tax-filings/dashboard', query_string=dict(company_id=company_b)).get_json()['data']
        self.assertNotIn('fs', {r.get('tax_kind') for r in dash['recent']})

    def test_tax_filing_unknown_pages_dedup(self):
        """原文留存（unknown）重导同一页不新增记录；台账自动归到 other。"""
        from backend import tax_filing

        cid = self._company('原文留存测试', TAX_NO)
        # 直接构造一条 unknown 记录（避免依赖未识别 PDF 样本）
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        tax_filing.ensure_schema(conn)
        conn.execute(
            """INSERT INTO tax_filings(company_id,form_code,form_title,period_key,period_start,period_end,
               tax_no,raw_json,source_file,filed_at,check_summary_json,created_at,document_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, 'unknown', '未识别页面（原文留存）', '2026-10', '2026-10-01', '2026-10-31', TAX_NO,
             json.dumps([{'form_code': 'unknown', 'title': '附表', 'rows': [['a', 'b']]}], ensure_ascii=False),
             'a.pdf', '', '{}', '2026-12-01T00:00:00', ''),
        )
        tax_filing.rebuild_declarations(conn)
        conn.commit()
        conn.close()
        decls = self.client.get('/api/tax-filings/declarations', query_string=dict(company_id=cid)).get_json()['data']
        self.assertEqual(len(decls), 1)
        self.assertEqual(decls[0]['form_family'], 'other')
        self.assertEqual(decls[0]['form_names'], ['未识别页面（原文留存）'])
        self.assertEqual(decls[0]['due_amount'], None)

    # ------------------------------------------------------------------ 网银同步
    def _make_job(self, cid, files, *, account_key, sync_dates=None, bank='other',
                  state='finished', url='https://example-bank.test/login'):
        job_id = '20261224_120000_' + os.urandom(3).hex()
        d = bank_job.job_dir(job_id)
        (d / 'files').mkdir(parents=True, exist_ok=True)
        mapping = {}
        meta = []
        for fid, name, kind, raw in files:
            (d / 'files' / name).write_bytes(raw)   # filemap: file_id → 落盘文件名（扩展名决定解析器）
            mapping[fid] = name
            meta.append({'id': fid, 'name': name, 'kind': kind, 'rows': 2,
                         'start': TODAY, 'end': TODAY, 'checked_account': True})
        (d / 'filemap.json').write_text(json.dumps(mapping), encoding='utf-8')
        (d / 'opts.json').write_text(json.dumps({
            'url': url, 'company_id': cid, 'account_id': account_key, 'account_no': ACCOUNT,
            'bank': bank, 'sync_dates': sync_dates or [TODAY, TODAY],
        }, ensure_ascii=False), encoding='utf-8')
        (d / 'state.json').write_text(json.dumps({
            'state': state, 'message': '同步完成', 'url': url, 'company_id': cid,
            'account_id': account_key, 'account_no': ACCOUNT, 'account_tail': ACCOUNT[-4:],
            'sync_dates': sync_dates or [TODAY, TODAY], 'bank': bank, 'workflow_id': '',
            'files': meta,
            'phases': [
                {'key': 'login', 'label': '登录网银', 'status': 'done', 'detail': ''},
                {'key': 'statements', 'label': '获取流水', 'status': 'done', 'detail': ''},
                {'key': 'receipts', 'label': '获取回单', 'status': 'done', 'detail': ''},
                {'key': 'import', 'label': '自动入账', 'status': 'pending', 'detail': ''},
                {'key': 'close', 'label': '关闭网银浏览器', 'status': 'pending', 'detail': ''},
            ],
        }, ensure_ascii=False), encoding='utf-8')
        (d / 'pid').write_text('999999', encoding='utf-8')
        return job_id

    def test_bank_sync_auto_import_and_endpoints(self):
        cid = self._company('网银同步测试')
        self._post('/api/bank/accounts', {'account_no': ACCOUNT, 'account_name': '工行基本户'}, cid)
        account_key = f'{cid}:{ACCOUNT}'

        job_id = self._make_job(cid, [
            ('f1', '流水.xlsx', 'statement', bank_workbook()),
            ('f2', '回单.pdf', 'receipt', receipt_pdf()),
        ], account_key=account_key)

        # 每次轮询推进 1 个文件：先流水，再回单（回单要等同批流水入账后再匹配）
        state = bank_sync_import.reconcile(job_id, _bank_conn)
        self.assertEqual((state['auto_import']['files'], state['auto_import']['inserted']), (1, 2))
        self.assertEqual([f['id'] for f in state['files']], ['f2'])
        state = bank_sync_import.reconcile(job_id, _bank_conn)
        self.assertEqual(state['auto_import']['receipt_inserted'], 1)
        self.assertEqual(state['auto_import']['receipt_matched'], 1)
        self.assertEqual(state['files'], [])
        phases = {p['key']: p for p in state['phases']}
        self.assertEqual(phases['import']['status'], 'done')
        self.assertEqual(phases['close']['status'], 'running')

        rows = self.client.get('/api/ledger/bank', query_string=dict(company_id=cid)).get_json()['rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['txn_ref'] for r in rows}, {'REF-001', 'REF-002'})
        self.assertTrue(all(r['counterparty'] == PARTY for r in rows))
        receipts = self.client.get('/api/receipts', query_string=dict(company_id=cid)).get_json()['rows']
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]['bank_id'])

        # 再次轮询不重复入账
        state = bank_sync_import.reconcile(job_id, _bank_conn)
        self.assertEqual(len(self.client.get('/api/ledger/bank', query_string=dict(company_id=cid)).get_json()['rows']), 2)
        self.assertEqual(len(self.client.get('/api/receipts', query_string=dict(company_id=cid)).get_json()['rows']), 1)

        # 最近一次同步任务的回执：GET 返回 job1 的自动入账统计
        got = self.client.get('/api/bank-sync', query_string=dict(company_id=cid, account_id=ACCOUNT))
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.get_json()['data']['auto_import']['inserted'], 2)
        self.assertEqual(got.get_json()['data']['auto_import']['receipt_matched'], 1)

        # 同一回单重新下载（字节不同、业务键相同）→ 业务去重，不重复入库
        job2 = self._make_job(cid, [('r1', '回单-新.pdf', 'receipt', receipt_pdf())], account_key=account_key)
        state = bank_sync_import.reconcile(job2, _bank_conn)
        self.assertEqual(state['auto_import']['receipt_inserted'], 0)
        self.assertEqual(state['auto_import']['receipt_duplicated'], 1)
        self.assertEqual(len(self.client.get('/api/receipts', query_string=dict(company_id=cid)).get_json()['rows']), 1)

        # 账号不一致的流水 → 需核对，不入库
        job3 = self._make_job(cid, [('s1', '别家流水.xlsx', 'statement',
                                     bank_workbook(account='6222000088887777'))], account_key=account_key)
        state = bank_sync_import.reconcile(job3, _bank_conn)
        self.assertEqual(len(state['files']), 1)
        self.assertIn('账号', state['files'][0]['review'])
        self.assertEqual(len(self.client.get('/api/ledger/bank', query_string=dict(company_id=cid)).get_json()['rows']), 2)

        # 接口：环境检测 / 流程状态 / 启动参数校验 / 凭据状态 / 最近任务
        res = self.client.post('/api/bank-sync', json={'action': 'browser_status', 'browser': ''})
        self.assertEqual(res.status_code, 200)
        self.assertIn('found', res.get_json()['data'])
        res = self.client.post('/api/bank-sync', json=dict(action='workflow_status', company_id=cid,
                                                           account_id=ACCOUNT, bank='boc', url=''))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()['data']['count'], 0)
        res = self.client.post('/api/bank-sync', json=dict(action='start', company_id=cid,
                                                           account_id=ACCOUNT, bank='boc', url=''))
        self.assertEqual(res.status_code, 400)
        self.assertIn('起止日期', res.get_json()['error'])
        res = self.client.post('/api/bank-sync', json=dict(action='credential_status', company_id=cid,
                                                           account_id=ACCOUNT, bank='boc', url=''))
        self.assertEqual(res.status_code, 200)
        self.assertIn('saved', res.get_json()['data'])
        res = self.client.get('/api/bank-sync', query_string=dict(company_id=cid, account_id=ACCOUNT))
        self.assertEqual(res.status_code, 200)
        self.assertIsNotNone(res.get_json()['data'])
        log = self.client.get(f'/api/bank-sync/log/{job_id}')
        self.assertEqual(log.status_code, 200)

    def test_bank_sync_runner_without_opts_fails_cleanly(self):
        d = Path(tempfile.mkdtemp(prefix='ceo_bank_runner_'))
        env = dict(os.environ, CEO_APP_HOME=str(TEMP), PYTHONIOENCODING='utf-8')
        proc = subprocess.run([sys.executable, '-m', 'backend.bank_sync_runner', '--job', str(d)],
                              cwd=str(ROOT), env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        state = json.loads((d / 'state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['state'], 'failed')

    def test_version_and_launcher_child_mode(self):
        self.assertEqual(APP_VERSION, '1.4.6')
        from backend import bank_job as bj
        cmd, cwd = bj._build_command(Path(TEMP))
        self.assertEqual(cmd[1:3], ['-m', 'backend.bank_sync_runner'])
        launcher = (ROOT / 'desktop_launcher.py').read_text(encoding='utf-8')
        self.assertIn('--bank-sync-job', launcher)
        self.assertIn('_run_bank_sync_job', launcher)


if __name__ == '__main__':
    unittest.main(verbosity=2)