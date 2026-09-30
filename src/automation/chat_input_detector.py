from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.automation.chat_input_candidates import rank_chat_input_candidates
from src.automation.errors import ChatInputNotFoundError

if TYPE_CHECKING:
    from playwright.async_api import Frame, Locator, Page
else:
    Frame = Any
    Locator = Any
    Page = Any

logger = logging.getLogger(__name__)

DIAGNOSTICS_DIR = Path("data/diagnostics/1688_chat_composer")
DIAGNOSTICS_JSON_PATH = DIAGNOSTICS_DIR / "input_candidates.json"
BEFORE_SCREENSHOT_PATH = DIAGNOSTICS_DIR / "screenshot.png"
AFTER_CLICK_SCREENSHOT_PATH = DIAGNOSTICS_DIR / "1688_chat_after_click.png"
HTML_SNAPSHOT_PATH = DIAGNOSTICS_DIR / "1688_chat_page.html"

TARGET_ATTR = "data-target-input"
CANDIDATE_ATTR = "data-codex-chat-input-candidate-id"

SELECTOR_CANDIDATES = [
    "textarea",
    "input[type='text']",
    "input:not([type])",
    "[contenteditable='true']",
    "[contenteditable='plaintext-only']",
    "[role='textbox']",
    ".ProseMirror",
    ".ql-editor",
    ".public-DraftEditor-content",
    "[class*='DraftEditor'] [contenteditable='true']",
    "[class*='editor'] [contenteditable='true']",
    "[class*='Editor'] [contenteditable='true']",
    "[class*='input'] [contenteditable='true']",
    "[class*='Input'] [contenteditable='true']",
    "[class*='composer'] [contenteditable='true']",
    "[class*='Composer'] [contenteditable='true']",
    "[class*='sendbox'] [contenteditable='true']",
    "[class*='SendBox'] [contenteditable='true']",
    "[class*='textarea']",
    "[class*='TextArea']",
    "[class*='Textarea']",
    "[placeholder*='\\u8bf7\\u8f93\\u5165']",
    "[placeholder*='\\u6d88\\u606f']",
    "[aria-label*='\\u8bf7\\u8f93\\u5165']",
    "[aria-label*='\\u6d88\\u606f']",
]

