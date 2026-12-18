"""Exercise the built Windows executable with an isolated database and real files."""
from __future__ import annotations

import json
import os
from pathlib import Path
from contextlib import ExitStack
import runpy
import socket
import subprocess
import tempfile
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
fixtures = runpy.run_path(str(ROOT / 'tests/test_workbench.py'))
home = Path(tempfile.mkdtemp(prefix='ceo_packaged_'))
# The launcher scans the following ports for existing instances. Use a free range.
for _ in range(50):
    try:
        with ExitStack() as sockets:
            first = sockets.enter_context(socket.socket())
            first.bind(('127.0.0.1', 0))
            port = first.getsockname()[1]
            for candidate in range(port + 1, port + 20):
                sock = sockets.enter_context(socket.socket())
                sock.bind(('127.0.0.1', candidate))
        break
    except (OSError, OverflowError):
        continue
else:
    raise RuntimeError('Could not reserve a free range of test ports')
env = dict(os.environ, CEO_APP_HOME=str(home), CEO_API_PORT=str(port), CEO_NO_BROWSER='1')
exe = ROOT / 'dist' / ROOT.name / (ROOT.name + '.exe')
log = (home / 'process.log').open('wb')
process = subprocess.Popen([str(exe)], cwd=str(exe.parent), env=env,
                           stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
base = f'http://127.0.0.1:{port}'
session = requests.Session()
session.trust_env = False


def call(method, path, **kwargs):
    result = session.request(method, base + path, timeout=90, **kwargs)
    assert result.status_code == 200, (path, result.status_code, result.text[:1500])
    return result.json()


try:
    deadline = time.monotonic() + 60
    while True:
        assert process.poll() is None, (process.returncode, str(home))
        try:
            health = call('GET', '/api/health')
            break
        except requests.RequestException:
            assert time.monotonic() < deadline, str(home)
            time.sleep(.25)
    from backend.config import APP_VERSION
    assert health['version'] == APP_VERSION, health
    cid = call('POST', '/api/companies', json=dict(name=fixtures['OWN'], tax_no='91110000123456789X'))['company']['id']

    def upload(path, raw, name, **fields):
        return call('POST', path, files={'file': (name, raw)}, data=dict(company_id=cid, **fields))

    def get(path, **params):
        return call('GET', path, params=dict(company_id=cid, **params))

    upload('/api/import/bank', fixtures['bank_workbook'](), 'bank.xlsx')
    upload('/api/import/invoice', fixtures['workbook'](), 'invoices.xlsx', kind='issue')
    assert get('/api/ledger/invoice')['total'] == 2
    assert get('/api/ledger/invoice', mode='items')['total'] == 2
    assert get('/api/ledger/invoice', mode='raw')['total'] == 1
    contract_bytes = fixtures['contract_docx']()
    doc = upload('/api/documents/contract/recognize', contract_bytes, 'contract.docx')
    assert doc['result']['fields']['total_amount'] == 1130, doc
    contract = call('POST', '/api/contracts', json=dict(company_id=cid, name='Packaged contract',
        direction='sell', counterparty=fixtures['PARTY'], total_amount=1130, document_id=doc['document_id']))['contract']
    receipt = upload('/api/documents/receipt/import', fixtures['receipt_pdf'](), 'receipt.pdf')
    assert receipt['summary']['matched'] == 1, receipt
    import fitz
    with fitz.open(stream=fixtures['receipt_pdf'](), filetype='pdf') as pdf:
        png = pdf[0].get_pixmap(matrix=fitz.Matrix(3, 3)).tobytes('png')
    image = upload('/api/documents/receipt/import', png, 'receipt.png')
    assert image['fields']['amount'] == 600 and image['summary']['matched'] == 1, image
    invoice = upload('/api/documents/invoice/recognize', fixtures['invoice_xml'](), 'invoice.xml', kind='issue')
    assert invoice['result']['total_amount'] == 113, invoice
    call('POST', '/api/documents/invoice/confirm', json=dict(company_id=cid, document_id=invoice['document_id'],
        kind='issue', inv_no='20260000000000000003', inv_date=fixtures['TODAY'],
        counterparty=fixtures['PARTY'], amount=113, tax=13))
    master = get('/api/ledger/invoice', sign='positive')['rows']
    inv = next(r for r in master if r['amount'] == 1130)
    call('POST', '/api/performance', json=dict(company_id=cid, relation='contract_invoice',
        left_id=contract['id'], right_id=inv['id'], amount=1130))
    bank = next(r for r in get('/api/ledger/bank')['rows'] if r['amount'] == 600)
    call('POST', '/api/performance', json=dict(company_id=cid, relation='invoice_bank',
        left_id=inv['id'], right_id=bank['id'], amount=600))
    assert get('/api/dashboard')['dashboard']['aging']['matched_total'] == 600
    original = session.get(base + f"/api/documents/{doc['document_id']}", params={'company_id': cid}, timeout=10)
    assert original.content == contract_bytes
    assert len(get('/api/contract-categories')['categories']) == 11
    root = f"/api/contracts/{contract['id']}"
    call('POST', root + '/events', json=dict(company_id=cid, kind='change', title='Additional delivery',
                                            event_date=fixtures['TODAY'], amount=200, attachment_ids=[doc['document_id']]))
    draft = get(root + '/detail')
    assert draft['contract']['total_amount'] == 1130
    call('POST', root + f"/events/{draft['events'][0]['id']}/confirm", json=dict(company_id=cid))
    detail = get(root + '/detail')
    assert detail['contract']['total_amount'] == 1330, detail
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(base, wait_until='domcontentloaded')
        page.locator('.nav-btn[data-tab="dashboard"]').click()
        page.wait_for_timeout(1000)
        assert page.locator('#matchingWorkspace').count() == 1
        assert page.evaluate("typeof moneyAxis === 'function' && moneyAxis(1130) === '1,130'")
        assert not errors, errors
        browser.close()
    result = dict(version=health['version'], passed=True, checks=['bank_xlsx', 'invoice_three_views',
        'contract_docx_original', 'receipt_pdf', 'image_ocr', 'electronic_invoice_xml',
        'partial_matching', 'dashboard_totals', 'contract_categories_and_change', 'browser'], data_dir=str(home))
    report = ROOT / 'tests/artifacts' / ('v' + APP_VERSION) / 'packaged-smoke.json'
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))
finally:
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=15)
    log.close()
