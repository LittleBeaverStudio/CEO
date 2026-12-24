"""内置网银流程的公共件（v1.7.0）。

从「网银流水RPA」迁过来的两个小工具：
- tick_remember：勾上登录页的「记住用户名/账号」，下次打开少填一格；
- pdf_pages：数回单 PDF 页数，用来和流水笔数对账。
"""
from __future__ import annotations

from datetime import timedelta, timezone
from pathlib import Path

CHINA_TIME = timezone(timedelta(hours=8))
BJ = CHINA_TIME

TICK_JS = r"""
() => {
  const out = [];
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden') return false;
    }
    return true;
  };
  const GOOD = /记住(用户名|账号|客户号|登录名|密码|用户)|保存(用户名|账号|客户号|登录名|密码)|下次自动登录|自动登录/;
  const BAD = /忘记|找回|短信|动态|手势|扫码/;
  for (const inp of [...document.querySelectorAll('input[type=checkbox]')]) {
    if (!vis(inp) || inp.checked || inp.disabled) continue;
    const lab = inp.closest('label') ||
      (inp.id ? document.querySelector(`label[for="${CSS.escape(inp.id)}"]`) : null) ||
      inp.parentElement;
    const text = (lab ? lab.innerText : '').trim().replace(/\s+/g, '');
    if (!text || text.length > 20 || !GOOD.test(text) || BAD.test(text)) continue;
    try {
      lab.click();
      if (inp.checked) out.push(text);
    } catch (e) {}
  }
  return out;
}
"""


def tick_remember(page, log=print) -> list[str]:
    """勾上「记住用户名/账号/客户号」这类复选框（页面提供才勾）。"""
    found: list[str] = []
    for frame in page.frames:
        try:
            found += frame.evaluate(TICK_JS) or []
        except Exception:
            continue
    if found:
        log("已勾选：" + "、".join(found))
    return found


def pdf_pages(path) -> int:
    """PDF 页数。pypdf 优先，失败退回 PyMuPDF，都不行返回 0（只用于对账提示）。"""
    target = str(Path(path))
    try:
        from pypdf import PdfReader

        return len(PdfReader(target).pages)
    except Exception:
        pass
    try:
        import fitz

        with fitz.open(target) as doc:
            return doc.page_count
    except Exception:
        return 0