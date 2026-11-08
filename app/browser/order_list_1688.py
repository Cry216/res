"""UC read-only scanner for the 1688 buyer order list ("Ожидает оплаты").

The production page renders ENTIRELY inside shadow roots (prod probe: 910
shadow roots for custom elements like buyer-workbench, light DOM empty, the
only iframe is the service xdomain-storage frame).  page_source / innerText /
By.TAG_NAME therefore see nothing, so every read here goes through the deep
traversal helpers: deep_text (all rendered text) and deep_html (document +
each shadowRoot serialized as <template data-shadow-root> + same-origin
iframes), plus deep_find_rows / deep_click_by_text for shadow-safe search and
JS el.click().

Flow: open page -> login check over deep_text -> if deep_text already carries
unpaid rows the tab click is skipped (tab_click=already_loaded), otherwise the
"pending payment" tab is deep-clicked by visible text -> wait for unpaid-row
markers in deep_text (ORDER_SCAN_RENDER_WAIT_SECONDS) -> deep_html -> row
parser.  Chat links are taken from the supplier-cell hrefs (def_cbu_web_im /
touid= / memberId=); rows without an href get a bounded click fallback that
opens the chat tab, reads its URL and closes it again.  It never touches the
composer or any send path.  Browser lifecycle, profile identity and headless
choices are reused from app/browser/hello_1688.py exactly like the read-only
reply check.  The caller (order automsg service) already holds the heavy-job
guard; the profile lock is re-acquired re-entrantly inside the same asyncio
task.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.order_flags import (
    ORDER_1688_BUYER_ORDER_LIST_URL,
    get_order_scan_render_wait_seconds,
)
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.order_list_parser import parse_order_list_html
from app.services.security.sanitizer import sanitize_error

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_LIST_DIAGNOSTICS_DIR = ROOT_DIR / "data" / "diagnostics" / "order_list"

DEFAULT_ORDER_LIST_OPEN_TIMEOUT_SECONDS = 60.0
_DEEP_POLL_INTERVAL_SECONDS = 0.5
_DEEP_TEXT_READY_MIN_LENGTH = 200

# Unpaid ROW status markers.  Deliberately NOT the tab labels: "Ожидает
# оплаты" / "等待付款" / "Awaiting payment" sit in the shadow tab bar on every
# tab (delivery included), so readiness requires the per-row status word.
_UNPAID_ROW_MARKERS = (
    "等待买家付款",
    "Waiting for buyer payment",
    "Не оплачено",
    "Неоплачено",  # RU locale renders the unpaid status as one word
)

# After the first marker the list may still be loading rows lazily; poll up
# to this many extra times (while the text keeps growing) and never spend
# more than this many extra seconds settling.
_MARKER_SETTLE_EXTRA_POLLS = 2
_MARKER_SETTLE_MAX_SECONDS = 3.0

# The buyer-order-list SPA ignores tradeStatus=waitbuyerpay on a cold open and
# lands on the delivery tab, so the scanner must CLICK the "pending payment"
# status tab before waiting for rows.  The tab is matched by TEXT across
# locales (containment, so a trailing counter digit like "Ожидает оплаты 7"
# still matches) — never by DOM position.
_PENDING_PAYMENT_TAB_LABELS = (
    "Ожидает оплаты",
    "等待付款",
    "待付款",
    "Awaiting payment",
)
_TAB_FIND_WAIT_SECONDS = 10.0

# Click fallback for rows whose supplier cell carries no chat href.
_CHAT_FALLBACK_CLICK_WAIT_SECONDS = 6.0
_CHAT_FALLBACK_TOTAL_BUDGET_SECONDS = 24.0
_CHAT_FALLBACK_POLL_INTERVAL_SECONDS = 0.3


# --- Deep DOM scripts --------------------------------------------------------
#
# All four scripts walk document + every open shadowRoot recursively (depth
# capped at 20) + same-origin iframes, skipping the xdomain-storage service
# frame.  Markers in the first comment line let fake drivers dispatch.

_DEEP_TEXT_SCRIPT = r"""/* deep-text-v1 */
return (function () {
  var SKIP = {SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1};
  var pieces = [];
  var shadowCount = 0;
  var frameCount = 0;
  function textOf(root) {
    var out = [];
    function visit(node) {
      for (var child = node.firstChild; child; child = child.nextSibling) {
        if (child.nodeType === 3) {
          out.push(child.nodeValue || '');
        } else if (child.nodeType === 1) {
          if (SKIP[child.tagName]) continue;
          visit(child);
        }
      }
    }
    try { visit(root); } catch (e) {}
    return out.join(' ');
  }
  function walk(root, depth) {
    if (!root || depth > 20) return;
    var els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var tag = '';
      try { tag = el.tagName; } catch (e) { continue; }
      if (tag === 'IFRAME') {
        var src = '';
        try { src = el.getAttribute('src') || ''; } catch (e) {}
        if (src && src.indexOf('xdomain-storage') !== -1) continue;
        try {
          var doc = el.contentDocument;
          if (doc && doc.body) {
            frameCount++;
            pieces.push(textOf(doc.body));
            walk(doc, depth + 1);
          }
        } catch (e) {}
        continue;
      }
      if (SKIP[tag]) continue;
      var sr = null;
      try { sr = el.shadowRoot; } catch (e) {}
      if (sr) {
        shadowCount++;
        pieces.push(textOf(sr));
        walk(sr, depth + 1);
      }
    }
  }
  try { if (document.body) pieces.push(textOf(document.body)); } catch (e) {}
  walk(document, 0);
  return {text: pieces.join('\n'), shadow_root_count: shadowCount, iframe_count: frameCount};
})()
"""

_DEEP_HTML_SCRIPT = r"""/* deep-html-v1 */
return (function () {
  var parts = [];
  var shadowCount = 0;
  var frameCount = 0;
  function walk(root, depth) {
    if (!root || depth > 20) return;
    var els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var tag = '';
      try { tag = el.tagName; } catch (e) { continue; }
      if (tag === 'IFRAME') {
        var src = '';
        try { src = el.getAttribute('src') || ''; } catch (e) {}
        if (src && src.indexOf('xdomain-storage') !== -1) continue;
        try {
          var doc = el.contentDocument;
          if (doc && doc.documentElement) {
            frameCount++;
            parts.push('<!--IFRAME src="' + String(src) + '"-->');
            parts.push(doc.documentElement.outerHTML);
            walk(doc, depth + 1);
          }
        } catch (e) {}
        continue;
      }
      var sr = null;
      try { sr = el.shadowRoot; } catch (e) {}
      if (sr) {
        shadowCount++;
        var hostTag = '';
        try { hostTag = String(el.tagName || '').toLowerCase(); } catch (e) {}
        parts.push('<template data-shadow-root="' + hostTag + '">');
        try { parts.push(sr.innerHTML); } catch (e) {}
        parts.push('</template>');
        walk(sr, depth + 1);
      }
    }
  }
  try { parts.push(document.documentElement.outerHTML); } catch (e) {}
  walk(document, 0);
  return {html: parts.join('\n'), shadow_root_count: shadowCount, iframe_count: frameCount};
})()
"""

_DEEP_FIND_SCRIPT = r"""/* deep-find-v1 */
return (function () {
  var needle = String(arguments[0] == null ? '' : arguments[0]).trim().toLowerCase();
  var limit = Math.max(1, Math.min(200, Number(arguments[1]) || 20));
  var SKIP = {SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1};
  var hits = [];
  function consider(el) {
    var text = '';
    try { text = String(el.textContent || '').replace(/\s+/g, ' ').trim(); } catch (e) { return; }
    if (!text) return;
    if (needle && text.toLowerCase().indexOf(needle) === -1) return;
    var tag = '';
    var cls = '';
    try { tag = String(el.tagName || '').toLowerCase(); } catch (e) {}
    try { cls = String((el.getAttribute && el.getAttribute('class')) || ''); } catch (e) {}
    hits.push({tag: tag, cls: cls, text: text.slice(0, 160), len: text.length});
  }
  function walk(root, depth) {
    if (!root || depth > 20) return;
    var els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var tag = '';
      try { tag = el.tagName; } catch (e) { continue; }
      if (tag === 'IFRAME') {
        var src = '';
        try { src = el.getAttribute('src') || ''; } catch (e) {}
        if (src && src.indexOf('xdomain-storage') !== -1) continue;
        try { var doc = el.contentDocument; if (doc) walk(doc, depth + 1); } catch (e) {}
        continue;
      }
      if (SKIP[tag]) continue;
      var sr = null;
      try { sr = el.shadowRoot; } catch (e) {}
      if (sr) walk(sr, depth + 1);
      consider(el);
    }
  }
  walk(document, 0);
  hits.sort(function (a, b) { return a.len - b.len; });
  return hits.slice(0, limit);
})()
"""

_DEEP_CLICK_SCRIPT = r"""/* deep-click-v1 */
return (function () {
  var needle = String(arguments[0] == null ? '' : arguments[0]).trim();
  if (!needle) return {clicked: false, reason: 'empty_needle'};
  var SKIP = {SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1};
  var lower = needle.toLowerCase();
  var candidates = [];
  function consider(el) {
    var text = '';
    try { text = String(el.textContent || '').replace(/\s+/g, ' ').trim(); } catch (e) { return; }
    if (!text) return;
    if (text.toLowerCase().indexOf(lower) === -1) return;
    candidates.push({el: el, len: text.length, text: text.slice(0, 120)});
  }
  function walk(root, depth) {
    if (!root || depth > 20) return;
    var els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var tag = '';
      try { tag = el.tagName; } catch (e) { continue; }
      if (tag === 'IFRAME') {
        var src = '';
        try { src = el.getAttribute('src') || ''; } catch (e) {}
        if (src && src.indexOf('xdomain-storage') !== -1) continue;
        try { var doc = el.contentDocument; if (doc) walk(doc, depth + 1); } catch (e) {}
        continue;
      }
      if (SKIP[tag]) continue;
      var sr = null;
      try { sr = el.shadowRoot; } catch (e) {}
      if (sr) walk(sr, depth + 1);
      consider(el);
    }
  }
  walk(document, 0);
  if (!candidates.length) return {clicked: false, reason: 'not_found'};
  candidates.sort(function (a, b) { return a.len - b.len; });
  var target = candidates[0];
  function looksActive(node) {
    for (var up = 0; node && up < 4; up++) {
      try {
        var selected = node.getAttribute && node.getAttribute('aria-selected');
        if (String(selected || '').toLowerCase() === 'true') return true;
        var cls = String((node.getAttribute && node.getAttribute('class')) || '').toLowerCase();
        if (cls.indexOf('active') !== -1 || cls.indexOf('selected') !== -1 || cls.indexOf('current') !== -1) {
          return true;
        }
      } catch (e) { return false; }
      try { node = node.parentNode; } catch (e) { return false; }
    }
    return false;
  }
  if (looksActive(target.el)) return {clicked: false, reason: 'already_active', text: target.text};
  try { target.el.click(); } catch (e) {
    return {clicked: false, reason: 'click_failed', text: target.text};
  }
  return {clicked: true, text: target.text};
})()
"""


@dataclass(frozen=True, slots=True)
class DeepDomSnapshot:
    """Result of one deep read: rendered text / serialized HTML + counters."""

    text: str = ""
    html: str = ""
    shadow_root_count: int = 0
    iframe_count: int = 0


def _run_deep_script(driver: Any, script: str, *args: Any) -> Any:
    if driver is None:
        return None
    try:
        return driver.execute_script(script, *args)
    except Exception:
        return None


def _script_dict(result: Any) -> dict[str, Any]:
    return dict(result) if isinstance(result, dict) else {}


def _as_count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _deep_text_snapshot(driver: Any) -> DeepDomSnapshot:
    data = _script_dict(_run_deep_script(driver, _DEEP_TEXT_SCRIPT))
    return DeepDomSnapshot(
        text=str(data.get("text") or ""),
        shadow_root_count=_as_count(data.get("shadow_root_count")),
        iframe_count=_as_count(data.get("iframe_count")),
    )


def _deep_html_snapshot(driver: Any) -> DeepDomSnapshot:
    data = _script_dict(_run_deep_script(driver, _DEEP_HTML_SCRIPT))
    return DeepDomSnapshot(
        html=str(data.get("html") or ""),
        shadow_root_count=_as_count(data.get("shadow_root_count")),
        iframe_count=_as_count(data.get("iframe_count")),
    )


def deep_text(driver: Any) -> str:
    """All rendered page text: light DOM + every shadowRoot + same-origin iframes.

    textContent-based (ShadowRoot has no innerText); script/style/noscript/
    template bodies are skipped so bundle strings never fake readiness.
    """

    return _deep_text_snapshot(driver).text


def deep_html(driver: Any) -> str:
    """documentElement.outerHTML + each shadowRoot innerHTML wrapped in
    ``<template data-shadow-root="host">`` + same-origin iframe documents
    prefixed with ``<!--IFRAME src=...-->``.  Every root is visited once, so
    the serialization has no duplicate subtrees."""

    return _deep_html_snapshot(driver).html


def deep_find_rows(driver: Any, needle: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Shadow-safe search: elements whose textContent contains needle,
    shortest text first (item beats container), capped at ``limit``."""

    result = _run_deep_script(driver, _DEEP_FIND_SCRIPT, str(needle or ""), int(limit))
    if not isinstance(result, list):
        return []
    return [dict(item) for item in result if isinstance(item, dict)]


