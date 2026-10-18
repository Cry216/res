"""UC read-only scanner for the 1688 buyer order list ("Ожидает оплаты").

Opens the buyer-order-list page in the client's own UC+Chrome profile, clicks
the "pending payment" status tab (the SPA ignores tradeStatus=waitbuyerpay on
a cold open and lands on the delivery tab), then dumps the page HTML for
parsing and diagnostics.  It never touches the composer or any send path.  Browser lifecycle, profile identity and headless choices are
reused from app/browser/hello_1688.py exactly like the read-only reply check.
The caller (order automsg service) already holds the heavy-job guard; the
profile lock is re-acquired re-entrantly inside the same asyncio task.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.order_flags import (
    ORDER_1688_BUYER_ORDER_LIST_URL,
    get_order_scan_render_wait_seconds,
)
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.security.sanitizer import sanitize_error

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_LIST_DIAGNOSTICS_DIR = ROOT_DIR / "data" / "diagnostics" / "order_list"

DEFAULT_ORDER_LIST_OPEN_TIMEOUT_SECONDS = 60.0
_BODY_TEXT_POLL_INTERVAL_SECONDS = 0.5
_BODY_TEXT_READY_MIN_LENGTH = 200

# Fragments that indicate the order list content has rendered (any language).
# Readiness fires ONLY on a marker of the REAL rendered list (order-number
# label, unpaid/shipped status word or a 15+ digit order id); a long skeleton
# body is not readiness — it used to capture empty SPA shells.
_ORDER_LIST_READY_MARKERS = (
    "订单",
    "My Orders",
    "order-number",
    "waitbuyerpay",
    "订单号",
    "等待付款",
    "等待发货",
    "Не оплачено",
    "Неоплачено",  # RU locale renders the unpaid status as one word
)
_LONG_ORDER_ID_RE = re.compile(r"\d{15,}")

# After the first marker the list may still be loading rows lazily; poll up
# to this many extra times (while the text keeps growing) and never spend
# more than this many extra seconds settling.
_MARKER_SETTLE_EXTRA_POLLS = 2
_MARKER_SETTLE_MAX_SECONDS = 3.0

# The buyer-order-list SPA ignores tradeStatus=waitbuyerpay on a cold open and
# lands on the delivery tab, so the scanner must CLICK the "pending payment"
# status tab before waiting for rows.  The tab is matched by TEXT across
# locales among links/tab elements — never by DOM position.
_PENDING_PAYMENT_TAB_LABELS = (
    "Ожидает оплаты",
    "等待付款",
    "待付款",
    "Awaiting payment",
)
_TAB_CANDIDATE_SELECTORS = (
    "a",
    '[role="tab"]',
    '[role="link"]',
    '[class*="tab" i]',
)
_TAB_FIND_WAIT_SECONDS = 10.0
_ACTIVE_TAB_CLASS_HINTS = ("active", "selected", "current")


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
            return await asyncio.to_thread(
                _sync_read_1688_order_list,
                profile_path,
                self._open_timeout_seconds,
                self._visible_debug,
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

        body_text_length, ready_marker = _poll_until_ready(
            driver,
            timeout_seconds=float(get_order_scan_render_wait_seconds()),
            visible_debug=visible_debug,
        )
        current_url = _safe_driver_current_url(driver)
        if current_url and _looks_like_auth_url(current_url) or _read_only_login_ui_detected(driver):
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

        if not ready_marker or body_text_length < _BODY_TEXT_READY_MIN_LENGTH:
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
            )

        html = str(driver.page_source or "")
        success = bool(html.strip())
        if success:
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=True)
            _visible_1688_log(
                f"order_list_scan_result=ok html_chars={len(html)} body_chars={body_text_length} ready_marker={ready_marker}",
                enabled=visible_debug,
            )
        else:
            screenshot_saved_path = _save_diagnostics_screenshot(driver)
            should_close = _read_only_browser_should_close(requested_close_after_read=False, success=False)
        return OrderListReadResult(
            success=success,
            html=html,
            final_result="ok" if success else "empty_page_source",
            error=None if success else "empty_page_source",
            browser_started=browser_started,
            current_url=current_url,
            user_data_dir=profile_dir,
            duration_seconds=_elapsed(),
            screenshot_saved_path=screenshot_saved_path,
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


def _find_ready_marker(body_text: str) -> str | None:
    """Name of the first real-list marker found in body_text (None if absent)."""

    if not body_text:
        return None
    for marker in _ORDER_LIST_READY_MARKERS:
        if marker in body_text:
            return marker
    if _LONG_ORDER_ID_RE.search(body_text):
        return "order-id-digits"
    return None


def _looks_like_rendered_order_list(body_text: str) -> bool:
    """True only when body_text carries a marker of the REAL rendered list."""

    return _find_ready_marker(body_text) is not None


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _matched_pending_payment_label(element: Any) -> str | None:
    """Locale label whose text the element carries (None when it matches none)."""

    try:
        text = _normalize_ws(str(element.text or ""))
    except Exception:
        return None
    if not text:
        return None
    lowered = text.casefold()
    for label in _PENDING_PAYMENT_TAB_LABELS:
        if label.casefold() in lowered:
            return label
    return None


def _element_is_displayed(element: Any) -> bool:
    """Best-effort visibility check (drivers without is_displayed pass)."""

    is_displayed = getattr(element, "is_displayed", None)
    if not callable(is_displayed):
        return True
    try:
        return bool(is_displayed())
    except Exception:
        return True


def _class_hint_active(class_attr: Any) -> bool:
    lowered = str(class_attr or "").lower()
    return any(hint in lowered for hint in _ACTIVE_TAB_CLASS_HINTS)


def _tab_element_active(element: Any) -> bool:
    """True when the element (or a close ancestor) looks like the active tab."""

    try:
        if str(element.get_attribute("aria-selected") or "").strip().lower() == "true":
            return True
    except Exception:
        return False
    node: Any = element
    for _ in range(3):  # the element itself plus up to two ancestors
        try:
            if _class_hint_active(node.get_attribute("class")):
                return True
        except Exception:
            return False
        try:
            node = node.find_element("xpath", "..")
        except Exception:
            return False
    return False


def _class_tokens_tablike(class_attr: Any) -> bool:
    """True when a class token names a tab (not a "table"-like false hit)."""

    for token in str(class_attr or "").lower().split():
        if "tab" in token and "table" not in token:
            return True
    return False


def _scan_for_pending_payment_tab(driver: Any) -> tuple[str, Any | None]:
    """One text sweep over link/tab candidates for the pending-payment tab.

    The shortest matching text wins so a tab item beats its own container;
    ties keep the first candidate in selector order (anchors first).
    """

    best_key: tuple[int, int, int] | None = None
    best_label, best_element = "", None
    for selector_index, selector in enumerate(_TAB_CANDIDATE_SELECTORS):
        try:
            elements = driver.find_elements("css selector", selector)
        except Exception:
            continue
        for element_index, element in enumerate(elements or []):
            label = _matched_pending_payment_label(element)
            if label is None or not _element_is_displayed(element):
                continue
            if selector.startswith("[class"):
                try:
                    class_attr = element.get_attribute("class")
                except Exception:
                    class_attr = ""
                if not _class_tokens_tablike(class_attr):
                    continue
            try:
                text_length = len(_normalize_ws(str(element.text or "")))
            except Exception:
                text_length = 0
            key = (text_length, selector_index, element_index)
            if best_key is None or key < best_key:
                best_key, best_label, best_element = key, label, element
    return best_label, best_element


def _find_pending_payment_tab(
    driver: Any, *, find_timeout_seconds: float, poll_interval_seconds: float
) -> tuple[str, Any | None]:
    """Poll until the pending-payment tab appears (or the budget is spent)."""

    deadline = time.monotonic() + max(0.0, float(find_timeout_seconds))
    while True:
        label, element = _scan_for_pending_payment_tab(driver)
        if element is not None:
            return label, element
        if time.monotonic() >= deadline:
            return "", None
        time.sleep(poll_interval_seconds)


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
    poll_interval_seconds: float = _BODY_TEXT_POLL_INTERVAL_SECONDS,
) -> str:
    """Click the "pending payment" status tab unless it is active already.

    Returns ``ok`` / ``already_active`` / ``not_found`` and always emits the
    categorical ``order_list_scan_tab_click=`` line; never raises — the caller
    falls back to a page-1 navigation when the tab cannot be clicked.
    """

    label, element = _find_pending_payment_tab(
        driver,
        find_timeout_seconds=find_timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )
    if element is None:
        _log_tab_click("not_found", "", visible_debug=visible_debug, reason="tab_absent")
        return "not_found"
    if _tab_element_active(element):
        _log_tab_click("already_active", label, visible_debug=visible_debug)
        return "already_active"
    try:
        element.click()
    except Exception as exc:
        _log_tab_click(
            "not_found",
            label,
            visible_debug=visible_debug,
            reason=f"click_failed:{exc.__class__.__name__}",
        )
        return "not_found"
    _log_tab_click("ok", label, visible_debug=visible_debug)
    return "ok"


def _order_list_fallback_url() -> str:
    """Cold-open fallback URL: the order list pinned to page 1 (click is primary)."""

    base = ORDER_1688_BUYER_ORDER_LIST_URL
    if "page=" in base:
        return base
    return f"{base}&page=1"


def _settle_growing_body_text(driver: Any, body_text: str, deadline: float) -> str:
    """Give the list up to 2 extra polls (max +3s) to finish loading rows.

    Stops as soon as an extra poll shows no growth (the list has loaded) or
    the settle budget is exhausted; the shared poll deadline still applies.
    """

    settle_deadline = min(deadline, time.monotonic() + _MARKER_SETTLE_MAX_SECONDS)
    for _ in range(_MARKER_SETTLE_EXTRA_POLLS):
        if time.monotonic() >= settle_deadline:
            break
        time.sleep(_BODY_TEXT_POLL_INTERVAL_SECONDS)
        next_text = _body_text(driver)
        if len(next_text) <= len(body_text):
            break
        body_text = next_text
    return body_text


def _poll_until_ready(
    driver: Any, *, timeout_seconds: float, visible_debug: bool
) -> tuple[int, str]:
    """Wait until the body text looks like a rendered order list (or timeout).

    Returns ``(body_text_length, matched_marker)``; an empty marker means the
    page never rendered a real order list (skeleton or blank) — the caller
    must not treat the capture as ready.  A long body alone is NOT readiness:
    the old ``len(body_text) > 2000`` loophole captured empty SPA skeletons.
    """

    from app.browser.hello_1688 import _safe_document_ready_state, _visible_1688_log

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    body_text = ""
    while time.monotonic() < deadline:
        try:
            ready_state = _safe_document_ready_state(driver)
            body_text = _body_text(driver)
        except Exception:
            body_text = ""
        if ready_state == "complete" and len(body_text) >= _BODY_TEXT_READY_MIN_LENGTH:
            matched_marker = _find_ready_marker(body_text)
            if matched_marker is not None:
                body_text = _settle_growing_body_text(driver, body_text, deadline)
                final_marker = _find_ready_marker(body_text) or matched_marker
                _visible_1688_log(
                    f"order_list_scan_body_ready=true marker={final_marker} body_chars={len(body_text)}",
                    enabled=visible_debug,
                )
                return len(body_text), final_marker
        time.sleep(_BODY_TEXT_POLL_INTERVAL_SECONDS)
    _visible_1688_log(
        f"order_list_scan_body_ready=false body_chars={len(body_text)}",
        enabled=visible_debug,
    )
    return len(body_text), ""


def _body_text(driver: Any) -> str:
    try:
        return str(driver.find_element("tag name", "body").text or "")
    except Exception:
        return ""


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
    try:
        path = _diagnostics_file("html", prefix=f"dump_{suffix}_")
        ORDER_LIST_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(str(driver.page_source or ""), encoding="utf-8")
    except Exception:
        logger.debug("order_list_scan_html_dump_failed", exc_info=True)


def _diagnostics_file(extension: str, *, prefix: str = "order_list_") -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return ORDER_LIST_DIAGNOSTICS_DIR / f"{prefix}{timestamp}.{extension}"
