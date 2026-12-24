# -*- coding: utf-8 -*-
"""申报表 PDF 解析与勾稽体检引擎（v1.4.6 对齐「小河狸发票助手 2.7.1」）。

设计原则（总纲）：
1. 解构，不写死——勾稽公式从表内"栏次"列解析（"20=15-16"印在表上），
   税率/减征比例从表内列读取（附列资料二"税（费）率（%）"列）。
   引擎零硬编码行次、公式、税率。
2. 页面级表单识别——每页取前几行文本匹配表单代码，严禁依赖页序/页数
   （同一表单在不同企业导出的 PDF 里页序完全不同）。

纯函数模块：不碰数据库、不碰网络，DB 层在 backend/tax_filing.py。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 勾稽容差（元）：表内印的公式与逐行数值允许的舍入误差
CHECK_TOLERANCE = 0.02

# 未识别页统一码
UNKNOWN_FORM = "unknown"

# ---------------------------------------------------------------------------
# 表单识别（页面级，按前几行文本；顺序敏感：附表标题是主表标题的超集，先判附表）
# ---------------------------------------------------------------------------

_FORM_MATCHERS: list[tuple[str, list[str]]] = [
    # (form_code, 依次尝试的正则；命中任一即可。对前 3 行文本逐行匹配)
    # 财务报表报送（财务报表报送与信息采集）：第 1 行报表名，第 2 行「会企01表 / 会小企01表」。
    # 小企业在前（会小企01 不含 会企01，但仍按短前缀优先更稳）。
    ("fs_bs_small", [r"资产负债表.*会小企01", r"会小企01.*资产负债表"]),
    ("fs_is_small", [r"利润表.*会小企02", r"会小企02.*利润表"]),
    ("fs_cf_small", [r"现金流量表.*会小企03", r"会小企03.*现金流量表"]),
    ("fs_bs_general", [r"资产负债表.*会企01", r"会企01.*资产负债表"]),
    ("fs_is_general", [r"利润表.*会企02", r"会企02.*利润表"]),
    ("fs_cf_general", [r"现金流量表.*会企03", r"会企03.*现金流量表"]),
    ("fs_eq_general", [r"所有者权益.*会企04", r"会企04.*所有者权益"]),
    # 增值税"试行"版（2026 年起湖北等地先行）：主表栏次是 0A00/0B01/0C02 编码，
    # 标题不含"（一般纳税人适用）"，必须排在老版主表之前，否则整页落进 unknown。
    ("vat_trial_info", [r"增值税及附加税费申报表业务信息表"]),
    ("vat_trial_main", [r"增值税及附加税费申报表主表", r"增值税及附加税费申报表\(主表\)"]),
    ("vat_trial_cover", [r"增值税及附加税费申报表[（(]试行[）)]", r"增值税及附加税费申报表.*试行"]),
    # 非增值税类申报表：标题唯一，直接按标题认，别再落进 unknown（原文留存）
    ("disability_fund_main", [r"残疾人就业保障金(?:缴费)?申报表"]),
    ("property_behaviour_tax_main", [r"财产和行为税纳税申报表"]),
    # 增值税预缴（建筑服务/销售不动产/出租不动产异地预缴）与城镇土地使用税独立申报表。
    # 预缴附列资料的标题包含「预缴表」，必须排在主表之前，否则会被主表抢走。
    ("vat_prepay_surtax", [r"增值税(?:及附加税费)?预缴(?:税)?款?表附列资料"]),
    ("vat_prepay_main", [r"增值税及附加税费预缴表", r"增值税预缴税款表"]),
    ("land_use_tax_main", [r"城镇土地使用税纳税申报表"]),
    ("cit_annual_main", [r"A100000"]),
    ("cit_prepay_main", [r"A200000"]),
    # 企业所得税其他附表（A105000/A105080/A106000/A201020…）：必须排在上面两个主表之后，
    # 否则这些页会被"续页"逻辑误吞进 A100000/A200000，行次重复污染数据。
    ("cit_schedule", [r"[Aa][012]\d{5}"]),
    # 小规模附二必带"附加税费情况表"字样——与一般纳税人"附列资料（二）（本期进项税额明细）"区分
    ("vat_small_appendix2", [r"附列资料（二）.*附加税费情况表", r"附列资料\(二\).*附加税费情况表", r"附列资料（二）.*小规模"]),
    ("vat_general_appendix5", [r"附列资料（五）", r"附列资料\(五\)"]),
    ("vat_general_appendix1", [r"附列资料（一）", r"附列资料\(一\)"]),
    ("vat_general_appendix2", [r"附列资料（二）", r"附列资料\(二\)"]),
    ("vat_general_appendix3", [r"附列资料（三）", r"附列资料\(三\)"]),
    ("vat_general_appendix4", [r"附列资料（四）", r"附列资料\(四\)"]),
    ("vat_reduction_detail", [r"减免税申报明细表"]),
    ("vat_small_main", [r"（小规模纳税人适用）", r"\(小规模纳税人适用\)"]),
    ("vat_general_main", [r"（一般纳税人适用）", r"\(一般纳税人适用\)"]),
]

_FORM_TITLES = {
    "vat_trial_main": "增值税及附加税费申报表（试行）主表",
    "vat_trial_info": "增值税及附加税费申报表（试行）业务信息表",
    "vat_trial_cover": "增值税及附加税费申报表（试行）封面",
    "vat_small_main": "增值税及附加税费申报表（小规模纳税人适用）",
    "vat_small_appendix2": "增值税及附加税费申报表（小规模纳税人适用）附列资料（二）（附加税费情况表）",
    "vat_general_main": "增值税及附加税费申报表（一般纳税人适用）",
    "cit_annual_main": "企业所得税年度纳税申报主表（A100000）",
    "cit_prepay_main": "企业所得税月（季）度预缴纳税申报表（A200000）",
    "cit_schedule": "企业所得税申报附表（原文留存）",
    "vat_reduction_detail": "增值税减免税申报明细表",
    "vat_general_appendix1": "增值税及附加税费申报表附列资料（一）（本期销售情况明细）",
    "vat_general_appendix2": "增值税及附加税费申报表附列资料（二）（本期进项税额明细）",
    "vat_general_appendix3": "增值税及附加税费申报表附列资料（三）（服务、不动产和无形资产扣除项目明细）",
    "vat_general_appendix4": "增值税及附加税费申报表附列资料（四）（税额抵减情况表）",
    "vat_general_appendix5": "增值税及附加税费申报表附列资料（五）（附加税费情况表）",
    "disability_fund_main": "残疾人就业保障金缴费申报表",
    "property_behaviour_tax_main": "财产和行为税纳税申报表",
    "vat_prepay_main": "增值税及附加税费预缴表",
    "vat_prepay_surtax": "增值税及附加税费预缴表附列资料（附加税费情况表）",
    "land_use_tax_main": "城镇土地使用税纳税申报表",
    # 财务报表报送（季度 / 年度，按所属期区分）
    "fs_bs_general": "资产负债表（企业会计准则·一般企业）",
    "fs_is_general": "利润表（企业会计准则·一般企业）",
    "fs_cf_general": "现金流量表（企业会计准则·一般企业）",
    "fs_eq_general": "所有者权益变动表（企业会计准则·一般企业）",
    "fs_bs_small": "资产负债表（小企业会计准则）",
    "fs_is_small": "利润表（小企业会计准则）",
    "fs_cf_small": "现金流量表（小企业会计准则）",
    UNKNOWN_FORM: "未识别页面（原文留存）",
}


def identify_form_page(page_lines: list[str]) -> str:
    """按页面文本前几行识别 form_code；未识别返回 'unknown'。"""
    head = [re.sub(r"\s+", "", ln) for ln in page_lines[:3] if ln.strip()]
    joined_head3 = "".join(head[:3])
    for entry in _FORM_MATCHERS:
        code, patterns = entry[0], entry[1]
        for pat in patterns:
            for ln in head:
                if re.search(pat, ln):
                    return code
            # 附表标题可能被换行拆开，用前3行拼接兜底（不含主表判定，避免误吞）
            if code not in {"vat_small_main", "vat_general_main"} and re.search(pat, joined_head3):
                return code
    return UNKNOWN_FORM


# ---------------------------------------------------------------------------
# 数值清洗与表达式求值
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _clean_cell(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def parse_number(value: Any) -> float | None:
    """表内数值解析：'1,234.56'→1234.56；'——'/'—'/'/'/'□…'→None。"""
    text = _clean_cell(value).replace("－", "-").replace("−", "-")
    if not text or text in {"——", "—", "-", "/", "..." }:
        return None
    if not _NUM_RE.fullmatch(text.replace(",", "")):
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _eval_formula(expr: str, get_value: Callable[[str], float | None]) -> tuple[float | None, str | None]:
    """安全求值 '12+13-14-15+16' 这类表达式；变量经 get_value 取值。

    返回 (结果, 错误说明)。任何变量缺失/表达式非法 → (None, 原因)。
    """
    expr = expr.replace("＝", "=").replace("（", "(").replace("）", ")").replace("×", "*").replace("x", "*").replace("X", "*")
    expr = expr.strip().strip("()")
    if not re.fullmatch(r"[\d.+\-*() ]+", expr):
        return None, f"表达式含不支持字符：{expr}"
    # 变量替换为数值后再整体校验字符集，杜绝任意代码注入
    def repl(m: re.Match) -> str:
        v = get_value(m.group())
        return repr(v) if v is not None else "None"
    py_expr = re.sub(r"\d+(?:\.\d+)?", repl, expr)
    if "None" in py_expr:
        return None, "表达式引用的数值缺失（表内为'——'或空）"
    if not re.fullmatch(r"[\d.+\-*() ]+", py_expr):
        return None, f"替换后表达式非法：{py_expr}"
    try:
        return float(eval(py_expr, {"__builtins__": {}}, {})), None  # noqa: S307 - 字符集已白名单校验
    except Exception as exc:  # 除零等
        return None, f"求值失败：{exc}"


# ---------------------------------------------------------------------------
# 页面解析
# ---------------------------------------------------------------------------

# 值列语义映射：(父表头, 子表头) → col_key。全表统一，不按表单写死列号。
_VALUE_COL_KEYS = {
    ("一般项目", "本月数"): "general_current",
    ("一般项目", "本年累计"): "general_ytd",
    ("即征即退项目", "本月数"): "refund_current",
    ("即征即退项目", "本年累计"): "refund_ytd",
    ("本期数", "货物及劳务"): "goods_current",
    ("本期数", "服务、不动产和无形资产"): "service_current",
    ("本年累计", "货物及劳务"): "goods_ytd",
    ("本年累计", "服务、不动产和无形资产"): "service_ytd",
    ("本期数", ""): "current",
    ("本年累计", ""): "ytd",
}

_ROW21_RE = re.compile(r"^(\d+)(?:（[^）]*）|\([^)]*\))?$")          # '15' / '7(7≥8)'
# 试行版栏次：0A00 / 0A00a / 0B05 / 0C02 / 0D01
_TRIAL_ROW_RE = re.compile(r"^(0[A-D]\d{2}[a-z]?)")
_ROW_FORMULA_RE = re.compile(r"^(\d+)[＝=]([\d+\-*()．.]+)$")         # '20=15-16' / '34＝24-28-29'
_LABEL_FORMULA_RE = re.compile(r"[（(]([\d.]+(?:[+\-×x*][\d.]+)+)[）)]")  # A200000 '利润总额（15+16-17）'


def _norm_header(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _find_header_layout(rows: list[list[Any]], keys: set[str]) -> dict[str, int] | None:
    """在表头行里定位指定表头字的列号。"""
    for row in rows[:12]:
        for idx, cell in enumerate(row):
            if _norm_header(cell) in keys:
                return {"col": idx}
    return None


def _value_columns_from_headers(rows: list[list[Any]]) -> dict[int, str]:
    """从两级表头推导值列 col_key：上一行父表头（一般项目/本期数…）+ 下一行子表头（本月数/货物及劳务…）。

    父表头普遍是合并单元格（'本期数'横跨货物/服务两列），自"栏次"列向右做向后填充。
    """
    for i, row in enumerate(rows[:12]):
        bianci_idx = next((idx for idx, c in enumerate(row) if _norm_header(c) == "栏次"), None)
        if bianci_idx is None or i + 1 >= len(rows):
            continue
        parent = row
        sub = rows[i + 1]
        # 向后填充父表头（合并单元格）
        filled: dict[int, str] = {}
        current = ""
        for idx in range(bianci_idx + 1, len(parent)):
            p = _norm_header(parent[idx])
            if p:
                current = p
            filled[idx] = current
        mapping: dict[int, str] = {}
        for idx in range(bianci_idx + 1, len(parent)):
            p = filled[idx]
            s = _norm_header(sub[idx]) if idx < len(sub) else ""
            if not p and not s:
                continue
            s_key = next((k for k in ("服务、不动产和无形资产", "货物及劳务", "本月数", "本年累计") if s.startswith(k)), "")
            p_key = next((k for k in ("一般项目", "即征即退项目", "本期数", "本年累计") if p.startswith(k)), "")
            key = _VALUE_COL_KEYS.get((p_key, s_key))
            if key and idx not in mapping:
                mapping[idx] = key
        if mapping:
            return mapping
    return {}


def _bianci_column(rows: list[list[Any]]) -> int | None:
    for row in rows[:12]:
        for idx, cell in enumerate(row):
            if _norm_header(cell) == "栏次":
                return idx
    return None


def _extract_disability_fund(rows: list[list[Any]]) -> dict[str, Any]:
    """残疾人就业保障金缴费申报表：一行数据、9 个数值列，按表头位置取。

    版式：序号 | 上年在职职工工资总额 | 上年在职职工人数 | 应安排残疾人就业比例 |
    上年实际安排残疾人就业人数 | 上年在职职工年平均工资 | 本期应纳费额 |
    本期减免费额 | 本期已缴费额 | 本期应补（退）费额。
    表头下面还有一行印刷栏次（1、2、3=2/3…），要跳过。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = next((i for i, row in enumerate(rows[:8])
                       if any("上年在职职工工资总额" in _norm_header(cell) for cell in row)), None)
    if header_idx is None:
        return out
    for row in rows[header_idx + 1:]:
        cells = [_clean_cell(cell) for cell in row]
        if not cells or cells[0] != "1":
            continue
        # 栏次行（1、2、3=2/3…）全是 1~2 位整数；数据行带小数或千分位
        if not any(("," in value or "." in value) for value in cells[1:]):
            continue
        values: dict[str, tuple[float | None, str]] = {}
        for offset, key in enumerate((f"c{i}" for i in range(1, 10)), start=1):
            raw = cells[offset] if offset < len(cells) else ""
            number = parse_number(raw[:-1]) if raw.endswith("%") else parse_number(raw)
            values[key] = (number, raw)
        out["data_rows"].append({
            "row_key": "1",
            "label": "本期",
            "values": values,
            "bianci": "1",
        })
        break
    return out


