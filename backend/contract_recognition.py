"""本机合同识别：原文提取 / 离线 OCR + 有出处的字段建议，不自动落库。"""
from __future__ import annotations

import io
import re
import threading
import unicodedata
import zipfile
from contextlib import closing
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET
from . import word_pdf
from .config import CONTRACT_MAX_BYTES, CONTRACT_MAX_MB, CONTRACT_MAX_PDF_PAGES
from .contract_document_fields import labeled_totals, written_contract_totals, extract_items, company_key, header_label
from .contract_payments import (extract_payment_plan, installment_rows, recurring_fee_plan,
                                deposit_plan)
from .ocr_table_layout import format_ocr

MAX_BYTES = 25 * 1024 * 1024
MAX_FILES = 10
MAX_PAGES = 30
MAX_TEXT = 180000
EXTENSIONS = {'.pdf', '.docx', '.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tif', '.tiff'}
_engine = None
_ocr_lock = threading.Lock()
_pdf_lock = threading.Lock()  # PDFium 不支持并行调用。

# 签约方标签词表。缺词会让整份合同「主体识别为空」（租赁合同的「出租人/承租人」曾整类漏掉）。
ROLE_NAMES = ('甲方|乙方|丙方|买方|卖方|需方|供方|采购方|供货方|供应方|销售方|购买方|'
              '出租方|承租方|出租人|承租人|出卖人|买受人|定作人|承揽人|贷款人|借款人|'
              '委托方|受托方|委托人|受托人|发包方|承包方|让与人|受让人|许可人|被许可人')
ROLE_NAME_SET = frozenset(ROLE_NAMES.split('|'))


class RecognitionError(ValueError):
    pass


def own_subject_matches(own_name, own_tax_id, company):
    """识别草稿归属校验：与识别端同一套我方判定（精确一致，或 OCR 缺字时短名按序包含）。"""
    company = dict(company or {})
    if own_tax_id and company.get('tax_id') and company_key(own_tax_id) == company_key(company['tax_id']):
        return True
    name, comp = company_key(own_name), company_key(company.get('name'))
    if not name or not comp:
        return False
    if name == comp:
        return True
    short, long_ = (name, comp) if len(name) <= len(comp) else (comp, name)
    it = iter(long_)
    return len(short) >= 4 and len(long_) - len(short) <= 12 and all(ch in it for ch in short)


def _ocr(image, max_side=None):
    global _engine
    from PIL import ImageOps
    image = ImageOps.exif_transpose(image).convert('RGB')
    image.thumbnail((max_side, max_side) if max_side else (2400, 3200))
    try:
        with _ocr_lock:
            if _engine is None:
                from rapidocr_onnxruntime import RapidOCR
                _engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=2)
            from rapidocr_onnxruntime.utils.infer_engine import ONNXRuntimeError
            try:
                result, _ = _engine(image)
            except ONNXRuntimeError as exc:
                if not re.search(r'allocat|out of memory', str(exc), re.IGNORECASE):
                    raise
                image.thumbnail((832, 832))
                result, _ = _engine(image)
    except ImportError as exc:
        raise RecognitionError('未安装本机 OCR 组件，请安装完整版或更新依赖后重试。') from exc
    return format_ocr(result,image)


def _is_scan(page, image_type):
    width, height = page.get_size()
    for obj in page.get_objects(filter=[image_type], max_depth=3):
        left, bottom, right, top = obj.get_bounds() if hasattr(obj, 'get_bounds') else obj.get_pos()
        if right - left >= 0.85 * width and top - bottom >= 0.85 * height:
            return True
    return False


def _scan_priority(text, index):
    """用扫描件已有的文字层定位台账关键信息所在页。"""
    if index < 2:
        return 3
    compact = re.sub(r'[\s`]', '', unicodedata.normalize('NFKC', text))
    if re.search(r'合同(?:价格|总价.{0,10}大写)|税率[:：为]?\d{1,2}%|(?:年.{0,8}月.{0,8}日|\d{1,2}日)(?:签订|签署|签约)', compact):
        return 2
    if re.search(r'签订(?:时间|日期)[:：]|合同(?:编号|名称)[:：]|(?:买方|卖方|质保金)[:：()]|(?:付|结)款(?:方式|计划)|首付|第[二三四五六\d]次付款', compact):
        return 1
    return 0


