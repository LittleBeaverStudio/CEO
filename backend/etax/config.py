"""电子税务局采集模块的路径、地区与浏览器配置。

与独立测试版的区别：所有可写目录都落在应用数据目录（APP_HOME/etax）下，
不写入安装目录（商店版安装目录只读）；公司主体不再硬编码，由调用方传入。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

# v1.3.4：从发票助手整包复刻后，数据目录来源改回 CEO 自己的 get_app_home()。
# CEO 的数据目录是 CEO_APP_HOME（exe 版落 %LOCALAPPDATA%\首席执行官\），
# 发票助手版用的是 INVOICE_APP_HOME，直接照搬会写错目录。
try:  # api_server 里以 backend.etax.config 导入
    from backend.config import get_app_home

    APP_HOME = Path(get_app_home())
except ImportError:  # pragma: no cover - 直接以包内模块导入时
    try:
        from ..config import get_app_home

        APP_HOME = Path(get_app_home())
    except ImportError:
        APP_HOME = Path(os.environ.get("CEO_APP_HOME") or Path.cwd()).resolve()

# ---------------------------------------------------------------------------
# 目录
# 注意：必须放在 data/ 下。开发环境下 APP_HOME 就是 backend/，若直接写
# APP_HOME/"etax" 会与本 Python 包目录 backend/etax 同名，运行时文件会污染源码。
# ---------------------------------------------------------------------------
ETAX_DIR = Path(APP_HOME) / "data" / "etax"
PROFILE_DIR = ETAX_DIR / "browser_profile"     # 浏览器登录态（不存密码）
SESSION_STATE = ETAX_DIR / "session_state.json"  # Cookie 快照
DOWNLOAD_DIR = ETAX_DIR / "downloads"          # 下载暂存
ARCHIVE_DIR = ETAX_DIR / "archive"             # 分类归档
LOG_DIR = ETAX_DIR / "logs"
DIAG_DIR = LOG_DIR / "diagnosis"
FLOW_DIR = ETAX_DIR / "flows"                  # 录制回放
JOBS_DIR = ETAX_DIR / "jobs"                   # 任务状态文件
STATE_FILE = ETAX_DIR / "state.json"           # 登录态/上次同步信息

SYSTEM_DOWNLOAD_DIR = Path.home() / "Downloads"

# ---------------------------------------------------------------------------
# 浏览器：优先系统 Edge（Windows 必装），其次 Chrome；不打包 Chromium
# ---------------------------------------------------------------------------
BROWSER_CANDIDATES = [
    (r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe", "edge"),
    (r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe", "edge"),
    (r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe", "edge"),
    (r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe", "chrome"),
    (r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe", "chrome"),
    (r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe", "chrome"),
]


def _expand(raw: str) -> Path:
    return Path(os.path.expandvars(raw))


def _registered_browser(executable: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ | view) as key:
                    value, kind = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                path = _expand(value.strip().strip('"'))
                if path.is_absolute() and path.name.lower() == executable and path.is_file():
                    return str(path)
    return None


def find_browser(preferred: str = "") -> tuple[str, str] | None:
    """返回 Windows 注册表或常用安装目录中的浏览器。"""
    env_path = os.environ.get("ETAX_BROWSER_PATH")
    if not preferred and env_path and Path(env_path).is_file():
        return env_path, "custom"
    for kind, executable in (("edge", "msedge.exe"), ("chrome", "chrome.exe")):
        if preferred and kind != preferred:
            continue
        registered = _registered_browser(executable)
        if registered:
            return registered, kind
        for raw, candidate_kind in BROWSER_CANDIDATES:
            if candidate_kind == kind and (path := _expand(raw)).is_file():
                return str(path), kind
    return None


# ---------------------------------------------------------------------------
# 地区 ↔ 电子税务局入口
# ---------------------------------------------------------------------------
PROVINCE_BY_CODE = {
    "11": "北京", "12": "天津", "13": "河北", "14": "山西", "15": "内蒙古",
    "21": "辽宁", "22": "吉林", "23": "黑龙江", "31": "上海", "32": "江苏",
    "33": "浙江", "34": "安徽", "35": "福建", "36": "江西", "37": "山东",
    "41": "河南", "42": "湖北", "43": "湖南", "44": "广东", "45": "广西",
    "46": "海南", "50": "重庆", "51": "四川", "52": "贵州", "53": "云南",
    "54": "西藏", "61": "陕西", "62": "甘肃", "63": "青海", "64": "宁夏",
    "65": "新疆",
}
CITY_BY_CODE = {"4403": "深圳", "3302": "宁波", "2102": "大连", "3702": "青岛", "3502": "厦门"}

# 入口以国家税务总局「网上办税」导航为准（12366.chinatax.gov.cn/bsfw/onlinetaxation/main
# 的 getHref 接口，2026-11-30 全量复核）。各站端口不统一：多数内页在 :8443，
# 四川首页在 443；北京使用已验证的 :8443 企业门户，未登录时由税局转到登录页。
# 注意：etax.chinatax.gov.cn 是自然人电子税务局，企业业务不适用。
ETAX_PROVINCES = {
    # 北京 443 首页会 301 到 :8443 根路径（2026-12 实测）。这里直接写根路径：
    # 从 /loginb/ 登录会停在「企业业务登录」那一层，进「发票业务」时税局按功能
    # 地址校验，容易报「功能地址检查失败」/「无权操作税务数字账户」；从根路径
    # 登录回到的是统一门户首页，和用户手工操作完全一致。
    "北京": "https://etax.beijing.chinatax.gov.cn:8443/",
    "天津": "https://etax.tianjin.chinatax.gov.cn/",
    "河北": "https://etax.hebei.chinatax.gov.cn/bszm-web/apps/views-zj/index/index.html",
    "山西": "https://etax.shanxi.chinatax.gov.cn",
    "内蒙古": "https://etax.neimenggu.chinatax.gov.cn/sword?ctrl=LoginCtrlTmp_logout&dlsf=NeiMengGu",
    "辽宁": "https://etax.liaoning.chinatax.gov.cn",
    "大连": "https://etax.dalian.chinatax.gov.cn:8443/",
    "吉林": "https://etax.jilin.chinatax.gov.cn:8443/",
    "黑龙江": "https://etax.heilongjiang.chinatax.gov.cn",
    "上海": "https://etax.shanghai.chinatax.gov.cn",
    "江苏": "https://etax.jiangsu.chinatax.gov.cn:8443",
    "浙江": "https://etax.zhejiang.chinatax.gov.cn",
    "宁波": "https://etax.ningbo.chinatax.gov.cn",
    "安徽": "https://etax.anhui.chinatax.gov.cn/",
    "福建": "http://etax.fujian.chinatax.gov.cn/",
    "厦门": "https://etax.xiamen.chinatax.gov.cn/",
    "江西": "http://etax.jiangxi.chinatax.gov.cn",
    "山东": "http://etax.shandong.chinatax.gov.cn",
    "青岛": "https://etax.qingdao.chinatax.gov.cn/portal/",
    "河南": "https://etax.henan.chinatax.gov.cn:8443/",
    "湖北": "https://etax.hubei.chinatax.gov.cn:8443/",
    "湖南": "https://etax.hunan.chinatax.gov.cn/wsbs/",
    "广东": "https://etax.guangdong.chinatax.gov.cn",
    "深圳": "https://etax.shenzhen.chinatax.gov.cn:8443/",
    "广西": "https://etax.guangxi.chinatax.gov.cn:9723/web/dzswj/ythclient/mh.html",
    "海南": "https://etax.hainan.chinatax.gov.cn:8443/",
    "重庆": "https://etax.chongqing.chinatax.gov.cn/",
    "四川": "https://etax.sichuan.chinatax.gov.cn",
    "贵州": "https://etax.guizhou.chinatax.gov.cn/xxmh/html/index.html",
    "云南": "https://etax.yunnan.chinatax.gov.cn/",
    "西藏": "https://etax.xizang.chinatax.gov.cn:8443/sword?ctrl=DZBSXTKJ027HomePagelCtrl_welcome",
    "陕西": "https://etax.shaanxi.chinatax.gov.cn",
    "甘肃": "https://etax.gansu.chinatax.gov.cn/bszm-web/apps/views/beforeLogin/indexBefore/pageIndex.html",
    "青海": "https://etax.qinghai.chinatax.gov.cn/xxmh/html/index.html",
    "宁夏": "https://etax.ningxia.chinatax.gov.cn",
    "新疆": "https://etax.xinjiang.chinatax.gov.cn/wszx-web/bszm/apps/views/beforeLogin/indexBefore/pageIndex.html#/",
}


def region_from_tax_id(tax_id: str) -> str | None:
    code = "".join(ch for ch in str(tax_id).upper() if ch.isalnum())
    if len(code) < 8:
        return None
    division = code[2:8]
    city = CITY_BY_CODE.get(division[:4])
    if city and city in ETAX_PROVINCES:
        return city
    return PROVINCE_BY_CODE.get(division[:2])


def etax_url_for_tax_id(tax_id: str) -> str | None:
    region = region_from_tax_id(tax_id)
    return ETAX_PROVINCES.get(region) if region else None


DEFAULT_ETAX_HOME = ETAX_PROVINCES["北京"]
# 兼容旧调用点（测试版沿用了 ETAX_HOME 这个名字）
ETAX_HOME = DEFAULT_ETAX_HOME


def portal_urls(path: str, home: str | None = None) -> list[str]:
    """同一内页在不同省份可能挂在 443 或 8443，返回候选列表供依次尝试。

    北京/上海/广东的内页只在 :8443 有（443 返回 404），四川相反（8443 直接
    空响应），所以不能硬编码端口。首页已经带端口的省份只返回一个地址。
    """
    p = urlparse(home or ETAX_HOME)
    host = p.hostname or ""
    if not host:
        return []
    scheme = p.scheme or "https"
    if p.port:
        return [f"{scheme}://{host}:{p.port}{path}"]
    return [f"{scheme}://{host}{path}", f"{scheme}://{host}:8443{path}"]


def portal_url(path: str, home: str | None = None) -> str:
    """拼门户内页地址（兼容旧调用点，取第一个候选）。"""
    candidates = portal_urls(path, home)
    return candidates[0] if candidates else ""


PATH_FILING_DOWNLOAD = "/szzh/zhcx/sbxx/sbbdxz"
PATH_FILING_QUERY = "/szzh/zhcx/sbxx/sbxxcx"
# 北京站 2026-12-17 实测：财务报表信息查询（前端 hash 路由）
PATH_FIN_REPORT_QUERY = "/szc/szzh/sbss/view/#/zhcx/cwbbxxcx"

# 归档子目录（与发票助手的入库入口一一对应）
CATEGORY_DIRS = {
    "发票明细-开具": ARCHIVE_DIR / "01_invoice_out",
    "发票明细-取得": ARCHIVE_DIR / "02_invoice_in",
    "电子发票PDF": ARCHIVE_DIR / "03_pdf",
    "电子发票OFD": ARCHIVE_DIR / "04_ofd",
    "电子发票XML": ARCHIVE_DIR / "05_xml",
    "进项勾选明细": ARCHIVE_DIR / "06_deduction",
    "用途确认信息表": ARCHIVE_DIR / "06_usage_confirm",
    "纳税申报表": ARCHIVE_DIR / "07_tax_filing",
}

FILE_EXT_BY_CATEGORY = {
    "发票明细-开具": {".xlsx", ".xls"},
    "发票明细-取得": {".xlsx", ".xls"},
    "电子发票PDF": {".pdf", ".zip"},
    "电子发票OFD": {".ofd", ".zip"},
    "电子发票XML": {".xml", ".zip"},
    "进项勾选明细": {".xlsx", ".xls"},
    "纳税申报表": {".pdf", ".zip"},
}

MENUS = {
    "税务数字账户": ["我要办税", "税务数字账户"],
    "全量发票查询": ["发票业务", "发票查询统计", "全量发票查询"],
    "进度查询": ["发票业务", "发票查询统计", "批量导入导出进度查询"],
    "抵扣勾选": ["发票业务", "发票勾选确认", "抵扣类勾选"],
    "申报信息查询": ["我要查询", "一户式查询", "申报信息查询"],
    "申报表单下载": ["税务数字账户", "账户查询", "申报信息查询", "申报表单下载"],
    "财务报表申报信息查询": ["我要查询", "一户式查询", "财务报表申报信息查询"],
}

STEP_TIMEOUT = 15_000  # Playwright locator timeouts are in milliseconds.
DOWNLOAD_TIMEOUT = 90

# 单次查询上限：税局限制间隔一年（含首尾 365 天，间隔 364 天，自然年可一次查完）
MAX_RANGE_DAYS = 365
DEFAULT_SYNC_ITEMS = ("invoice_out", "originals_out", "invoice_in", "originals_in", "usage", "filing", "finreport")


def original_directions(items) -> set[str]:
    keys = {"originals_out", "originals_in"}
    return keys if "originals" in items else keys.intersection(items)


def is_digital_invoice(invoice_type: str, digital_number: str = "") -> bool:
    if invoice_type and invoice_type not in {"-", "--", "未知"}:
        return "数电发票" in invoice_type
    return digital_number.isdigit()


def ensure_dirs() -> None:
    for d in [ETAX_DIR, DOWNLOAD_DIR, ARCHIVE_DIR, LOG_DIR, DIAG_DIR, FLOW_DIR,
              JOBS_DIR, PROFILE_DIR, *CATEGORY_DIRS.values()]:
        d.mkdir(parents=True, exist_ok=True)


def runtime_info() -> dict:
    browser = find_browser()
    return {
        "app_home": str(APP_HOME),
        "etax_dir": str(ETAX_DIR),
        "browser": browser[0] if browser else "",
        "browser_kind": browser[1] if browser else "",
        "frozen": bool(getattr(sys, "frozen", False)),
    }