GATHER_CANDIDATES_JS = """
(options) => {
  const stage = options && options.stage ? options.stage : 'unknown';
  const frameOrdinal = options && Number.isFinite(options.frameOrdinal) ? options.frameOrdinal : 0;
  const mark = 'data-codex-chat-input-candidate-id';
  const targetMark = 'data-target-input';
  const editableSelector = [
    'textarea',
    'input',
    '[role="textbox"]',
    '[contenteditable]:not([contenteditable="false"])',
    '.ProseMirror',
    '.ql-editor',
    '.public-DraftEditor-content',
    '[class*="DraftEditor"]',
    '[class*="editor"]',
    '[class*="Editor"]',
    '[class*="textarea"]',
    '[class*="TextArea"]',
    '[class*="Textarea"]',
    '[class*="composer"]',
    '[class*="Composer"]',
    '[class*="sendbox"]',
    '[class*="SendBox"]',
    '[class*="rich"]',
    '[class*="Rich"]'
  ].join(',');
  const likelySelector = [
    editableSelector,
    '[class*="input"]',
    '[class*="Input"]',
    '[class*="message"]',
    '[class*="Message"]',
    '[class*="chat"]',
    '[class*="Chat"]',
    '[class*="im"]',
    '[class*="ww"]',
    '[class*="wangwang"]'
  ].join(',');
  const promptRe = /(\\bmessage\\b|\\bchat\\b|\\breply\\b|\\bwrite\\b|\\btype\\b|\\bcompose\\b|\\btextbox\\b|\\u8bf7\\u8f93\\u5165|\\u8bf7\\u8f93\\u5165\\u6d88\\u606f|\\u6d88\\u606f|\\u804a\\u5929|\\u56de\\u590d|\\u53d1\\u9001|\\u0412\\u0432\\u0435\\u0434\\u0438\\u0442\\u0435|\\u0441\\u043e\\u043e\\u0431\\u0449\\u0435\\u043d\\u0438\\u0435|\\u041f\\u043e\\u0436\\u0430\\u043b\\u0443\\u0439\\u0441\\u0442\\u0430|\\u043d\\u0430\\u043f\\u0438\\u0448\\u0438\\u0442\\u0435)/i;
  const sendRe = /(^|\\s)(send|\\u53d1\\u9001|\\u53d1\\u9001\\u6d88\\u606f|\\u041e\\u0442\\u043f\\u0440\\u0430\\u0432\\u0438\\u0442\\u044c)(\\s|$)/i;
  const counterRe = /\\d+\\s*\\/\\s*(300|500|1000|2000)/;
  const badAncestorRe = /(login|passport|captcha|verify|checkpoint|search|filter|\\u767b\\u5f55|\\u5bc6\\u7801|\\u641c\\u7d22|\\u67e5\\u627e)/i;

  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 900;
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;

  function rootsFrom(root, roots, seen) {
    if (!root || seen.has(root)) return;
    seen.add(root);
    roots.push(root);
    let elements = [];
    try { elements = Array.from(root.querySelectorAll ? root.querySelectorAll('*') : []); } catch (_) { elements = []; }
    for (const el of elements) {
      if (el.shadowRoot) rootsFrom(el.shadowRoot, roots, seen);
    }
  }

  function allElements() {
    const roots = [];
    rootsFrom(document, roots, new Set());
    const result = [];
    for (const root of roots) {
      try { result.push(...Array.from(root.querySelectorAll('*'))); } catch (_) {}
    }
    return result;
  }

  function matches(el, selector) {
    try { return !!(el && el.matches && el.matches(selector)); } catch (_) { return false; }
  }

  function queryFirst(el, selector) {
    try { return el && el.querySelector ? el.querySelector(selector) : null; } catch (_) { return null; }
  }

  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    try {
      const style = window.getComputedStyle(el);
      if (style.visibility === 'hidden' || style.display === 'none') return false;
      if (Number(style.opacity) === 0) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 2 && rect.height > 2 && rect.bottom > 0 && rect.right > 0
        && rect.top < viewportHeight && rect.left < viewportWidth;
    } catch (_) {
      return false;
    }
  }

  function textOf(el) {
    try {
      return [
        el.innerText,
        el.textContent,
        el.value,
        el.getAttribute && el.getAttribute('placeholder'),
        el.getAttribute && el.getAttribute('aria-label'),
        el.getAttribute && el.getAttribute('title'),
        el.getAttribute && el.getAttribute('name')
      ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
    } catch (_) {
      return '';
    }
  }

  function classText(el) {
    try {
      return [
        el.className && typeof el.className === 'string' ? el.className : '',
        el.id || '',
        el.getAttribute && el.getAttribute('data-spm') || '',
        el.getAttribute && el.getAttribute('name') || ''
      ].join(' ');
    } catch (_) {
      return '';
    }
  }

  function selectorPath(el) {
    try {
      const parts = [];
      let cur = el;
      for (let depth = 0; cur && cur.nodeType === 1 && depth < 7; depth += 1) {
        let part = cur.tagName.toLowerCase();
        if (cur.id) {
          part += '#' + CSS.escape(cur.id);
          parts.unshift(part);
          break;
        }
        if (cur.classList && cur.classList.length) {
          part += '.' + Array.from(cur.classList).slice(0, 3).map((name) => CSS.escape(name)).join('.');
        }
        const parent = cur.parentElement;
        if (parent) {
          const siblings = Array.from(parent.children).filter((item) => item.tagName === cur.tagName);
          if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
        }
        parts.unshift(part);
        cur = parent;
      }
      return parts.join('>') || (el.tagName ? el.tagName.toLowerCase() : 'unknown');
    } catch (_) {
      return el && el.tagName ? el.tagName.toLowerCase() : 'unknown';
    }
  }

  function isEditable(el) {
    if (!el) return false;
    const tag = el.tagName ? el.tagName.toLowerCase() : '';
    const type = (el.getAttribute && (el.getAttribute('type') || '') || '').toLowerCase();
    if (tag === 'textarea') return true;
    if (tag === 'input' && !['hidden', 'button', 'submit', 'checkbox', 'radio', 'file', 'image', 'reset', 'password', 'search'].includes(type)) return true;
    if (el.isContentEditable) return true;
    const ce = (el.getAttribute && (el.getAttribute('contenteditable') || '') || '').toLowerCase();
    if (ce === 'true' || ce === 'plaintext-only') return true;
    if ((el.getAttribute && (el.getAttribute('role') || '') || '').toLowerCase() === 'textbox') return true;
    return /prosemirror|ql-editor|drafteditor|editor|composer|sendbox|textarea|textbox|rich/i.test(classText(el));
  }

  function targetFor(el) {
    if (!el) return null;
    if (matches(el, editableSelector) && isEditable(el)) return el;
    const direct = queryFirst(el, 'textarea,input,[role="textbox"],[contenteditable]:not([contenteditable="false"]),.ProseMirror,.ql-editor,.public-DraftEditor-content');
    if (direct && isEditable(direct)) return direct;
    return isEditable(el) ? el : null;
  }

  function enabled(el) {
    if (!el) return false;
    return !el.disabled && !el.readOnly && (!el.getAttribute || el.getAttribute('aria-disabled') !== 'true');
  }

  function attr(el, name) {
    try { return el.getAttribute ? (el.getAttribute(name) || '') : ''; } catch (_) { return ''; }
  }

  function ancestorText(el) {
    const values = [];
    let cur = el;
    for (let depth = 0; cur && depth < 4; depth += 1, cur = cur.parentElement) {
      values.push(classText(cur), attr(cur, 'aria-label'), attr(cur, 'title'));
    }
    return values.join(' ');
  }

  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: rect.x, y: rect.y, width: rect.width, height: rect.height,
      top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right
    };
  }

  document.querySelectorAll('[' + mark + '],[' + targetMark + ']').forEach((el) => {
    el.removeAttribute(mark);
    el.removeAttribute(targetMark);
  });

  const elements = allElements();
  const sendButtons = [];
  const counters = [];

  for (const el of elements) {
    if (!visible(el)) continue;
    const text = textOf(el);
    if ((matches(el, 'button,[role="button"],input[type="button"],input[type="submit"],[class*="send"],[class*="Send"]')) && sendRe.test(text) && text.length <= 40) {
      sendButtons.push({ el, rect: el.getBoundingClientRect(), text });
    }
    if (counterRe.test(text) && text.length <= 20) {
      counters.push({ el, rect: el.getBoundingClientRect(), text });
    }
  }

  const seen = new Set();
  const candidates = [];

  function addCandidate(el, source, bonus) {
    const target = targetFor(el);
    if (!target || seen.has(target)) return;
    seen.add(target);

    const boxEl = visible(target) ? target : el;
    const rect = rectPayload(boxEl);
    const candidateId = `codex-chat-input-${Date.now()}-${frameOrdinal}-${candidates.length}`;
    try { target.setAttribute(mark, candidateId); } catch (_) {}

    let distToSend = null;
    for (const button of sendButtons) {
      const dx = (rect.left + rect.width / 2) - (button.rect.left + button.rect.width / 2);
      const dy = (rect.top + rect.height / 2) - (button.rect.top + button.rect.height / 2);
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (distToSend === null || dist < distToSend) distToSend = dist;
    }

    let distToCounter = null;
    for (const counter of counters) {
      const dx = (rect.left + rect.width / 2) - (counter.rect.left + counter.rect.width / 2);
      const dy = (rect.top + rect.height / 2) - (counter.rect.top + counter.rect.height / 2);
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (distToCounter === null || dist < distToCounter) distToCounter = dist;
    }

    const tagName = target.tagName ? target.tagName.toLowerCase() : 'unknown';
    const type = attr(target, 'type').toLowerCase();
    const role = attr(target, 'role');
    const contenteditable = attr(target, 'contenteditable');
    const className = typeof target.className === 'string' ? target.className : '';
    const id = target.id || '';
    const name = attr(target, 'name');
    const placeholder = attr(target, 'placeholder');
    const ariaLabel = attr(target, 'aria-label');
    const innerText = (target.innerText || '').slice(0, 300);
    const textContent = (target.textContent || '').slice(0, 300);
    const value = (target.value || '').slice(0, 300);
    const sourceText = [textOf(el), textOf(target), classText(el), classText(target), ancestorText(target)].join(' ');

    candidates.push({
      candidateId,
      selector: selectorPath(target),
      tagName,
      type,
      role,
      contenteditable,
      placeholder,
      innerText,
      textContent,
      value,
      ariaLabel,
      'aria-label': ariaLabel,
      className,
      id,
      name,
      rect,
      viewport: { width: viewportWidth, height: viewportHeight },
      viewportWidth,
      viewportHeight,
      isVisible: visible(boxEl),
      isEnabled: enabled(target),
      disabled: !!target.disabled,
      readOnly: !!target.readOnly,
      isEditable: isEditable(target),
      source,
      stage,
      index: candidates.length,
      distToSend: distToSend === null ? null : Math.round(distToSend),
      distToCounter: distToCounter === null ? null : Math.round(distToCounter),
      sendButtonsFound: sendButtons.length,
      countersFound: counters.length,
      matchedPrompt: promptRe.test(sourceText),
      badAncestor: badAncestorRe.test(ancestorText(target)),
      scoreBonus: bonus || 0
    });
  }

  for (const el of elements) {
    if (matches(el, likelySelector)) addCandidate(el, 'likely_selector', 0);
  }

  for (const el of elements) {
    const text = textOf(el);
    if (!text || text.length > 500) continue;
    if (!promptRe.test(text) && !/editor|composer|sendbox|textarea|textbox|message/i.test(classText(el))) continue;
    addCandidate(el, 'prompt_or_class_scan', 100);
    let parent = el.parentElement;
    for (let depth = 0; parent && depth < 6; depth += 1, parent = parent.parentElement) {
      if (/editor|composer|sendbox|textarea|textbox|message|chat/i.test(classText(parent))) {
        addCandidate(parent, 'prompt_parent_scan', 120 - depth * 10);
      }
    }
  }

  for (const button of sendButtons) {
    let parent = button.el.parentElement;
    for (let depth = 0; parent && depth < 8; depth += 1, parent = parent.parentElement) {
      try {
        parent.querySelectorAll('textarea,input,[role="textbox"],[contenteditable]:not([contenteditable="false"]),.ProseMirror,.ql-editor,.public-DraftEditor-content')
          .forEach((item) => addCandidate(item, 'send_button_proximity', 200 - depth * 10));
      } catch (_) {}
    }
  }

  return candidates;
}
"""

