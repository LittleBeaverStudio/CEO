"""合同金额与产品/服务明细：保留列关系，金额必须有出处。"""
from __future__ import annotations
import re
import unicodedata
from decimal import Decimal, InvalidOperation


def company_key(value):
    return re.sub(r'\s|[()（）]','',unicodedata.normalize('NFKC',str(value or ''))).casefold()


def number(value):
    value = re.sub(r'\s', '', unicodedata.normalize('NFKC',str(value))).replace('·','.').replace('。','.')
    if not re.fullmatch(r'[¥￥]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:[.]\d{1,4})?(?:元)?',value):
        return None
    try:
        n=Decimal(value.replace(',','').replace('¥','').replace('￥','').removesuffix('元'))
        return n if 0 <= n < Decimal('1e14') else None
    except InvalidOperation:
        return None


def chinese_money(value):
    digits=dict(zip('零〇壹贰叁肆伍陆柒捌玖一二三四五六七八九',[0,0,1,2,3,4,5,6,7,8,9,1,2,3,4,5,6,7,8,9]))
    def integer(s):
        for symbol,scale in [('亿',100000000),('万',10000)]:
            if symbol in s:
                left,right=s.split(symbol,1)
                return integer(left)*scale+integer(right)
        total=0;current=0
        for ch in s:
            if ch in digits:current=digits[ch]
            elif ch in '拾佰仟十百千':
                total+=(current or 1)*{'拾':10,'十':10,'佰':100,'百':100,'仟':1000,'千':1000}[ch];current=0
        return total+current
    value=value.replace('圆','元').removesuffix('整').removesuffix('正')
    if '元' not in value:return None
    whole,fraction=value.split('元',1)
    result=Decimal(integer(whole))
    for unit,scale in [('角',Decimal('.1')),('分',Decimal('.01'))]:
        m=re.search('(['+''.join(digits)+'])'+unit,fraction)
        if m:result+=digits[m[1]]*scale
    return result


def labeled_totals(lines):
    amounts=[]
    for raw in lines:
        line=unicodedata.normalize('NFKC',raw)
        # A payment clause may contain the word "金额" without describing
        # the contract total. Require an explicit total label here.
        if not re.search(r'金额合计|合计金额|价税合计|合同(?:总额|总价|金额|价款)|总金额|总计|合计|金额大写|小写金额',line):continue
        if re.search(r'不含税|未税|税前',line):continue
        # 分期款、比例款是合同总额的一部分而非总额本身，混入会与真总额冲突。
        if re.search(r'首付款|尾款|预付款|定金|进度款|发货款|到货款|质保金|违约金|支付|付款|折合|％|%',line):continue
        small=re.search(r'小写\s*\)?\s*[:：]?\s*(?:人民币)?\s*(?:[¥￥Y]\s*[.]?\s*)?(\d[\d,]*(?:[.]\d{1,4})?)',line)
        if small:
            value=number(small[1])
            if value is not None and value>0:amounts.append((float(value),line))
        upper=re.search(r'大写\s*\)?\s*[:：]?\s*(?:人民币)?\s*([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整正一二三四五六七八九十百千]{2,})',line)
        if upper:
            value=chinese_money(upper[1])
            if value is not None and value>0:amounts.append((float(value),line))
    return amounts


def written_contract_totals(lines):
    """合同总价的大小写可跨行排版，后接的净价、税额属于另一字段。"""
    totals = []
    for index, line in enumerate(lines):
        start = re.search(r'合同(?:含税)?总(?:价款|价|金额|额)\s*\(\s*大写\s*\)', line)
        if not start:
            continue
        clause = line[start.start():]
        for continuation in lines[index + 1:index + 5]:
            if re.search(r'[。;；]|小写', clause) or re.match(r'\s*\d+(?:[.。]\d+|[、.。])', continuation):
                break
            clause += continuation.strip()
        gross = re.split(r'(?:合同净价|净价|未税|不含税|增值税(?:税额)?\s*[为:：])', clause, maxsplit=1)[0]
        totals.extend(labeled_totals([gross]))
    return totals


def header_label(value):
    """表头单元格归一：去空白；仅剥掉「（元）」这类币种尾注，保留「（万元）」避免错放大倍数。"""
    value=re.sub(r'\s','',value)
    return re.sub(r'[（(](?:元|人民币|￥|¥)[）)]$','',value)


def is_name_header(label):
    # 扫描件经 Word 重排后表头可能只剩「名」或「名称」，按精确名或「××名称」后缀识别。
    return label in {'产品名称','物料名称','商品名称','品名','服务名称','服务项目','服务内容','项目名称','货物名称','产品内容','名称','名'} \
        or label.endswith('名称')


def extract_items(lines):
    mapping={
        'specification':{'规格型号','规格','型号','规格/型号'},
        'manufacturer':{'生产厂家','厂家','制造商','品牌','生产厂商'},
        'quantity':{'数量','采购数量','购数量'},'unit':{'单位'},
        'unit_price':{'含税单价','单价','不含税单价'},
        'amount':{'金额','小计','合计','含税金额','含税总价','总价','合价','价税合计'},
    }
    items=[]
    for index,line in enumerate(lines):
        columns=[header_label(c) for c in line.split('\t')]
        positions={key:next((i for i,c in enumerate(columns) if c in values),None) for key,values in mapping.items()}
        positions['name']=next((i for i,c in enumerate(columns) if is_name_header(c)),None)
        if positions['name'] is None or sum(p is not None for p in positions.values())<2:continue
        # 数据行只需覆盖到最远的已识别列：Word 重排可能丢表头空列或备注列，导致数据行比表头短。
        width=max(p for p in positions.values() if p is not None)+1
        for row in lines[index+1:]:
            if not row.strip():continue
            if re.match(r'备注|本合同|以下为|[一二三四五六七八九十]+[、.：]',row.strip()):break
            cells=row.split('\t')
            if len(cells)<2:break
            if len(cells)<width:continue
            name_pos=positions['name']
            if name_pos>=len(cells):continue
            name=cells[name_pos].strip()
            if is_name_header(header_label(name)):break
            if not name or re.fullmatch(r'[0-9., ]+',name) or re.search(r'^(?:合计|总计|备注|金额合计)',name):continue
            if len(name)>150:break
            item={'name':name,'source':line+' / '+row}
            for key,pos in positions.items():
                if key=='name' or pos is None or pos>=len(cells):continue
                value=cells[pos].strip()
                if key in {'quantity','unit_price','amount'}:
                    parsed=number(value)
                    if parsed is not None:item[key]=float(parsed)
                elif value:item[key]=value
            items.append(item)
            if len(items)>=200:return items
    return items
