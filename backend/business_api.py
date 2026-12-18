"""Document import and performance workspace, backed by the CEO application's own data."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file
from . import contract_lifecycle, funds

from . import business_data as data, document_storage, performance, importer
from .config import CONTRACT_MAX_BYTES, CONTRACT_MAX_MB, CONTRACT_MAX_PDF_PAGES, get_app_home


def register(app, db_path, company_id_from, require_company_ready):
    bp = Blueprint('business', __name__)

    def connect():
        conn = sqlite3.connect(db_path, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn

    @bp.errorhandler(ValueError)
    def bad_input(exc):
        return jsonify(success=False, error=str(exc)), 400

    def company():
        cid = company_id_from()
        ok, msg = require_company_ready(cid)
        if not ok:
            raise ValueError(msg)
        return cid

    def upload(max_bytes=25 * 1024 * 1024):
        file = request.files.get('file')
        if not file or not file.filename:
            raise ValueError('请选择文件')
        raw = file.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            raise ValueError(f'文件须为 1 字节至 {max_bytes // (1024 * 1024)} MB')
        return raw, file.filename

    @bp.route('/api/documents/<int:document_id>')
    def document(document_id):
        with connect() as conn:
            row = conn.execute('SELECT * FROM documents WHERE id=? AND company_id=?', (document_id, company_id_from())).fetchone()
        if row is None:
            return jsonify(success=False, error='原件不存在'), 404
        return send_file(document_storage.resolve(get_app_home(), row['stored_name']), download_name=row['file_name'], as_attachment=request.args.get('download') == '1')

    @bp.route('/api/documents')
    def documents():
        with connect() as conn:
            records = [dict(r) for r in conn.execute('SELECT id,kind,file_name,bank_id,invoice_id,created_at FROM documents WHERE company_id=? ORDER BY id DESC', (company_id_from(),))]
        return jsonify(success=True, rows=records)

    @bp.route('/api/documents/contract/recognize', methods=['POST'])
    def contract_recognize():
        from . import contract_recognition as recognition

        cid = company()
        files = request.files.getlist('files')
        if files:
            if len(files) > recognition.MAX_FILES:
                raise ValueError('同一合同最多选择 10 个文件')
            originals, remaining = [], CONTRACT_MAX_BYTES
            for file in files:
                filename = Path(file.filename or '').name
                raw = file.read(remaining + 1)
                if len(raw) > remaining:
                    raise ValueError(f'合同文件合计不能超过 {CONTRACT_MAX_MB} MB')
                if not filename or not raw:
                    raise ValueError('存在空文件，请重新选择')
                remaining -= len(raw)
                originals.append((raw, filename))
        else:
            originals = [upload(CONTRACT_MAX_BYTES)]
        extra_files = request.files.getlist('attachments')
        attachments = []
        remaining = CONTRACT_MAX_BYTES - sum(len(raw) for raw, _ in originals)
        if len(originals) + len(extra_files) > recognition.MAX_FILES:
            raise ValueError('原件与附件合计最多 10 个文件')
        for file in extra_files:
            filename = Path(file.filename or '').name
            suffix = Path(filename).suffix.lower()
            if suffix not in recognition.EXTENSIONS | {'.doc', '.xls', '.xlsx', '.xlsm', '.csv', '.txt', '.zip'}:
                raise ValueError('附件支持 PDF、图片、Office 文档、文本和 ZIP')
            raw = file.read(remaining + 1)
            if not raw or len(raw) > remaining:
                raise ValueError(f'原件和附件不能为空，合计不能超过 {CONTRACT_MAX_MB} MB')
            remaining -= len(raw)
            attachments.append((raw, filename))

        with connect() as conn:
            own = dict(conn.execute('SELECT * FROM companies WHERE id=?', (cid,)).fetchone())
            replacement = request.form.get('replacement_batch_id', type=int)
            target = conn.execute('SELECT * FROM contracts WHERE company_id=? AND batch_id=?',
                                  (cid, replacement)).fetchall() if replacement else []
            if replacement and len(target) != 1:
                raise ValueError('未找到此批次对应的合同')
        own['tax_id'] = own['tax_no']
        mode = request.form.get('recognition_mode', 'local')
        if mode not in {'local', 'ai', 'ai_text', 'ai_vision'}:
            raise ValueError('请选择合同识别方式')
        if any(Path(filename).suffix.lower() not in recognition.EXTENSIONS for _, filename in originals):
            raise ValueError('请上传 PDF、Word（.docx）或图片合同')
        texts, sources, warnings = [], [], []
        for raw, filename in originals:
            try:
                content, source, notices = recognition.extract_file(raw, filename, pdf_mode='contract')
            except recognition.RecognitionError as exc:
                if mode not in {'ai', 'ai_vision'} or not str(exc).startswith('没有识别到足够文字'):
                    raise
                content, source, notices = '', {'file_name':filename, 'pages':0, 'method':'页面识别'}, [str(exc)]
            texts.append(content)
            sources.append(source)
            warnings.extend(notices)
        content = '\n\n'.join(texts)
        if len(content) > recognition.MAX_TEXT or sum(source['pages'] for source in sources) > CONTRACT_MAX_PDF_PAGES:
            raise ValueError(f'合同总页数须在 {CONTRACT_MAX_PDF_PAGES} 页以内，文字过多的合同请分拆上传')
        result = recognition.parse_fields(content, own)
        if mode != 'local':
            from . import contract_ai
            vision = mode == 'ai_vision' or mode == 'ai' and bool(result['missing'] or not content)
            result = contract_ai.assist(db_path, originals, content, own, result, vision=vision)
        if result['company_match']['status'] == 'unmatched' and result.get('parties'):
            # A common user-facing failure is selecting the wrong company
            # before uploading a contract. Identify a matching company from
            # the already extracted parties so the draft explains the fix.
            with connect() as conn:
                companies = [dict(row) for row in conn.execute(
                    'SELECT id,name,tax_no FROM companies WHERE id<>?', (cid,))]
            likely = []
            for candidate in result['parties']:
                for other in companies:
                    if recognition.own_subject_matches(candidate.get('name'), candidate.get('tax_id'), {
                        'name': other.get('name'), 'tax_id': other.get('tax_no')}):
                        if other not in likely:
                            likely.append(other)
            if len(likely) == 1:
                result['warnings'].append(
                    f"当前选择的公司与原件主体不一致；原件主体看起来属于「{likely[0]['name']}」，请切换该公司后重新识别。")
        result['sources'] = sources
        result['warnings'] = list(dict.fromkeys([*warnings, *result['warnings']]))
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            documents = []
            for raw, filename in originals:
                document_id, _ = data.save_document(conn, get_app_home(), cid, 'contract', filename, raw, result)
                documents.append(dict(id=document_id, file_name=filename))
            document_ids = list(dict.fromkeys(doc['id'] for doc in documents))
            placeholders = ','.join('?' for _ in document_ids)
            matches = conn.execute(f'SELECT * FROM contracts WHERE company_id=? AND document_id IN ({placeholders})',
                                   (cid, *document_ids)).fetchall()
            if len(matches) > 1:
                raise ValueError('所选文件属于多份已入库合同，请分别识别')
            if replacement and matches and matches[0]['id'] != target[0]['id']:
                raise ValueError('所选文件已归档在另一份合同下')
            found = target[0] if replacement else (matches[0] if matches else None)
            document_id = found['document_id'] if found and not replacement else documents[0]['id']
            for raw, filename in attachments:
                attachment_id, _ = data.save_document(conn, get_app_home(), cid, 'contract', filename, raw)
                if all(d['id'] != attachment_id for d in documents):
                    documents.append(dict(id=attachment_id, file_name=filename))
            existing_plan = [dict(row) for row in conn.execute('''SELECT name,amount,ratio,due_date,source,amount_pending
                FROM performance_nodes WHERE company_id=? AND contract_id=? ORDER BY position,id''', (cid, found['id']))] if found else []
            for row in existing_plan:
                if row.pop('amount_pending'):
                    row['amount'] = None
        return jsonify(success=True, document_id=document_id, documents=documents, result=result,
                       existing_contract=dict(found) if found else None, existing_payment_plan=existing_plan,
                       replacement_batch_id=replacement)

    @bp.route('/api/contract-categories', methods=['GET','POST','DELETE'])
    def contract_categories():
        cid = company_id_from()
        with connect() as conn:
            if request.method != 'GET':
                conn.execute('BEGIN IMMEDIATE')
                payload = request.get_json(silent=True) or {}
                if request.method == 'POST':
                    contract_lifecycle.save_category(conn, cid, payload)
                else:
                    key = payload.get('category_key')
                    category = contract_lifecycle.categories(conn, cid).get(key)
                    if not category or category['builtin']:
                        raise ValueError('请选择自定义合同类别')
                    if conn.execute('SELECT 1 FROM contracts WHERE company_id=? AND category_key=?', (cid, key)).fetchone():
                        raise ValueError('该类别已有合同，请先调整合同分类')
                    conn.execute('DELETE FROM contract_categories WHERE company_id=? AND category_key=?', (cid, key))
            return jsonify(success=True, categories=list(contract_lifecycle.categories(conn, cid).values()),
                           templates=contract_lifecycle.TEMPLATES)

    @bp.route('/api/contracts/<int:contract_id>/detail')
    def contract_detail(contract_id):
        cid = company_id_from()
        with connect() as conn:
            contract = contract_lifecycle.get_contract(conn, cid, contract_id)
            coverage = performance.contract_coverage(conn, cid, contract_id)
            plan = performance.payment_nodes(conn, cid, {contract_id: contract}, {contract_id: coverage}, contract_id)
            return jsonify(success=True, **contract_lifecycle.detail(conn, cid, contract), coverage=coverage,
                           payment_plan=plan, overdue_amount=round(sum(row['remaining'] for row in plan if row['state'] == '已逾期'), 2))

    @bp.route('/api/contracts/<int:contract_id>/payment-plan', methods=['POST'])
    def contract_payment_plan(contract_id):
        cid = company_id_from()
        payload = request.get_json(silent=True) or {}
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            contract = contract_lifecycle.get_contract(conn, cid, contract_id)
            contract_lifecycle.replace_payment_plan(conn, cid, contract, payload.get('payment_plan'))
        return jsonify(success=True)

    @bp.route('/api/contracts/<int:contract_id>/payment-plan/suggestions')
    def contract_payment_suggestions(contract_id):
        from .contract_payments import extract_payment_plan
        from . import contract_recognition
        cid = company_id_from()
        with connect() as conn:
            contract = contract_lifecycle.get_contract(conn, cid, contract_id)
            doc = conn.execute('SELECT fields_json,stored_name,file_name FROM documents WHERE company_id=? AND id=? AND kind=?',
                               (cid, contract['document_id'], 'contract')).fetchone()
        if doc is None:
            raise ValueError('请先关联合同原件')
        fields = json.loads(doc['fields_json'] or '{}')
        text = fields.get('text')
        if not text:
            try:
                original = document_storage.resolve(get_app_home(), doc['stored_name'])
            except ValueError:
                original = None
            if original is None or not original.is_file():
                raise ValueError('合同原件不存在')
            text, _, _ = contract_recognition.extract_file(original.read_bytes(), doc['file_name'], pdf_mode='contract')
        import unicodedata
        plan = extract_payment_plan(unicodedata.normalize('NFKC', text), contract['total_amount'])
        return jsonify(success=True, payment_plan=plan)

    @bp.route('/api/documents/contract/attachment', methods=['POST'])
    def contract_attachment():
        cid = company_id_from()
        raw, filename = upload(CONTRACT_MAX_BYTES)
        suffix = Path(filename).suffix.lower()
        if suffix not in {'.pdf','.doc','.docx','.xls','.xlsx','.csv','.txt','.png','.jpg','.jpeg','.bmp','.webp','.tif','.tiff'}:
            raise ValueError('请选择 PDF、Office 文档、图片或文本附件')
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            contract_id = request.form.get('contract_id')
            if contract_id:
                contract_lifecycle.get_contract(conn, cid, contract_id)
            document_id, _ = data.save_document(conn, get_app_home(), cid, 'contract', filename, raw)
            if contract_id:
                contract_lifecycle.attach(conn, cid, contract_id, [document_id])
        return jsonify(success=True, document_id=document_id, file_name=filename)

    @bp.route('/api/contracts/<int:contract_id>/attachment/<int:document_id>', methods=['DELETE'])
    def remove_contract_attachment(contract_id, document_id):
        cid = company_id_from()
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            contract = contract_lifecycle.get_contract(conn, cid, contract_id)
            details = contract_lifecycle.detail(conn, cid, contract)
            if any(document_id in e['attachment_ids'] for e in details['events']):
                raise ValueError('该附件已作为变更或结算依据')
            if contract['document_id'] == document_id:
                conn.execute('UPDATE contracts SET document_id=NULL WHERE id=? AND company_id=?', (contract_id,cid))
            conn.execute('DELETE FROM contract_attachments WHERE company_id=? AND contract_id=? AND document_id=?',
                         (cid,contract_id,document_id))
        return jsonify(success=True)

    @bp.route('/api/contracts/<int:contract_id>/events', methods=['POST'])
    @bp.route('/api/contracts/<int:contract_id>/events/<int:event_id>/<action>', methods=['POST'])
    def contract_event(contract_id, event_id=None, action=None):
        cid = company_id_from()
        payload = request.get_json(silent=True) or {}
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            contract = contract_lifecycle.get_contract(conn, cid, contract_id)
            if event_id is None:
                contract_lifecycle.save_event(conn, cid, contract, payload)
            else:
                contract_lifecycle.act_event(conn, cid, contract, event_id, action, payload)
        return jsonify(success=True)

    @bp.route('/api/documents/contract/attach', methods=['POST'])
    def contract_attach():
        cid = company()
        p = request.get_json(silent=True) or {}
        with connect() as conn:
            if not conn.execute('SELECT 1 FROM documents WHERE id=? AND company_id=? AND kind="contract"', (p.get('document_id'), cid)).fetchone():
                raise ValueError('合同原件不存在')
            cur = conn.execute('UPDATE contracts SET document_id=? WHERE id=? AND company_id=?', (p.get('document_id'), p.get('contract_id'), cid))
            if not cur.rowcount:
                raise ValueError('合同不存在')
            doc = conn.execute('SELECT file_name FROM documents WHERE id=?', (p['document_id'],)).fetchone()
            batch = importer._new_batch(conn, cid, 'contract', doc['file_name'])
            importer._finish_batch(conn, batch, raw_rows=1, inserted=1, duplicated=0, updated=0, suspicious=0, warnings=[])
        return jsonify(success=True)

    @bp.route('/api/documents/invoice/recognize', methods=['POST'])
    def invoice_recognize():
        cid = company()
        raw, filename = upload()
        if Path(filename).suffix.lower() not in {'.pdf', '.xml', '.ofd', '.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp', '.webp'}:
            raise ValueError('电子发票支持 PDF、XML、OFD 和图片')
        record = data.parse_einvoice(raw, filename)
        replacement = request.form.get('replacement_batch_id', type=int)
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if replacement:
                from .batch_maintenance import describe, get_batch
                batch = get_batch(conn, cid, replacement)
                if describe(conn, cid, batch) != 'invoice_document':
                    raise ValueError('此批次不是电子发票原件')
            document_id, created = data.save_document(conn, get_app_home(), cid, 'invoice', filename, raw, record)
            own = dict(conn.execute('SELECT * FROM companies WHERE id=?', (cid,)).fetchone())
            # A filename carrying an invoice number may attach an otherwise unreadable original.
            no = record.get('invoice_number') or next(iter(__import__('re').findall(r'(?<!\d)(\d{20}|\d{8})(?!\d)', filename)), '')
            found = conn.execute('SELECT id,kind FROM invoice_rows WHERE company_id=? AND inv_no=?', (cid, no)).fetchall() if no else []
            if replacement:
                current = {d[0] for d in conn.execute('''SELECT invoice_id FROM documents WHERE company_id=?
                    AND import_batch_id=? AND invoice_id IS NOT NULL''', (cid, replacement))}
                if len(found) != 1 or current != {found[0]['id']}:
                    raise ValueError('请上传与原批次发票号码一致的电子发票原件')
                conn.execute('UPDATE documents SET invoice_id=NULL WHERE company_id=? AND import_batch_id=? AND id<>?',
                             (cid, replacement, document_id))
                conn.execute('UPDATE documents SET invoice_id=?,import_batch_id=? WHERE id=?',
                             (found[0]['id'], replacement, document_id))
                importer.replace_batch(conn, cid, 'invoice', replacement, filename)
                importer._finish_batch(conn, replacement, raw_rows=1, inserted=0, duplicated=0, updated=1,
                                       suspicious=0, warnings=[])
                return jsonify(success=True, attached=True, document_id=document_id, invoice_id=found[0]['id'])
            if len(found) == 1:
                conn.execute('UPDATE documents SET invoice_id=? WHERE id=?', (found[0]['id'], document_id))
                batch = importer._new_batch(conn, cid, 'invoice', filename)
                conn.execute('UPDATE documents SET import_batch_id=? WHERE id=? AND import_batch_id IS NULL', (batch, document_id))
                importer._finish_batch(conn, batch, raw_rows=1, inserted=0, duplicated=0 if created else 1, updated=1 if created else 0, suspicious=0, warnings=[])
                return jsonify(success=True, attached=True, document_id=document_id, invoice_id=found[0]['id'])
            try:
                record['kind'] = data._kind(record, own, request.form.get('kind') or 'receive')
            except ValueError:
                record['kind'] = request.form.get('kind') or 'receive'
            record['counterparty'] = record.get('buyer_name') if record['kind'] == 'issue' else record.get('seller_name')
        return jsonify(success=True, attached=False, document_id=document_id, result=record)

    @bp.route('/api/documents/invoice/confirm', methods=['POST'])
    def invoice_confirm():
        cid = company()
        p = request.get_json(silent=True) or {}
        kind = p.get('kind')
        if kind not in {'issue', 'receive'}:
            raise ValueError('请选择开具或取得')
        no = str(p.get('inv_no') or '').strip()
        inv_date = str(p.get('inv_date') or '').strip()
        cp = str(p.get('counterparty') or '').strip()
        if not no or not cp:
            raise ValueError('请填写发票号码、对方单位和日期')
        try:
            date.fromisoformat(inv_date)
        except ValueError:
            raise ValueError('开票日期无效')
        amount, tax = data.clean_number(p.get('amount')), data.clean_number(p.get('tax') or 0)
        with connect() as conn:
            doc = conn.execute('SELECT * FROM documents WHERE id=? AND company_id=? AND kind="invoice"', (p.get('document_id'), cid)).fetchone()
            if doc is None:
                raise ValueError('电子发票原件不存在')
            own = dict(conn.execute('SELECT * FROM companies WHERE id=?', (cid,)).fetchone())
            if importer.is_self_party(cp, '', own['name'], own['tax_no']):
                raise ValueError('对方单位不能是本公司')
            record = json.loads(doc['fields_json'])
            row = dict(kind=kind, inv_no=no, inv_date=inv_date, counterparty=cp, amount=amount, tax=tax,
                       project=str(p.get('project') or ''), unique_key=f'inv:{kind}:{no}')
            existing = conn.execute('SELECT id,amount FROM invoice_rows WHERE company_id=? AND unique_key=?', (cid, row['unique_key'])).fetchone()
            if existing and abs(existing['amount'] - amount) > .01:
                used = performance.allocated(conn, cid, 'invoice_bank', 'left_id', existing['id'])
                if used > abs(amount):
                    raise ValueError('新金额小于已分摊金额，请先调整履约匹配')
            summary = importer.save_invoice_incremental(conn, dict(rows=[row], source=doc['file_name']), kind, cid)
            inv_id = conn.execute('SELECT id FROM invoice_rows WHERE company_id=? AND unique_key=?', (cid, row['unique_key'])).fetchone()[0]
            record.update(invoice_identity=no, invoice_number=no, invoice_type=p.get('invoice_type') or record.get('invoice_type') or '',
                          status=p.get('status') or '正常', total_amount=amount, tax_amount=tax)
            conn.execute('UPDATE invoice_rows SET detail_json=? WHERE id=?', (json.dumps(record, ensure_ascii=False), inv_id))
            conn.execute('UPDATE documents SET invoice_id=?,import_batch_id=COALESCE(import_batch_id,?) WHERE id=?',
                         (inv_id, summary['batch_id'], doc['id']))
            if record.get('items'):
                conn.execute('DELETE FROM invoice_items WHERE invoice_id=? AND company_id=?', (inv_id, cid))
                for index, item in enumerate(record['items']):
                    item['line_index'] = index
                    item['total_amount'] = round(item.get('amount', 0) + item.get('tax_amount', 0), 2)
                    conn.execute('INSERT INTO invoice_items(company_id,invoice_id,row_hash,payload) VALUES(?,?,?,?)',
                                 (cid, inv_id, str(index), json.dumps(item, ensure_ascii=False)))
        return jsonify(success=True, summary=summary)

    @bp.route('/api/documents/receipt/import', methods=['POST'])
    def receipt_import():
        from . import receipt_parsers
        cid = company()
        payload = request.get_json(silent=True) or {}
        archived_id = payload.get('document_id')
        replacement = request.form.get('replacement_batch_id', type=int)
        if archived_id:
            with connect() as conn:
                archived = conn.execute('SELECT * FROM documents WHERE company_id=? AND id=? AND kind="receipt" AND superseded=0',
                                        (cid, archived_id)).fetchone()
            if not archived:
                raise ValueError('回单不存在')
            try:
                raw = document_storage.resolve(get_app_home(), archived['stored_name']).read_bytes()
            except OSError as exc:
                raise ValueError('找不到已归档的回单文件') from exc
            filename = archived['file_name']
        else:
            raw, filename = upload()
        if Path(filename).suffix.lower() not in receipt_parsers.RECEIPT_FILE_TYPES:
            raise ValueError('回单支持 PDF 和图片')
        pages = [(filename, raw, None, None, None)]
        if Path(filename).suffix.lower() == '.pdf':
            import fitz
            try:
                pages = receipt_parsers.receipt_pdf_parts(raw, filename)
            except (RuntimeError, fitz.FileDataError) as exc:
                raise ValueError('PDF 无法读取，请检查是否加密或损坏') from exc
        inserted = duplicated = updated = matched_count = 0
        warnings, document_ids, fields = [], [], {}
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            batch = importer.replace_batch(conn, cid, 'receipt', replacement, filename)
            split_legacy = set()
            for page_name, page_raw, digest, extracted, old_key in pages:
                if archived_id and len(pages) == 1:
                    document_id, created = archived_id, False
                else:
                    if archived_id:
                        old_key = archived['content_hash']
                        part = page_name.rsplit('·第', 1)[-1]
                        if old_key.count(':') == 1 and '笔）' in part:
                            digest = old_key + ':' + part.split('笔', 1)[0]
                        page_name = page_name.replace('页）（第1页·', '页·')
                    document_id, created = data.save_document(conn, get_app_home(), cid, 'receipt', page_name, page_raw, extracted, digest)
                document_ids.append(document_id)
                conn.execute('''UPDATE documents SET import_batch_id=?,superseded=0 WHERE id=?
                    AND (import_batch_id IS NULL OR import_batch_id=?)''', (batch, document_id, batch))
                doc = conn.execute('SELECT * FROM documents WHERE id=?', (document_id,)).fetchone()
                if not created and not archived_id and (doc['bank_id'] or doc['bank_manually_set'] or doc['superseded']):
                    duplicated += 1
                    matched_count += bool(doc['bank_id'])
                    continue
                path = document_storage.resolve(get_app_home(), doc['stored_name'])
                fields = extracted
                if not fields or fields.get('amount') is None or not (fields.get('payer_account') or fields.get('txn_ref') or receipt_parsers._fields_good(fields)):
                    try:
                        fallback = receipt_parsers.parse_receipt_file(path).get('fields') or {}
                        fields = fields or fallback
                        if receipt_parsers._fields_good(fallback):
                            fields = fallback
                    except Exception:
                        fields = fields or {}
                conn.execute('UPDATE documents SET fields_json=? WHERE id=?', (json.dumps(fields, ensure_ascii=False), document_id))
                matched = doc['bank_id'] if doc['bank_manually_set'] else match_receipt(conn, cid, fields)
                conn.execute('UPDATE documents SET bank_id=? WHERE id=?', (matched, document_id))
                if old_key:
                    old = conn.execute('SELECT * FROM documents WHERE company_id=? AND kind="receipt" AND content_hash=? AND superseded=0', (cid, old_key)).fetchone()
                    if old and (not old['bank_manually_set'] or old['bank_id'] and old['bank_id'] == matched):
                        split_legacy.add(old['id'])
                inserted += int(created)
                updated += int(not created and bool(archived_id))
                duplicated += int(not created and not archived_id)
                matched_count += bool(matched)
                if not matched:
                    warnings.append(f'{page_name}：未找到唯一流水，请在回单管理中核对并关联')
            for old_id in split_legacy:
                conn.execute('UPDATE documents SET superseded=1,bank_id=NULL WHERE id=?', (old_id,))
            if replacement:
                keep = ','.join('?' for _ in document_ids)
                conn.execute(f'''UPDATE documents SET bank_id=NULL,superseded=1 WHERE company_id=?
                    AND import_batch_id=? AND id NOT IN ({keep})''', (cid, batch, *document_ids))
            importer._finish_batch(conn, batch, raw_rows=len(pages), inserted=inserted, duplicated=duplicated, updated=updated, suspicious=0, warnings=warnings)
        return jsonify(success=True, document_ids=document_ids, fields=fields,
                       summary=dict(inserted=inserted, duplicated=duplicated, updated=updated, matched=matched_count, warnings=warnings))

    @bp.route('/api/receipts', methods=['GET', 'POST'])
    def receipts():
        cid = company_id_from()
        with connect() as conn:
            if request.method == 'POST':
                p = request.get_json(silent=True) or {}
                bank_id = p.get('bank_id') or None
                if bank_id and not conn.execute('SELECT 1 FROM bank_txns WHERE company_id=? AND id=?', (cid, bank_id)).fetchone():
                    raise ValueError('流水不存在')
                cur = conn.execute('UPDATE documents SET bank_id=?,bank_manually_set=1 WHERE company_id=? AND id=? AND kind="receipt" AND superseded=0', (bank_id, cid, p.get('id')))
                if not cur.rowcount:
                    raise ValueError('回单不存在')
            docs = [dict(r) for r in conn.execute('SELECT * FROM documents WHERE company_id=? AND kind="receipt" AND superseded=0 ORDER BY id DESC', (cid,))]
            for doc in docs:
                doc['fields'] = json.loads(doc.pop('fields_json') or '{}')
                doc.pop('stored_name', None)
                doc.pop('content_hash', None)
        return jsonify(success=True, rows=docs)

    @bp.route('/api/funds/categories', methods=['GET', 'POST', 'DELETE'])
    def fund_categories():
        cid = company_id_from()
        with connect() as conn:
            if request.method != 'GET':
                conn.execute('BEGIN IMMEDIATE')
                p = request.get_json(silent=True) or {}
                if request.method == 'POST':
                    funds.save_category(conn, cid, p)
                else:
                    key = p.get('category_key')
                    category = funds.categories(conn, cid).get(key)
                    if not category or category['builtin']:
                        raise ValueError('请选择自定义类别')
                    if conn.execute('SELECT 1 FROM bank_txns WHERE company_id=? AND category_key=?', (cid, key)).fetchone():
                        raise ValueError('该类别已有流水，请先调整流水分类')
                    conn.execute('DELETE FROM fund_categories WHERE company_id=? AND category_key=?', (cid, key))
            return jsonify(success=True, categories=list(funds.categories(conn, cid).values()))

    @bp.route('/api/funds/<int:bank_id>', methods=['POST'])
    def edit_fund(bank_id):
        cid = company_id_from()
        p = request.get_json(silent=True) or {}
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            found = conn.execute('SELECT * FROM bank_txns WHERE company_id=? AND id=?', (cid, bank_id)).fetchone()
            if not found:
                raise ValueError('流水不存在')
            row = dict(found)
            party = str(p['counterparty'] or '').strip() if 'counterparty' in p else row['counterparty']
            summary = str(p['summary'] or '').strip() if 'summary' in p else row['summary']
            key = p.get('category_key', row['category_key']) or ''
            override = p.get('invoice_override', row['invoice_override'])
            categories = funds.categories(conn, cid)
            if key and key not in categories or override not in (None, 0, 1):
                raise ValueError('业务类别或发票状态无效')
            edited = dict(row, category_key=key, invoice_override=override, summary=summary)
            if not funds.needs_invoice(edited, categories):
                relation = 'invoice_bank'
                if performance.allocated(conn, cid, relation, 'right_id', bank_id):
                    if not p.get('clear_invoice_links'):
                        raise ValueError('此流水已有发票关联，请先解除关联')
                    conn.execute('DELETE FROM business_links WHERE company_id=? AND relation=? AND right_id=?',
                                 (cid, relation, bank_id))
            conn.execute('''UPDATE bank_txns SET counterparty=?,summary=?,category_key=?,invoice_override=?,
                counterparty_edited=? WHERE company_id=? AND id=?''',
                (party, summary, key, override, int(bool(row['counterparty_edited'] or party != row['counterparty'])), cid, bank_id))
        if party != row['counterparty']:
            relink_receipts(db_path, cid)
        return jsonify(success=True)

    @bp.route('/api/funds/<int:bank_id>/invoices', methods=['GET', 'POST'])
    def fund_invoice_links(bank_id):
        cid = company_id_from()
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE' if request.method == 'POST' else 'BEGIN')
            bank = conn.execute('SELECT * FROM bank_txns WHERE company_id=? AND id=?', (cid, bank_id)).fetchone()
            if bank is None:
                raise ValueError('流水不存在')
            if request.method == 'GET':
                return jsonify(performance.fund_invoices(conn, cid, bank, request.args))
            payload = request.get_json(silent=True) or {}
            allocations = payload.get('allocations')
            if not isinstance(allocations, list) or not allocations or not all(isinstance(item, dict) for item in allocations):
                raise ValueError('请选择发票并填写关联金额')
            used = set()
            for item in allocations:
                try:
                    invoice_id = int(item['invoice_id'])
                except (KeyError, TypeError, ValueError, OverflowError):
                    raise ValueError('发票编号无效')
                if invoice_id in used:
                    raise ValueError('同一发票只能提交一次')
                used.add(invoice_id)
                current = conn.execute('''SELECT amount FROM business_links WHERE company_id=?
                    AND relation='invoice_bank' AND left_id=? AND right_id=?''', (cid, invoice_id, bank_id)).fetchone()
                if current is not None:
                    if data.clean_number(item.get('amount')) == current['amount']:
                        continue
                    raise ValueError('发票已关联，请刷新后修改已关联金额')
                performance.save_link(conn, cid, dict(relation='invoice_bank', left_id=invoice_id, right_id=bank_id,
                                                      amount=item.get('amount')))
        return jsonify(success=True)

    @bp.route('/api/performance', methods=['GET', 'POST', 'DELETE'])
    def match_workspace():
        cid = company_id_from()
        with connect() as conn:
            # Serialize read/validate/write to prevent two allocations spending the same balance.
            if request.method != 'GET':
                conn.execute('BEGIN IMMEDIATE')
            if request.method == 'POST':
                p = request.get_json(silent=True) or {}
                if 'allocations' in p:
                    allocations = p['allocations']
                    if not isinstance(allocations, list) or not allocations or not all(isinstance(item, dict) for item in allocations):
                        raise ValueError('请选择两侧记录并填写关联金额')
                    for item in allocations:
                        performance.save_link(conn, cid, {
                            'relation': p.get('relation'), 'left_id': item.get('left_id'), 'right_id': item.get('right_id'),
                            'amount': item.get('amount'), 'add_amount': True,
                        })
                else:
                    performance.save_link(conn, cid, p)
            elif request.method == 'DELETE':
                p = request.get_json(silent=True) or {}
                deleted = 0
                if 'ids' in p:
                    raw_ids = p.get('ids')
                    if not isinstance(raw_ids, list) or not raw_ids:
                        raise ValueError('请选择要解除的关联')
                    ids = []
                    for value in raw_ids:
                        try:
                            value = int(value)
                        except (TypeError, ValueError):
                            raise ValueError('关联记录无效')
                        if value not in ids:
                            ids.append(value)
                    relation = p.get('relation')
                    if relation and relation not in performance.RELATIONS:
                        raise ValueError('未知匹配类型')
                    for start in range(0, len(ids), 400):
                        chunk = ids[start:start + 400]
                        sql = ('DELETE FROM business_links WHERE company_id=? AND id IN (' + ','.join('?' * len(chunk)) + ')')
                        params = [cid, *chunk]
                        if relation:
                            sql += ' AND relation=?'
                            params.append(relation)
                        deleted += conn.execute(sql, params).rowcount
                else:
                    cur = conn.execute('DELETE FROM business_links WHERE id=? AND company_id=?', (p.get('id'), cid))
                    deleted = cur.rowcount
            result = performance.workspace(conn, cid, request.args)
            if request.method == 'DELETE':
                result['deleted'] = deleted
        return jsonify(result)

    @bp.route('/api/performance/auto', methods=['POST'])
    def auto_match():
        cid = company_id_from()
        p = request.get_json(silent=True) or {}
        relation = p.get('relation', 'contract_invoice')
        selections = p.get('allocations')
        if not isinstance(selections, list) or not selections or not all(isinstance(item, dict) for item in selections):
            raise ValueError('请先核对并确认自动匹配建议')
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            result = performance.workspace(conn, cid, {**p, 'relation': relation})
            candidates = {(r['left_id'], r['right_id'], r['amount']): r for r in result['candidates']}
            for item in selections:
                try:
                    key = (int(item['left_id']), int(item['right_id']), float(item['amount']))
                except (KeyError, TypeError, ValueError):
                    raise ValueError('自动匹配建议无效，请重新生成')
                candidate = candidates.pop(key, None)
                if candidate is None:
                    raise ValueError('待匹配记录已变化，请重新生成建议后确认')
                performance.save_link(conn, cid, dict(relation=relation, add_amount=True, **candidate))
        return jsonify(success=True, matched=len(selections))

    @bp.route('/api/performance/nodes', methods=['POST', 'DELETE'])
    def nodes():
        cid = company_id_from()
        p = request.get_json(silent=True) or {}
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if request.method == 'DELETE':
                conn.execute('DELETE FROM performance_nodes WHERE id=? AND company_id=?', (p.get('id'), cid))
            else:
                contract = conn.execute('SELECT * FROM contracts WHERE company_id=? AND id=?', (cid, p.get('contract_id'))).fetchone()
                if not contract:
                    raise ValueError('合同不存在')
                amount = data.clean_number(p.get('amount'))
                due = str(p.get('due_date') or '')
                try:
                    date.fromisoformat(due)
                except ValueError:
                    raise ValueError('请选择履约日期')
                used = conn.execute('SELECT COALESCE(SUM(amount),0) FROM performance_nodes WHERE company_id=? AND contract_id=?', (cid, contract['id'])).fetchone()[0]
                if amount <= 0 or used + amount > contract['total_amount'] + .001:
                    raise ValueError('节点金额须大于零，且合计不能超过合同金额')
                conn.execute('INSERT INTO performance_nodes(company_id,contract_id,name,due_date,amount,created_at) VALUES(?,?,?,?,?,?)',
                             (cid, contract['id'], str(p.get('name') or '收付款节点'), due, amount, datetime.now().isoformat(timespec='seconds')))
        return jsonify(success=True)

    app.register_blueprint(bp)


def match_receipt(conn, company_id, fields):
    from .engine import canonical_name, load_counterparty_aliases
    from .receipt_parsers import account_digits
    reference = fields.get('txn_ref') or fields.get('receipt_no')
    amount = fields.get('amount')
    if reference:
        hits = conn.execute('SELECT id FROM bank_txns WHERE company_id=? AND txn_ref=? AND (? IS NULL OR ABS(amount-?)<0.01)', (company_id, reference, amount, amount)).fetchall()
        if len(hits) == 1:
            return hits[0][0]
    receipt_date = fields.get('receipt_date') or fields.get('txn_date')
    if amount is None or not receipt_date:
        return None
    aliases = load_counterparty_aliases(conn, company_id)
    party = {side: canonical_name(fields.get(side + '_name') or '', aliases) for side in ('payer', 'payee')}
    accounts = {side: account_digits(fields.get(side + '_account')) for side in ('payer', 'payee')}
    found = []
    for row in conn.execute('SELECT id,txn_date,direction,counterparty,account_no,counterparty_account FROM bank_txns WHERE company_id=? AND ABS(amount-?)<0.01', (company_id, amount)):
        try:
            near = abs((date.fromisoformat(row['txn_date']) - date.fromisoformat(receipt_date)).days) <= 3
        except (ValueError, TypeError):
            continue
        own, other = ('payee', 'payer') if row['direction'] == 'in' else ('payer', 'payee')
        own_account = account_digits(row['account_no'])
        other_account = account_digits(row['counterparty_account'])
        own_account_match = own_account and own_account == accounts[own]
        other_account_match = other_account and other_account == accounts[other]
        known_accounts = {value for value in accounts.values() if value}
        if own_account in known_accounts and not own_account_match:
            continue
        name_match = party[other] and canonical_name(row['counterparty'], aliases) == party[other]
        if near and (name_match or other_account_match or own_account_match):
            found.append(row['id'])
    return found[0] if len(found) == 1 else None


def relink_receipts(db_path, company_id):
    """Support either import order: receipt first or statement first."""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute('SELECT id,fields_json FROM documents WHERE company_id=? AND kind="receipt" AND bank_id IS NULL AND bank_manually_set=0 AND superseded=0', (company_id,)):
            bank_id = match_receipt(conn, company_id, json.loads(row['fields_json'] or '{}'))
            if bank_id:
                conn.execute('UPDATE documents SET bank_id=? WHERE id=?', (bank_id, row['id']))