MARK_TARGET_JS = """
(candidateId) => {
  const mark = 'data-target-input';
  const candidateMark = 'data-codex-chat-input-candidate-id';
  function rootsFrom(root, roots, seen) {
    if (!root || seen.has(root)) return;
    seen.add(root);
    roots.push(root);
    let elements = [];
    try { elements = Array.from(root.querySelectorAll ? root.querySelectorAll('*') : []); } catch (_) { elements = []; }
    for (const el of elements) {
      if (el.shadowRoot) rootsFrom(el.shadowRoot, roots, seen);
    }
  }
  function allElements() {
    const roots = [];
    rootsFrom(document, roots, new Set());
    const result = [];
    for (const root of roots) {
      try { result.push(...Array.from(root.querySelectorAll('*'))); } catch (_) {}
    }
    return result;
  }
  const elements = allElements();
  for (const el of elements) el.removeAttribute(mark);
  const target = elements.find((el) => el.getAttribute && el.getAttribute(candidateMark) === candidateId);
  if (!target) return false;
  target.setAttribute(mark, 'true');
  try { target.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch (_) {}
  try { target.focus(); } catch (_) {}
  return true;
}
"""

MARK_TARGET_BY_INDEX_JS = """
(index) => {
  document.querySelectorAll('[data-target-input]').forEach((el) => el.removeAttribute('data-target-input'));
  const editableSelector = [
    'textarea',
    'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="password"]):not([type="search"])',
    '[role="textbox"]',
    '[contenteditable]:not([contenteditable="false"])',
    '.ProseMirror',
    '.ql-editor',
    '.public-DraftEditor-content',
    '[class*="editor"]',
    '[class*="Editor"]',
    '[class*="composer"]',
    '[class*="Composer"]',
    '[class*="sendbox"]',
    '[class*="SendBox"]'
  ].join(',');
  const targets = Array.from(document.querySelectorAll(editableSelector));
  const target = targets[index] || targets[0];
  if (!target) return false;
  target.setAttribute('data-target-input', 'true');
  try { target.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch (_) {}
  try { target.focus(); } catch (_) {}
  return true;
}
"""