def _read_pdf_pages(doc, image_type, contract_import):
    texts, scan_priorities = [], []
    for index, page in enumerate(doc):
        with closing(page), closing(page.get_textpage()) as text_page:
            content = text_page.get_text_range()
            texts.append(content)
            if contract_import and _is_scan(page, image_type):
                priority = _scan_priority(content, index)
                # 纯扫描件没有文字层，打分恒为 0；末页是签字盖章页，签订日期常被红章压住，
                # 必须按关键页走红通道去章，否则「2026年12月7日」只会读到「2026年」。
                if index == len(doc) - 1:
                    priority = max(priority, 2)
                if priority:
                    scan_priorities.append((priority, index))
    # 文字层较完整的长合同只重读关键页，扫描纯图片页仍走逐页 OCR。
    key_pages = {index for _, index in sorted(scan_priorities, key=lambda pair: (-pair[0], pair[1]))[:6]}
    used_ocr = set()
    for index, content in enumerate(texts):
        if index not in key_pages and len(re.sub(r'\s', '', content)) >= 40:
            continue
        with closing(doc[index]) as page:
            longest_side = max(page.get_size())
            scale = min(3.0, 3000 / longest_side) if index in key_pages else min(2.0, 2600 / longest_side)
            with closing(page.render(scale=scale)) as bitmap:
                image = bitmap.to_pil()
                if index in key_pages:
                    # 红色印章在红通道较浅，可以读出底下的黑字。
                    image = image.convert('RGB').getchannel('R')
                recognized = _ocr(image, max_side=1440 if index in key_pages else None)
        if recognized.strip():
            texts[index] = recognized
            used_ocr.add(index)
    return texts, used_ocr, key_pages


def extract_file(raw: bytes, filename: str, pdf_mode='word_first'):
    ext = Path(filename).suffix.lower()
    if ext == '.doc':
        raise RecognitionError('旧版 .doc 请用 Word 另存为 .docx 或 PDF 后上传；无需上传到第三方。')
    if ext not in EXTENSIONS:
        raise RecognitionError('支持 PDF、Word（.docx）、JPG / PNG / BMP / WebP / TIFF 图片。')
    if not raw:
        raise RecognitionError('文件为空，请重新选择。')
    max_bytes = CONTRACT_MAX_BYTES if pdf_mode == 'contract' else MAX_BYTES
    if len(raw) > max_bytes:
        raise RecognitionError(f'文件大小不能超过 {max_bytes // (1024 * 1024)} MB，请压缩或分拆后上传。')
    pages, method, warnings = [], '文字提取', []
    try:
        if ext == '.docx':
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                infos = z.infolist()
                if sum(i.file_size for i in infos) > 80 * 1024 * 1024:
                    raise RecognitionError('Word 文档解压后过大，请另存为 PDF 后重试。')
                ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                root = ET.fromstring(z.read('word/document.xml'))
                chunks = []
                body = root.find('w:body', ns)
                def paragraph(p):
                    return ''.join((node.text or '') if node.tag.endswith('}t') else
                                   ('\t' if node.tag.endswith('}tab') else '\n' if node.tag.endswith('}br') else '')
                                   for node in p.iter())
                for block in (body if body is not None else root):
                    if block.tag.endswith('}tbl'):
                        for row in block.findall('w:tr', ns):
                            chunks.append('\t'.join(' '.join(paragraph(p) for p in cell.findall('.//w:p', ns))
                                                      for cell in row.findall('w:tc', ns)))
                    elif block.tag.endswith('}p'):
                        chunks.append(paragraph(block))
                    else:
                        chunks.extend(paragraph(p) for p in block.findall('.//w:p', ns))
                text = '\n'.join(chunks)
                pages.append(text)
                images = [i for i in infos if i.filename.startswith('word/media/') and
                          Path(i.filename).suffix.lower() in EXTENSIONS - {'.pdf', '.docx'}]
                # 纯扫描 Word 的正文没有可提取文字，识别其中图片。
                if len(re.sub(r'\s', '', text)) < 40 and images:
                    if len(images) > MAX_PAGES:
                        raise RecognitionError('扫描 Word 图片超过 30 张，请分拆后识别。')
                    from PIL import Image
                    pages = []
                    for info in images:
                        with Image.open(io.BytesIO(z.read(info))) as image:
                            if image.width * image.height > 30000000:
                                raise RecognitionError('图片像素过大，请压缩到 3000 万像素以内。')
                            pages.append(_ocr(image))
                    method = 'Word 图片 OCR'
                elif images:
                    warnings.append('Word 中的嵌入图片未识别；如关键条款在图片内，请另传图片或 PDF。')
        elif ext == '.pdf':
            if not raw.startswith(b'%PDF-'):
                raise RecognitionError('文件内容不是有效 PDF。')
            import pypdfium2 as pdfium
            with _pdf_lock, pdfium.PdfDocument(raw) as doc:
                max_pages = CONTRACT_MAX_PDF_PAGES if pdf_mode == 'contract' else MAX_PAGES
                if len(doc) > max_pages:
                    raise RecognitionError(f'PDF 超过 {max_pages} 页，请分拆后识别，避免遗漏条款。')
                if pdf_mode == 'word_first':
                    try:
                        converted = word_pdf.convert_pdf(raw)
                        word_text, _, notices = extract_file(converted, 'converted.docx', pdf_mode='builtin')
                        return word_text, {'file_name':filename, 'pages':len(doc), 'method':'Microsoft Word PDF 重排（本机）'}, notices + ['本机 Word 已完成 PDF 重排；扫描件与复杂表格仍须对照原件核对。']
                    except word_pdf.WordUnavailable as exc:
                        warnings.append(str(exc))
                    except RecognitionError:
                        warnings.append('Word 转换后的文字不足或无法读取，已改用内置 PDF / OCR 识别。')
                pages, used_ocr, key_pages = _read_pdf_pages(doc, pdfium.raw.FPDF_PAGEOBJ_IMAGE, pdf_mode == 'contract')
                if used_ocr and len(used_ocr) == len(pages):
                    method = '扫描件逐页 OCR（本机）'
                elif used_ocr & key_pages:
                    method = 'PDF 文字 + 合同关键页 OCR（本机）'
                elif used_ocr:
                    method = 'PDF 文字 + 扫描 OCR'
                else:
                    method = 'PDF 文字提取'
                warnings.append('PDF 优先提取文字；文字页内的独立图片条款请对照原件核查。')
        else:
            from PIL import Image, ImageSequence
            with Image.open(io.BytesIO(raw)) as image:
                if getattr(image, 'n_frames', 1) > MAX_PAGES:
                    raise RecognitionError('多页图片超过 30 页，请分拆后上传。')
                for frame in ImageSequence.Iterator(image):
                    if frame.width * frame.height > 30000000:
                        raise RecognitionError('图片像素过大，请压缩到 3000 万像素以内。')
                    pages.append(_ocr(frame.copy()))
            method = '本机图片 OCR'
    except RecognitionError:
        raise
    except ImportError as exc:
        raise RecognitionError('识别组件未就绪，请安装完整版或更新依赖。') from exc
    except Exception as exc:
        raise RecognitionError('无法读取文件，可能已损坏、加密或格式不匹配；请另存为 PDF / DOCX 后重试。') from exc
    text = '\n\n'.join(pages)
    if len(text) > MAX_TEXT:
        raise RecognitionError('文档文字过多，请分拆后识别，避免截断遗漏。')
    if len(re.sub(r'\s', '', text)) < 8:
        raise RecognitionError('没有识别到足够文字，请上传清晰正向的原件或文字版文件。')
    return text, {'file_name': filename, 'pages': len(pages), 'method': method}, warnings


