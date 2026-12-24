"""网银登录后弹窗的通用自动关闭。

思路：不针对某一个具体弹窗写死，而是每轮在所有 frame 里找"当前可见、层级最高"
的弹窗，挑一个安全的关闭按钮点掉，再等一下看有没有新的弹窗冒出来，直到连续
几次检查都没有弹窗为止。所以不管弹几个、什么顺序弹，都能依次关掉。

安全规则（尽量不影响业务）：
  - 优先点右上角的 ×，其次是“关闭 / 我知道了 / 知道了 / 取消 / 暂不”等按钮；
  - “确定 / 确认 / 好的”只在弹窗里只有这一个按钮（纯通知）时才点；
  - 按钮或弹窗正文包含“转账、支付、提交、授权、删除、签约、退出”等字样时绝不点；
  - 按钮处于禁用状态（如“我已阅读(5s)”倒计时）时等待，不强点；
  - “不再提示”复选框默认不勾，传 tick_dont_show_again=True 才勾。
浏览器原生的 alert/confirm 用 install_native_dialog_handler 处理。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

FIND_JS = r"""
(opts) => {
  const DIALOG_SEL = [
    '.bfe-dialog__wrapper', '.bfe-message-box__wrapper',
    '.el-dialog__wrapper', '.el-message-box__wrapper', '.el-overlay',
    '.ant-modal-wrap', '.ivu-modal-wrap', '.layui-layer', '.layui-layer-page',
    '.modal.show', '.modal.in', '.mask-dialog', '.popup', '.pop-up',
    '[role=dialog]', '[role=alertdialog]', '[aria-modal=true]'
  ].join(',');
  const CLOSE_TEXTS = ['关闭', '我知道了', '知道了', '我已知晓', '已知晓', '我已阅读', '已阅读',
                       '取消', '暂不', '暂不需要', '稍后', '以后再说', '跳过', '残忍拒绝', '返回'];
  const OK_TEXTS = ['确定', '确认', '好的', '好', 'OK', 'Ok', 'ok'];
  const DANGER = /转账|汇款|支付|付款|提交|授权|复核|删除|签约|解约|注销|退出|修改|保存|下一步|申请|开通|升级|购买/;

  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) < 0.05) return false;
    }
    return true;
  };
  const zOf = (el) => {
    let z = 0;
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const v = parseInt(getComputedStyle(e).zIndex);
      if (!isNaN(v)) z = Math.max(z, v);
    }
    return z;
  };
  const txt = (el) => (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '')
                        .trim().replace(/\s+/g, '');

  let dialogs = [...document.querySelectorAll(DIALOG_SEL)].filter(visible);
  // 嵌套的只保留最外层
  dialogs = dialogs.filter(d => !dialogs.some(o => o !== d && o.contains(d)));
  // 有实际内容的才算（排除空遮罩）
  dialogs = dialogs.filter(d => txt(d).length > 0 || d.querySelector('button,[class*=close]'));
  dialogs.sort((a, b) => zOf(b) - zOf(a));

  const out = [];
  for (const d of dialogs) {
    const titleEl = d.querySelector('[class*=title],[class*=header],h1,h2,h3,h4');
    const title = titleEl ? txt(titleEl).slice(0, 40) : txt(d).slice(0, 40);
    const body = txt(d);
    const cands = [...d.querySelectorAll(
      'button, a, [role=button], input[type=button], [class*=headerbtn], [class*=close], [aria-label*=close i], [aria-label*=关闭]'
    )].filter(visible);
    const buttons = cands.filter(b => txt(b).length > 0);

    let best = null, bestScore = -1, waiting = false;
    for (const b of cands) {
      const t = txt(b);
      const cls = (typeof b.className === 'string' ? b.className : '') + ' ' + (b.getAttribute('aria-label') || '');
      const disabled = b.disabled || b.getAttribute('aria-disabled') === 'true' || /disabled/.test(cls);
      if (t && DANGER.test(t)) continue;
      let score = -1;
      if (/close|headerbtn/i.test(cls) && t.length <= 2) score = 100;         // 右上角 ×
      else if (t === '×' || t === 'X' || t === 'x' || t === '✕') score = 95;
      else if (CLOSE_TEXTS.some(c => t === c || (t.startsWith(c) && t.length <= c.length + 6))) score = 80;
      else if (OK_TEXTS.includes(t) && buttons.length <= 1 && !DANGER.test(body)) score = 50;
      if (score < 0) continue;
      if (disabled) { waiting = true; continue; }
      if (score > bestScore) { best = b; bestScore = score; }
    }

    let checkbox = null;
    if (opts.tickDontShow) {
      const lab = [...d.querySelectorAll('label, span, div')].find(e => /不再提示|不再显示|今日不再/.test(txt(e)) && txt(e).length < 12);
      if (lab) {
        const cb = lab.querySelector('input[type=checkbox]') || lab.closest('label')?.querySelector('input[type=checkbox]');
        const checked = cb ? cb.checked : /is-checked|checked/.test(lab.className || '');
        if (!checked) { checkbox = lab; }
      }
    }

    const tag = (el, kind) => {
      if (!el) return null;
      const id = opts.stamp + '_' + kind + '_' + out.length;
      el.setAttribute('data-autoclose', id);
      return '[data-autoclose="' + id + '"]';
    };
    out.push({
      title, z: zOf(d),
      button: best ? txt(best) || '×' : null,
      selector: tag(best, 'btn'),
      checkbox: tag(checkbox, 'cb'),
      waiting,
      buttons: buttons.map(txt).slice(0, 8),
    });
  }
  return out;
}
"""


@dataclass
class PopupResult:
    closed: list[str] = field(default_factory=list)      # 已关闭的弹窗标题
    skipped: list[str] = field(default_factory=list)     # 找不到安全按钮、没敢点的弹窗
    native: list[str] = field(default_factory=list)      # 原生 alert/confirm 文本


def install_native_dialog_handler(page, result: PopupResult | None = None) -> None:
    """浏览器原生 alert 直接确认；confirm/prompt 一律取消，避免误确认操作。"""
    def handler(dialog):
        if result is not None:
            result.native.append(f"{dialog.type}: {dialog.message[:60]}")
        if dialog.type == "alert" or dialog.type == "beforeunload":
            dialog.accept()
        else:
            dialog.dismiss()
    page.on("dialog", handler)


def find_popups(page, tick_dont_show_again: bool = False) -> list[dict]:
    """返回所有 frame 中可见弹窗的信息（按层级从高到低），不点击。"""
    stamp = f"p{int(time.time() * 1000)}"
    found = []
    for fi, frame in enumerate(page.frames):
        try:
            items = frame.evaluate(FIND_JS, {"stamp": f"{stamp}f{fi}", "tickDontShow": tick_dont_show_again})
        except Exception:
            continue  # 跨域或正在跳转的 frame
        for it in items:
            it["frame"] = frame
            found.append(it)
    found.sort(key=lambda x: -x["z"])
    return found


def close_popups(page, *, max_rounds: int = 20, settle_ms: int = 1500, timeout_s: float = 30,
                 tick_dont_show_again: bool = False, dry_run: bool = False, log=print) -> PopupResult:
    """反复关闭最上层的弹窗，直到连续 settle_ms 毫秒内没有新弹窗。"""
    result = PopupResult()
    deadline = time.time() + timeout_s
    quiet_since = None
    stuck: dict[str, int] = {}

    for _ in range(max_rounds * 4):
        if time.time() > deadline:
            log("弹窗处理超时，停止。")
            break
        popups = find_popups(page, tick_dont_show_again)
        actionable = [p for p in popups if p["selector"]]
        if dry_run:
            for p in popups:
                log(f"[预览] 弹窗「{p['title']}」 按钮={p['buttons']} → 将点击：{p['button'] or '无（不点）'}")
            return result

        if not popups:
            quiet_since = quiet_since or time.time()
            if (time.time() - quiet_since) * 1000 >= settle_ms:
                break
            page.wait_for_timeout(300)
            continue
        quiet_since = None

        if not actionable:
            waiting = [p for p in popups if p["waiting"]]
            if waiting:  # 倒计时按钮，等它可点
                page.wait_for_timeout(1000)
                continue
            for p in popups:
                if p["title"] not in result.skipped:
                    result.skipped.append(p["title"])
                    log(f"弹窗「{p['title']}」没有安全的关闭按钮（按钮：{p['buttons']}），未处理。")
            break

        top = actionable[0]
        key = top["title"]
        stuck[key] = stuck.get(key, 0) + 1
        if stuck[key] > 3:  # 同一个弹窗点了几次都关不掉，试 Esc 后放弃
            page.keyboard.press("Escape")
            if key not in result.skipped:
                result.skipped.append(key)
                log(f"弹窗「{key}」多次点击仍未关闭，已尝试 Esc。")
            if stuck[key] > 4:
                break
            page.wait_for_timeout(800)
            continue

        frame = top["frame"]
        try:
            if top["checkbox"]:
                frame.click(top["checkbox"], timeout=3000)
            frame.click(top["selector"], timeout=5000)
            if key not in result.closed:
                result.closed.append(key)
            log(f"已关闭弹窗「{key}」（点击：{top['button']}）")
        except Exception as e:
            log(f"点击弹窗「{key}」的按钮失败：{str(e)[:120]}")
        page.wait_for_timeout(600)

    return result