CLICK_CHAT_AREA_JS = """
() => {
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 900;
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;
  const badClickRe = /(send|button|submit|login|password|captcha|search|upload|file|\\u53d1\\u9001|\\u767b\\u5f55|\\u5bc6\\u7801|\\u641c\\u7d22|\\u4e0a\\u4f20)/i;
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 2 && rect.height > 2 && rect.bottom > 0 && rect.right > 0 && rect.top < viewportHeight && rect.left < viewportWidth;
  }
  function textOf(el) {
    return [
      el.innerText, el.textContent, el.value,
      el.getAttribute && el.getAttribute('aria-label'),
      el.getAttribute && el.getAttribute('title'),
      el.className, el.id
    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }
  function safeTarget(el) {
    let cur = el;
    for (let depth = 0; cur && depth < 4; depth += 1, cur = cur.parentElement) {
      if (!visible(cur)) continue;
      if (cur.matches && cur.matches('button,a,[role="button"],input[type="button"],input[type="submit"]')) continue;
      if (badClickRe.test(textOf(cur))) continue;
      return cur;
    }
    return document.body;
  }
  const points = [
    [viewportWidth * 0.50, viewportHeight - 90],
    [viewportWidth * 0.45, viewportHeight - 130],
    [viewportWidth * 0.60, viewportHeight - 130],
    [viewportWidth * 0.50, viewportHeight * 0.72]
  ];
  for (const [x, y] of points) {
    const el = document.elementFromPoint(Math.max(1, x), Math.max(1, y));
    const target = safeTarget(el);
    if (!target) continue;
    try {
      target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, clientX: x, clientY: y }));
      target.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, clientX: x, clientY: y }));
      target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: x, clientY: y }));
      if (target.focus) target.focus();
      return true;
    } catch (_) {}
  }
  return false;
}
"""