def _table_totals(lines):
    from decimal import Decimal, InvalidOperation
    def money(value):
        value = re.sub(r'\s', '', value).replace('·', '.').replace('。', '.')
        if not re.fullmatch(r'[¥￥]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:[.]\d{1,4})?(?:元)?', value):
            return None
        try:
            amount = Decimal(value.replace(',', '').replace('¥','').replace('￥','').removesuffix('元'))
            return amount if 0 < amount < Decimal('1e14') else None
        except InvalidOperation:
            return None
    amounts, notices = [], []
    if not any('金额' in line or '小计' in line for line in lines):
        return amounts, notices
    for index, header in enumerate(lines):
        columns = [header_label(c) for c in header.split('\t')]
        amount_cols = [i for i,c in enumerate(columns) if c in {'金额', '小计', '合计', '含税金额', '含税总价', '总价', '价税合计'}]
        if len(amount_cols) != 1:
            continue
        pos = amount_cols[0]
        item_cols = [i for i,c in enumerate(columns) if c in {'产品名称','物料编码','物料名称','商品名称','品名','项目名称','服务名称','服务内容','规格型号','名称','名'} or c.endswith('名称')]
        item_sum = Decimal(0); item_count = 0
        for line in lines[index+1:index+35]:
            if re.match(r'备注|以下为|[0-9]+[.、]付款|付款方式', line):
                break
            cells = line.split('\t')
            if len(cells) <= pos:
                continue
            value = money(cells[pos])
            if value is None:
                continue
            explicit = any(re.fullmatch(r'(?:合计|总计|价税合计)[:：]?', re.sub(r'\s', '', c)) for c in cells[:pos])
            is_item = any(i < len(cells) and cells[i].strip() for i in item_cols)
            if explicit:
                amounts.append((float(value), '表格金额列：' + header + ' / ' + line))
            elif not is_item and item_count and value == item_sum and all(not c.strip() or money(c) is not None for c in cells[:pos]):
                amounts.append((float(value), '表格金额列汇总行（与前述明细合计一致）：' + header + ' / ' + line))
                notices.append('表格合计标签未完整识别；金额取自与明细求和一致的汇总行，请重点核对。')
            elif is_item:
                item_sum += value; item_count += 1
    for i, line in enumerate(lines):
        if not re.match(r'^(?:合计|总计|价税合计)(?:[:：]|\s|$)', line):
            continue
        scope = [line] if len(line.split('\t')) > 1 else lines[i:i+4]
        candidates = []
        for row in scope:
            for cell in row.split('\t'):
                clean = re.sub(r'^(?:合计|总计|价税合计)[:：]?', '', cell).strip()
                if not any(mark in clean for mark in (',', '.', '·', '元', '￥', '¥')):
                    continue
                value = money(clean)
                if value is not None:
                    candidates.append(value)
        if len(set(candidates)) == 1:
            amounts.append((float(candidates[0]), '表格合计：' + ' / '.join(scope)))
    return amounts, notices