def deep_click_by_text(driver: Any, needle: str) -> dict[str, Any]:
    """Shadow-safe click: JS el.click() on the shortest-text element whose
    textContent contains needle.  Returns the script outcome dict
    (clicked / reason / text); never raises."""

    result = _run_deep_script(driver, _DEEP_CLICK_SCRIPT, str(needle or ""))
    if not isinstance(result, dict):
        return {"clicked": False, "reason": "script_failed"}
    return dict(result)


def _first_unpaid_row_marker(text: str) -> str | None:
    if not text:
        return None
    for marker in _UNPAID_ROW_MARKERS:
        if marker in text:
            return marker
    return None


def _deep_text_shows_unpaid_rows(text: str) -> bool:
    """True only when deep text carries a rendered unpaid-order row status."""

    return _first_unpaid_row_marker(text) is not None


class _DeepTextLoginMessage:
    """Adapter so hello_1688._read_only_login_ui_detected scans deep text."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


@dataclass(frozen=True, slots=True)
class OrderListReadResult:
    success: bool
    html: str = ""
    current_url: str | None = None
    error: str | None = None
    final_result: str = ""
    login_required: bool = False
    browser_profile_busy: bool = False
    browser_started: bool = False
    duration_seconds: float | None = None
    user_data_dir: str = ""
    html_saved_path: str | None = None
    screenshot_saved_path: str | None = None
    resolved_chat_urls: dict[str, str] = field(default_factory=dict)
    shadow_root_count: int = 0
    deep_text_length: int = 0


class UcOrderListScanner:
    """Protocol-compatible scanner: read_order_list(telegram_user_id=...)."""

    def __init__(
        self,
        *,
        open_timeout_seconds: float = DEFAULT_ORDER_LIST_OPEN_TIMEOUT_SECONDS,
        visible_debug: bool | None = None,
    ) -> None:
        self._open_timeout_seconds = float(open_timeout_seconds)
        self._visible_debug = visible_debug

    async def read_order_list(self, *, telegram_user_id: int) -> OrderListReadResult:
        from app.browser.hello_1688 import _browser_profile_dir

        profile_path = str(_browser_profile_dir(telegram_user_id))
        lease = await acquire_1688_browser_profile_lock(
            telegram_user_id=telegram_user_id,
            wait_seconds=0,
        )
        if not lease.acquired:
            logger.info(
                "order_list_scan_profile_busy user_id=%s profile=%s",
                telegram_user_id,
                profile_path,
            )
            return OrderListReadResult(
                success=False,
                final_result="browser_profile_busy",
                error="browser_profile_busy",
                browser_profile_busy=True,
                user_data_dir=profile_path,
            )
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    _sync_read_1688_order_list,
                    profile_path,
                    self._open_timeout_seconds,
                    self._visible_debug,
                ),
                timeout=max(90.0, float(self._open_timeout_seconds) + 30.0),
            )
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning(
                "order_list_scan_timeout user_id=%s profile=%s",
                telegram_user_id,
                profile_path,
            )
            return OrderListReadResult(
                success=False,
                final_result="timeout",
                error="order_list_scan_timeout",
                user_data_dir=profile_path,
            )
        finally:
            lease.release()


def _sync_read_1688_order_list(
    profile_dir: str,
    open_timeout_seconds: float,
    visible_debug_override: bool | None,
) -> OrderListReadResult:
    from app.browser.hello_1688 import (
        _looks_like_auth_url,
        _read_only_browser_should_close,
        _read_only_login_ui_detected,
        _safe_driver_current_url,
        _set_driver_implicit_wait,
        _set_driver_page_load_timeout,
        _start_uc_driver_with_startup_retry,
        _uc_headless_enabled,
        _visible_1688_automation_enabled,
        _visible_1688_log,
    )

    started_monotonic = time.monotonic()
    visible_debug = (
        _visible_1688_automation_enabled()
        if visible_debug_override is None
        else bool(visible_debug_override)
    )
    headless = _uc_headless_enabled(visible_debug)

    def _elapsed() -> float:
        return round(time.monotonic() - started_monotonic, 3)

    startup = _start_uc_driver_with_startup_retry(
        profile_dir,
        headless=headless,
        visible_debug=visible_debug,
        startup_context="order_list_scan",
    )
    if startup.failure is not None:
        _visible_1688_log("order_list_scan_result=browser_start_failed", enabled=visible_debug)
        return OrderListReadResult(
            success=False,
            final_result="browser_start_failed",
            error=startup.failure.error or "browser_start_failed",
            user_data_dir=profile_dir,
            duration_seconds=_elapsed(),
        )

    driver: Any = startup.driver
    browser_started = True
    navigation_error: str | None = None
    should_close = False
    screenshot_saved_path: str | None = None
    try:
        _set_driver_implicit_wait(driver, 0)
        _set_driver_page_load_timeout(driver, max(5.0, float(open_timeout_seconds)))
        try:
            driver.get(ORDER_1688_BUYER_ORDER_LIST_URL)
        except Exception as exc:  # page-load timeout still leaves a usable DOM
            navigation_error = sanitize_error(exc) or exc.__class__.__name__
            _visible_1688_log(f"order_list_scan_navigation_error={navigation_error}", enabled=visible_debug)

        current_url = _safe_driver_current_url(driver)
        if current_url and _looks_like_auth_url(current_url):
            _visible_1688_log("order_list_scan_result=login_required", enabled=visible_debug)
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
            return OrderListReadResult(
                success=False,
                final_result="login_required",
                error="login_required",
                login_required=True,
                browser_started=browser_started,
                current_url=current_url,
                user_data_dir=profile_dir,
                duration_seconds=_elapsed(),
            )

        # Login check over deep text: the login UI is shadow-DOM too, so the
        # light-DOM body text seen by the shared detector is empty on prod.
        deep = _deep_text_snapshot(driver)
        _visible_1688_log(
            f"order_list_scan_deep_dom deep_text_len={len(deep.text)} "
            f"shadow_root_count={deep.shadow_root_count} iframe_count={deep.iframe_count}",
            enabled=visible_debug,
        )
        if _read_only_login_ui_detected(driver, messages=[_DeepTextLoginMessage(deep.text)]):
            _visible_1688_log("order_list_scan_result=login_required", enabled=visible_debug)
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
            return OrderListReadResult(
                success=False,
                final_result="login_required",
                error="login_required",
                login_required=True,
                browser_started=browser_started,
                current_url=_safe_driver_current_url(driver),
                user_data_dir=profile_dir,
                duration_seconds=_elapsed(),
                shadow_root_count=deep.shadow_root_count,
                deep_text_length=len(deep.text),
            )

        # The unpaid tab may already be active (profile restore, reload):
        # deep text then already carries unpaid rows and clicking the active
        # tab again would only reset the SPA.
        if _deep_text_shows_unpaid_rows(deep.text):
            tab_click_status = "already_loaded"
            _log_tab_click("already_loaded", "", visible_debug=visible_debug)
        else:
            tab_click_status = _click_pending_payment_tab(
                driver,
                visible_debug=visible_debug,
                find_timeout_seconds=min(
                    _TAB_FIND_WAIT_SECONDS,
                    max(1.0, float(get_order_scan_render_wait_seconds())),
                ),
            )
            if tab_click_status == "not_found":
                _save_diagnostics_screenshot(driver)
                _dump_diagnostics_html(driver, suffix="tab_not_found")
                try:
                    driver.get(_order_list_fallback_url())
                    _visible_1688_log(
                        "order_list_scan_tab_fallback=reloaded_page1", enabled=visible_debug
                    )
                except Exception as exc:
                    fallback_error = sanitize_error(exc) or exc.__class__.__name__
                    navigation_error = navigation_error or fallback_error
                    _visible_1688_log(
                        f"order_list_scan_tab_fallback_error={fallback_error}",
                        enabled=visible_debug,
                    )
                # One retry on the freshly loaded page: the click stays the
                # primary path, the page-1 navigation is only a reset.
                tab_click_status = _click_pending_payment_tab(
                    driver,
                    visible_debug=visible_debug,
                    find_timeout_seconds=min(
                        _TAB_FIND_WAIT_SECONDS,
                        max(1.0, float(get_order_scan_render_wait_seconds())),
                    ),
                )

        deep, ready_marker = _poll_until_ready(
            driver,
            timeout_seconds=float(get_order_scan_render_wait_seconds()),
            visible_debug=visible_debug,
        )
        current_url = _safe_driver_current_url(driver)
        if (current_url and _looks_like_auth_url(current_url)) or _read_only_login_ui_detected(
            driver, messages=[_DeepTextLoginMessage(deep.text)]
        ):
            _visible_1688_log("order_list_scan_result=login_required", enabled=visible_debug)
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
            return OrderListReadResult(
                success=False,
                final_result="login_required",
                error="login_required",
                login_required=True,
                browser_started=browser_started,
                current_url=current_url,
                user_data_dir=profile_dir,
                duration_seconds=_elapsed(),
                shadow_root_count=deep.shadow_root_count,
                deep_text_length=len(deep.text),
            )

        if not ready_marker or len(deep.text) < _DEEP_TEXT_READY_MIN_LENGTH:
            screenshot_saved_path = _save_diagnostics_screenshot(driver)
            _dump_diagnostics_html(driver, suffix="empty")
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
            return OrderListReadResult(
                success=False,
                final_result="order_list_not_loaded",
                error=navigation_error or "order_list_not_loaded",
                browser_started=browser_started,
                current_url=current_url,
                user_data_dir=profile_dir,
                duration_seconds=_elapsed(),
                screenshot_saved_path=screenshot_saved_path,
                shadow_root_count=deep.shadow_root_count,
                deep_text_length=len(deep.text),
            )

        html_snapshot = _deep_html_snapshot(driver)
        html = html_snapshot.html
        rows = parse_order_list_html(html)
        rows_found = len(rows)
        chat_url_found = sum(1 for row in rows if row.chat_url)
        resolved_chat_urls: dict[str, str] = {}
        missing_chat_needles = [
            (str(row.order_id), str(row.supplier_name or row.shop_name or ""))
            for row in rows
            if not row.chat_url and (row.supplier_name or row.shop_name)
        ]
        if missing_chat_needles:
            resolved_chat_urls = _resolve_missing_chat_urls(
                driver,
                missing_chat_needles,
                visible_debug=visible_debug,
            )
        _visible_1688_log(
            f"order_list_scan_rows rows_found={rows_found} chat_url_found={chat_url_found} "
            f"chat_url_resolved={len(resolved_chat_urls)}",
            enabled=visible_debug,
        )

        success = bool(html.strip())
        if success:
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=True)
            _visible_1688_log(
                f"order_list_scan_result=ok html_chars={len(html)} deep_text_chars={len(deep.text)} "
                f"ready_marker={ready_marker} rows_found={rows_found}",
                enabled=visible_debug,
            )
        else:
            screenshot_saved_path = _save_diagnostics_screenshot(driver)
            _dump_diagnostics_html(driver, suffix="empty")
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
        return OrderListReadResult(
            success=success,
            html=html,
            final_result="ok" if success else "empty_deep_html",
            error=None if success else "empty_deep_html",
            browser_started=browser_started,
            current_url=current_url,
            user_data_dir=profile_dir,
            duration_seconds=_elapsed(),
            screenshot_saved_path=screenshot_saved_path,
            resolved_chat_urls=resolved_chat_urls,
            shadow_root_count=html_snapshot.shadow_root_count or deep.shadow_root_count,
            deep_text_length=len(deep.text),
        )
    except Exception as exc:
        error = sanitize_error(exc) or exc.__class__.__name__
        logger.warning("order_list_scan_failed error=%s", error)
        screenshot_saved_path = _save_diagnostics_screenshot(driver)
        _dump_diagnostics_html(driver, suffix="error")
        should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
        return OrderListReadResult(
            success=False,
            final_result="order_list_scan_failed",
            error=error,
            browser_started=browser_started,
            user_data_dir=profile_dir,
            duration_seconds=_elapsed(),
            screenshot_saved_path=screenshot_saved_path,
        )
    finally:
        if should_close:
            try:
                driver.quit()
            except Exception:
                logger.debug("order_list_scan_driver_quit_failed", exc_info=True)


def _looks_like_chat_landing_url(url: str | None) -> bool:
    """True when a clicked supplier name/icon landed on the 1688 IM page."""

    from app.browser.hello_1688 import is_1688_chat_url

    lowered = str(url or "").lower()
    if not lowered:
        return False
    return bool(is_1688_chat_url(url) or "touid=" in lowered or "def_cbu_web_im" in lowered)


def _resolve_missing_chat_urls(
    driver: Any,
    needles: list[tuple[str, str]],
    *,
    visible_debug: bool,
) -> dict[str, str]:
    """Click fallback for rows whose supplier cell carried no chat href.

    For every (order_id, needle) the supplier name/icon is deep-clicked; a
    chat landing (new tab or same-tab navigation) is then detected, its URL
    read and the tab closed again.  Budget-capped and best-effort: any driver
    hiccup just leaves that order unresolved.
    """

    from app.browser.hello_1688 import _safe_driver_current_url, _visible_1688_log

    resolved: dict[str, str] = {}
    try:
        original_handle = driver.current_window_handle
        base_url = _safe_driver_current_url(driver) or ""
    except Exception:
        return resolved
    budget_end = time.monotonic() + _CHAT_FALLBACK_TOTAL_BUDGET_SECONDS
    for order_id, needle in needles:
        needle = str(needle or "").strip()
        if not needle or time.monotonic() >= budget_end:
            break
        try:
            handles_before = set(driver.window_handles)
        except Exception:
            break
        outcome = deep_click_by_text(driver, needle)
        if not outcome.get("clicked"):
            continue
        chat_url: str | None = None
        deadline = time.monotonic() + _CHAT_FALLBACK_CLICK_WAIT_SECONDS
        while time.monotonic() < deadline and chat_url is None:
            time.sleep(_CHAT_FALLBACK_POLL_INTERVAL_SECONDS)
            try:
                fresh = [h for h in driver.window_handles if h not in handles_before]
            except Exception:
                break
            if fresh:
                try:
                    driver.switch_to.window(fresh[0])
                    url = _safe_driver_current_url(driver) or ""
                    if _looks_like_chat_landing_url(url):
                        chat_url = url
                except Exception:
                    url = ""
                try:
                    driver.close()
                except Exception:
                    logger.debug("order_list_scan_chat_fallback_close_failed", exc_info=True)
                try:
                    driver.switch_to.window(original_handle)
                except Exception:
                    break
                break
            try:
                url = _safe_driver_current_url(driver) or ""
            except Exception:
                url = ""
            if url and url != base_url and _looks_like_chat_landing_url(url):
                chat_url = url
                try:
                    driver.back()
                except Exception:
                    pass
                break
        if chat_url is None:
            # Same-tab click to a non-chat page (e.g. the shop): restore the list.
            try:
                url = _safe_driver_current_url(driver) or ""
                if url and url != base_url:
                    driver.back()
            except Exception:
                pass
            continue
        resolved[str(order_id)] = chat_url
        _visible_1688_log(
            f"order_list_scan_chat_fallback order_id={order_id} chat_url_found=true",
            enabled=visible_debug,
        )
    return resolved


def _log_tab_click(status: str, marker: str, *, visible_debug: bool, reason: str = "") -> None:
    from app.browser.hello_1688 import _visible_1688_log

    line = f"order_list_scan_tab_click={status} marker={marker or 'none'}"
    if reason:
        line = f"{line} reason={reason}"
    _visible_1688_log(line, enabled=visible_debug)


def _click_pending_payment_tab(
    driver: Any,
    *,
    visible_debug: bool,
    find_timeout_seconds: float = _TAB_FIND_WAIT_SECONDS,
    poll_interval_seconds: float = _DEEP_POLL_INTERVAL_SECONDS,
) -> str:
    """Deep-click the "pending payment" status tab by visible text.

    The tab lives inside shadow roots, so candidates are matched across
    document + shadowRoots + same-origin iframes by textContent (shortest
    matching text wins, so a tab item beats its own container) and clicked
    through JS el.click().  Returns ``ok`` / ``already_active`` /
    ``not_found`` and always emits the categorical
    ``order_list_scan_tab_click=`` line; never raises — the caller falls back
    to a page-1 navigation when the tab cannot be clicked.
    """

    deadline = time.monotonic() + max(0.0, float(find_timeout_seconds))
    while True:
        status = _deep_click_pending_payment_tab_once(driver, visible_debug=visible_debug)
        if status is not None:
            return status
        if time.monotonic() >= deadline:
            _log_tab_click("not_found", "", visible_debug=visible_debug, reason="tab_absent")
            return "not_found"
        time.sleep(poll_interval_seconds)


def _deep_click_pending_payment_tab_once(driver: Any, *, visible_debug: bool) -> str | None:
    """One deep sweep over the locale labels; None when nothing matched."""

    for label in _PENDING_PAYMENT_TAB_LABELS:
        outcome = deep_click_by_text(driver, label)
        if outcome.get("clicked"):
            _log_tab_click("ok", label, visible_debug=visible_debug)
            return "ok"
        reason = str(outcome.get("reason") or "")
        if reason == "already_active":
            _log_tab_click("already_active", label, visible_debug=visible_debug)
            return "already_active"
    return None


def _order_list_fallback_url() -> str:
    """Cold-open fallback URL: the order list pinned to page 1 (click is primary)."""

    base = ORDER_1688_BUYER_ORDER_LIST_URL
    if "page=" in base:
        return base
    return f"{base}&page=1"


def _settle_growing_deep_text(
    driver: Any, deep: DeepDomSnapshot, deadline: float
) -> DeepDomSnapshot:
    """Give the list up to 2 extra polls (max +3s) to finish loading rows.

    Stops as soon as an extra poll shows no growth (the list has loaded) or
    the settle budget is exhausted; the shared poll deadline still applies.
    """

    settle_deadline = min(deadline, time.monotonic() + _MARKER_SETTLE_MAX_SECONDS)
    for _ in range(_MARKER_SETTLE_EXTRA_POLLS):
        if time.monotonic() >= settle_deadline:
            break
        time.sleep(_DEEP_POLL_INTERVAL_SECONDS)
        next_deep = _deep_text_snapshot(driver)
        if len(next_deep.text) <= len(deep.text):
            break
        deep = next_deep
    return deep


def _poll_until_ready(
    driver: Any, *, timeout_seconds: float, visible_debug: bool
) -> tuple[DeepDomSnapshot, str]:
    """Wait until deep text shows rendered unpaid rows (or the timeout hits).

    Returns ``(deep_snapshot, matched_marker)``; an empty marker means the
    page never rendered real unpaid rows (skeleton, other tab, blank) — the
    caller must not treat the capture as ready.  Tab-bar labels are not
    readiness: deep text always contains "Ожидает оплаты 7" on every tab.
    """

    from app.browser.hello_1688 import _safe_document_ready_state, _visible_1688_log

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    deep = DeepDomSnapshot()
    while time.monotonic() < deadline:
        try:
            ready_state = _safe_document_ready_state(driver)
            deep = _deep_text_snapshot(driver)
        except Exception:
            deep = DeepDomSnapshot()
        if ready_state == "complete" and len(deep.text) >= _DEEP_TEXT_READY_MIN_LENGTH:
            matched_marker = _first_unpaid_row_marker(deep.text)
            if matched_marker is not None:
                deep = _settle_growing_deep_text(driver, deep, deadline)
                final_marker = _first_unpaid_row_marker(deep.text) or matched_marker
                _visible_1688_log(
                    f"order_list_scan_body_ready=true marker={final_marker} "
                    f"deep_text_chars={len(deep.text)} shadow_root_count={deep.shadow_root_count}",
                    enabled=visible_debug,
                )
                return deep, final_marker
        time.sleep(_DEEP_POLL_INTERVAL_SECONDS)
    _visible_1688_log(
        f"order_list_scan_body_ready=false deep_text_chars={len(deep.text)} "
        f"shadow_root_count={deep.shadow_root_count}",
        enabled=visible_debug,
    )
    return deep, ""


def _save_diagnostics_screenshot(driver: Any) -> str | None:
    path = _diagnostics_file("png")
    try:
        ORDER_LIST_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        if driver.save_screenshot(str(path)):
            return str(path)
    except Exception:
        logger.debug("order_list_scan_screenshot_failed", exc_info=True)
    return None


def _dump_diagnostics_html(driver: Any, *, suffix: str) -> None:
    """Diagnostics dump from deep_html (light page_source alone is empty)."""

    try:
        path = _diagnostics_file("html", prefix=f"dump_{suffix}_")
        ORDER_LIST_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(deep_html(driver) or str(driver.page_source or ""), encoding="utf-8")
    except Exception:
        logger.debug("order_list_scan_html_dump_failed", exc_info=True)


def _diagnostics_file(extension: str, *, prefix: str = "order_list_") -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return ORDER_LIST_DIAGNOSTICS_DIR / f"{prefix}{timestamp}.{extension}"
