from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Generic, TypeVar
from urllib.parse import parse_qs, unquote, urlparse

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import Locator
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:
    class PlaywrightError(Exception):
        pass

    class PlaywrightTimeoutError(Exception):
        pass

    Locator = Any

if TYPE_CHECKING:
    from playwright.async_api import Page
else:
    Page = Any

from app.browser.browser_session import BrowserSessionError, browser_session_manager
from src.automation.chat_input_detector import ChatInputDetector
from src.automation.errors import ChatInputNotFoundError, MessageComposeError
from src.automation.message_composer import MessageComposer
from src.automation.chat_send_diagnostics import ChatSendDiagnosticsCollector
from app.browser.selectors_1688 import (
    CAPTCHA_TEXT_HINTS,
    CHAT_INPUT_SELECTORS,
    CHAT_MESSAGE_SELECTORS,
    CHAT_SEND_BUTTON_SELECTORS,
    LOGIN_TEXT_HINTS,
)
from app.services.supplier_chat.safe_action_guard import SafeActionGuard

logger = logging.getLogger(__name__)
TDiagnostics = TypeVar("TDiagnostics")
MANUAL_REQUIRED_STATUS = "manual_required"
MANUAL_REQUIRED_REASON = "Could not detect 1688 chat input, please copy this message manually"
SEND_MANUAL_REQUIRED_REASON = (
    "Message was inserted into the 1688 chat, but automatic send was not verified. "
    "Please click Send manually."
)
EDITOR_STATE_NOT_REGISTERED_REASON = (
    "Message is visible in the 1688 chat box, but 1688 did not register it as real input. "
    "Please manually retype or paste the message."
)
SUPPLIER_CHAT_OPEN_TIMEOUT_SECONDS = 75
SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS = 45
CHAT_COMPOSER_DIAGNOSTICS_PATH = "data/diagnostics/1688_chat_composer"
SEND_DIAGNOSTICS_DIR = Path(CHAT_COMPOSER_DIAGNOSTICS_PATH)
EDITOR_STATE_DEBUG_PATH = SEND_DIAGNOSTICS_DIR / "editor_state_debug.json"
CHAT_ENTRY_DIAGNOSTICS_DIR = Path("data/diagnostics/1688_chat_entry")
CHAT_ENTRY_CANDIDATE_ATTR = "data-codex-chat-entry-candidate"
CHAT_READER_DIAGNOSTICS_DIR = Path("data/diagnostics/1688_chat_reader")
NEGOTIATION_CHECK_READER_DIAGNOSTICS_DIR = Path("data/diagnostics")
NEGOTIATION_CHECK_READ_TIMEOUT_SECONDS = 25.0
NEGOTIATION_CHECK_READ_RETRY_INTERVAL_SECONDS = 1.0
CHAT_READER_PROVENANCE_LOG_CAP = 64
CHAT_READER_REJECTED_PROVENANCE_LOG_CAP = 56
CHAT_READER_CANDIDATE_DIAGNOSTIC_CAP = 250
CHAT_READER_REJECTED_CANDIDATE_DIAGNOSTIC_CAP = 225
STRUCTURAL_CHAT_CANDIDATE_SOURCES = frozenset({"message_dom", "central_row"})
_CHAT_READ_OBSERVABILITY_MAX_DEPTH = 4
_CHAT_READ_OBSERVABILITY_MAX_ITEMS = 24
_CHAT_READ_OBSERVABILITY_MAX_KEY_LENGTH = 80
_CHAT_READ_OBSERVABILITY_MAX_STRING_LENGTH = 300
_CHAT_READ_OBSERVABILITY_HASH_TEXT_LIMIT = 8192
_CHAT_READ_OBSERVABILITY_PRE_NORMALIZATION_SLACK = 64
_CHAT_READ_OBSERVABILITY_MAX_PRE_NORMALIZATION_LENGTH = (
    _CHAT_READ_OBSERVABILITY_HASH_TEXT_LIMIT + _CHAT_READ_OBSERVABILITY_PRE_NORMALIZATION_SLACK
)
_CHAT_READ_OBSERVABILITY_BLOCKED_KEY_NAMES = frozenset(
    {
        "rawhtml",
        "outerhtml",
        "innerhtml",
        "html",
        "htmlcontent",
        "htmlblob",
        "element",
        "seleniumelement",
        "webelement",
        "dom",
        "rawdom",
        "domnode",
        "domhtml",
        "node",
        "rawnode",
        "document",
        "serializednode",
    }
)
_CHAT_READ_OBSERVABILITY_OMIT = object()
CONTACT_INFO_BLOCKER_ERROR = "contact_info_required"
CONTACT_INFO_BLOCKER_TYPE = "contact_info_required"
CONTACT_INFO_BLOCKER_MANUAL_MESSAGE = (
    "1688 requires contact information before opening the supplier chat. "
    "Please complete or skip this page manually in the opened browser, then run "
    "/negotiation_check <task_id> again."
)
CONTACT_INFO_BLOCKER_URL_PATH = "member.1688.com/member/modify_evolve.htm"
CONTACT_INFO_BLOCKER_URL_QUERY = "infocheck=contactinfo_invalid"
CONTACT_INFO_BLOCKER_TEXT_MARKERS = (
    "\u8865\u5145\u8054\u7cfb\u4fe1\u606f",
    "\u8bf7\u8865\u5168\u4ee5\u4e0b\u4fe1\u606f",
    "\u4e0b\u6b21\u518d\u8bf4",
    "\u786e\u8ba4\u63d0\u4ea4",
)
CONTACT_INFO_SKIP_TEXTS = (
    "\u4e0b\u6b21\u518d\u8bf4",
    "\u4e0d\u518d\u63d0\u9192",
    "\u7a0d\u540e\u518d\u8bf4",
    "\u4ee5\u540e\u518d\u8bf4",
    "Not now",
    "Later",
)
CONTACT_INFO_FORBIDDEN_CLICK_TEXTS = ("\u786e\u8ba4\u63d0\u4ea4",)
CONTACT_INFO_SKIP_MARK_ATTR = "data-codex-contact-info-skip"

SEND_BUTTON_SELECTORS = (
    "text=\u53d1\u9001",
    "text=\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c",
    "text=Send",
    'button:has-text("\u53d1\u9001")',
    'button:has-text("\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c")',
    'button:has-text("Send")',
    '[role="button"]:has-text("\u53d1\u9001")',
    '[role="button"]:has-text("\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c")',
    '[role="button"]:has-text("Send")',
    '[class*="send"]',
    '[class*="Send"]',
    '[class*="submit"]',
    '[class*="Submit"]',
    '[class*="btn"]',
    '[class*="Btn"]',
    'div:has-text("\u53d1\u9001")',
    'div:has-text("\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c")',
    'div:has-text("Send")',
    *CHAT_SEND_BUTTON_SELECTORS,
)

SEND_TEXT_RE = re.compile(
    r"(send|\u53d1\u9001|\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c)",
    flags=re.IGNORECASE,
)
PLEASE_ENTER_TEXT_RE = re.compile(
    r"(please\s+enter\s+(?:text|content)|\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430.*\u0432\u0432\u0435\u0434\u0438\u0442\u0435.*\u0442\u0435\u043a\u0441\u0442|\u8bf7\u8f93\u5165.*(?:\u6587\u672c|\u5185\u5bb9))",
    flags=re.IGNORECASE,
)

BLOCKING_CAPTCHA_SELECTORS = (
    "#baxia-dialog-content",
    ".baxia-dialog",
    ".nc-container",
    "[class*='captcha']",
    "[id*='captcha']",
    "iframe[src*='captcha']",
    "[class*='checkpoint']",
    "[id*='checkpoint']",
)

BLOCKING_LOGIN_SELECTORS = (
    "input[type='password']",
    "iframe[src*='login']",
    "iframe[src*='passport']",
    "form[action*='login']",
    "[class*='login-form']",
    "[id*='login-form']",
)

PRODUCT_CHAT_BUTTON_SELECTORS = (
    "text=/^\\s*\u5ba2\u670d\\s*$/",
    "text=/^\\s*\u5e2e\u52a9\\s*$/",
    "text=/^\\s*\u041f\u043e\u043c\u043e\u0449\u044c\\s*$/",
    "text=/^\\s*\u8054\u7cfb\u5356\u5bb6\\s*$/",
    "text=/^\\s*\u8054\u7cfb\u4f9b\u5e94\u5546\\s*$/",
    "text=/^\\s*Help\\s*$/",
    "text=/^\\s*Chat\\s*$/",
    "button:has-text('\u5ba2\u670d')",
    "button:has-text('\u5e2e\u52a9')",
    "button:has-text('\u8054\u7cfb\u5356\u5bb6')",
    "button:has-text('\u8054\u7cfb\u4f9b\u5e94\u5546')",
    "button:has-text('\u041f\u043e\u043c\u043e\u0449\u044c')",
    "button:has-text('Help')",
    "a:has-text('\u5ba2\u670d')",
    "a:has-text('\u5e2e\u52a9')",
    "a:has-text('\u8054\u7cfb\u5356\u5bb6')",
    "a:has-text('\u8054\u7cfb\u4f9b\u5e94\u5546')",
    "a:has-text('\u041f\u043e\u043c\u043e\u0449\u044c')",
    "a:has-text('Help')",
    "[role='button']:has-text('\u5ba2\u670d')",
    "[role='button']:has-text('\u5e2e\u52a9')",
    "[role='button']:has-text('\u8054\u7cfb\u5356\u5bb6')",
    "[role='button']:has-text('\u8054\u7cfb\u4f9b\u5e94\u5546')",
    "[role='button']:has-text('\u041f\u043e\u043c\u043e\u0449\u044c')",
    "[role='button']:has-text('Help')",
    "[class*='btn']:has-text('\u5ba2\u670d')",
    "[class*='button']:has-text('\u5ba2\u670d')",
    "[class*='handle']:has-text('\u5ba2\u670d')",
    "[class*='service']:has-text('\u5ba2\u670d')",
    "a[data-spm='d11_ww']",
    "a[href*='air.1688.com']",
    "a[href*='im.1688.com']",
    "a[href*='amos']",
    "button[class*='wangwang']",
    "a[class*='wangwang']",
    "[role='button'][class*='wangwang']",
    "button[class*='ww']",
    "a[class*='ww']",
    "[role='button'][class*='ww']",
)


@dataclass(frozen=True, slots=True)
class BrowserMessage:
    text: str
    direction: str = "supplier"


@dataclass(frozen=True, slots=True)
class BrowserReadResult:
    success: bool
    messages: list[BrowserMessage]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserChatMessageCandidate:
    text: str
    sender_guess: str = "unknown"
    sender_reason: str = ""
    timestamp: str | None = None
    frame_url: str | None = None
    page_url: str | None = None
    selector: str | None = None
    css_path: str | None = None
    bounding_box: dict[str, Any] | None = None
    candidate_zone: str = "unknown"
    tag_name: str | None = None
    class_name: str | None = None
    element_id: str | None = None
    role: str | None = None
    ancestor_class_names: list[str] | None = None
    raw_html: str = ""
    message_type: str = "message"
    dom_order: int = 0
    candidate_source: str = "unknown"
    central_panel_rect: dict[str, Any] | None = None
    composer_rect: dict[str, Any] | None = None
    row_rect: dict[str, Any] | None = None
    bubble_rect: dict[str, Any] | None = None
    raw_text: str = ""
    is_displayed: bool | None = None
    inside_central_panel: bool | None = None
    # Structural reader evidence only.  Defaults deliberately fail closed so
    # legacy callers cannot become trusted merely by constructing a candidate.
    frame_role: str = "unapproved"
    owner_kind: str = "unknown"
    owner_selector: str | None = None
    owner_class: str | None = None
    owner_message_id: str | None = None
    # Inline RU translation shipped by 1688 under the authoritative Chinese
    # text.  Provenance only: it never replaces the authoritative text.
    translation_provenance: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserChatReadResult:
    success: bool
    messages: list[BrowserChatMessageCandidate]
    latest_supplier_messages: list[BrowserChatMessageCandidate]
    browser_started: bool = False
    chat_opened: bool = False
    supplier_chat_url: str | None = None
    error: str | None = None
    manual_required: bool = False
    pages_count: int = 0
    frames_count: int = 0
    own_messages_count: int = 0
    supplier_messages_count: int = 0
    system_messages_count: int = 0
    product_card_messages_count: int = 0
    blocker_detected: bool = False
    blocker_type: str | None = None
    raw_url_loaded: bool = False
    navigation_started: bool = False
    navigation_error: str | None = None
    current_url_raw_for_validation: str | None = None
    current_url_raw_host: str | None = None
    current_url_raw_path: str | None = None
    strict_chat_url_valid: bool = False
    chat_iframe_found: bool = False
    chat_ui_ready: bool = False
    open_wait_duration_ms: int = 0
    no_contact_visible: bool = False
    loading_chat_visible: bool = False
    reconnect_visible: bool = False
    conversation_present: bool = False
    current_contact_selected: bool = False
    active_contact_text: str = ""
    chat_history_loaded: bool = False
    central_message_area_found: bool = False
    final_readiness_reason: str = ""
    ignored_feedback_marker_count: int = 0
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False


@dataclass(frozen=True, slots=True)
class BrowserSendResult:
    success: bool
    dry_run: bool = False
    error: str | None = None
    safe_guard_result: str | None = None
    confirmation: str | None = None
    message_preview: str | None = None
    status: str | None = None
    message_for_supplier: str | None = None
    reason: str | None = None
    supplier_chat_url: str | None = None
    inserted_verified: bool = False


@dataclass(frozen=True, slots=True)
class BrowserOpenResult:
    success: bool
    browser_opened: bool
    page_loaded: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserChatPageResult:
    success: bool
    page: Page | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _ChatResumeTarget:
    touid: str | None = None
    target_login_id: str | None = None
    offer_id: str | None = None


@dataclass(frozen=True, slots=True)
class _ChatResumeContactCandidate:
    context: Any
    marker: str
    text: str
    score: int
    reason: str
    frame_url: str | None = None
    page_url: str | None = None
    selector: str | None = None
    bounding_box: dict[str, Any] | None = None
    class_name: str | None = None
    raw_html: str = ""


@dataclass(frozen=True, slots=True)
class _ChatResumeResult:
    no_contact_selected: bool
    contact_clicked: bool = False
    conversation_active: bool = False
    manual_required: bool = False
    selected_contact_text: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _ChatReadScanResult:
    messages: list[BrowserChatMessageCandidate]
    rejected_candidates: list[dict[str, Any]]
    frame_diagnostics: list[dict[str, Any]]
    pages_count: int
    frames_count: int
    raw_candidates_count: int
    central_message_candidates_count: int
    supplier_messages_count: int
    ignored_feedback_marker_count: int = 0
    navigation_state: str = "ok"


@dataclass(frozen=True, slots=True)
class _ChatReadRetryResult:
    messages: list[BrowserChatMessageCandidate]
    latest_supplier_messages: list[BrowserChatMessageCandidate]
    pages: list[Page]
    attempts: list[dict[str, Any]]
    final_status: str
    loading_or_reconnect_detected: bool
    central_messages_visible: bool
    pages_count: int
    frames_count: int
    ignored_feedback_marker_count: int = 0


@dataclass(frozen=True, slots=True)
class _ContactInfoBlockerDetection:
    blocker_detected: bool
    blocker_type: str | None = None
    page: Page | None = None
    page_url: str | None = None
    visible_text: str = ""
    detected_texts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ContactInfoSkipCandidate:
    context: Any
    marker: str
    text: str
    page_url: str | None = None
    selector: str | None = None
    tag_name: str | None = None
    class_name: str | None = None
    bounding_box: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _ContactInfoBlockerResult:
    detected: bool
    blocker_type: str | None = None
    page_url: str | None = None
    detected_texts: tuple[str, ...] = ()
    skip_candidates: tuple[dict[str, Any], ...] = ()
    clicked_skip: bool = False
    clicked_skip_text: str | None = None
    returned_to_chat: bool = False
    final_url: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserDebugSessionResult(Generic[TDiagnostics]):
    success: bool
    browser_opened: bool
    page_loaded: bool
    diagnostics: TDiagnostics | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _FilledChatInput:
    locator: Locator
    frame_or_page: Any
    frame_url: str | None
    selector: str
    is_iframe: bool
    wrapper_locator: Any | None = None
    wrapper_selector: str | None = None
    real_editable_selector: str | None = None
    active_element_after_click: str | None = None
    visual_inserted: bool = False
    editor_state_registered: bool = False
    inserted_verified: bool = False


@dataclass(slots=True)
class _SendButtonCandidate:
    locator: Any
    selector: str
    frame_url: str | None
    source: str
    tag_name: str
    text: str
    class_name: str
    id: str
    role: str
    bounding_box: dict[str, Any] | None
    visible: bool
    enabled: bool
    score: float
    click_error: str | None = None


class CheckpointDetectedError(RuntimeError):
    pass


async def get_chat_history(page: Page, *, limit: int = 20) -> list[BrowserMessage]:
    if await detect_1688_checkpoint(page):
        raise CheckpointDetectedError("captcha_or_checkpoint")

    texts = await _extract_message_texts_from_page(page, limit=limit)
    return [BrowserMessage(text=text) for text in texts[-limit:]]


async def send_chat_message(
    page: Page,
    text: str,
    *,
    telegram_user_id: int,
    supplier_key: str,
    safe_guard: SafeActionGuard | None = None,
    auto_send: bool = True,
    user_auto_send_enabled: bool = True,
    ignore_dry_run: bool = False,
) -> BrowserSendResult:
    print("[TRACE] controller_1688.send_chat_message reached", flush=True)
    guard = safe_guard or SafeActionGuard()
    guard_result = guard.validate_send(
        telegram_id=telegram_user_id,
        supplier_key=supplier_key,
        message_text=text,
        auto_send=auto_send,
        user_auto_send_enabled=user_auto_send_enabled,
        user_approved=not auto_send,
        ignore_dry_run=ignore_dry_run,
    )
    if not guard_result.allowed:
        return BrowserSendResult(
            False,
            error="safe_action_guard_blocked",
            safe_guard_result=guard_result.reason,
        )

    if await detect_1688_checkpoint(page):
        return BrowserSendResult(
            False,
            error="captcha_or_checkpoint",
            safe_guard_result="blocked: captcha_or_checkpoint",
            supplier_chat_url=getattr(page, "url", "") or None,
        )

    try:
        filled_input = await asyncio.wait_for(
            _fill_message_input_on_page(page, text),
            timeout=SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS,
        )
        input_locator = _filled_input_locator(filled_input)
        print("[1688_CHAT_INPUT] send_attempt=true" if auto_send else "[1688_CHAT_INPUT] send_attempt=false")
        print("[1688_CHAT_INPUT] send_attempted=true" if auto_send else "[1688_CHAT_INPUT] send_attempted=false")
    except asyncio.TimeoutError:
        logger.warning("1688_chat_input_detection_timeout timeout_seconds=%s", SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS)
        print("[1688_CHAT_INPUT] send_attempt=false")
        print("[1688_CHAT_INPUT] send_attempted=false")
        print("[1688_CHAT_INPUT] validation_error=none")
        print("[1688_CHAT_INPUT] sent_verified=false")
        print("[1688_CHAT_INPUT] manual_required=true")
        print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
        return _manual_required_result(text, safe_guard_result="allowed", supplier_chat_url=getattr(page, "url", "") or None)
    except (ChatInputNotFoundError, MessageComposeError):
        print("[1688_CHAT_INPUT] send_attempt=false")
        print("[1688_CHAT_INPUT] send_attempted=false")
        print("[1688_CHAT_INPUT] validation_error=none")
        print("[1688_CHAT_INPUT] sent_verified=false")
        print("[1688_CHAT_INPUT] manual_required=true")
        print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
        return _manual_required_result(text, safe_guard_result="allowed", supplier_chat_url=getattr(page, "url", "") or None)

    if not auto_send:
        print("[1688_CHAT_INPUT] validation_error=none")
        print("[1688_CHAT_INPUT] sent_verified=false")
        print("[1688_CHAT_INPUT] manual_required=false")
        return BrowserSendResult(
            True,
            safe_guard_result="allowed",
            confirmation="draft_filled",
            message_preview=_clean_text(text)[:160],
            supplier_chat_url=getattr(page, "url", "") or None,
            inserted_verified=filled_input.inserted_verified or filled_input.visual_inserted,
        )

    confirmation = await _send_inserted_message(page, filled_input, text)
    validation_error = _validation_error_from_confirmation(confirmation.reason)
    editor_state_registered = _editor_state_registered_after_send(filled_input, confirmation)
    print(f"[1688_CHAT_INPUT] editor_state_registered={str(editor_state_registered).lower()}")
    print(f"[1688_CHAT_INPUT] validation_error={validation_error or 'none'}")
    if validation_error == "please_enter_text":
        await _save_editor_state_debug(
            page,
            filled_input=filled_input,
            message_text=text,
            validation_error=validation_error,
        )
    if not confirmation.confirmed:
        print("[1688_CHAT_INPUT] sent_verified=false")
        print("[1688_CHAT_INPUT] manual_required=true")
        print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
        manual_reason = (
            EDITOR_STATE_NOT_REGISTERED_REASON
            if filled_input.visual_inserted and not editor_state_registered
            else SEND_MANUAL_REQUIRED_REASON
        )
        return BrowserSendResult(
            False,
            error=MANUAL_REQUIRED_STATUS,
            safe_guard_result="allowed",
            confirmation=confirmation.reason,
            message_preview=_clean_text(text)[:160],
            status="manual_required",
            message_for_supplier=text,
            reason=manual_reason,
            supplier_chat_url=getattr(page, "url", "") or None,
            inserted_verified=filled_input.inserted_verified or filled_input.visual_inserted,
        )

    guard.record_sent(telegram_id=telegram_user_id, supplier_key=supplier_key)
    print("[1688_CHAT_INPUT] sent_verified=true")
    print("[1688_CHAT_INPUT] manual_required=false")
    return BrowserSendResult(
        True,
        safe_guard_result="allowed",
        confirmation=confirmation.reason,
        message_preview=_clean_text(text)[:160],
        supplier_chat_url=getattr(page, "url", "") or None,
        inserted_verified=True,
    )


async def detect_1688_checkpoint(page: Page) -> bool:
    current_url = (getattr(page, "url", "") or "").lower()
    if any(marker in current_url for marker in ("captcha", "verify", "checkpoint", "baxia")):
        return True
    if any(marker in current_url for marker in ("login.1688.com", "login.taobao.com", "passport.1688.com")):
        return True

    if await _selector_visible(page, BLOCKING_CAPTCHA_SELECTORS + BLOCKING_LOGIN_SELECTORS):
        return True

    try:
        body_text = (await page.locator("body").inner_text(timeout=1_500)).lower()
    except (PlaywrightError, PlaywrightTimeoutError):
        return False

    captcha_hints = CAPTCHA_TEXT_HINTS + (
        "captcha",
        "verification",
        "checkpoint",
        "alibaba group verification page",
        "\u9a8c\u8bc1",
        "\u9a8c\u8bc1\u7801",
        "\u6ed1\u5757",
        "\u62d6\u52a8",
        "\u8bf7\u5b8c\u6210\u9a8c\u8bc1",
        "\u5b89\u5168\u9a8c\u8bc1",
    )
    if any(hint.lower() in body_text for hint in captcha_hints):
        return True

    # Product pages often show non-blocking "login to see more discounts"
    # prompts. Treat login text as blocking only away from the offer page;
    # real login overlays are caught above by password forms and login iframes.
    if _looks_like_product_page_url(current_url):
        return False

    login_hints = LOGIN_TEXT_HINTS + (
        "login",
        "sign in",
        "\u8bf7\u767b\u5f55",
        "\u767b\u5f55\u540d",
        "\u8d26\u53f7\u767b\u5f55",
        "\u4f1a\u5458\u767b\u5f55",
        "\u5bc6\u7801\u767b\u5f55",
    )
    return any(hint.lower() in body_text for hint in login_hints)


class Controller1688:
    async def open_home(self, *, telegram_user_id: int) -> BrowserOpenResult:
        return await self.open_url(telegram_user_id=telegram_user_id, target_url="https://www.1688.com/")

    async def open_url(self, *, telegram_user_id: int, target_url: str) -> BrowserOpenResult:
        browser_opened = False
        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            browser_opened = True
            page = context.pages[0] if context.pages else await context.new_page()
            page_loaded = await self._open_debug_url(page, target_url)
            return BrowserOpenResult(True, browser_opened, page_loaded)
        except Exception as exc:
            logger.warning("1688_browser_open_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            return BrowserOpenResult(False, browser_opened, False, _error_kind(exc))

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        return await browser_session_manager.close_context(telegram_user_id)

    async def save_session_state(self, *, telegram_user_id: int, trigger: str) -> bool:
        path = await browser_session_manager.save_storage_state(telegram_user_id, trigger=trigger)
        return path is not None

    async def read_latest_messages(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
        limit: int = 5,
    ) -> BrowserReadResult:
        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            page = context.pages[0] if context.pages else await context.new_page()
            page = await self._open_supplier_chat(page, supplier_url)
            print(f"[1688_CHAT] opened chat url={getattr(page, 'url', '') or 'unknown'}")
            messages = await get_chat_history(page, limit=limit)
            if not messages:
                return BrowserReadResult(False, [], "chat messages not found")
            return BrowserReadResult(True, messages[-limit:])
        except CheckpointDetectedError:
            return BrowserReadResult(False, [], "captcha_or_checkpoint")
        except Exception as exc:
            logger.warning("1688_chat_read_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            return BrowserReadResult(False, [], _error_kind(exc))

    async def read_chat_messages(
        self,
        *,
        telegram_user_id: int,
        chat_url: str | None = None,
        product_url: str | None = None,
        last_sent_message_zh: str | None = None,
        limit: int = 80,
        diagnostic_task_id: int | None = None,
        read_timeout_seconds: float = NEGOTIATION_CHECK_READ_TIMEOUT_SECONDS,
        read_retry_interval_seconds: float = NEGOTIATION_CHECK_READ_RETRY_INTERVAL_SECONDS,
    ) -> BrowserChatReadResult:
        browser_started = False
        chat_opened = False
        opened_page: Page | None = None
        target_url = chat_url or product_url
        messages: list[BrowserChatMessageCandidate] = []
        context: Any | None = None
        started_at = _utc_timestamp()

        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            browser_started = True
            page = context.pages[0] if context.pages else await context.new_page()
            opened_page = await asyncio.wait_for(
                self._open_supplier_chat_for_read(page, target_url),
                timeout=SUPPLIER_CHAT_OPEN_TIMEOUT_SECONDS,
            )
            chat_opened = True
            print(f"[1688_CHAT] opened chat url={getattr(opened_page, 'url', '') or 'unknown'}")

            if await detect_1688_checkpoint(opened_page):
                raise CheckpointDetectedError("captcha_or_checkpoint")

            await _safe_wait_for_timeout(opened_page, 1_500)
            pages = _safe_context_pages(context)
            blocker_result = await _handle_1688_contact_info_blocker(pages or [opened_page])
            if blocker_result.detected and not blocker_result.returned_to_chat:
                pages = _safe_context_pages(context) or pages or [opened_page]
                pages_count = len(pages)
                frames_count = sum(len(_page_and_child_frames(candidate)) for candidate in pages)
                _write_negotiation_check_reader_diagnostics(
                    task_id=diagnostic_task_id,
                    supplier_chat_url=blocker_result.final_url or getattr(opened_page, "url", "") or chat_url,
                    started_at=started_at,
                    attempts=[],
                    final_status=CONTACT_INFO_BLOCKER_ERROR,
                    pages=pages,
                    messages=[],
                    latest_supplier_messages=[],
                    loading_or_reconnect_detected=False,
                )
                await _save_chat_reader_diagnostics(
                    pages=pages,
                    messages=[],
                    failure_reason=CONTACT_INFO_BLOCKER_ERROR,
                )
                return BrowserChatReadResult(
                    success=False,
                    messages=[],
                    latest_supplier_messages=[],
                    browser_started=browser_started,
                    chat_opened=chat_opened,
                    supplier_chat_url=blocker_result.final_url or getattr(opened_page, "url", "") or chat_url,
                    error=CONTACT_INFO_BLOCKER_ERROR,
                    manual_required=True,
                    pages_count=pages_count,
                    frames_count=frames_count,
                    blocker_detected=True,
                    blocker_type=blocker_result.blocker_type or CONTACT_INFO_BLOCKER_TYPE,
                )
            if blocker_result.detected and blocker_result.returned_to_chat:
                pages = _safe_context_pages(context) or pages or [opened_page]
                opened_page = _select_chat_reader_screenshot_page(pages) or opened_page

            pages_count = len(pages)
            frames_count = sum(len(_page_and_child_frames(candidate)) for candidate in pages)
            resume_result = await _ensure_1688_chat_conversation_selected(
                pages,
                chat_url=chat_url or getattr(opened_page, "url", "") or target_url,
                product_url=product_url,
                last_sent_message_zh=last_sent_message_zh,
            )

            if resume_result.contact_clicked:
                await _safe_wait_for_timeout(opened_page, 1_500)
                pages = _safe_context_pages(context)
                pages_count = len(pages)
                frames_count = sum(len(_page_and_child_frames(candidate)) for candidate in pages)

            retry_result = await _read_chat_messages_with_retry(
                context=context,
                wait_page=opened_page,
                last_sent_message_zh=last_sent_message_zh,
                limit=limit,
                timeout_seconds=read_timeout_seconds,
                retry_interval_seconds=read_retry_interval_seconds,
            )
            messages = retry_result.messages
            latest_supplier_messages = retry_result.latest_supplier_messages
            counts = _chat_message_counts(messages)
            final_status = retry_result.final_status
            independently_ready = bool(
                _clean_text(resume_result.selected_contact_text or "")
                and resume_result.conversation_active
                and not retry_result.loading_or_reconnect_detected
            )
            readiness_proven = bool(messages) or independently_ready
            if resume_result.manual_required and not latest_supplier_messages and not readiness_proven:
                final_status = "manual_required"
            if not latest_supplier_messages and not readiness_proven:
                final_status = "manual_required"

            _write_negotiation_check_reader_diagnostics(
                task_id=diagnostic_task_id,
                supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                started_at=started_at,
                attempts=retry_result.attempts,
                final_status=final_status,
                pages=retry_result.pages,
                messages=messages,
                latest_supplier_messages=latest_supplier_messages,
                loading_or_reconnect_detected=retry_result.loading_or_reconnect_detected,
            )
            diagnostics_counts = await _save_chat_reader_diagnostics(
                pages=retry_result.pages,
                messages=messages,
                failure_reason=None if final_status != "manual_required" else (resume_result.error or "central_messages_not_loaded"),
            )
            _log_chat_read_counts(
                pages_count=retry_result.pages_count,
                frames_count=retry_result.frames_count,
                text_nodes_count=diagnostics_counts["text_nodes"],
                messages=messages,
                latest_supplier_messages=latest_supplier_messages,
            )
            if final_status == "manual_required":
                return BrowserChatReadResult(
                    success=False,
                    messages=messages,
                    latest_supplier_messages=[],
                    browser_started=browser_started,
                    chat_opened=chat_opened,
                    supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                    error=resume_result.error or "central_messages_not_loaded",
                    manual_required=True,
                    pages_count=retry_result.pages_count,
                    frames_count=retry_result.frames_count,
                    own_messages_count=counts["user"],
                    supplier_messages_count=counts["supplier"],
                    system_messages_count=counts["system"],
                    product_card_messages_count=counts["product_card"],
                    no_contact_visible=resume_result.no_contact_selected and not readiness_proven,
                    loading_chat_visible=retry_result.loading_or_reconnect_detected,
                    reconnect_visible=retry_result.loading_or_reconnect_detected,
                    conversation_present=readiness_proven,
                    current_contact_selected=readiness_proven,
                    active_contact_text=resume_result.selected_contact_text or "",
                    chat_history_loaded=readiness_proven,
                    central_message_area_found=readiness_proven,
                    final_readiness_reason=resume_result.error or final_status or "chat_not_ready",
                    ignored_feedback_marker_count=retry_result.ignored_feedback_marker_count,
                )
            return BrowserChatReadResult(
                success=True,
                messages=messages,
                latest_supplier_messages=latest_supplier_messages,
                browser_started=browser_started,
                chat_opened=chat_opened,
                supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                pages_count=retry_result.pages_count,
                frames_count=retry_result.frames_count,
                own_messages_count=counts["user"],
                supplier_messages_count=counts["supplier"],
                system_messages_count=counts["system"],
                product_card_messages_count=counts["product_card"],
                no_contact_visible=resume_result.no_contact_selected and not readiness_proven,
                loading_chat_visible=False,
                reconnect_visible=False,
                conversation_present=readiness_proven,
                current_contact_selected=readiness_proven,
                active_contact_text=resume_result.selected_contact_text or "",
                chat_history_loaded=readiness_proven,
                central_message_area_found=readiness_proven,
                final_readiness_reason="ready",
                ignored_feedback_marker_count=retry_result.ignored_feedback_marker_count,
            )
        except asyncio.TimeoutError:
            failure_reason = "chat_open_timeout"
            pages = _safe_context_pages(getattr(opened_page, "context", None) if opened_page is not None else context)
            diagnostics_counts = await _save_chat_reader_diagnostics(
                pages=pages,
                messages=messages,
                failure_reason=failure_reason,
            )
            _write_negotiation_check_reader_diagnostics(
                task_id=diagnostic_task_id,
                supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                started_at=started_at,
                attempts=[],
                final_status=failure_reason,
                pages=pages,
                messages=messages,
                latest_supplier_messages=[],
                loading_or_reconnect_detected=False,
            )
            _log_chat_read_counts(
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
                text_nodes_count=diagnostics_counts["text_nodes"],
                messages=messages,
                latest_supplier_messages=[],
            )
            return BrowserChatReadResult(
                success=False,
                messages=messages,
                latest_supplier_messages=[],
                browser_started=browser_started,
                chat_opened=chat_opened,
                error=failure_reason,
                manual_required=True,
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
            )
        except CheckpointDetectedError:
            failure_reason = "captcha_or_checkpoint"
            pages = _safe_context_pages(getattr(opened_page, "context", None) if opened_page is not None else context)
            diagnostics_counts = await _save_chat_reader_diagnostics(
                pages=pages,
                messages=messages,
                failure_reason=failure_reason,
            )
            _write_negotiation_check_reader_diagnostics(
                task_id=diagnostic_task_id,
                supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                started_at=started_at,
                attempts=[],
                final_status=failure_reason,
                pages=pages,
                messages=messages,
                latest_supplier_messages=[],
                loading_or_reconnect_detected=False,
            )
            _log_chat_read_counts(
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
                text_nodes_count=diagnostics_counts["text_nodes"],
                messages=messages,
                latest_supplier_messages=[],
            )
            return BrowserChatReadResult(
                success=False,
                messages=messages,
                latest_supplier_messages=[],
                browser_started=browser_started,
                chat_opened=chat_opened,
                error=failure_reason,
                manual_required=True,
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
            )
        except Exception as exc:
            failure_reason = _error_kind(exc)
            logger.warning("1688_chat_read_failed telegram_user_id=%s error=%s", telegram_user_id, failure_reason)
            pages = _safe_context_pages(getattr(opened_page, "context", None) if opened_page is not None else context)
            diagnostics_counts = await _save_chat_reader_diagnostics(
                pages=pages,
                messages=messages,
                failure_reason=failure_reason,
            )
            _write_negotiation_check_reader_diagnostics(
                task_id=diagnostic_task_id,
                supplier_chat_url=getattr(opened_page, "url", "") or chat_url,
                started_at=started_at,
                attempts=[],
                final_status=failure_reason,
                pages=pages,
                messages=messages,
                latest_supplier_messages=[],
                loading_or_reconnect_detected=False,
            )
            _log_chat_read_counts(
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
                text_nodes_count=diagnostics_counts["text_nodes"],
                messages=messages,
                latest_supplier_messages=[],
            )
            return BrowserChatReadResult(
                success=False,
                messages=messages,
                latest_supplier_messages=[],
                browser_started=browser_started,
                chat_opened=chat_opened,
                error=failure_reason,
                manual_required=True,
                pages_count=len(pages),
                frames_count=sum(len(_page_and_child_frames(candidate)) for candidate in pages),
            )

    async def fill_message_draft(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
        message_text: str,
    ) -> BrowserSendResult:
        return await self.send_message(
            telegram_user_id=telegram_user_id,
            supplier_url=supplier_url,
            message_text=message_text,
            allow_send=False,
            dry_run=True,
        )

    async def send_message(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
        message_text: str,
        allow_send: bool,
        dry_run: bool,
    ) -> BrowserSendResult:
        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                page = await asyncio.wait_for(
                    self._open_supplier_chat(page, supplier_url),
                    timeout=SUPPLIER_CHAT_OPEN_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "1688_chat_open_timeout telegram_user_id=%s timeout_seconds=%s",
                    telegram_user_id,
                    SUPPLIER_CHAT_OPEN_TIMEOUT_SECONDS,
                )
                print("[1688_CHAT] insert_verified=false")
                print("[1688_CHAT] send_attempted=false")
                print("[1688_CHAT] final_status=manual_required reason=chat_open_timeout")
                return _manual_required_result(message_text)
            except RuntimeError as exc:
                if _is_chat_open_failure(exc):
                    logger.warning(
                        "1688_chat_open_failed telegram_user_id=%s reason=%s",
                        telegram_user_id,
                        _error_kind(exc),
                    )
                    print("[1688_CHAT] insert_verified=false")
                    print("[1688_CHAT] send_attempted=false")
                    print("[1688_CHAT] final_status=manual_required reason=chat_open_failed")
                    return _manual_required_result(message_text)
                raise
            chat_url = getattr(page, "url", "") or None
            print(f"[1688_CHAT] opened chat url={chat_url or 'unknown'}")
            if await detect_1688_checkpoint(page):
                print("[1688_CHAT] final_status=failed reason=captcha_or_checkpoint")
                return BrowserSendResult(False, error="captcha_or_checkpoint", supplier_chat_url=chat_url)
            try:
                filled_input = await asyncio.wait_for(
                    self._fill_message_input(page, message_text),
                    timeout=SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS,
                )
                input_locator = _filled_input_locator(filled_input)
                print("[1688_CHAT_INPUT] send_attempt=true" if (allow_send and not dry_run) else "[1688_CHAT_INPUT] send_attempt=false")
                print("[1688_CHAT_INPUT] send_attempted=true" if (allow_send and not dry_run) else "[1688_CHAT_INPUT] send_attempted=false")
            except asyncio.TimeoutError:
                logger.warning(
                    "1688_chat_input_detection_timeout telegram_user_id=%s timeout_seconds=%s",
                    telegram_user_id,
                    SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS,
                )
                print("[1688_CHAT_INPUT] send_attempt=false")
                print("[1688_CHAT_INPUT] send_attempted=false")
                print("[1688_CHAT_INPUT] validation_error=none")
                print("[1688_CHAT_INPUT] sent_verified=false")
                print("[1688_CHAT_INPUT] manual_required=true")
                print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
                return _manual_required_result(message_text, supplier_chat_url=chat_url)
            except (ChatInputNotFoundError, MessageComposeError):
                print("[1688_CHAT_INPUT] send_attempt=false")
                print("[1688_CHAT_INPUT] send_attempted=false")
                print("[1688_CHAT_INPUT] validation_error=none")
                print("[1688_CHAT_INPUT] sent_verified=false")
                print("[1688_CHAT_INPUT] manual_required=true")
                print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
                return _manual_required_result(message_text, supplier_chat_url=chat_url)

            if dry_run or not allow_send:
                print("[1688_CHAT_INPUT] validation_error=none")
                print("[1688_CHAT_INPUT] sent_verified=false")
                print("[1688_CHAT_INPUT] manual_required=false")
                return BrowserSendResult(
                    True,
                    dry_run=True,
                    confirmation="draft_filled",
                    supplier_chat_url=chat_url,
                    inserted_verified=filled_input.inserted_verified or filled_input.visual_inserted,
                )

            confirmation = await _send_inserted_message(page, filled_input, message_text)
            validation_error = _validation_error_from_confirmation(confirmation.reason)
            editor_state_registered = _editor_state_registered_after_send(filled_input, confirmation)
            print(f"[1688_CHAT_INPUT] editor_state_registered={str(editor_state_registered).lower()}")
            print(f"[1688_CHAT_INPUT] validation_error={validation_error or 'none'}")
            if validation_error == "please_enter_text":
                await _save_editor_state_debug(
                    page,
                    filled_input=filled_input,
                    message_text=message_text,
                    validation_error=validation_error,
                )
            if not confirmation.confirmed:
                print("[1688_CHAT_INPUT] sent_verified=false")
                print("[1688_CHAT_INPUT] manual_required=true")
                print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
                manual_reason = (
                    EDITOR_STATE_NOT_REGISTERED_REASON
                    if filled_input.visual_inserted and not editor_state_registered
                    else SEND_MANUAL_REQUIRED_REASON
                )
                return BrowserSendResult(
                    False,
                    error=MANUAL_REQUIRED_STATUS,
                    confirmation=confirmation.reason,
                    message_preview=_clean_text(message_text)[:160],
                    status="manual_required",
                    message_for_supplier=message_text,
                    reason=manual_reason,
                    supplier_chat_url=chat_url,
                    inserted_verified=filled_input.inserted_verified or filled_input.visual_inserted,
                )

            print("[1688_CHAT_INPUT] sent_verified=true")
            print("[1688_CHAT_INPUT] manual_required=false")
            return BrowserSendResult(
                True,
                confirmation=confirmation.reason,
                message_preview=_clean_text(message_text)[:160],
                supplier_chat_url=chat_url,
                inserted_verified=True,
            )
        except Exception as exc:
            logger.warning("1688_chat_send_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            print("[1688_CHAT_INPUT] sent_verified=false")
            print("[1688_CHAT_INPUT] manual_required=true")
            print(f"[1688_CHAT_INPUT] diagnostics_path={CHAT_COMPOSER_DIAGNOSTICS_PATH}", flush=True)
            return BrowserSendResult(False, error=_error_kind(exc))

    async def open_supplier_chat_page(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
    ) -> BrowserChatPageResult:
        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            page = context.pages[0] if context.pages else await context.new_page()
            page = await self._open_supplier_chat(page, supplier_url)
            print(f"[1688_CHAT] opened chat url={getattr(page, 'url', '') or 'unknown'}")
            if await detect_1688_checkpoint(page):
                print("[1688_CHAT] final_status=failed reason=captcha_or_checkpoint")
                return BrowserChatPageResult(False, page=page, error="captcha_or_checkpoint")
            return BrowserChatPageResult(True, page=page)
        except Exception as exc:
            logger.warning("1688_open_supplier_chat_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            print(f"[1688_CHAT] final_status=failed reason={_error_kind(exc)}")
            return BrowserChatPageResult(False, error=_error_kind(exc))

    async def run_debug_session(
        self,
        *,
        telegram_user_id: int,
        target_url: str,
        collect_diagnostics: Callable[[Page], Awaitable[TDiagnostics]],
        should_wait_for_manual_action: Callable[[TDiagnostics], bool] | None = None,
        manual_action_wait_seconds: int = 60,
    ) -> BrowserDebugSessionResult[TDiagnostics]:
        browser_opened = False
        page_loaded = False

        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            browser_opened = True
            page = context.pages[0] if context.pages else await context.new_page()
            page_loaded = await self._open_debug_url(page, target_url)
            diagnostics = await collect_diagnostics(page)

            if should_wait_for_manual_action and should_wait_for_manual_action(diagnostics):
                await page.wait_for_timeout(max(0, manual_action_wait_seconds) * 1000)
                page_loaded = await self._wait_for_debug_page_settled(page) or page_loaded
                diagnostics = await collect_diagnostics(page)

            return BrowserDebugSessionResult(
                success=True,
                browser_opened=browser_opened,
                page_loaded=page_loaded,
                diagnostics=diagnostics,
            )
        except Exception as exc:
            logger.warning("1688_browser_debug_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            return BrowserDebugSessionResult(
                success=False,
                browser_opened=browser_opened,
                page_loaded=page_loaded,
                error=_error_kind(exc),
            )

    async def run_current_or_home_session(
        self,
        *,
        telegram_user_id: int,
        collect_diagnostics: Callable[[Page], Awaitable[TDiagnostics]],
    ) -> BrowserDebugSessionResult[TDiagnostics]:
        browser_opened = False
        page_loaded = False
        try:
            context = await browser_session_manager.get_context(telegram_user_id)
            browser_opened = True
            page = context.pages[0] if context.pages else await context.new_page()
            current_url = getattr(page, "url", "") or ""
            if not current_url or current_url == "about:blank":
                page_loaded = await self._open_debug_url(page, "https://www.1688.com/")
            else:
                page_loaded = True

            diagnostics = await collect_diagnostics(page)
            return BrowserDebugSessionResult(
                success=True,
                browser_opened=browser_opened,
                page_loaded=page_loaded,
                diagnostics=diagnostics,
            )
        except Exception as exc:
            logger.warning("1688_browser_status_failed telegram_user_id=%s error=%s", telegram_user_id, _error_kind(exc))
            return BrowserDebugSessionResult(
                success=False,
                browser_opened=browser_opened,
                page_loaded=page_loaded,
                error=_error_kind(exc),
            )

    async def _open_supplier_chat(self, page: Page, supplier_url: str | None) -> Page:
        target_url = supplier_url or "https://www.1688.com/"
        current_url = getattr(page, "url", "") or ""
        if _looks_like_chat_url(current_url) and _chat_url_matches_supplier(current_url, supplier_url):
            return page

        existing_chat_page = _find_existing_chat_page(page.context, supplier_url)
        if existing_chat_page is not None:
            return existing_chat_page

        await page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_load_state("domcontentloaded", timeout=15_000)

        if await detect_1688_checkpoint(page):
            return page

        current_url = getattr(page, "url", "") or ""
        if _looks_like_chat_url(current_url) and _chat_url_matches_supplier(current_url, supplier_url):
            return page

        existing_chat_page = _find_existing_chat_page(page.context, supplier_url)
        if existing_chat_page is not None:
            return existing_chat_page

        context = page.context
        chat_page = await _open_air_chat_from_entry_selectors(page, context)
        if chat_page is not None:
            return chat_page

        raise RuntimeError("chat page not opened")

    async def _open_supplier_chat_for_read(self, page: Page, supplier_url: str | None) -> Page:
        try:
            return await self._open_supplier_chat(page, supplier_url)
        except RuntimeError:
            detection = _detect_contact_info_blocker_from_snapshot(
                page_url=getattr(page, "url", "") or "",
                visible_text=await _visible_text_from_context(page),
            )
            if detection.blocker_detected:
                return page
            raise

    async def _extract_message_texts(self, page: Page, *, limit: int) -> list[str]:
        return await _extract_message_texts_from_page(page, limit=limit)

    async def _fill_message_input(self, page: Page, message_text: str) -> _FilledChatInput:
        return await _fill_message_input_on_page(page, message_text)

    async def _click_send(self, page: Page) -> bool:
        return await _click_send_on_page(page)

    async def _open_debug_url(self, page: Page, target_url: str) -> bool:
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
            return await self._wait_for_debug_page_settled(page)
        except PlaywrightTimeoutError:
            await self._wait_for_debug_page_settled(page)
            return False

    async def _wait_for_debug_page_settled(self, page: Page) -> bool:
        loaded = True
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10_000)
        except PlaywrightTimeoutError:
            loaded = False

        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
        except PlaywrightTimeoutError:
            pass

        await page.wait_for_timeout(1_000)
        return loaded


CHAT_READER_MESSAGE_SCAN_JS = r"""
() => {
  const selectors = [
    '.message-list .message-item',
    '.im-message',
    '.ww-message',
    '[data-role*="message"]',
    '[class*="message"]',
    '[class*="Message"]',
    '[class*="msg"]',
    '[class*="Msg"]',
    '[class*="bubble"]',
    '[class*="Bubble"]',
    '[class*="chat"]',
    '[class*="Chat"]',
    '[class*="chat-item"]',
    '[class*="ChatItem"]',
    '[class*="content"]',
    '[class*="Content"]',
    '[class*="text"]',
    '[class*="Text"]',
    '[class*="im"]',
    '[class*="IM"]',
    '[class*="dialog-item"]',
    '[class*="conversation-item"]',
    '[class*="ww-chat"]',
    '[class*="im-chat"]',
    'div',
    'span'
  ].join(',');

  function clean(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }

  function attr(el, name) {
    try { return el.getAttribute(name) || ''; } catch (_) { return ''; }
  }

  function childTextNodes(el) {
    const pieces = [];
    try {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode()) && pieces.length < 20) {
        const text = clean(node.nodeValue || '');
        if (text) pieces.push(text);
      }
    } catch (_) {}
    return clean(pieces.join(' '));
  }

  function textForElement(el) {
    const values = [
      el && 'innerText' in el ? el.innerText : '',
      el && 'textContent' in el ? el.textContent : '',
      childTextNodes(el),
      attr(el, 'aria-label'),
      attr(el, 'title')
    ];
    for (const value of values) {
      const text = clean(value);
      if (text) return text;
    }
    return '';
  }

  function cssEscape(value) {
    try {
      if (window.CSS && CSS.escape) return CSS.escape(String(value));
    } catch (_) {}
    return String(value || '').replace(/[^a-zA-Z0-9_-]/g, '\\$&');
  }

  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 2 || rect.height < 2) return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (!style) return true;
    return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') > 0.01;
  }

  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      top: Math.round(rect.top),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      bottom: Math.round(rect.bottom)
    };
  }

  function rectInside(inner, outer) {
    if (!inner || !outer) return false;
    const centerX = inner.left + inner.width / 2;
    const centerY = inner.top + inner.height / 2;
    return centerX >= outer.left && centerX <= outer.right && centerY >= outer.top && centerY <= outer.bottom;
  }
  function rectOverlaps(inner, outer) {
    if (!inner || !outer) return false;
    const overlapWidth = Math.max(0, Math.min(inner.right, outer.right) - Math.max(inner.left, outer.left));
    const overlapHeight = Math.max(0, Math.min(inner.bottom, outer.bottom) - Math.max(inner.top, outer.top));
    return overlapWidth >= Math.min(12, Math.max(2, inner.width * 0.2)) &&
      overlapHeight >= Math.min(10, Math.max(2, inner.height * 0.2));
  }

  function composerAreaRect() {
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const editables = Array.from(document.querySelectorAll(
      'textarea,input,[contenteditable="true"],[contenteditable="plaintext-only"],[role="textbox"]'
    )).filter(visible);
    const editable = editables
      .map((el) => ({el, rect: rectPayload(el)}))
      .filter((item) => item.rect.top >= height * 0.45)
      .sort((a, b) => b.rect.bottom - a.rect.bottom || b.rect.width - a.rect.width)[0];
    if (!editable) return null;
    let best = editable.rect;
    let current = editable.el.parentElement;
    while (current && current.nodeType === Node.ELEMENT_NODE) {
      if (!visible(current)) break;
      const rect = rectPayload(current);
      if (rect.height > 260 || rect.width > (window.innerWidth || 1200) * 0.9) break;
      if (rect.top >= height * 0.45 && rect.width >= best.width) best = rect;
      current = current.parentElement;
    }
    return best;
  }

  function plausibleCentralPanelRect(rect, composerRect) {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    return !!rect && rect.width >= 240 && rect.height >= 140 &&
      rect.right >= Math.max(420, width * 0.38) && rect.left <= width * 0.72 &&
      rect.width <= width * 0.82 && rect.bottom >= 100 && rect.top <= height - 40 &&
      (!composerRect || rect.top < composerRect.top);
  }

  function centralPanelFor(el, composerRect) {
    const panelRe = /(message-list|ww_message|chat-history|conversation-content|chat-content|dialog-list|msg-list|rc-scrollbars-view)/i;
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE) {
      const marker = `${String(current.className || '')} ${String(current.id || '')} ${attr(current, 'role')} ${attr(current, 'data-role')}`;
      if (panelRe.test(marker) && visible(current)) {
        const rect = rectPayload(current);
        if (plausibleCentralPanelRect(rect, composerRect)) return current;
      }
      current = current.parentElement;
    }
    const selectors = '.message-list,.ww_message,[class*="message-list"],[class*="chat-history"],[class*="conversation-content"],[class*="chat-content"],[class*="dialog-list"],[class*="msg-list"],[class*="rc-scrollbars-view"]';
    for (const panel of Array.from(document.querySelectorAll(selectors)).slice(0, 200)) {
      if (!visible(panel)) continue;
      const rect = rectPayload(panel);
      if (plausibleCentralPanelRect(rect, composerRect)) return panel;
    }
    const timestampRe = /(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?/;
    for (const anchor of Array.from(document.querySelectorAll('div,span,time')).slice(0, 2400)) {
      if (!visible(anchor)) continue;
      const directText = clean(Array.from(anchor.childNodes || [])
        .filter((node) => node && node.nodeType === Node.TEXT_NODE)
        .map((node) => node.nodeValue || '').join(' '));
      if (!timestampRe.test(directText)) continue;
      let current = anchor.parentElement;
      let best = null;
      while (current && current.nodeType === Node.ELEMENT_NODE) {
        if (!visible(current)) break;
        const rect = rectPayload(current);
        if (plausibleCentralPanelRect(rect, composerRect)) best = current;
        if (rect.width > (window.innerWidth || 1200) * 0.82) break;
        current = current.parentElement;
      }
      if (best) return best;
    }
    return null;
  }

  function ancestorClassNames(el) {
    const names = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && names.length < 8) {
      const className = String(current.className || '').trim();
      const id = String(current.id || '').trim();
      const role = attr(current, 'role');
      const tag = current.tagName ? current.tagName.toLowerCase() : '';
      const parts = [tag, className, id ? `#${id}` : '', role ? `[role=${role}]` : ''].filter(Boolean);
      if (parts.length) names.push(parts.join(' '));
      current = current.parentElement;
    }
    return names;
  }

  function ancestorMarker(el) {
    return ancestorClassNames(el).join(' ');
  }

  function selectorPath(el) {
    const parts = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && parts.length < 7) {
      let part = current.tagName ? current.tagName.toLowerCase() : 'unknown';
      if (current.id) {
        part += '#' + cssEscape(current.id);
        parts.unshift(part);
        break;
      }
      const classNames = String(current.className || '')
        .split(/\s+/)
        .filter(Boolean)
        .slice(0, 3);
      if (classNames.length) part += '.' + classNames.map((name) => cssEscape(name)).join('.');
      const parent = current.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter((child) => child.tagName === current.tagName);
        if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(current) + 1})`;
      }
      parts.unshift(part);
      current = parent;
    }
    return parts.join(' > ');
  }

  function hasAncestorMatching(el, re, maxDepth = 8) {
    let current = el;
    let depth = 0;
    while (current && current.nodeType === Node.ELEMENT_NODE && depth < maxDepth) {
      const marker = [
        current.tagName || '',
        String(current.className || ''),
        String(current.id || ''),
        attr(current, 'role'),
        attr(current, 'aria-label'),
        attr(current, 'data-role')
      ].join(' ');
      if (re.test(marker)) return current;
      current = current.parentElement;
      depth += 1;
    }
    return null;
  }

  function insideComposer(rect, composerRect) {
    return rectOverlaps(rect, composerRect);
  }

  function outsideConversationChrome(el, rect) {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const marker = ancestorMarker(el);
    if (/(search|finder|\u641c\u7d22|\u67e5\u627e)/i.test(marker)) return true;
    if (/(nav|navbar|menu|toolbar|header|footer|tabs?|tabbar)/i.test(marker) && rect.bottom < 160) return true;
    if (/(sidebar|side-bar|contact-list|conversation-list|session-list|recent-list|member-list|shop-list)/i.test(marker) && rect.right < width * 0.42) {
      return true;
    }
    return false;
  }

  function candidateZone(el, rect, insideCentralPanel, centralPanelRect, composerRect) {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const marker = [
      String(el.className || ''),
      String(el.id || ''),
      attr(el, 'role'),
      attr(el, 'data-role'),
      attr(el, 'aria-label'),
      ancestorMarker(el)
    ].join(' ');
    if (insideComposer(rect, composerRect)) return 'input_composer';
    if (/(right-column|rightoperate|right-operate|ai-panel|aibuy|smart-finding|settings|download|client|\u667a\u80fd\u627e\u54c1)/i.test(marker)) {
      return 'right_ai_panel';
    }
    if (rect.left >= width * 0.78 && !/(message|msg|bubble|chat|dialog|ww_message|im-message)/i.test(marker)) {
      return 'right_ai_panel';
    }
    if (insideCentralPanel) return 'central_chat';
    if (/(contact-list|conversation-list|session-list|recent-list|member-list|shop-list|ww_conversation|ww_user_panel|\u4f1a\u8bdd|\u8054\u7cfb|\u6700\u8fd1)/i.test(marker)) {
      const leftBoundary = centralPanelRect ? centralPanelRect.left : Math.max(300, width * 0.25);
      if (rect.right <= leftBoundary) return 'left_contact_list';
    }
    if (rect.right <= Math.max(260, width * 0.22) && !/(message-list|ww_message|chat-history|bubble|message-item|msg-item)/i.test(marker)) {
      return 'left_contact_list';
    }
    if (/(header|title|toolbar|navbar|tabs?|tabbar|\u6807\u9898)/i.test(marker) && rect.bottom < 180) {
      return 'header';
    }
    if (rect.bottom < 120 && !/(message|msg|bubble|chat|dialog|ww_message|im-message)/i.test(marker)) {
      return 'header';
    }
    if (
      rect.left >= Math.max(220, width * 0.16) &&
      rect.right <= width * 0.9 &&
      rect.top >= 70 &&
      rect.bottom <= height - 60
    ) {
      return 'central_chat';
    }
    if (/(message-list|ww_message|im-message|chat-history|message-item|msg-item|bubble|dialog-item|\u6d88\u606f|\u804a\u5929|\u5bf9\u8bdd)/i.test(marker)) {
      return 'central_chat';
    }
    return 'unknown';
  }

  function looksInsideConversation(el, rect, text, zone, composerRect) {
    if (!el || !text) return false;
    const tag = el.tagName ? el.tagName.toLowerCase() : '';
    if (tag === 'body' || tag === 'html' || tag === 'script' || tag === 'style') return false;
    if (insideComposer(rect, composerRect)) return false;
    if (outsideConversationChrome(el, rect)) return false;
    if (zone !== 'central_chat') return false;

    const marker = [
      String(el.className || ''),
      String(el.id || ''),
      attr(el, 'role'),
      attr(el, 'data-role'),
      ancestorMarker(el)
    ].join(' ');
    const chatRe = /(message|msg|bubble|chat|dialog|conversation|session|im|ww|talk|history|record|content|scroll|\u6d88\u606f|\u804a\u5929|\u5bf9\u8bdd)/i;

    const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;
    const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 900;
    if (rect.width > viewportWidth * 0.92 && text.length > 80) return false;
    if (rect.height > viewportHeight * 0.65 && text.length > 120) return false;
    if (!chatRe.test(marker) && (text.length > 120 || rect.height > 160 || rect.width > 620)) return false;
    return true;
  }

  function looksLikeProductCard(el, text, className) {
    const haystack = `${text} ${className} ${attr(el, 'href')} ${attr(el, 'data-spm')}`.toLowerCase();
    const hasOfferLink = !!(el.querySelector && el.querySelector('a[href*="/offer/"], a[href*="detail.1688.com"]'));
    const images = el.querySelector ? Array.from(el.querySelectorAll('img')) : [];
    const productImage = images.some((image) => {
      const rect = image.getBoundingClientRect ? image.getBoundingClientRect() : null;
      const marker = `${String(image.className || '')} ${attr(image, 'alt')} ${attr(image, 'src')}`.toLowerCase();
      return /(product|offer|goods|sku|item|\u5546\u54c1|\u8d27\u54c1)/i.test(marker) || (rect && rect.width >= 64 && rect.height >= 64);
    });
    const productCardMarker = /(product-card|offer-card|goods-card|sku-card|item-card|\u5546\u54c1\u5361|\u8d27\u54c1\u5361)/i.test(haystack);
    const productWord = /(offer|product|item|card|goods|sku|\u5546\u54c1|\u4ef7\u683c|\u8d27\u54c1)/i.test(haystack);
    const priceLike = /(?:¥|￥|\u5143|rmb|cny)\s*\d|\d+(?:[.,]\d+)?\s*(?:\u5143|rmb|cny)/i.test(text);
    return hasOfferLink || productCardMarker || (productImage && (productWord || priceLike));
  }

  // Central-column geometry is useful fallback evidence, but it is not proof
  // that embedded assistant or commerce UI is a chat message.  Classify the
  // nearest structural owner and keep stable message metadata when available.
  function stableMessageId(owner) {
    if (!owner) return '';
    for (const name of ['data-message-id', 'data-msg-id', 'data-msgid', 'message-id', 'msg-id']) {
      const value = clean(attr(owner, name));
      if (value) return `${name}:${value}`;
    }
    const elementId = clean(String(owner.id || ''));
    return elementId ? `id:${elementId}` : '';
  }

  function messageTimestamp(owner) {
    if (!owner) return '';
    const timestampRe = /^(?:(?:(?:19|20)\d{2}[-/.\u5e74]\d{1,2}(?:[-/.\u6708]\d{1,2}\u65e5?)?|\d{1,2}[-/.\u6708]\d{1,2}\u65e5?|\u4eca\u5929|\u6628\u5929|\u524d\u5929|\u661f\u671f[\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u65e5\u5929])\s*)?\d{1,2}:\d{2}(?::\d{2})?$|^\d{10,13}$/;
    const nodes = [
      owner,
      ...Array.from(owner.querySelectorAll ? owner.querySelectorAll(
        'time,[datetime],[data-time],[data-timestamp],.time,.timestamp,[class*="time"]'
      ) : []).slice(0, 80)
    ];
    for (const node of nodes) {
      for (const value of [
        attr(node, 'datetime'),
        attr(node, 'data-time'),
        attr(node, 'data-timestamp'),
        attr(node, 'title'),
        textForElement(node)
      ]) {
        const candidate = clean(value);
        if (candidate && timestampRe.test(candidate)) return candidate;
      }
    }
    return '';
  }

  function messageOwner(el) {
    const richTemplateRe = /(im-template-msg|dx-msg-wrap|template-msg|rich-template|tpl-(?:msg|wrap|card))/i;
    const productCardRe = /(product-card|offer-card|goods-card|sku-card|item-card|offeritem|offer-info|offerinfo|subinfo)/i;
    const commerceCardRe = /(commerce-card|coupon-card|promotion-card|marketing-card|trade-card)/i;
    const assistantUiRe = /(?:ai[-_ ]?assistant|assistant[-_ ]?(?:panel|card|module|widget)|intelligent[-_ ]?(?:assistant|recommend(?:ation)?)|smart[-_ ]?(?:assistant|recommend(?:ation)?)|aibuy|copilot)/i;
    const recommendationCardRe = /(?:recommend(?:ation)?[-_ ]?(?:card|panel|module|widget|container|section)|suggest(?:ion|ed)?[-_ ]?(?:card|panel|module|widget))/i;
    const quickActionRe = /(?:quick[-_ ]?(?:action|reply)|suggested[-_ ]?reply|shortcut[-_ ]?(?:action|reply)|message[-_ ]?toolbar|action[-_ ]?(?:bar|list|toolbar))/i;
    const systemRe = /(?:system-message|system-notice|notice-message|message-notice|message-divider|time-divider|system-banner|notice-banner|announcement|toast|alert-banner)/i;
    const messageRowRe = /(?:message-item-line|message-item|message-row|msg-row|im-message|ww-message|chat-message|msg-item|dialog-item|conversation-item)/i;
    const descriptor = (owner, kind) => ({
      kind,
      selector: owner ? selectorPath(owner) : '',
      className: owner ? String(owner.className || '') : '',
      messageId: stableMessageId(owner),
      timestamp: messageTimestamp(owner)
    });
    let current = el;
    let messageRow = null;
    let depth = 0;
    while (current && current.nodeType === Node.ELEMENT_NODE && depth < 12) {
      const marker = [
        String(current.className || ''),
        String(current.id || ''),
        attr(current, 'role'),
        attr(current, 'data-role')
      ].join(' ');
      if (richTemplateRe.test(marker)) return descriptor(current, 'rich_template');
      if (productCardRe.test(marker)) return descriptor(current, 'product_card');
      if (commerceCardRe.test(marker)) return descriptor(current, 'commerce_card');
      if (assistantUiRe.test(marker)) return descriptor(current, 'assistant_ui');
      if (recommendationCardRe.test(marker)) return descriptor(current, 'recommendation_card');
      if (quickActionRe.test(marker)) return descriptor(current, 'quick_action');
      if (systemRe.test(marker)) return descriptor(current, 'system_message');
      if (!messageRow && messageRowRe.test(marker)) messageRow = current;
      current = current.parentElement;
      depth += 1;
    }
    // The scanned element can be the generic row itself.  Inspect its payload
    // so a row wrapper cannot launder an embedded non-message component.
    if (messageRow && messageRow.querySelector) {
      const richPayload = messageRow.querySelector('.im-template-msg,.dx-msg-wrap,[class*="template-msg"],[class*="rich-template"]');
      if (richPayload) return descriptor(richPayload, 'rich_template');
      const productPayload = messageRow.querySelector('[class*="product-card"],[class*="offer-card"],[class*="goods-card"],[class*="offerItem"],[class*="offerInfo"],[class*="subInfo"]');
      if (productPayload) return descriptor(productPayload, 'product_card');
      const assistantPayload = messageRow.querySelector('[class*="ai-assistant"],[class*="assistant-panel"],[class*="assistant-card"],[class*="intelligent-recommend"],[class*="smart-recommend"],[class*="aibuy"],[data-role*="assistant"]');
      if (assistantPayload) return descriptor(assistantPayload, 'assistant_ui');
      const recommendationPayload = messageRow.querySelector('[class*="recommendation-card"],[class*="recommendation-panel"],[class*="recommend-card"],[class*="recommend-panel"],[class*="suggestion-card"],[data-role*="recommend"]');
      if (recommendationPayload) return descriptor(recommendationPayload, 'recommendation_card');
      const systemPayload = messageRow.querySelector('[class*="system-notice"],[class*="notice-banner"],[class*="system-banner"],[class*="announcement"],[role="status"],[role="alert"]');
      if (systemPayload) return descriptor(systemPayload, 'system_message');
    }
    return messageRow ? descriptor(messageRow, 'conversational_message') : descriptor(null, 'unknown');
  }

  function explicitNonMessageOwner(kind) {
    return ['rich_template', 'product_card', 'commerce_card', 'assistant_ui',
      'recommendation_card', 'quick_action', 'system_message'].includes(kind);
  }

  function rejectText(rawText, text) {
    if (!text || text.length < 1 || text.length > 2000) return true;
    const lines = String(rawText || '').split(/\n+/).map((line) => line.trim()).filter(Boolean);
    if (lines.length > 20 && text.length > 1500) return true;
    const lowered = text.toLowerCase();
    const promptOnly = [
      '\u8bf7\u8f93\u5165\u6d88\u606f',
      '\u8bf7\u8f93\u5165',
      'please enter',
      '\u043f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430'
    ];
    if (promptOnly.some((value) => lowered === value || lowered.startsWith(value + ' '))) return true;
    if (/^(send|\u53d1\u9001|\u53d1\u9001\u6d88\u606f|\u641c\u7d22|\u67e5\u627e|\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c)$/i.test(text)) return true;
    return false;
  }

  function senderRect(el, fallbackRect) {
    const re = /(message|msg|bubble|chat-item|dialog-item|conversation-item|im-message|ww-message|item|cell|row)/i;
    let current = el;
    const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;
    while (current && current.nodeType === Node.ELEMENT_NODE) {
      const marker = `${String(current.className || '')} ${String(current.id || '')} ${attr(current, 'role')} ${attr(current, 'data-role')}`;
      if (re.test(marker)) {
        const rect = current.getBoundingClientRect();
        if (rect && rect.width >= fallbackRect.width && rect.width < viewportWidth * 0.88 && rect.height < 260) {
          return rectPayload(current);
        }
      }
      current = current.parentElement;
    }
    return fallbackRect;
  }

  function guessSender(el, text, rect, messageType) {
    const className = String(el.className || '');
    const marker = [
      className,
      String(el.id || ''),
      attr(el, 'role'),
      attr(el, 'data-role'),
      attr(el, 'data-sender'),
      attr(el, 'data-from'),
      attr(el, 'aria-label')
    ].join(' ');
    const fullMarker = `${marker} ${ancestorMarker(el)}`;
    const systemRe = /(system|notice|tips?|time|divider|timestamp|recall|\u7cfb\u7edf|\u63d0\u793a|\u5b89\u5168\u63d0\u9192|\u5df2\u8bfb|\u672a\u8bfb|\u4ee5\u4e0a\u662f\u5386\u53f2)/i;
    const systemTextRe = /^\s*(\u4ee5\u4e0a\u662f\u5386\u53f2\u6d88\u606f|\u4ee5\u4e0b\u662f\u65b0\u6d88\u606f|\u6d88\u606f\u5df2\u64a4\u56de|\u5df2\u64a4\u56de|\u7cfb\u7edf\u6d88\u606f)\s*$/;
    if (messageType === 'system' || messageType === 'product_card' || systemRe.test(fullMarker) || systemTextRe.test(text)) {
      return { guess: 'system', reason: 'system_marker' };
    }

    const ownRe = /(self|own|mine|from-me|from_me|me\b|right|send|sent|out|outgoing|buyer|customer|user|my-message|is-me)/i;
    const supplierRe = /(supplier|seller|shop|other|left|receive|received|incoming|from-peer|from_peer|opposite|peer|service)/i;
    if (ownRe.test(fullMarker)) return { guess: 'user', reason: 'class_marker_own' };
    if (supplierRe.test(fullMarker)) return { guess: 'supplier', reason: 'class_marker_supplier' };

    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const alignedRect = senderRect(el, rect);
    const center = alignedRect.left + alignedRect.width / 2;
    const leftGap = Math.max(0, alignedRect.left);
    const rightGap = Math.max(0, width - alignedRect.right);
    if (center > width * 0.58 || rightGap < leftGap * 0.55) return { guess: 'user', reason: 'right_bubble' };
    if (center < width * 0.52 || leftGap < rightGap * 0.75) return { guess: 'supplier', reason: 'left_bubble' };

    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE) {
      const style = window.getComputedStyle ? window.getComputedStyle(current) : null;
      if (style) {
        if (style.float === 'right' || style.textAlign === 'right' || style.marginLeft === 'auto') {
          return { guess: 'user', reason: 'right_aligned_style' };
        }
        if (style.float === 'left' || style.textAlign === 'left') {
          return { guess: 'supplier', reason: 'left_aligned_style' };
        }
      }
      current = current.parentElement;
    }

    return { guess: 'unknown', reason: 'unknown' };
  }

  function syntheticCentralRect(composerRect) {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const left = composerRect && composerRect.left >= width * 0.12 ? composerRect.left : Math.max(220, width * 0.18);
    const right = composerRect && composerRect.right <= width * 0.95 ? composerRect.right : width * 0.78;
    const top = Math.max(70, height * 0.08);
    const bottom = composerRect ? Math.max(top + 80, composerRect.top - 4) : height - 90;
    return {
      x: Math.round(left), y: Math.round(top), left: Math.round(left), top: Math.round(top),
      right: Math.round(right), bottom: Math.round(bottom),
      width: Math.round(Math.max(0, right - left)), height: Math.round(Math.max(0, bottom - top))
    };
  }

  function closestMessageRow(el, panel, panelRect, composerRect) {
    const rowRe = /(message|msg|bubble|chat-item|dialog-item|conversation-item|im-message|ww-message|item-line|message-row|msg-row|\u6d88\u606f)/i;
    let current = el;
    let fallback = null;
    while (current && current.nodeType === Node.ELEMENT_NODE && current !== panel) {
      if (!visible(current)) break;
      const rect = rectPayload(current);
      if (!rectInside(rect, panelRect) || rectOverlaps(rect, composerRect)) {
        current = current.parentElement;
        continue;
      }
      if (rect.height >= 12 && rect.height <= 280 && rect.width >= 30 && rect.width <= panelRect.width * 1.02) {
        if (!fallback) fallback = current;
        const marker = `${String(current.className || '')} ${String(current.id || '')} ${attr(current, 'role')} ${attr(current, 'data-role')}`;
        if (rowRe.test(marker)) return current;
      }
      current = current.parentElement;
    }
    return fallback || el;
  }

  function visibleRowText(row, panelRect, composerRect) {
    const lines = [];
    const seen = new Set();
    try {
      const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode()) && lines.length < 30) {
        const text = clean(node.nodeValue || '');
        const parent = node.parentElement;
        if (!text || !visible(parent)) continue;
        const rect = rectPayload(parent);
        if (!rectInside(rect, panelRect) || rectOverlaps(rect, composerRect)) continue;
        if (seen.has(text)) continue;
        seen.add(text);
        lines.push(text);
      }
    } catch (_) {}
    return lines.join('\n');
  }

  function messageBodyForRow(row, panelRect, composerRect) {
    const selectors = [
      '.editBox',
      '.FastTextView',
      '.message-content',
      '.msg-content',
      '.message-text',
      '.msg-text',
      '.text-content',
      '.content'
    ].join(',');
    const systemFooterRe = /^(?:\u667a\u80fd\u5ba2\u6237\u4e13\u5458|\u667a\u80fd\u5ba2\u670d|\u5ba2\u670d\u52a9\u624b)$/i;
    const metadataRe = /(nick|nickname|sender-name|user-name|timestamp|time-label|unread|read-status|system-footer|service-footer|product-card|recommendation-card)/i;
    let best = null;
    const candidates = Array.from(row.querySelectorAll ? row.querySelectorAll(selectors) : []).slice(0, 200);
    for (const el of candidates) {
      if (!visible(el)) continue;
      const text = textForElement(el);
      if (!text || systemFooterRe.test(text)) continue;
      const rect = rectPayload(el);
      if (!rectInside(rect, panelRect) || rectOverlaps(rect, composerRect)) continue;
      if (rect.width < 4 || rect.height < 4 || rect.width > panelRect.width * 0.88 || rect.height > 240) continue;
      const marker = `${String(el.className || '')} ${String(el.id || '')} ${attr(el, 'role')}`;
      if (metadataRe.test(marker)) continue;
      const preferred = /(editBox|FastTextView|message-content|msg-content|message-text|msg-text|text-content)/i.test(marker);
      const childBodyCount = el.querySelectorAll ? el.querySelectorAll(selectors).length : 0;
      const score = (preferred ? 1000000 : 0) - childBodyCount * 100000 + Math.min(500, text.length) * 100 - (rect.width * rect.height);
      if (!best || score > best.score) best = {el, rect, text, score};
    }
    return best;
  }

  function bubbleForRow(row, panelRect, composerRect) {
    const bubbleRe = /(bubble|message-content|msg-content|message-text|msg-text|text-content|content|message-item-line|im-message|ww-message)/i;
    const timestampRe = /^(?:(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+)?\d{1,2}:\d{2}(?::\d{2})?$/;
    let best = null;
    for (const el of [row, ...Array.from(row.querySelectorAll ? row.querySelectorAll('div,span,p,pre') : []).slice(0, 300)]) {
      if (!visible(el)) continue;
      const elementText = textForElement(el);
      if (!elementText || timestampRe.test(elementText)) continue;
      const rect = rectPayload(el);
      if (!rectInside(rect, panelRect) || rectOverlaps(rect, composerRect)) continue;
      if (rect.width < 4 || rect.height < 4 || rect.width > panelRect.width * 0.88 || rect.height > 240) continue;
      const marker = `${String(el.className || '')} ${String(el.id || '')} ${attr(el, 'role')}`;
      const score = (bubbleRe.test(marker) ? 100000 : 0) + Math.min(300, elementText.length) * 100 - (rect.width * rect.height);
      if (!best || score > best.score) best = {el, rect, score};
    }
    return best || {el: row, rect: rectPayload(row), score: 0};
  }

  function directionFromGeometry(bubbleRect, rowRect, panelRect) {
    const rect = bubbleRect || rowRect;
    const panelMid = panelRect.left + panelRect.width / 2;
    const center = rect.left + rect.width / 2;
    const margin = Math.max(18, panelRect.width * 0.04);
    if (center <= panelMid - margin || rect.right <= panelMid + margin) {
      return {guess: 'supplier', reason: 'central_geometry_left_bubble'};
    }
    if (center >= panelMid + margin || rect.left >= panelMid - margin) {
      return {guess: 'user', reason: 'central_geometry_right_bubble'};
    }
    return {guess: 'unknown', reason: 'central_geometry_ambiguous'};
  }

  function mediaPlaceholder(el) {
    const noiseRe = /(avatar|head|portrait|face|icon|emoji|logo|badge)/i;
    const nodes = el.querySelectorAll
      ? el.querySelectorAll('img,video,audio,[class*="voice"],[class*="audio"],[class*="video"],[class*="file"],[class*="attachment"],[class*="image"],[class*="photo"],[class*="pic"],[class*="media"]')
      : [];
    let sawImage = false;
    let sawVideo = false;
    let sawVoice = false;
    let sawFile = false;
    for (const node of Array.from(nodes).slice(0, 40)) {
      const className = `${String(node.className || '')} ${attr(node, 'data-role')}`;
      if (noiseRe.test(className)) continue;
      const rect = node.getBoundingClientRect ? node.getBoundingClientRect() : null;
      if (!rect || rect.width < 28 || rect.height < 28) continue;
      const tag = node.tagName ? String(node.tagName).toLowerCase() : '';
      if (tag === 'video') { sawVideo = true; continue; }
      if (tag === 'audio' || /(voice|ptt|audio|speech)/i.test(className)) { sawVoice = true; continue; }
      if (/(file|attachment|document)/i.test(className)) { sawFile = true; continue; }
      if (/(video|movie)/i.test(className)) { sawVideo = true; continue; }
      sawImage = true;
    }
    const tags = [];
    if (sawVoice) tags.push('[\u8bed\u97f3]');
    if (sawVideo) tags.push('[\u89c6\u9891]');
    if (sawImage) tags.push('[\u56fe\u7247]');
    if (sawFile) tags.push('[\u6587\u4ef6]');
    return tags.join(' ');
  }

  function harvestCentralRows(panel, panelRect, composerRect) {
    const root = panel || document.body || document.documentElement;
    const groups = new Map();
    try {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode()) && groups.size < 400) {
        const text = clean(node.nodeValue || '');
        const parent = node.parentElement;
        if (!text || !visible(parent)) continue;
        const textRect = rectPayload(parent);
        if (!rectInside(textRect, panelRect) || rectOverlaps(textRect, composerRect)) continue;
        const row = closestMessageRow(parent, panel, panelRect, composerRect);
        if (!groups.has(row)) groups.set(row, true);
      }
    } catch (_) {}

    const rows = [];
    let rowOrder = 0;
    for (const row of groups.keys()) {
      if (!row || !visible(row)) continue;
      const rowRect = rectPayload(row);
      const rawText = String(('innerText' in row ? row.innerText : '') || row.textContent || '');
      const body = messageBodyForRow(row, panelRect, composerRect);
      const text = body ? body.text : visibleRowText(row, panelRect, composerRect);
      if (!text || text.length > 2000) continue;
      const bubble = body || bubbleForRow(row, panelRect, composerRect);
      const contentElement = body ? body.el : row;
      const owner = messageOwner(contentElement);
      const direction = explicitNonMessageOwner(owner.kind)
        ? {guess: 'unknown', reason: `owner_${owner.kind}`}
        : directionFromGeometry(bubble.rect, rowRect, panelRect);
      const selector = selectorPath(contentElement);
      rows.push({
        text,
        raw_text: rawText.slice(0, 3000),
        tagName: contentElement.tagName ? contentElement.tagName.toLowerCase() : '',
        className: String(contentElement.className || ''),
        id: String(contentElement.id || ''),
        role: attr(contentElement, 'role'),
        ancestor_class_names: ancestorClassNames(contentElement),
        sender_guess: direction.guess,
        sender_reason: direction.reason,
        timestamp: owner.timestamp,
        selector,
        css_path: selector,
        bounding_box: bubble.rect,
        row_rect: rowRect,
        bubble_rect: bubble.rect,
        central_panel_rect: panelRect,
        composer_rect: composerRect,
        is_displayed: true,
        inside_central_panel: true,
        candidate_zone: 'central_chat',
        raw_html: String(row.outerHTML || '').slice(0, 3000),
        message_type: 'message',
        owner_kind: owner.kind,
        owner_selector: owner.selector,
        owner_class: owner.className,
        owner_message_id: owner.messageId,
        candidate_source: 'central_row',
        dom_order: rowOrder++
      });
    }
    return rows;
  }

  const result = [];
  const seen = new Set();
  let order = 0;
  const composerRect = composerAreaRect();
  const pageCentralPanel = centralPanelFor(document.body || document.documentElement, composerRect);
  const pageCentralPanelRect = pageCentralPanel ? rectPayload(pageCentralPanel) : syntheticCentralRect(composerRect);
  for (const row of harvestCentralRows(pageCentralPanel, pageCentralPanelRect, composerRect)) {
    const rect = row.bounding_box || row.row_rect;
    const uniqueKey = `${clean(row.text)}|${Math.round(rect.x / 10)}|${Math.round(rect.y / 10)}|central_row`;
    if (seen.has(uniqueKey)) continue;
    seen.add(uniqueKey);
    result.push(row);
    order = Math.max(order, Number(row.dom_order || 0) + 1);
  }
  for (const el of Array.from(document.querySelectorAll(selectors))) {
    if (!visible(el)) continue;
    const rawText = textForElement(el);
    let text = clean(rawText);
    let mediaOnly = false;
    if (!text) {
      const mediaRect = rectPayload(el);
      const rowMarker = `${String(el.className || '')} ${String(el.id || '')} ${ancestorMarker(el)}`;
      const messageRowRe = /(message-item-line|message-item|message-row|msg-row|im-message|ww-message|chat-message|msg-item|dialog-item|conversation-item)/i;
      if (
        mediaRect.width <= 620 && mediaRect.height <= 260
        && messageRowRe.test(rowMarker)
      ) {
        const mediaText = mediaPlaceholder(el);
        if (mediaText) {
          text = mediaText;
          mediaOnly = true;
        }
      }
    }
    if (rejectText(rawText, text)) continue;
    const rect = rectPayload(el);
    const className = String(el.className || '');
    const centralPanel = centralPanelFor(el, composerRect) || pageCentralPanel;
    const centralPanelRect = centralPanel ? rectPayload(centralPanel) : pageCentralPanelRect;
    const cleanChildBody = /\u667a\u80fd\u5ba2\u6237\u4e13\u5458|\u667a\u80fd\u5ba2\u670d|\u5ba2\u670d\u52a9\u624b/i.test(text)
      ? messageBodyForRow(el, centralPanelRect, composerRect)
      : null;
    if (cleanChildBody && cleanChildBody.text !== text) continue;
    const insideCentralPanel = rectInside(rect, centralPanelRect);
    const zone = candidateZone(el, rect, insideCentralPanel, centralPanelRect, composerRect);
    if (!looksInsideConversation(el, rect, text, zone, composerRect)) continue;
    const html = String(el.outerHTML || '').slice(0, 3000);
    const productCard = mediaOnly ? false : looksLikeProductCard(el, text, className);
    const structuralMarker = `${className} ${String(el.id || '')} ${attr(el, 'role')} ${attr(el, 'data-role')}`;
    const systemLike = /(system|notice|tips?|divider|timestamp|announce|banner|toast|alert)/i.test(structuralMarker)
      || /^\s*(\u4ee5\u4e0a\u662f\u5386\u53f2\u6d88\u606f|\u4ee5\u4e0b\u662f\u65b0\u6d88\u606f|\u6d88\u606f\u5df2\u64a4\u56de|\u5df2\u64a4\u56de|\u7cfb\u7edf\u6d88\u606f)\s*$/.test(text);
    const owner = messageOwner(el);
    const messageType = owner.kind === 'product_card' || productCard ? 'product_card' : owner.kind === 'system_message' || systemLike ? 'system' : 'message';
    if (mediaOnly && messageType !== 'message') continue;
    const selector = selectorPath(el);
    const sender = explicitNonMessageOwner(owner.kind)
      ? {guess: 'unknown', reason: `owner_${owner.kind}`}
      : guessSender(el, text, rect, messageType);
    const uniqueKey = `${text}|${Math.round(rect.x / 10)}|${Math.round(rect.y / 10)}|${messageType}`;
    if (seen.has(uniqueKey)) continue;
    seen.add(uniqueKey);
    result.push({
      text,
      tagName: el.tagName ? el.tagName.toLowerCase() : '',
      className,
      id: String(el.id || ''),
      role: attr(el, 'role'),
      ancestor_class_names: ancestorClassNames(el),
      sender_guess: sender.guess,
      sender_reason: sender.reason,
      timestamp: owner.timestamp || attr(el, 'data-time') || attr(el, 'datetime') || attr(el, 'title') || '',
      selector,
      css_path: selector,
      bounding_box: rect,
      central_panel_rect: centralPanelRect,
      composer_rect: composerRect,
      row_rect: rect,
      bubble_rect: rect,
      raw_text: String(el.innerText || el.textContent || '').slice(0, 3000),
      is_displayed: true,
      inside_central_panel: insideCentralPanel,
      candidate_zone: zone,
      raw_html: html,
      message_type: messageType,
      owner_kind: owner.kind,
      owner_selector: owner.selector,
      owner_class: owner.className,
      owner_message_id: owner.messageId,
      dom_order: order++
    });
  }
  return result;
}
"""

CHAT_READER_TEXT_NODE_SCAN_JS = r"""
() => {
  function clean(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }
  function attr(el, name) {
    try { return el.getAttribute(name) || ''; } catch (_) { return ''; }
  }
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 1 || rect.height < 1) return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (!style) return true;
    return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') > 0.01;
  }
  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      top: Math.round(rect.top),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      bottom: Math.round(rect.bottom)
    };
  }
  function rectInside(inner, outer) {
    if (!inner || !outer) return false;
    const centerX = inner.left + inner.width / 2;
    const centerY = inner.top + inner.height / 2;
    return centerX >= outer.left && centerX <= outer.right && centerY >= outer.top && centerY <= outer.bottom;
  }
  function rectOverlaps(inner, outer) {
    if (!inner || !outer) return false;
    return Math.min(inner.right, outer.right) > Math.max(inner.left, outer.left) &&
      Math.min(inner.bottom, outer.bottom) > Math.max(inner.top, outer.top);
  }
  function composerRect() {
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const candidates = Array.from(document.querySelectorAll(
      'textarea,input,[contenteditable="true"],[contenteditable="plaintext-only"],[role="textbox"]'
    )).filter(visible).map((el) => rectPayload(el)).filter((rect) => rect.top >= height * 0.45);
    candidates.sort((a, b) => b.bottom - a.bottom || b.width - a.width);
    return candidates[0] || null;
  }
  function centralPanelRect() {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const selectors = '.message-list,.ww_message,[class*="message-list"],[class*="chat-history"],[class*="conversation-content"],[class*="chat-content"],[class*="dialog-list"],[class*="msg-list"],[class*="rc-scrollbars-view"]';
    for (const panel of Array.from(document.querySelectorAll(selectors)).slice(0, 200)) {
      if (!visible(panel)) continue;
      const rect = rectPayload(panel);
      if (rect.width >= 180 && rect.height >= 80 &&
          rect.right >= Math.max(420, width * 0.38) && rect.left <= width * 0.72 &&
          rect.bottom >= 100 && rect.top <= height - 40) return rect;
    }
    return null;
  }
  function ancestorClassNames(el) {
    const names = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && names.length < 8) {
      const className = String(current.className || '').trim();
      const id = String(current.id || '').trim();
      const role = attr(current, 'role');
      const tag = current.tagName ? current.tagName.toLowerCase() : '';
      const parts = [tag, className, id ? `#${id}` : '', role ? `[role=${role}]` : ''].filter(Boolean);
      if (parts.length) names.push(parts.join(' '));
      current = current.parentElement;
    }
    return names;
  }
  function selectorPath(el) {
    if (!el || !el.tagName) return '';
    const parts = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && parts.length < 8) {
      let part = current.tagName.toLowerCase();
      if (current.id) {
        part += `#${String(current.id).replace(/[^a-zA-Z0-9_-]/g, '')}`;
        parts.unshift(part);
        break;
      }
      const classes = String(current.className || '').trim().split(/\s+/).filter(Boolean).slice(0, 3);
      if (classes.length) part += `.${classes.map((value) => value.replace(/[^a-zA-Z0-9_-]/g, '')).filter(Boolean).join('.')}`;
      parts.unshift(part);
      current = current.parentElement;
    }
    return parts.join(' > ');
  }
  function nearestMessageLikeAncestor(el) {
    const markerRe = /(message|msg|bubble|chat-item|dialog-item|conversation-item|im-message|ww-message|item-line|message-row|msg-row|\u6d88\u606f)/i;
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE) {
      const marker = `${String(current.className || '')} ${String(current.id || '')} ${attr(current, 'role')}`;
      if (markerRe.test(marker)) {
        return {
          class_name: String(current.className || ''),
          selector: selectorPath(current),
          rect: rectPayload(current)
        };
      }
      current = current.parentElement;
    }
    return {class_name: '', selector: '', rect: null};
  }
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  const result = [];
  const panelRect = centralPanelRect();
  const inputRect = composerRect();
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 900;
  let node;
  while ((node = walker.nextNode())) {
    const text = clean(node.nodeValue || '');
    if (!text) continue;
    const parent = node.parentElement;
    if (!visible(parent)) continue;
    const tagName = parent.tagName ? parent.tagName.toLowerCase() : '';
    if (tagName === 'script' || tagName === 'style') continue;
    const boundingBox = rectPayload(parent);
    const nearestMessage = nearestMessageLikeAncestor(parent);
    result.push({
      text,
      cleaned_text: text,
      node_kind: 'text_node',
      tagName,
      className: String(parent.className || ''),
      id: String(parent.id || ''),
      role: attr(parent, 'role'),
      selector: selectorPath(parent),
      css_path: selectorPath(parent),
      bounding_box: boundingBox,
      parent_rect: boundingBox,
      central_panel_rect: panelRect,
      composer_rect: inputRect,
      row_rect: boundingBox,
      bubble_rect: boundingBox,
      raw_text: String(parent.innerText || parent.textContent || '').slice(0, 1000),
      nearest_message_like_ancestor_class: nearestMessage.class_name,
      nearest_message_like_ancestor_selector: nearestMessage.selector,
      nearest_message_like_ancestor_rect: nearestMessage.rect,
      viewport_width: viewportWidth,
      viewport_height: viewportHeight,
      is_displayed: true,
      inside_central_panel: rectInside(boundingBox, panelRect),
      candidate_zone: rectOverlaps(boundingBox, inputRect)
        ? 'input_composer'
        : (rectInside(boundingBox, panelRect) ? 'central_chat' : 'unknown'),
      ancestor_class_names: ancestorClassNames(parent),
      raw_html: String(parent.outerHTML || '').slice(0, 1000)
    });
    if (result.length >= 2000) break;
  }
  return result;
}
"""

CHAT_RESUME_CONTACT_MARK_ATTR = "data-codex-chat-resume-contact"
CHAT_RESUME_MANUAL_ERROR = "Chat opened but the supplier conversation was not selected automatically."
CHAT_READER_LOADING_OR_RECONNECT_MARKERS = (
    "\u0437\u0430\u0433\u0440\u0443\u0437\u043a\u0430 \u0447\u0430\u0442\u0430",
    "\u043f\u0435\u0440\u0435\u043f\u043e\u0434\u043a\u043b\u044e\u0447",
    "Р·Р°РіСЂСѓР·РєР° С‡Р°С‚Р°",
    "РїРµСЂРµРїРѕРґРєР»СЋС‡",
    "loading chat",
    "reconnect",
    "\u52a0\u8f7d",
    "\u91cd\u65b0\u8fde\u63a5",
)

CHAT_RESUME_STATE_JS = r"""
() => {
  function clean(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }
  function text(selector) {
    try {
      const el = document.querySelector(selector);
      return clean(el ? (el.innerText || el.textContent || '') : '');
    } catch (_) {
      return '';
    }
  }
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 4 || rect.height < 4) return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (!style) return true;
    return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') > 0.01;
  }
  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      top: Math.round(rect.top),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      bottom: Math.round(rect.bottom)
    };
  }
  function ancestorClassNames(el) {
    const names = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && names.length < 8) {
      const className = String(current.className || '').trim();
      const id = String(current.id || '').trim();
      const role = current.getAttribute ? current.getAttribute('role') || '' : '';
      const tag = current.tagName ? current.tagName.toLowerCase() : '';
      const parts = [tag, className, id ? `#${id}` : '', role ? `[role=${role}]` : ''].filter(Boolean);
      if (parts.length) names.push(parts.join(' '));
      current = current.parentElement;
    }
    return names;
  }
  function ancestorMarker(el) {
    return ancestorClassNames(el).join(' ');
  }
  function insideComposer(el) {
    if (!el || !el.closest) return false;
    try {
      if (el.matches('textarea,input,[contenteditable="true"],[contenteditable="plaintext-only"],[role="textbox"]')) return true;
      if (el.closest('textarea,input,[contenteditable="true"],[contenteditable="plaintext-only"],[role="textbox"]')) return true;
    } catch (_) {}
    return /(composer|editor|input|textarea|write|reply|send-box|sendbox|richtext|emoji|emoticon|\u8f93\u5165|\u53d1\u9001)/i.test(ancestorMarker(el));
  }
  function countVisible(selector) {
    try {
      return Array.from(document.querySelectorAll(selector)).filter(visible).length;
    } catch (_) {
      return 0;
    }
  }
  function anyDisabledComposer() {
    try {
      return Array.from(document.querySelectorAll('textarea,input,[contenteditable="true"],[contenteditable="plaintext-only"],[role="textbox"]')).some((el) => {
        if (!visible(el)) return false;
        const ariaDisabled = String(el.getAttribute('aria-disabled') || '').toLowerCase() === 'true';
        const disabled = !!el.disabled || !!el.readOnly || ariaDisabled;
        const classMarker = `${el.className || ''} ${el.id || ''}`;
        return disabled || /disabled|readonly|disable/i.test(classMarker);
      });
    } catch (_) {
      return false;
    }
  }
  function centralCandidateZone(el, rect) {
    const width = window.innerWidth || document.documentElement.clientWidth || 1200;
    const height = window.innerHeight || document.documentElement.clientHeight || 900;
    const marker = `${String(el.className || '')} ${String(el.id || '')} ${ancestorMarker(el)}`;
    if (insideComposer(el)) return 'input_composer';
    if (/(right-column|rightoperate|right-operate|ai-panel|aibuy|smart-finding|settings|download|client|\u667a\u80fd\u627e\u54c1)/i.test(marker)) {
      return 'right_ai_panel';
    }
    if (/(contact-list|conversation-list|session-list|recent-list|member-list|shop-list|ww_conversation|ww_user_panel|\u4f1a\u8bdd|\u8054\u7cfb|\u6700\u8fd1)/i.test(marker)) {
      return 'left_contact_list';
    }
    if (rect.right <= Math.max(260, width * 0.22) && !/(message-list|ww_message|chat-history|bubble|message-item|msg-item)/i.test(marker)) {
      return 'left_contact_list';
    }
    if (/(header|title|toolbar|navbar|tabs?|tabbar|\u6807\u9898)/i.test(marker) && rect.bottom < 180) {
      return 'header';
    }
    if (
      rect.left >= Math.max(220, width * 0.16) &&
      rect.right <= width * 0.9 &&
      rect.top >= 70 &&
      rect.bottom <= height - 60
    ) {
      return 'central_chat';
    }
    if (/(message-list|ww_message|im-message|chat-history|message-item|msg-item|bubble|dialog-item|\u6d88\u606f|\u804a\u5929|\u5bf9\u8bdd)/i.test(marker)) {
      return 'central_chat';
    }
    return 'unknown';
  }
  function visibleCentralMessageCandidates(noContactRe, composerPlaceholderRe) {
    const selectors = [
      '.message-list .message-item',
      '.im-message',
      '.ww-message',
      '[class*="message"]',
      '[class*="Message"]',
      '[class*="msg"]',
      '[class*="Msg"]',
      '[class*="bubble"]',
      '[class*="Bubble"]',
      '[class*="chat-history"] *',
      '[class*="ww_message"] *',
      '[class*="text"]',
      '[class*="Text"]',
      'span',
      'div'
    ].join(',');
    const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1200;
    const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 900;
    const result = [];
    const seen = new Set();
    for (const el of Array.from(document.querySelectorAll(selectors))) {
      if (!visible(el)) continue;
      const text = clean(el.innerText || el.textContent || '');
      if (!text || text.length > 500) continue;
      if (
        noContactRe.test(text) ||
        /\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442|\u0412\u044b \u0435\u0449\u0451 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442|\u8fd8\u6ca1\u6709\u9009\u62e9\u8054\u7cfb\u4eba|\u8bf7\u9009\u62e9\u8054\u7cfb\u4eba|\u672a\u9009\u62e9\u8054\u7cfb\u4eba/i.test(text) ||
        composerPlaceholderRe.test(text)
      ) continue;
      const rect = rectPayload(el);
      const zone = centralCandidateZone(el, rect);
      if (zone !== 'central_chat') continue;
      if (rect.width > viewportWidth * 0.92 && text.length > 80) continue;
      if (rect.height > viewportHeight * 0.65 && text.length > 120) continue;
      const marker = `${String(el.className || '')} ${String(el.id || '')} ${ancestorMarker(el)}`;
      const strongMessage = /(message-list|ww_message|im-message|chat-history|message-item|msg-item|bubble|dialog-item|\u6d88\u606f|\u804a\u5929|\u5bf9\u8bdd)/i.test(marker);
      if (!strongMessage && (text.length > 120 || rect.height > 160 || rect.width > 620)) continue;
      const key = `${text}|${Math.round(rect.x / 8)}|${Math.round(rect.y / 8)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      result.push({
        text,
        x: rect.x,
        y: rect.y,
        width: rect.width,
        height: rect.height,
        className: String(el.className || ''),
        tagName: el.tagName ? el.tagName.toLowerCase() : ''
      });
      if (result.length >= 40) break;
    }
    return result;
  }
  const bodyText = clean(document.body ? document.body.innerText || document.body.textContent || '' : '');
  const noContactRe = /Вы еще не выбрали контакт|Вы ещё не выбрали контакт|还没有选择联系人|请选择联系人|未选择联系人/i;
  const composerPlaceholderRe = /Пожалуйста,\s*введите сообщение|введите сообщение|请输入消息|请输入信息|请输入.*消息|0\s*\/\s*500/i;
  const noContactExtraRe = /\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442|\u0412\u044b \u0435\u0449\u0451 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442|\u8fd8\u6ca1\u6709\u9009\u62e9\u8054\u7cfb\u4eba|\u8bf7\u9009\u62e9\u8054\u7cfb\u4eba|\u672a\u9009\u62e9\u8054\u7cfb\u4eba/i;
  const headerText =
    text('.conversation-header') ||
    text('.ww_header') ||
    text('[class*="conversation-header"]') ||
    text('[class*="ConversationHeader"]') ||
    text('[class*="chat-header"]') ||
    text('[class*="ChatHeader"]') ||
    text('[class*="conversation-title"]') ||
    text('[class*="chat-title"]');
  const messageListText =
    text('.message-list') ||
    text('[class*="message-list"]') ||
    text('[class*="MessageList"]') ||
    text('.ww_message') ||
    text('[class*="ww_message"]') ||
    text('[class*="chat-history"]') ||
    text('[class*="ChatHistory"]');
  const composerText = text('.ww_input') || text('[class*="send-box"]') || text('[class*="input-area"]') || text('[class*="composer"]');
  const contactListText =
    text('.conversation-list') ||
    text('.ww_conversation') ||
    text('[class*="conversation-list"]') ||
    text('[class*="contact-list"]') ||
    text('[class*="session-list"]') ||
    text('[class*="recent-list"]');
  const contactItemsCount = countVisible([
    '.conversation-list li',
    '.ww_conversation li',
    '[class*="conversation-list"] li',
    '[class*="contact-list"] li',
    '[class*="session-list"] li',
    '[class*="recent-list"] li',
    '[class*="conversation"][class*="item"]',
    '[class*="contact"][class*="item"]',
    '[class*="session"][class*="item"]',
    '[class*="user"][class*="item"]'
  ].join(','));
  const centralMessageCandidates = visibleCentralMessageCandidates(noContactRe, composerPlaceholderRe);
  const centralMessagesVisible = centralMessageCandidates.length > 0;
  const rawExplicitNoContact = noContactRe.test(bodyText) || noContactExtraRe.test(bodyText);
  const explicitNoContact = rawExplicitNoContact && !centralMessagesVisible;
  const hasMessageList =
    centralMessagesVisible ||
    (!!messageListText && !noContactRe.test(messageListText) && !noContactExtraRe.test(messageListText) && !composerPlaceholderRe.test(messageListText));
  const hasContactPreviews = !!contactListText || contactItemsCount > 0;
  const emptyCenterWithContacts = !headerText && !hasMessageList && hasContactPreviews && (composerPlaceholderRe.test(bodyText) || composerPlaceholderRe.test(composerText) || anyDisabledComposer());
  const noContactSelected = explicitNoContact || emptyCenterWithContacts;
  const conversationActive = centralMessagesVisible || (!noContactSelected && (!!headerText || hasMessageList));
  const conversationActiveReason = centralMessagesVisible
    ? 'central_visible_messages'
    : (!noContactSelected && headerText)
      ? 'header_text'
      : (!noContactSelected && hasMessageList)
        ? 'message_list_text'
        : noContactSelected
          ? 'no_contact_selected'
          : 'none';
  return {
    no_contact_selected: noContactSelected,
    conversation_active: conversationActive,
    conversation_active_reason: conversationActiveReason,
    central_messages_visible: centralMessagesVisible,
    central_message_candidates_count: centralMessageCandidates.length,
    central_message_candidates: centralMessageCandidates.slice(-12),
    header_text: headerText,
    message_list_text_sample: messageListText.slice(0, 500),
    composer_text_sample: composerText.slice(0, 300),
    contact_list_text_sample: contactListText.slice(0, 500),
    contact_items_count: contactItemsCount,
    explicit_no_contact_text: explicitNoContact,
    raw_explicit_no_contact_text: rawExplicitNoContact,
    empty_center_with_contacts: emptyCenterWithContacts,
    body_text_sample: bodyText.slice(0, 1000)
  };
}
"""

CONTACT_INFO_SKIP_SCAN_JS = r"""
({ mark, skipTexts }) => {
  document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));
  const allowed = new Set((skipTexts || []).map((item) => clean(item)));
  let seq = 0;

  function clean(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }
  function attr(el, name) {
    try { return el.getAttribute(name) || ''; } catch (_) { return ''; }
  }
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 2 || rect.height < 2) return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (!style) return true;
    return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') > 0.01;
  }
  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      top: Math.round(rect.top),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      bottom: Math.round(rect.bottom)
    };
  }
  function selectorPath(el) {
    if (!el || !el.tagName) return 'unknown';
    const parts = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && parts.length < 7) {
      let part = current.tagName ? current.tagName.toLowerCase() : 'unknown';
      if (current.id) {
        part += '#' + String(current.id).replace(/[^a-zA-Z0-9_-]/g, '\\$&');
        parts.unshift(part);
        break;
      }
      const classes = String(current.className || '').split(/\s+/).filter(Boolean).slice(0, 3);
      if (classes.length) part += '.' + classes.map((name) => name.replace(/[^a-zA-Z0-9_-]/g, '\\$&')).join('.');
      parts.unshift(part);
      current = current.parentElement;
    }
    return parts.join(' > ');
  }

  const selector = [
    'button',
    'a',
    '[role="button"]',
    'input[type="button"]',
    'input[type="submit"]',
    'span',
    'div'
  ].join(',');
  const result = [];
  const seen = new Set();
  for (const el of Array.from(document.querySelectorAll(selector))) {
    if (!visible(el)) continue;
    const text = clean(el.innerText || el.textContent || el.value || attr(el, 'aria-label') || attr(el, 'title'));
    if (!allowed.has(text)) continue;
    const rect = rectPayload(el);
    const key = `${text}|${Math.round(rect.x / 6)}|${Math.round(rect.y / 6)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const marker = `contact-info-skip-${seq++}`;
    el.setAttribute(mark, marker);
    result.push({
      marker,
      text,
      tagName: el.tagName ? el.tagName.toLowerCase() : '',
      className: String(el.className || ''),
      selector: selectorPath(el),
      bounding_box: rect
    });
  }
  return result;
}
"""


def _detect_contact_info_blocker_from_snapshot(
    *,
    page_url: str | None,
    visible_text: str | None,
) -> _ContactInfoBlockerDetection:
    url_text = _clean_text(str(page_url or ""))
    lowered_url = url_text.lower()
    body_text = _clean_text(str(visible_text or ""))
    detected_texts = tuple(marker for marker in CONTACT_INFO_BLOCKER_TEXT_MARKERS if marker in body_text)
    url_detected = CONTACT_INFO_BLOCKER_URL_PATH in lowered_url and CONTACT_INFO_BLOCKER_URL_QUERY in lowered_url
    text_detected = (
        (CONTACT_INFO_BLOCKER_TEXT_MARKERS[0] in body_text and CONTACT_INFO_BLOCKER_TEXT_MARKERS[1] in body_text)
        or len(detected_texts) >= 3
    )
    detected = url_detected or text_detected
    return _ContactInfoBlockerDetection(
        blocker_detected=detected,
        blocker_type=CONTACT_INFO_BLOCKER_TYPE if detected else None,
        page_url=url_text or None,
        visible_text=body_text,
        detected_texts=detected_texts,
    )


async def _handle_1688_contact_info_blocker(pages: list[Page]) -> _ContactInfoBlockerResult:
    detection = await _detect_1688_contact_info_blocker(pages)
    if not detection.blocker_detected:
        return _ContactInfoBlockerResult(detected=False)

    _required_log("[1688_CHAT_BLOCKER] type=%s detected=true", CONTACT_INFO_BLOCKER_TYPE)
    _required_log("[1688_CHAT_BLOCKER] page_url=%s", detection.page_url or "unknown")
    _required_log("[1688_CHAT_BLOCKER] action=try_skip_later")

    if detection.page is not None:
        await _save_contact_info_blocker_screenshot(detection.page)

    candidates = await _collect_contact_info_skip_candidates(detection.page)
    selected = _select_contact_info_skip_candidate(candidates)
    selected_text = _skip_candidate_text(selected)
    clicked = False
    returned_to_chat = False

    _required_log("[1688_CHAT_BLOCKER] skip_candidate=%s", selected_text or "none")
    if isinstance(selected, _ContactInfoSkipCandidate):
        clicked = await _click_contact_info_skip_candidate(selected)
        if clicked:
            returned_to_chat = await _wait_for_contact_info_return_to_chat(
                selected.context,
                pages,
                timeout_ms=15_000,
            )

    final_pages = _pages_from_page_context(detection.page, pages) if detection.page is not None else pages
    final_url = _first_air_chat_url(final_pages) or _safe_context_url(detection.page) or detection.page_url
    result = _ContactInfoBlockerResult(
        detected=True,
        blocker_type=CONTACT_INFO_BLOCKER_TYPE,
        page_url=detection.page_url,
        detected_texts=detection.detected_texts,
        skip_candidates=tuple(_contact_info_skip_candidate_payload(candidate) for candidate in candidates),
        clicked_skip=clicked,
        clicked_skip_text=selected_text,
        returned_to_chat=returned_to_chat,
        final_url=final_url,
    )
    _write_contact_info_blocker_diagnostics(result)
    _required_log("[1688_CHAT_BLOCKER] clicked_skip=%s", str(clicked).lower())
    _required_log("[1688_CHAT_BLOCKER] returned_to_chat=%s", str(returned_to_chat).lower())
    _required_log("[1688_CHAT_BLOCKER] final_url=%s", final_url or "unknown")
    return result


async def _detect_1688_contact_info_blocker(pages: list[Page]) -> _ContactInfoBlockerDetection:
    for page in pages:
        page_url = _safe_context_url(page)
        visible_text = await _visible_text_from_context(page)
        detection = _detect_contact_info_blocker_from_snapshot(page_url=page_url, visible_text=visible_text)
        if detection.blocker_detected:
            return replace(detection, page=page)
    return _ContactInfoBlockerDetection(blocker_detected=False)


async def _visible_text_from_context(context: Any) -> str:
    try:
        locator = context.locator("body")
        text = await locator.inner_text(timeout=2_000)
        return _clean_text(str(text or ""))
    except Exception:
        pass
    try:
        text = await context.evaluate("() => document.body ? (document.body.innerText || document.body.textContent || '') : ''")
        return _clean_text(str(text or ""))
    except Exception:
        return ""


async def _collect_contact_info_skip_candidates(page: Page | None) -> list[_ContactInfoSkipCandidate]:
    if page is None:
        return []
    try:
        raw_candidates = await page.evaluate(
            CONTACT_INFO_SKIP_SCAN_JS,
            {"mark": CONTACT_INFO_SKIP_MARK_ATTR, "skipTexts": list(CONTACT_INFO_SKIP_TEXTS)},
        )
    except Exception as exc:
        logger.debug("1688_contact_info_skip_scan_failed error=%s", _error_kind(exc))
        return []
    if not isinstance(raw_candidates, list):
        return []

    candidates: list[_ContactInfoSkipCandidate] = []
    page_url = _safe_context_url(page)
    for raw in raw_candidates:
        if not isinstance(raw, dict):
            continue
        text = _clean_text(str(raw.get("text") or ""))
        marker = _clean_text(str(raw.get("marker") or ""))
        if not text or not marker:
            continue
        candidates.append(
            _ContactInfoSkipCandidate(
                context=page,
                marker=marker,
                text=text,
                page_url=page_url,
                selector=_optional_text(raw.get("selector")),
                tag_name=_optional_text(raw.get("tagName")),
                class_name=_optional_text(raw.get("className")),
                bounding_box=_safe_bounding_box(raw.get("bounding_box")),
            )
        )
    return candidates


def _select_contact_info_skip_candidate(candidates: list[Any]) -> Any | None:
    for allowed_text in CONTACT_INFO_SKIP_TEXTS:
        for candidate in candidates:
            text = _skip_candidate_text(candidate)
            if not text or text in CONTACT_INFO_FORBIDDEN_CLICK_TEXTS:
                continue
            if text == allowed_text:
                return candidate
    return None


def _skip_candidate_text(candidate: Any) -> str:
    if isinstance(candidate, _ContactInfoSkipCandidate):
        return _clean_text(candidate.text)
    if isinstance(candidate, dict):
        return _clean_text(str(candidate.get("text") or ""))
    return ""


async def _click_contact_info_skip_candidate(candidate: _ContactInfoSkipCandidate) -> bool:
    selector = f'[{CONTACT_INFO_SKIP_MARK_ATTR}="{candidate.marker}"]'
    try:
        locator = candidate.context.locator(selector).first
        if await locator.count() <= 0:
            return False
        await locator.click(timeout=3_000)
        return True
    except Exception as exc:
        logger.debug("1688_contact_info_skip_click_failed text=%s error=%s", candidate.text, _error_kind(exc))
        return False


async def _wait_for_contact_info_return_to_chat(
    page: Page,
    fallback_pages: list[Page],
    *,
    timeout_ms: int,
) -> bool:
    deadline = monotonic() + max(0, timeout_ms) / 1000
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=3_000)
    except Exception:
        pass

    while True:
        pages = _pages_from_page_context(page, fallback_pages)
        if _pages_have_air_chat_context(pages):
            return True
        if monotonic() >= deadline:
            return False
        await _safe_wait_for_timeout(page, 500)


def _pages_from_page_context(page: Page | None, fallback_pages: list[Page]) -> list[Page]:
    if page is None:
        return fallback_pages
    context = getattr(page, "context", None)
    pages = _safe_context_pages(context)
    return pages or fallback_pages


def _pages_have_air_chat_context(pages: list[Page]) -> bool:
    return _first_air_chat_url(pages) is not None


def _first_air_chat_url(pages: list[Page]) -> str | None:
    for page in reversed(pages):
        for context in _page_and_child_frames(page):
            url = _safe_context_url(context) or ""
            if _looks_like_air_chat_url(url):
                return url
    return None


def _contact_info_skip_candidate_payload(candidate: _ContactInfoSkipCandidate) -> dict[str, Any]:
    return {
        "text": candidate.text,
        "page_url": _diagnostic_url(candidate.page_url),
        "selector": candidate.selector,
        "tagName": candidate.tag_name,
        "className": _truncate_diagnostic_text(candidate.class_name or "", limit=200) or None,
        "bounding_box": candidate.bounding_box,
    }


def _write_contact_info_blocker_diagnostics(result: _ContactInfoBlockerResult) -> None:
    _write_chat_reader_json(
        "blocker.json",
        {
            "blocker_detected": result.detected,
            "blocker_type": result.blocker_type,
            "page_url": _diagnostic_url(result.page_url),
            "detected_texts": list(result.detected_texts),
            "skip_candidates": list(result.skip_candidates),
            "clicked_skip": result.clicked_skip,
            "clicked_skip_text": result.clicked_skip_text,
            "returned_to_chat": result.returned_to_chat,
            "final_url": _diagnostic_url(result.final_url),
        },
    )


async def _save_contact_info_blocker_screenshot(page: Page) -> None:
    try:
        CHAT_READER_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(CHAT_READER_DIAGNOSTICS_DIR / "blocker_screenshot.png"), full_page=True)
    except Exception as exc:
        logger.debug("1688_contact_info_blocker_screenshot_failed error=%s", _error_kind(exc))


CHAT_RESUME_CONTACT_SCAN_JS = r"""
() => {
  const mark = 'data-codex-chat-resume-contact';
  document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));
  let seq = 0;

  function clean(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }
  function attr(el, name) {
    try { return el.getAttribute(name) || ''; } catch (_) { return ''; }
  }
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width < 4 || rect.height < 4) return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (!style) return true;
    return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') > 0.01;
  }
  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      top: Math.round(rect.top),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      bottom: Math.round(rect.bottom)
    };
  }
  function ancestorClassNames(el) {
    const names = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && names.length < 8) {
      const tag = current.tagName ? current.tagName.toLowerCase() : '';
      const className = String(current.className || '').trim();
      const id = String(current.id || '').trim();
      const role = attr(current, 'role');
      const parts = [tag, className, id ? `#${id}` : '', role ? `[role=${role}]` : ''].filter(Boolean);
      if (parts.length) names.push(parts.join(' '));
      current = current.parentElement;
    }
    return names;
  }
  function markerText(el) {
    return [
      String(el.className || ''),
      String(el.id || ''),
      attr(el, 'role'),
      attr(el, 'data-role'),
      attr(el, 'aria-label'),
      ancestorClassNames(el).join(' ')
    ].join(' ');
  }
  function selectorPath(el) {
    const parts = [];
    let current = el;
    while (current && current.nodeType === Node.ELEMENT_NODE && parts.length < 7) {
      let part = current.tagName ? current.tagName.toLowerCase() : 'unknown';
      if (current.id) {
        part += '#' + current.id.replace(/[^a-zA-Z0-9_-]/g, '\\$&');
        parts.unshift(part);
        break;
      }
      const classes = String(current.className || '').split(/\s+/).filter(Boolean).slice(0, 3);
      if (classes.length) part += '.' + classes.map((name) => name.replace(/[^a-zA-Z0-9_-]/g, '\\$&')).join('.');
      parts.unshift(part);
      current = current.parentElement;
    }
    return parts.join(' > ');
  }

  const roots = Array.from(document.querySelectorAll([
    '.conversation-list',
    '.ww_conversation',
    '.ww_conversation_list',
    '[class*="conversation-list"]',
    '[class*="ConversationList"]',
    '[class*="contact-list"]',
    '[class*="ContactList"]',
    '[class*="session-list"]',
    '[class*="SessionList"]',
    '[class*="recent-list"]',
    '[class*="RecentList"]'
  ].join(',')));
  const fallbackRoot = document.body || document.documentElement;
  const searchRoots = roots.length ? roots.slice() : [];
  if (fallbackRoot && !searchRoots.includes(fallbackRoot)) searchRoots.push(fallbackRoot);
  const candidates = [];
  const seen = new Set();
  for (const root of searchRoots) {
    const elements = Array.from(root.querySelectorAll([
      'li',
      'a',
      'button',
      '[role="button"]',
      '[class*="conversation"]',
      '[class*="Conversation"]',
      '[class*="contact"]',
      '[class*="Contact"]',
      '[class*="session"]',
      '[class*="Session"]',
      '[class*="user"]',
      '[class*="User"]',
      '[class*="item"]',
      '[class*="Item"]'
    ].join(',')));
    for (const el of elements) {
      if (!visible(el)) continue;
      const text = clean(el.innerText || el.textContent || attr(el, 'aria-label') || attr(el, 'title'));
      if (!text || text.length > 800) continue;
      const rect = rectPayload(el);
      const marker = markerText(el);
      const lowered = `${text} ${marker}`.toLowerCase();
      if (/(ww_input|send-box|input-area|text-panel|placeholder|send-btn|right-column|next-shell-content)/i.test(lowered)) continue;
      if (/^\s*1688\s*AIBUY/i.test(text)) continue;
      const looksContact = /(conversation|contact|session|recent|user|item|ww_conversation|list|\u4f1a\u8bdd|\u8054\u7cfb|\u6700\u8fd1)/i.test(marker);
      const leftish = rect.right <= Math.max(520, (window.innerWidth || 1200) * 0.45);
      if (!looksContact && !leftish) continue;
      const key = `${text}|${Math.round(rect.x / 8)}|${Math.round(rect.y / 8)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const markerValue = `candidate-${seq++}`;
      el.setAttribute(mark, markerValue);
      candidates.push({
        marker: markerValue,
        text,
        tagName: el.tagName ? el.tagName.toLowerCase() : '',
        className: String(el.className || ''),
        id: String(el.id || ''),
        role: attr(el, 'role'),
        selector: selectorPath(el),
        bounding_box: rect,
        ancestor_class_names: ancestorClassNames(el),
        raw_html: String(el.outerHTML || '').slice(0, 2000)
      });
    }
  }
  return candidates;
}
"""


async def _ensure_1688_chat_conversation_selected(
    pages: list[Page],
    *,
    chat_url: str | None,
    product_url: str | None,
    last_sent_message_zh: str | None,
) -> _ChatResumeResult:
    target = _chat_resume_target_from_urls(chat_url=chat_url, product_url=product_url)
    _required_log("[1688_CHAT_RESUME] touid=%s", target.touid or "none")
    _required_log("[1688_CHAT_RESUME] target_login_id=%s", target.target_login_id or "none")

    before_states = await _collect_chat_resume_states(pages)
    raw_no_contact_selected = _resume_states_no_contact_selected(before_states)
    central_messages_visible = _resume_states_central_messages_visible(before_states)
    selected_contact_text = _resume_states_active_contact_text(before_states)
    independently_ready = bool(selected_contact_text)
    no_contact_selected = raw_no_contact_selected and not independently_ready
    conversation_active = central_messages_visible or _resume_states_conversation_active(before_states)
    conversation_active_reason = _resume_states_conversation_active_reason(before_states)
    _required_log("[1688_CHAT_RESUME] no_contact_selected=%s", str(no_contact_selected).lower())
    _required_log("[1688_CHAT_RESUME] central_messages_visible=%s", str(central_messages_visible).lower())
    _required_log("[1688_CHAT_RESUME] conversation_active=%s", str(conversation_active).lower())
    _required_log("[1688_CHAT_RESUME] conversation_active_reason=%s", conversation_active_reason)

    resume_payload: dict[str, Any] = {
        "target": _chat_resume_target_payload(target),
        "before_states": before_states,
        "after_states": [],
        "no_contact_selected": no_contact_selected,
        "raw_no_contact_selected": raw_no_contact_selected,
        "central_messages_visible_before": central_messages_visible,
        "conversation_active_before": conversation_active,
        "conversation_active_reason_before": conversation_active_reason,
        "contact_clicked": False,
        "selected_contact": None,
        "error": None,
    }

    if not no_contact_selected:
        _required_log("[1688_CHAT_RESUME] contact_candidates_count=0")
        _required_log("[1688_CHAT_RESUME] selected_contact=none")
        _required_log("[1688_CHAT_RESUME] contact_clicked=false")
        _required_log("[1688_CHAT_RESUME] conversation_active=%s", str(conversation_active).lower())
        _required_log("[1688_CHAT_RESUME] conversation_active_reason=%s", conversation_active_reason)
        await _save_chat_reader_screenshot(pages, "screenshot_after_resume.png")
        _write_chat_reader_json("resume_state.json", resume_payload)
        _write_chat_reader_json("contact_candidates.json", [])
        return _ChatResumeResult(
            no_contact_selected=False,
            contact_clicked=False,
            conversation_active=conversation_active,
            selected_contact_text=selected_contact_text,
        )

    await _save_chat_reader_screenshot(pages, "screenshot_before_contact_select.png")
    candidates = await _collect_chat_resume_contact_candidates(
        pages,
        target=target,
        last_sent_message_zh=last_sent_message_zh,
    )

    for attempt in range(3):
        if candidates and candidates[0].score >= 55:
            break
        wait_page = _select_chat_reader_screenshot_page(pages)
        if wait_page is not None:
            await _safe_wait_for_timeout(wait_page, 1_000)
        candidates = await _collect_chat_resume_contact_candidates(
            pages,
            target=target,
            last_sent_message_zh=last_sent_message_zh,
        )

    _required_log("[1688_CHAT_RESUME] contact_candidates_count=%s", len(candidates))
    for index, candidate in enumerate(candidates[:20]):
        _required_log(
            "[1688_CHAT_RESUME] contact_candidate index=%s text=%s score=%s reason=%s",
            index,
            _clean_text(candidate.text)[:300] or "none",
            candidate.score,
            candidate.reason or "none",
        )

    contact_payload = [_chat_resume_contact_payload(candidate) for candidate in candidates]
    _write_chat_reader_json("contact_candidates.json", contact_payload)
    resume_payload["contact_candidates"] = contact_payload

    retry_states = await _collect_chat_resume_states(pages)
    retry_central_messages_visible = _resume_states_central_messages_visible(retry_states)
    retry_selected_contact_text = _resume_states_active_contact_text(retry_states)
    retry_independently_ready = bool(retry_selected_contact_text)
    retry_conversation_active = retry_central_messages_visible or _resume_states_conversation_active(retry_states)
    retry_conversation_active_reason = _resume_states_conversation_active_reason(retry_states)
    if retry_independently_ready and retry_conversation_active:
        resume_payload["after_states"] = retry_states
        resume_payload["central_messages_visible_after"] = retry_central_messages_visible
        resume_payload["conversation_active_after"] = retry_conversation_active
        resume_payload["conversation_active_reason_after"] = retry_conversation_active_reason
        _required_log("[1688_CHAT_RESUME] selected_contact=none")
        _required_log("[1688_CHAT_RESUME] contact_clicked=false")
        _required_log(
            "[1688_CHAT_RESUME] central_messages_visible=%s",
            str(retry_central_messages_visible).lower(),
        )
        _required_log("[1688_CHAT_RESUME] conversation_active=%s", str(retry_conversation_active).lower())
        _required_log("[1688_CHAT_RESUME] conversation_active_reason=%s", retry_conversation_active_reason)
        await _save_chat_reader_screenshot(pages, "screenshot_after_resume.png")
        _write_chat_reader_json("resume_state.json", resume_payload)
        return _ChatResumeResult(
            no_contact_selected=False,
            contact_clicked=False,
            conversation_active=retry_conversation_active,
            selected_contact_text=retry_selected_contact_text,
        )

    selected = candidates[0] if candidates and candidates[0].score >= 55 else None
    if selected is None:
        resume_payload["error"] = CHAT_RESUME_MANUAL_ERROR
        resume_payload["after_states"] = retry_states
        resume_payload["central_messages_visible_after"] = retry_central_messages_visible
        resume_payload["conversation_active_after"] = retry_conversation_active
        resume_payload["conversation_active_reason_after"] = retry_conversation_active_reason
        await _save_chat_reader_screenshot(pages, "screenshot_after_resume.png")
        _write_chat_reader_json("resume_state.json", resume_payload)
        _required_log("[1688_CHAT_RESUME] selected_contact=none")
        _required_log("[1688_CHAT_RESUME] contact_clicked=false")
        _required_log("[1688_CHAT_RESUME] central_messages_visible=%s", str(retry_central_messages_visible).lower())
        _required_log("[1688_CHAT_RESUME] conversation_active=%s", str(retry_conversation_active).lower())
        _required_log("[1688_CHAT_RESUME] conversation_active_reason=%s", retry_conversation_active_reason)
        return _ChatResumeResult(
            no_contact_selected=True,
            contact_clicked=False,
            conversation_active=retry_conversation_active,
            manual_required=True,
            error=CHAT_RESUME_MANUAL_ERROR,
        )

    clicked = await _click_chat_resume_contact_candidate(selected)
    _required_log("[1688_CHAT_RESUME] selected_contact=%s", _clean_text(selected.text)[:300] or "none")
    _required_log("[1688_CHAT_RESUME] contact_clicked=%s", str(clicked).lower())
    resume_payload["selected_contact"] = _chat_resume_contact_payload(selected)
    resume_payload["contact_clicked"] = clicked

    if clicked:
        wait_page = _select_chat_reader_screenshot_page(pages)
        if wait_page is not None:
            await _safe_wait_for_timeout(wait_page, 1_500)
    await _save_chat_reader_screenshot(pages, "screenshot_after_contact_select.png")

    after_states = await _collect_chat_resume_states(pages)
    after_raw_no_contact = _resume_states_no_contact_selected(after_states)
    after_central_messages_visible = _resume_states_central_messages_visible(after_states)
    after_selected_contact_text = _resume_states_active_contact_text(after_states)
    after_independently_ready = bool(after_selected_contact_text)
    after_no_contact = after_raw_no_contact and not after_independently_ready
    after_active = after_central_messages_visible or (_resume_states_conversation_active(after_states) and not after_no_contact)
    after_active_reason = _resume_states_conversation_active_reason(after_states)
    resume_payload["after_states"] = after_states
    resume_payload["no_contact_selected_after"] = after_no_contact
    resume_payload["raw_no_contact_selected_after"] = after_raw_no_contact
    resume_payload["central_messages_visible_after"] = after_central_messages_visible
    resume_payload["conversation_active_after"] = after_active
    resume_payload["conversation_active_reason_after"] = after_active_reason

    _required_log("[1688_CHAT_RESUME] central_messages_visible=%s", str(after_central_messages_visible).lower())
    _required_log("[1688_CHAT_RESUME] conversation_active=%s", str(after_active).lower())
    _required_log("[1688_CHAT_RESUME] conversation_active_reason=%s", after_active_reason)
    await _save_chat_reader_screenshot(pages, "screenshot_after_resume.png")
    if not clicked or not after_active:
        resume_payload["error"] = CHAT_RESUME_MANUAL_ERROR
        _write_chat_reader_json("resume_state.json", resume_payload)
        return _ChatResumeResult(
            no_contact_selected=True,
            contact_clicked=clicked,
            conversation_active=after_active,
            manual_required=True,
            selected_contact_text=selected.text,
            error=CHAT_RESUME_MANUAL_ERROR,
        )

    _write_chat_reader_json("resume_state.json", resume_payload)
    return _ChatResumeResult(
        no_contact_selected=True,
        contact_clicked=True,
        conversation_active=True,
        selected_contact_text=selected.text,
    )


async def _collect_chat_resume_states(pages: list[Page]) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    for page_index, page in enumerate(pages):
        page_url = _safe_context_url(page)
        for frame_index, context in enumerate(_page_and_child_frames(page)):
            frame_url = _safe_context_url(context) or page_url
            try:
                raw = await context.evaluate(CHAT_RESUME_STATE_JS)
            except Exception as exc:
                states.append(
                    {
                        "page_index": page_index,
                        "frame_index": frame_index,
                        "page_url": page_url,
                        "frame_url": frame_url,
                        "error": _error_kind(exc),
                    }
                )
                continue
            if not isinstance(raw, dict):
                continue
            payload = dict(raw)
            payload["page_index"] = page_index
            payload["frame_index"] = frame_index
            payload["page_url"] = page_url
            payload["frame_url"] = frame_url
            states.append(payload)
    return states


def _resume_states_no_contact_selected(states: list[dict[str, Any]]) -> bool:
    return any(bool(state.get("no_contact_selected")) for state in states)


def _resume_states_conversation_active(states: list[dict[str, Any]]) -> bool:
    return any(bool(state.get("conversation_active")) for state in states)


def _resume_states_central_messages_visible(states: list[dict[str, Any]]) -> bool:
    return any(bool(state.get("central_messages_visible")) for state in states)


def _resume_states_active_contact_text(states: list[dict[str, Any]]) -> str:
    for state in states:
        if bool(state.get("no_contact_selected")) and not _clean_text(str(state.get("header_text") or "")):
            continue
        header_text = _clean_text(str(state.get("header_text") or ""))
        if header_text and not _resume_state_loading_or_reconnect_detected(state):
            return header_text
    return ""


def _resume_states_conversation_active_reason(states: list[dict[str, Any]]) -> str:
    for state in states:
        if bool(state.get("central_messages_visible")):
            return "central_visible_messages"
    for state in states:
        reason = _clean_text(str(state.get("conversation_active_reason") or ""))
        if reason and reason != "none":
            return reason
    if _resume_states_conversation_active(states):
        return "conversation_state"
    return "none"


def _resume_states_loading_or_reconnect_detected(states: list[dict[str, Any]]) -> bool:
    return any(_resume_state_loading_or_reconnect_detected(state) for state in states)


def _resume_state_loading_or_reconnect_detected(state: dict[str, Any]) -> bool:
    text = " ".join(
        _clean_text(str(state.get(key) or ""))
        for key in (
            "body_text_sample",
            "message_list_text_sample",
            "composer_text_sample",
            "contact_list_text_sample",
            "header_text",
        )
    ).lower()
    return any(marker.lower() in text for marker in CHAT_READER_LOADING_OR_RECONNECT_MARKERS)


def _chat_read_attempt_payload(
    *,
    attempt_number: int,
    elapsed_seconds: float,
    states: list[dict[str, Any]],
    scan_result: _ChatReadScanResult,
    latest_supplier_messages: list[BrowserChatMessageCandidate],
    loading_or_reconnect_visible: bool,
    central_messages_visible: bool,
) -> dict[str, Any]:
    state_by_frame = {
        (int(state.get("page_index") or 0), int(state.get("frame_index") or 0)): state
        for state in states
        if isinstance(state, dict)
    }
    frames: list[dict[str, Any]] = []
    for frame in scan_result.frame_diagnostics:
        state = state_by_frame.get((int(frame.get("page_index") or 0), int(frame.get("frame_index") or 0)), {})
        frame_payload = dict(frame)
        frame_payload["loading_or_reconnect_visible"] = _resume_state_loading_or_reconnect_detected(state) if state else False
        frame_payload["central_messages_visible"] = bool(state.get("central_messages_visible")) or int(frame_payload.get("central_message_candidates_count") or 0) > 0
        frames.append(frame_payload)

    accepted_supplier_messages = [
        _chat_read_candidate_diagnostic_payload(message, reject_reason=None)
        for message in latest_supplier_messages
    ]
    raw_message_bubble_candidates = [
        candidate
        for frame in frames
        for candidate in list(frame.get("candidate_diagnostics") or [])
    ][:250]
    return {
        "attempt": attempt_number,
        "elapsed_seconds": round(elapsed_seconds, 2),
        "pages_scanned": scan_result.pages_count,
        "frames_scanned": scan_result.frames_count,
        "loading_or_reconnect_visible": loading_or_reconnect_visible,
        "central_messages_visible": central_messages_visible,
        "central_message_candidates_count": scan_result.central_message_candidates_count,
        "supplier_messages_count": scan_result.supplier_messages_count,
        "ignored_feedback_marker_count": scan_result.ignored_feedback_marker_count,
        "raw_candidates_count": scan_result.raw_candidates_count,
        "first_candidate_texts": [_truncate_diagnostic_text(message.text) for message in scan_result.messages[:10]],
        "raw_message_bubble_candidates": raw_message_bubble_candidates,
        "accepted_supplier_messages": accepted_supplier_messages,
        "rejected_candidates": scan_result.rejected_candidates[:50],
        "frames": frames,
    }


def _log_chat_read_retry_attempt(attempt_payload: dict[str, Any]) -> None:
    _required_log(
        "[NEGOTIATION_CHECK_READER] attempt=%s elapsed_seconds=%s loading_or_reconnect_visible=%s central_messages_visible=%s central_message_candidates_count=%s supplier_messages_count=%s",
        attempt_payload.get("attempt"),
        attempt_payload.get("elapsed_seconds"),
        str(bool(attempt_payload.get("loading_or_reconnect_visible"))).lower(),
        str(bool(attempt_payload.get("central_messages_visible"))).lower(),
        attempt_payload.get("central_message_candidates_count"),
        attempt_payload.get("supplier_messages_count"),
    )
    for frame in list(attempt_payload.get("frames") or []):
        _required_log(
            "[NEGOTIATION_CHECK_READER] attempt=%s page_url=%s frame_url=%s loading_or_reconnect_visible=%s central_messages_visible=%s central_message_candidates_count=%s supplier_messages_count=%s",
            attempt_payload.get("attempt"),
            frame.get("page_url") or "none",
            frame.get("frame_url") or "none",
            str(bool(frame.get("loading_or_reconnect_visible"))).lower(),
            str(bool(frame.get("central_messages_visible"))).lower(),
            frame.get("central_message_candidates_count"),
            frame.get("supplier_messages_count"),
        )
    for index, text in enumerate(list(attempt_payload.get("first_candidate_texts") or [])[:10]):
        _required_log(
            "[NEGOTIATION_CHECK_READER] attempt=%s candidate_text_%s=%s",
            attempt_payload.get("attempt"),
            index,
            text or "none",
        )
    for rejected in list(attempt_payload.get("rejected_candidates") or [])[:10]:
        _required_log(
            "[NEGOTIATION_CHECK_READER] attempt=%s rejected_candidate text=%s reason=%s",
            attempt_payload.get("attempt"),
            rejected.get("text") or "none",
            rejected.get("reject_reason") or "unknown",
        )


async def _collect_chat_resume_contact_candidates(
    pages: list[Page],
    *,
    target: _ChatResumeTarget,
    last_sent_message_zh: str | None,
) -> list[_ChatResumeContactCandidate]:
    candidates: list[_ChatResumeContactCandidate] = []
    for page in pages:
        page_url = _safe_context_url(page)
        for context in _page_and_child_frames(page):
            frame_url = _safe_context_url(context) or page_url
            try:
                raw_candidates = await context.evaluate(CHAT_RESUME_CONTACT_SCAN_JS)
            except Exception as exc:
                logger.debug("1688_chat_resume_contact_scan_failed frame_url=%s error=%s", frame_url, _error_kind(exc))
                continue
            if not isinstance(raw_candidates, list):
                continue
            for raw in raw_candidates:
                if not isinstance(raw, dict):
                    continue
                text = _clean_text(str(raw.get("text") or ""))
                marker = _clean_text(str(raw.get("marker") or ""))
                if not text or not marker:
                    continue
                score, reason = _score_chat_resume_contact_candidate(
                    raw,
                    target=target,
                    last_sent_message_zh=last_sent_message_zh,
                )
                candidates.append(
                    _ChatResumeContactCandidate(
                        context=context,
                        marker=marker,
                        text=text,
                        score=score,
                        reason=reason,
                        frame_url=frame_url,
                        page_url=page_url,
                        selector=_optional_text(raw.get("selector")),
                        bounding_box=_safe_bounding_box(raw.get("bounding_box")),
                        class_name=_optional_text(raw.get("className")),
                        raw_html=str(raw.get("raw_html") or "")[:2000],
                    )
                )
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    return candidates


def _score_chat_resume_contact_candidate(
    raw: dict[str, Any],
    *,
    target: _ChatResumeTarget,
    last_sent_message_zh: str | None,
) -> tuple[int, str]:
    text = _clean_text(str(raw.get("text") or ""))
    marker = " ".join(
        [
            str(raw.get("className") or ""),
            str(raw.get("id") or ""),
            str(raw.get("role") or ""),
            str(raw.get("selector") or ""),
            " ".join(_safe_string_list(raw.get("ancestor_class_names"))),
            str(raw.get("raw_html") or "")[:500],
        ]
    )
    haystack = _normalize_message_for_match(f"{text} {marker}")
    marker_lower = marker.lower()
    reasons: list[str] = []
    score = 0
    has_contact_marker = _contains_any_lower(marker_lower, ("conversation", "contact", "session", "recent", "ww_user", "item", "list"))

    for term in _chat_resume_target_terms(target.touid):
        if term and term in haystack:
            score += 70
            reasons.append("touid_match")
            break
    for term in _chat_resume_target_terms(target.target_login_id):
        if term and term in haystack:
            score += 90
            reasons.append("target_login_id_match")
            break
    if target.offer_id and target.offer_id in haystack:
        score += 30
        reasons.append("offer_id_match")
    if last_sent_message_zh and _normalize_message_for_match(last_sent_message_zh) in haystack:
        score += 65
        reasons.append("last_sent_preview_match")
    if any(_normalize_message_for_match(reply) in haystack for reply in CHAT_READER_SHORT_SUPPLIER_REPLIES):
        if has_contact_marker:
            score += 70
            reasons.append("short_supplier_preview_match")
        else:
            score += 35
            reasons.append("short_supplier_text_without_contact_marker")
    if has_contact_marker:
        score += 20
        reasons.append("contact_list_marker")

    box = _safe_bounding_box(raw.get("bounding_box")) or {}
    x = _box_float(box, "x", "left")
    right = _box_float(box, "right")
    if x is not None and x <= 420:
        score += 15
        reasons.append("left_contact_area")
    if right is not None and right > 650:
        score -= 25
        reasons.append("not_left_contact_area")

    text_lower = text.lower()
    if _chat_reader_ui_text_marker(text_lower):
        score -= 100
        reasons.append("ui_text")
    if _contains_any_lower(marker_lower, ("ww_input", "send-box", "input-area", "right-column", "next-shell-content")):
        score -= 100
        reasons.append("ui_region")
    if not reasons:
        reasons.append("no_safe_match")
    return score, ",".join(reasons)


def _chat_resume_target_terms(value: str | None) -> list[str]:
    if not value:
        return []
    decoded = _decode_url_value(value)
    stripped = decoded
    if stripped.lower().startswith("cnalichn"):
        stripped = stripped[len("cnalichn") :]
    terms = {
        _normalize_message_for_match(decoded),
        _normalize_message_for_match(stripped),
    }
    return [term for term in terms if term]


async def _click_chat_resume_contact_candidate(candidate: _ChatResumeContactCandidate) -> bool:
    selector = f'[{CHAT_RESUME_CONTACT_MARK_ATTR}="{candidate.marker}"]'
    try:
        locator = candidate.context.locator(selector).first
        if await locator.count() <= 0:
            return False
        await locator.click(timeout=3_000)
        return True
    except Exception as exc:
        logger.debug("1688_chat_resume_contact_click_failed error=%s", _error_kind(exc))
        return False


async def _save_chat_reader_screenshot(pages: list[Page], filename: str) -> None:
    try:
        CHAT_READER_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    page = _select_chat_reader_screenshot_page(pages)
    if page is None:
        return
    try:
        await page.screenshot(path=str(CHAT_READER_DIAGNOSTICS_DIR / filename), full_page=True)
    except Exception as exc:
        logger.debug("1688_chat_reader_%s_failed error=%s", filename, _error_kind(exc))


def _chat_resume_target_from_urls(*, chat_url: str | None, product_url: str | None) -> _ChatResumeTarget:
    parsed = urlparse(chat_url or "")
    query = parse_qs(parsed.query)
    touid = _decode_url_value(_first_query_value(query, "touid"))
    offer_id = _first_query_value(query, "offerId") or _first_query_value(query, "offerid") or _offer_id_from_url(product_url)
    source_payload = _parse_source_value_payload(_first_query_value(query, "sourceValue"))
    target_login_id = _decode_url_value(str(source_payload.get("targetLoginId") or "")) if source_payload else None
    if not target_login_id:
        target_login_id = _decode_url_value(_first_query_value(query, "targetLoginId"))
    if not offer_id and source_payload:
        offer_id_value = source_payload.get("offerId")
        offer_id = str(offer_id_value) if offer_id_value else None
    return _ChatResumeTarget(
        touid=touid or None,
        target_login_id=target_login_id or None,
        offer_id=offer_id or None,
    )


def _chat_resume_target_payload(target: _ChatResumeTarget) -> dict[str, Any]:
    return {
        "touid": target.touid,
        "target_login_id": target.target_login_id,
        "offer_id": target.offer_id,
    }


def _chat_resume_contact_payload(candidate: _ChatResumeContactCandidate) -> dict[str, Any]:
    return {
        "text": candidate.text,
        "score": candidate.score,
        "reason": candidate.reason,
        "frame_url": candidate.frame_url,
        "page_url": candidate.page_url,
        "selector": candidate.selector,
        "bounding_box": candidate.bounding_box,
        "className": candidate.class_name,
        "raw_html": candidate.raw_html,
    }


def _first_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    return str(values[0] or "") or None


def _decode_url_value(value: str | None) -> str:
    if not value:
        return ""
    decoded = str(value)
    for _ in range(4):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    return _clean_text(decoded)


def _parse_source_value_payload(value: str | None) -> dict[str, Any]:
    decoded = _decode_url_value(value)
    if not decoded:
        return {}
    try:
        payload = json.loads(decoded)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


async def _extract_message_texts_from_page(page: Page, *, limit: int) -> list[str]:
    for selector in CHAT_MESSAGE_SELECTORS:
        try:
            locator = page.locator(selector)
            count = min(await locator.count(), 30)
            texts: list[str] = []
            for index in range(max(0, count - 12), count):
                text = await locator.nth(index).inner_text(timeout=1_500)
                text = _clean_text(text)
                if text and text not in texts:
                    texts.append(text)
            if texts:
                return texts[-limit:]
        except (PlaywrightError, PlaywrightTimeoutError):
            continue

    try:
        body_text = await page.locator("body").inner_text(timeout=3_000)
    except (PlaywrightError, PlaywrightTimeoutError):
        return []

    chinese_lines = [
        _clean_text(line)
        for line in body_text.splitlines()
        if _contains_chinese(line) and 3 <= len(line.strip()) <= 500
    ]
    return _unique(chinese_lines)[-limit:]


async def _read_chat_message_candidates_from_pages(
    pages: list[Page],
    *,
    last_sent_message_zh: str | None,
    limit: int,
) -> list[BrowserChatMessageCandidate]:
    scan_result = await _scan_chat_message_candidates_from_pages(
        pages,
        last_sent_message_zh=last_sent_message_zh,
        limit=limit,
        include_text_node_fallback=True,
    )
    return scan_result.messages


async def _read_chat_messages_with_retry(
    *,
    context: Any,
    wait_page: Page | None,
    last_sent_message_zh: str | None,
    limit: int,
    timeout_seconds: float,
    retry_interval_seconds: float,
) -> _ChatReadRetryResult:
    started = monotonic()
    deadline = started + max(0.0, float(timeout_seconds))
    retry_interval_ms = max(250, int(max(0.1, float(retry_interval_seconds)) * 1000))
    attempts: list[dict[str, Any]] = []
    best_messages: list[BrowserChatMessageCandidate] = []
    best_latest_supplier_messages: list[BrowserChatMessageCandidate] = []
    best_pages: list[Page] = []
    best_pages_count = 0
    best_frames_count = 0
    best_ignored_feedback_marker_count = 0
    loading_or_reconnect_detected = False
    central_messages_visible = False
    attempt_number = 0

    while True:
        attempt_number += 1
        pages = _safe_context_pages(context)
        states = await _collect_chat_resume_states(pages)
        scan_result = await _scan_chat_message_candidates_from_pages(
            pages,
            last_sent_message_zh=last_sent_message_zh,
            limit=limit,
            include_text_node_fallback=True,
        )
        latest_supplier_messages = _latest_supplier_messages_after_own(
            scan_result.messages,
            last_sent_message_zh=last_sent_message_zh,
        )
        best_ignored_feedback_marker_count = max(
            best_ignored_feedback_marker_count,
            scan_result.ignored_feedback_marker_count,
        )
        attempt_loading = _resume_states_loading_or_reconnect_detected(states)
        attempt_central_visible = _resume_states_central_messages_visible(states) or scan_result.central_message_candidates_count > 0
        loading_or_reconnect_detected = loading_or_reconnect_detected or attempt_loading
        central_messages_visible = central_messages_visible or attempt_central_visible

        if (
            latest_supplier_messages
            or len(scan_result.messages) >= len(best_messages)
            or not best_pages
        ):
            best_messages = scan_result.messages
            best_latest_supplier_messages = latest_supplier_messages
            best_pages = pages
            best_pages_count = scan_result.pages_count
            best_frames_count = scan_result.frames_count

        elapsed_seconds = monotonic() - started
        attempt_payload = _chat_read_attempt_payload(
            attempt_number=attempt_number,
            elapsed_seconds=elapsed_seconds,
            states=states,
            scan_result=scan_result,
            latest_supplier_messages=latest_supplier_messages,
            loading_or_reconnect_visible=attempt_loading,
            central_messages_visible=attempt_central_visible,
        )
        attempts.append(attempt_payload)
        _log_chat_read_retry_attempt(attempt_payload)

        if latest_supplier_messages:
            return _ChatReadRetryResult(
                messages=scan_result.messages,
                latest_supplier_messages=latest_supplier_messages,
                pages=pages,
                attempts=attempts,
                final_status="supplier_messages_found",
                loading_or_reconnect_detected=loading_or_reconnect_detected,
                central_messages_visible=central_messages_visible,
                pages_count=scan_result.pages_count,
                frames_count=scan_result.frames_count,
                ignored_feedback_marker_count=scan_result.ignored_feedback_marker_count,
            )

        if monotonic() >= deadline:
            break

        sleep_page = _select_chat_reader_screenshot_page(pages) or wait_page
        if sleep_page is not None:
            await _safe_wait_for_timeout(sleep_page, retry_interval_ms)
        else:
            await asyncio.sleep(retry_interval_ms / 1000)

    if best_latest_supplier_messages:
        final_status = "supplier_messages_found"
    elif central_messages_visible:
        final_status = "central_messages_visible_no_supplier"
    elif loading_or_reconnect_detected:
        final_status = "loading_or_reconnect_timeout"
    else:
        final_status = "central_messages_not_loaded"

    return _ChatReadRetryResult(
        messages=best_messages,
        latest_supplier_messages=best_latest_supplier_messages,
        pages=best_pages,
        attempts=attempts,
        final_status=final_status,
        loading_or_reconnect_detected=loading_or_reconnect_detected,
        central_messages_visible=central_messages_visible,
        pages_count=best_pages_count,
        frames_count=best_frames_count,
        ignored_feedback_marker_count=best_ignored_feedback_marker_count,
    )


async def _scan_chat_message_candidates_from_pages(
    pages: list[Page],
    *,
    last_sent_message_zh: str | None,
    limit: int,
    include_text_node_fallback: bool,
) -> _ChatReadScanResult:
    candidates: list[BrowserChatMessageCandidate] = []
    rejected_candidates: list[dict[str, Any]] = []
    frame_diagnostics: list[dict[str, Any]] = []
    global_order = 0
    conversation_frame_count = 0
    scanned_frames_count = 0
    for page_index, page in enumerate(pages):
        page_url = _safe_context_url(page)
        for frame_index, context in enumerate(_page_and_child_frames(page)):
            frame_url = _safe_context_url(context) or page_url
            scanned_frames_count += 1
            if _chat_reader_frame_role(frame_url) == "conversation":
                conversation_frame_count += 1
            frame_payload: dict[str, Any] = {
                "page_index": page_index,
                "frame_index": frame_index,
                "frame_identity": {
                    "kind": "playwright_frame_ordinal",
                    "page_index": page_index,
                    "frame_index": frame_index,
                },
                "page_url": _diagnostic_url(page_url),
                "frame_url": _diagnostic_url(frame_url),
                "raw_message_candidates_count": 0,
                "raw_text_node_candidates_count": 0,
                "accepted_candidates_count": 0,
                "rejected_candidates_count": 0,
                "central_message_candidates_count": 0,
                "supplier_messages_count": 0,
                "first_candidate_texts": [],
                "candidate_diagnostics": [],
            }
            try:
                raw_candidates = await context.evaluate(CHAT_READER_MESSAGE_SCAN_JS)
            except Exception as exc:
                logger.debug("1688_chat_reader_frame_scan_failed frame_url=%s error=%s", frame_url, _error_kind(exc))
                frame_payload["message_scan_error"] = _error_kind(exc)
                raw_candidates = []
            if not isinstance(raw_candidates, list):
                raw_candidates = []
            frame_payload["raw_message_candidates_count"] = len(raw_candidates)
            _consume_raw_chat_candidates(
                raw_candidates,
                candidates=candidates,
                rejected_candidates=rejected_candidates,
                frame_payload=frame_payload,
                frame_url=frame_url,
                page_url=page_url,
                dom_order_base=global_order,
                candidate_source="message_dom",
            )

            if include_text_node_fallback and not _frame_payload_has_supplier(frame_payload):
                try:
                    raw_text_nodes = await context.evaluate(CHAT_READER_TEXT_NODE_SCAN_JS)
                except Exception as exc:
                    logger.debug("1688_chat_reader_text_node_scan_failed frame_url=%s error=%s", frame_url, _error_kind(exc))
                    frame_payload["text_node_scan_error"] = _error_kind(exc)
                    raw_text_nodes = []
                if not isinstance(raw_text_nodes, list):
                    raw_text_nodes = []
                frame_payload["raw_text_node_candidates_count"] = len(raw_text_nodes)
                _consume_raw_chat_candidates(
                    raw_text_nodes,
                    candidates=candidates,
                    rejected_candidates=rejected_candidates,
                    frame_payload=frame_payload,
                    frame_url=frame_url,
                    page_url=page_url,
                    dom_order_base=global_order + 5_000,
                    candidate_source="text_node",
                )

            frame_diagnostics.append(frame_payload)
            global_order += 10_000 + frame_index + page_index

    frames_count = sum(len(_page_and_child_frames(page)) for page in pages)
    navigation_state = _chat_read_navigation_guard_state(len(pages), conversation_frame_count)
    if navigation_state != "ok":
        # The scanned page is the offer list / commerce assistant instead of
        # the conversation.  Scanning it feeds offer-list noise into the brain,
        # so the run is skipped with a distinct error signature.
        _required_log(
            "[1688_CHAT_READ] skipped_wrong_navigation_state reason=no_conversation_frame pages_count=%s frames_count=%s",
            len(pages),
            scanned_frames_count,
        )
        return _ChatReadScanResult(
            messages=[],
            rejected_candidates=[],
            frame_diagnostics=frame_diagnostics,
            pages_count=len(pages),
            frames_count=frames_count,
            raw_candidates_count=0,
            central_message_candidates_count=0,
            supplier_messages_count=0,
            ignored_feedback_marker_count=0,
            navigation_state=navigation_state,
        )

    candidates.sort(key=lambda item: item.dom_order)
    deduped = _dedupe_chat_message_candidates(candidates)
    corrected = _correct_own_message_guesses(deduped, last_sent_message_zh=last_sent_message_zh)
    limited = corrected[-max(1, limit):]
    counts = _chat_message_counts(limited)
    return _ChatReadScanResult(
        messages=limited,
        rejected_candidates=rejected_candidates[:250],
        frame_diagnostics=frame_diagnostics,
        pages_count=len(pages),
        frames_count=frames_count,
        raw_candidates_count=sum(
            int(frame.get("raw_message_candidates_count") or 0) + int(frame.get("raw_text_node_candidates_count") or 0)
            for frame in frame_diagnostics
        ),
        central_message_candidates_count=sum(
            1
            for message in limited
            if message.candidate_zone == "central_chat" and message.message_type == "message"
        ),
        supplier_messages_count=counts["supplier"],
        ignored_feedback_marker_count=_ignored_feedback_marker_count(rejected_candidates),
    )


def _chat_read_navigation_guard_state(pages_count: int, conversation_frame_count: int) -> str:
    """Decide whether the scanned page set contains the conversation at all."""

    if pages_count and conversation_frame_count == 0:
        return "non_conversation_frame"
    return "ok"


def _ignored_feedback_marker_count(rejected_candidates: list[dict[str, Any]]) -> int:
    seen_texts: set[str] = set()
    for candidate in rejected_candidates:
        if str(candidate.get("reject_reason") or "") != "feedback_rating_marker":
            continue
        text = _clean_text(str(candidate.get("text") or ""))
        if text:
            seen_texts.add(text)
    return len(seen_texts)


def canonical_chat_candidate_source(value: Any) -> str:
    """Normalize known provenance without granting authority to unknown values."""
    if type(value) is not str:
        return "unknown"
    if value in STRUCTURAL_CHAT_CANDIDATE_SOURCES:
        return value
    if value.strip().casefold() == "text_node":
        return "text_node"
    return "unknown"


def _candidate_source_from_extraction_path(raw: Any, scan_source: str) -> str:
    source = canonical_chat_candidate_source(scan_source)
    if source == "text_node":
        return "text_node"
    if source != "message_dom":
        return "unknown"
    if not isinstance(raw, dict):
        return "unknown"
    if canonical_chat_candidate_source(raw.get("node_kind")) == "text_node":
        return "text_node"
    if "candidate_source" not in raw:
        # The structural scanner emits unlabelled message DOM candidates.
        return "message_dom"
    # Only the structural scanner may distinguish its own central rows.
    return canonical_chat_candidate_source(raw["candidate_source"])


def _consume_raw_chat_candidates(
    raw_candidates: list[Any],
    *,
    candidates: list[BrowserChatMessageCandidate],
    rejected_candidates: list[dict[str, Any]],
    frame_payload: dict[str, Any],
    frame_url: str | None,
    page_url: str | None,
    dom_order_base: int,
    candidate_source: str,
) -> None:
    accepted_texts = list(frame_payload.get("first_candidate_texts") or [])
    owner_linked_translation_indexes = _owner_linked_browser_translation_raw_indexes(
        raw_candidates,
        default_candidate_source=candidate_source,
    )
    for raw_index, raw in enumerate(raw_candidates):
        source = _candidate_source_from_extraction_path(raw, candidate_source)
        candidate = _chat_message_candidate_from_raw(
            raw,
            frame_url=frame_url,
            page_url=page_url,
            dom_order_base=dom_order_base,
            candidate_source=source,
        )
        if candidate is None:
            continue
        if source not in STRUCTURAL_CHAT_CANDIDATE_SOURCES:
            text_node_rescued = source == "text_node" and _chat_reader_text_node_supplier_bubble_rescue(
                candidate,
                marker_lower=_chat_reader_candidate_marker(candidate).lower(),
                text=_candidate_message_text(candidate),
            )
            if not text_node_rescued:
                _record_rejected_chat_candidate(
                    candidate,
                    reject_reason=(
                        "non_authoritative_text_node"
                        if source == "text_node"
                        else "non_authoritative_candidate_source"
                    ),
                    rejected_candidates=rejected_candidates,
                    frame_payload=frame_payload,
                )
                continue
        if raw_index in owner_linked_translation_indexes:
            _record_rejected_chat_candidate(
                candidate,
                reject_reason="browser_translation_duplicate",
                rejected_candidates=rejected_candidates,
                frame_payload=frame_payload,
            )
            continue
        cleaned_candidates, ignored_line_candidates = clean_chat_message_candidate_lines(candidate)
        accepted_candidates: list[BrowserChatMessageCandidate] = []
        translation_fallback_blocked = any(
            reject_reason not in {"browser_translation_duplicate", "message_metadata"}
            for _ignored_candidate, reject_reason in ignored_line_candidates
        )
        for cleaned_candidate in cleaned_candidates:
            reject_reason = _chat_reader_candidate_rejection_reason(cleaned_candidate)
            if reject_reason:
                if reject_reason == "own_message":
                    candidates.append(
                        replace(
                            cleaned_candidate,
                            sender_guess="user",
                            sender_reason=(cleaned_candidate.sender_reason + "|own_message_context").strip("|"),
                        )
                    )
                if reject_reason != "message_metadata":
                    translation_fallback_blocked = True
                _record_rejected_chat_candidate(
                    cleaned_candidate,
                    reject_reason=reject_reason,
                    rejected_candidates=rejected_candidates,
                    frame_payload=frame_payload,
                )
                continue
            accepted_candidates.append(cleaned_candidate)

        original_message_captured = any(
            accepted_candidate.message_type == "message"
            and _contains_chinese(accepted_candidate.text)
            for accepted_candidate in accepted_candidates
        )
        for ignored_candidate, reject_reason in ignored_line_candidates:
            if (
                not translation_fallback_blocked
                and reject_reason == "browser_translation_duplicate"
                and _should_keep_browser_translation_fallback(
                    ignored_candidate,
                    original_message_captured=original_message_captured,
                )
            ):
                ignored_candidate = replace(
                    ignored_candidate,
                    sender_reason=(ignored_candidate.sender_reason + "|browser_translation_fallback").strip("|"),
                )
                accepted_candidates.append(ignored_candidate)
                _required_log(
                    "[1688_CHAT_READ] browser_translation_fallback_kept text=%s sender_guess=%s",
                    _clean_text(ignored_candidate.text)[:300] or "none",
                    ignored_candidate.sender_guess,
                )
                continue
            _record_rejected_chat_candidate(
                ignored_candidate,
                reject_reason=reject_reason,
                rejected_candidates=rejected_candidates,
                frame_payload=frame_payload,
            )

        accepted_candidates.sort(key=lambda item: item.dom_order)
        for cleaned_candidate in accepted_candidates:
            candidates.append(cleaned_candidate)
            diagnostic_payload: dict[str, Any] | None = None
            frame_identity: dict[str, Any] | None = None
            retain_diagnostic = _chat_read_should_retain_candidate_diagnostic(
                frame_payload,
                event_kind="accepted",
            )
            log_available = _chat_read_provenance_log_may_emit(
                frame_payload,
                event_kind="accepted",
            )
            if retain_diagnostic or log_available:
                frame_identity = _chat_read_frame_identity(frame_payload)
                diagnostic_payload = _chat_read_candidate_diagnostic_payload(
                    cleaned_candidate,
                    reject_reason=None,
                    frame_identity=frame_identity,
                )
            if retain_diagnostic and diagnostic_payload is not None:
                _chat_read_append_candidate_diagnostic(
                    frame_payload,
                    diagnostic_payload,
                    event_kind="accepted",
                )
            _log_chat_read_candidate_provenance(
                "accepted_candidate_provenance",
                cleaned_candidate,
                frame_identity=frame_identity,
                reject_reason=None,
                frame_payload=frame_payload,
                observability_fields=diagnostic_payload,
            )
            frame_payload["accepted_candidates_count"] = int(frame_payload.get("accepted_candidates_count") or 0) + 1
            if cleaned_candidate.candidate_zone == "central_chat" and cleaned_candidate.message_type == "message":
                frame_payload["central_message_candidates_count"] = int(frame_payload.get("central_message_candidates_count") or 0) + 1
            if cleaned_candidate.sender_guess == "supplier" and cleaned_candidate.message_type == "message":
                frame_payload["supplier_messages_count"] = int(frame_payload.get("supplier_messages_count") or 0) + 1
                _required_log(
                    "[1688_CHAT_READ] accepted_supplier_bubble text=%s row_rect=%s bubble_rect=%s",
                    _chat_read_observability_text(cleaned_candidate.text, limit=500) or "none",
                    _chat_read_observability_json_for_log(
                        _chat_read_observability_mapping(
                            cleaned_candidate.row_rect or cleaned_candidate.bounding_box
                        )
                        or {}
                    ),
                    _chat_read_observability_json_for_log(
                        _chat_read_observability_mapping(
                            cleaned_candidate.bubble_rect or cleaned_candidate.bounding_box
                        )
                        or {}
                    ),
                )
            if len(accepted_texts) < 10:
                accepted_texts.append(_chat_read_observability_text(cleaned_candidate.text) or "")
    frame_payload["first_candidate_texts"] = accepted_texts


def _owner_linked_browser_translation_raw_indexes(
    raw_candidates: list[Any],
    *,
    default_candidate_source: str,
) -> set[int]:
    """Find standalone browser translations using stable message ownership.

    The scan can expose a translated child as a second DOM candidate.  Grouping
    the complete raw batch first makes suppression independent of DOM candidate
    order while keeping unrelated Cyrillic conversation messages eligible.
    """

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for index, raw in enumerate(raw_candidates):
        if not isinstance(raw, dict):
            continue
        source = _candidate_source_from_extraction_path(raw, default_candidate_source)
        if source != "message_dom":
            continue
        owner_identity = _raw_chat_message_owner_identity(raw)
        if owner_identity is None:
            continue
        text = _clean_chat_candidate_text(str(raw.get("text") or ""))
        if not text:
            continue

        group = groups.setdefault(
            owner_identity,
            {
                "has_chinese_original": False,
                "embedded_translation_texts": set(),
                "standalone_translation_candidates": [],
            },
        )
        has_chinese = _contains_chinese(text)
        has_cyrillic = _contains_cyrillic(text)
        if has_chinese:
            group["has_chinese_original"] = True
            for line in _chat_candidate_text_lines(text):
                if _contains_cyrillic(line) and not _contains_chinese(line):
                    normalized = _normalize_message_for_match(line)
                    if normalized:
                        group["embedded_translation_texts"].add(normalized)
        if (
            has_cyrillic
            and not has_chinese
            and _raw_looks_like_browser_translation_node(raw)
        ):
            group["standalone_translation_candidates"].append(
                (index, _normalize_message_for_match(text))
            )

    rejected_indexes: set[int] = set()
    for group in groups.values():
        if not group["has_chinese_original"]:
            continue
        embedded_translation_texts = group["embedded_translation_texts"]
        for index, normalized_text in group["standalone_translation_candidates"]:
            if not embedded_translation_texts or normalized_text in embedded_translation_texts:
                rejected_indexes.add(index)
    return rejected_indexes


def _raw_chat_message_owner_identity(raw: dict[str, Any]) -> tuple[str, str] | None:
    owner_message_id = _optional_text(raw.get("owner_message_id"))
    if owner_message_id:
        return "message_id", owner_message_id
    owner_selector = _optional_text(raw.get("owner_selector"))
    if owner_selector:
        return "owner_selector", owner_selector
    return None


def _raw_looks_like_browser_translation_node(raw: dict[str, Any]) -> bool:
    marker = " ".join(
        (
            str(raw.get("selector") or ""),
            str(raw.get("css_path") or ""),
            str(raw.get("className") or ""),
            str(raw.get("owner_class") or ""),
            " ".join(_safe_string_list(raw.get("ancestor_class_names"))),
        )
    ).casefold()
    translation_child = re.search(
        r"(?:^|[.\s>#:_-])trans(?=$|[.\s>#:_\[:(-])",
        marker,
    )
    own_trans_class = bool(
        re.search(r"(?:^|\s)trans(?:\s|$)", str(raw.get("className") or "").strip())
    )
    return bool(
        (translation_child or own_trans_class)
        and (
            own_trans_class
            or any(
                value in marker
                for value in ("expression-parser", "biz-expression-editor", "editbox")
            )
        )
    )


def _record_rejected_chat_candidate(
    candidate: BrowserChatMessageCandidate,
    *,
    reject_reason: str,
    rejected_candidates: list[dict[str, Any]],
    frame_payload: dict[str, Any],
) -> None:
    retain_diagnostic = _chat_read_should_retain_candidate_diagnostic(
        frame_payload,
        event_kind="rejected",
    )
    retain_scan_result = len(rejected_candidates) < CHAT_READER_CANDIDATE_DIAGNOSTIC_CAP
    log_available = _chat_read_provenance_log_may_emit(
        frame_payload,
        event_kind="rejected",
    )
    rejected_payload: dict[str, Any] | None = None
    frame_identity: dict[str, Any] | None = None
    if retain_diagnostic or retain_scan_result or log_available:
        frame_identity = _chat_read_frame_identity(frame_payload)
        rejected_payload = _chat_read_candidate_diagnostic_payload(
            candidate,
            reject_reason=reject_reason,
            frame_identity=frame_identity,
        )
    if rejected_payload is not None and retain_scan_result:
        rejected_candidates.append(rejected_payload)
    elif reject_reason == "feedback_rating_marker":
        # The reader's semantic feedback-marker count needs the original text,
        # but discarded diagnostics must not trigger a provenance projection.
        rejected_candidates.append({"text": candidate.text, "reject_reason": reject_reason})
    if retain_diagnostic and rejected_payload is not None:
        _chat_read_append_candidate_diagnostic(
            frame_payload,
            rejected_payload,
            event_kind="rejected",
        )
    frame_payload["rejected_candidates_count"] = int(frame_payload.get("rejected_candidates_count") or 0) + 1
    _required_log(
        "[1688_CHAT_READ] ignored_ui_candidate text=%s reason=%s",
        (
            _chat_read_observability_text(candidate.text)
            if rejected_payload is not None
            else "omitted"
        )
        or "none",
        reject_reason,
    )
    _log_chat_read_candidate_provenance(
        "rejected_candidate_provenance",
        candidate,
        frame_identity=frame_identity,
        reject_reason=reject_reason,
        frame_payload=frame_payload,
        observability_fields=rejected_payload,
    )


def _frame_payload_has_supplier(frame_payload: dict[str, Any]) -> bool:
    try:
        return int(frame_payload.get("supplier_messages_count") or 0) > 0
    except (TypeError, ValueError):
        return False


def _chat_message_candidate_from_raw(
    raw: Any,
    *,
    frame_url: str | None,
    page_url: str | None,
    dom_order_base: int,
    candidate_source: str | None = None,
) -> BrowserChatMessageCandidate | None:
    if not isinstance(raw, dict):
        return None
    text = _clean_chat_candidate_text(str(raw.get("text") or ""))
    if not text:
        return None
    raw_zone = _coerce_candidate_zone(raw.get("candidate_zone"))
    try:
        dom_order = int(raw.get("dom_order") or 0)
    except (TypeError, ValueError):
        dom_order = 0
    owner_kind, owner_selector, owner_class = _chat_reader_owner_from_raw(raw)
    candidate = BrowserChatMessageCandidate(
        text=text,
        sender_guess=_coerce_sender_guess(raw.get("sender_guess")),
        sender_reason=_optional_text(raw.get("sender_reason")) or "",
        timestamp=_optional_text(raw.get("timestamp")),
        frame_url=frame_url,
        page_url=page_url,
        selector=_optional_text(raw.get("selector")),
        css_path=_optional_text(raw.get("css_path")),
        bounding_box=_safe_bounding_box(raw.get("bounding_box")),
        candidate_zone=raw_zone if raw_zone != "unknown" else _infer_chat_candidate_zone_from_raw(raw),
        tag_name=_optional_text(raw.get("tagName")),
        class_name=_optional_text(raw.get("className")),
        element_id=_optional_text(raw.get("id")),
        role=_optional_text(raw.get("role")),
        ancestor_class_names=_safe_string_list(raw.get("ancestor_class_names")),
        raw_html=str(raw.get("raw_html") or "")[:3000],
        message_type=_coerce_message_type(raw.get("message_type")),
        dom_order=dom_order_base + dom_order,
        candidate_source=canonical_chat_candidate_source(
            raw.get("candidate_source") if candidate_source is None else candidate_source
        ),
        central_panel_rect=_safe_bounding_box(raw.get("central_panel_rect")),
        composer_rect=_safe_bounding_box(raw.get("composer_rect")),
        row_rect=_safe_bounding_box(raw.get("row_rect")),
        bubble_rect=_safe_bounding_box(raw.get("bubble_rect")),
        raw_text=str(raw.get("raw_text") or raw.get("text") or "")[:3000],
        is_displayed=_optional_bool(raw.get("is_displayed")),
        inside_central_panel=_optional_bool(raw.get("inside_central_panel")),
        frame_role=_chat_reader_frame_role(frame_url),
        owner_kind=owner_kind,
        owner_selector=owner_selector,
        owner_class=owner_class,
        owner_message_id=_optional_text(raw.get("owner_message_id")),
    )
    candidate = _correct_chat_candidate_zone(candidate)
    return _infer_unknown_chat_candidate_sender(candidate)


def _chat_reader_frame_role(frame_url: str | None) -> str:
    """Classify the existing frame URL without reading DOM text or query text."""
    try:
        parsed = urlparse(str(frame_url or ""))
    except (TypeError, ValueError):
        return "unapproved"
    if (parsed.hostname or "").casefold() != "air.1688.com":
        return "unapproved"
    path = (parsed.path or "").casefold()
    if "/ww-bulk-inquiry-modal/assistant" in path:
        return "commerce_assistant"
    if "/def_cbu_web_im_core/" in path or path.endswith("/def_cbu_web_im_core"):
        return "conversation"
    return "unapproved"


def _chat_reader_owner_from_raw(raw: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Preserve explicit owner evidence or classify existing structural metadata.

    This deliberately uses no visible message text and changes no DOM scanning
    or candidate-selection behavior.
    """
    explicit_kind = _coerce_chat_owner_kind(raw.get("owner_kind"))
    explicit_selector = _optional_text(raw.get("owner_selector"))
    explicit_class = _optional_text(raw.get("owner_class"))
    if explicit_kind != "unknown":
        return explicit_kind, explicit_selector, explicit_class

    ancestry_marker_parts = [
        str(raw.get("className") or ""),
        str(raw.get("id") or ""),
        str(raw.get("role") or ""),
        str(raw.get("selector") or ""),
        str(raw.get("css_path") or ""),
        " ".join(_safe_string_list(raw.get("ancestor_class_names"))),
        str(raw.get("nearest_message_like_ancestor_class") or ""),
        str(raw.get("nearest_message_like_ancestor_selector") or ""),
    ]
    ancestry_marker = " ".join(ancestry_marker_parts).casefold()
    marker = f'{ancestry_marker} {str(raw.get("raw_html") or "")[:1200]}'.casefold()
    selector = (
        explicit_selector
        or _optional_text(raw.get("nearest_message_like_ancestor_selector"))
        or _optional_text(raw.get("selector"))
    )
    class_name = (
        explicit_class
        or _optional_text(raw.get("nearest_message_like_ancestor_class"))
        or _optional_text(raw.get("className"))
    )
    if re.search(r"im-template-msg|dx-msg-wrap|template-msg|rich-template|tpl-(?:msg|wrap|card)", marker):
        return "rich_template", selector, class_name
    if re.search(r"product-card|offer-card|goods-card|sku-card|item-card|offeritem|offer-info|offerinfo|subinfo", marker):
        return "product_card", selector, class_name
    if re.search(r"commerce-card|coupon-card|promotion-card|marketing-card|trade-card", marker):
        return "commerce_card", selector, class_name
    if re.search(
        r"ai[-_ ]?assistant|assistant[-_ ]?(?:panel|card|module|widget)|"
        r"intelligent[-_ ]?(?:assistant|recommend(?:ation)?)|"
        r"smart[-_ ]?(?:assistant|recommend(?:ation)?)|aibuy|copilot",
        marker,
    ):
        return "assistant_ui", selector, class_name
    if re.search(
        r"recommend(?:ation)?[-_ ]?(?:card|panel|module|widget|container|section)|"
        r"suggest(?:ion|ed)?[-_ ]?(?:card|panel|module|widget)",
        marker,
    ):
        return "recommendation_card", selector, class_name
    if re.search(
        r"quick[-_ ]?(?:action|reply)|suggested[-_ ]?reply|"
        r"shortcut[-_ ]?(?:action|reply)|message[-_ ]?toolbar|action[-_ ]?(?:bar|list|toolbar)",
        ancestry_marker,
    ):
        return "quick_action", selector, class_name
    if re.search(
        r"system-message|system-notice|notice-message|message-notice|message-divider|time-divider|"
        r"system-banner|notice-banner|announcement|toast|alert-banner",
        marker,
    ):
        return "system_message", selector, class_name
    if re.search(
        r"message-item-line|message-item|message-row|msg-row|im-message|ww[_-]message|chat-message|msg-item|dialog-item|conversation-item",
        marker,
    ):
        return "conversational_message", selector, class_name
    if re.search(
        r"bubble|msg-content|message-content|msg-text|message-text|text-content|msg-bubble|chat-bubble",
        marker,
    ):
        # Generic bubble vocabulary still proves a conversational row even when
        # the 1688 row-class names change; everything else keeps failing closed.
        return "conversational_message", selector, class_name
    return "unknown", selector, class_name


def _coerce_chat_owner_kind(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {
        "conversational_message",
        "rich_template",
        "commerce_card",
        "product_card",
        "assistant_ui",
        "recommendation_card",
        "quick_action",
        "system_message",
        "unknown",
    }:
        return normalized
    return "unknown"


def clean_chat_message_candidate_lines(
    candidate: BrowserChatMessageCandidate,
) -> tuple[list[BrowserChatMessageCandidate], list[tuple[BrowserChatMessageCandidate, str]]]:
    lines = _chat_candidate_text_lines(candidate.text)
    if not lines:
        return [], []

    metadata_names = _chat_reader_metadata_names_from_lines(lines)
    candidate_has_chinese = any(_contains_chinese(line) for line in lines)
    cleaned: list[BrowserChatMessageCandidate] = []
    ignored: list[tuple[BrowserChatMessageCandidate, str]] = []
    for index, raw_line in enumerate(lines):
        line = _clean_text(raw_line)
        if not line:
            continue
        line_candidate = replace(candidate, text=line, dom_order=_line_candidate_dom_order(candidate, index))
        stripped_line, duplicate_text = _strip_browser_translation_duplicate_tail(line)
        if duplicate_text:
            ignored.append(
                (
                    replace(line_candidate, text=duplicate_text),
                    "browser_translation_duplicate",
                )
            )
            line = stripped_line
            line_candidate = replace(line_candidate, text=line, translation_provenance=duplicate_text)

        stripped_line, system_footer = _strip_system_footer_tail(line)
        if system_footer:
            ignored.append(
                (
                    replace(line_candidate, text=system_footer),
                    "system_footer",
                )
            )
            line = stripped_line
            line_candidate = replace(line_candidate, text=line)

        metadata_prefix, message_remainder = _split_leading_message_metadata_prefix(line)
        if message_remainder:
            ignored.append(
                (
                    replace(line_candidate, text=metadata_prefix),
                    "message_metadata",
                )
            )
            line = message_remainder
            line_candidate = replace(line_candidate, text=line)

        next_line = lines[index + 1] if index + 1 < len(lines) else ""
        if _chat_reader_name_above_timestamp_marker(line, next_line):
            ignored.append((line_candidate, "message_metadata"))
            continue

        reject_reason = _chat_reader_line_rejection_reason(
            line,
            metadata_names=metadata_names,
            candidate_has_chinese=candidate_has_chinese,
        )
        if reject_reason:
            ignored.append((line_candidate, reject_reason))
            continue
        cleaned.append(line_candidate)

    translation_duplicates = [
        item.text for item, reason in ignored if reason == "browser_translation_duplicate"
    ]
    if translation_duplicates and cleaned:
        # The row's own Cyrillic line(s) are 1688's inline translation of the
        # Chinese message; keep the evidence on the authoritative row instead
        # of dropping it with the duplicate.
        inline_provenance = "\n".join(translation_duplicates)
        cleaned = [
            replace(item, translation_provenance=item.translation_provenance or inline_provenance)
            if _contains_chinese(item.text)
            else item
            for item in cleaned
        ]
    return cleaned, ignored


def _chat_reader_name_above_timestamp_marker(line: str, next_line: str) -> bool:
    """Treat a short clean line directly above a pure timestamp as the nick.

    1688 renders the sender nick and time as a two-line header above the
    bubble; without this rule the nick line passed every text-level check and
    entered the conversation as a supplier message.
    """

    clean = _clean_text(line)
    if not clean or len(clean) > 40 or not _contains_chinese(clean):
        return False
    if re.search(r"[\u3002\uff01\uff1f!?，,；;：:]", clean):
        return False
    next_clean = _clean_text(next_line)
    if not next_clean:
        return False
    return bool(_chat_reader_timestamp_pattern().fullmatch(next_clean)) or bool(
        re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", next_clean)
    )


def _split_leading_message_metadata_prefix(line: str) -> tuple[str, str | None]:
    """Split a glued single-line row into its metadata prefix and message.

    1688 sometimes renders the sender nick and timestamp on the same visual
    line as the message text.  Trusting the whole line as metadata discarded
    the message; trusting it as a message leaked the nick and timestamp.
    """

    clean = _clean_text(line)
    if not clean or not _contains_chinese(clean):
        return clean, None
    timestamp_match = _chat_reader_timestamp_pattern().search(clean)
    if timestamp_match is None:
        return clean, None
    remainder = clean[timestamp_match.end():].strip(" \t-:：|｜")
    if not remainder or not _contains_chinese(remainder):
        return clean, None
    prefix = clean[:timestamp_match.end()].strip(" \t-:：|｜")
    prefix_without_timestamp = _clean_text(
        _chat_reader_timestamp_pattern().sub(" ", prefix)
    ).strip(" \t-:：|｜")
    if not prefix_without_timestamp or len(prefix_without_timestamp) > 40:
        return clean, None
    if re.search(r"[\u3002\uff01\uff1f!?]", prefix_without_timestamp):
        return clean, None
    return prefix, remainder


def _chat_reader_line_rejection_reason(
    line: str,
    *,
    metadata_names: set[str],
    candidate_has_chinese: bool,
) -> str | None:
    if candidate_has_chinese and _contains_cyrillic(line) and not _contains_chinese(line):
        return "browser_translation_duplicate"
    if _chat_reader_ui_placeholder_marker(line):
        return "ui_text_marker"
    if _chat_reader_feedback_rating_marker(line):
        return "feedback_rating_marker"
    if _chat_reader_history_load_more_marker(line):
        return "history_load_more_marker"
    if _chat_reader_system_footer_marker(line):
        return "system_footer"
    if _chat_reader_unread_marker(line):
        return "unread_marker"
    if _chat_reader_supplier_name_only_marker(line):
        return "supplier_name_only"
    if _chat_reader_product_ui_text_marker(line):
        return "ui_text_marker"
    if _chat_reader_message_metadata_marker(line, metadata_names=metadata_names):
        return "message_metadata"
    return None


def _should_keep_browser_translation_fallback(
    candidate: BrowserChatMessageCandidate,
    *,
    original_message_captured: bool,
) -> bool:
    if original_message_captured:
        return False

    text = _candidate_message_text(candidate)
    if not text or _contains_chinese(text) or not _contains_cyrillic(text):
        return False
    if candidate.sender_guess not in {"supplier", "user"}:
        return False
    if candidate.message_type != "message":
        return False
    if _coerce_candidate_zone(candidate.candidate_zone) != "central_chat":
        return False
    if candidate.candidate_source != "message_dom":
        return False

    marker_lower = _chat_reader_candidate_marker(candidate).lower()
    if not _has_message_dom_bubble_marker(marker_lower):
        return False
    reject_reason = _chat_reader_candidate_rejection_reason(candidate)
    if reject_reason is None:
        return True
    ui_marker = _chat_reader_ui_text_marker(text.lower())
    return (
        reject_reason == "ui_text_marker"
        and ui_marker == "\u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c"
        and _normalize_message_for_match(text)
        != _normalize_message_for_match("\u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c")
    )


def _correct_chat_candidate_zone(candidate: BrowserChatMessageCandidate) -> BrowserChatMessageCandidate:
    if candidate.candidate_zone == "input_composer" and _candidate_overlaps_composer(candidate):
        return candidate
    if candidate.candidate_zone == "input_composer" and not candidate.composer_rect:
        return candidate
    if candidate.inside_central_panel is True and candidate.candidate_zone in {"left_contact_list", "input_composer", "unknown"}:
        return replace(candidate, candidate_zone="central_chat")
    if candidate.candidate_zone != "input_composer" or candidate.candidate_source != "message_dom":
        return candidate
    marker_lower = _chat_reader_candidate_marker(candidate).lower()
    if not _has_message_dom_bubble_marker(marker_lower):
        return candidate
    text_lower = _candidate_message_text(candidate).lower()
    if _looks_like_composer_counter(candidate.text) or _chat_reader_ui_text_marker(text_lower):
        return candidate
    return replace(candidate, candidate_zone="central_chat")


def _infer_unknown_chat_candidate_sender(candidate: BrowserChatMessageCandidate) -> BrowserChatMessageCandidate:
    if candidate.frame_role == "commerce_assistant":
        return replace(
            candidate,
            sender_guess="unknown",
            sender_reason="frame_commerce_assistant",
        )
    if candidate.owner_kind == "unknown":
        return replace(
            candidate,
            sender_guess="unknown",
            sender_reason="owner_unknown",
        )
    if candidate.owner_kind in {
        "rich_template",
        "commerce_card",
        "product_card",
        "assistant_ui",
        "recommendation_card",
        "quick_action",
        "system_message",
    }:
        return replace(
            candidate,
            sender_guess="unknown",
            sender_reason=f"owner_{candidate.owner_kind}",
        )
    geometry = _chat_candidate_sender_from_geometry(candidate)
    if geometry is not None and candidate.sender_guess == "unknown":
        return replace(candidate, sender_guess=geometry[0], sender_reason=geometry[1])
    if candidate.sender_guess != "unknown":
        return candidate
    marker_lower = _chat_reader_candidate_marker(candidate).lower()
    if _contains_any_lower(marker_lower, ("self", "own", "mine", "from-me", "from_me", "right", "outgoing", "buyer", "my-message", "is-me")):
        return replace(candidate, sender_guess="user", sender_reason="python_marker_own")
    if _contains_any_lower(marker_lower, ("supplier", "seller", "shop", "other", "left", "incoming", "from-peer", "from_peer", "receive", "received")):
        return replace(candidate, sender_guess="supplier", sender_reason="python_marker_supplier")
    if candidate.candidate_zone != "central_chat" or candidate.message_type != "message":
        return candidate

    text = _candidate_message_text(candidate)
    if not (_looks_like_short_business_reply(text) or _normalized_short_reply(text) in CHAT_READER_SHORT_SUPPLIER_REPLIES):
        return candidate

    box = candidate.bounding_box or {}
    x = _box_float(box, "x", "left")
    right = _box_float(box, "right")
    if x is not None and (x >= 650 or (right is not None and right >= 900 and x >= 560)):
        return replace(candidate, sender_guess="user", sender_reason="python_right_bubble")
    return replace(candidate, sender_guess="supplier", sender_reason="python_left_business_reply")


def _candidate_overlaps_composer(candidate: BrowserChatMessageCandidate) -> bool:
    return _rects_overlap(candidate.bounding_box or candidate.bubble_rect, candidate.composer_rect)


def _rects_overlap(first: dict[str, Any] | None, second: dict[str, Any] | None) -> bool:
    if not first or not second:
        return False
    first_left = _box_float(first, "left", "x")
    first_top = _box_float(first, "top", "y")
    first_right = _box_right(first)
    first_bottom = _box_bottom(first)
    second_left = _box_float(second, "left", "x")
    second_top = _box_float(second, "top", "y")
    second_right = _box_right(second)
    second_bottom = _box_bottom(second)
    if None in {first_left, first_top, first_right, first_bottom, second_left, second_top, second_right, second_bottom}:
        return False
    return bool(
        min(float(first_right), float(second_right)) > max(float(first_left), float(second_left))
        and min(float(first_bottom), float(second_bottom)) > max(float(first_top), float(second_top))
    )


def _box_right(box: dict[str, Any]) -> float | None:
    right = _box_float(box, "right")
    if right is not None:
        return right
    left = _box_float(box, "left", "x")
    width = _box_float(box, "width")
    return left + width if left is not None and width is not None else None


def _box_bottom(box: dict[str, Any]) -> float | None:
    bottom = _box_float(box, "bottom")
    if bottom is not None:
        return bottom
    top = _box_float(box, "top", "y")
    height = _box_float(box, "height")
    return top + height if top is not None and height is not None else None


def _chat_candidate_sender_from_geometry(candidate: BrowserChatMessageCandidate) -> tuple[str, str] | None:
    if candidate.candidate_zone != "central_chat" or candidate.message_type != "message":
        return None
    panel = candidate.central_panel_rect or {}
    bubble = candidate.bubble_rect or candidate.bounding_box or candidate.row_rect or {}
    panel_left = _box_float(panel, "left", "x")
    panel_right = _box_right(panel)
    bubble_left = _box_float(bubble, "left", "x")
    bubble_right = _box_right(bubble)
    if None in {panel_left, panel_right, bubble_left, bubble_right}:
        return None
    panel_width = float(panel_right) - float(panel_left)
    if panel_width <= 0:
        return None
    panel_mid = float(panel_left) + panel_width / 2
    bubble_mid = (float(bubble_left) + float(bubble_right)) / 2
    margin = max(18.0, panel_width * 0.04)
    if bubble_mid <= panel_mid - margin or float(bubble_right) <= panel_mid + margin:
        return ("supplier", "python_central_geometry_left_bubble")
    if bubble_mid >= panel_mid + margin or float(bubble_left) >= panel_mid - margin:
        return ("user", "python_central_geometry_right_bubble")
    return None


CHAT_READER_UI_TEXT_MARKERS = (
    "1688 aibuy",
    "\u0434\u043e\u0440\u043e\u0433\u043e\u0439, \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0442\u043e\u0436\u0435 \u0431\u0443\u0434\u044c \u043d\u0430 \u0432\u044b\u0441\u043e\u0442\u0435",
    "\u043d\u0435\u0442 \u0431\u043e\u043b\u044c\u0448\u0435 \u043d\u043e\u0432\u043e\u0441\u0442\u0435\u0439",
    "\u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443",
    "\u5f00\u542f\u667a\u80fd\u627e\u54c1\u8be2\u76d8",
    "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba",
    "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
    "\u0412\u044b \u0435\u0449\u0451 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
    "唤起客户端",
    "聊天设置",
    "下载客户端",
    "开启智能找品",
    "全部询盘任务",
    "ai询盘",
    "我的订单",
    "商品",
    "archive",
    "product",
    "support",
    "settings",
    "download",
    "client",
    "отправить",
    "пожалуйста, введите сообщение",
    "пожалуйста введите сообщение",
    "вы еще не выбрали контакт",
    "загрузка чата",
    "переподключ",
)

# 1688 renders this exact RU notice as a chat-shaped system bubble for message
# types the web client cannot display.  Platform UI, never supplier speech;
# matched exact-only after casefold + whitespace collapse.
CHAT_READER_UI_PLACEHOLDER_EXACT_MARKERS = frozenset(
    {
        "тип сообщения, который временно не поддерживается",
    }
)

CHAT_READER_EMPTY_STATE_CONTAINER_MARKERS = (
    "message-list-empty",
    "message_list_empty",
    "message-list-empty-content",
    "message_list_empty_content",
)

CHAT_READER_HISTORY_LOAD_MORE_MARKERS = (
    "scroll down",
    "click here",
    "click to load",
    "load more",
    "show more messages",
    "view more messages",
    "\u043f\u0440\u043e\u043a\u0440\u0443\u0442\u0438\u0442\u0435 \u0432\u043d\u0438\u0437",
    "\u043d\u0430\u0436\u043c\u0438\u0442\u0435 \u0437\u0434\u0435\u0441\u044c",
    "\u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u0431\u043e\u043b\u044c\u0448\u0435",
    "\u67e5\u770b\u66f4\u591a",
    "\u52a0\u8f7d\u66f4\u591a",
)

CHAT_READER_FEEDBACK_RATING_PHRASE_MARKERS = (
    "\u671f\u5f85\u60a8\u7684\u771f\u5b9e\u53cd\u9988",
    "\u771f\u5b9e\u53cd\u9988",
    "feedback",
    "rating",
    "very satisfied",
    "very dissatisfied",
)

CHAT_READER_FEEDBACK_RATING_EXACT_MARKERS = (
    "\u5f88\u4e0d\u6ee1",
    "\u4e0d\u6ee1",
    "\u4e00\u822c",
    "\u6ee1\u610f",
    "\u5f88\u6ee1\u610f",
    "satisfied",
    "dissatisfied",
    "very satisfied",
    "very dissatisfied",
)

CHAT_READER_SHOP_METADATA_MARKERS = (
    "\u5b9e\u529b\u5546\u5bb6",
    "\u65d7\u8230\u5e97",
    "\u4e13\u8425\u5e97",
    "\u5e97\u94fa",
    "\u5546\u94fa",
    "\u5de5\u5382",
    "\u5382\u5bb6",
    "\u6709\u9650\u516c\u53f8",
    "\u516c\u53f8",
    "\u5546\u884c",
)

CHAT_READER_READ_STATUS_MARKERS = {
    "\u5df2\u8bfb",
    "\u672a\u8bfb",
    "\u5df2\u53d1\u9001",
    "\u5df2\u9001\u8fbe",
    "read",
    "unread",
    "sent",
    "delivered",
    "seen",
    "\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043e",
    "\u043d\u0435 \u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043e",
    "\u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u043e",
    "\u0434\u043e\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u043e",
}

CHAT_READER_UNREAD_MARKERS = {
    "\u672a\u8bfb",
    "unread",
    "\u043d\u0435\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043d\u043e\u0435",
    "\u043d\u0435 \u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043e",
}

CHAT_READER_SYSTEM_FOOTER_MARKERS = {
    "\u667a\u80fd\u5ba2\u6237\u4e13\u5458",
    "\u667a\u80fd\u5ba2\u670d",
    "\u5ba2\u670d\u52a9\u624b",
}

CHAT_READER_PRODUCT_UI_EXACT_MARKERS = {
    "7\u5929\u65e0\u7406\u7531",
    "\u5148\u91c7\u540e\u4ed8",
}

CHAT_READER_SHORT_SUPPLIER_REPLIES = {
    "\u5728\u7684\u4eb2",
    "\u5728\u7684",
    "\u53ef\u4ee5",
    "\u597d\u7684",
    "\u6709\u7684",
    "\u4eb2",
    "在的亲",
    "在的",
    "可以",
    "好的",
    "有的",
    "亲",
}


CHAT_READER_PLATFORM_NOTICE_MARKERS = (
    "商家长时间没有回复",
    "平台已通知商家",
)


def _chat_reader_platform_notice_marker(text: str) -> bool:
    normalized = re.sub(r"\s+", "", _clean_text(text))
    if not normalized or len(normalized) > 60:
        return False
    return any(marker in normalized for marker in CHAT_READER_PLATFORM_NOTICE_MARKERS)


def _chat_reader_sender_name_label_marker(
    candidate: BrowserChatMessageCandidate,
    *,
    marker_lower: str,
) -> bool:
    """Detect a sender-nick label row even when the text has no shop suffix."""

    if not re.search(
        r"(?:^|[.\s_#>\-:])(?:nick|nickname|nick-name|sender[-_]name|user[-_]name)(?:$|[.\s_#>\-:()\[\]])",
        marker_lower,
    ):
        return False
    clean = _clean_text(_candidate_message_text(candidate))
    if not clean or len(clean) > 80:
        return False
    if re.search(r"[\u3002\uff01\uff1f!?，,；;]", clean):
        return False
    # Contact ids and timestamps keep their own, more precise reasons.
    if _chat_reader_contact_id_marker(clean) or _chat_reader_timestamp_marker(clean):
        return False
    return True


def _chat_reader_owner_template_with_conversational_text(
    candidate: BrowserChatMessageCandidate,
    *,
    marker_lower: str,
) -> bool:
    """Let a text-bearing conversational bubble survive a template owner kind.

    The IM renders plain supplier bubbles inside template containers (the
    智能客户专员 footer makes the row a rich template).  The owner kind stays
    authoritative for everything that is not a pure conversational Chinese
    message row in the central chat zone.
    """

    text = _candidate_message_text(candidate)
    if not text or not _contains_chinese(text) or _contains_cyrillic(text):
        return False
    if _coerce_candidate_zone(candidate.candidate_zone) != "central_chat":
        return False
    if candidate.frame_role != "conversation" or candidate.message_type != "message":
        return False
    normalized_text = re.sub(r"\s+", "", text)
    # Template containers also carry welcome/promo copy (shop ads, product
    # recommendations with prices).  Only a short plain conversational line
    # may pass, and commercial template vocabulary always fails closed.
    if len(normalized_text) > 60:
        return False
    if re.search(r"(?:热款|推荐|新款|代发|欢迎光临|低价|投诉|优惠券|旗舰店)", normalized_text):
        return False
    if re.search(r"(?:¥|\uffe5|\d+(?:\.\d+)?\s*元)", normalized_text):
        return False
    if _contains_any_lower(marker_lower, CHAT_READER_EMPTY_STATE_CONTAINER_MARKERS):
        return False
    if _contains_any_lower(
        marker_lower,
        ("im-template-msg", "dx-msg-wrap", "template-msg", "tpl-msg", "tpl-wrap"),
    ):
        # A plain text line inside an explicit template container stays
        # template content (coupons, welcome ads); only rows without the
        # template vocabulary may use this carve-out.
        return False
    if _contains_any_lower(marker_lower, ("odetail", "offerdetail", "price")):
        return False
    box = candidate.bounding_box or {}
    width = _box_float(box, "width")
    height = _box_float(box, "height")
    if (width is not None and width > 850) or (height is not None and height > 300):
        return False
    if _chat_reader_supplier_name_only_marker(text) or _chat_reader_sender_name_label_marker(
        candidate,
        marker_lower=marker_lower,
    ):
        return False
    if _chat_reader_message_metadata_marker(text, metadata_names=set()):
        return False
    if _chat_reader_platform_notice_marker(text) or _chat_reader_system_footer_marker(text):
        return False
    if (
        _chat_reader_feedback_rating_marker(text)
        or _chat_reader_history_load_more_marker(text)
        or _chat_reader_unread_marker(text)
    ):
        return False
    if _chat_reader_product_ui_text_marker(text) or _chat_reader_isolated_ui_value(candidate, marker_lower):
        return False
    if _chat_reader_ui_text_marker(text.lower()):
        return False
    if _looks_like_multi_ui_label_text(text):
        return False
    return True


def _chat_reader_text_node_supplier_bubble_rescue(
    candidate: BrowserChatMessageCandidate,
    *,
    marker_lower: str,
    text: str,
) -> bool:
    """Last-resort acceptance for a text node that mirrors a supplier bubble.

    The text-node fallback scan only runs when the structural scan found no
    supplier message in the frame, so a rescued node must prove every property
    the structural bubble would have proven, and it must never be a browser
    translation node.
    """

    if candidate.frame_role != "conversation":
        return False
    if _coerce_candidate_zone(candidate.candidate_zone) != "central_chat":
        return False
    if _candidate_is_visibly_inside_left_sidebar(candidate) or _candidate_overlaps_composer(candidate):
        return False
    if candidate.message_type != "message":
        return False
    if candidate.sender_guess == "user":
        return False
    if candidate.owner_kind not in {"conversational_message", "rich_template"}:
        return False
    if not text or not _contains_chinese(text) or _contains_cyrillic(text):
        return False
    if _raw_looks_like_browser_translation_node(
        {
            "selector": candidate.selector,
            "css_path": candidate.css_path,
            "className": candidate.class_name,
            "owner_class": candidate.owner_class,
            "ancestor_class_names": candidate.ancestor_class_names,
        }
    ):
        return False
    if not (
        _has_message_dom_bubble_marker(marker_lower)
        or _has_strong_chat_marker(marker_lower)
        or "ww_box" in marker_lower
    ):
        return False
    if _chat_reader_supplier_name_only_marker(text) or _chat_reader_sender_name_label_marker(
        candidate,
        marker_lower=marker_lower,
    ):
        return False
    if _chat_reader_message_metadata_marker(text, metadata_names=set()):
        return False
    if _chat_reader_platform_notice_marker(text) or _chat_reader_system_footer_marker(text):
        return False
    if (
        _chat_reader_feedback_rating_marker(text)
        or _chat_reader_history_load_more_marker(text)
        or _chat_reader_unread_marker(text)
    ):
        return False
    if _chat_reader_product_ui_text_marker(text) or _chat_reader_isolated_ui_value(candidate, marker_lower):
        return False
    if _chat_reader_ui_text_marker(text.lower()):
        return False
    return True


def _chat_reader_candidate_rejection_reason(candidate: BrowserChatMessageCandidate) -> str | None:
    text = _candidate_message_text(candidate)
    if not text:
        return "empty_text"
    marker = _chat_reader_candidate_marker(candidate)
    marker_lower = marker.lower()
    text_lower = text.lower()
    zone = _coerce_candidate_zone(candidate.candidate_zone)
    source = canonical_chat_candidate_source(candidate.candidate_source)
    if source == "text_node":
        if not _chat_reader_text_node_supplier_bubble_rescue(
            candidate,
            marker_lower=marker_lower,
            text=text,
        ):
            return "non_authoritative_text_node"
    if source not in STRUCTURAL_CHAT_CANDIDATE_SOURCES and source != "text_node":
        return "non_authoritative_candidate_source"

    if candidate.frame_role == "commerce_assistant":
        return "non_conversation_frame"
    if candidate.owner_kind in {
        "rich_template",
        "commerce_card",
        "product_card",
        "assistant_ui",
        "recommendation_card",
        "quick_action",
        "system_message",
    }:
        if not _chat_reader_owner_template_with_conversational_text(candidate, marker_lower=marker_lower):
            return f"owner_{candidate.owner_kind}"

    if _chat_reader_own_message_marker(candidate, marker_lower):
        return "own_message"
    if _chat_reader_system_footer_marker(text):
        return "system_footer"
    if _chat_reader_platform_notice_marker(text):
        return "system_message"
    if zone == "right_ai_panel" or _contains_any_lower(
        marker_lower,
        ("right-column", "rightoperate", "right-operate", "ai-panel", "aibuy", "smart-finding"),
    ):
        return "right_ai"
    if zone == "left_contact_list" and _candidate_is_visibly_inside_left_sidebar(candidate):
        return "left_sidebar"
    if zone == "header":
        return "message_metadata"
    if _chat_reader_product_recommendation_marker(marker_lower) or candidate.message_type == "product_card":
        return "product_recommendation_card"
    if _chat_reader_product_panel_marker(marker_lower):
        return "product_panel"
    if _contains_any_lower(marker_lower, ("maxlength-current", "maxlength-total")):
        return "message_metadata"
    if candidate.is_displayed is False:
        return "not_displayed"
    if candidate.message_type == "system":
        return "system_message"
    if _contains_any_lower(marker_lower, CHAT_READER_EMPTY_STATE_CONTAINER_MARKERS):
        if not (text and _contains_chinese(text) and _has_message_dom_bubble_marker(marker_lower)):
            return "empty_state_container"
    if _chat_reader_feedback_rating_marker(text):
        return "feedback_rating_marker"
    if _chat_reader_history_load_more_marker(text):
        return "history_load_more_marker"
    if _chat_reader_unread_marker(text):
        return "unread_marker"
    if _chat_reader_supplier_name_only_marker(text) or _chat_reader_sender_name_label_marker(
        candidate,
        marker_lower=marker_lower,
    ):
        return "supplier_name_only"
    if _chat_reader_message_metadata_marker(text, metadata_names=set()):
        return "message_metadata"
    if _chat_reader_product_ui_text_marker(text) or _chat_reader_isolated_ui_value(candidate, marker_lower):
        return "ui_text_marker"
    ui_marker = _chat_reader_ui_text_marker(text_lower)
    if ui_marker:
        return "ui_text_marker"
    if _chat_reader_ui_placeholder_marker(text):
        return "ui_text_marker"
    if text_lower.startswith("1688 aibuy"):
        return "ui_text_marker"
    if _looks_like_multi_ui_label_text(text):
        return "multi_ui_label_text"

    if zone == "input_composer":
        return zone
    if _looks_like_composer_counter(text):
        return "input_composer_counter"

    if _contains_any_lower(marker_lower, ("ww_user_panel", "ww_user ", "contact-list", "conversation-list", "session-list", "recent-list")):
        if (
            "message-list" not in marker_lower
            and "ww_message" not in marker_lower
            and _candidate_is_visibly_inside_left_sidebar(candidate)
        ):
            return "left_sidebar"
    if _candidate_overlaps_composer(candidate):
        return "input_composer"
    if "next-shell" in marker_lower and not _has_strong_chat_marker(marker_lower):
        return "page_shell"

    box = candidate.bounding_box or {}
    x = _box_float(box, "x", "left")
    width = _box_float(box, "width")
    height = _box_float(box, "height")
    if x is not None and x < 220 and not _has_strong_chat_marker(marker_lower):
        return "outside_conversation_left"
    if width is not None and width > 850 and not _has_strong_bubble_marker(marker_lower):
        return "huge_container"
    if height is not None and height > 300 and not _has_strong_bubble_marker(marker_lower):
        return "huge_container"

    if candidate.owner_kind == "unknown":
        return "owner_unknown"

    normalized_short = _normalized_short_reply(text)
    if candidate.candidate_source == "text_node":
        if zone != "central_chat":
            return f"text_node_{zone}"
        if (
            normalized_short not in CHAT_READER_SHORT_SUPPLIER_REPLIES
            and not _looks_like_short_business_reply(text)
            and not _has_strong_chat_marker(marker_lower)
            and not _has_strong_bubble_marker(marker_lower)
        ):
            return "text_node_without_message_marker"

    if normalized_short in CHAT_READER_SHORT_SUPPLIER_REPLIES:
        return None
    if zone == "central_chat" and _looks_like_short_business_reply(text):
        return None

    if not _looks_like_real_chat_candidate(candidate, marker_lower):
        return "not_conversation_bubble"
    return None


def _chat_reader_ui_text_marker(text_lower: str) -> str | None:
    normalized = re.sub(r"\s+", " ", text_lower)
    return next((marker for marker in CHAT_READER_UI_TEXT_MARKERS if marker in normalized), None)


def _chat_reader_ui_placeholder_marker(text: str) -> str | None:
    normalized = re.sub(r"\s+", " ", _clean_text(text)).casefold().strip()
    if normalized in CHAT_READER_UI_PLACEHOLDER_EXACT_MARKERS:
        return normalized
    return None


def _chat_reader_own_message_marker(candidate: BrowserChatMessageCandidate, marker_lower: str) -> bool:
    if candidate.candidate_zone != "central_chat":
        return False
    return bool(
        re.search(
            r"(?:message-item|content-row|content|item|message-body|message-text|nick|nickname|sender-name|user-name)"
            r"(?:[.\s_-]+)self\b"
            r"|\bself(?:[.\s_-]+)"
            r"(?:message-item|content-row|content|item|message-body|message-text|nick|nickname|sender-name|user-name)"
            r"\b",
            marker_lower,
        )
    )


def _chat_reader_unread_marker(text: str) -> bool:
    return _clean_text(text).casefold() in CHAT_READER_UNREAD_MARKERS


def _chat_reader_system_footer_marker(text: str) -> bool:
    return _clean_text(text).casefold() in CHAT_READER_SYSTEM_FOOTER_MARKERS


def _chat_reader_supplier_name_only_marker(text: str) -> bool:
    clean = _clean_text(text)
    if not clean or len(clean) > 80 or re.search(r"[\u3002\uff01\uff1f!?]", clean):
        return False
    if re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9_.@\-]{2,50}[:\uff1a][\u4e00-\u9fffA-Za-z0-9_.@\-]{1,30}", clean):
        return True
    return _chat_reader_shop_name_marker(clean)


def _chat_reader_product_recommendation_marker(marker_lower: str) -> bool:
    return _contains_any_lower(
        marker_lower,
        (
            "product-recommendation",
            "product-card",
            "recommendation-card",
            "recommend-card",
            "recommend_product",
            "offer-card",
            "goods-card",
            "sku-card",
            "item-card",
        ),
    )


def _chat_reader_product_panel_marker(marker_lower: str) -> bool:
    return _contains_any_lower(
        marker_lower,
        (
            "product-panel",
            "product-title",
            "goods-title",
            "offer-title",
            "sku-title",
            "product-list",
            "goods-list",
        ),
    )


def _chat_reader_product_ui_text_marker(text: str) -> bool:
    clean = re.sub(r"\s+", "", _clean_text(text).casefold())
    if clean in CHAT_READER_PRODUCT_UI_EXACT_MARKERS:
        return True
    return bool(re.fullmatch(r"\d{1,2}[./-]\d{1,2}\u4e0a\u65b0", clean))


def _chat_reader_isolated_ui_value(candidate: BrowserChatMessageCandidate, marker_lower: str) -> bool:
    text = _clean_text(candidate.text)
    if candidate.candidate_source == "central_row" and _contains_any_lower(
        marker_lower,
        ("editbox", "fasttextview", "message-content", "msg-content", "message-text", "msg-text", "text-content"),
    ):
        return False
    return bool(
        re.fullmatch(r"\d+(?:[.,]\d+)?", text)
        or re.fullmatch(
            r"(?:[\u00a5\uffe5$]\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*(?:\u5143|rmb|cny))",
            text,
            flags=re.IGNORECASE,
        )
    )


def _chat_reader_feedback_rating_marker(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", _clean_text(text).casefold()).strip()
    if not normalized:
        return False
    compact = re.sub(r"\s+", "", normalized)
    if any(marker in normalized or marker in compact for marker in CHAT_READER_FEEDBACK_RATING_PHRASE_MARKERS):
        return True
    stripped = normalized.strip(" .,!?:;\u3002\uff0c\uff01\uff1f\uff1a\uff1b")
    compact_stripped = re.sub(r"\s+", "", stripped)
    if stripped in CHAT_READER_FEEDBACK_RATING_EXACT_MARKERS or compact_stripped in CHAT_READER_FEEDBACK_RATING_EXACT_MARKERS:
        return True
    marker_hits = sum(
        1
        for marker in CHAT_READER_FEEDBACK_RATING_EXACT_MARKERS
        if marker in normalized or marker in compact
    )
    return marker_hits >= 2


def _chat_reader_history_load_more_marker(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", _clean_text(text).casefold())
    if not normalized:
        return False
    if any(marker in normalized for marker in CHAT_READER_HISTORY_LOAD_MORE_MARKERS):
        return True
    if "load" in normalized and "more" in normalized:
        return True
    if "click" in normalized and "load" in normalized:
        return True
    if "\u0431\u043e\u043b\u044c\u0448\u0435" in normalized and (
        "\u043f\u0440\u043e\u043a\u0440\u0443\u0442" in normalized
        or "\u043d\u0430\u0436\u043c\u0438\u0442" in normalized
        or "\u0437\u0430\u0433\u0440\u0443\u0437" in normalized
    ):
        return True
    if "\u66f4\u591a" in normalized and any(
        marker in normalized for marker in ("\u67e5\u770b", "\u52a0\u8f7d", "\u5386\u53f2", "\u6d88\u606f")
    ):
        return True
    return False


def _clean_chat_candidate_text(text: str) -> str:
    lines = [_clean_text(line) for line in re.split(r"[\r\n]+", text or "")]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def _chat_candidate_text_lines(text: str) -> list[str]:
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [_clean_text(line) for line in raw.split("\n")]
    return [line for line in lines if line]


def _line_candidate_dom_order(candidate: BrowserChatMessageCandidate, line_index: int) -> int:
    try:
        base_order = int(candidate.dom_order or 0)
    except (TypeError, ValueError):
        base_order = 0
    return base_order * 100 + line_index


def _strip_browser_translation_duplicate_tail(text: str) -> tuple[str, str | None]:
    clean = _clean_text(text)
    if not clean or not _contains_chinese(clean) or not _contains_cyrillic(clean):
        return clean, None

    first_cyrillic_index = _first_cyrillic_index(clean)
    if first_cyrillic_index is not None and first_cyrillic_index > 0:
        original = clean[:first_cyrillic_index].strip(" \t-:：|｜")
        duplicate = clean[first_cyrillic_index:].strip(" \t-:：|｜")
        if original and duplicate and _contains_chinese(original):
            return original, duplicate

    first_chinese_index = _first_chinese_index(clean)
    if first_chinese_index is not None and first_chinese_index > 0:
        duplicate = clean[:first_chinese_index].strip(" \t-:：|｜")
        original = clean[first_chinese_index:].strip(" \t-:：|｜")
        if original and duplicate and _contains_chinese(original) and _contains_cyrillic(duplicate):
            return original, duplicate

    return clean, None


def _strip_system_footer_tail(text: str) -> tuple[str, str | None]:
    clean = _clean_text(text)
    folded = clean.casefold()
    for footer in sorted(CHAT_READER_SYSTEM_FOOTER_MARKERS, key=len, reverse=True):
        if folded == footer:
            return clean, None
        if not folded.endswith(footer):
            continue
        prefix = clean[: len(clean) - len(footer)].rstrip(" \t-:：|｜")
        if prefix:
            return prefix, clean[len(prefix):].strip(" \t-:：|｜")
    return clean, None


def _chat_reader_metadata_names_from_lines(lines: list[str]) -> set[str]:
    metadata_names: set[str] = set()
    for line in lines:
        clean = _clean_text(line)
        if not clean or not _chat_reader_timestamp_marker(clean):
            continue
        without_timestamp = _chat_reader_timestamp_pattern().sub(" ", clean)
        without_timestamp = _clean_text(without_timestamp).strip(" \t-:：|｜")
        if without_timestamp and len(without_timestamp) <= 80:
            metadata_names.add(_normalize_message_for_match(without_timestamp))
    return metadata_names


def _chat_reader_message_metadata_marker(text: str, *, metadata_names: set[str]) -> bool:
    normalized = _clean_text(text)
    if not normalized:
        return True
    normalized_match = _normalize_message_for_match(normalized)
    if normalized_match and normalized_match in metadata_names:
        return True
    if re.fullmatch(r"\d{1,3}", normalized):
        return True
    if _looks_like_composer_counter(normalized):
        return True
    if _chat_reader_timestamp_marker(normalized):
        return True
    if normalized.casefold() in CHAT_READER_READ_STATUS_MARKERS:
        return True
    if _chat_reader_contact_id_marker(normalized):
        return True
    return _chat_reader_shop_name_marker(normalized)


def _chat_reader_timestamp_marker(text: str) -> bool:
    clean = _clean_text(text)
    return bool(_chat_reader_timestamp_pattern().search(clean)) or bool(
        re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", clean)
    )


def _chat_reader_timestamp_pattern() -> re.Pattern[str]:
    return re.compile(
        r"(?:\b(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\b)"
        r"|(?:(?:19|20)\d{2}\u5e74\d{1,2}\u6708\d{1,2}\u65e5\s*\d{1,2}:\d{2}(?::\d{2})?)"
    )


def _chat_reader_contact_id_marker(text: str) -> bool:
    lowered = text.casefold()
    if re.fullmatch(r"\d{6,30}", lowered):
        return True
    if re.fullmatch(r"(?:id|loginid|login id|member id|contact id|wwid|旺旺|会员名|联系人)[:：]?\s*[\w@.\-]{2,80}", lowered):
        return True
    if not _contains_chinese(text) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.@\-]{5,60}", text):
        return bool(re.search(r"\d|@|_", text))
    return False


def _chat_reader_shop_name_marker(text: str) -> bool:
    clean = _clean_text(text)
    if not clean or len(clean) > 80:
        return False
    return any(marker in clean for marker in CHAT_READER_SHOP_METADATA_MARKERS)


def _contains_cyrillic(text: str) -> bool:
    return any("\u0400" <= char <= "\u04ff" for char in text)


def _first_cyrillic_index(text: str) -> int | None:
    for index, char in enumerate(text):
        if "\u0400" <= char <= "\u04ff":
            return index
    return None


def _first_chinese_index(text: str) -> int | None:
    for index, char in enumerate(text):
        if "\u4e00" <= char <= "\u9fff":
            return index
    return None


def _looks_like_multi_ui_label_text(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text.strip())
    marker_hits = sum(1 for marker in CHAT_READER_UI_TEXT_MARKERS if marker in normalized.lower())
    if marker_hits >= 2:
        return True
    if len(normalized) > 80 and any(label in normalized for label in (" 0 / 500", " Enter ", "Отправить", "客户端", "设置", "下载")):
        return True
    return False


def _looks_like_real_chat_candidate(candidate: BrowserChatMessageCandidate, marker_lower: str) -> bool:
    text = _candidate_message_text(candidate)
    zone = _coerce_candidate_zone(candidate.candidate_zone)
    if _normalized_short_reply(text) in CHAT_READER_SHORT_SUPPLIER_REPLIES and not _chat_reader_ui_text_marker(text.lower()):
        return True
    if zone == "central_chat" and _looks_like_short_business_reply(text):
        return True
    if _has_strong_bubble_marker(marker_lower):
        return True
    if _has_strong_chat_marker(marker_lower) and len(text) <= 300:
        return True
    if zone == "central_chat" and len(text) <= 160:
        return True
    return False


def _has_strong_chat_marker(marker_lower: str) -> bool:
    return _contains_any_lower(
        marker_lower,
        (
            "message-list",
            "ww_message",
            "im-message",
            "chat-message",
            "message-item",
            "msg-item",
            "dialog-item",
            "conversation-item",
            "rc-scrollbars-view",
        ),
    )


def _has_strong_bubble_marker(marker_lower: str) -> bool:
    return _contains_any_lower(
        marker_lower,
        (
            "bubble",
            "message-item",
            "msg-item",
            "im-message",
            "ww-message",
            "from-peer",
            "incoming",
            "receive",
            "received",
            "left",
        ),
    )


def _has_message_dom_bubble_marker(marker_lower: str) -> bool:
    return _contains_any_lower(
        marker_lower,
        (
            "message-item-line",
            "message-item",
            "im-message",
            "chat-message",
            "msg-item",
            "dialog-item",
        ),
    )


def _chat_reader_candidate_marker(candidate: BrowserChatMessageCandidate) -> str:
    return " ".join(
        [
            candidate.class_name or "",
            candidate.element_id or "",
            candidate.role or "",
            candidate.selector or "",
            candidate.css_path or "",
            " ".join(candidate.ancestor_class_names or []),
            candidate.raw_html[:800],
        ]
    )


def _normalized_short_reply(text: str) -> str:
    return re.sub(r"[\s，。,.!！?？:：;；\"'`]+", "", _clean_text(text).lower())


def _looks_like_composer_counter(text: str) -> bool:
    return bool(re.fullmatch(r"(?:\d{1,4}\s*)?/\s*\d{1,4}", _clean_text(text)))


def _looks_like_short_business_reply(text: str) -> bool:
    clean = _clean_text(text)
    if not clean or len(clean) > 120:
        return False
    if re.fullmatch(r"[\d\s,，、./-]+", clean) and any(char.isdigit() for char in clean):
        return True
    if re.search(r"\d", clean) and _contains_any_lower(clean.lower(), ("\u88c5", "\u516c\u65a4", "\u5343\u514b", "\u6bcf\u7bb1", "\u7bb1", "kg", "kgs", "pcs", "pieces")):
        return True
    return _normalized_short_reply(clean) in CHAT_READER_SHORT_SUPPLIER_REPLIES


def _contains_any_lower(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def _candidate_is_visibly_inside_left_sidebar(candidate: BrowserChatMessageCandidate) -> bool:
    if candidate.is_displayed is False or candidate.inside_central_panel is True:
        return False
    box = candidate.bounding_box or {}
    left = _box_float(box, "left", "x")
    right = _box_float(box, "right")
    width = _box_float(box, "width")
    if right is None and left is not None and width is not None:
        right = left + width
    if left is None or right is None or right <= left:
        return False

    panel = candidate.central_panel_rect or {}
    panel_left = _box_float(panel, "left", "x")
    if panel_left is not None and panel_left > 0:
        return right <= panel_left
    return left < 300 and right <= 320


def _box_float(box: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key not in box:
            continue
        try:
            return float(box.get(key) or 0)
        except (TypeError, ValueError):
            continue
    return None


def _dedupe_chat_message_candidates(
    candidates: list[BrowserChatMessageCandidate],
) -> list[BrowserChatMessageCandidate]:
    result: list[BrowserChatMessageCandidate] = []
    result_index_by_key: dict[tuple[str, str, str, int, int], int] = {}
    for candidate in candidates:
        box = candidate.bounding_box or {}
        key = (
            _normalize_message_for_match(candidate.text),
            candidate.sender_guess,
            candidate.message_type,
            int(float(box.get("x") or 0) // 8),
            int(float(box.get("y") or 0) // 8),
        )
        existing_index = result_index_by_key.get(key)
        if existing_index is not None:
            existing = result[existing_index]
            existing_is_structural = (
                canonical_chat_candidate_source(existing.candidate_source) in STRUCTURAL_CHAT_CANDIDATE_SOURCES
            )
            candidate_is_structural = (
                canonical_chat_candidate_source(candidate.candidate_source) in STRUCTURAL_CHAT_CANDIDATE_SOURCES
            )
            if candidate_is_structural and not existing_is_structural:
                result[existing_index] = candidate
            continue
        result_index_by_key[key] = len(result)
        result.append(candidate)
    return result


def _correct_own_message_guesses(
    candidates: list[BrowserChatMessageCandidate],
    *,
    last_sent_message_zh: str | None,
) -> list[BrowserChatMessageCandidate]:
    if not last_sent_message_zh:
        return candidates

    corrected: list[BrowserChatMessageCandidate] = []
    for candidate in candidates:
        if _messages_match(candidate.text, last_sent_message_zh) or _message_present_in_text(candidate.text, last_sent_message_zh):
            corrected.append(replace(candidate, sender_guess="user", sender_reason="text_match:last_sent_message", message_type="message"))
        else:
            corrected.append(candidate)
    return corrected


def _latest_supplier_messages_after_own(
    messages: list[BrowserChatMessageCandidate],
    *,
    last_sent_message_zh: str | None,
    max_messages: int = 5,
) -> list[BrowserChatMessageCandidate]:
    supplier_messages = [
        message
        for message in messages
        if message.sender_guess == "supplier"
        and canonical_chat_candidate_source(message.candidate_source) in STRUCTURAL_CHAT_CANDIDATE_SOURCES
        and message.message_type == "message"
        and _coerce_candidate_zone(message.candidate_zone) in {"central_chat", "unknown"}
        and _candidate_message_text(message)
        and (
            _chat_reader_candidate_rejection_reason(message) is None
            or "browser_translation_fallback" in (message.sender_reason or "")
        )
    ]
    if not supplier_messages:
        return []

    last_own_sort_key: tuple[float, int] | None = None
    if last_sent_message_zh:
        for message in messages:
            text = _candidate_message_text(message)
            if (
                message.sender_guess == "user"
                and message.message_type == "message"
                and (_messages_match(text, last_sent_message_zh) or _message_present_in_text(text, last_sent_message_zh))
            ):
                last_own_sort_key = _supplier_candidate_sort_key(message)
        if last_own_sort_key is None:
            return []
    if last_own_sort_key is not None:
        supplier_messages = [
            message
            for message in supplier_messages
            if _supplier_candidate_sort_key(message) > last_own_sort_key
        ]

    return sorted(supplier_messages, key=_supplier_candidate_sort_key)[-max_messages:]


def _candidate_message_text(message: BrowserChatMessageCandidate) -> str:
    return _clean_text(message.text or "")


def _supplier_candidate_sort_key(message: BrowserChatMessageCandidate) -> tuple[float, int]:
    box = message.bounding_box or {}
    y_value = box.get("y", box.get("top", 0))
    try:
        y = float(y_value or 0)
    except (TypeError, ValueError):
        y = 0.0
    return (y, int(message.dom_order or 0))


def _chat_message_counts(messages: list[BrowserChatMessageCandidate]) -> dict[str, int]:
    return {
        "user": sum(1 for message in messages if message.sender_guess == "user"),
        "supplier": sum(1 for message in messages if message.sender_guess == "supplier"),
        "system": sum(1 for message in messages if message.sender_guess == "system" or message.message_type == "system"),
        "product_card": sum(1 for message in messages if message.message_type == "product_card"),
    }


async def _save_chat_reader_diagnostics(
    *,
    pages: list[Page],
    messages: list[BrowserChatMessageCandidate],
    failure_reason: str | None,
) -> dict[str, int]:
    counts = {"text_nodes": 0, "message_dom_candidates": 0, "frames": 0}
    try:
        CHAT_READER_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return counts

    try:
        (CHAT_READER_DIAGNOSTICS_DIR / "messages.json").write_text(
            json.dumps([_chat_message_candidate_payload(message) for message in messages], ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.debug("1688_chat_reader_messages_diagnostics_failed error=%s", _error_kind(exc))

    try:
        (CHAT_READER_DIAGNOSTICS_DIR / "failure_reason.txt").write_text(
            failure_reason or "none",
            encoding="utf-8",
        )
    except Exception:
        pass

    frames_payload: list[dict[str, Any]] = []
    dom_candidates_payload: list[dict[str, Any]] = []
    text_nodes_payload: list[dict[str, Any]] = []
    frame_html_payload: list[dict[str, Any]] = []

    for page_index, page in enumerate(pages):
        page_url = _safe_context_url(page)
        for frame_index, context in enumerate(_page_and_child_frames(page)):
            frame_url = _safe_context_url(context) or page_url
            frame_payload = {
                "page_index": page_index,
                "frame_index": frame_index,
                "page_url": page_url,
                "frame_url": frame_url,
                "name": _safe_context_name(context),
                "is_page_context": context is page,
            }
            frames_payload.append(frame_payload)

            try:
                raw_candidates = await context.evaluate(CHAT_READER_MESSAGE_SCAN_JS)
                if isinstance(raw_candidates, list):
                    for raw in raw_candidates:
                        if not isinstance(raw, dict):
                            continue
                        payload = dict(raw)
                        payload["page_index"] = page_index
                        payload["frame_index"] = frame_index
                        payload["page_url"] = page_url
                        payload["frame_url"] = frame_url
                        diagnostic_candidate = _chat_message_candidate_from_raw(
                            raw,
                            frame_url=frame_url,
                            page_url=page_url,
                            dom_order_base=0,
                        )
                        reject_reason = (
                            _chat_reader_candidate_rejection_reason(diagnostic_candidate)
                            if diagnostic_candidate is not None
                            else "empty_or_invalid_candidate"
                        )
                        box = payload.get("bounding_box") if isinstance(payload.get("bounding_box"), dict) else {}
                        payload["x"] = box.get("x", box.get("left"))
                        payload["y"] = box.get("y", box.get("top"))
                        payload["width"] = box.get("width")
                        payload["height"] = box.get("height")
                        payload["candidate_zone"] = (
                            diagnostic_candidate.candidate_zone
                            if diagnostic_candidate is not None
                            else _infer_chat_candidate_zone_from_raw(raw)
                        )
                        payload["sender_guess"] = (
                            diagnostic_candidate.sender_guess if diagnostic_candidate is not None else payload.get("sender_guess", "unknown")
                        )
                        payload["accepted_by_reader"] = reject_reason is None
                        payload["reject_reason"] = reject_reason
                        dom_candidates_payload.append(payload)
            except Exception as exc:
                frame_payload["message_scan_error"] = _error_kind(exc)

            try:
                text_nodes = await context.evaluate(CHAT_READER_TEXT_NODE_SCAN_JS)
                if isinstance(text_nodes, list):
                    for raw in text_nodes:
                        if not isinstance(raw, dict):
                            continue
                        payload = dict(raw)
                        payload["page_index"] = page_index
                        payload["frame_index"] = frame_index
                        payload["page_url"] = page_url
                        payload["frame_url"] = frame_url
                        box = payload.get("bounding_box") if isinstance(payload.get("bounding_box"), dict) else {}
                        payload["x"] = box.get("x", box.get("left"))
                        payload["y"] = box.get("y", box.get("top"))
                        payload["width"] = box.get("width")
                        payload["height"] = box.get("height")
                        payload["candidate_zone"] = _infer_chat_candidate_zone_from_raw(raw)
                        text_nodes_payload.append(payload)
            except Exception as exc:
                frame_payload["text_node_scan_error"] = _error_kind(exc)

            html = await _safe_context_content(context)
            if html:
                frame_html_payload.append(
                    {
                        "page_index": page_index,
                        "frame_index": frame_index,
                        "page_url": page_url,
                        "frame_url": frame_url,
                        "html": html[:100_000],
                        "truncated": len(html) > 100_000,
                    }
                )

    counts["frames"] = len(frames_payload)
    counts["message_dom_candidates"] = len(dom_candidates_payload)
    counts["text_nodes"] = len(text_nodes_payload)

    _write_chat_reader_json("frames.json", frames_payload)
    _write_chat_reader_json("message_dom_candidates.json", dom_candidates_payload)
    _write_chat_reader_json("all_text_nodes.json", text_nodes_payload)
    _write_chat_reader_json("frame_html_snippets.json", frame_html_payload)

    html_page = _select_chat_reader_screenshot_page(pages)
    if html_page is not None:
        page_html = await _safe_context_content(html_page)
        if page_html:
            try:
                (CHAT_READER_DIAGNOSTICS_DIR / "page.html").write_text(
                    page_html[:300_000],
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.debug("1688_chat_reader_page_html_failed error=%s", _error_kind(exc))

    screenshot_page = _select_chat_reader_screenshot_page(pages)
    if screenshot_page is None:
        return counts
    try:
        await screenshot_page.screenshot(path=str(CHAT_READER_DIAGNOSTICS_DIR / "screenshot.png"), full_page=True)
    except Exception as exc:
        logger.debug("1688_chat_reader_screenshot_failed error=%s", _error_kind(exc))
    return counts


def _write_chat_reader_json(filename: str, payload: Any) -> None:
    try:
        (CHAT_READER_DIAGNOSTICS_DIR / filename).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.debug("1688_chat_reader_%s_failed error=%s", filename, _error_kind(exc))


def _write_negotiation_check_reader_diagnostics(
    *,
    task_id: int | None,
    supplier_chat_url: str | None,
    started_at: str,
    attempts: list[dict[str, Any]],
    final_status: str,
    pages: list[Page],
    messages: list[BrowserChatMessageCandidate],
    latest_supplier_messages: list[BrowserChatMessageCandidate],
    loading_or_reconnect_detected: bool,
) -> None:
    safe_task_id = str(task_id if task_id is not None else "unknown")
    safe_task_id = re.sub(r"[^0-9A-Za-z_-]+", "_", safe_task_id)[:80] or "unknown"
    frames_scanned = _diagnostic_frames_from_attempts(attempts)
    payload = {
        "task_id": task_id,
        "supplier_chat_url": _diagnostic_url(supplier_chat_url),
        "started_at": started_at,
        "total_attempts": len(attempts),
        "final_status": final_status,
        "pages_scanned": _diagnostic_pages_from_attempts(attempts, pages),
        "frames_scanned": frames_scanned,
        "candidate_texts_found": _unique([_truncate_diagnostic_text(message.text) for message in messages if _candidate_message_text(message)]),
        "raw_message_bubble_candidates": _diagnostic_candidate_records_from_attempts(attempts),
        "accepted_supplier_messages": [
            _chat_read_candidate_diagnostic_payload(message, reject_reason=None)
            for message in latest_supplier_messages
        ],
        "selected_supplier_reply_text": (
            _candidate_message_text(latest_supplier_messages[-1])
            if latest_supplier_messages
            else None
        ),
        "rejected_candidates": _diagnostic_rejected_candidates_from_attempts(attempts),
        "loading_or_reconnect_detected": loading_or_reconnect_detected,
        "attempts": attempts,
    }
    try:
        NEGOTIATION_CHECK_READER_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        (NEGOTIATION_CHECK_READER_DIAGNOSTICS_DIR / f"negotiation_check_reader_{safe_task_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.debug("negotiation_check_reader_diagnostics_failed task_id=%s error=%s", task_id, _error_kind(exc))


def _diagnostic_pages_from_attempts(attempts: list[dict[str, Any]], pages: list[Page]) -> list[str]:
    urls: list[str] = []
    for attempt in attempts:
        for frame in list(attempt.get("frames") or []):
            url = str(frame.get("page_url") or "")
            if url and url not in urls:
                urls.append(url)
    if not urls:
        for page in pages:
            url = _diagnostic_url(_safe_context_url(page))
            if url and url not in urls:
                urls.append(url)
    return urls


def _diagnostic_frames_from_attempts(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for attempt in attempts:
        for frame in list(attempt.get("frames") or []):
            page_url = str(frame.get("page_url") or "")
            frame_url = str(frame.get("frame_url") or "")
            key = (page_url, frame_url)
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "page_url": page_url or None,
                    "frame_url": frame_url or None,
                    "page_index": frame.get("page_index"),
                    "frame_index": frame.get("frame_index"),
                }
            )
    return result


def _diagnostic_rejected_candidates_from_attempts(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str | None, str | None]] = set()
    for attempt in attempts:
        for candidate in list(attempt.get("rejected_candidates") or []):
            key = (
                str(candidate.get("text") or ""),
                str(candidate.get("reject_reason") or ""),
                candidate.get("page_url"),
                candidate.get("frame_url"),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(candidate)
            if len(result) >= 250:
                return result
    return result


def _diagnostic_candidate_records_from_attempts(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[object, ...]] = set()
    for attempt in attempts:
        for candidate in list(attempt.get("raw_message_bubble_candidates") or []):
            key = (
                candidate.get("text"),
                candidate.get("selector"),
                candidate.get("candidate_source"),
                candidate.get("direction"),
                candidate.get("timestamp"),
                candidate.get("accepted"),
                candidate.get("rejection_reason"),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(candidate)
            if len(result) >= 250:
                return result
    return result


async def _safe_context_content(context: Any) -> str:
    try:
        content = getattr(context, "content", None)
        if callable(content):
            value = content()
            if inspect.isawaitable(value):
                value = await value
            return str(value or "")
    except Exception:
        return ""
    return ""


def _safe_context_name(context: Any) -> str | None:
    try:
        value = getattr(context, "name", None)
        if callable(value):
            value = value()
        text = _clean_text(str(value or ""))
        return text or None
    except Exception:
        return None


def _select_chat_reader_screenshot_page(pages: list[Page]) -> Page | None:
    for page in reversed(pages):
        if _looks_like_air_chat_url(_safe_context_url(page) or ""):
            return page
    for page in reversed(pages):
        if _looks_like_chat_url(_safe_context_url(page) or ""):
            return page
    return pages[-1] if pages else None


def _chat_message_candidate_payload(message: BrowserChatMessageCandidate) -> dict[str, Any]:
    return {
        "text": message.text,
        "sender_guess": message.sender_guess,
        "sender_reason": message.sender_reason,
        "timestamp": message.timestamp,
        "frame_url": message.frame_url,
        "page_url": message.page_url,
        "selector": message.selector,
        "css_path": message.css_path,
        "bounding_box": message.bounding_box,
        "element_rect": message.bounding_box,
        "central_panel_rect": message.central_panel_rect,
        "composer_rect": message.composer_rect,
        "row_rect": message.row_rect,
        "bubble_rect": message.bubble_rect,
        "raw_text": message.raw_text,
        "is_displayed": message.is_displayed,
        "inside_central_panel": message.inside_central_panel,
        "x": (message.bounding_box or {}).get("x", (message.bounding_box or {}).get("left")),
        "y": (message.bounding_box or {}).get("y", (message.bounding_box or {}).get("top")),
        "width": (message.bounding_box or {}).get("width"),
        "height": (message.bounding_box or {}).get("height"),
        "candidate_zone": message.candidate_zone,
        "tagName": message.tag_name,
        "className": message.class_name,
        "id": message.element_id,
        "role": message.role,
        "ancestor_class_names": message.ancestor_class_names or [],
        "raw_html": message.raw_html,
        "message_type": message.message_type,
        "dom_order": message.dom_order,
        "candidate_source": message.candidate_source,
        "frame_role": message.frame_role,
        "owner_kind": message.owner_kind,
        "owner_selector": message.owner_selector,
        "owner_class": message.owner_class,
        "owner_message_id": message.owner_message_id,
        "accepted_by_reader": True,
        "reject_reason": None,
    }


def _chat_read_candidate_diagnostic_payload(
    message: BrowserChatMessageCandidate,
    *,
    reject_reason: str | None,
    frame_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        box = _chat_read_observability_mapping(getattr(message, "bounding_box", None)) or {}
        row_box = _chat_read_observability_mapping(getattr(message, "row_rect", None))
        bubble_box = _chat_read_observability_mapping(getattr(message, "bubble_rect", None))
        text = _chat_read_observability_text(getattr(message, "text", None))
        raw_text = _chat_read_observability_text(
            getattr(message, "raw_text", None) or text,
            limit=500,
        )
        payload = {
            "text": text,
            "raw_inner_text_sample": raw_text,
            "cleaned_text_sample": _chat_read_observability_text(text, limit=500),
            "sender_guess": _chat_read_observability_text(getattr(message, "sender_guess", None)),
            "direction": _chat_read_observability_text(getattr(message, "sender_guess", None)),
            "sender_reason": _chat_read_observability_text(getattr(message, "sender_reason", None)),
            "timestamp": _chat_read_observability_value(getattr(message, "timestamp", None)),
            "page_url": _diagnostic_url(_chat_read_observability_text(getattr(message, "page_url", None), limit=1000)),
            "frame_url": _diagnostic_url(_chat_read_observability_text(getattr(message, "frame_url", None), limit=1000)),
            "selector": _chat_read_observability_text(getattr(message, "selector", None)) or None,
            "element_rect": box or None,
            "row_rect": row_box or box or None,
            "bubble_rect": bubble_box or box or None,
            "central_panel_rect": _chat_read_observability_mapping(getattr(message, "central_panel_rect", None)) or None,
            "composer_rect": _chat_read_observability_mapping(getattr(message, "composer_rect", None)) or None,
            "is_displayed": _chat_read_observability_value(getattr(message, "is_displayed", None)),
            "inside_central_panel": _chat_read_observability_value(getattr(message, "inside_central_panel", None)),
            "x": box.get("x", box.get("left")),
            "y": box.get("y", box.get("top")),
            "width": box.get("width"),
            "height": box.get("height"),
            "candidate_zone": _chat_read_observability_text(getattr(message, "candidate_zone", None)),
            "tagName": _chat_read_observability_text(getattr(message, "tag_name", None)),
            "className": _chat_read_observability_text(getattr(message, "class_name", None), limit=200) or None,
            "message_type": _chat_read_observability_text(getattr(message, "message_type", None)),
            "dom_order": _chat_read_observability_value(getattr(message, "dom_order", None)),
            "candidate_source": _chat_read_observability_text(getattr(message, "candidate_source", None)),
            "frame_role": _chat_read_observability_text(getattr(message, "frame_role", None)),
            "owner_kind": _chat_read_observability_text(getattr(message, "owner_kind", None)),
            "owner_selector": _chat_read_observability_text(getattr(message, "owner_selector", None)) or None,
            "owner_class": _chat_read_observability_text(getattr(message, "owner_class", None), limit=200) or None,
            "owner_message_id": _chat_read_observability_text(getattr(message, "owner_message_id", None), limit=200) or None,
            "accepted": reject_reason is None,
            "rejection_reason": _chat_read_observability_text(reject_reason),
            "reject_reason": _chat_read_observability_text(reject_reason),
        }
        payload.update(
            _chat_read_candidate_observability_fields(
                message,
                frame_identity=frame_identity,
            )
        )
        return payload
    except Exception:
        # Candidate provenance is diagnostic-only and must never interrupt a chat read.
        return {
            "text": None,
            "raw_inner_text_sample": None,
            "cleaned_text_sample": None,
            "candidate_source": None,
            "owner_kind": None,
            "sender_guess": None,
            "accepted": reject_reason is None,
            "rejection_reason": _chat_read_observability_text(reject_reason),
            "reject_reason": _chat_read_observability_text(reject_reason),
        }


def _chat_read_frame_identity(frame_payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        if not isinstance(frame_payload, dict):
            return None
        return _chat_read_observability_mapping(frame_payload.get("frame_identity"))
    except Exception:
        return None


def _chat_read_candidate_observability_fields(
    message: BrowserChatMessageCandidate,
    *,
    frame_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        text_for_hash = _chat_read_observability_text(
            getattr(message, "text", None),
            limit=_CHAT_READ_OBSERVABILITY_HASH_TEXT_LIMIT,
        )
        normalized_text = _normalize_message_for_match(text_for_hash or "")
        translation_provenance = _chat_read_candidate_translation_provenance(message)
        safe_frame_identity = _chat_read_observability_mapping(frame_identity)
        frame_path = None
        if isinstance(safe_frame_identity, dict) and isinstance(safe_frame_identity.get("frame_path"), list):
            frame_path = safe_frame_identity["frame_path"]
        fields = {
            "candidate_source": _chat_read_observability_text(getattr(message, "candidate_source", None)),
            "candidate_zone": _chat_read_observability_text(getattr(message, "candidate_zone", None)),
            "owner_kind": _chat_read_observability_text(getattr(message, "owner_kind", None)),
            "sender_guess": _chat_read_observability_text(getattr(message, "sender_guess", None)),
            "sender_reason": _chat_read_observability_text(getattr(message, "sender_reason", None)),
            "message_type": _chat_read_observability_text(getattr(message, "message_type", None)),
            "frame_role": _chat_read_observability_text(getattr(message, "frame_role", None)),
            "frame_identity": safe_frame_identity,
            "frame_path": frame_path,
            "owner_message_id": _chat_read_observability_text(
                getattr(message, "owner_message_id", None),
                limit=200,
            ),
            "logical_row_key": _chat_read_observability_text(getattr(message, "logical_row_key", None)),
            "element_rect": _chat_read_observability_mapping(getattr(message, "bounding_box", None)),
            "normalized_text_sha256": (
                hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
                if normalized_text
                else None
            ),
            "translation_provenance": translation_provenance,
            "has_translation_marker": translation_provenance is not None,
            "translation_provenance_text": _chat_read_observability_text(
                getattr(message, "translation_provenance", None),
                limit=300,
            ),
        }
        row_rect = _chat_read_observability_mapping(getattr(message, "row_rect", None))
        if row_rect is not None:
            fields["row_rect"] = row_rect
        return fields
    except Exception:
        return {
            "candidate_source": None,
            "candidate_zone": None,
            "owner_kind": None,
            "sender_guess": None,
            "sender_reason": None,
            "message_type": None,
            "frame_role": None,
            "frame_identity": None,
            "frame_path": None,
            "owner_message_id": None,
            "logical_row_key": None,
            "element_rect": None,
            "normalized_text_sha256": None,
            "translation_provenance": None,
            "has_translation_marker": False,
        }


def _chat_read_candidate_translation_provenance(message: BrowserChatMessageCandidate) -> str | None:
    try:
        sender_reason = _chat_read_observability_text(getattr(message, "sender_reason", None)) or ""
        sender_reasons = set(filter(None, sender_reason.split("|")))
        if "browser_translation_fallback" in sender_reasons:
            return "browser_translation_fallback"
        ancestor_class_names = _chat_read_observability_value(
            getattr(message, "ancestor_class_names", None)
        )
        if _raw_looks_like_browser_translation_node(
            {
                "selector": _chat_read_observability_text(getattr(message, "selector", None)),
                "css_path": _chat_read_observability_text(getattr(message, "css_path", None)),
                "className": _chat_read_observability_text(getattr(message, "class_name", None)),
                "owner_class": _chat_read_observability_text(getattr(message, "owner_class", None)),
                "ancestor_class_names": ancestor_class_names if isinstance(ancestor_class_names, list) else [],
            }
        ):
            return "browser_translation_marker"
    except Exception:
        pass
    return None


def _log_chat_read_candidate_provenance(
    event: str,
    message: BrowserChatMessageCandidate,
    *,
    frame_identity: dict[str, Any] | None,
    reject_reason: str | None,
    frame_payload: dict[str, Any] | None,
    observability_fields: dict[str, Any] | None = None,
) -> None:
    try:
        event_kind = "rejected" if event == "rejected_candidate_provenance" else "accepted"
        if not _chat_read_provenance_log_allowed(frame_payload, event_kind=event_kind):
            return
        fields = observability_fields or _chat_read_candidate_observability_fields(
            message,
            frame_identity=frame_identity,
        )
        _required_log(
            "[1688_CHAT_READ] %s candidate_source=%s candidate_zone=%s owner_kind=%s "
            "sender_guess=%s sender_reason=%s message_type=%s frame_role=%s frame_identity=%s "
            "owner_message_id=%s logical_row_key=%s rect=%s row_rect=%s normalized_text_sha256=%s "
            "translation_provenance=%s reject_reason=%s",
            _chat_read_observability_text(event, limit=80) or "unknown",
            fields["candidate_source"] or "unknown",
            fields["candidate_zone"] or "unknown",
            fields["owner_kind"] or "unknown",
            fields["sender_guess"] or "unknown",
            fields["sender_reason"] or "none",
            fields["message_type"] or "unknown",
            fields["frame_role"] or "unknown",
            _chat_read_observability_json_for_log(fields["frame_identity"] or {}),
            fields["owner_message_id"] or "none",
            fields["logical_row_key"] or "none",
            _chat_read_observability_json_for_log(fields["element_rect"] or {}),
            _chat_read_observability_json_for_log(fields.get("row_rect") or {}),
            fields["normalized_text_sha256"] or "none",
            fields["translation_provenance"] or "none",
            _chat_read_observability_text(reject_reason) or "none",
        )
    except Exception:
        try:
            _required_log("[1688_CHAT_READ] provenance_logging_failed event=%s", "unknown")
        except Exception:
            pass


def _chat_read_provenance_log_state(frame_payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(frame_payload, dict):
        return None
    try:
        state = frame_payload.get("_provenance_log_state")
        if not isinstance(state, dict):
            state = {
                "emitted_count": 0,
                "accepted_emitted_count": 0,
                "rejected_emitted_count": 0,
                "omitted_count": 0,
                "truncated": False,
            }
            frame_payload["_provenance_log_state"] = state
        return state
    except Exception:
        return None


def _chat_read_provenance_log_may_emit(
    frame_payload: dict[str, Any] | None,
    *,
    event_kind: str,
) -> bool:
    """Reserve a bounded part of provenance logging for accepted candidates."""
    state = _chat_read_provenance_log_state(frame_payload)
    if state is None:
        return True
    try:
        if int(state.get("emitted_count") or 0) >= CHAT_READER_PROVENANCE_LOG_CAP:
            return False
        if event_kind == "rejected":
            return int(state.get("rejected_emitted_count") or 0) < CHAT_READER_REJECTED_PROVENANCE_LOG_CAP
        return True
    except Exception:
        return True


def _chat_read_note_omitted_provenance(
    frame_payload: dict[str, Any] | None,
) -> None:
    state = _chat_read_provenance_log_state(frame_payload)
    if state is None:
        return
    try:
        state["omitted_count"] = int(state.get("omitted_count") or 0) + 1
        if not state.get("truncated"):
            state["truncated"] = True
            _required_log(
                "[1688_CHAT_READ] provenance_log_truncated=true cap=%s rejected_cap=%s omitted_count_at_least=1",
                CHAT_READER_PROVENANCE_LOG_CAP,
                CHAT_READER_REJECTED_PROVENANCE_LOG_CAP,
            )
    except Exception:
        pass


def _chat_read_provenance_log_allowed(
    frame_payload: dict[str, Any] | None,
    *,
    event_kind: str,
) -> bool:
    """Bound provenance-only logs without affecting candidate processing."""
    state = _chat_read_provenance_log_state(frame_payload)
    if state is None:
        return True
    if not _chat_read_provenance_log_may_emit(frame_payload, event_kind=event_kind):
        _chat_read_note_omitted_provenance(frame_payload)
        return False
    try:
        state["emitted_count"] = int(state.get("emitted_count") or 0) + 1
        counter = f"{event_kind}_emitted_count"
        state[counter] = int(state.get(counter) or 0) + 1
        return True
    except Exception:
        return True


def _chat_read_candidate_diagnostic_state(frame_payload: dict[str, Any]) -> dict[str, int]:
    try:
        state = frame_payload.get("_candidate_diagnostic_state")
        if isinstance(state, dict):
            return state
        diagnostics = frame_payload.setdefault("candidate_diagnostics", [])
        accepted_count = sum(
            1
            for payload in diagnostics
            if isinstance(payload, dict) and bool(payload.get("accepted"))
        )
        state = {
            "accepted_retained_count": accepted_count,
            "rejected_retained_count": max(0, len(diagnostics) - accepted_count),
        }
        frame_payload["_candidate_diagnostic_state"] = state
        return state
    except Exception:
        return {"accepted_retained_count": 0, "rejected_retained_count": 0}


def _chat_read_should_retain_candidate_diagnostic(
    frame_payload: dict[str, Any],
    *,
    event_kind: str,
) -> bool:
    try:
        diagnostics = frame_payload.setdefault("candidate_diagnostics", [])
        if len(diagnostics) >= CHAT_READER_CANDIDATE_DIAGNOSTIC_CAP:
            return False
        if event_kind != "rejected":
            return True
        state = _chat_read_candidate_diagnostic_state(frame_payload)
        return int(state.get("rejected_retained_count") or 0) < CHAT_READER_REJECTED_CANDIDATE_DIAGNOSTIC_CAP
    except Exception:
        return False


def _chat_read_append_candidate_diagnostic(
    frame_payload: dict[str, Any],
    payload: dict[str, Any],
    *,
    event_kind: str,
) -> None:
    try:
        diagnostics = frame_payload.setdefault("candidate_diagnostics", [])
        if len(diagnostics) >= CHAT_READER_CANDIDATE_DIAGNOSTIC_CAP:
            return
        state = _chat_read_candidate_diagnostic_state(frame_payload)
        diagnostics.append(payload)
        counter = f"{event_kind}_retained_count"
        state[counter] = int(state.get(counter) or 0) + 1
    except Exception:
        pass


def _chat_read_observability_json_for_log(value: Any) -> str:
    try:
        return json.dumps(
            _chat_read_observability_value(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except Exception:
        return "{}"


def _chat_read_observability_mapping(value: Any) -> dict[str, Any] | None:
    projected = _chat_read_observability_value(value)
    return projected if isinstance(projected, dict) else None


def _chat_read_observability_text(value: Any, *, limit: int = _CHAT_READ_OBSERVABILITY_MAX_STRING_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        safe_limit = max(0, min(int(limit), _CHAT_READ_OBSERVABILITY_HASH_TEXT_LIMIT))
        pre_normalization_limit = min(
            safe_limit + _CHAT_READ_OBSERVABILITY_PRE_NORMALIZATION_SLACK,
            _CHAT_READ_OBSERVABILITY_MAX_PRE_NORMALIZATION_LENGTH,
        )
        # Slice before whitespace normalization.  Diagnostic data can originate
        # from malformed DOM metadata, while reader candidate text remains intact.
        bounded_value = value[:pre_normalization_limit]
        return _truncate_diagnostic_text(bounded_value, limit=safe_limit) or None
    except Exception:
        return None


def _chat_read_observability_key_is_blocked(key: str) -> bool:
    try:
        bounded_key = key[:_CHAT_READ_OBSERVABILITY_MAX_KEY_LENGTH]
        canonical_key = re.sub(r"[^a-z0-9]+", "", bounded_key.casefold())
        return canonical_key in _CHAT_READ_OBSERVABILITY_BLOCKED_KEY_NAMES
    except Exception:
        return True


def _chat_read_observability_value(
    value: Any,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> Any:
    """Return a bounded JSON-safe diagnostic projection without touching the candidate."""
    try:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, str):
            return _chat_read_observability_text(value)
        if depth >= _CHAT_READ_OBSERVABILITY_MAX_DEPTH:
            return None
        if not isinstance(value, (dict, list, tuple)):
            return _CHAT_READ_OBSERVABILITY_OMIT
        seen = seen if seen is not None else set()
        value_id = id(value)
        if value_id in seen:
            return None
        seen.add(value_id)
        try:
            if isinstance(value, dict):
                projected: dict[str, Any] = {}
                for item_index, (key, item_value) in enumerate(value.items()):
                    if item_index >= _CHAT_READ_OBSERVABILITY_MAX_ITEMS:
                        break
                    if not isinstance(key, str):
                        continue
                    if _chat_read_observability_key_is_blocked(key):
                        continue
                    projected_value = _chat_read_observability_value(
                        item_value,
                        depth=depth + 1,
                        seen=seen,
                    )
                    if projected_value is _CHAT_READ_OBSERVABILITY_OMIT:
                        continue
                    projected[key[:_CHAT_READ_OBSERVABILITY_MAX_KEY_LENGTH]] = projected_value
                return projected
            projected_list: list[Any] = []
            for item_index, item_value in enumerate(value):
                if item_index >= _CHAT_READ_OBSERVABILITY_MAX_ITEMS:
                    break
                projected_value = _chat_read_observability_value(
                    item_value,
                    depth=depth + 1,
                    seen=seen,
                )
                if projected_value is not _CHAT_READ_OBSERVABILITY_OMIT:
                    projected_list.append(projected_value)
            return projected_list
        finally:
            seen.discard(value_id)
    except Exception:
        return None


def _truncate_diagnostic_text(value: object, *, limit: int = 300) -> str:
    text = _clean_text(str(value or ""))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _diagnostic_url(url: str | None) -> str | None:
    text = _clean_text(str(url or ""))
    if not text:
        return None
    text = re.sub(
        r"([?&][^=&]*(?:token|cookie|session|auth|sign|password|secret|key)[^=]*)=[^&#]*",
        r"\1=<redacted>",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"([?&]sourceValue=)[^&#]*", r"\1<omitted>", text, flags=re.IGNORECASE)
    return text[:1000]


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log_chat_read_counts(
    *,
    pages_count: int,
    frames_count: int,
    text_nodes_count: int,
    messages: list[BrowserChatMessageCandidate],
    latest_supplier_messages: list[BrowserChatMessageCandidate],
) -> None:
    counts = _chat_message_counts(messages)
    latest_text = latest_supplier_messages[-1].text if latest_supplier_messages else ""
    detection_method = _supplier_detection_method(latest_supplier_messages)
    supplier_candidates = [
        (index, message)
        for index, message in enumerate(messages)
        if message.sender_guess == "supplier" and message.message_type == "message"
    ]
    central_candidates = [
        (index, message)
        for index, message in enumerate(messages)
        if message.candidate_zone == "central_chat" and message.message_type == "message"
    ]
    supplier_candidates_non_empty = [
        (index, message)
        for index, message in supplier_candidates
        if _candidate_message_text(message)
    ]
    _required_log("[1688_CHAT_READ] pages_count=%s", pages_count)
    _required_log("[1688_CHAT_READ] frames_count=%s", frames_count)
    _required_log("[1688_CHAT_READ] text_nodes_count=%s", text_nodes_count)
    _required_log("[1688_CHAT_READ] message_candidates_count=%s", len(messages))
    _required_log("[1688_CHAT_READ] central_message_candidates_count=%s", len(central_candidates))
    _required_log("[1688_CHAT_READ] own_messages_count=%s", counts["user"])
    _required_log("[1688_CHAT_READ] supplier_messages_count=%s", counts["supplier"])
    for index, message in central_candidates[:50]:
        box = message.bounding_box or {}
        _required_log(
            "[1688_CHAT_READ] central_candidate index=%s text=%s x=%s y=%s sender_guess=%s reason=%s",
            index,
            _clean_text(message.text)[:300] or "none",
            box.get("x", box.get("left", "unknown")),
            box.get("y", box.get("top", "unknown")),
            message.sender_guess,
            message.sender_reason or "none",
        )
    for index, message in supplier_candidates:
        box = message.bounding_box or {}
        _required_log(
            "[1688_CHAT_READ] supplier_candidate_after_filter index=%s text=%s",
            index,
            _clean_text(message.text)[:300] or "none",
        )
        _required_log(
            "[1688_CHAT_READ] supplier_candidate index=%s text=%s sender_guess=%s detection_method=%s x=%s y=%s",
            index,
            _clean_text(message.text)[:300] or "none",
            message.sender_guess,
            _supplier_candidate_detection_method(message),
            box.get("x", box.get("left", "unknown")),
            box.get("y", box.get("top", "unknown")),
        )
    _required_log("[1688_CHAT_READ] supplier_candidates_non_empty_count=%s", len(supplier_candidates_non_empty))
    _required_log("[1688_CHAT_READ] latest_supplier_message=%s", _clean_text(latest_text)[:300] or "none")
    _required_log(
        "[1688_CHAT_READ] all_supplier_messages=%s",
        json.dumps([_clean_text(message.text) for _, message in supplier_candidates_non_empty], ensure_ascii=False),
    )
    _required_log("[1688_CHAT_READ] supplier_detection_method=%s", detection_method)
    _required_log("[1688_CHAT_READ] selected_latest_supplier_text=%s", _clean_text(latest_text)[:300] or "none")
    _required_log("[1688_CHAT_READ] selected_latest_supplier_reason=%s", _selected_latest_supplier_reason(latest_supplier_messages, supplier_candidates_non_empty))


def _log_zero_supplier_central_row_diagnostics(
    frame_payloads: list[dict[str, Any]],
    *,
    supplier_count: int,
) -> None:
    if supplier_count > 0:
        return
    rows = [
        candidate
        for frame in frame_payloads
        for candidate in list(frame.get("candidate_diagnostics") or [])
        if str(candidate.get("candidate_zone") or "") == "central_chat"
    ]
    central_history_present = bool(rows) and any(
        int(frame.get("central_message_candidates_count") or 0) > 0
        for frame in frame_payloads
    )
    own_message_present = any(
        str(candidate.get("direction") or candidate.get("sender_guess") or "") == "user"
        and bool(candidate.get("accepted"))
        and str(candidate.get("message_type") or "message") == "message"
        for candidate in rows
    )
    if not central_history_present or not own_message_present:
        return
    for candidate in rows[:40]:
        _required_log(
            "[1688_CHAT_READ] central_row_diagnostic row_rect=%s bubble_rect=%s raw=%s cleaned=%s direction=%s selector=%s class=%s source=%s accepted=%s rejection_reason=%s",
            json.dumps(candidate.get("row_rect") or candidate.get("element_rect") or {}, ensure_ascii=False),
            json.dumps(candidate.get("bubble_rect") or candidate.get("element_rect") or {}, ensure_ascii=False),
            _truncate_diagnostic_text(candidate.get("raw_inner_text_sample") or candidate.get("text") or "", limit=500),
            _truncate_diagnostic_text(candidate.get("cleaned_text_sample") or candidate.get("text") or "", limit=500),
            candidate.get("direction") or candidate.get("sender_guess") or "unknown",
            candidate.get("selector") or "none",
            candidate.get("className") or "none",
            candidate.get("candidate_source") or "unknown",
            str(bool(candidate.get("accepted"))).lower(),
            candidate.get("rejection_reason") or candidate.get("reject_reason") or "accepted",
        )
    _required_log("[1688_CHAT_READ] selected_supplier_reply_text=none")


def _supplier_detection_method(latest_supplier_messages: list[BrowserChatMessageCandidate]) -> str:
    if not latest_supplier_messages:
        return "none"
    return _supplier_candidate_detection_method(latest_supplier_messages[-1])


def _supplier_candidate_detection_method(message: BrowserChatMessageCandidate) -> str:
    reason = _clean_text(message.sender_reason or "")
    if not reason:
        return "unknown"
    if reason.startswith("text_match"):
        return "text_match"
    if "left_bubble" in reason:
        return "left_bubble"
    if "right_bubble" in reason:
        return "right_bubble"
    return reason[:80]


def _selected_latest_supplier_reason(
    latest_supplier_messages: list[BrowserChatMessageCandidate],
    supplier_candidates_non_empty: list[tuple[int, BrowserChatMessageCandidate]],
) -> str:
    if latest_supplier_messages:
        return "latest_non_empty_supplier_by_y_dom_order"
    if supplier_candidates_non_empty:
        return "not_selected_unexpected"
    return "no_non_empty_supplier_candidates"


def _required_log(message: str, *args: object) -> None:
    rendered = message % args if args else message
    logger.info(rendered)
    print(rendered, flush=True)


def _safe_context_pages(context: Any) -> list[Page]:
    if context is None:
        return []
    try:
        return list(getattr(context, "pages", []) or [])
    except Exception:
        return []


def _safe_context_url(context: Any) -> str | None:
    try:
        return str(getattr(context, "url", "") or "") or None
    except Exception:
        return None


def _optional_text(value: Any) -> str | None:
    text = _clean_text(str(value or ""))
    return text or None


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _safe_bounding_box(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items() if isinstance(key, str)}


def _safe_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = _clean_text(str(item or ""))
        if text:
            result.append(text)
    return result


def _coerce_candidate_zone(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"central_chat", "left_contact_list", "right_ai_panel", "input_composer", "header", "unknown"}:
        return normalized
    return "unknown"


def _infer_chat_candidate_zone_from_raw(raw: dict[str, Any]) -> str:
    marker = " ".join(
        [
            str(raw.get("className") or ""),
            str(raw.get("id") or ""),
            str(raw.get("role") or ""),
            str(raw.get("selector") or ""),
            str(raw.get("css_path") or ""),
            " ".join(_safe_string_list(raw.get("ancestor_class_names"))),
            str(raw.get("raw_html") or "")[:800],
        ]
    ).lower()
    box = _safe_bounding_box(raw.get("bounding_box")) or {}
    x = _box_float(box, "x", "left")
    right = _box_float(box, "right")
    width = _box_float(box, "width")
    if right is None and x is not None and width is not None:
        right = x + width
    y = _box_float(box, "y", "top")
    bottom = _box_float(box, "bottom")

    composer_box = _safe_bounding_box(raw.get("composer_rect"))
    if _rects_overlap(box, composer_box):
        return "input_composer"
    if _contains_any_lower(marker, ("right-column", "rightoperate", "right-operate", "ai-panel", "aibuy", "smart-finding", "settings", "download", "client")):
        return "right_ai_panel"
    if raw.get("inside_central_panel") is True:
        return "central_chat"
    if _has_message_dom_bubble_marker(marker):
        return "central_chat"
    if _contains_any_lower(marker, ("ww_user_panel", "ww_user ", "contact-list", "conversation-list", "session-list", "recent-list", "member-list", "shop-list")):
        panel = _safe_bounding_box(raw.get("central_panel_rect")) or {}
        panel_left = _box_float(panel, "left", "x")
        left_boundary = panel_left if panel_left is not None and panel_left > 0 else 320.0
        if (
            right is not None
            and right <= left_boundary
            and not _has_strong_chat_marker(marker)
            and not _has_strong_bubble_marker(marker)
        ):
            return "left_contact_list"
    if right is not None and right <= 260 and not _has_strong_chat_marker(marker):
        return "left_contact_list"
    if bottom is not None and bottom < 120 and not _has_strong_chat_marker(marker) and not _has_strong_bubble_marker(marker):
        return "header"
    if _contains_any_lower(marker, ("header", "title", "toolbar", "navbar", "tabbar")) and (bottom is None or bottom < 180):
        return "header"
    if _has_strong_chat_marker(marker) or _has_strong_bubble_marker(marker):
        return "central_chat"
    if x is not None and right is not None and y is not None and x >= 220 and right <= 1700 and y >= 70:
        return "central_chat"
    return "unknown"


def _coerce_sender_guess(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"supplier", "user", "system", "unknown"}:
        return normalized
    return "unknown"


def _coerce_message_type(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"message", "system", "product_card"}:
        return normalized
    return "message"


@dataclass(frozen=True, slots=True)
class _SendConfirmation:
    confirmed: bool
    reason: str


def _manual_required_result(
    message_text: str,
    *,
    safe_guard_result: str | None = None,
    supplier_chat_url: str | None = None,
) -> BrowserSendResult:
    return BrowserSendResult(
        False,
        error=MANUAL_REQUIRED_STATUS,
        safe_guard_result=safe_guard_result,
        status=MANUAL_REQUIRED_STATUS,
        message_for_supplier=message_text,
        reason=MANUAL_REQUIRED_REASON,
        message_preview=_clean_text(message_text)[:160],
        supplier_chat_url=supplier_chat_url,
    )


async def _fill_message_input_on_page(page: Page, message_text: str) -> _FilledChatInput:
    composer = MessageComposer()
    try:
        input_target = await ChatInputDetector().find_input(page)
        compose_result = await composer.compose(
            target=input_target,
            message_text=message_text,
        )
        print(f"[1688_CHAT] insert_verified={str(compose_result.verified).lower()}")
        if not compose_result.verified:
            raise RuntimeError("Message verification failed: actual text does not match expected text")
        editable_locator = compose_result.editable_locator or input_target.locator
        return _FilledChatInput(
            locator=editable_locator,
            frame_or_page=input_target.frame_or_page,
            frame_url=input_target.frame_url,
            selector=compose_result.real_editable_selector or compose_result.input_selector,
            is_iframe=input_target.is_iframe,
            wrapper_locator=input_target.locator,
            wrapper_selector=compose_result.wrapper_selector or input_target.selector,
            real_editable_selector=compose_result.real_editable_selector,
            active_element_after_click=compose_result.active_element_after_click,
            visual_inserted=compose_result.visual_inserted,
            editor_state_registered=compose_result.editor_state_registered,
            inserted_verified=compose_result.inserted_verified,
        )
    except (ChatInputNotFoundError, MessageComposeError) as exc:
        fallback = await composer.compose_via_keyboard_fallback(page, message_text)
        if fallback is not None:
            fallback_result, fallback_locator = fallback
            print(f"[1688_CHAT] insert_verified={str(fallback_result.verified).lower()}")
            return _FilledChatInput(
                locator=fallback_result.editable_locator or fallback_locator,
                frame_or_page=page,
                frame_url=None,
                selector=fallback_result.input_selector,
                is_iframe=False,
                wrapper_locator=fallback_locator,
                wrapper_selector=fallback_result.wrapper_selector,
                real_editable_selector=fallback_result.real_editable_selector,
                active_element_after_click=fallback_result.active_element_after_click,
                visual_inserted=fallback_result.visual_inserted,
                editor_state_registered=fallback_result.editor_state_registered,
                inserted_verified=fallback_result.inserted_verified,
            )
        print("[1688_CHAT] insert_verified=false")

        from src.automation.chat_input_detector import SELECTOR_CANDIDATES
        try:
            diagnostics = await ChatSendDiagnosticsCollector.collect(
                page=page,
                candidates_tried=SELECTOR_CANDIDATES,
                error=exc
            )
            logger.error(f"1688_fill_message_input_diagnostics: {diagnostics.to_dict()}")
        except Exception as diag_err:
            logger.error(f"1688_fill_message_input_diagnostics_failed: {diag_err}")
        raise
    except Exception as exc:
        from src.automation.chat_input_detector import SELECTOR_CANDIDATES
        try:
            diagnostics = await ChatSendDiagnosticsCollector.collect(
                page=page,
                candidates_tried=SELECTOR_CANDIDATES,
                error=exc
            )
            logger.error(f"1688_fill_message_input_diagnostics: {diagnostics.to_dict()}")
        except Exception as diag_err:
            logger.error(f"1688_fill_message_input_diagnostics_failed: {diag_err}")
        raise


async def _click_send_on_page(page: Page) -> bool:
    for context in _page_and_child_frames(page):
        if await _click_best_send_button(context):
            return True

    for context in _page_and_child_frames(page):
        for selector in CHAT_SEND_BUTTON_SELECTORS:
            try:
                button = context.locator(selector).first
                if await button.count() == 0:
                    continue
                if not await button.is_visible(timeout=1_000):
                    continue
                await button.click(timeout=3_000)
                return True
            except (PlaywrightError, PlaywrightTimeoutError):
                continue

    return False


def _filled_input_locator(filled_input: _FilledChatInput | Locator) -> Locator:
    return filled_input.locator if isinstance(filled_input, _FilledChatInput) else filled_input


def _filled_input_context(page: Page, filled_input: _FilledChatInput | Locator) -> tuple[Any, str | None]:
    if isinstance(filled_input, _FilledChatInput):
        return filled_input.frame_or_page, filled_input.frame_url
    return page, None


async def _send_inserted_message(
    page: Page,
    filled_input: _FilledChatInput | Locator,
    message_text: str,
) -> _SendConfirmation:
    input_locator = _filled_input_locator(filled_input)

    enter_confirmation = await _try_single_keyboard_send_shortcut(
        page,
        input_locator,
        message_text,
        shortcut="Enter",
        strategy="enter",
    )
    if enter_confirmation.confirmed:
        print("[1688_CHAT_SEND] sent_verified=true", flush=True)
        return enter_confirmation

    ctrl_enter_confirmation = await _try_single_keyboard_send_shortcut(
        page,
        input_locator,
        message_text,
        shortcut="Control+Enter",
        strategy="ctrl_enter",
    )
    if ctrl_enter_confirmation.confirmed:
        print("[1688_CHAT_SEND] sent_verified=true", flush=True)
        return ctrl_enter_confirmation

    primary_context, primary_frame_url = _filled_input_context(page, filled_input)
    same_frame_candidates = await _collect_send_button_candidates(
        contexts=[(primary_context, primary_frame_url, "same_frame")],
        input_locator=input_locator,
    )
    print(f"[1688_CHAT_SEND] candidates_count={len(same_frame_candidates)}", flush=True)
    click_confirmation = await _click_best_send_candidate(
        page,
        input_locator,
        message_text,
        same_frame_candidates,
        scope="same_frame",
    )
    if click_confirmation.confirmed:
        print("[1688_CHAT_SEND] sent_verified=true", flush=True)
        return click_confirmation
    if click_confirmation.reason != "send_button_not_found":
        print("[1688_CHAT_SEND] sent_verified=false", flush=True)
        await _save_send_failure_diagnostics(
            page,
            candidates=same_frame_candidates,
            reason=click_confirmation.reason,
        )
        return click_confirmation

    fallback_contexts = _send_contexts_for_all_pages(page, exclude_context=primary_context)
    fallback_candidates = await _collect_send_button_candidates(
        contexts=fallback_contexts,
        input_locator=input_locator,
    )
    all_candidates = same_frame_candidates + fallback_candidates
    print(f"[1688_CHAT_SEND] candidates_count={len(all_candidates)}", flush=True)
    fallback_confirmation = await _click_best_send_candidate(
        page,
        input_locator,
        message_text,
        fallback_candidates,
        scope="all_frames",
    )
    print(f"[1688_CHAT_SEND] sent_verified={str(fallback_confirmation.confirmed).lower()}", flush=True)
    if not fallback_confirmation.confirmed:
        await _save_send_failure_diagnostics(
            page,
            candidates=all_candidates,
            reason=fallback_confirmation.reason,
        )
    return fallback_confirmation


async def _try_single_keyboard_send_shortcut(
    page: Page,
    input_locator: Locator,
    message_text: str,
    *,
    shortcut: str,
    strategy: str,
) -> _SendConfirmation:
    keyboard = _keyboard_for_page(page)
    if keyboard is None:
        print(f"[1688_CHAT_SEND] strategy={strategy} attempted=false verified=false", flush=True)
        return _SendConfirmation(False, f"{strategy}_not_available")

    try:
        await input_locator.click(timeout=1_500)
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        pass
    try:
        await input_locator.focus()
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        pass

    attempted = True
    try:
        await keyboard.press(shortcut)
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError) as exc:
        print(f"[1688_CHAT_SEND] strategy={strategy} attempted=true verified=false", flush=True)
        return _SendConfirmation(False, f"{strategy}_press_failed:{_error_kind(exc)}")

    confirmation = await _confirm_message_sent_on_page(page, input_locator, message_text)
    print(
        f"[1688_CHAT_SEND] strategy={strategy} attempted={str(attempted).lower()} "
        f"verified={str(confirmation.confirmed).lower()}",
        flush=True,
    )
    if confirmation.confirmed:
        return _SendConfirmation(True, confirmation.reason)
    return _SendConfirmation(False, f"send_shortcut_{strategy}_not_confirmed:{confirmation.reason}")


def _keyboard_for_page(page: Page) -> Any:
    return getattr(page, "keyboard", None)


async def _collect_send_button_candidates(
    *,
    contexts: list[tuple[Any, str | None, str]],
    input_locator: Locator,
) -> list[_SendButtonCandidate]:
    input_rect = await _input_bounding_box(input_locator)
    candidates: list[_SendButtonCandidate] = []
    seen: set[tuple[str | None, str, str]] = set()

    for context, frame_url, source_scope in contexts:
        for selector in SEND_BUTTON_SELECTORS:
            for locator, index in await _locators_for_selector(context, selector):
                candidate = await _send_candidate_from_locator(
                    locator=locator,
                    selector=selector if index == 0 else f"{selector} >> nth={index}",
                    frame_url=frame_url or _context_url(context),
                    source=f"{source_scope}:selector",
                    input_rect=input_rect,
                )
                if candidate is None:
                    continue
                key = (candidate.frame_url, candidate.selector, _box_key(candidate.bounding_box))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(candidate)

        for candidate in await _proximity_send_candidates(
            context=context,
            frame_url=frame_url or _context_url(context),
            source=f"{source_scope}:proximity",
            input_rect=input_rect,
        ):
            key = (candidate.frame_url, candidate.selector, _box_key(candidate.bounding_box))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(candidate)

    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    for candidate in candidates:
        print(
            "[1688_CHAT_SEND] candidate="
            + json.dumps(_send_candidate_payload(candidate), ensure_ascii=False, default=str),
            flush=True,
        )
    return candidates


async def _locators_for_selector(context: Any, selector: str) -> list[tuple[Any, int]]:
    try:
        locator = context.locator(selector)
    except Exception:
        return []

    try:
        count = min(int(await locator.count()), 8)
    except Exception:
        return []

    result: list[tuple[Any, int]] = []
    for index in range(count):
        try:
            result.append((locator.nth(index), index))
        except Exception:
            if index == 0:
                result.append((locator, index))
    return result


async def _send_candidate_from_locator(
    *,
    locator: Any,
    selector: str,
    frame_url: str | None,
    source: str,
    input_rect: dict[str, Any] | None,
) -> _SendButtonCandidate | None:
    visible = await _safe_locator_visible(locator)
    enabled = await _safe_locator_enabled(locator)
    details = await _locator_element_details(locator)
    bounding_box = details.get("bounding_box") or await _safe_locator_bounding_box(locator)
    text = str(details.get("text") or "")
    class_name = str(details.get("className") or "")
    element_id = str(details.get("id") or "")
    role = str(details.get("role") or "")
    tag_name = str(details.get("tagName") or "unknown")

    haystack = " ".join([selector, text, class_name, element_id, role])
    if not SEND_TEXT_RE.search(haystack) and "btn" not in class_name.lower():
        return None

    score = _score_send_candidate(
        selector=selector,
        text=text,
        class_name=class_name,
        element_id=element_id,
        role=role,
        tag_name=tag_name,
        bounding_box=bounding_box,
        input_rect=input_rect,
        visible=visible,
        enabled=enabled,
        source=source,
    )
    if score <= 0:
        return None

    return _SendButtonCandidate(
        locator=locator,
        selector=selector,
        frame_url=frame_url,
        source=source,
        tag_name=tag_name,
        text=text,
        class_name=class_name,
        id=element_id,
        role=role,
        bounding_box=bounding_box,
        visible=visible,
        enabled=enabled,
        score=score,
    )


async def _proximity_send_candidates(
    *,
    context: Any,
    frame_url: str | None,
    source: str,
    input_rect: dict[str, Any] | None,
) -> list[_SendButtonCandidate]:
    if input_rect is None:
        return []

    try:
        raw_candidates = await context.evaluate(SEND_BUTTON_PROXIMITY_JS, {"inputRect": input_rect})
    except Exception:
        return []

    if not isinstance(raw_candidates, list):
        return []

    candidates: list[_SendButtonCandidate] = []
    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        marker = str(item.get("marker") or "")
        if not marker:
            continue
        try:
            locator = context.locator(f"[data-codex-send-candidate='{marker}']").first
        except Exception:
            continue
        candidate = _SendButtonCandidate(
            locator=locator,
            selector=f"proximity:{marker}",
            frame_url=frame_url,
            source=source,
            tag_name=str(item.get("tagName") or "unknown"),
            text=str(item.get("text") or ""),
            class_name=str(item.get("className") or ""),
            id=str(item.get("id") or ""),
            role=str(item.get("role") or ""),
            bounding_box=_normalize_rect(item.get("bounding_box")),
            visible=bool(item.get("visible", True)),
            enabled=bool(item.get("enabled", True)),
            score=float(item.get("score") or 0),
        )
        if candidate.score > 0:
            candidates.append(candidate)
    return candidates


async def _click_best_send_candidate(
    page: Page,
    input_locator: Locator,
    message_text: str,
    candidates: list[_SendButtonCandidate],
    *,
    scope: str,
) -> _SendConfirmation:
    if not candidates:
        print("[1688_CHAT_SEND] selected_send_button=none", flush=True)
        return _SendConfirmation(False, "send_button_not_found")

    selected = candidates[0]
    print(
        "[1688_CHAT_SEND] selected_send_button="
        + json.dumps(_send_candidate_payload(selected), ensure_ascii=False, default=str),
        flush=True,
    )
    print("[1688_CHAT_SEND] click_attempt=true", flush=True)
    try:
        await selected.locator.click(timeout=3_000)
    except Exception as exc:
        selected.click_error = _error_kind(exc)
        print(
            "[1688_CHAT_SEND] candidate="
            + json.dumps(_send_candidate_payload(selected), ensure_ascii=False, default=str),
            flush=True,
        )
        return _SendConfirmation(False, f"send_button_click_failed:{selected.click_error}")

    confirmation = await _confirm_message_sent_on_page(page, input_locator, message_text)
    print(f"[1688_CHAT_SEND] send_click_verified={str(confirmation.confirmed).lower()}", flush=True)
    if confirmation.confirmed:
        return _SendConfirmation(True, confirmation.reason)
    return _SendConfirmation(False, f"send_button_click_not_confirmed:{confirmation.reason}")


async def _try_keyboard_send_shortcuts_on_page(
    page: Page,
    input_locator: Locator,
    message_text: str,
) -> _SendConfirmation:
    current_input = await _locator_text_value(input_locator)
    if not _messages_match(current_input, message_text):
        return _SendConfirmation(False, "send_shortcut_not_attempted_input_mismatch")

    keyboard = getattr(page, "keyboard", None)
    if keyboard is None:
        return _SendConfirmation(False, "send_shortcut_not_available")

    for shortcut in ("Control+Enter", "Enter"):
        try:
            await keyboard.press(shortcut)
        except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
            continue

        confirmation = await _confirm_message_sent_on_page(page, input_locator, message_text)
        if confirmation.confirmed:
            return _SendConfirmation(True, f"send_shortcut_{shortcut}")

        current_input = await _locator_text_value(input_locator)
        if current_input and not _message_present_in_text(current_input, message_text):
            return _SendConfirmation(False, "send_shortcut_changed_input_unexpectedly")

    return _SendConfirmation(False, "send_shortcut_not_confirmed")


async def _input_bounding_box(input_locator: Locator) -> dict[str, Any] | None:
    details = await _locator_element_details(input_locator)
    rect = _normalize_rect(details.get("bounding_box"))
    if rect is not None:
        return rect
    return await _safe_locator_bounding_box(input_locator)


async def _safe_locator_visible(locator: Any) -> bool:
    try:
        return bool(await locator.is_visible(timeout=800))
    except Exception:
        return True


async def _safe_locator_enabled(locator: Any) -> bool:
    try:
        return bool(await locator.is_enabled())
    except Exception:
        return True


async def _safe_locator_bounding_box(locator: Any) -> dict[str, Any] | None:
    try:
        bounding_box = getattr(locator, "bounding_box", None)
        if callable(bounding_box):
            return _normalize_rect(await bounding_box(timeout=800))
    except Exception:
        pass
    return None


async def _locator_element_details(locator: Any) -> dict[str, Any]:
    try:
        details = await locator.evaluate(
            """
            (el) => {
              const style = window.getComputedStyle ? window.getComputedStyle(el) : {};
              const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
              const text = [
                el.innerText,
                el.textContent,
                el.value,
                el.getAttribute && el.getAttribute('aria-label'),
                el.getAttribute && el.getAttribute('title')
              ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
              const disabled = Boolean(el.disabled) || (el.getAttribute && el.getAttribute('aria-disabled') === 'true');
              return {
                tagName: el.tagName ? el.tagName.toLowerCase() : 'unknown',
                text,
                className: String(el.className || ''),
                id: String(el.id || ''),
                role: String((el.getAttribute && el.getAttribute('role')) || ''),
                bounding_box: rect ? {
                  x: rect.x,
                  y: rect.y,
                  left: rect.left,
                  top: rect.top,
                  right: rect.right,
                  bottom: rect.bottom,
                  width: rect.width,
                  height: rect.height
                } : null,
                visible: !(style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0),
                enabled: !disabled
              };
            }
            """
        )
        if isinstance(details, dict):
            return details
    except Exception:
        pass
    return {}


def _score_send_candidate(
    *,
    selector: str,
    text: str,
    class_name: str,
    element_id: str,
    role: str,
    tag_name: str,
    bounding_box: dict[str, Any] | None,
    input_rect: dict[str, Any] | None,
    visible: bool,
    enabled: bool,
    source: str,
) -> float:
    if not visible or not enabled:
        return 0.0

    haystack = " ".join([selector, text, class_name, element_id, role]).lower()
    score = 100.0
    if "same_frame" in source:
        score += 1000.0
    if "proximity" in source:
        score += 500.0
    if SEND_TEXT_RE.search(text):
        score += 1500.0
    if SEND_TEXT_RE.search(haystack):
        score += 700.0
    if tag_name == "button":
        score += 350.0
    if role == "button":
        score += 250.0
    if "send" in class_name.lower() or "send" in element_id.lower():
        score += 650.0
    if "submit" in class_name.lower() or "submit" in element_id.lower():
        score += 300.0
    if "btn" in class_name.lower() and SEND_TEXT_RE.search(haystack):
        score += 200.0

    if input_rect and bounding_box:
        input_right = _rect_num(input_rect, "right")
        input_left = _rect_num(input_rect, "left")
        input_top = _rect_num(input_rect, "top")
        input_bottom = _rect_num(input_rect, "bottom")
        input_center_x = (input_left + input_right) / 2
        input_center_y = (input_top + input_bottom) / 2
        candidate_left = _rect_num(bounding_box, "left")
        candidate_top = _rect_num(bounding_box, "top")
        candidate_right = _rect_num(bounding_box, "right")
        candidate_bottom = _rect_num(bounding_box, "bottom")
        candidate_center_x = (candidate_left + candidate_right) / 2
        candidate_center_y = (candidate_top + candidate_bottom) / 2
        horizontal_gap = max(0.0, candidate_left - input_right, input_left - candidate_right)
        vertical_gap = max(0.0, candidate_top - input_bottom, input_top - candidate_bottom)
        distance = (horizontal_gap * horizontal_gap + vertical_gap * vertical_gap) ** 0.5
        near_vertically = abs(candidate_center_y - input_center_y) <= max(90.0, _rect_num(input_rect, "height") * 1.5)
        to_right = candidate_left >= input_left and candidate_left <= input_right + 360 and near_vertically
        below = candidate_top >= input_top and candidate_top <= input_bottom + 220
        if to_right:
            score += 900.0
        if below:
            score += 600.0
        if distance <= 260:
            score += max(0.0, 350.0 - distance)
        if candidate_center_x >= input_center_x:
            score += 120.0
    return score


def _rect_num(rect: dict[str, Any], key: str) -> float:
    try:
        return float(rect.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _normalize_rect(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        x = float(value.get("x", value.get("left", 0)) or 0)
        y = float(value.get("y", value.get("top", 0)) or 0)
        width = float(value.get("width", 0) or 0)
        height = float(value.get("height", 0) or 0)
        left = float(value.get("left", x) or x)
        top = float(value.get("top", y) or y)
        right = float(value.get("right", left + width) or left + width)
        bottom = float(value.get("bottom", top + height) or top + height)
    except (TypeError, ValueError):
        return None
    return {
        "x": x,
        "y": y,
        "left": left,
        "top": top,
        "right": right,
        "bottom": bottom,
        "width": width or max(0.0, right - left),
        "height": height or max(0.0, bottom - top),
    }


def _box_key(box: dict[str, Any] | None) -> str:
    if not box:
        return "none"
    return ",".join(str(round(_rect_num(box, key), 1)) for key in ("left", "top", "right", "bottom"))


def _context_url(context: Any) -> str | None:
    try:
        url = getattr(context, "url", None)
        if isinstance(url, str):
            return url
    except Exception:
        return None
    return None


def _send_contexts_for_all_pages(
    page: Page,
    *,
    exclude_context: Any | None = None,
) -> list[tuple[Any, str | None, str]]:
    contexts: list[tuple[Any, str | None, str]] = []
    seen: set[int] = set()

    def add_context(context: Any, frame_url: str | None, source: str) -> None:
        if context is None or context is exclude_context:
            return
        marker = id(context)
        if marker in seen:
            return
        seen.add(marker)
        contexts.append((context, frame_url or _context_url(context), source))

    try:
        pages = list(getattr(page.context, "pages", []) or [])
    except Exception:
        pages = [page]

    for page_candidate in pages or [page]:
        add_context(page_candidate, _context_url(page_candidate), "all_pages")
        try:
            frames = list(getattr(page_candidate, "frames", []) or [])
            main_frame = getattr(page_candidate, "main_frame", None)
        except Exception:
            frames = []
            main_frame = None
        for frame in frames:
            if frame is page_candidate or frame is main_frame:
                continue
            add_context(frame, _context_url(frame), "all_frames")

    return contexts


def _send_candidate_payload(candidate: _SendButtonCandidate) -> dict[str, Any]:
    return {
        "selector": candidate.selector,
        "frame_url": candidate.frame_url,
        "tagName": candidate.tag_name,
        "text": candidate.text,
        "className": candidate.class_name,
        "id": candidate.id,
        "role": candidate.role,
        "bounding_box": candidate.bounding_box,
        "visible": candidate.visible,
        "enabled": candidate.enabled,
        "score": candidate.score,
        "click_error": candidate.click_error,
        "source": candidate.source,
    }


async def _save_send_failure_diagnostics(
    page: Page,
    *,
    candidates: list[_SendButtonCandidate],
    reason: str,
) -> None:
    try:
        SEND_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        (SEND_DIAGNOSTICS_DIR / "send_candidates.json").write_text(
            json.dumps([_send_candidate_payload(candidate) for candidate in candidates], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (SEND_DIAGNOSTICS_DIR / "send_failure_reason.txt").write_text(reason or "send_not_verified", encoding="utf-8")
    except Exception:
        pass

    try:
        await page.screenshot(path=str(SEND_DIAGNOSTICS_DIR / "send_failure_screenshot.png"), full_page=True)
    except Exception:
        pass


VALIDATION_WARNING_TEXT_JS = """
() => {
  const warningRe = /(please\\s+enter\\s+(?:text|content)|\\u041f\\u043e\\u0436\\u0430\\u043b\\u0443\\u0439\\u0441\\u0442\\u0430.*\\u0432\\u0432\\u0435\\u0434\\u0438\\u0442\\u0435.*\\u0442\\u0435\\u043a\\u0441\\u0442|\\u8bf7\\u8f93\\u5165.*(?:\\u6587\\u672c|\\u5185\\u5bb9))/i;
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 2 && rect.height > 2 && rect.bottom > 0 && rect.right > 0
      && rect.top < (window.innerHeight || document.documentElement.clientHeight || 1000)
      && rect.left < (window.innerWidth || document.documentElement.clientWidth || 1200);
  }
  function textOf(el) {
    return [el.innerText, el.textContent].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }
  const selector = [
    '[role="alert"]',
    '[aria-live]',
    '[class*="toast"]',
    '[class*="Toast"]',
    '[class*="message"]',
    '[class*="Message"]',
    '[class*="notice"]',
    '[class*="Notice"]',
    '[class*="error"]',
    '[class*="Error"]',
    'div',
    'span'
  ].join(',');
  for (const el of Array.from(document.querySelectorAll(selector))) {
    if (!visible(el)) continue;
    const text = textOf(el);
    if (text && text.length <= 220 && warningRe.test(text)) return text;
  }
  return '';
}
"""

DEBUG_SEND_BUTTON_STATE_JS = """
() => {
  const sendRe = /(\\u53d1\\u9001|send|\\u041e\\u0442\\u043f\\u0440\\u0430\\u0432\\u0438\\u0442\\u044c)/i;
  const selector = [
    'button',
    '[role="button"]',
    'input[type="button"]',
    'input[type="submit"]',
    '[class*="send"]',
    '[class*="Send"]',
    '[class*="submit"]',
    '[class*="Submit"]',
    '[class*="btn"]',
    '[class*="Btn"]',
    'div'
  ].join(',');
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 4 && rect.height > 4 && rect.bottom > 0 && rect.right > 0
      && rect.top < (window.innerHeight || document.documentElement.clientHeight || 1000)
      && rect.left < (window.innerWidth || document.documentElement.clientWidth || 1200);
  }
  function textOf(el) {
    return [
      el.innerText,
      el.textContent,
      el.value,
      el.getAttribute && el.getAttribute('aria-label'),
      el.getAttribute && el.getAttribute('title'),
      el.className,
      el.id
    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }
  const candidates = [];
  for (const el of Array.from(document.querySelectorAll(selector))) {
    if (!visible(el)) continue;
    const text = textOf(el);
    const markerText = [text, String(el.className || ''), String(el.id || '')].join(' ');
    if (!sendRe.test(markerText) && !/send|submit/i.test(markerText)) continue;
    const disabled = Boolean(el.disabled)
      || Boolean(el.readOnly)
      || (el.getAttribute && el.getAttribute('aria-disabled') === 'true')
      || (el.getAttribute && el.getAttribute('disabled') !== null)
      || /disabled|disable/.test(String(el.className || '').toLowerCase());
    const rect = el.getBoundingClientRect();
    candidates.push({
      found: true,
      tagName: el.tagName ? el.tagName.toLowerCase() : 'unknown',
      text: text.slice(0, 160),
      className: String(el.className || ''),
      id: String(el.id || ''),
      role: String((el.getAttribute && el.getAttribute('role')) || ''),
      enabled: !disabled,
      disabled,
      ariaDisabled: el.getAttribute && el.getAttribute('aria-disabled') || '',
      bounding_box: {
        x: rect.x,
        y: rect.y,
        left: rect.left,
        top: rect.top,
        right: rect.right,
        bottom: rect.bottom,
        width: rect.width,
        height: rect.height
      }
    });
  }
  candidates.sort((a, b) => Number(b.enabled) - Number(a.enabled));
  return candidates[0] || { found: false };
}
"""


SEND_BUTTON_PROXIMITY_JS = """
({ inputRect }) => {
  const mark = 'data-codex-send-candidate';
  const sendRe = /(\\u53d1\\u9001|send|\\u041e\\u0442\\u043f\\u0440\\u0430\\u0432\\u0438\\u0442\\u044c)/i;
  const clickableSelector = [
    'button',
    '[role="button"]',
    'input[type="button"]',
    'input[type="submit"]',
    'a',
    '[class*="send"]',
    '[class*="Send"]',
    '[class*="submit"]',
    '[class*="Submit"]',
    '[class*="btn"]',
    '[class*="Btn"]',
    'div'
  ].join(',');

  document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));

  function rectPayload(rect) {
    return {
      x: rect.x,
      y: rect.y,
      left: rect.left,
      top: rect.top,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height
    };
  }

  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 4 && rect.height > 4 && rect.bottom > 0 && rect.right > 0
      && rect.top < (window.innerHeight || document.documentElement.clientHeight || 1000)
      && rect.left < (window.innerWidth || document.documentElement.clientWidth || 1200);
  }

  function enabled(el) {
    return !Boolean(el.disabled) && !(el.getAttribute && el.getAttribute('aria-disabled') === 'true');
  }

  function textOf(el) {
    return [
      el.innerText,
      el.textContent,
      el.value,
      el.getAttribute && el.getAttribute('aria-label'),
      el.getAttribute && el.getAttribute('title')
    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }

  function nearInput(rect) {
    if (!inputRect) return true;
    const inputLeft = Number(inputRect.left || inputRect.x || 0);
    const inputTop = Number(inputRect.top || inputRect.y || 0);
    const inputRight = Number(inputRect.right || (inputLeft + Number(inputRect.width || 0)));
    const inputBottom = Number(inputRect.bottom || (inputTop + Number(inputRect.height || 0)));
    const inputCenterX = (inputLeft + inputRight) / 2;
    const inputCenterY = (inputTop + inputBottom) / 2;
    const centerX = (rect.left + rect.right) / 2;
    const centerY = (rect.top + rect.bottom) / 2;
    const nearVertically = Math.abs(centerY - inputCenterY) <= Math.max(90, Number(inputRect.height || 0) * 1.5);
    const toRight = rect.left >= inputLeft && rect.left <= inputRight + 360 && nearVertically;
    const below = rect.top >= inputTop - 20 && rect.top <= inputBottom + 220
      && centerX >= inputLeft - 80 && centerX <= inputRight + 360;
    const overlapsInputBand = rect.bottom >= inputTop - 30 && rect.top <= inputBottom + 120
      && rect.right >= inputLeft - 80 && rect.left <= inputRight + 360;
    return toRight || below || overlapsInputBand;
  }

  function scoreFor(el, rect, text, markerText) {
    let score = 100;
    if (sendRe.test(text)) score += 1500;
    if (sendRe.test(markerText)) score += 800;
    if ((el.tagName || '').toLowerCase() === 'button') score += 350;
    if ((el.getAttribute && el.getAttribute('role')) === 'button') score += 250;
    if (/send/i.test(markerText)) score += 650;
    if (/submit/i.test(markerText)) score += 300;
    if (inputRect) {
      const inputLeft = Number(inputRect.left || inputRect.x || 0);
      const inputTop = Number(inputRect.top || inputRect.y || 0);
      const inputRight = Number(inputRect.right || (inputLeft + Number(inputRect.width || 0)));
      const inputBottom = Number(inputRect.bottom || (inputTop + Number(inputRect.height || 0)));
      const inputCenterY = (inputTop + inputBottom) / 2;
      const centerY = (rect.top + rect.bottom) / 2;
      const horizontalGap = Math.max(0, rect.left - inputRight, inputLeft - rect.right);
      const verticalGap = Math.max(0, rect.top - inputBottom, inputTop - rect.bottom);
      const distance = Math.sqrt(horizontalGap * horizontalGap + verticalGap * verticalGap);
      if (Math.abs(centerY - inputCenterY) <= Math.max(90, Number(inputRect.height || 0) * 1.5)) score += 500;
      if (rect.left >= inputLeft && rect.left <= inputRight + 360) score += 500;
      if (rect.top >= inputTop && rect.top <= inputBottom + 220) score += 300;
      if (distance <= 260) score += Math.max(0, 350 - distance);
    }
    return score;
  }

  const candidates = [];
  let idx = 0;
  for (const el of Array.from(document.querySelectorAll(clickableSelector))) {
    if (!visible(el) || !enabled(el)) continue;
    const rect = el.getBoundingClientRect();
    if (!nearInput(rect)) continue;
    const text = textOf(el);
    const markerText = [
      text,
      String(el.className || ''),
      String(el.id || ''),
      el.getAttribute && el.getAttribute('role') || '',
      el.getAttribute && el.getAttribute('title') || '',
      el.getAttribute && el.getAttribute('aria-label') || ''
    ].join(' ');
    if (!sendRe.test(markerText) && !/send|submit/i.test(markerText)) continue;
    const marker = `send-${idx++}`;
    el.setAttribute(mark, marker);
    candidates.push({
      marker,
      tagName: el.tagName ? el.tagName.toLowerCase() : 'unknown',
      text,
      className: String(el.className || ''),
      id: String(el.id || ''),
      role: String((el.getAttribute && el.getAttribute('role')) || ''),
      bounding_box: rectPayload(rect),
      visible: true,
      enabled: true,
      score: scoreFor(el, rect, text, markerText)
    });
  }
  return candidates.sort((a, b) => b.score - a.score).slice(0, 20);
}
"""


def _page_and_child_frames(page: Page) -> list[Any]:
    contexts: list[Any] = [page]
    frames = getattr(page, "frames", None)
    if frames:
        for frame in frames:
            if frame is not page and frame not in contexts:
                contexts.append(frame)
    return contexts


async def _mark_best_chat_input(context: Any) -> Locator | None:
    try:
        marked = await context.evaluate(
            """
            () => {
              const mark = 'data-codex-chat-input';
              document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));

              const editableSelector = [
                'textarea',
                'input:not([type="hidden"])',
                '[role="textbox"]',
                '[contenteditable]:not([contenteditable="false"])'
              ].join(',');
              const likelySelector = [
                editableSelector,
                '[class*="input"]',
                '[class*="Input"]',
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
              const promptRe = /(\u8bf7\u8f93\u5165|\u6d88\u606f|\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430|\u0432\u0432\u0435\u0434\u0438\u0442\u0435\\s+\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435)/i;
              const classRe = /(input|editor|textarea|composer|sendbox|rich|textbox|message)/i;
              const badPanelRe = /(\u8be2\u76d8\u52a9\u624b|AI\u8be2\u76d8|\u041c\u043e\u0439\\s+Aliba|\u0430\u0440\u0445\u0438\u0432|\u041c\u043e\u0439\\s+\u0437\u0430\u043a\u0430\u0437)/i;

              function visible(el) {
                if (!el || !el.getBoundingClientRect) return false;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
                const rect = el.getBoundingClientRect();
                return rect.width > 4 && rect.height > 4 && rect.bottom > 0 && rect.right > 0 && rect.top < window.innerHeight && rect.left < window.innerWidth;
              }

              function textOf(el) {
                return [
                  el.innerText,
                  el.textContent,
                  el.getAttribute && el.getAttribute('placeholder'),
                  el.getAttribute && el.getAttribute('aria-label'),
                  el.getAttribute && el.getAttribute('title')
                ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
              }

              function targetFor(el) {
                if (!el) return null;
                if (el.matches && el.matches(editableSelector)) return el;
                return el.querySelector ? el.querySelector(editableSelector) || el : el;
              }

              function classText(el) {
                return [el.className || '', el.id || '', el.getAttribute && el.getAttribute('data-spm') || ''].join(' ');
              }

              const candidates = [];
              function addCandidate(el, bonus) {
                const target = targetFor(el);
                const box = visible(target) ? target : el;
                if (!target || !visible(box)) return;
                candidates.push({ source: el, target, box, bonus });
              }

              document.querySelectorAll(likelySelector).forEach((el) => addCandidate(el, 0));
              document.querySelectorAll('body *').forEach((el) => {
                const text = textOf(el);
                if (!text || text.length > 400) return;
                if (!promptRe.test(text)) return;
                addCandidate(el, 250);
                let parent = el.parentElement;
                for (let depth = 0; parent && depth < 6; depth += 1, parent = parent.parentElement) {
                  if (classRe.test(classText(parent))) addCandidate(parent, 350 - depth * 20);
                }
              });

              let best = null;
              let bestScore = -Infinity;
              const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1000;
              for (const item of candidates) {
                const rect = item.box.getBoundingClientRect();
                const targetRect = item.target.getBoundingClientRect();
                const text = textOf(item.source);
                const targetText = textOf(item.target);
                const classes = classText(item.source) + ' ' + classText(item.target);
                let score = item.bonus;
                score += Math.min(rect.width, 900) / 10;
                score += rect.top / 4;
                if (rect.top > viewportHeight * 0.55) score += 500;
                if (rect.height >= 12 && rect.height <= 220) score += 120;
                if (rect.width >= 120 && rect.width <= 1100) score += 120;
                if (classRe.test(classes)) score += 160;
                if (item.target.matches && item.target.matches(editableSelector)) score += 700;
                if (promptRe.test(text) || promptRe.test(targetText)) score += 300;
                if (badPanelRe.test(text)) score -= 500;
                if (text.length > 1200) score -= 700;
                if (targetRect.width <= 4 || targetRect.height <= 4) score -= 300;
                if (score > bestScore) {
                  bestScore = score;
                  best = item.target;
                }
              }

              if (!best) return false;
              best.setAttribute(mark, 'true');
              if (best.scrollIntoView) best.scrollIntoView({ block: 'center', inline: 'nearest' });
              if (best.focus) best.focus();
              return true;
            }
            """
        )
        if not marked:
            return None
        locator = context.locator("[data-codex-chat-input='true']").last
        if await locator.count() == 0:
            return None
        return locator
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        return None


async def _click_best_send_button(context: Any) -> bool:
    try:
        marked = await context.evaluate(
            """
            () => {
              const mark = 'data-codex-send-button';
              document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));
              const selector = [
                'button',
                '[role="button"]',
                'input[type="button"]',
                'input[type="submit"]',
                '[class*="send"]',
                '[class*="Send"]',
                '[class*="submit"]',
                '[class*="Submit"]'
              ].join(',');
              const sendRe = /(\u53d1\u9001|send|\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c)/i;
              const exactRe = /^(\u53d1\u9001|\u53d1\u9001\u6d88\u606f|send|\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c)$/i;
              const excludeRe = /(\u94fe\u63a5|link|\u0441\u0441\u044b\u043b|\u0442\u043e\u0432\u0430\u0440|\u5546\u54c1)/i;

              function visible(el) {
                if (!el || !el.getBoundingClientRect) return false;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
                const rect = el.getBoundingClientRect();
                return rect.width > 4 && rect.height > 4 && rect.bottom > 0 && rect.right > 0 && rect.top < window.innerHeight && rect.left < window.innerWidth;
              }

              function textOf(el) {
                return [
                  el.innerText,
                  el.textContent,
                  el.value,
                  el.getAttribute && el.getAttribute('aria-label'),
                  el.getAttribute && el.getAttribute('title')
                ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
              }

              let best = null;
              let bestScore = -Infinity;
              const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 1000;
              document.querySelectorAll(selector).forEach((el) => {
                if (!visible(el)) return;
                const text = textOf(el);
                if (!sendRe.test(text)) return;
                if (excludeRe.test(text)) return;
                const rect = el.getBoundingClientRect();
                let score = rect.top;
                if (exactRe.test(text)) score += 1000;
                if (rect.top > viewportHeight * 0.55) score += 800;
                if (rect.width >= 40 && rect.width <= 260 && rect.height >= 20 && rect.height <= 80) score += 200;
                if (rect.left > window.innerWidth * 0.4) score += 100;
                if (score > bestScore) {
                  bestScore = score;
                  best = el;
                }
              });
              if (!best) return false;
              best.setAttribute(mark, 'true');
              if (best.scrollIntoView) best.scrollIntoView({ block: 'center', inline: 'nearest' });
              return true;
            }
            """
        )
        if not marked:
            return False
        button = context.locator("[data-codex-send-button='true']").last
        if await button.count() == 0:
            return False
        if not await button.is_visible(timeout=1_000):
            return False
        await button.click(timeout=3_000)
        return True
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        return False


async def _type_message_into_locator(page: Page, locator: Locator, message_text: str) -> bool:
    try:
        await locator.scroll_into_view_if_needed(timeout=1_000)
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        pass

    try:
        await locator.click(timeout=2_000)
    except (PlaywrightError, PlaywrightTimeoutError):
        return False

    if await _try_fill_locator(locator, message_text):
        return True

    keyboard = getattr(page, "keyboard", None)
    if keyboard is not None:
        try:
            await keyboard.press("Control+A")
            await keyboard.press("Backspace")
            await keyboard.insert_text(message_text)
            if _message_present_in_text(await _locator_text_value(locator), message_text):
                return True
            if _message_present_in_text(await _active_element_text_value(page), message_text):
                return True
        except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
            pass

    try:
        await locator.evaluate(
            """
            (element, text) => {
              const target = element.matches('textarea,input,[contenteditable="true"],[role="textbox"]')
                ? element
                : element.querySelector('textarea,input,[contenteditable="true"],[role="textbox"]') || element;

              if (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT') {
                target.value = text;
              } else if (target.isContentEditable || target.getAttribute('role') === 'textbox') {
                target.textContent = text;
              } else {
                target.textContent = text;
              }

              target.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
              target.dispatchEvent(new Event('change', { bubbles: true }));
            }
            """,
            message_text,
        )
        return _message_present_in_text(await _locator_text_value(locator), message_text)
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        return False


async def _try_fill_locator(locator: Locator, message_text: str) -> bool:
    try:
        await locator.fill(message_text, timeout=3_000)
    except (PlaywrightError, PlaywrightTimeoutError):
        return False
    return _message_present_in_text(await _locator_text_value(locator), message_text)


async def _confirm_message_sent_on_page(
    page: Page,
    input_locator: Locator,
    message_text: str,
) -> _SendConfirmation:
    for _ in range(6):
        await _safe_wait_for_timeout(page, 500)

        warning_text = await _find_send_validation_warning(page)
        if warning_text:
            return _SendConfirmation(False, "please_enter_text")

        current_input = await _locator_text_value(input_locator)
        if _messages_match(current_input, message_text):
            continue

        if await _message_visible_in_any_history(page, message_text):
            return _SendConfirmation(True, "message_visible_in_history")

        if current_input == "":
            return _SendConfirmation(True, "input_cleared_after_send")

        if current_input:
            return _SendConfirmation(False, "send_not_confirmed_input_changed")

    current_input = await _locator_text_value(input_locator)
    if _messages_match(current_input, message_text):
        return _SendConfirmation(False, "send_not_confirmed_input_still_contains_message")
    return _SendConfirmation(False, "send_not_confirmed")


def _validation_error_from_confirmation(reason: str | None) -> str | None:
    if "please_enter_text" in (reason or "").lower():
        return "please_enter_text"
    return None


def _editor_state_registered_after_send(
    filled_input: _FilledChatInput | Locator,
    confirmation: _SendConfirmation,
) -> bool:
    if confirmation.confirmed:
        return True
    if isinstance(filled_input, _FilledChatInput) and filled_input.editor_state_registered:
        return True
    reason = (confirmation.reason or "").lower()
    if "please_enter_text" in reason or "send_button_not_found" in reason:
        return False
    return "send_button_click_not_confirmed" in reason or "send_shortcut" in reason


async def _find_send_validation_warning(page: Page) -> str | None:
    for context in _page_and_child_frames(page):
        try:
            warning = await context.evaluate(VALIDATION_WARNING_TEXT_JS)
            if isinstance(warning, str) and PLEASE_ENTER_TEXT_RE.search(warning):
                return _clean_text(warning)
        except Exception:
            pass

        try:
            body_text = await context.locator("body").inner_text(timeout=700)
        except Exception:
            continue
        warning = _first_validation_warning_in_text(body_text)
        if warning:
            return warning
    return None


def _first_validation_warning_in_text(text: str | None) -> str | None:
    if not text:
        return None
    for line in str(text).splitlines():
        cleaned = _clean_text(line)
        if cleaned and len(cleaned) <= 200 and PLEASE_ENTER_TEXT_RE.search(cleaned):
            return cleaned
    cleaned_all = _clean_text(str(text))
    if len(cleaned_all) <= 300 and PLEASE_ENTER_TEXT_RE.search(cleaned_all):
        return cleaned_all
    return None


async def _save_editor_state_debug(
    page: Page,
    *,
    filled_input: _FilledChatInput | Locator,
    message_text: str,
    validation_error: str,
) -> str | None:
    try:
        SEND_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
        input_locator = _filled_input_locator(filled_input)
        context, _ = _filled_input_context(page, filled_input)
        wrapper_locator = filled_input.wrapper_locator if isinstance(filled_input, _FilledChatInput) else input_locator
        warning_text = await _find_send_validation_warning(page)
        payload = {
            "validation_error": validation_error,
            "message_text": message_text,
            "wrapper_selector": filled_input.wrapper_selector if isinstance(filled_input, _FilledChatInput) else None,
            "real_editable_selector": filled_input.real_editable_selector if isinstance(filled_input, _FilledChatInput) else None,
            "active_element_after_click": filled_input.active_element_after_click if isinstance(filled_input, _FilledChatInput) else None,
            "wrapper_outerHTML": await _safe_locator_outer_html(wrapper_locator),
            "real_editable_outerHTML": await _safe_locator_outer_html(input_locator),
            "activeElement_outerHTML": await _active_element_outer_html(context),
            "document_selection_text": await _document_selection_text(context),
            "visible_text_readback": await _locator_text_value(input_locator),
            "send_button_state": await _debug_send_button_state(page),
            "toast_warning_text": warning_text,
        }
        EDITOR_STATE_DEBUG_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"[1688_CHAT_INPUT] diagnostics_path={EDITOR_STATE_DEBUG_PATH}", flush=True)
        return str(EDITOR_STATE_DEBUG_PATH)
    except Exception as exc:
        logger.debug("1688_editor_state_debug_save_failed error=%s", exc)
        return None


async def _safe_locator_outer_html(locator: Any) -> str:
    try:
        outer_html = await locator.evaluate("(el) => el && el.outerHTML ? el.outerHTML : ''")
        return str(outer_html or "")[:50000]
    except Exception:
        return ""


async def _active_element_outer_html(context: Any) -> str:
    try:
        outer_html = await context.evaluate(
            "() => document.activeElement && document.activeElement.outerHTML ? document.activeElement.outerHTML : ''"
        )
        return str(outer_html or "")[:50000]
    except Exception:
        return ""


async def _document_selection_text(context: Any) -> str:
    try:
        selection_text = await context.evaluate("() => window.getSelection ? String(window.getSelection()) : ''")
        return str(selection_text or "")
    except Exception:
        return ""


async def _debug_send_button_state(page: Page) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    for context in _page_and_child_frames(page):
        try:
            state = await context.evaluate(DEBUG_SEND_BUTTON_STATE_JS)
        except Exception:
            continue
        if isinstance(state, dict) and state.get("found"):
            states.append(state)
    return states


async def _message_visible_in_any_history(page: Page, message_text: str) -> bool:
    for context in _page_and_child_frames(page):
        if await _message_visible_in_history(context, message_text):
            return True
    return False


async def _message_visible_in_history(page: Page, message_text: str) -> bool:
    normalized_target = _normalize_message_for_match(message_text)
    if not normalized_target:
        return False

    try:
        messages = await _extract_message_texts_from_page(page, limit=30)
    except Exception:
        messages = []

    if any(normalized_target in _normalize_message_for_match(message) for message in messages):
        return True

    try:
        body_text = await page.locator("body").inner_text(timeout=1_500)
    except (PlaywrightError, PlaywrightTimeoutError):
        return False

    return normalized_target in _normalize_message_for_match(body_text)


async def _locator_text_value(locator: Locator) -> str:
    try:
        input_value = getattr(locator, "input_value", None)
        if callable(input_value):
            return _clean_text(await input_value(timeout=1_000))
    except (PlaywrightError, PlaywrightTimeoutError):
        pass

    try:
        return _clean_text(await locator.inner_text(timeout=1_000))
    except (PlaywrightError, PlaywrightTimeoutError):
        return ""


async def _active_element_text_value(page: Page) -> str:
    try:
        return _clean_text(
            await page.evaluate(
                """
                () => {
                  const el = document.activeElement;
                  if (!el) return '';
                  if ('value' in el) return el.value || '';
                  return el.innerText || el.textContent || '';
                }
                """
            )
        )
    except (AttributeError, PlaywrightError, PlaywrightTimeoutError):
        return ""


async def _locator_is_visible(locator: Locator) -> bool:
    try:
        return await locator.is_visible(timeout=1_000)
    except (PlaywrightError, PlaywrightTimeoutError):
        return True


async def _safe_wait_for_timeout(page: Page, timeout_ms: int) -> None:
    try:
        await page.wait_for_timeout(timeout_ms)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass


CHAT_ENTRY_CANDIDATES_JS = """
({ mark }) => {
  const keywordRe = /(客服|联系|联系卖家|联系供应商|旺旺|阿里旺旺|咨询|洽谈|聊天|消息|Помощь|Чат|Сообщения|Поддержка|Связаться|chat|contact|supplier|seller|wangwang|\\bww\\b|service|message|\\bim\\b|air)/i;
  const directHrefRe = /(air\\.1688\\.com|im\\.1688\\.com|amos|wangwang)/i;
  const badRe = /(login|password|captcha|verify|search|cart|favorite|share|report|feedback|download|upload|登录|密码|搜索|购物车|收藏|分享|举报)/i;
  const selector = [
    'a',
    'button',
    '[role="button"]',
    'div',
    'span',
    '[href]',
    '[data-spm]',
    '[onclick]'
  ].join(',');
  const cssEscape = (value) => {
    if (window.CSS && CSS.escape) return CSS.escape(String(value));
    return String(value).replace(/[^a-zA-Z0-9_-]/g, '\\\\$&');
  };
  function selectorPath(el) {
    if (!el || !el.tagName) return 'unknown';
    const parts = [];
    let cur = el;
    for (let depth = 0; cur && cur.nodeType === 1 && depth < 7; depth += 1) {
      let part = cur.tagName.toLowerCase();
      if (cur.id) {
        part += '#' + cssEscape(cur.id);
        parts.unshift(part);
        break;
      }
      if (cur.classList && cur.classList.length) {
        part += '.' + Array.from(cur.classList).slice(0, 4).map(cssEscape).join('.');
      }
      const parent = cur.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter((item) => item.tagName === cur.tagName);
        if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
      }
      parts.unshift(part);
      cur = parent;
    }
    return parts.join('>') || 'unknown';
  }
  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 3 && rect.height > 3 && rect.bottom > 0 && rect.right > 0
      && rect.top < (window.innerHeight || document.documentElement.clientHeight || 1200)
      && rect.left < (window.innerWidth || document.documentElement.clientWidth || 1600);
  }
  function rectPayload(el) {
    const rect = el.getBoundingClientRect();
    return {
      x: rect.x,
      y: rect.y,
      left: rect.left,
      top: rect.top,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height
    };
  }
  function attr(el, name) {
    try { return el.getAttribute ? (el.getAttribute(name) || '') : ''; } catch (_) { return ''; }
  }
  function textOf(el) {
    return [
      el.innerText,
      el.textContent,
      el.value,
      attr(el, 'href'),
      attr(el, 'data-spm'),
      attr(el, 'title'),
      attr(el, 'aria-label'),
      attr(el, 'role'),
      String(el.className || ''),
      String(el.id || '')
    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
  }
  function ownText(el) {
    const values = [];
    for (const node of Array.from(el.childNodes || [])) {
      if (node.nodeType === Node.TEXT_NODE) values.push(node.textContent || '');
    }
    return values.join(' ').replace(/\\s+/g, ' ').trim();
  }
  function enabled(el) {
    return !Boolean(el.disabled)
      && !Boolean(el.readOnly)
      && attr(el, 'aria-disabled') !== 'true'
      && attr(el, 'disabled') === '';
  }
  function onclickExists(el) {
    return Boolean(el.onclick) || Boolean(attr(el, 'onclick'));
  }
  function interactive(el, style) {
    const tag = el.tagName ? el.tagName.toLowerCase() : '';
    if (tag === 'a' || tag === 'button') return true;
    if (attr(el, 'role').toLowerCase() === 'button') return true;
    if (attr(el, 'href')) return true;
    if (attr(el, 'data-spm')) return true;
    if (onclickExists(el)) return true;
    if (style && style.cursor === 'pointer') return true;
    return false;
  }
  function scoreFor(el, haystack, rect, style) {
    let score = 0;
    const tag = el.tagName ? el.tagName.toLowerCase() : '';
    const href = attr(el, 'href') || el.href || '';
    if (keywordRe.test(haystack)) score += 1000;
    if (directHrefRe.test(href)) score += 2400;
    if (directHrefRe.test(haystack)) score += 1200;
    if (/客服|联系卖家|联系供应商|旺旺|阿里旺旺/.test(haystack)) score += 900;
    if (/咨询|洽谈|聊天|消息/.test(haystack)) score += 550;
    if (/chat|contact|supplier|seller|wangwang|\\bww\\b|service|message|\\bim\\b|air/i.test(haystack)) score += 450;
    if (/Помощь|Чат|Сообщения|Поддержка|Связаться/i.test(haystack)) score += 450;
    if (tag === 'a' || tag === 'button') score += 220;
    if (attr(el, 'role').toLowerCase() === 'button') score += 180;
    if (onclickExists(el)) score += 160;
    if (style && style.cursor === 'pointer') score += 120;
    if (attr(el, 'data-spm')) score += 80;
    if (rect.top > (window.innerHeight || 900) * 0.45) score += 80;
    if (rect.width >= 16 && rect.width <= 420 && rect.height >= 12 && rect.height <= 160) score += 100;
    if (badRe.test(haystack)) score -= 900;
    return score;
  }

  document.querySelectorAll('[' + mark + ']').forEach((el) => el.removeAttribute(mark));
  const result = [];
  const seen = new Set();
  let markerIndex = 0;
  for (const el of Array.from(document.querySelectorAll(selector))) {
    if (seen.has(el)) continue;
    seen.add(el);
    let style = null;
    try { style = window.getComputedStyle(el); } catch (_) {}
    const isVisible = visible(el);
    const tag = el.tagName ? el.tagName.toLowerCase() : 'unknown';
    if (!isVisible) continue;
    if (!interactive(el, style)) continue;
    const rect = rectPayload(el);
    const textContent = (el.textContent || '').replace(/\\s+/g, ' ').trim();
    const innerText = (el.innerText || ownText(el) || '').replace(/\\s+/g, ' ').trim();
    const href = attr(el, 'href') || el.href || '';
    const dataSpm = attr(el, 'data-spm');
    const className = String(el.className || '');
    const id = String(el.id || '');
    const title = attr(el, 'title');
    const ariaLabel = attr(el, 'aria-label');
    const role = attr(el, 'role');
    const haystack = textOf(el);
    const score = scoreFor(el, haystack, rect, style);
    let reject = '';
    if (score <= 0) reject = 'no_chat_keyword_or_low_score';
    const marker = `chat-entry-${Date.now()}-${markerIndex++}`;
    try { el.setAttribute(mark, marker); } catch (_) {}
    result.push({
      marker,
      selector: selectorPath(el),
      tagName: tag,
      textContent: textContent.slice(0, 500),
      innerText: innerText.slice(0, 500),
      href,
      dataSpm,
      className: className.slice(0, 500),
      id,
      title,
      ariaLabel,
      role,
      onclick_exists: onclickExists(el),
      cursor: style ? style.cursor : '',
      bounding_box: rect,
      visible: isVisible,
      enabled: enabled(el),
      score,
      reject_reason: reject
    });
  }
  return result.sort((a, b) => b.score - a.score).slice(0, 250);
}
"""


async def _open_air_chat_from_entry_selectors(page: Page, context: Any) -> Page | None:
    product_page_url = getattr(page, "url", "") or "unknown"
    product_page_title = await _safe_page_title(page)
    print(f"[1688_CHAT_ENTRY] product_page_url={product_page_url}", flush=True)
    print(f"[1688_CHAT_ENTRY] product_page_title={product_page_title}", flush=True)

    for selector in PRODUCT_CHAT_BUTTON_SELECTORS:
        print(f"[1688_CHAT_ENTRY] trying selector={selector}")
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if not await locator.is_visible(timeout=1_500):
                continue
        except (PlaywrightError, PlaywrightTimeoutError):
            continue

        chat_page = await _click_chat_entry_and_wait_for_air(page, context, locator, selector)
        if chat_page is not None:
            return chat_page

    chat_page = await _open_air_chat_from_scanned_candidates(page, context)
    if chat_page is not None:
        return chat_page

    print("[1688_CHAT_ENTRY] click_attempt=false", flush=True)
    print("[1688_CHAT_ENTRY] popup_opened=false", flush=True)
    print("[1688_CHAT_ENTRY] air_chat_opened=false", flush=True)
    print("[1688_CHAT_ENTRY] failure_reason=no_chat_entry_candidate_opened_air_chat", flush=True)
    return None


async def _click_chat_entry_and_wait_for_air(
    page: Page,
    context: Any,
    locator: Locator,
    selector: str,
) -> Page | None:
    pages_before = {id(candidate) for candidate in getattr(context, "pages", []) or []}
    popup_page: Page | None = None
    clicked = False

    try:
        if hasattr(locator, "scroll_into_view_if_needed"):
            await locator.scroll_into_view_if_needed(timeout=2_000)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass

    try:
        expect_page = getattr(context, "expect_page", None)
        if callable(expect_page):
            try:
                async with expect_page(timeout=8_000) as popup_info:
                    await locator.click(timeout=3_000)
                    clicked = True
                popup_page = await popup_info.value
            except PlaywrightTimeoutError:
                if not clicked:
                    return None
            except (AttributeError, PlaywrightError):
                popup_page = None

        if not clicked:
            await locator.click(timeout=3_000)
            clicked = True
    except (PlaywrightError, PlaywrightTimeoutError):
        return None

    print(f"[1688_CHAT_ENTRY] clicked selector={selector}")
    chat_page, new_page_opened, current_url = await _wait_for_air_chat_after_entry_click(
        page,
        context,
        pages_before=pages_before,
        popup_page=popup_page,
        timeout_ms=8_000,
    )
    air_chat_opened = chat_page is not None
    print(f"[1688_CHAT_ENTRY] new_page_opened={str(new_page_opened).lower()}")
    print(f"[1688_CHAT_ENTRY] current_url={current_url or 'unknown'}")
    print(f"[1688_CHAT_ENTRY] air_chat_opened={str(air_chat_opened).lower()}")
    if air_chat_opened:
        print(f"[1688_CHAT_ENTRY] worked selector={selector}")
    return chat_page


async def _open_air_chat_from_scanned_candidates(page: Page, context: Any) -> Page | None:
    candidates = await _scan_chat_entry_candidates(page)
    await _save_chat_entry_diagnostics(page, candidates)
    print(f"[1688_CHAT_ENTRY] candidates_count={len(candidates)}", flush=True)
    print(
        "[1688_CHAT_ENTRY] top_candidates="
        + json.dumps([_chat_entry_candidate_log(candidate) for candidate in candidates[:8]], ensure_ascii=False),
        flush=True,
    )

    existing = _find_existing_air_chat_page(context)
    if existing is not None:
        print("[1688_CHAT_ENTRY] selected_candidate=existing_air_chat_tab", flush=True)
        print("[1688_CHAT_ENTRY] click_attempt=false", flush=True)
        print("[1688_CHAT_ENTRY] popup_opened=false", flush=True)
        print("[1688_CHAT_ENTRY] air_chat_opened=true", flush=True)
        return existing

    ranked = [candidate for candidate in candidates if float(candidate.get("score") or 0) > 0]
    for candidate in ranked[:12]:
        print(
            "[1688_CHAT_ENTRY] selected_candidate="
            + json.dumps(_chat_entry_candidate_log(candidate), ensure_ascii=False),
            flush=True,
        )

        href = str(candidate.get("href") or "")
        if _direct_chat_href(href):
            chat_page = await _open_chat_href_directly(page, context, href)
            air_chat_opened = chat_page is not None and _looks_like_air_chat_url(getattr(chat_page, "url", "") or "")
            print("[1688_CHAT_ENTRY] click_attempt=false", flush=True)
            print(f"[1688_CHAT_ENTRY] popup_opened={str(chat_page is not None).lower()}", flush=True)
            print(f"[1688_CHAT_ENTRY] air_chat_opened={str(air_chat_opened).lower()}", flush=True)
            if chat_page is not None:
                return chat_page

        marker = str(candidate.get("marker") or "")
        if not marker:
            continue

        try:
            locator = page.locator(f"[{CHAT_ENTRY_CANDIDATE_ATTR}='{marker}']").first
            if await locator.count() == 0:
                continue
        except Exception:
            continue

        print("[1688_CHAT_ENTRY] click_attempt=true", flush=True)
        chat_page = await _click_chat_entry_and_wait_for_air(page, context, locator, str(candidate.get("selector") or marker))
        if chat_page is not None:
            return chat_page

    print("[1688_CHAT_ENTRY] selected_candidate=none", flush=True)
    print("[1688_CHAT_ENTRY] failure_reason=scanned_candidates_exhausted", flush=True)
    return None


async def _scan_chat_entry_candidates(page: Page) -> list[dict[str, Any]]:
    try:
        raw = await page.evaluate(
            CHAT_ENTRY_CANDIDATES_JS,
            {"mark": CHAT_ENTRY_CANDIDATE_ATTR},
        )
    except Exception as exc:
        logger.debug("1688_chat_entry_candidate_scan_failed error=%s", exc)
        return []
    if not isinstance(raw, list):
        return []
    candidates = [candidate for candidate in raw if isinstance(candidate, dict)]
    candidates.sort(key=lambda candidate: float(candidate.get("score") or 0), reverse=True)
    return candidates


async def _save_chat_entry_diagnostics(page: Page, candidates: list[dict[str, Any]]) -> None:
    try:
        CHAT_ENTRY_DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return

    try:
        (CHAT_ENTRY_DIAGNOSTICS_DIR / "clickable_candidates.json").write_text(
            json.dumps(candidates, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception:
        pass

    try:
        await page.screenshot(path=str(CHAT_ENTRY_DIAGNOSTICS_DIR / "product_page_screenshot.png"), full_page=True)
    except Exception:
        pass

    try:
        content = await page.content()
        (CHAT_ENTRY_DIAGNOSTICS_DIR / "product_page.html").write_text(
            str(content or ""),
            encoding="utf-8",
            errors="ignore",
        )
    except Exception:
        pass

    try:
        body_text = await page.locator("body").inner_text(timeout=3_000)
        (CHAT_ENTRY_DIAGNOSTICS_DIR / "page_text_sample.txt").write_text(
            str(body_text or "")[:12000],
            encoding="utf-8",
            errors="ignore",
        )
    except Exception:
        pass


def _chat_entry_candidate_log(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "selector": candidate.get("selector"),
        "tagName": candidate.get("tagName"),
        "text": _clean_text(str(candidate.get("innerText") or candidate.get("textContent") or ""))[:100],
        "href": candidate.get("href"),
        "dataSpm": candidate.get("dataSpm"),
        "className": str(candidate.get("className") or "")[:120],
        "id": candidate.get("id"),
        "score": candidate.get("score"),
        "reject_reason": candidate.get("reject_reason"),
    }


def _direct_chat_href(href: str) -> bool:
    lowered = (href or "").lower()
    return any(marker in lowered for marker in ("air.1688.com", "im.1688.com", "amos", "wangwang"))


async def _open_chat_href_directly(page: Page, context: Any, href: str) -> Page | None:
    try:
        new_page = await context.new_page()
    except Exception:
        new_page = None

    target_page = new_page or page
    try:
        await target_page.goto(href, wait_until="domcontentloaded", timeout=20_000)
    except Exception as exc:
        logger.debug("1688_chat_entry_direct_href_failed href=%s error=%s", href, exc)
        return None

    try:
        await target_page.wait_for_load_state("domcontentloaded", timeout=5_000)
    except Exception:
        pass

    deadline = asyncio.get_running_loop().time() + 8
    while asyncio.get_running_loop().time() < deadline:
        existing = _find_existing_air_chat_page(context)
        if existing is not None:
            return existing
        current_url = getattr(target_page, "url", "") or ""
        if _looks_like_air_chat_url(current_url):
            return target_page
        await _safe_wait_for_timeout(target_page, 500)

    if _looks_like_chat_url(getattr(target_page, "url", "") or ""):
        return target_page
    return None


def _find_existing_air_chat_page(context: Any) -> Page | None:
    try:
        pages = list(getattr(context, "pages", []) or [])
    except Exception:
        return None
    for candidate in reversed(pages):
        if _looks_like_air_chat_url(getattr(candidate, "url", "") or ""):
            return candidate
    return None


async def _safe_page_title(page: Page) -> str:
    try:
        title = page.title()
        if inspect.isawaitable(title):
            title = await title
        return _clean_text(str(title or "unknown")) or "unknown"
    except Exception:
        return "unknown"


async def _wait_for_air_chat_after_entry_click(
    page: Page,
    context: Any,
    *,
    pages_before: set[int],
    popup_page: Page | None,
    timeout_ms: int,
) -> tuple[Page | None, bool, str]:
    deadline = asyncio.get_running_loop().time() + max(0, timeout_ms) / 1000
    newest_url = getattr(page, "url", "") or ""

    while True:
        pages = list(getattr(context, "pages", []) or [])
        new_pages = [candidate for candidate in pages if id(candidate) not in pages_before]

        candidates: list[Page] = []
        if popup_page is not None:
            candidates.append(popup_page)
        candidates.extend(reversed(new_pages))
        candidates.append(page)

        for candidate in candidates:
            candidate_url = getattr(candidate, "url", "") or ""
            if candidate_url:
                newest_url = candidate_url
            if _looks_like_air_chat_url(candidate_url):
                try:
                    await candidate.wait_for_load_state("domcontentloaded", timeout=5_000)
                except (PlaywrightError, PlaywrightTimeoutError):
                    pass
                return candidate, bool(new_pages or popup_page is not None), candidate_url

        if asyncio.get_running_loop().time() >= deadline:
            return None, bool(new_pages or popup_page is not None), newest_url

        await _safe_wait_for_timeout(page, 500)


async def _first_visible_locator(
    page: Page,
    selectors: tuple[str, ...],
    *,
    timeout_ms: int,
) -> Locator | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if await locator.is_visible(timeout=timeout_ms):
                return locator
        except (PlaywrightError, PlaywrightTimeoutError):
            continue
    return None


async def _first_attached_locator(page: Page, selectors: tuple[str, ...]) -> Locator | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0:
                return locator
        except PlaywrightError:
            continue
    return None


async def _selector_visible(page: Page, selectors: tuple[str, ...]) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0 and await locator.is_visible(timeout=500):
                return True
        except (PlaywrightError, PlaywrightTimeoutError):
            continue
    return False


def _looks_like_chat_url(url: str) -> bool:
    lowered = url.lower()
    return "im.1688.com" in lowered or "air.1688.com" in lowered or "amos" in lowered


def _looks_like_air_chat_url(url: str) -> bool:
    return "air.1688.com" in url.lower()


def _find_existing_chat_page(context: Any, supplier_url: str | None) -> Page | None:
    try:
        pages = list(getattr(context, "pages", []) or [])
    except Exception:
        return None

    chat_pages = [
        candidate
        for candidate in pages
        if _looks_like_chat_url(getattr(candidate, "url", "") or "")
    ]
    if not chat_pages:
        return None

    for candidate in reversed(chat_pages):
        if _chat_url_matches_supplier(getattr(candidate, "url", "") or "", supplier_url):
            return candidate

    return chat_pages[-1] if supplier_url is None else None


def _chat_url_matches_supplier(chat_url: str, supplier_url: str | None) -> bool:
    if not supplier_url:
        return True

    offer_id = _offer_id_from_url(supplier_url)
    if not offer_id:
        return True

    parsed = urlparse(chat_url)
    query = parse_qs(parsed.query)
    query_values = [value for values in query.values() for value in values]
    if offer_id in query_values:
        return True

    return offer_id in chat_url


def _offer_id_from_url(url: str | None) -> str | None:
    if not url:
        return None

    parsed = urlparse(url)
    path_match = re.search(r"/offer/(\d+)", parsed.path)
    if path_match:
        return path_match.group(1)

    query = parse_qs(parsed.query)
    for key in ("offerId", "offerid", "itemId", "itemid", "id"):
        values = query.get(key)
        if values:
            return values[0]

    return None


def _looks_like_product_page_url(url: str) -> bool:
    lowered = url.lower()
    return "detail.1688.com" in lowered and "/offer/" in lowered


def _safe_url(url: str) -> str:
    return url.split("?", maxsplit=1)[0][:200]


def _is_chat_open_failure(exc: Exception) -> bool:
    message = str(exc).lower()
    return "chat page not opened" in message or "chat button not found" in message


def _error_kind(exc: Exception) -> str:
    if isinstance(exc, (ChatInputNotFoundError, MessageComposeError)):
        return MANUAL_REQUIRED_STATUS
    if isinstance(exc, CheckpointDetectedError):
        return "captcha_or_checkpoint"
    if isinstance(exc, BrowserSessionError):
        return exc.kind
    if isinstance(exc, PlaywrightTimeoutError):
        return "timeout"
    message = str(exc).lower()
    if "input not found" in message:
        return "chat input not found"
    if MANUAL_REQUIRED_REASON.lower() in message:
        return MANUAL_REQUIRED_STATUS
    if "chat button not found" in message:
        return "chat button not found"
    if "chat button click failed" in message:
        return "chat button click failed"
    if "chat page not opened" in message:
        return "chat page not opened"
    if "send button not found" in message:
        return "send button not found"
    if "captcha" in message or "checkpoint" in message or "verification" in message:
        return "captcha"
    if "timeout" in exc.__class__.__name__.lower() or "timeout" in message:
        return "timeout"
    if isinstance(exc, RuntimeError) and message:
        return message[:200]
    return exc.__class__.__name__


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _messages_match(left: str, right: str) -> bool:
    normalized_left = _normalize_message_for_match(left)
    normalized_right = _normalize_message_for_match(right)
    return bool(normalized_left and normalized_right and normalized_left == normalized_right)


def _message_present_in_text(text: str, message: str) -> bool:
    normalized_text = _normalize_message_for_match(text)
    normalized_message = _normalize_message_for_match(message)
    return bool(normalized_text and normalized_message and normalized_message in normalized_text)


def _normalize_message_for_match(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).strip().lower()


def _contains_chinese(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result