def _extract_property_behaviour_tax(rows: list[list[Any]]) -> dict[str, Any]:
    """财产和行为税纳税申报表：一行一个税种/税目，末行「合计」。

    版式：序号 | 税种 | 税目 | 税款所属期起 | 税款所属期止 | 计税依据 |
    税率 | 应纳税额 | 减免税额 | 已缴税额 | 应补（退）税额。
    「税种·税目」当行标签，其余按列号取值。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = next((i for i, row in enumerate(rows[:8])
                       if any(_norm_header(cell) == "税种" for cell in row)), None)
    if header_idx is None:
        return out
    for row in rows[header_idx + 1:]:
        cells = [_clean_cell(cell) for cell in row]
        if not cells:
            continue
        first = cells[0]
        if not (first.isdigit() or first == "合计"):
            continue
        tax_type = cells[1] if len(cells) > 1 else ""
        item = cells[2] if len(cells) > 2 else ""
        # 合计行：有的版式第 1 列是「合计」，有的第 1 列是序号、第 2 列（税种）是「合计」。
        # 统一把 row_key 归一为「合计」，否则取应补（退）总额时会找不到合计行、
        # 把明细行和合计行一起相加（曾出现 318,261.47 算成 636,522.94）。
        is_total = first == "合计" or tax_type == "合计"
        if is_total and not tax_type:
            tax_type = "合计"
        if not tax_type:
            continue
        label = "合计" if is_total else (tax_type if not item or item == "-" else f"{tax_type}·{item}")
        values: dict[str, tuple[float | None, str]] = {}
        for index, key in enumerate((f"c{i}" for i in range(1, 11)), start=1):
            raw = cells[index] if index < len(cells) else ""
            number = parse_number(raw[:-1]) if raw.endswith("%") else parse_number(raw)
            values[key] = (number, raw)
        out["data_rows"].append({
            "row_key": "合计" if is_total else first,
            "label": label,
            "values": values,
            "bianci": first,
        })
    return out


# 增值税及附加税费预缴表（主表）
_PREPAY_MAIN_COLS = {"c1": "销售额", "c2": "扣除金额", "c3": "预征率", "c4": "预征税额"}
_PREPAY_SURTAX_COLS = {
    "c1": "计税（费）依据", "c2": "税（费）率(%)", "c3": "本期应纳税（费）额",
    "c4": "减免性质代码", "c5": "减免税（费）额", "c6": "减征比例(%)",
    "c7": "减征额", "c8": "本期实际预缴税（费）额",
}
_PREPAY_SURTAX_SHOW = ("c1", "c2", "c3", "c5", "c6", "c7", "c8")
_PREPAY_SURTAX_NAMES = {
    "城市维护建设税": "城市维护建设税", "教育费附加": "教育费附加",
    "地方教育附加": "地方教育附加", "地方教育费附加": "地方教育附加", "合计": "合计",
}
# 城镇土地使用税（独立申报表）
_LAND_USE_COLS = {
    "c1": "本期应纳税额", "c2": "本期减免税额", "c3": "本期增值税小规模纳税人减征额",
    "c4": "本期已缴税额", "c5": "本期应补（退）税额",
}


def _extract_vat_prepay_main(rows: list[list[Any]]) -> dict[str, Any]:
    """增值税及附加税费预缴表：预征项目（建筑服务/销售不动产/出租不动产/…）× 4 列，末行「合计」。

    版式：预征项目和栏次 | 栏次 | 销售额(1) | 扣除金额(2) | 预征率(3) | 预征税额(4)。
    按表头文字定位列，兼容 PDF 导出合并单元格造成的空列。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = None
    for i, row in enumerate(rows[:16]):
        cells = [_norm_header(c) for c in row]
        if any("销售额" in c for c in cells) and any("预征税额" in c for c in cells):
            header_idx = i
            break
    if header_idx is None:
        return out
    col_map: dict[str, int] = {}
    for idx, cell in enumerate(rows[header_idx]):
        h = _norm_header(cell)
        if not h:
            continue
        if "销售额" in h and "c1" not in col_map:
            col_map["c1"] = idx
        elif "扣除金额" in h and "c2" not in col_map:
            col_map["c2"] = idx
        elif "预征率" in h and "c3" not in col_map:
            col_map["c3"] = idx
        elif "预征税额" in h and "c4" not in col_map:
            col_map["c4"] = idx
    if len(col_map) < 4:
        return out
    for row in rows[header_idx + 1:]:
        cells = [_clean_cell(c) for c in row]
        if not cells or not any(cells):
            continue
        name = cells[0]
        if name == "附加税费" or name.startswith("声明") or name.startswith("经办人") or name.startswith("受理"):
            break
        digit_cells = [c for c in cells if re.fullmatch(r"\d{1,2}", c)]
        numeric_vals = [
            parse_number(cells[idx]) if idx < len(cells) and cells[idx] not in ("", "——", "—") else None
            for key, idx in col_map.items() if key != "c3"
        ]
        # 表头下第二行是纯栏次号（1 2 3 4 …）：整行除空单元格外全是 1~2 位小整数，不是数据行
        if not name and len(digit_cells) >= 2 and all((not c) or re.fullmatch(r"\d{1,2}", c) for c in cells):
            continue
        bianci = digit_cells[0] if digit_cells else ""
        if not name and not bianci:
            continue
        if not name and all(v is None for v in numeric_vals):
            continue
        is_total = name == "合计"
        values: dict[str, tuple[float | None, str]] = {}
        for key in sorted(col_map, key=lambda k: int(k[1:])):
            idx = col_map[key]
            raw = cells[idx] if idx < len(cells) else ""
            number = parse_number(raw[:-1]) if raw.endswith("%") else parse_number(raw)
            values[key] = (number, raw)
        out["data_rows"].append({
            "row_key": "合计" if is_total else (name or f"行{bianci}"),
            "label": "合计" if is_total else (name or f"栏次{bianci}"),
            "values": values,
            "bianci": bianci,
        })
    return out