CLOSE_COMMON_POPUPS_JS = """
() => {
  const closeTextRe = /^(x|\\u00d7|close|ok|got it|not now|later|cancel|\\u5173\\u95ed|\\u53d6\\u6d88|\\u6211\\u77e5\\u9053\\u4e86|\\u77e5\\u9053\\u4e86|\\u6682\\u4e0d|\\u4ee5\\u540e\\u518d\\u8bf4)$/i;
  const overlayRe = /(modal|popup|dialog|mask|overlay|notice|guide|tooltip)/i;
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 4 && rect.height > 4 && rect.bottom > 0 && rect.right > 0
      && rect.top < window.innerHeight && rect.left < window.innerWidth;
  }
  function textOf(el) {
    return [
      el.innerText, el.textContent, el.value,
      el.getAttribute && el.getAttribute('aria-label'),
      el.getAttribute && el.getAttribute('title')
    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }
  function hasOverlayAncestor(el) {
    let cur = el;
    for (let depth = 0; cur && depth < 5; depth += 1, cur = cur.parentElement) {
      const marker = [cur.className || '', cur.id || '', cur.getAttribute && cur.getAttribute('role') || ''].join(' ');
      if (overlayRe.test(marker)) return true;
    }
    return false;
  }
  let clicked = 0;
  const selector = 'button,[role="button"],a,input[type="button"],[aria-label],[title],[class*="close"],[class*="Close"]';
  for (const el of Array.from(document.querySelectorAll(selector))) {
    if (clicked >= 3 || !visible(el)) continue;
    const text = textOf(el);
    if (!text || text.length > 30) continue;
    if (!closeTextRe.test(text) && !/close/i.test(String(el.className || ''))) continue;
    if (!hasOverlayAncestor(el) && !/close/i.test(String(el.className || ''))) continue;
    try {
      el.click();
      clicked += 1;
    } catch (_) {}
  }
  return clicked;
}
"""


@dataclass
class ChatInputTarget:
    frame_or_page: Page | Frame
    locator: Locator
    selector: str
    input_type: str
    is_iframe: bool
    frame_url: str | None = None


