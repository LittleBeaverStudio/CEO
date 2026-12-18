"""操作录制与回放：绕开各省电子税务局菜单文案/结构差异。

用法（run.py 菜单 R / P）：
  1) 登录后选 R 开始录制 → 在浏览器里手动做一遍完整流程（点菜单、选日期、查询、导出、下载）
     → 回到程序选 R 结束并保存，生成 flows/<名称>.json
  2) 下次选 P 回放：程序按记录的元素定位并点击，不再依赖写死的菜单关键词。

安全边界：
  - 录制脚本过滤所有 type=password 输入框，且不记录登录页 URL 的填值；
  - 只记录"可见文本 + 结构选择器 + frame URL"，不记录任何凭据；
  - 回放只做点击/填查询条件，绝不触碰登录表单。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Frame, Page

from . import config
from .helpers import log

# 注入到每个 frame 的监听脚本。只记 click 与"非密码"的 change/fill。
_INJECT_JS = r"""
(() => {
  if (window.__TAX_RECORDER_READY__) return;
  window.__TAX_RECORDER_READY__ = true;
  window.__TAX_FLOW__ = window.__TAX_FLOW__ || [];

  const isLoginPage = () => /login|passport|signin|auth/i.test(location.href);
  const clean = (s, n=80) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const escapeCss = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : s;

  function cssPath(el) {
    if (!(el instanceof Element)) return '';
    const parts = [];
    let node = el;
    for (let depth = 0; node && node.nodeType === 1 && depth < 8; depth++) {
      let seg = node.tagName.toLowerCase();
      if (node.id) { seg += '#' + escapeCss(node.id); parts.unshift(seg); break; }
      const cls = (typeof node.className === 'string')
        ? node.className.trim().split(/\s+/).filter(c => c && !/\d/.test(c)).slice(0, 2).map(c => '.' + escapeCss(c)).join('')
        : '';
      seg += cls;
      const parent = node.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter(c => c.tagName === node.tagName);
        if (sibs.length > 1) seg += ':nth-of-type(' + (sibs.indexOf(node) + 1) + ')';
      }
      parts.unshift(seg);
      node = parent;
    }
    return parts.join(' > ');
  }

  function xpathOf(el) {
    const t = clean(el && el.innerText, 40);
    if (t && t.length <= 30 && !/<|>"'/.test(t)) {
      return '//*[normalize-space(.)="' + t + '"]';
    }
    return '';
  }

  function push(kind, el, extra) {
    if (!el || !(el instanceof Element)) return;
    if (el.closest && el.closest('[data-tax-recorder-ignore]')) return;
    const inp = (el.tagName === 'INPUT') ? el : el.querySelector && el.querySelector('input');
    if (inp && String(inp.type || '').toLowerCase() === 'password') return;  // 绝不记密码
    if (kind === 'fill' && isLoginPage()) return;  // 登录页不记填值
    const step = {
      ts: Date.now(),
      kind: kind,
      frameUrl: location.href,
      frameName: window.name || 'main',
      tag: el.tagName.toLowerCase(),
      text: clean(el.innerText, 60),
      css: cssPath(el),
      xpath: xpathOf(el),
    };
    if (extra) Object.assign(step, extra);
    window.__TAX_FLOW__.push(step);
  }

  document.addEventListener('click', (e) => {
    push('click', e.target);
  }, true);

  document.addEventListener('change', (e) => {
    const el = e.target;
    if (el && el.tagName === 'INPUT' && String(el.type || '').toLowerCase() !== 'password') {
      push('fill', el, { value: String(el.value || '').slice(0, 40), inputType: el.type || 'text' });
    }
  }, true);
})();
"""


class Recorder:
    def __init__(self, context: BrowserContext) -> None:
        self.context = context

    # -- 录制 ---------------------------------------------------------------
    def start(self) -> None:
        """注入监听脚本，之后所有页面/iframe 的点击都会被记录。"""
        self.context.add_init_script(_INJECT_JS)
        for p in self.context.pages:
            self._inject_page(p)
        log("[录制] 监听已开启，请在浏览器里手动做一遍流程。")

    def _inject_page(self, page: Page) -> None:
        try:
            page.evaluate(_INJECT_JS)
        except Exception:
            pass
        for f in page.frames:
            try:
                f.evaluate(_INJECT_JS)
            except Exception:
                pass

    def collect(self) -> list[dict[str, Any]]:
        """从所有页面/iframe 收集记录，按时间排序、去重。"""
        steps: list[dict[str, Any]] = []
        for p in self.context.pages:
            if p.is_closed():
                continue
            self._inject_page(p)
            for f in p.frames:
                try:
                    data = f.evaluate("() => window.__TAX_FLOW__ || []")
                except Exception:
                    continue
                if isinstance(data, list):
                    steps.extend([d for d in data if isinstance(d, dict)])
        # 去重：同一 ts + css + kind 视为重复（iframe 注入可能重复监听）
        uniq: dict[tuple[Any, ...], dict[str, Any]] = {}
        for s in steps:
            key = (s.get("ts"), s.get("kind"), s.get("css"), s.get("frameUrl"))
            uniq[key] = s
        ordered = sorted(uniq.values(), key=lambda x: x.get("ts", 0))
        log(f"[录制] 共采集 {len(ordered)} 步。")
        return ordered

    def clear(self) -> None:
        for p in self.context.pages:
            for f in p.frames:
                try:
                    f.evaluate("() => { window.__TAX_FLOW__ = []; }")
                except Exception:
                    pass

    @staticmethod
    def save(steps: list[dict[str, Any]], name: str) -> Path:
        config.ensure_dirs()
        safe = "".join(c for c in name if c not in '\\/:*?"<>|').strip() or "未命名"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = config.FLOW_DIR / f"{stamp}_{safe}.json"
        payload = {
            "name": safe,
            "created": datetime.now().isoformat(timespec="seconds"),
            "company": config.COMPANY_NAME,
            "tax_id": config.TAX_ID,
            "steps": steps,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"[录制] 已保存：{path}")
        return path

    # -- 回放 ---------------------------------------------------------------
    @staticmethod
    def load(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    def replay(self, flow: dict[str, Any], *, pause_ms: int = 400,
               stop_before_download: bool = False) -> None:
        """按记录顺序重放。stop_before_download=True 时遇到"下载"点击前停下让人确认。"""
        steps = flow.get("steps", [])
        log(f"[回放] 共 {len(steps)} 步：{flow.get('name', '')}")
        for i, step in enumerate(steps, 1):
            kind = step.get("kind")
            frame = self._match_frame(step.get("frameUrl", ""))
            if frame is None:
                log(f"[回放 {i}] 跳过：找不到 frame {step.get('frameUrl', '')[:80]}")
                continue
            label = step.get("text") or step.get("css", "")
            if stop_before_download and kind == "click" and "下载" in str(label):
                try:
                    ans = input(f"[回放 {i}] 下一步是「{label}」(下载)，执行吗？[Y/n] ").strip().lower()
                except EOFError:
                    ans = "y"
                if ans in ("n", "no"):
                    log("[回放] 用户中止。")
                    return
            ok = False
            if kind == "click":
                ok = self._click_step(frame, step)
            elif kind == "fill":
                ok = self._fill_step(frame, step)
            log(f"[回放 {i}/{len(steps)}] {kind} 「{label}」 -> {'OK' if ok else '失败'}")
            try:
                frame.page.wait_for_timeout(pause_ms)
            except Exception:
                pass

    def _match_frame(self, url: str) -> Frame | None:
        """按 pathname + 关键查询参数匹配 frame；找不到时退回当前活动页主 frame。"""
        if not url:
            return self._active_frame()
        try:
            from urllib.parse import urlparse, parse_qsl
            target = urlparse(url)
            tpath = target.path.rstrip("/")
            tquery = dict(parse_qsl(target.query))
            key_params = {k: v for k, v in tquery.items()
                          if k.lower() not in ("t", "timestamp", "_", "nonce", "token")}
            best: tuple[int, Frame] | None = None
            for p in self.context.pages:
                if p.is_closed():
                    continue
                for f in p.frames:
                    try:
                        cur = urlparse(f.url)
                    except Exception:
                        continue
                    if cur.netloc != target.netloc:
                        continue
                    score = 0
                    if cur.path.rstrip("/") == tpath:
                        score += 10
                    cquery = dict(parse_qsl(cur.query))
                    for k, v in key_params.items():
                        if cquery.get(k) == v:
                            score += 2
                    if score and (best is None or score > best[0]):
                        best = (score, f)
            if best:
                return best[1]
        except Exception:
            pass
        return self._active_frame()

    def _active_frame(self) -> Frame | None:
        for p in reversed(self.context.pages):
            if not p.is_closed():
                return p.main_frame
        return None

    @staticmethod
    def _click_step(frame: Frame, step: dict[str, Any]) -> bool:
        candidates = [
            ("xpath", step.get("xpath", "")),
            ("css", step.get("css", "")),
            ("text", step.get("text", "")),
        ]
        for method, sel in candidates:
            if not sel:
                continue
            try:
                loc = frame.locator(sel) if method in ("xpath", "css") else frame.get_by_text(sel, exact=False)
                n = loc.count()
                if not n:
                    continue
                # 优先选可见的
                for i in range(min(n, 8)):
                    target = loc.nth(i)
                    try:
                        if not target.is_visible(timeout=300):
                            continue
                    except Exception:
                        pass
                    try:
                        target.click(timeout=4000)
                        return True
                    except Exception:
                        try:
                            target.evaluate("el => el.click()")
                            return True
                        except Exception:
                            continue
            except Exception:
                continue
        return False

    @staticmethod
    def _fill_step(frame: Frame, step: dict[str, Any]) -> bool:
        value = step.get("value")
        if value is None:
            return False
        for method, sel in (("xpath", step.get("xpath", "")), ("css", step.get("css", ""))):
            if not sel:
                continue
            try:
                loc = frame.locator(sel)
                if not loc.count():
                    continue
                el = loc.first
                # 只读日期框用 JS 赋值
                try:
                    el.fill(str(value), timeout=2500)
                    return True
                except Exception:
                    el.evaluate(
                        """([v]) => {
                            const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;
                            s.call(this, v);
                            this.dispatchEvent(new Event('input',{bubbles:true}));
                            this.dispatchEvent(new Event('change',{bubbles:true}));
                            this.dispatchEvent(new Event('blur',{bubbles:true}));
                        }""",
                        [value],
                    )
                    return True
            except Exception:
                continue
        return False


def list_flows() -> list[Path]:
    config.ensure_dirs()
    return sorted(config.FLOW_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