def _extract_vat_prepay_surtax(rows: list[list[Any]]) -> dict[str, Any]:
    """增值税及附加税费预缴表附列资料（附加税费情况表）。

    版式：税（费）种 | 计税（费）依据(1) | 税（费）率（%）(2) | 本期应纳税（费）额(3=1×2) |
    本期减免税（费）额（性质代码4 / 减免税额5）| 小规模六税两费减征（比例6 / 减征额7）|
    本期实际预缴税（费）额(8=3-5-7)。行：城建税 / 教育费附加 / 地方教育附加 / 合计。
    表头是多行合并的，从公式行往上扫并按列去重（先到先得）。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    formula_idx = None
    for i, row in enumerate(rows[:12]):
        cells = [_norm_header(c) for c in row]
        if any(re.search(r"3\s*[=＝]\s*1", c) for c in cells if c):
            formula_idx = i
            break
    if formula_idx is None:
        return out
    col_map: dict[str, int] = {}
    for row in reversed(rows[:formula_idx]):
        for idx, cell in enumerate(row):
            h = _norm_header(cell)
            if not h:
                continue
            key = None
            if "计税" in h and "依据" in h:
                key = "c1"
            elif h.startswith("税（费）率") or h.startswith("税率") or h.startswith("费率"):
                key = "c2"
            elif "本期应纳税" in h:
                key = "c3"
            elif "减免性质代码" in h:
                key = "c4"
            elif h in {"减免税（费）额", "减免税额", "减免税(费)额"}:
                key = "c5"
            elif "减征比例" in h:
                key = "c6"
            elif "减征额" in h:
                key = "c7"
            elif "本期实际预缴" in h:
                key = "c8"
            if key and key not in col_map:
                col_map[key] = idx
    # 核心列缺失就不取数，避免错位
    if not {"c1", "c2", "c3", "c8"} <= set(col_map):
        return out
    for row in rows[formula_idx + 1:]:
        cells = [_clean_cell(c) for c in row]
        if not cells or not cells[0]:
            continue
        name = cells[0]
        if name.startswith("声明") or name.startswith("经办人") or "纳税申报表" in name:
            break
        canonical = _PREPAY_SURTAX_NAMES.get(name)
        if not canonical:
            continue
        values: dict[str, tuple[float | None, str]] = {}
        for key in sorted(col_map, key=lambda k: int(k[1:])):
            idx = col_map[key]
            raw = cells[idx] if idx < len(cells) else ""
            number = parse_number(raw[:-1]) if raw.endswith("%") else parse_number(raw)
            values[key] = (number, raw)
        out["data_rows"].append({
            "row_key": canonical,
            "label": canonical,
            "values": values,
            "bianci": "",
        })
    return out


def _extract_land_use_tax(rows: list[list[Any]]) -> dict[str, Any]:
    """城镇土地使用税纳税申报表：一行一宗土地，末行「合计」。

    版式：土地编号 | 宗地的地号 | 土地等级 | 税额标准 | 土地总面积 | 所属期起/止 |
    本期应纳税额 | 本期减免税额 | 本期增值税小规模纳税人减征额 | 本期已缴税额 | 本期应补（退）税额。
    空白模板在土地编号列印「*」、数值空；填了数的行才入 metrics。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = None
    for i, row in enumerate(rows[:16]):
        cells = [_norm_header(c) for c in row]
        if any("土地编号" in c for c in cells) and any("本期应纳" in c for c in cells):
            header_idx = i
            break
    if header_idx is None:
        return out
    land_idx = None
    level_idx = None
    col_map: dict[str, int] = {}
    for idx, cell in enumerate(rows[header_idx]):
        h = _norm_header(cell)
        if not h:
            continue
        if "土地编号" in h and land_idx is None:
            land_idx = idx
        elif "土地等级" in h and level_idx is None:
            level_idx = idx
        elif "本期减免" in h and "c2" not in col_map:
            col_map["c2"] = idx
        elif "减征额" in h and "c3" not in col_map:
            col_map["c3"] = idx
        elif "本期应纳" in h and "c1" not in col_map:
            col_map["c1"] = idx
        elif "已缴" in h and "c4" not in col_map:
            col_map["c4"] = idx
        elif "应补" in h and "c5" not in col_map:
            col_map["c5"] = idx
    if len(col_map) < 5 or land_idx is None:
        return out
    seq = 0
    for row in rows[header_idx + 1:]:
        cells = [_clean_cell(c) for c in row]
        if not cells or not any(cells):
            continue
        joined = "".join(cells[:3])
        if "声明" in joined or "经办人" in joined or "受理" in joined:
            break
        land_no = cells[land_idx] if land_idx < len(cells) else ""
        level = cells[level_idx] if level_idx is not None and level_idx < len(cells) else ""
        values: dict[str, tuple[float | None, str]] = {}
        for key, idx in col_map.items():
            raw = cells[idx] if idx < len(cells) else ""
            values[key] = (parse_number(raw), raw)
        is_total = land_no == "合计" or "合计" in cells[: min(3, len(cells))]
        if not is_total:
            has_value = any(num is not None for num, _ in values.values())
            if land_no in ("", "*", "——", "—") and not has_value:
                continue
        seq += 1
        has_land_no = land_no not in ("", "*", "——", "—")
        label = "合计" if is_total else (land_no if has_land_no else f"土地{seq}")
        if not is_total and level and level not in ("*", "-", "——"):
            label = f"{label}·{level}"
        out["data_rows"].append({
            "row_key": "合计" if is_total else (land_no if has_land_no else f"行{seq}"),
            "label": label,
            "values": values,
            "bianci": "",
        })
    return out


# ---------------------------------------------------------------------------
# 财务报表报送（会企 01/02/03/04 表、会小企 01/02/03 表）
# 与申报表同一原则：按标签解析，不写死行号；表内左右双栏的资产负债表拆成统一行。
# ---------------------------------------------------------------------------

_FS_ROW_PREFIX_RE = re.compile(r"^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十]+[）)]|\d+[．.、])")
_FS_SIGN_SUFFIX_RE = re.compile(r"（(?:亏损|净亏损|亏损总额|损失|净损失)[^（）]*填列）$")
_FS_VALUE_HEADERS = {
    "期末余额": "end",
    "年末余额": "end",
    "年初余额": "begin",
    "期初余额": "begin",
    "上年年末余额": "begin",
    "上年年末数": "begin",
    "本期金额": "current",
    "本年金额": "current",
    "上期金额": "prev",
    "上年金额": "prev",
    "上年同期金额": "prev",
    "上年同期累计金额": "prev",
    "上年累计金额": "prev",
    "本月金额": "current",
    "本年累计金额": "ytd",
    "本年累计数": "ytd",
    "本年累计": "ytd",
}


def _fs_display_label(raw: Any) -> str:
    """展示用标签：去空白/换行，统一全角括号（只影响显示，原文 rows 仍按原样留存）。"""
    text = re.sub(r"[\s\u3000]+", "", str(raw or ""))
    return text.replace("(", "（").replace(")", "）")


def _fs_label_key(raw: Any) -> str:
    """指标匹配用标签键：去空白/序号/「减：加：其中：」前缀/「亏损…填列」说明。"""
    text = _fs_display_label(raw)
    text = _FS_ROW_PREFIX_RE.sub("", text)
    text = re.sub(r"^(?:减|加|其中)[：:]", "", text)
    text = _FS_SIGN_SUFFIX_RE.sub("", text)
    return text


def _fs_unique_key(seen: dict[str, int], key: str) -> str:
    n = seen.get(key, 0) + 1
    seen[key] = n
    return key if n == 1 else f"{key}#{n}"


def _extract_fs_balance_sheet(rows: list[list[Any]]) -> dict[str, Any]:
    """资产负债表（会企01 / 会小企01）：左右两栏并排，每栏「项目 + [行次] + 期末余额 + 年初(上年年末)余额」。"""
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = None
    for i, row in enumerate(rows[:10]):
        cells = [_norm_header(c) for c in row]
        if any(c == "资产" for c in cells) and any("负债和所有者权益" in c for c in cells):
            header_idx = i
            break
    if header_idx is None:
        return out
    header = [_norm_header(c) for c in rows[header_idx]]
    left_idx = header.index("资产")
    right_idx = next(i for i, c in enumerate(header) if "负债和所有者权益" in c)

    def value_cols(start: int, stop: int) -> tuple[dict[int, str], int | None]:
        cols: dict[int, str] = {}
        row_no_idx = None
        for j in range(start + 1, min(stop, start + 5, len(header))):
            cell = header[j]
            if cell == "行次":
                row_no_idx = j
            elif cell in _FS_VALUE_HEADERS:
                cols[j] = _FS_VALUE_HEADERS[cell]
        return cols, row_no_idx

    lcols, lrow_no = value_cols(left_idx, right_idx)
    rcols, rrow_no = value_cols(right_idx, len(header))
    if not lcols and not rcols:
        return out
    seen: dict[str, int] = {}
    for row in rows[header_idx + 1:]:
        for label_idx, cols, row_no_idx, side in ((left_idx, lcols, lrow_no, "资产"),
                                                   (right_idx, rcols, rrow_no, "负债和所有者权益")):
            if label_idx >= len(row):
                continue
            display = _fs_display_label(row[label_idx])
            if not display or display.endswith("："):
                continue  # 「流动资产：」「所有者权益（或股东权益）：」等分节行
            key = _fs_label_key(row[label_idx])
            if not key:
                continue
            values: dict[str, tuple[float | None, str]] = {}
            for idx, col_key in cols.items():
                raw = _clean_cell(row[idx]) if idx < len(row) else ""
                values[col_key] = (parse_number(raw), raw)
            if all(v[0] is None for v in values.values()):
                continue
            item: dict[str, Any] = {
                "row_key": _fs_unique_key(seen, key),
                "label": display,
                "side": side,
                "values": values,
            }
            if row_no_idx is not None and row_no_idx < len(row):
                row_no = _clean_cell(row[row_no_idx])
                if row_no:
                    item["row_no"] = row_no
            out["data_rows"].append(item)
    return out


def _extract_fs_flat(rows: list[list[Any]]) -> dict[str, Any]:
    """利润表 / 现金流量表（单栏）：表头「项目 [行次] 本期金额/本月金额 …」。"""
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    header_idx = None
    label_idx = 0
    col_map: dict[int, str] = {}
    row_no_idx: int | None = None
    for i, row in enumerate(rows[:12]):
        cells = [_norm_header(c) for c in row]
        if "项目" not in cells:
            continue
        cm = {j: _FS_VALUE_HEADERS[c] for j, c in enumerate(cells) if c in _FS_VALUE_HEADERS}
        if not cm:
            continue
        header_idx, label_idx, col_map = i, cells.index("项目"), cm
        row_no_idx = cells.index("行次") if "行次" in cells else None
        break
    if header_idx is None:
        return out
    seen: dict[str, int] = {}
    for row in rows[header_idx + 1:]:
        if label_idx >= len(row):
            continue
        display = _fs_display_label(row[label_idx])
        if not display:
            continue
        key = _fs_label_key(row[label_idx])
        if not key:
            continue
        values: dict[str, tuple[float | None, str]] = {}
        for idx, col_key in col_map.items():
            raw = _clean_cell(row[idx]) if idx < len(row) else ""
            values[col_key] = (parse_number(raw), raw)
        if all(v[0] is None for v in values.values()):
            continue  # 「七、每股收益：」「一、经营活动产生的现金流量：」等无金额分节行
        item: dict[str, Any] = {
            "row_key": _fs_unique_key(seen, key),
            "label": display,
            "values": values,
        }
        if row_no_idx is not None and row_no_idx < len(row):
            row_no = _clean_cell(row[row_no_idx])
            if row_no:
                item["row_no"] = row_no
        out["data_rows"].append(item)
    return out


def extract_page_data(rows: list[list[Any]], form_code: str) -> dict[str, Any]:
    """从表格行提取数据行：{data_rows: [{row_key,label,values:{col_key:(num,raw)}}], col_formulas}。"""
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    if not rows:
        return out

    if form_code == "vat_trial_main":
        return _extract_vat_trial_main(rows)
    if form_code == "vat_small_appendix2":
        return _extract_appendix2(rows)
    if form_code == "vat_general_appendix5":
        return _extract_general_appendix5(rows)
    if form_code == "cit_annual_main":
        return _extract_cit_annual(rows)
    if form_code == "cit_prepay_main":
        return _extract_cit_prepay(rows)
    if form_code == "disability_fund_main":
        return _extract_disability_fund(rows)
    if form_code == "property_behaviour_tax_main":
        return _extract_property_behaviour_tax(rows)
    if form_code == "vat_prepay_main":
        return _extract_vat_prepay_main(rows)
    if form_code == "vat_prepay_surtax":
        return _extract_vat_prepay_surtax(rows)
    if form_code == "land_use_tax_main":
        return _extract_land_use_tax(rows)
    if form_code in {"fs_bs_general", "fs_bs_small"}:
        return _extract_fs_balance_sheet(rows)
    if form_code in {"fs_is_general", "fs_is_small", "fs_cf_general", "fs_cf_small"}:
        return _extract_fs_flat(rows)

    bianci_idx = _bianci_column(rows)
    col_map = _value_columns_from_headers(rows)
    if bianci_idx is None or not col_map:
        return out
    start = next(i for i, row in enumerate(rows) if _norm_header(row[bianci_idx] if bianci_idx < len(row) else "") == "栏次") + 2
    for row in rows[start:]:
        bianci = _clean_cell(row[bianci_idx]) if bianci_idx < len(row) else ""
        if not bianci:
            continue
        m_plain = _ROW21_RE.match(bianci)
        m_formula = _ROW_FORMULA_RE.match(bianci)
        if not m_plain and not m_formula:
            continue  # 声明/签章等表尾行自然跳过
        row_key = m_plain.group(1) if m_plain else m_formula.group(1)
        label = re.sub(r"\s+", "", str(row[1] if len(row) > 1 else "") or "")
        values: dict[str, tuple[float | None, str]] = {}
        for idx, key in col_map.items():
            raw = row[idx] if idx < len(row) else ""
            values[key] = (parse_number(raw), _clean_cell(raw))
        out["data_rows"].append({"row_key": row_key, "label": label, "values": values, "bianci": bianci})
    return out