def parse_fields(text: str, company: dict):
    text = unicodedata.normalize('NFKC', text).replace('\r', '')
    text = re.sub(r'(?<![A-Za-z])PPP\s*项口(?=[\u4e00-\u9fff])', 'PPP项目', text)
    text = re.sub(r'(甲方|乙方|丙方)\s*=', r'\1:', text)
    lines = [re.sub(r' +', ' ', x).strip(' ') for x in text.splitlines() if x.strip()]
    # OCR 常把「甲方：」与单位名拆成相邻两行，先合并该显式标签。
    role_names = ROLE_NAMES
    lines = re.sub(r'((?:' + role_names + r')(?:[（(][^）)]{0,20}[）)])?\s*[:：])\n', r'\1', '\n'.join(lines)).splitlines()
    fields, evidence, warnings = {}, {}, []

    def put(key, value, source):
        if value is not None and value != '':
            fields[key] = value
            evidence[key] = source[:350]

    # 只提取显式标签后的值；不把文件名、首个数字等当作合同事实。
    def labeled(labels, maxlen=100, optional_colon=False):
        separator = r'\s*[:：]?\s*' if optional_colon else r'\s*[:：]\s*'
        pattern = re.compile(r'(?:' + labels + r')' + separator + r'(.{1,' + str(maxlen) + '})')
        for i, line in enumerate(lines):
            match = pattern.search(line)
            if match:
                value = match.group(1).strip()
                return value, line
            if re.fullmatch(r'(?:' + labels + r')\s*[:：]?', line) and i + 1 < len(lines):
                return lines[i + 1][:maxlen], line + ' ' + lines[i + 1]
        return None, ''

    cover_subject = ''
    value, source = labeled('合同名称|协议名称|合同标题')
    if value:
        put('name', value, source)
    else:
        for index, line in enumerate(lines[:16]):
            title_cell = next((c.strip() for c in line.split('\t') if c.strip()), '')
            if re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9 ()（）·—&-]{1,65}(?:合同|协议|协议书|合同书)(?:\s*\([^()]{1,15}\))?', title_cell):
                previous = lines[index - 1] if index else ''
                project_continues = re.match(r'^工程\s*(?:PPP\s*)?项目', title_cell)
                if (re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9 ()·—&-]{3,50}(?:工程|项目)', previous)
                        or project_continues and re.fullmatch(r'[\u4e00-\u9fff]{5,50}', previous)):
                    cover_subject = title_cell[project_continues.end():] if project_continues else title_cell
                    put('name', previous + title_cell, previous + '\n' + line)
                    break
                put('name', title_cell, line)
                break
    value, source = labeled('合同编号|合约编号|协议编号|合同号', 80, optional_colon=True)
    if value:
        candidate = re.split(r'\t|\s*(?:签订时间|签订日期|签订地点)\s*[:：]', value, maxsplit=1)[0].strip()
        match = re.fullmatch(r'[A-Za-z0-9\u4e00-\u9fff_./()—-]+', candidate)
        if match:
            put('contract_no', match.group(), source)

    norm = company_key

    def _in_order(short, long):
        it = iter(long)
        return all(ch in it for ch in short)

    def _same_entity(a, b):
        """同一单位的不同写法（正文全称 vs 盖章区残缺名）：归一后短名按序包含于长名。"""
        ka, kb = norm(a), norm(b)
        if not ka or not kb:
            return False
        short, long_ = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
        return short == long_ or (len(short) >= 4 and _in_order(short, long_))

    candidates = []
    role_names = ROLE_NAMES
    # 正文经 NFKC 归一后全角冒号/逗号已变半角，分隔符两类都要认。
    label_pattern = re.compile(r'(' + role_names + r')(?:\s*\(\s*([^)]{1,20})\s*\))?\s*[:：，,]')
    # 名称在遇到下一个角色标签、地址/税号/联系电话等从属信息或分号处结束；无需空格的粘连也截断。
    name_stop = re.compile(r'\t|\s+(?:地址|税号|统一社会信用代码|法定代表人|联系人|合约编号|合同编号)|[;；]'
                           r'|住所地|注册地址|联系地址|法定代表人|统一社会信用代码|纳税人识别号|联系电话|联系人|电话|传真|开户|账号|签订时间|签订日期|签约时间')
    for i, line in enumerate(lines):
        # 一行里先后出现的多个签约方（甲方：A公司（以下简称甲方）乙方：B公司）逐段提取。
        head = label_pattern.match(line.strip())
        if not head:
            continue
        rest = line.strip()[head.end():].lstrip(' \t　')
        segments = [[head, rest]]
        while True:
            nxt = label_pattern.search(rest)
            if not nxt:
                break
            segments[-1][1] = rest[:nxt.start()]
            rest = rest[nxt.end():].lstrip(' \t　')
            segments.append([nxt, rest])
        for label, raw in segments:
            primary = label[1]
            alias = re.sub(r'\s', '', label[2] or '')
            role = alias if alias in {'甲方', '乙方', '丙方'} else primary
            business_role = primary if primary != role else alias if alias != role else ''
            name = name_stop.split(raw)[0].strip()
            name = re.sub(r'[（(]\s*(?:以下简称|下称|简称)[^）)]{0,8}[）)]', '', name).strip()
            # 填空下划线常被 OCR 粘在单位名前（`_资阳卓美…`）。
            name = name.strip('_＿-— ') or name
            name = re.sub(r'(?<=[\u4e00-\u9fff()]) +(?=[\u4e00-\u9fff()])', '', name)
            if not name or len(name) > 100 or name in ROLE_NAME_SET | {'盖章', '(盖章)', '签章'}:
                continue
            following = '\n'.join(lines[i + 1:i + 5])
            next_role = label_pattern.search(following)
            if next_role:
                following = following[:next_role.start()]
            tax_text = raw + '\n' + following if len(segments) == 1 else raw
            tax = re.search(r'(?:统一社会信用代码|纳税人识别号|税号)\s*[:：]\s*([A-Za-z0-9]{15,20})(?![A-Za-z0-9])', tax_text)
            candidate = {'role': role, 'name': name, 'tax_id': tax[1].upper() if tax else '', 'source': line}
            if business_role:
                candidate['business_role'] = business_role
            # 同一角色的多个候选（正文全称 + 盖章区残缺名）按「短名按序包含于长名」并成一条，保留最完整写法。
            same = next((c for c in candidates if c['role'] == role and _same_entity(c['name'], name)), None)
            if same:
                if business_role:
                    same.setdefault('business_role', business_role)
                if len(name) > len(same['name']):
                    merged_tax = same['tax_id'] or candidate['tax_id']
                    same.update(candidate)
                    same['tax_id'] = merged_tax
                elif not same['tax_id'] and candidate['tax_id']:
                    same['tax_id'] = candidate['tax_id']
            elif not any(c['name'] == name and c['role'] == role for c in candidates):
                candidates.append(candidate)

    # 丢弃已读到同角色全称时的单字 OCR 残片。
    candidates = [c for c in candidates if len(c['name']) > 1 or not any(
        other['role'] == c['role'] and len(other['name']) >= 4 and other['name'].startswith(c['name'])
        for other in candidates
    )]

    # The same party is commonly printed once as "买方（甲方）" and again
    # in the seal block as "买方". Merge by normalized entity name before
    # selecting the opposite party.
    merged_candidates = []
    canonical_roles = {'甲方', '乙方', '丙方'}
    for candidate in candidates:
        same = next((item for item in merged_candidates
                     if _same_entity(item['name'], candidate['name'])), None)
        if same is None:
            merged_candidates.append(candidate)
            continue
        if same['role'] not in canonical_roles and candidate['role'] in canonical_roles:
            same['role'] = candidate['role']
        if candidate.get('business_role') and not same.get('business_role'):
            same['business_role'] = candidate['business_role']
        if len(candidate['name']) > len(same['name']):
            same['name'] = candidate['name']
        if not same.get('tax_id') and candidate.get('tax_id'):
            same['tax_id'] = candidate['tax_id']
    candidates = merged_candidates

    def _is_own(candidate_name, tax_id=''):
        """我方判定：名称/税号精确一致；OCR 缺字串字时，短名按序包含于公司名也算同一单位。"""
        own_name, company_name = norm(candidate_name), norm(company.get('name'))
        if tax_id and tax_id == company.get('tax_id'):
            return True
        if not own_name or not company_name:
            return False
        if own_name == company_name:
            return True
        short, long = (own_name, company_name) if len(own_name) <= len(company_name) else (company_name, own_name)
        return len(short) >= 4 and len(long) - len(short) <= 12 and _in_order(short, long)

    own = [c for c in candidates if _is_own(c['name'], c['tax_id'])]
    if len(own) > 1:
        exact = [c for c in own if norm(c['name']) == norm(company.get('name')) or
                 (c['tax_id'] and c['tax_id'] == company.get('tax_id'))]
        own = exact[:1] if exact else [max(own, key=lambda c: len(c['name']))]
    others = [c for c in candidates if c not in own]
    company_like = re.compile(r'(?:股份)?有?限?公司|医院|诊所|门诊部|卫生院|研究所|研究院|事务所|工作室|经营部|经销部|合伙企业|大学|学院|学校|集团|银行|合作社|厂|商行|商店')
    if len(own) == 1:
        opposite = {'甲方': '乙方', '乙方': '甲方'}.get(own[0]['role'])
        if opposite and any(c['role'] == opposite for c in others):
            others = [c for c in others if c['role'] != own[0]['role']]
        if len(others) == 1:
            counterparty = others[0]
        else:
            # 盖章区常混入残缺候选：仅当唯一候选具有企业/机构名称形状时自动选它，其余留给人工核对。
            plausible = [c for c in others if company_like.search(c['name'])]
            counterparty = plausible[0] if len(plausible) == 1 else None
            if counterparty:
                warnings.append('对方签约方存在多个识别候选，已自动取名称最完整的一家，请对照原件核对；也可在识别结果中手工修改。')
        if counterparty:
            put('counterparty_name', counterparty['name'], counterparty['source'])
            put('counterparty_tax_id', counterparty['tax_id'], counterparty['source'])
        role = own[0]['role']
        descriptions = re.findall(re.escape(role) + r'\s*\(([^)]{1,12})\)', text)
        incoming = {'供方','卖方','供货方','供应方','供应商','收款方','出租方','承包方',
                    '出租人','出卖人','让与人','许可人','承揽人'}
        outgoing = {'需方','买方','采购方','采购人','付款方','承租方','发包方',
                    '承租人','买受人','受让人','被许可人','定作人'}
        if descriptions and set(descriptions) <= incoming:
            put('direction', '销售', '；'.join(role+'('+d+')' for d in descriptions))
        elif descriptions and set(descriptions) <= outgoing:
            put('direction', '采购', '；'.join(role+'('+d+')' for d in descriptions))
        business_role = own[0].get('business_role') or role
        if business_role in incoming | {'贷款人', '受托方'}:
            put('direction', '销售', own[0]['source'])
        elif business_role in outgoing | {'借款人', '委托方'}:
            put('direction', '采购', own[0]['source'])
        if not fields.get('direction') and role in {'甲方', '乙方'} and not re.search(r'借款|贷款|融资|租赁', fields.get('name','')):
            trade = re.search(r'甲方应付乙方|甲方付款后|甲方.{0,65}从乙方(?:购买|采购)[^,。]{0,40}|甲方.{0,65}向乙方.{0,40}支付|乙方.{0,65}向甲方.{0,40}供货', text)
            if trade:
                put('direction', '采购' if role == '甲方' else '销售', trade[0])
        company_match = {'status': 'matched' if counterparty else 'own_matched',
                         'company_name': company.get('name', ''),
                         'own_party': own[0], 'counterparty': counterparty}
    else:
        company_match = {'status': 'unmatched', 'company_name': company.get('name', ''),
                         'own_party': None, 'counterparty': None}
        if candidates:
            warnings.append('当前公司未唯一匹配合同主体，请先选择或新增合同对应公司后重新导入。')
        else:
            warnings.append('未识别到合同主体，请核对原件或更换识别方式。')
    if len(own) == 1 and not fields.get('counterparty_name'):
        warnings.append('对方单位没有在原件中识别到；识别结果里的「对方单位」可以直接手工填写后再加入录入表。')

    money_pattern = re.compile(r'(?:合同(?:总金额|总价款|总价|总额|金额)|(?:设备|项目|采购|销售)?\s*的?\s*总价(?:款)?|价税合计|含税总(?:金额|价款|价)|租金总额|借款本金|借款金额)'
                               r'\s*(?:[（(][^）)]{0,15}[）)])?\s*[:：为]?\s*(?:人民币|RMB|CNY)?\s*[¥￥]?\s*'
                               r'(\d[\d,，]*(?:\.\d{1,2})?)\s*(亿元|万元|元|万|亿)?')
    amounts = []
    for line in lines:
        for m in money_pattern.finditer(line):
            if re.match(r'\s*[.。]?\s*[%‰倍]', line[m.end():]):continue
            if re.search(r'不含税|未税|税前', line[:m.start()]):
                continue
            amount = float(m[1].replace(',', '').replace('，', ''))
            amount *= {'万元': 10000, '万': 10000, '亿元': 100000000, '亿': 100000000}.get(m[2], 1)
            if 0 < amount < 1e14:
                amounts.append((round(amount, 2), line))
    amounts.extend(written_contract_totals(lines) or labeled_totals(lines))
    explicit_amounts=bool(amounts)
    table_amounts, table_notices = _table_totals(lines)
    if table_amounts:
        amounts.extend(table_amounts)
        if not explicit_amounts:warnings.extend(table_notices)
    gross_marker = re.compile(
        r'价税合计|含税|合同(?:总金额|总价款|总价|总额|金额)|'
        r'(?:设备|项目|采购|销售)?\s*的?\s*总价|租金总额|借款(?:本金|金额)|'
        r'金额合计|合计金额|总金额|总计|金额大写|小写金额|表格合计|表格金额列')
    excluded_amount = re.compile(
        r'不含税|未税|税前|首付款|尾款|预付款|定金|进度款|发货款|到货款|'
        r'质保金|违约金|支付|付款|折合|支付至|收到发票')
    gross_amounts = [(value, source) for value, source in amounts
                     if gross_marker.search(source) and not excluded_amount.search(source)]
    selected_amounts = gross_amounts or amounts
    unique = {value for value, _ in selected_amounts}
    items=extract_items(lines)
    product_names=list(dict.fromkeys(item['name'] for item in items))
    cover_product = re.sub(r'(?:采购|销售|购销|买卖)合同(?:书)?$', '', cover_subject)
    if cover_product and cover_product != cover_subject:
        put('product_service_name', cover_product, evidence['name'])
    elif product_names:
        put('product_service_name','；'.join(product_names),items[0]['source'])
    else:
        product,source=labeled('产品名称|服务名称|服务项目|商品名称|服务内容|委托内容|服务范围')
        if product:put('product_service_name',product,source)
    if not fields.get('product_service_name'):
        # 无产品表也无显式标签的服务类合同：从合同标题派生标的（去尾缀，剩余部分不含「合同/协议」才可信）。
        derived=re.sub(r'[(（][^）)]*[）)]\s*$','',fields.get('name','')).strip()
        derived=re.sub(r'(?:合同书|合同|协议书|协议|订单)+$','',derived).strip()
        if 4 <= len(derived) <= 30 and not re.search(r'合同|协议',derived):
            put('product_service_name',derived,evidence.get('name',''))
    if len(unique) == 1:
        put('total_amount', selected_amounts[0][0], selected_amounts[0][1])
    elif len(unique) > 1:
        warnings.append('发现多个合同总额，可能包含备选价或补充条款，请核对后填写金额。')
    installments = installment_rows(text)
    if not fields.get('total_amount') and len(installments) >= 2:
        put('total_amount', round(sum(row['amount'] for row in installments), 2),
            '分期表合计：' + ' / '.join(row['source'] for row in installments)[:300])
        warnings.append(f'合同金额取分期表 {len(installments)} 期合计；免租期折扣与保证金是否计入请核对。')
    tax_matches = [(float(m[1]), line) for line in lines for m in re.finditer(r'税\s*率\s*[:：为]?\s*(\d{1,3}(?:\.\d+)?)\s*%', line)]
    if len({x[0] for x in tax_matches}) == 1 and tax_matches[0][0] <= 100:
        put('tax_rate', tax_matches[0][0], tax_matches[0][1])
    # 填空式日期常写成 `[2027]年[1]月[1]日`，方括号要一起吃掉。
    date_pattern = (r'[\[【]?(20\d{2})\s*[\]】]?[\s_]*[年./-][\s_]*[\[【]?\s*(\d{1,2})\s*[\]】]?[\s_]*[月./-]'
                    r'[\s_]*[\[【]?\s*(\d{1,2})\s*[\]】]?[\s_]*日?')
    for key, labels in [('sign_date', '签订日期|签订时间|签约日期|签约时间|签署日期|签署时间|签约日|签单日期|签单时间|订立时间|订立日期|签定时间|签定日期'),
                        ('period_start', '开始日期|起始日期|生效日期|合同起始日'),
                        ('period_end', '结束日期|终止日期|到期日期|合同到期日|截止日期')]:
        found = []
        for line in lines:
            m = re.search(r'(?:' + labels + r')\s*[:：为]?[\s_]*' + date_pattern + r'(?!\d)', line)
            if not m and key == 'sign_date':
                m = re.search(r'本(?:合同|协议)(?:系)?于[\s_]*' + date_pattern + r'\s*(?:签订|签署|签约)', line)
            if m:
                try:
                    found.append((date(*map(int, m.groups())).isoformat(), line))
                except ValueError:
                    pass
        if len({x[0] for x in found}) == 1:
            put(key, found[0][0], found[0][1])
    for line in lines:
        m = re.search(r'(?:合同期限|租赁期限|服务期限|履行期限)\s*[:：为]?\s*(?:自)?\s*' + date_pattern + r'\s*(?:至|到|—|~|～|-)\s*' + date_pattern, line)
        if m:
            try:
                start, end = date(*map(int, m.groups()[:3])), date(*map(int, m.groups()[3:]))
                if start <= end:
                    put('period_start', start.isoformat(), line)
                    put('period_end', end.isoformat(), line)
            except ValueError:
                pass
    # 期限句常写成「自 2027年1月1日 至 2028年12月31日。租赁期限共计2年」，期限字样在日期之后，
    # 上面按标签在前的写法匹配不到；此处按「自…至…」+ 邻近期限关键词补一次。
    if not fields.get('period_start'):
        period_hint = re.compile(r'租赁期限|合同期限|服务期限|履行期限|租期|有效期')
        for index, line in enumerate(lines):
            m = re.search(r'(?:自\s*)?' + date_pattern + r'\s*(?:起)?\s*(?:至|到|—|~|～|-)\s*' + date_pattern, line)
            if not m or not period_hint.search('\n'.join(lines[max(0, index - 1):index + 2])):
                continue
            try:
                start, end = date(*map(int, m.groups()[:3])), date(*map(int, m.groups()[3:6]))
            except ValueError:
                continue
            if start <= end:
                put('period_start', start.isoformat(), line)
                put('period_end', end.isoformat(), line)
                break
    # 周期费（物业费等）与租金分期并列计价：节点单独生成，合同额按「租金 + 周期费」合并并注明构成。
    fee_plan = recurring_fee_plan(text, fields.get('period_start'), fields.get('period_end'))
    if fee_plan and installments and fields.get('total_amount'):
        fee_total = round(sum(row['amount'] for row in fee_plan), 2)
        rent_total = fields['total_amount']
        put('total_amount', round(rent_total + fee_total, 2),
            f'分期表租金 {rent_total:,.2f} + 周期费 {fee_total:,.2f}（{len(fee_plan)} 期）：'
            + ' / '.join(row['source'] for row in fee_plan)[:240])
        warnings.append(f'合同额 = 租金 {rent_total:,.2f} + 周期费 {fee_total:,.2f}（{len(fee_plan)} 期）；'
                        '若合同额只应放租金，请手工改回。')
    # 可退担保（租赁/履约保证金、押金）单列：不进合同额，只作为一笔独立付款义务。
    deposits = deposit_plan(text, fields.get('sign_date'))
    if deposits:
        put('deposit_amount', deposits[0]['amount'], deposits[0]['source'])
        warnings.append(f'另有保证金 {deposits[0]["amount"]:,.2f} 元（可退），未计入合同额；'
                        '已作为独立节点，如不需要可删除。')
    title = fields.get('name', '')
    if re.search(r'(?:采购|购买|销售|购销|买卖)(?:合同|协议)(?:书)?$', title):
        kind = 'sale' if fields.get('direction') == '销售' or (not fields.get('direction') and '销售' in title) else 'purchase'
    else:
        kind = next((kind for keyword, kind in [('融资租赁', 'finance_lease'), ('租赁', 'lease'), ('借款', 'loan'),
                 ('贷款', 'loan'), ('技术开发', 'tech_dev'), ('咨询', 'consult'), ('建设工程', 'construction'),
                 ('施工', 'construction'), ('运输', 'transport'), ('承揽', 'contract_work'),
                 ('采购', 'purchase'), ('销售', 'sale'), ('买卖', 'purchase' if fields.get('direction') == '采购' else 'sale')] if keyword in title), 'other')
    if kind in {'sale', 'purchase'} and fields.get('direction'):
        kind = 'sale' if fields['direction'] == '销售' else 'purchase'
    if not fields.get('direction'):
        warnings.append('收付方向待确认：我方收款选销售，我方付款选采购；甲乙方顺序不能判断收付。')
    payment_plan = extract_payment_plan(text, fields.get('total_amount'), fields.get('period_start'),
                                        fields.get('period_end'), fields.get('sign_date'))
    warnings.append('金额、日期、付款计划、收付方向与专属条款请对照原件核对。')
    return {'fields': fields, 'evidence': evidence, 'parties': candidates, 'company_match':company_match, 'items':items, 'suggested_kind': kind,
            'payment_plan': payment_plan, 'warnings': warnings, 'text': text,
            'missing': [k for k in ['name', 'counterparty_name', 'total_amount', 'sign_date'] if k not in fields]}