class ChatInputDetector:
    def __init__(
        self,
        *,
        diagnostics_enabled: bool = True,
        diagnostics_dir: Path | str = DIAGNOSTICS_DIR,
    ) -> None:
        self._diagnostics_enabled = diagnostics_enabled
        self._diagnostics_dir = Path(diagnostics_dir)

    async def find_input(self, page: Page) -> ChatInputTarget:
        print("[TRACE] ChatInputDetector reached", flush=True)
        try:
            return await asyncio.wait_for(self._find_input_internal(page), timeout=20.0)
        except asyncio.TimeoutError:
            await self._save_timeout_diagnostics(page)
            print("[1688_CHAT_INPUT] selected_candidate=none", flush=True)
            print(f"[1688_CHAT_INPUT] diagnostics_path={self._diagnostics_dir}", flush=True)
            print("[1688_CHAT_INPUT] manual_required=true", flush=True)
            raise ChatInputNotFoundError("Could not detect 1688 chat input within 20 seconds")

    async def _find_input_internal(self, page: Page) -> ChatInputTarget:
        # Wait for settling
        await self._settle_page(page)
        await self._close_common_popups(page)

        try:
            pages = list(page.context.pages)
            if not pages:
                pages = [page]
        except Exception:
            pages = [page]

        print(f"[1688_CHAT_INPUT] pages_count={len(pages)}", flush=True)

        # 2. For every page, inspect page.url, page.title, page.frames
        all_contexts = []
        for p in pages:
            try:
                p_url = getattr(p, "url", "") or ""
                p_title = ""
                try:
                    p_title = await p.title()
                except Exception:
                    p_title = "unknown"

                frames = list(getattr(p, "frames", []) or [])
                main_frame = getattr(p, "main_frame", None)

                print(f"[1688_CHAT_INPUT] page_url={p_url}", flush=True)
                print(f"[1688_CHAT_INPUT] frames_count={len(frames)}", flush=True)

                # Main page
                all_contexts.append((p, False, None, p_url, p_title))

                # Frames
                for frame in frames:
                    if frame is p or frame is main_frame:
                        continue
                    frame_url = getattr(frame, "url", None)
                    all_contexts.append((frame, True, frame_url, p_url, p_title))
            except Exception:
                pass

        before_screenshot = None
        after_click_screenshot = None
        html_snapshot = None
        if self._diagnostics_enabled:
            before_screenshot = await self._capture_screenshot(page, BEFORE_SCREENSHOT_PATH)
            html_snapshot = await self._capture_html_snapshot(page, HTML_SNAPSHOT_PATH)

        # 3. Gather candidates from all context pages and frames
        candidates: list[dict[str, Any]] = []
        before_candidates = await self._gather_candidates_from_contexts(all_contexts, stage="before_panel_click")
        candidates.extend(before_candidates)

        # Try clicking chat panel to expand/activate
        await self._click_chat_panel(page)
        await self._safe_wait(page, 700)

        if self._diagnostics_enabled:
            after_click_screenshot = await self._capture_screenshot(page, AFTER_CLICK_SCREENSHOT_PATH)

        after_candidates = await self._gather_candidates_from_contexts(all_contexts, stage="after_panel_click")
        candidates.extend(after_candidates)

        print(f"[1688_CHAT_INPUT] candidates_count={len(candidates)}", flush=True)

        ranked = rank_chat_input_candidates(candidates)
        best = next((candidate for candidate in ranked if candidate.get("isAccepted")), None)

        if self._diagnostics_enabled or best is None:
            await self._save_diagnostics_new(
                pages=pages,
                ranked_candidates=ranked,
                status="success" if best else "failure",
                reason=None if best else "Could not reliably detect 1688 chat input field",
            )

        self._log_candidates(ranked)

        if best is None:
            print("[1688_CHAT_INPUT] selected_candidate=none", flush=True)
            print(f"[1688_CHAT_INPUT] diagnostics_path={self._diagnostics_dir}", flush=True)
            print("[1688_CHAT_INPUT] manual_required=true", flush=True)
            raise ChatInputNotFoundError("Could not reliably detect 1688 chat input field")

        context = best.get("context")
        if context is None:
            print("[1688_CHAT_INPUT] selected_candidate=none", flush=True)
            print(f"[1688_CHAT_INPUT] diagnostics_path={self._diagnostics_dir}", flush=True)
            print("[1688_CHAT_INPUT] manual_required=true", flush=True)
            raise ChatInputNotFoundError("Best input candidate is missing browser context")

        marked = await self._mark_target(context, best)
        if not marked:
            print("[1688_CHAT_INPUT] selected_candidate=none", flush=True)
            print(f"[1688_CHAT_INPUT] diagnostics_path={self._diagnostics_dir}", flush=True)
            print("[1688_CHAT_INPUT] manual_required=true", flush=True)
            raise ChatInputNotFoundError("Best input candidate could not be marked safely")

        locator = context.locator(f"[{TARGET_ATTR}='true']").last
        input_type = self._input_type(best)
        
        selected_cand_summary = self._candidate_log_summary(best, input_type)
        print(f"[1688_CHAT_INPUT] selected_candidate={selected_cand_summary}", flush=True)

        logger.info(
            "chat_input.selector_found selector=%s input_type=%s is_iframe=%s score=%s frame_url=%s",
            best.get("selector"),
            input_type,
            best.get("is_iframe"),
            best.get("score"),
            best.get("frame_url"),
            extra={
                "event": "chat_input.selector_found",
                "selector": best.get("selector"),
                "input_type": input_type,
                "is_iframe": best.get("is_iframe"),
                "frame_url": best.get("frame_url"),
                "score": best.get("score"),
                "score_reasons": best.get("scoreReasons"),
            },
        )
        return ChatInputTarget(
            frame_or_page=context,
            locator=locator,
            selector=str(best.get("selector") or f"[{TARGET_ATTR}='true']"),
            input_type=input_type,
            is_iframe=bool(best.get("is_iframe")),
            frame_url=best.get("frame_url"),
        )

    async def _gather_candidates_from_contexts(
        self,
        all_contexts: list[tuple[Any, bool, str | None, str, str]],
        stage: str,
    ) -> list[dict[str, Any]]:
        all_candidates: list[dict[str, Any]] = []
        for frame_index, (context, is_iframe, frame_url, parent_url, parent_title) in enumerate(all_contexts):
            try:
                raw_candidates = await context.evaluate(
                    GATHER_CANDIDATES_JS,
                    {"stage": stage, "frameOrdinal": frame_index},
                )
            except Exception as exc:
                logger.debug("chat_input.gather_failed frame_url=%s error=%s", frame_url, exc)
                continue

            if not isinstance(raw_candidates, list):
                continue
            for candidate in raw_candidates:
                if not isinstance(candidate, dict):
                    continue
                candidate["context"] = context
                candidate["is_iframe"] = is_iframe
                candidate["frame_url"] = frame_url
                candidate["frameIndex"] = frame_index
                candidate["stage"] = candidate.get("stage") or stage
                candidate["parent_url"] = parent_url
                candidate["parent_title"] = parent_title
                all_candidates.append(candidate)
        return all_candidates

    def _get_contexts(self, page: Page) -> list[tuple[Any, bool, str | None]]:
        contexts: list[tuple[Any, bool, str | None]] = []
        try:
            pages = list(page.context.pages)
            if not pages:
                pages = [page]
        except Exception:
            pages = [page]

        for p in pages:
            contexts.append((p, False, None))
            try:
                frames = list(getattr(p, "frames", []) or [])
                main_frame = getattr(p, "main_frame", None)
            except Exception:
                continue

            for frame in frames:
                if frame is p or frame is main_frame:
                    continue
                contexts.append((frame, True, getattr(frame, "url", None)))
        return contexts

    async def _settle_page(self, page: Page) -> None:
        for state, timeout in (("domcontentloaded", 8000), ("networkidle", 3500)):
            try:
                await page.wait_for_load_state(state, timeout=timeout)
            except Exception:
                pass
        await self._safe_wait(page, 1500)  # Wait at least 1.5 seconds for stabilization

    async def _close_common_popups(self, page: Page) -> None:
        for context, _, _ in self._get_contexts(page):
            try:
                clicked = await context.evaluate(CLOSE_COMMON_POPUPS_JS)
                if clicked:
                    await self._safe_wait(page, 250)
            except Exception:
                continue

    async def _click_chat_panel(self, page: Page) -> None:
        for context, _, _ in self._get_contexts(page):
            try:
                clicked = await context.evaluate(CLICK_CHAT_AREA_JS)
                if clicked:
                    return
            except Exception:
                continue
        try:
            await page.locator("body").click(position={"x": 20, "y": 20}, timeout=1000)
        except Exception:
            pass

    async def _mark_target(self, context: Any, candidate: dict[str, Any]) -> bool:
        candidate_id = candidate.get("candidateId")
        if candidate_id:
            try:
                return bool(await context.evaluate(MARK_TARGET_JS, candidate_id))
            except Exception as exc:
                logger.debug("chat_input.mark_by_id_failed selector=%s error=%s", candidate.get("selector"), exc)

        try:
            marked = await context.evaluate(MARK_TARGET_BY_INDEX_JS, int(candidate.get("index") or 0))
            if marked:
                return True
        except Exception as exc:
            logger.debug("chat_input.mark_by_index_failed selector=%s error=%s", candidate.get("selector"), exc)

        selector = candidate.get("selector")
        if not selector:
            return False
        try:
            locator = context.locator(selector).first
            if await locator.count() == 0:
                return False
            await locator.evaluate(f"el => el.setAttribute('{TARGET_ATTR}', 'true')")
            return True
        except Exception as exc:
            logger.debug("chat_input.mark_by_selector_failed selector=%s error=%s", selector, exc)
            return False

    def _input_type(self, candidate: dict[str, Any]) -> str:
        tag_name = str(candidate.get("tagName") or "unknown").lower()
        contenteditable = str(candidate.get("contenteditable") or "").lower()
        role = str(candidate.get("role") or "").lower()
        class_name = str(candidate.get("className") or "").lower()
        if contenteditable in {"true", "plaintext-only"}:
            return "contenteditable"
        if role == "textbox":
            return "role_textbox"
        if "prosemirror" in class_name:
            return "prosemirror"
        if "ql-editor" in class_name or "quill" in class_name:
            return "quill"
        if "drafteditor" in class_name:
            return "draftjs"
        return tag_name

    async def _capture_screenshot(self, page: Page, path: Path) -> str | None:
        try:
            self._diagnostics_dir.mkdir(parents=True, exist_ok=True)
            resolved = self._diagnostics_dir / path.name
            result = page.screenshot(path=str(resolved), full_page=True)
            if inspect.isawaitable(result):
                await result
            return str(resolved)
        except Exception as exc:
            logger.debug("chat_input.screenshot_failed path=%s error=%s", path, exc)
            return None

    async def _capture_html_snapshot(self, page: Page, path: Path) -> str | None:
        try:
            self._diagnostics_dir.mkdir(parents=True, exist_ok=True)
            resolved = self._diagnostics_dir / path.name
            content_call = page.content()
            html = await content_call if inspect.isawaitable(content_call) else content_call
            if not isinstance(html, str):
                return None
            resolved.write_text(html, encoding="utf-8", errors="ignore")
            return str(resolved)
        except Exception as exc:
            logger.debug("chat_input.html_snapshot_failed path=%s error=%s", path, exc)
            return None

    async def _save_diagnostics_new(
        self,
        *,
        pages: list[Page],
        ranked_candidates: list[dict[str, Any]],
        status: str,
        reason: str | None,
    ) -> None:
        try:
            self._diagnostics_dir.mkdir(parents=True, exist_ok=True)
            
            page_urls = [getattr(p, "url", "") for p in pages]
            page_titles = []
            for p in pages:
                try:
                    page_titles.append(await p.title())
                except Exception:
                    page_titles.append("unknown")
                    
            frames_list = []
            for p in pages:
                try:
                    for f in p.frames:
                        frames_list.append(getattr(f, "url", ""))
                except Exception:
                    pass

            reasons = {}
            for candidate in ranked_candidates:
                sel = candidate.get("selector") or "unknown"
                reasons[sel] = {
                    "score": candidate.get("score"),
                    "isAccepted": candidate.get("isAccepted"),
                    "rejectionReasons": candidate.get("rejectionReasons"),
                    "scoreReasons": candidate.get("scoreReasons"),
                }

            payload = {
                "saved_at": int(time.time()),
                "status": status,
                "reason": reason,
                "current_page_urls": page_urls,
                "page_titles": page_titles,
                "frames_list": frames_list,
                "candidate_count": len(ranked_candidates),
                "selected_candidate": self._serializable_candidate(ranked_candidates[0]) if (ranked_candidates and ranked_candidates[0].get("isAccepted")) else "none",
                "reason_why_each_candidate_failed": reasons,
                "candidates": [self._serializable_candidate(candidate) for candidate in ranked_candidates],
            }
            
            (self._diagnostics_dir / "input_candidates.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            page_frames_payload = {
                "saved_at": payload["saved_at"],
                "pages_count": len(pages),
                "pages": [
                    {
                        "url": getattr(p, "url", ""),
                        "title": page_titles[index] if index < len(page_titles) else "unknown",
                        "frames_count": len(list(getattr(p, "frames", []) or [])),
                        "frames": [
                            getattr(frame, "url", "")
                            for frame in list(getattr(p, "frames", []) or [])
                        ],
                    }
                    for index, p in enumerate(pages)
                ],
            }
            (self._diagnostics_dir / "page_urls_and_frames.json").write_text(
                json.dumps(page_frames_payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            selected = next((candidate for candidate in ranked_candidates if candidate.get("isAccepted")), None)
            if selected is not None:
                (self._diagnostics_dir / "selected_candidate.json").write_text(
                    json.dumps(self._serializable_candidate(selected), ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
            (self._diagnostics_dir / "failure_reason.txt").write_text(
                reason or status,
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("chat_input.diagnostics_write_failed error=%s", exc)

    async def _save_timeout_diagnostics(self, page: Page) -> None:
        if not self._diagnostics_enabled:
            return
        try:
            pages = list(page.context.pages)
            if not pages:
                pages = [page]
        except Exception:
            pages = [page]
        await self._capture_screenshot(page, BEFORE_SCREENSHOT_PATH)
        await self._save_diagnostics_new(
            pages=pages,
            ranked_candidates=[],
            status="failure",
            reason="Timed out while detecting 1688 chat input field",
        )

    def _serializable_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        rect = candidate.get("rect") or {}
        bbox = {
            "x": rect.get("x"),
            "y": rect.get("y"),
            "width": rect.get("width"),
            "height": rect.get("height"),
            "top": rect.get("top"),
            "bottom": rect.get("bottom"),
            "left": rect.get("left"),
            "right": rect.get("right"),
        }
        
        reject_reasons = candidate.get("rejectionReasons") or []
        reject_reason = ", ".join(reject_reasons) if reject_reasons else ""
        
        return {
            "selector": candidate.get("selector"),
            "page_url": candidate.get("parent_url") or "",
            "frame_url": candidate.get("frame_url") or "",
            "tagName": candidate.get("tagName"),
            "className": candidate.get("className"),
            "id": candidate.get("id"),
            "placeholder": candidate.get("placeholder"),
            "role": candidate.get("role"),
            "contenteditable": candidate.get("contenteditable"),
            "is_visible": bool(candidate.get("isVisible", True)),
            "is_enabled": bool(candidate.get("isEnabled", True)),
            "bounding_box": bbox,
            "score": candidate.get("score", 0),
            "reject_reason": reject_reason,
            "fill_error": candidate.get("fill_error") or ""
        }

    async def _safe_title(self, page: Page) -> str:
        try:
            title_call = page.title()
            title = await title_call if inspect.isawaitable(title_call) else title_call
            return str(title)
        except Exception:
            return "unknown"

    def _iframe_urls(self, page: Page) -> list[str]:
        urls: list[str] = []
        try:
            frames = list(getattr(page, "frames", []) or [])
            main_frame = getattr(page, "main_frame", None)
        except Exception:
            return urls
        for frame in frames:
            if frame is page or frame is main_frame:
                continue
            url = getattr(frame, "url", None)
            if url:
                urls.append(str(url))
        return urls

    async def _safe_wait(self, page: Page, timeout_ms: int) -> None:
        try:
            wait = page.wait_for_timeout(timeout_ms)
            if inspect.isawaitable(wait):
                await wait
        except Exception:
            pass

    def _log_candidates(self, ranked_candidates: list[dict[str, Any]]) -> None:
        logger.info("chat_input.candidate_count=%s", len(ranked_candidates))
        for candidate in ranked_candidates[:15]:
            logger.debug(
                "chat_input.candidate selector=%s tag=%s role=%s contenteditable=%s visible=%s enabled=%s "
                "score=%s accepted=%s rejections=%s frame_url=%s",
                candidate.get("selector"),
                candidate.get("tagName"),
                candidate.get("role"),
                candidate.get("contenteditable"),
                candidate.get("isVisible"),
                candidate.get("isEnabled"),
                candidate.get("score"),
                candidate.get("isAccepted"),
                candidate.get("rejectionReasons"),
                candidate.get("frame_url"),
            )

    def _candidate_log_summary(self, candidate: dict[str, Any], input_type: str) -> str:
        rect = candidate.get("rect") if isinstance(candidate.get("rect"), dict) else {}
        return (
            f"selector={candidate.get('selector')!r} "
            f"type={input_type} "
            f"score={candidate.get('score')} "
            f"tag={candidate.get('tagName')} "
            f"role={candidate.get('role') or ''!r} "
            f"contenteditable={candidate.get('contenteditable') or ''!r} "
            f"frame_url={candidate.get('frame_url') or ''!r} "
            f"box=({rect.get('left')},{rect.get('top')},{rect.get('width')}x{rect.get('height')})"
        )