_APPENDIX_ROW_NAMES = {"城市维护建设税", "教育费附加", "地方教育附加", "地方教育费附加", "合计"}


def _appendix_column_map(formula_row: list[Any]) -> dict[int, int]:
    """列索引 → 表内印刷栏次。

    附列资料（五）在不同导出批次里会多一列"序号"，按位置从 1 取会整体错位（c1 取到序号、
    c13 取到"本期已缴"）。表内公式行本身印着 1、2、3=1×2…，按它归一化即可兼容两种版式。
    """
    mapping: dict[int, int] = {}
    for idx, cell in enumerate(formula_row):
        text = _norm_header(cell)
        m = re.match(r"^(\d{1,2})(?:[＝=]|$)", text)
        if not m:
            continue
        number = int(m.group(1))
        if 1 <= number <= 20:
            mapping[idx] = number
    return mapping


def _appendix_data_rows(rows: list[list[Any]], formula_row: int, mapping: dict[int, int],
                        formulas: dict[int, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows[formula_row + 1:]:
        tax_type = _norm_header(row[0]) if row else ""
        if not tax_type:
            continue
        if tax_type not in _APPENDIX_ROW_NAMES:
            continue  # 表尾“是否适用…抵免政策”“可用于扣除的…”等说明行不是税费种行
        values: dict[str, tuple[float | None, str]] = {}
        for idx, col in mapping.items():
            raw = _clean_cell(row[idx]) if idx < len(row) else ""
            values[f"c{col}"] = (parse_number(raw), raw)
        out.append({
            "row_key": tax_type,
            "label": tax_type,
            "values": values,
            "col_formula": {str(col): expr.split("=", 1)[1] for col, expr in formulas.items()},
            "col_raw": [_clean_cell(c) for c in row],
        })
    return out


def _extract_appendix2(rows: list[list[Any]]) -> dict[str, Any]:
    """小规模附列资料（二）：列公式印在子表头（'3=1×2'、'7=（3-5）×6'、'9=3-5-7-8'），税率在表内。"""
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    formula_row = None
    for i, row in enumerate(rows[:8]):
        cells = [_norm_header(c) for c in row]
        if any(re.fullmatch(r"\d+[＝=][\d（）()\-*×.]+", c) for c in cells):
            formula_row = i
            break
    if formula_row is None:
        return out
    mapping = _appendix_column_map(rows[formula_row])
    formulas = {col: f"{col}={m.group(2)}" for idx, col in mapping.items()
                for m in [re.match(r"^(\d+)[＝=]((?:[\d\-+*（）()．.])*)$", _norm_header(rows[formula_row][idx]))] if m}
    out["col_formulas"] = [
        {"col": col, "expr": expr.split("=", 1)[1], "target": str(col)}
        for col, expr in sorted(formulas.items())
    ]
    out["data_rows"] = _appendix_data_rows(rows, formula_row, mapping, formulas)
    return out


def _extract_general_appendix5(rows: list[list[Any]]) -> dict[str, Any]:
    """一般纳税人附列资料（五）（附加税费情况表）。

    列公式印在表内（'5=(1+2-3)×4'、'9=(5-7)×8'、'13=5-7-9-11-12'），税率也在表内；
    有的导出版本多一列“序号”，按公式行印刷栏次归一化（见 _appendix_column_map）。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    formula_row = None
    for i, row in enumerate(rows[:12]):
        cells = [_norm_header(c) for c in row]
        if sum(1 for c in cells if re.fullmatch(r"\d+[＝=][\d（）()\-*×.]+", c)) >= 2:
            formula_row = i
            break
    if formula_row is None:
        return out
    mapping = _appendix_column_map(rows[formula_row])
    formulas = {col: f"{col}={m.group(2)}" for idx, col in mapping.items()
                for m in [re.match(r"^(\d+)[＝=]((?:[\d\-+*（）()．.])*)$", _norm_header(rows[formula_row][idx]))] if m}
    out["col_formulas"] = [
        {"col": col, "expr": expr.split("=", 1)[1], "target": str(col)}
        for col, expr in sorted(formulas.items())
    ]
    out["data_rows"] = _appendix_data_rows(rows, formula_row, mapping, formulas)
    return out


def _extract_cit_annual(rows: list[list[Any]]) -> dict[str, Any]:
    """A100000：行次/类别/项目/金额 四列。"""
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    for row in rows:
        if len(row) < 4:
            continue
        row_key = _clean_cell(row[0])
        if not re.fullmatch(r"\d{1,3}", row_key):
            continue
        label = re.sub(r"\s+", "", str(row[2] or ""))
        raw = _clean_cell(row[3])
        out["data_rows"].append({
            "row_key": row_key,
            "label": label,
            "values": {"amount": (parse_number(raw), raw)},
        })
    return out


def _last_numeric_index(row: list[Any]) -> int | None:
    """行内最右一个可解析为数值的列号（续页无表头时定位金额列）。"""
    for idx in range(len(row) - 1, 0, -1):
        if parse_number(row[idx]) is not None:
            return idx
    return None


def _extract_vat_trial_main(rows: list[list[Any]]) -> dict[str, Any]:
    """增值税「试行」版主表：栏次是 0A00 / 0B01 / 0C02 编码，两列本期数。

    与老版差别：没有"本月数/本年累计"两级表头，也没有纯数字行次；
    指标必须靠 0B20（应纳税额合计）、0C02（本期应补退）这些编码取，不能沿用老版行号。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    if not rows:
        return out
    header_idx = bianci_idx = None
    for i, row in enumerate(rows[:6]):
        cells = [_norm_header(c) for c in row]
        if "栏次" in cells:
            header_idx, bianci_idx = i, cells.index("栏次")
            break
    if bianci_idx is None:
        return out
    value_cols = {bianci_idx + 1: "general_current", bianci_idx + 2: "refund_current"}
    for row in rows[header_idx + 1:]:
        if not row or bianci_idx >= len(row):
            continue
        raw_bianci = _clean_cell(row[bianci_idx])
        match = _TRIAL_ROW_RE.match(raw_bianci)
        if not match:
            continue
        row_key = match.group(1)
        # 栏次里可能带公式：0B05=0B02+0B03-0B04 / 0C02=0B20-0C01
        formula_match = re.search(r"=([\dA-Za-z+\-*() ]+)$", raw_bianci[len(row_key):])
        label = ""
        for idx in (1, 0):
            if idx < len(row):
                text = _clean_cell(row[idx])
                if text and not _TRIAL_ROW_RE.match(text):
                    label = text
                    break
        values: dict[str, tuple[float, str]] = {}
        for idx, col_key in value_cols.items():
            if idx >= len(row):
                continue
            number = parse_number(row[idx])
            if number is not None:
                values[col_key] = (number, _clean_cell(row[idx]))
        item: dict[str, Any] = {"row_key": row_key, "label": label, "values": values}
        if formula_match:
            item["formula"] = formula_match.group(1).strip()
        out["data_rows"].append(item)
    return out


def _extract_cit_prepay(rows: list[list[Any]]) -> dict[str, Any]:
    """A200000：行次/项目/…/本年累计金额。列公式印在项目名括号里（如 '利润总额（15+16-17）'）。

    2021 版表头印'本年累计'，早期版本印'本年累计金额'，按前缀匹配兼容两者。
    续页（第 2 页）没有表头且只有 5 列，金额列退化为行内最右数值列——
    否则 31~40 行（含"本期应补（退）""实际应补（退）"）会整段丢失，
    上层按行号取数就会串到"加：营业外收入"。
    """
    out: dict[str, Any] = {"data_rows": [], "col_formulas": []}
    amount_idx = None
    for row in rows[:16]:
        for idx, cell in enumerate(row):
            if _norm_header(cell).startswith("本年累计"):
                amount_idx = idx
                break
        if amount_idx is not None:
            break
    for row in rows:
        row_key = _clean_cell(row[0])
        if not re.fullmatch(r"\d{1,3}(?:\.\d)?", row_key):
            continue
        idx = amount_idx
        if idx is None or idx >= len(row):
            idx = _last_numeric_index(row)
            if idx is None:
                continue
        label_raw = str(row[1] or "")
        # 续页的 33~38 行是「总机构 / 分支机构」两栏合并：有的行第 1 列印大类、
        # 有的行第 1 列是空的，项目名在第 2 列。只取第 1 列会让这几行显示成空白项目；
        # 但不能无条件取第 2 列——主表的第 2 列是金额。
        group = ""
        if len(row) > 2:
            first = _clean_cell(row[1])
            third = _clean_cell(row[2])
            if first in {"总机构", "分支机构"} and third:
                group = first
                label_raw = str(row[2] or "")
            elif not first and third and parse_number(third) is None:
                label_raw = str(row[2] or "")
        label = re.sub(r"\s+", "", label_raw)
        raw = _clean_cell(row[idx])
        item: dict[str, Any] = {
            "row_key": row_key,
            "label": label,
            "values": {"ytd": (parse_number(raw), raw)},
        }
        if group:
            item["group"] = group
        m = _LABEL_FORMULA_RE.search(label_raw)
        if m:
            item["label_formula"] = m.group(1).replace("×", "*").replace("x", "*")
        out["data_rows"].append(item)
    return out


# ---------------------------------------------------------------------------
# 抬头信息（税号/属期/填表日期/纳税人名称）
# ---------------------------------------------------------------------------

_TAX_NO_RE = re.compile(r"(?:纳税|缴费)人识别号(?:[（(]统一社会信用代码[）)])?[：:]\s*([0-9A-Z]{15,20})")
# 财务报表报送 PDF 不印"纳税人名称"，抬头是「编制单位：XXX公司」
_COMPILER_RE = re.compile(r"编制单位[：:]\s*([^\s\u3000]+)")
# 顺序敏感：'期间'必须在'期'之前，否则'间：'被吞进捕获组
_PERIOD_RE = re.compile(r"税款所属(?:期间|时间|期|款)[：:]?(.*)")
_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
# 简版/年报导出件常用 ISO 格式：'税款所属期间：2024-01-01 至 2024-12-31'
_ISO_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
# 申报表印「填表日期：2026年7月7日」，财务报表报送印「报送日期：2026-10-19」
_FILLED_RE = re.compile(r"(?:填表日期|报送日期)[：:]\s*(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})")


def _parse_period(text: str) -> dict[str, str]:
    """'税款所属期：2026年4月1日至2026年6月30日' / '税款所属期间：2024-01-01 至 2024-12-31' → {start,end,period_key}。"""
    m = _PERIOD_RE.search(text)
    if not m:
        return {}
    seg = re.sub(r"\s+", "", m.group(1))
    # 同一行常带"填表日期：…"，截掉，防止把填表日期当成属期终点
    seg = seg.split("填表日期")[0]
    dates = _DATE_RE.findall(seg)
    if dates:
        def iso(d: tuple[str, str, str]) -> str:
            return f"{d[0]}-{int(d[1]):02d}-{int(d[2]):02d}"
        start_iso, end_iso = iso(dates[0]), iso(dates[-1])
    else:
        isos = _ISO_DATE_RE.findall(seg)
        if len(isos) < 2:
            return {}
        def iso(d: tuple[str, str, str]) -> str:
            return f"{d[0]}-{int(d[1]):02d}-{int(d[2]):02d}"
        start_iso, end_iso = iso(isos[0]), iso(isos[-1])
    y0, m0, d0 = (int(x) for x in start_iso.split("-"))
    y1, m1, d1 = (int(x) for x in end_iso.split("-"))
    months = (y1 - y0) * 12 + (m1 - m0)
    if d0 == 1 and d1 >= 28 and months == 0:
        key = f"{y0}-{m0:02d}"                     # 月报
    elif d0 == 1 and d1 >= 28 and months == 2 and m0 in (1, 4, 7, 10):
        key = f"{y0}Q{(m0 - 1) // 3 + 1}"          # 季报
    elif (m0, d0) == (1, 1) and (m1, d1) == (12, 31):
        key = f"{y0}"                              # 年报
    else:
        key = f"{y0}-{m0:02d}"
    return {"start": start_iso, "end": end_iso, "period_key": key}


def _period_from_filename(name: str) -> dict[str, str]:
    """文件名括号内日期段兜底：'…(2025-01-01-2025-12-31).pdf'（A100000 等简版导出 PDF 内无属期行）。"""
    m = re.search(r"[（(](\d{4})-(\d{2})-(\d{2})-(\d{4})-(\d{2})-(\d{2})[）)]", name)
    if not m:
        return {}
    start = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    end = f"{m.group(4)}-{m.group(5)}-{m.group(6)}"
    y0, m0 = int(m.group(1)), int(m.group(2))
    y1, m1, d1 = int(m.group(4)), int(m.group(5)), int(m.group(6))
    months = (y1 - y0) * 12 + (m1 - m0)
    if (m0, d1) == (1, 31) and months == 11:
        key = f"{y0}"
    elif months == 2 and m0 in (1, 4, 7, 10):
        key = f"{y0}Q{(m0 - 1) // 3 + 1}"
    else:
        key = f"{y0}-{m0:02d}"
    return {"start": start, "end": end, "period_key": key}


def _extract_taxpayer_name(text: str) -> str:
    """纳税人/缴费人名称提取，兼容多种印刷变体：
    '纳税人名称（公章）：XX公司 金额单位…' / '纳税人名称：（公 章）XX公司…' / '纳税人名称：XX公司 金额单位…'。
    残疾人就业保障金等非税表单印的是「缴费人名称」。
    """
    idx = -1
    for label in ("纳税人名称", "缴费人名称"):
        idx = text.find(label)
        if idx >= 0:
            break
    if idx < 0:
        return ""
    seg = text[idx + len("纳税人名称"): idx + len("纳税人名称") + 90]
    seg = re.sub(r"^[：:\s\u3000]*[（(]\s*公\s*章\s*[）)]", "", seg)
    seg = seg.lstrip("：: \u3000")
    seg = seg.split("金额单位")[0]
    name = re.split(r"[\s\u3000]", seg)[0] if seg else ""
    return name.strip()


def extract_header(full_text: str, filename: str = "") -> dict[str, str]:
    info: dict[str, str] = {}
    m = _TAX_NO_RE.search(full_text)
    if m:
        info["tax_no"] = m.group(1)
    taxpayer_name = _extract_taxpayer_name(full_text)
    if not taxpayer_name:
        # 财务报表报送 PDF 抬头是「编制单位：XXX公司」，与「纳税人名称」等价
        mc = _COMPILER_RE.search(full_text)
        if mc:
            taxpayer_name = mc.group(1)
    if taxpayer_name:
        info["taxpayer_name"] = taxpayer_name
    info.update(_parse_period(full_text))
    # PDF 内无属期行（如 A100000 简版导出）→ 文件名括号日期段兜底
    if not info.get("period_key"):
        info.update(_period_from_filename(filename))
    m = _FILLED_RE.search(full_text)
    if m:
        info["filed_at"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return info


# ---------------------------------------------------------------------------
# 勾稽体检（零硬编码：规则全部来自表内印刷内容）
# ---------------------------------------------------------------------------

def _make_detail(rule: str, expected: Any, actual: Any, diff: Any, **extra: Any) -> str:
    payload = {"rule": rule, "期望值": expected, "实际值": actual, "差异": diff}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def run_checks(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对一次导入的全部页面跑勾稽体检，返回 findings 列表。

    finding: {rule_code, severity: pass|warn|alert, title, detail}
    规则来源（全部表内印刷）：
      A. 主表"栏次"列公式（vat_small_main / vat_general_main）
      B. 附列资料二列公式 + 表内税率/减征比例（vat_small_appendix2）
      C. 附加税费计税依据 = 主表应纳税额合计（小规模，跨页）
      D. A200000 项目名括号内公式（负利润等法定例外易误报，仅记录 info 不报警）
    """
    findings: list[dict[str, Any]] = []

    def add(rule_code: str, severity: str, title: str, detail: str, form: str = "") -> None:
        # form：结论归属的表单（跨表规则归属附表方），供按表单拆分体检结果
        findings.append({"rule_code": rule_code, "severity": severity, "title": title, "detail": detail, "form": form})

    def value_getter(data_rows: list[dict[str, Any]], keys: tuple[str, ...]) -> Callable[[str], float | None]:
        index = {dr["row_key"]: dr for dr in data_rows}
        def get(row_key: str) -> float | None:
            item = index.get(row_key)
            if not item:
                return None
            for k in keys:
                if k in item["values"]:
                    return item["values"][k][0]
            return None
        return get

    for page in pages:
        form_code = page.get("form_code") or UNKNOWN_FORM
        parsed = page.get("parsed") or {}
        data_rows: list[dict[str, Any]] = parsed.get("data_rows") or []
        if not data_rows:
            continue

        def _val(dr: dict[str, Any], key: str) -> float | None:
            return (dr.get("values", {}).get(key) or (None, ""))[0]

        # A. 主表栏次公式：'20=15-16' 仅对"本期数"列校验。
        # 本年累计列不适用公式口径（官方表格中该列大量为'——'，且行如"上期留抵"累计=0），
        # 否则会产生 vat_row19_general_ytd 这类假 alert。
        if form_code in {"vat_small_main", "vat_general_main"}:
            index = {dr["row_key"]: dr for dr in data_rows}
            col_keys = [k for k in sorted({k for dr in data_rows for k in dr["values"]}) if k.endswith("_current")]
            for dr in data_rows:
                m = _ROW_FORMULA_RE.match(_clean_cell(dr.get("bianci") or ""))
                if not m:
                    continue
                target, expr = m.group(1), m.group(2)
                for col_key in col_keys:
                    actual = index.get(target, {}).get("values", {}).get(col_key, (None, ""))[0]
                    if actual is None:
                        continue  # 该列本期为'——'，不校验
                    expected, err = _eval_formula(expr, value_getter(data_rows, (col_key,)))
                    if expected is None:
                        continue
                    diff = round(abs(expected - actual), 4)
                    ok = diff <= CHECK_TOLERANCE
                    if err:
                        add(f"vat_row{target}_{col_key}", "warn", f"行{target}（{col_key}）公式求值受阻", _make_detail(f"vat_row{target}={expr}", "求值失败", actual, err), form=form_code)
                    elif ok:
                        add(f"vat_row{target}_{col_key}", "pass", f"行{target}（{col_key}）勾稽通过：{expr}", _make_detail(f"vat_row{target}={expr}", round(expected, 2), actual, diff), form=form_code)
                    else:
                        add(f"vat_row{target}_{col_key}", "alert", f"行{target}（{col_key}）勾稽不符：{expr}", _make_detail(f"vat_row{target}={expr}", round(expected, 2), actual, round(actual - expected, 2)), form=form_code)

        # B. 附列资料二：列公式 + 表内税率
        if form_code == "vat_small_appendix2":
            for dr in data_rows:
                col_formula: dict[int, str] = dr.get("col_formula") or {}
                for col_idx, expr in col_formula.items():
                    get = lambda var: dr["values"].get(f"c{var}", (None, ""))[0]  # noqa: E731
                    actual = dr["values"].get(f"c{col_idx}", (None, ""))[0]
                    if actual is None:
                        continue
                    expected, err = _eval_formula(expr, get)
                    if expected is None:
                        continue
                    diff = round(abs(expected - actual), 4)
                    rule = f"vat_appendix2_{dr['row_key']}_col{col_idx}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}列公式通过：{expr}", _make_detail(f"col{col_idx}={expr}", round(expected, 2), actual, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}列公式不符：{expr}", _make_detail(f"col{col_idx}={expr}", round(expected, 2), actual, round(actual - expected, 2)), form=form_code)

        # D. A200000 括号内公式：仅 info 记录（存在法定例外，如实际利润额为负时应纳税额取 0）
        if form_code == "cit_prepay_main":
            index = {dr["row_key"]: dr for dr in data_rows}
            for dr in data_rows:
                expr = dr.get("label_formula")
                if not expr:
                    continue
                actual = dr["values"]["ytd"][0]
                if actual is None:
                    continue
                expected, err = _eval_formula(expr, lambda var: index.get(var, {}).get("values", {}).get("ytd", (None, ""))[0])  # noqa: E731
                if expected is None:
                    continue
                # 法定容错（电子税务局已校验的口径）：税额不为负——
                # 实际利润额为负时不缴税，公式算出负数而表内为 0 属正常，不作差异。
                # 仅当"公式结果为负而表内非负"时钳到 0；利润总额等本身可为负的行不受影响。
                if expected < 0 and actual >= 0:
                    expected = 0.0
                diff = round(abs(expected - actual), 4)
                if diff <= CHECK_TOLERANCE:
                    add(f"cit_row{dr['row_key']}", "pass", f"行{dr['row_key']}（{dr['label']}）勾稽通过：{expr}", _make_detail(expr, round(expected, 2), actual, diff), form=form_code)
                else:
                    add(f"cit_row{dr['row_key']}", "info", f"行{dr['row_key']}（{dr['label']}）公式差异待确认：{expr}", _make_detail(expr, round(expected, 2), actual, round(actual - expected, 2), note="部分行次存在法定例外，请结合申报表原文确认"), form=form_code)

        # E. 财产和行为税纳税申报表（含土地增值税预征等税目）：
        #    明细行「应纳税额 = 计税依据 × 税率」「应补（退）= 应纳税额 - 减免税额 - 已缴税额」，
        #    「合计」行 = 各明细行之和。合计行不参与明细求和，避免重复计算。
        if form_code == "property_behaviour_tax_main":
            total_row = next(
                (dr for dr in data_rows
                 if dr.get("row_key") == "合计" or "合计" in _clean_cell(dr.get("label"))),
                None,
            )
            detail_rows = [dr for dr in data_rows if dr is not total_row]
            for dr in detail_rows:
                base, rate, tax = _val(dr, "c5"), _val(dr, "c6"), _val(dr, "c7")
                # 税率列统一是小数（0.015 / 0.0003）；若版式写成百分数（1.5）则跳过，避免误报
                if base is not None and rate is not None and tax is not None and 0 < rate < 1:
                    expected = round(base * rate, 2)
                    diff = round(abs(expected - tax), 2)
                    rule = f"property_tax_{dr['row_key']}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}：应纳税额 = 计税依据 × 税率", _make_detail("c7=c5×c6", expected, tax, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}：应纳税额与计税依据 × 税率不符", _make_detail("c7=c5×c6", expected, tax, round(tax - expected, 2)), form=form_code)
                reduction, paid, due = _val(dr, "c8"), _val(dr, "c9"), _val(dr, "c10")
                if None not in (tax, reduction, paid, due):
                    expected_due = round(tax - reduction - paid, 2)
                    diff = round(abs(expected_due - due), 2)
                    rule = f"property_due_{dr['row_key']}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}：应补（退）= 应纳税额 - 减免税额 - 已缴税额", _make_detail("c10=c7-c8-c9", expected_due, due, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}：应补（退）与应纳税额 - 减免 - 已缴不符", _make_detail("c10=c7-c8-c9", expected_due, due, round(due - expected_due, 2)), form=form_code)
            if total_row is not None and detail_rows:
                for col_key, col_label in (("c7", "应纳税额"), ("c8", "减免税额"), ("c9", "已缴税额"), ("c10", "应补（退）税额")):
                    total_val = _val(total_row, col_key)
                    parts = [_val(dr, col_key) for dr in detail_rows if _val(dr, col_key) is not None]
                    if total_val is None or not parts:
                        continue
                    expected_total = round(sum(parts), 2)
                    diff = round(abs(expected_total - total_val), 2)
                    rule = f"property_total_{col_key}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"合计行{col_label} = 各明细行之和", _make_detail(f"合计{col_label}", expected_total, total_val, diff), form=form_code)
                    else:
                        add(rule, "alert", f"合计行{col_label}与明细行之和不符", _make_detail(f"合计{col_label}", expected_total, total_val, round(total_val - expected_total, 2)), form=form_code)

        # F. 增值税及附加税费预缴表（主表）：预征税额 =（销售额 - 扣除金额）× 预征率；合计行 = 明细行之和
        if form_code == "vat_prepay_main":
            total_row = next((dr for dr in data_rows if dr.get("row_key") == "合计" or "合计" in _clean_cell(dr.get("label"))), None)
            detail_rows = [dr for dr in data_rows if dr is not total_row]
            for dr in detail_rows:
                sales, deduction, rate, tax = _val(dr, "c1"), _val(dr, "c2"), _val(dr, "c3"), _val(dr, "c4")
                if sales is None or rate is None or tax is None:
                    continue
                if 0.2 <= rate < 1:
                    # 预征率列写成 0.2~1 之间的数时口径不确定（0.5 可能是 0.5% 也可能是 50%），跳过避免误报
                    continue
                factor = rate / 100 if rate >= 1 else rate
                if not (0 < factor < 1):
                    continue
                expected = round((sales - (deduction or 0)) * factor, 2)
                diff = round(abs(expected - tax), 2)
                rule = f"vat_prepay_tax_{dr['row_key']}"
                if diff <= CHECK_TOLERANCE:
                    add(rule, "pass", f"{dr['label']}：预征税额 =（销售额 - 扣除金额）× 预征率", _make_detail("c4=(c1-c2)×c3", expected, tax, diff), form=form_code)
                else:
                    add(rule, "alert", f"{dr['label']}：预征税额与（销售额 - 扣除金额）× 预征率不符", _make_detail("c4=(c1-c2)×c3", expected, tax, round(tax - expected, 2)), form=form_code)
            if total_row is not None and detail_rows:
                for col_key, col_label in (("c1", "销售额"), ("c2", "扣除金额"), ("c4", "预征税额")):
                    total_val = _val(total_row, col_key)
                    parts = [_val(dr, col_key) for dr in detail_rows if _val(dr, col_key) is not None]
                    if total_val is None or not parts:
                        continue
                    expected_total = round(sum(parts), 2)
                    diff = round(abs(expected_total - total_val), 2)
                    rule = f"vat_prepay_total_{col_key}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"合计行{col_label} = 各预征项目之和", _make_detail(f"合计{col_label}", expected_total, total_val, diff), form=form_code)
                    else:
                        add(rule, "alert", f"合计行{col_label}与各预征项目之和不符", _make_detail(f"合计{col_label}", expected_total, total_val, round(total_val - expected_total, 2)), form=form_code)

        # G. 增值税及附加税费预缴表附列资料（附加税费情况表）：
        #    应纳 = 计税依据 × 税率；减征额 =（应纳 - 减免）× 减征比例；实际预缴 = 应纳 - 减免 - 减征；合计行 = 明细行之和
        if form_code == "vat_prepay_surtax":
            def _pct_fraction(value: float | None) -> float | None:
                if value is None:
                    return None
                return value / 100 if value >= 1 else value

            total_row = next((dr for dr in data_rows if dr.get("row_key") == "合计" or "合计" in _clean_cell(dr.get("label"))), None)
            detail_rows = [dr for dr in data_rows if dr is not total_row]
            for dr in detail_rows:
                basis, rate, tax = _val(dr, "c1"), _pct_fraction(_val(dr, "c2")), _val(dr, "c3")
                if basis is not None and rate is not None and tax is not None and 0 < rate <= 1:
                    expected = round(basis * rate, 2)
                    diff = round(abs(expected - tax), 2)
                    rule = f"vat_prepay_surtax_tax_{dr['row_key']}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}：本期应纳税（费）额 = 计税依据 × 税率", _make_detail("c3=c1×c2", expected, tax, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}：本期应纳税（费）额与计税依据 × 税率不符", _make_detail("c3=c1×c2", expected, tax, round(tax - expected, 2)), form=form_code)
                reduction, ratio, cut, actual = _val(dr, "c5"), _pct_fraction(_val(dr, "c6")), _val(dr, "c7"), _val(dr, "c8")
                if None not in (tax, reduction, ratio, cut):
                    expected_cut = round((tax - reduction) * ratio, 2)
                    diff = round(abs(expected_cut - cut), 2)
                    rule = f"vat_prepay_surtax_cut_{dr['row_key']}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}：减征额 =（应纳 - 减免）× 减征比例", _make_detail("c7=(c3-c5)×c6", expected_cut, cut, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}：减征额与（应纳 - 减免）× 减征比例不符", _make_detail("c7=(c3-c5)×c6", expected_cut, cut, round(cut - expected_cut, 2)), form=form_code)
                if None not in (tax, reduction, cut, actual):
                    expected_actual = round(tax - reduction - cut, 2)
                    diff = round(abs(expected_actual - actual), 2)
                    rule = f"vat_prepay_surtax_actual_{dr['row_key']}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"{dr['label']}：本期实际预缴 = 应纳 - 减免 - 减征", _make_detail("c8=c3-c5-c7", expected_actual, actual, diff), form=form_code)
                    else:
                        add(rule, "alert", f"{dr['label']}：本期实际预缴与应纳 - 减免 - 减征不符", _make_detail("c8=c3-c5-c7", expected_actual, actual, round(actual - expected_actual, 2)), form=form_code)
            if total_row is not None and detail_rows:
                for col_key, col_label in (("c3", "本期应纳税（费）额"), ("c5", "减免税（费）额"), ("c7", "减征额"), ("c8", "本期实际预缴税（费）额")):
                    total_val = _val(total_row, col_key)
                    parts = [_val(dr, col_key) for dr in detail_rows if _val(dr, col_key) is not None]
                    if total_val is None or not parts:
                        continue
                    expected_total = round(sum(parts), 2)
                    diff = round(abs(expected_total - total_val), 2)
                    rule = f"vat_prepay_surtax_total_{col_key}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"合计行{col_label} = 各税（费）种之和", _make_detail(f"合计{col_label}", expected_total, total_val, diff), form=form_code)
                    else:
                        add(rule, "alert", f"合计行{col_label}与各税（费）种之和不符", _make_detail(f"合计{col_label}", expected_total, total_val, round(total_val - expected_total, 2)), form=form_code)

        # H. 城镇土地使用税纳税申报表：应补（退）= 应纳 - 减免 - 小规模减征 - 已缴；合计行 = 各宗土地之和
        if form_code == "land_use_tax_main":
            total_row = next((dr for dr in data_rows if dr.get("row_key") == "合计" or "合计" in _clean_cell(dr.get("label"))), None)
            detail_rows = [dr for dr in data_rows if dr is not total_row]
            for dr in detail_rows:
                tax, reduction, small_cut, paid, due = (_val(dr, "c1"), _val(dr, "c2"), _val(dr, "c3"), _val(dr, "c4"), _val(dr, "c5"))
                if tax is None or due is None:
                    continue
                expected_due = round(tax - (reduction or 0) - (small_cut or 0) - (paid or 0), 2)
                diff = round(abs(expected_due - due), 2)
                rule = f"land_use_due_{dr['row_key']}"
                if diff <= CHECK_TOLERANCE:
                    add(rule, "pass", f"{dr['label']}：应补（退）= 应纳 - 减免 - 小规模减征 - 已缴", _make_detail("c5=c1-c2-c3-c4", expected_due, due, diff), form=form_code)
                else:
                    add(rule, "alert", f"{dr['label']}：应补（退）与应纳 - 减免 - 小规模减征 - 已缴不符", _make_detail("c5=c1-c2-c3-c4", expected_due, due, round(due - expected_due, 2)), form=form_code)
            if total_row is not None and detail_rows:
                for col_key, col_label in (("c1", "本期应纳税额"), ("c2", "本期减免税额"), ("c3", "本期增值税小规模纳税人减征额"), ("c4", "本期已缴税额"), ("c5", "本期应补（退）税额")):
                    total_val = _val(total_row, col_key)
                    parts = [_val(dr, col_key) for dr in detail_rows if _val(dr, col_key) is not None]
                    if total_val is None or not parts:
                        continue
                    expected_total = round(sum(parts), 2)
                    diff = round(abs(expected_total - total_val), 2)
                    rule = f"land_use_total_{col_key}"
                    if diff <= CHECK_TOLERANCE:
                        add(rule, "pass", f"合计行{col_label} = 各宗土地之和", _make_detail(f"合计{col_label}", expected_total, total_val, diff), form=form_code)
                    else:
                        add(rule, "alert", f"合计行{col_label}与各宗土地之和不符", _make_detail(f"合计{col_label}", expected_total, total_val, round(total_val - expected_total, 2)), form=form_code)

    # C. 跨页：附列资料二计税依据 = 主表"应纳税额合计"（按表头文字定位，不硬编码行次）
    small_main = next((p for p in pages if p.get("form_code") == "vat_small_main"), None)
    appendix2 = next((p for p in pages if p.get("form_code") == "vat_small_appendix2"), None)
    if small_main and appendix2:
        main_rows = (small_main.get("parsed") or {}).get("data_rows") or []
        total_row = next((dr for dr in main_rows if dr.get("label") == "应纳税额合计"), None)
        if total_row:
            main_total = (total_row["values"].get("goods_current", (None, ""))[0] or 0) + (total_row["values"].get("service_current", (None, ""))[0] or 0)
            for dr in (appendix2.get("parsed") or {}).get("data_rows") or []:
                if dr["row_key"] in {"合计", ""}:
                    continue
                basis = dr["values"].get("c1", (None, ""))[0]
                if basis is None:
                    continue
                diff = round(abs(basis - main_total), 2)
                rule = f"vat_appendix2_{dr['row_key']}_basis_eq_main"
                if diff <= CHECK_TOLERANCE:
                    add(rule, "pass", f"{dr['label']}计税依据与主表应纳税额合计一致", _make_detail("主表应纳税额合计（两列相加）", round(main_total, 2), basis, diff), form="vat_small_appendix2")
                else:
                    add(rule, "alert", f"{dr['label']}计税依据与主表应纳税额合计不一致", _make_detail("主表应纳税额合计（两列相加）", round(main_total, 2), basis, round(basis - main_total, 2)), form="vat_small_appendix2")

    # E. 财务报表（会企 / 会小企）：表内恒等式（只校验表内可印证的简单关系）
    def _fs_idx(page: dict[str, Any]) -> dict[str, dict[str, float | None]]:
        idx: dict[str, dict[str, float | None]] = {}
        for dr in (page.get("parsed") or {}).get("data_rows") or []:
            idx[dr["row_key"]] = {k: v[0] for k, v in (dr.get("values") or {}).items()}
        return idx

    def _fs_compare(rule: str, label: str, expected: float | None, actual: float | None, form: str) -> None:
        if expected is None or actual is None:
            return
        diff = round(abs(expected - actual), 2)
        if diff <= CHECK_TOLERANCE:
            add(rule, "pass", f"{label}：勾稽通过", _make_detail(label, round(expected, 2), round(actual, 2), diff), form=form)
        else:
            add(rule, "alert", f"{label}：勾稽不符", _make_detail(label, round(expected, 2), round(actual, 2), round(actual - expected, 2)), form=form)

    for page in pages:
        form_code = page.get("form_code") or UNKNOWN_FORM
        if form_code not in {"fs_bs_general", "fs_bs_small", "fs_is_general", "fs_is_small", "fs_cf_general", "fs_cf_small"}:
            continue
        idx = _fs_idx(page)
        if not idx:
            continue
        if form_code in {"fs_bs_general", "fs_bs_small"}:
            def pick(names: tuple[str, ...], col: str = "end") -> float | None:
                for name in names:
                    val = idx.get(name, {}).get(col)
                    if val is not None:
                        return val
                return None
            total_assets = pick(("资产总计", "资产合计"))
            total_le = pick(("负债和所有者权益（或股东权益）总计", "负债和所有者权益总计"))
            current_assets, non_current = pick(("流动资产合计",)), pick(("非流动资产合计",))
            liabilities = pick(("负债合计",))
            equity = pick(("所有者权益（或股东权益）合计", "所有者权益合计", "股东权益合计"))
            _fs_compare(f"fs_assets_eq_total_{form_code}", "资产总计 = 负债和所有者权益总计", total_le, total_assets, form_code)
            if current_assets is not None and non_current is not None:
                _fs_compare(f"fs_assets_split_{form_code}", "资产总计 = 流动资产合计 + 非流动资产合计", total_assets, current_assets + non_current, form_code)
            if liabilities is not None and equity is not None:
                _fs_compare(f"fs_liab_eq_total_{form_code}", "负债和所有者权益总计 = 负债合计 + 所有者权益合计", total_le, liabilities + equity, form_code)
            continue
        if form_code in {"fs_is_general", "fs_is_small"}:
            cols = sorted({k for m in idx.values() for k in m})
            for col in cols:
                op = idx.get("营业利润", {}).get(col)
                total = idx.get("利润总额", {}).get(col)
                if op is None or total is None:
                    continue
                nonop_in = idx.get("营业外收入", {}).get(col) or 0.0
                nonop_out = idx.get("营业外支出", {}).get(col) or 0.0
                _fs_compare(f"fs_profit_eq_{form_code}_{col}", "利润总额 = 营业利润 + 营业外收入 - 营业外支出", total, op + nonop_in - nonop_out, form_code)
            continue
        # 现金流量表：三类活动净额 = 现金净增加额；期初 + 净增加 = 期末
        cols = sorted({k for m in idx.values() for k in m})
        for col in cols:
            def cget(name: str) -> float | None:
                return idx.get(name, {}).get(col)
            op_cf, inv_cf, fin_cf = cget("经营活动产生的现金流量净额"), cget("投资活动产生的现金流量净额"), cget("筹资活动产生的现金流量净额")
            net = cget("现金净增加额")
            if None not in (op_cf, inv_cf, fin_cf, net):
                _fs_compare(f"fs_cash_net_{form_code}_{col}", "现金净增加额 = 经营 + 投资 + 筹资净额", net, op_cf + inv_cf + fin_cf, form_code)
            begin, end = cget("期初现金余额"), cget("期末现金余额")
            if None not in (begin, net, end):
                _fs_compare(f"fs_cash_roll_{form_code}_{col}", "期末现金余额 = 期初现金余额 + 现金净增加额", end, begin + net, form_code)

    return findings


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def parse_tax_filing_pdf(path: str | Path) -> dict[str, Any]:
    """解析申报表 PDF → {tax_no, taxpayer_name, period, filed_at, pages}。

    pages: [{form_code, title, rows, parsed, bianci_raws}]，未识别页 form_code='unknown'。
    """
    import pdfplumber  # 延迟导入：未安装时给出明确错误而不拖累服务启动

    pdf_path = Path(path)
    pages: list[dict[str, Any]] = []
    header: dict[str, str] = {}
    last_form: str | None = None
    last_title: str = ""
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            lines = text.splitlines()
            form_code = identify_form_page(lines)
            table = page.find_tables()
            rows: list[list[Any]] = table[0].extract() if table else []
            title = ""
            if form_code == UNKNOWN_FORM and last_form and rows:
                # 续表识别：续页没有标题（如 A200000 第 2 页首行是"30 减：本年累计已预缴所得税额"），
                # 首列是行次数字 → 归入上一页的表单，不再落入"未识别页面"。
                # 注意续页表格可能带空表头行，扫描前 3 行。
                leading_numeric = False
                for probe_row in rows[:3]:
                    cells = [_clean_cell(c) for c in probe_row]
                    if any(re.fullmatch(r"\d{1,3}", c) for c in cells[:2]):
                        leading_numeric = True
                        break
                if leading_numeric:
                    form_code = last_form
                    title = f"{last_title}（续页）"
            if form_code == UNKNOWN_FORM:
                title = (lines[0].strip() if lines else "") or UNKNOWN_FORM
                if not title:
                    title = UNKNOWN_FORM
            else:
                if not title:
                    if form_code == "cit_schedule":
                        # 附表页标题取页面自身首行（'A105000 纳税调整项目明细表'等），区分不同附表
                        title = (lines[0].strip() if lines else "") or _FORM_TITLES.get(form_code, form_code)
                    else:
                        title = _FORM_TITLES.get(form_code, lines[0].strip() if lines else form_code)
                last_form, last_title = form_code, title
            parsed = extract_page_data(rows, form_code) if rows else {"data_rows": [], "col_formulas": []}
            bianci_raws: list[str] = []
            if form_code in {"vat_small_main", "vat_general_main"}:
                bianci_idx = _bianci_column(rows)
                if bianci_idx is not None:
                    for row in rows:
                        b = _clean_cell(row[bianci_idx]) if bianci_idx < len(row) else ""
                        if _ROW21_RE.match(b) or _ROW_FORMULA_RE.match(b):
                            bianci_raws.append(b)
            pages.append({
                "form_code": form_code,
                "title": title,
                "rows": rows,
                "parsed": parsed,
                "bianci_raws": bianci_raws,
            })
            if not header:
                header = extract_header(text, pdf_path.name)
            else:
                for key, value in extract_header(text, pdf_path.name).items():
                    header.setdefault(key, value)
    # 勾稽体检
    findings = run_checks(pages)
    summary = {
        "passed": sum(1 for f in findings if f["severity"] == "pass"),
        "warn": sum(1 for f in findings if f["severity"] in {"warn", "info"}),
        "fail": sum(1 for f in findings if f["severity"] == "alert"),
    }
    return {
        "tax_no": header.get("tax_no", ""),
        "taxpayer_name": header.get("taxpayer_name", ""),
        "period_start": header.get("start", ""),
        "period_end": header.get("end", ""),
        "period_key": header.get("period_key", ""),
        "filed_at": header.get("filed_at", ""),
        "pages": pages,
        "findings": findings,
        "check_summary": summary,
    }


def recheck_from_raw(raw_pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """从已入库的 raw_json（[{form_code,title,rows}]）重建解析并重跑勾稽体检。

    供"重跑体检"使用：metrics 被篡改/规则升级后，用同一份表格原文重新出结论。
    """
    pages: list[dict[str, Any]] = []
    for raw in raw_pages or []:
        form_code = raw.get("form_code") or UNKNOWN_FORM
        rows = raw.get("rows") or []
        pages.append({
            "form_code": form_code,
            "title": raw.get("title", ""),
            "rows": rows,
            "parsed": extract_page_data(rows, form_code) if rows else {"data_rows": [], "col_formulas": []},
        })
    findings = run_checks(pages)
    summary = {
        "passed": sum(1 for f in findings if f["severity"] == "pass"),
        "warn": sum(1 for f in findings if f["severity"] in {"warn", "info"}),
        "fail": sum(1 for f in findings if f["severity"] == "alert"),
    }
    return findings, summary


def metrics_from_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    """把做了字段映射的 profile 页转成 tax_filing_metrics 行（未映射的附表返回空）。"""
    form_code = page.get("form_code") or UNKNOWN_FORM
    parsed = page.get("parsed") or {}
    out: list[dict[str, Any]] = []
    for dr in parsed.get("data_rows") or []:
        for col_key, (num, raw) in (dr.get("values") or {}).items():
            if form_code == "vat_small_appendix2" and col_key not in {"c1", "c2", "c3", "c6", "c7", "c9"}:
                continue  # 减免性质代码等文本列不入 metrics
            if form_code == "vat_general_appendix5" and col_key not in {"c1", "c2", "c3", "c4", "c5", "c7", "c9", "c11", "c12", "c13"}:
                continue  # 减免性质代码列不入 metrics
            if form_code == "vat_prepay_surtax" and col_key not in _PREPAY_SURTAX_SHOW:
                continue  # 减免性质代码列不入 metrics
            out.append({
                "row_key": dr["row_key"],
                "label": dr.get("label", ""),
                "col_key": col_key,
                "value_numeric": num,
                "raw_text": raw,
            })
    return out


# ---------------------------------------------------------------------------
# 结构化视图（1.6.5）
# 详情不再模仿纸质表排版（合并单元格/逐页复刻与原表差距大且难读），
# 统一输出「行次 / 项目 / 金额列」三要素，前端直接按表渲染，也为后续接口复用。
# ---------------------------------------------------------------------------

# 值列语义 → 中文表头（与 extract_page_data 的 col_key 一一对应）
_COL_LABELS = {
    "general_current": "一般项目·本月数",
    "general_ytd": "一般项目·本年累计",
    "refund_current": "即征即退·本月数",
    "refund_ytd": "即征即退·本年累计",
    "goods_current": "货物及劳务·本期数",
    "service_current": "服务、不动产和无形资产·本期数",
    "goods_ytd": "货物及劳务·本年累计",
    "service_ytd": "服务、不动产和无形资产·本年累计",
    "current": "本期数",
    "ytd": "本年累计",
    "amount": "金额",
}

# 试行版主表只有"本期数"一列（没有本月/本年累计之分），列名单独给
_TRIAL_COL_LABELS = {
    "general_current": "一般项目·本期数",
    "refund_current": "即征即退·本期数",
}

# 附加税费情况表：列号语义按表内印刷（1.6.5 只取金额列，减免性质代码等文本列不展示）
_APPENDIX2_COLS = {
    "c1": "计税（费）依据", "c2": "税（费）率(%)", "c3": "本期应纳税（费）额",
    "c6": "减征比例(%)", "c7": "减征额", "c9": "本期应补（退）税（费）额",
}
_APPENDIX5_COLS = {
    "c1": "增值税税额", "c2": "免抵税额", "c3": "留抵退税扣除", "c4": "税（费）率(%)",
    "c5": "本期应纳税（费）额", "c7": "减免税（费）额", "c8": "减征比例(%)",
    "c9": "减征额", "c11": "本期抵免金额", "c12": "本期已缴税（费）额", "c13": "本期应补（退）税（费）额",
}
# 详情表只展示关键列：11 列会把"项目"列挤成竖排单字，其余列在原件 PDF 里看
_APPENDIX2_SHOW = ("c1", "c2", "c3", "c7", "c9")
_APPENDIX5_SHOW = ("c1", "c4", "c5", "c9", "c13")

# 残疾人就业保障金：栏次 2~10 对应 9 个数值列（列号即 my extractor 的 c1~c9）
_DISABILITY_COLS = {
    "c1": "上年在职职工工资总额", "c2": "上年在职职工人数", "c3": "应安排残疾人就业比例(%)",
    "c4": "上年实际安排残疾人就业人数", "c5": "上年在职职工年平均工资",
    "c6": "本期应纳费额", "c7": "本期减免费额", "c8": "本期已缴费额", "c9": "本期应补（退）费额",
}
_DISABILITY_SHOW = ("c1", "c2", "c6", "c7", "c8", "c9")

# 财产和行为税：序号/税种/税目已经在行标签里，结构化只展示金额相关列
_PROPERTY_BEHAVIOUR_COLS = {
    "c5": "计税依据", "c6": "税率", "c7": "应纳税额", "c8": "减免税额",
    "c9": "已缴税额", "c10": "应补（退）税额",
}
_PROPERTY_BEHAVIOUR_SHOW = tuple(_PROPERTY_BEHAVIOUR_COLS)

# 结构化视图里“按列字典取列 + 取列名”的表单：字典 key 即要展示的列
_EXTRA_FORM_COLS: dict[str, dict[str, str]] = {
    "property_behaviour_tax_main": _PROPERTY_BEHAVIOUR_COLS,
    "vat_prepay_main": _PREPAY_MAIN_COLS,
    "vat_prepay_surtax": {k: v for k, v in _PREPAY_SURTAX_COLS.items() if k in _PREPAY_SURTAX_SHOW},
    "land_use_tax_main": _LAND_USE_COLS,
}

# 财务报表：每张报表的列头（与 extract 的 col_key 对应）
_FS_COL_LABELS = {
    "fs_bs_general": {"end": "期末余额", "begin": "上年年末余额"},
    "fs_bs_small": {"end": "期末余额", "begin": "年初余额"},
    "fs_is_general": {"current": "本期金额", "prev": "上期金额"},
    "fs_is_small": {"current": "本月金额", "ytd": "本年累计金额"},
    "fs_cf_general": {"current": "本期金额", "prev": "上期金额"},
    "fs_cf_small": {"current": "本月金额", "ytd": "本年累计金额"},
}


def structured_pages(raw_pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把入库的 raw_json（[{form_code,title,rows}]）重建为结构化视图。

    同表单的续页合并成一张表（A200000 第 2 页只有 5 列，行次 31~40 在这里补齐）。
    返回 [{form_code, title, columns:[{key,label}], rows:[{row_key,label,values:{key:num}}]}]，
    附表（cit_schedule / unknown）返回 rows=[]，由前端提示"以原件为准"。
    """
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in raw_pages or []:
        form_code = raw.get("form_code") or UNKNOWN_FORM
        rows = raw.get("rows") or []
        if form_code in {"cit_schedule", UNKNOWN_FORM} or not rows:
            if form_code not in merged:
                merged[form_code] = {
                    "form_code": form_code,
                    "title": raw.get("title") or _FORM_TITLES.get(form_code, form_code),
                    "columns": [],
                    "rows": [],
                }
                order.append(form_code)
            continue
        parsed = extract_page_data(rows, form_code)
        if form_code not in merged:
            merged[form_code] = {
                "form_code": form_code,
                "title": raw.get("title") or _FORM_TITLES.get(form_code, form_code),
                "columns": [],
                "rows": [],
            }
            order.append(form_code)
        page = merged[form_code]
        for dr in parsed.get("data_rows") or []:
            values: dict[str, float | None] = {}
            for col_key, (num, _raw) in (dr.get("values") or {}).items():
                if form_code == "vat_small_appendix2":
                    if col_key not in _APPENDIX2_SHOW:
                        continue
                elif form_code == "vat_general_appendix5":
                    if col_key not in _APPENDIX5_SHOW:
                        continue
                elif form_code == "vat_trial_main":
                    if col_key not in _TRIAL_COL_LABELS:
                        continue
                elif form_code == "disability_fund_main":
                    if col_key not in _DISABILITY_SHOW:
                        continue
                elif form_code in _EXTRA_FORM_COLS:
                    if col_key not in _EXTRA_FORM_COLS[form_code]:
                        continue
                elif form_code.startswith("fs_"):
                    if col_key not in _FS_COL_LABELS.get(form_code, {}):
                        continue
                elif col_key not in _COL_LABELS:
                    continue
                values[col_key] = num
            if not values:
                continue
            for col_key in values:
                if col_key not in [c["key"] for c in page["columns"]]:
                    label = (_APPENDIX2_COLS.get(col_key) if form_code == "vat_small_appendix2"
                             else _APPENDIX5_COLS.get(col_key) if form_code == "vat_general_appendix5"
                             else _TRIAL_COL_LABELS.get(col_key) if form_code == "vat_trial_main"
                             else _DISABILITY_COLS.get(col_key) if form_code == "disability_fund_main"
                             else _EXTRA_FORM_COLS.get(form_code, {}).get(col_key) if form_code in _EXTRA_FORM_COLS
                             else _FS_COL_LABELS.get(form_code, {}).get(col_key) if form_code.startswith("fs_")
                             else _COL_LABELS.get(col_key))
                    page["columns"].append({"key": col_key, "label": label or col_key})
            page["rows"].append({
                "row_key": dr["row_key"],
                "label": dr.get("label", ""),
                "values": values,
            })
    for item in merged.values():
        # 续页与首页可能重复同一行次（极少见），保留先出现且带数值的那条
        seen: dict[str, dict[str, Any]] = {}
        deduped: list[dict[str, Any]] = []
        for row in item["rows"]:
            prev = seen.get(row["row_key"])
            if prev is None:
                seen[row["row_key"]] = row
                deduped.append(row)
            elif all(v is None for v in prev["values"].values()) and any(v is not None for v in row["values"].values()):
                deduped[deduped.index(prev)] = row
                seen[row["row_key"]] = row
        item["rows"] = deduped
    return [merged[k] for k in order]


# ---------------------------------------------------------------------------
# 原样表单渲染（1.6.5）：按归档 PDF 的单元格几何还原表格
# 目的：详情页不再"仿制"申报表，而是按原件列宽/合并关系原样展示（含表头与全部行次）。
# ---------------------------------------------------------------------------

def _cluster(values: list[float], tol: float = 0.8) -> list[float]:
    """把相邻的边界坐标合并（PDF 里同一根线常有 0.01~0.5pt 抖动）。"""
    out: list[float] = []
    for value in sorted(values):
        if not out or value - out[-1] > tol:
            out.append(value)
    return out


def _nearest_index(grid: list[float], value: float) -> int:
    return min(range(len(grid)), key=lambda i: abs(grid[i] - value))


_NUMERIC_CELL_RE = re.compile(r"^-?[\d,]+(?:\.\d+)?%?$")
_DATE_CELL_RE = re.compile(r"^\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?$")


def _normalize_form_cell_text(text: str) -> str:
    """原样渲染时的单元格文本清洗：金额/日期被 PDF 折行拆开（如 '318,\\n261.47'、'2026-07-\\n01'）
    拼回一行再展示；普通文字单元格的换行保持原样（表头等需要多行排版）。"""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    compact = re.sub(r"\s+", "", stripped)
    if _NUMERIC_CELL_RE.fullmatch(compact) or _DATE_CELL_RE.fullmatch(compact):
        return compact
    return stripped


def _page_grid(page: Any) -> dict[str, Any] | None:
    """取页面最大表格，按单元格边界推导网格 + 合并跨度 + 文字。"""
    tables = page.find_tables()
    if not tables:
        return None
    table = max(tables, key=lambda t: max(0.0, t.bbox[2] - t.bbox[0]) * max(0.0, t.bbox[3] - t.bbox[1]))
    xs: list[float] = []
    ys: list[float] = []
    for row in table.rows:
        for cell in row.cells:
            if not cell:
                continue
            xs.extend([round(cell[0], 1), round(cell[2], 1)])
            ys.extend([round(cell[1], 1), round(cell[3], 1)])
    if not xs or not ys:
        return None
    xs = _cluster(xs)
    ys = _cluster(ys)
    extracted = table.extract()
    rows: list[list[dict[str, Any]]] = []
    for ri, row in enumerate(table.rows):
        row_y = round(row.bbox[1], 1)
        cells: list[dict[str, Any]] = []
        for ci, cell in enumerate(row.cells):
            if not cell:
                continue
            x0, y0, x1, y1 = (round(v, 1) for v in cell)
            if abs(y0 - row_y) > 1.2:
                continue  # 纵向合并单元格只在起始行输出
            c0, c1 = _nearest_index(xs, x0), _nearest_index(xs, x1)
            r0, r1 = _nearest_index(ys, y0), _nearest_index(ys, y1)
            text = ""
            if ri < len(extracted) and ci < len(extracted[ri]):
                text = _normalize_form_cell_text(extracted[ri][ci] or "")
            cells.append({
                "c": c0, "cs": max(1, c1 - c0),
                "r": r0, "rs": max(1, r1 - r0),
                "t": text,
            })
        rows.append(cells)
    total_w = xs[-1] - xs[0]
    widths = [round((xs[i + 1] - xs[i]) / total_w * 100, 3) for i in range(len(xs) - 1)]
    top = ""
    try:
        top = page.crop((0, 0, page.width, max(0.0, table.bbox[1] - 0.5))).extract_text() or ""
    except Exception:  # noqa: BLE001 - 裁切失败不影响表格主体
        top = ""
    return {"widths": widths, "rows": rows, "top": top.strip()}


def _form_page_indices(pdf: Any, form_code: str) -> list[int]:
    """选出属于指定表单的页（含无标题的续页），跳过同 PDF 里的其他附表。"""
    indices: list[int] = []
    last_form: str | None = None
    for index, page in enumerate(pdf.pages):
        text = page.extract_text() or ""
        code = identify_form_page(text.splitlines())
        if code == UNKNOWN_FORM and last_form:
            tables = page.find_tables()
            rows = tables[0].extract() if tables else []
            for probe in rows[:3]:
                cells = [_clean_cell(c) for c in probe[:2]]
                if any(re.fullmatch(r"\d{1,3}", c) for c in cells if c):
                    code = last_form
                    break
        if code != UNKNOWN_FORM:
            last_form = code
        if code == form_code:
            indices.append(index)
    return indices


def render_form_pages(pdf_path: str | Path, form_code: str) -> list[dict[str, Any]]:
    """按原件几何还原表单页，供详情页原样展示（列宽/合并单元格与 PDF 一致）。"""
    import pdfplumber

    pages: list[dict[str, Any]] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for index in _form_page_indices(pdf, form_code):
            grid = _page_grid(pdf.pages[index])
            if grid and grid["rows"]:
                grid["page"] = index + 1
                pages.append(grid)
    return pages


def form_page_indices(pdf_path: str | Path, form_code: str) -> list[int]:
    """归档 PDF 中属于指定表单的页序号（0 起，含无标题续页）。

    单表单「原件」按这些页号从整档 PDF 里裁出该表单；合并「原件」按表单顺序拼接。
    """
    import pdfplumber

    with pdfplumber.open(str(pdf_path)) as pdf:
        return _form_page_indices(pdf, form_code)

