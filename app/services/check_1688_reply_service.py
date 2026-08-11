from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlparse

from app.browser.controller_1688 import (
    BrowserChatMessageCandidate,
    BrowserChatReadResult,
    clean_chat_message_candidate_lines,
)
from app.browser.hello_1688 import read_1688_chat_messages_with_uc
from app.db.models import NegotiationTask
from app.db.repositories import (
    get_negotiation_task,
    save_negotiation_check_context,
    save_negotiation_memory,
    save_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import NegotiationMemory, merge_negotiation_memory, parse_negotiation_memory
from app.services.negotiation_memory_service import (
    NegotiationMemoryPlan,
    build_safe_missing_fields_draft,
    disallowed_suggested_reply_fields,
    extract_negotiation_memory,
    negotiation_memory_prompt_context,
    plan_missing_negotiation_fields,
)
from app.services.negotiation_deal_brief_service import (
    build_fresh_deal_brief_view,
    classify_supplier_reply_quality,
    prefer_deterministic_supplier_meaning_ru,
    risk_notes_for_reply_quality,
)
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis, NegotiationReplyAnalyzer
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.security.sanitizer import sanitize_error, sanitize_text
from app.services.supplier_chat.translation_service import TranslationService

logger = logging.getLogger(__name__)

REPLY_CHECK_AUDIT_PATH = Path("data/diagnostics/1688_reply_check_audit.json")

FINAL_REPLY_FOUND = "reply_found"
FINAL_NO_NEW_REPLY = "no_new_reply"
FINAL_TASK_NOT_FOUND = "task_not_found"
FINAL_CHAT_URL_MISSING = "supplier_chat_url_missing"
FINAL_CHAT_URL_INVALID = "supplier_chat_url_invalid"
FINAL_CHAT_OPEN_FAILED = "chat_open_failed"
FINAL_CHAT_NOT_LOADED = "chat_not_loaded"
FINAL_CHAT_NOT_READY = "chat_not_ready"
FINAL_LOGIN_REQUIRED = "login_required"
FINAL_MANUAL_ACTION_REQUIRED = "manual_action_required"
FINAL_EXTRACTION_FAILED = "extraction_failed"
FINAL_BROWSER_PROFILE_BUSY = "browser_profile_busy"
FINAL_PLATFORM_WAIT_NOTICE = "platform_wait_notice"

PLATFORM_WAIT_NOTICE_EXPLANATION_RU = (
    "\u041f\u0440\u043e\u0434\u0430\u0432\u0435\u0446 \u0435\u0449\u0451 "
    "\u043d\u0435 \u043e\u0442\u0432\u0435\u0442\u0438\u043b \u043f\u043e "
    "\u0441\u0443\u0442\u0438. \u041f\u043b\u0430\u0442\u0444\u043e\u0440\u043c\u0430 "
    "1688 \u0443\u0432\u0435\u0434\u043e\u043c\u0438\u043b\u0430 "
    "\u043f\u0440\u043e\u0434\u0430\u0432\u0446\u0430, \u043d\u0443\u0436\u043d\u043e "
    "\u043f\u043e\u0434\u043e\u0436\u0434\u0430\u0442\u044c."
)
PLATFORM_WAIT_NOTICE_NO_DETAILS_RU = (
    "\u041d\u043e\u0432\u044b\u0445 \u0434\u0430\u043d\u043d\u044b\u0445 "
    "\u043f\u043e \u0446\u0435\u043d\u0435/\u0434\u043e\u0441\u0442\u0430\u0432\u043a\u0435 "
    "\u043f\u043e\u043a\u0430 \u043d\u0435\u0442."
)

IGNORED_MESSAGE_TYPES = {
    "system",
    "product_card",
    "shop_card",
    "product_info",
    "shop_info",
    "unread_label",
    "ai_panel",
    "notice",
}
IGNORED_TEXT_MARKERS = (
    "unread",
    "new messages",
    "ai assistant",
    "smart assistant",
    "product card",
    "shop info",
    "system notice",
    "\u672a\u8bfb",
    "\u65b0\u6d88\u606f",
    "\u7cfb\u7edf\u6d88\u606f",
    "\u667a\u80fd\u52a9\u624b",
    "\u4ea7\u54c1\u5361\u7247",
    "\u5e97\u94fa",
)
HISTORY_LOAD_MORE_TEXT_MARKERS = (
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
PLATFORM_WAIT_NOTICE_MARKERS = (
    "\u5546\u5bb6\u957f\u65f6\u95f4\u6ca1\u6709\u56de\u590d",
    "\u5e73\u53f0\u5df2\u901a\u77e5\u5546\u5bb6",
    "\u8bf7\u8010\u5fc3\u7b49\u5f85",
)
FEEDBACK_RATING_PHRASE_MARKERS = (
    "\u671f\u5f85\u60a8\u7684\u771f\u5b9e\u53cd\u9988",
    "\u771f\u5b9e\u53cd\u9988",
    "feedback",
    "rating",
    "very satisfied",
    "very dissatisfied",
)
FEEDBACK_RATING_EXACT_MARKERS = (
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
NON_CHAT_AIR_MARKERS = (
    "claim-rule",
    "protection-air",
    "/ctf-page/",
    "mainservices",
    "login",
    "passport",
    "member/modify_evolve",
)
READINESS_NO_CONTACT_TEXT_MARKERS = (
    "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba",
    "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
    "\u0412\u044b \u0435\u0449\u0451 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
)


class ReplyCheckContextSaver(Protocol):
    async def __call__(
        self,
        *,
        task_id: int,
        supplier_messages: list[dict[str, Any]],
        check_result: dict[str, Any],
        checked_at: datetime | None = None,
    ) -> bool:
        ...


class ReplyCheckAuditWriter(Protocol):
    def __call__(self, payload: dict[str, Any]) -> None:
        ...


class PendingSuggestedReplySaver(Protocol):
    async def __call__(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        suggested_reply_text: str,
        supplier_message_hash: str | None,
        supplier_reply_text: str | None = None,
        supplier_messages: list[dict[str, Any]] | None = None,
        created_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        ...


class NegotiationMemorySaver(Protocol):
    async def __call__(
        self,
        *,
        task_id: int,
        memory: NegotiationMemory | dict[str, Any] | str,
        updated_at: datetime | None = None,
    ) -> NegotiationMemory | dict[str, Any] | None:
        ...


class ReadOnlyBrowserController(Protocol):
    async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
        ...

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        ...


class UcReadOnly1688Browser:
    async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
        chat_url = _raw_text(kwargs.get("chat_url"))
        if not chat_url:
            return BrowserChatReadResult(
                success=False,
                messages=[],
                latest_supplier_messages=[],
                error="supplier_chat_url_missing",
            )
        product_url = _raw_text(kwargs.get("product_url"))
        telegram_user_id = int(kwargs.get("telegram_user_id") or 0)
        lease = await acquire_1688_browser_profile_lock(
            telegram_user_id=telegram_user_id,
            wait_seconds=0,
        )
        if not lease.acquired:
            return BrowserChatReadResult(
                success=False,
                messages=[],
                latest_supplier_messages=[],
                browser_started=False,
                chat_opened=False,
                supplier_chat_url=chat_url,
                error="browser_profile_busy",
                manual_required=True,
                user_data_dir=lease.profile_key,
                browser_profile_busy=True,
            )
        try:
            return await read_1688_chat_messages_with_uc(
                chat_url=chat_url,
                user_id=telegram_user_id,
                requested_offer_id=_offer_id_from_url(chat_url) or _offer_id_from_url(product_url),
                last_sent_message_zh=kwargs.get("last_sent_message_zh"),
                limit=int(kwargs.get("limit") or 80),
                visible_debug=kwargs.get("visible_browser"),
                close_after_read=bool(kwargs.get("close_browser_after_check", False)),
                diagnostic_task_id=int(kwargs.get("diagnostic_task_id") or 0) or None,
            )
        finally:
            lease.release()

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class Check1688ReplyOutcome:
    task_id: int
    final_result: str
    task: Any | None = None
    supplier_chat_url: str | None = None
    current_url: str | None = None
    strict_chat_url_valid: bool = False
    supplier_name: str | None = None
    offer_id: str | None = None
    original_text: str | None = None
    translation_ru: str | None = None
    summary_ru: str | None = None
    suggested_reply_zh: str | None = None
    newest_incoming_hash: str | None = None
    previous_supplier_message_hash: str | None = None
    translation_failed: bool = False
    suggested_reply_failed: bool = False
    error: str | None = None
    audit_path: str = str(REPLY_CHECK_AUDIT_PATH)
    check_context_saved: bool = False
    suggested_reply_saved: bool = False
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False
    browser_started: bool = False
    force_reanalyze: bool = False
    known_facts: dict[str, Any] = field(default_factory=dict)
    analysis_facts: dict[str, Any] = field(default_factory=dict)
    missing_fields: tuple[str, ...] = ()
    risk_notes: tuple[str, ...] = ()
    recommended_next_step_ru: str | None = None
    reasoning_summary: str | None = None
    draft_explanation_fields: tuple[str, ...] = ()
    draft_explanation_ru: str | None = None
    supplier_reply_quality: str | None = None


class Check1688ReplyService:
    def __init__(
        self,
        *,
        browser_controller: ReadOnlyBrowserController | None = None,
        analyzer: NegotiationReplyAnalyzer | None = None,
        translation_service: TranslationService | None = None,
        check_context_saver: ReplyCheckContextSaver | None = None,
        negotiation_memory_saver: NegotiationMemorySaver | None = None,
        suggested_reply_saver: PendingSuggestedReplySaver | None = None,
        audit_writer: ReplyCheckAuditWriter | None = None,
        close_after_read: bool = False,
    ) -> None:
        self._browser = browser_controller or UcReadOnly1688Browser()
        self._analyzer = analyzer or NegotiationReplyAnalyzer()
        self._translation = translation_service or TranslationService()
        self._check_context_saver = check_context_saver
        self._negotiation_memory_saver = negotiation_memory_saver
        self._suggested_reply_saver = suggested_reply_saver
        self._audit_writer = audit_writer or write_reply_check_audit
        self._close_after_read = close_after_read

    async def check_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        force_reanalyze: bool = False,
        visible_browser: bool | None = None,
        close_browser_after_check: bool = False,
    ) -> Check1688ReplyOutcome:
        checked_at = datetime.now(timezone.utc)
        audit = _base_audit(task_id=task_id, checked_at=checked_at)
        audit["force_reanalyze"] = bool(force_reanalyze)
        task = await get_negotiation_task(task_id=task_id)
        if task is None:
            audit["final_result"] = FINAL_TASK_NOT_FOUND
            self._write_audit(audit)
            return Check1688ReplyOutcome(task_id=task_id, final_result=FINAL_TASK_NOT_FOUND)

        if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            audit.update(
                {
                    "offer_id": _offer_id_for_task(task),
                    "supplier_chat_url": getattr(task, "supplier_chat_url", None),
                    "final_result": FINAL_TASK_NOT_FOUND,
                }
            )
            self._write_audit(audit)
            return Check1688ReplyOutcome(task_id=task_id, final_result=FINAL_TASK_NOT_FOUND, task=task)

        supplier_chat_url = _raw_text(getattr(task, "supplier_chat_url", None))
        offer_id = _offer_id_for_task(task)
        supplier_name = _supplier_name_for_task(task, supplier_chat_url=supplier_chat_url)
        audit.update(
            {
                "offer_id": offer_id,
                "supplier_chat_url": supplier_chat_url,
                "supplier_chat_url_raw_for_navigation": supplier_chat_url,
                "supplier_chat_url_redacted_for_display": _redact_url_for_audit(supplier_chat_url),
                "last_seen_supplier_message_hash_before": _last_seen_supplier_message_hash(task),
            }
        )
        if not supplier_chat_url:
            audit["final_result"] = FINAL_CHAT_URL_MISSING
            self._write_audit(audit)
            return Check1688ReplyOutcome(
                task_id=task_id,
                final_result=FINAL_CHAT_URL_MISSING,
                task=task,
                offer_id=offer_id,
                supplier_name=supplier_name,
            )

        invalid_chat_url_reason = _invalid_supplier_chat_url_reason(supplier_chat_url)
        if invalid_chat_url_reason:
            raw_host, raw_path = _url_host_path(supplier_chat_url)
            audit.update(
                {
                    "current_url_raw_for_validation": supplier_chat_url,
                    "current_url_raw_host": raw_host,
                    "current_url_raw_path": raw_path,
                    "final_result": FINAL_CHAT_URL_INVALID,
                    "reason": invalid_chat_url_reason,
                    "browser_started": False,
                    "navigation_started": False,
                    "raw_url_loaded": False,
                    "no_message_sent": True,
                }
            )
            self._write_audit(audit)
            return Check1688ReplyOutcome(
                task_id=task_id,
                final_result=FINAL_CHAT_URL_INVALID,
                task=task,
                supplier_chat_url=supplier_chat_url,
                current_url=supplier_chat_url,
                strict_chat_url_valid=False,
                supplier_name=supplier_name,
                offer_id=offer_id,
                error=invalid_chat_url_reason,
            )

        read_result: BrowserChatReadResult | None = None
        analysis: NegotiationReplyAnalysis | None = None
        last_sent_message_zh = getattr(task, "sent_message_zh", None)
        try:
            read_result = await self._browser.read_chat_messages(
                telegram_user_id=telegram_user_id,
                chat_url=supplier_chat_url,
                product_url=getattr(task, "product_url", None) or getattr(task, "supplier_url", None),
                last_sent_message_zh=last_sent_message_zh,
                diagnostic_task_id=task_id,
                visible_browser=visible_browser,
                close_browser_after_check=bool(close_browser_after_check or self._close_after_read),
            )
            current_url = (
                getattr(read_result, "current_url_raw_for_validation", None)
                or read_result.supplier_chat_url
                or supplier_chat_url
            )
            browser_strict_chat_url_valid = bool(getattr(read_result, "strict_chat_url_valid", False))
            strict_chat_url_valid = _is_strict_air_1688_chat_url(current_url, offer_id=offer_id) or (
                browser_strict_chat_url_valid and _is_strict_air_1688_chat_url_shape(current_url, offer_id=offer_id)
            )
            current_url_parts = _url_host_path(current_url)
            chat_iframe_found = bool(getattr(read_result, "chat_iframe_found", False))
            chat_ui_ready = bool(getattr(read_result, "chat_ui_ready", False))
            chat_opened = bool(
                read_result.chat_opened
                or (
                    (strict_chat_url_valid or browser_strict_chat_url_valid)
                    and (chat_iframe_found or chat_ui_ready)
                )
            )
            audit.update(
                {
                    "current_url": current_url,
                    "current_url_raw_for_validation": current_url,
                    "current_url_raw_host": getattr(read_result, "current_url_raw_host", None) or current_url_parts[0],
                    "current_url_raw_path": getattr(read_result, "current_url_raw_path", None) or current_url_parts[1],
                    "raw_url_loaded": bool(getattr(read_result, "raw_url_loaded", False)),
                    "navigation_started": bool(getattr(read_result, "navigation_started", False)),
                    "navigation_error": getattr(read_result, "navigation_error", None),
                    "browser_started": bool(getattr(read_result, "browser_started", False)),
                    "no_message_sent": True,
                    "strict_chat_url_valid": strict_chat_url_valid,
                    "chat_opened": chat_opened,
                    "chat_iframe_found": chat_iframe_found,
                    "chat_ui_ready": chat_ui_ready,
                    "open_wait_duration_ms": int(getattr(read_result, "open_wait_duration_ms", 0) or 0),
                    "user_data_dir": getattr(read_result, "user_data_dir", "") or "",
                    "profile_dir_lock_files": list(getattr(read_result, "profile_dir_lock_files", ()) or ()),
                    "matching_profile_process_count": int(
                        getattr(read_result, "matching_profile_process_count", 0) or 0
                    ),
                    "browser_profile_busy": bool(getattr(read_result, "browser_profile_busy", False)),
                }
            )
            if strict_chat_url_valid:
                _add_message_counts_to_audit(audit, read_result)
                _add_readiness_to_audit(audit, read_result)

            if not read_result.success and not chat_opened:
                final_result = _final_result_for_read_failure(read_result, strict_chat_url_valid=strict_chat_url_valid)
                audit["final_result"] = final_result
                if final_result == FINAL_BROWSER_PROFILE_BUSY:
                    audit["reason"] = "profile_already_open"
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=final_result,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=strict_chat_url_valid,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error=read_result.error,
                    user_data_dir=getattr(read_result, "user_data_dir", "") or "",
                    profile_dir_lock_files=tuple(getattr(read_result, "profile_dir_lock_files", ()) or ()),
                    matching_profile_process_count=int(
                        getattr(read_result, "matching_profile_process_count", 0) or 0
                    ),
                    browser_profile_busy=bool(getattr(read_result, "browser_profile_busy", False)),
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            if not strict_chat_url_valid:
                audit["final_result"] = FINAL_CHAT_OPEN_FAILED
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_CHAT_OPEN_FAILED,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=False,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error="strict_chat_url_invalid",
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            incoming_candidates = _incoming_supplier_candidates(
                read_result,
                last_sent_message_zh=last_sent_message_zh,
            )
            platform_wait_notice_candidates = _platform_wait_notice_candidates(
                read_result,
                last_sent_message_zh=last_sent_message_zh,
            )
            latest_platform_notice = platform_wait_notice_candidates[-1] if platform_wait_notice_candidates else None
            platform_notice_text = _message_text(latest_platform_notice) if latest_platform_notice else ""
            platform_notice_hash = _message_hash(platform_notice_text) if platform_notice_text else None
            previous_platform_notice_hash = _last_seen_platform_wait_notice_hash(task)
            is_new_platform_notice = bool(
                platform_notice_text
                and platform_notice_hash
                and (force_reanalyze or platform_notice_hash != previous_platform_notice_hash)
            )
            newest = incoming_candidates[-1] if incoming_candidates else None
            newest_text = _message_text(newest) if newest else ""
            supplier_reply_text = _join_message_texts(incoming_candidates)
            newest_hash = _message_hash(newest_text) if newest_text else None
            previous_hash = audit.get("last_seen_supplier_message_hash_before")
            is_new_reply = bool(newest_text and newest_hash and (force_reanalyze or newest_hash != previous_hash))
            audit.update(
                {
                    "newest_incoming_text": newest_text,
                    "newest_incoming_hash": newest_hash,
                    "incoming_candidates_count": len(incoming_candidates),
                    "read_only_supplier_message_count": len(incoming_candidates),
                    "latest_supplier_messages": [
                        text for text in (_message_text(message) for message in incoming_candidates) if text
                    ],
                    "read_only_real_supplier_message_count": len(incoming_candidates),
                    "read_only_clean_supplier_message_count": len(incoming_candidates),
                    "read_only_ignored_feedback_marker_count": _ignored_feedback_marker_count(read_result),
                    "platform_wait_notice_detected": bool(platform_wait_notice_candidates),
                    "platform_wait_notice_text": platform_notice_text,
                    "platform_wait_notice_hash": platform_notice_hash,
                    "last_seen_platform_wait_notice_hash_before": previous_platform_notice_hash,
                    "is_new_platform_wait_notice": is_new_platform_notice,
                    "read_only_platform_wait_notice_count": len(platform_wait_notice_candidates),
                    "is_new_reply": is_new_reply,
                    "force_reanalyze": bool(force_reanalyze),
                }
            )

            readiness_allows_no_new_reply = _readiness_allows_no_new_reply(read_result)
            audit.update(
                {
                    "read_only_loaded_by_central_history": _readiness_loaded_by_central_history(read_result),
                    "read_only_loaded_override_no_contact": _readiness_overrides_no_contact(read_result),
                }
            )

            reply_candidate_block_reason = (
                _reply_candidate_readiness_block_reason(read_result) if incoming_candidates else None
            )
            if reply_candidate_block_reason:
                audit["final_readiness_reason"] = reply_candidate_block_reason
                audit["reason"] = reply_candidate_block_reason
                audit["final_result"] = FINAL_CHAT_NOT_LOADED
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_CHAT_NOT_LOADED,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error=reply_candidate_block_reason,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            if not incoming_candidates and not platform_wait_notice_candidates and not readiness_allows_no_new_reply:
                final_reason = _final_readiness_reason_for_result(read_result)
                audit["final_readiness_reason"] = final_reason
                audit["final_result"] = FINAL_CHAT_NOT_LOADED
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_CHAT_NOT_LOADED,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error=final_reason or read_result.error or FINAL_CHAT_NOT_LOADED,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            if (
                not read_result.success
                and not incoming_candidates
                and not platform_wait_notice_candidates
                and not readiness_allows_no_new_reply
            ):
                final_result = _final_result_for_read_failure(read_result, strict_chat_url_valid=strict_chat_url_valid)
                audit["final_result"] = final_result
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=final_result,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error=read_result.error,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            if _readiness_lacks_selected_contact(read_result):
                final_reason = _final_readiness_reason_for_result(read_result)
                audit["final_readiness_reason"] = final_reason
                audit["final_result"] = FINAL_CHAT_NOT_LOADED
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_CHAT_NOT_LOADED,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    error=final_reason or FINAL_CHAT_NOT_LOADED,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                )

            if platform_notice_text and is_new_platform_notice and not incoming_candidates:
                translation_ru, translation_status, translation_failed = await self._translate_supplier_text(
                    platform_notice_text
                )
                if not translation_ru:
                    translation_ru = PLATFORM_WAIT_NOTICE_EXPLANATION_RU
                check_result = _check_result_payload(
                    task=task,
                    checked_at=checked_at,
                    final_result=FINAL_PLATFORM_WAIT_NOTICE,
                    read_result=read_result,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    newest_incoming_text="",
                    newest_incoming_hash=None,
                    last_seen_supplier_message_hash=previous_hash,
                    analysis=None,
                    translation_ru=translation_ru,
                    translation_status=translation_status,
                    suggested_reply_status="not_run",
                    force_reanalyze=force_reanalyze,
                )
                check_result.update(
                    {
                        "platform_wait_notice_detected": True,
                        "platform_wait_notice_text": platform_notice_text,
                        "platform_wait_notice_hash": platform_notice_hash,
                        "platform_wait_notice_translation_ru": translation_ru,
                        "last_seen_platform_wait_notice_hash": platform_notice_hash,
                        "useful_supplier_details_received": False,
                    }
                )
                check_context_saved = await self._save_reply_check_context(
                    task=task,
                    task_id=task_id,
                    supplier_messages=_existing_supplier_messages(task),
                    checked_at=checked_at,
                    check_result=check_result,
                )
                audit.update(
                    {
                        "translation_status": translation_status,
                        "suggested_reply_status": "not_run",
                        "suggested_reply_saved": False,
                        "useful_supplier_details_received": False,
                        "final_result": FINAL_PLATFORM_WAIT_NOTICE,
                    }
                )
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_PLATFORM_WAIT_NOTICE,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    original_text=platform_notice_text,
                    translation_ru=translation_ru,
                    summary_ru=(
                        f"{PLATFORM_WAIT_NOTICE_EXPLANATION_RU} {PLATFORM_WAIT_NOTICE_NO_DETAILS_RU}"
                    ),
                    newest_incoming_hash=None,
                    previous_supplier_message_hash=previous_hash,
                    translation_failed=translation_failed,
                    check_context_saved=check_context_saved,
                    suggested_reply_saved=False,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                    force_reanalyze=force_reanalyze,
                )

            if not is_new_reply:
                check_context_saved = await self._save_reply_check_context(
                    task=task,
                    task_id=task_id,
                    supplier_messages=_supplier_messages_payload(incoming_candidates) or _existing_supplier_messages(task),
                    checked_at=checked_at,
                    check_result=_check_result_payload(
                        task=task,
                        checked_at=checked_at,
                        final_result=FINAL_NO_NEW_REPLY,
                        read_result=read_result,
                        current_url=current_url,
                        strict_chat_url_valid=strict_chat_url_valid,
                        newest_incoming_text=newest_text,
                        newest_incoming_hash=newest_hash,
                        last_seen_supplier_message_hash=previous_hash,
                        analysis=None,
                        translation_ru=None,
                        translation_status="not_run",
                        suggested_reply_status="not_run",
                        force_reanalyze=force_reanalyze,
                    ),
                )
                audit["final_result"] = FINAL_NO_NEW_REPLY
                self._write_audit(audit)
                return Check1688ReplyOutcome(
                    task_id=task_id,
                    final_result=FINAL_NO_NEW_REPLY,
                    task=task,
                    supplier_chat_url=supplier_chat_url,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    supplier_name=supplier_name,
                    offer_id=offer_id,
                    original_text=supplier_reply_text or None,
                    newest_incoming_hash=newest_hash,
                    previous_supplier_message_hash=previous_hash,
                    check_context_saved=check_context_saved,
                    browser_started=bool(getattr(read_result, "browser_started", False)),
                    force_reanalyze=force_reanalyze,
                )

            translation_ru, translation_status, translation_failed = await self._translate_supplier_text(supplier_reply_text)
            preferred_translation_ru = prefer_deterministic_supplier_meaning_ru(
                supplier_reply_text,
                translation_ru,
            )
            if preferred_translation_ru != translation_ru:
                translation_ru = preferred_translation_ru
                translation_status = "deterministic_fallback"
                translation_failed = False
            previous_negotiation_memory = parse_negotiation_memory(getattr(task, "negotiation_memory_json", None))
            negotiation_memory, negotiation_memory_saved = await self._update_negotiation_memory(
                task=task,
                task_id=task_id,
                read_result=read_result,
                translation_ru=translation_ru,
                checked_at=checked_at,
            )
            memory_plan = plan_missing_negotiation_fields(negotiation_memory)
            memory_context = negotiation_memory_prompt_context(negotiation_memory)
            supplier_reply_quality = classify_supplier_reply_quality(
                supplier_reply_text,
                previous_memory=previous_negotiation_memory,
            )
            analysis, suggested_reply_status, suggested_reply_failed = await self._analyze_supplier_reply(
                task=task,
                supplier_messages=incoming_candidates,
                negotiation_memory_context=memory_context,
                missing_fields=list(memory_plan.missing_fields),
            )
            analysis, repeated_fields, memory_fallback_used = _apply_negotiation_memory_guard(
                analysis,
                memory=negotiation_memory,
                plan=memory_plan,
                force_missing_fields_draft=bool(supplier_reply_quality),
            )
            quality_risk_notes = risk_notes_for_reply_quality(supplier_reply_quality)
            if analysis is not None and quality_risk_notes:
                analysis = replace(
                    analysis,
                    risk_notes=list(dict.fromkeys([*analysis.risk_notes, *quality_risk_notes])),
                )
            if memory_fallback_used:
                suggested_reply_status = "memory_fallback"
                suggested_reply_failed = False
            fresh_deal_brief = build_fresh_deal_brief_view(
                task_id=task_id,
                supplier_reply_text=supplier_reply_text,
                negotiation_memory=negotiation_memory,
                translation_ru=translation_ru,
                summary_ru=analysis.supplier_reply_summary_ru if analysis is not None else None,
                analysis_facts=analysis.extracted_facts if analysis is not None else None,
                missing_fields=memory_plan.missing_fields,
                risk_notes=analysis.risk_notes if analysis is not None else quality_risk_notes,
                reasoning_summary=analysis.reasoning_summary if analysis is not None else None,
                suggested_reply_zh=analysis.chinese_draft_reply if analysis is not None else None,
            )
            summary_ru = fresh_deal_brief.summary_ru or ""
            suggested_reply_zh = fresh_deal_brief.suggested_reply_zh or ""
            draft_explanation_fields = fresh_deal_brief.draft_explanation_fields
            draft_explanation_ru = fresh_deal_brief.draft_explanation_ru
            if analysis is not None:
                analysis = replace(
                    analysis,
                    supplier_reply_summary_ru=summary_ru,
                    recommended_next_step_ru=(
                        fresh_deal_brief.recommended_next_step_ru or analysis.recommended_next_step_ru
                    ),
                    chinese_draft_reply=suggested_reply_zh,
                )
            audit.update(
                {
                    "translation_status": translation_status,
                    "suggested_reply_status": suggested_reply_status,
                    "negotiation_memory_saved": negotiation_memory_saved,
                    "negotiation_memory_known_facts": memory_context.get("known_facts", {}),
                    "negotiation_memory_missing_fields": list(memory_plan.missing_fields),
                    "negotiation_memory_repeated_fields": list(repeated_fields),
                    "negotiation_memory_fallback_used": memory_fallback_used,
                    "supplier_reply_quality": supplier_reply_quality,
                    "final_result": FINAL_REPLY_FOUND,
                }
            )
            supplier_messages_payload = _supplier_messages_payload(incoming_candidates)
            check_context_saved = await self._save_reply_check_context(
                task=task,
                task_id=task_id,
                supplier_messages=supplier_messages_payload,
                checked_at=checked_at,
                check_result=_check_result_payload(
                    task=task,
                    checked_at=checked_at,
                    final_result=FINAL_REPLY_FOUND,
                    read_result=read_result,
                    current_url=current_url,
                    strict_chat_url_valid=True,
                    newest_incoming_text=newest_text,
                    newest_incoming_hash=newest_hash,
                    last_seen_supplier_message_hash=newest_hash,
                    analysis=analysis,
                    translation_ru=translation_ru,
                    translation_status=translation_status,
                    suggested_reply_status=suggested_reply_status,
                    force_reanalyze=force_reanalyze,
                    negotiation_memory_context=memory_context,
                    missing_fields=list(memory_plan.missing_fields),
                    repeated_fields=list(repeated_fields),
                    memory_fallback_used=memory_fallback_used,
                    supplier_reply_quality=supplier_reply_quality,
                    draft_explanation_ru=draft_explanation_ru,
                    risk_notes=list(quality_risk_notes),
                ),
            )
            suggested_reply_saved = False
            if suggested_reply_zh:
                suggested_reply_saved = await self._save_pending_suggested_reply(
                    task=task,
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    suggested_reply_text=suggested_reply_zh,
                    supplier_message_hash=newest_hash,
                    supplier_reply_text=supplier_reply_text,
                    supplier_messages=supplier_messages_payload,
                    checked_at=checked_at,
                )
            audit["suggested_reply_saved"] = suggested_reply_saved
            self._write_audit(audit)
            return Check1688ReplyOutcome(
                task_id=task_id,
                final_result=FINAL_REPLY_FOUND,
                task=task,
                supplier_chat_url=supplier_chat_url,
                current_url=current_url,
                strict_chat_url_valid=True,
                supplier_name=supplier_name,
                offer_id=offer_id,
                original_text=supplier_reply_text,
                translation_ru=translation_ru,
                summary_ru=summary_ru,
                suggested_reply_zh=suggested_reply_zh,
                newest_incoming_hash=newest_hash,
                previous_supplier_message_hash=previous_hash,
                translation_failed=translation_failed,
                suggested_reply_failed=suggested_reply_failed,
                check_context_saved=check_context_saved,
                suggested_reply_saved=suggested_reply_saved,
                browser_started=bool(getattr(read_result, "browser_started", False)),
                force_reanalyze=force_reanalyze,
                known_facts=fresh_deal_brief.known_facts,
                analysis_facts=fresh_deal_brief.analysis_facts,
                missing_fields=fresh_deal_brief.missing_fields,
                risk_notes=fresh_deal_brief.risk_notes,
                recommended_next_step_ru=fresh_deal_brief.recommended_next_step_ru,
                reasoning_summary=fresh_deal_brief.reasoning_summary,
                draft_explanation_fields=draft_explanation_fields,
                draft_explanation_ru=draft_explanation_ru,
                supplier_reply_quality=supplier_reply_quality,
            )
        except Exception as exc:
            error = sanitize_error(exc) or exc.__class__.__name__
            logger.warning("check_1688_reply_failed task_id=%s error=%s", task_id, error)
            final_result = FINAL_CHAT_OPEN_FAILED if read_result is None else FINAL_EXTRACTION_FAILED
            audit.update(
                {
                    "current_url": getattr(read_result, "supplier_chat_url", None) if read_result is not None else None,
                    "strict_chat_url_valid": False,
                    "chat_opened": bool(read_result and read_result.chat_opened),
                    "browser_started": bool(read_result and getattr(read_result, "browser_started", False)),
                    "no_message_sent": True,
                    "final_result": final_result,
                }
            )
            self._write_audit(audit)
            return Check1688ReplyOutcome(
                task_id=task_id,
                final_result=final_result,
                task=task,
                supplier_chat_url=supplier_chat_url,
                current_url=getattr(read_result, "supplier_chat_url", None) if read_result is not None else None,
                supplier_name=supplier_name,
                offer_id=offer_id,
                error=error,
                browser_started=bool(read_result and getattr(read_result, "browser_started", False)),
            )
        finally:
            if self._close_after_read and read_result is not None and read_result.success and not read_result.manual_required:
                try:
                    await self._browser.close_browser(telegram_user_id=telegram_user_id)
                except Exception as exc:
                    logger.info("check_1688_reply_browser_close_failed task_id=%s error=%s", task_id, sanitize_error(exc))

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        return await self._browser.close_browser(telegram_user_id=telegram_user_id)

    async def _translate_supplier_text(self, text: str) -> tuple[str, str, bool]:
        try:
            result = await self._translation.translate_supplier_message_async(text)
            translated = sanitize_text(getattr(result, "translated_text", ""), max_length=2000) or ""
            return translated, "ok", False
        except Exception as exc:
            logger.warning("check_1688_reply_translation_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)
            return "", "failed", True

    async def _analyze_supplier_reply(
        self,
        *,
        task: Any,
        supplier_messages: list[BrowserChatMessageCandidate],
        negotiation_memory_context: dict[str, Any],
        missing_fields: list[str],
    ) -> tuple[NegotiationReplyAnalysis | None, str, bool]:
        try:
            analysis = await self._analyzer.analyze(
                task=task,
                last_sent_message_zh=getattr(task, "sent_message_zh", None),
                chat_messages=supplier_messages,
                user_original_instruction=getattr(task, "conditions", None),
                negotiation_memory_context=negotiation_memory_context,
                missing_fields=missing_fields,
            )
        except Exception as exc:
            logger.warning("check_1688_reply_suggestion_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)
            return None, "failed", True
        if not analysis.chinese_draft_reply:
            return analysis, "failed", True
        return analysis, "ok", False

    async def _update_negotiation_memory(
        self,
        *,
        task: Any,
        task_id: int,
        read_result: BrowserChatReadResult,
        translation_ru: str | None,
        checked_at: datetime,
    ) -> tuple[NegotiationMemory, bool]:
        supplier_messages = _memory_message_payloads(_conversation_supplier_candidates(read_result))
        if translation_ru and supplier_messages:
            supplier_messages[-1]["translated_text"] = translation_ru
        own_messages = _memory_message_payloads(_conversation_own_candidates(read_result))
        for value in (
            getattr(task, "conditions", None),
            getattr(task, "sent_message_ru", None),
            getattr(task, "sent_message_zh", None),
        ):
            text = sanitize_text(value, max_length=1500)
            if text:
                own_messages.append({"text": text, "source": "own_message"})

        extracted = extract_negotiation_memory(
            supplier_messages,
            own_messages=own_messages,
            extracted_at=checked_at,
        )
        combined = merge_negotiation_memory(
            getattr(task, "negotiation_memory_json", None),
            extracted,
            merged_at=checked_at,
        )
        saver = self._negotiation_memory_saver
        if saver is None:
            if self._check_context_saver is not None:
                return combined, False
            if not isinstance(task, NegotiationTask):
                return combined, False
            saver = save_negotiation_memory

        try:
            saved = await saver(
                task_id=task_id,
                memory=extracted,
                updated_at=checked_at,
            )
        except Exception as exc:
            logger.warning(
                "check_1688_reply_memory_save_failed task_id=%s error=%s",
                task_id,
                sanitize_error(exc),
            )
            return combined, False
        if isinstance(saved, (NegotiationMemory, dict, str)):
            return parse_negotiation_memory(saved), True
        return combined, bool(saved)

    async def _save_reply_check_context(
        self,
        *,
        task: Any,
        task_id: int,
        supplier_messages: list[dict[str, Any]],
        check_result: dict[str, Any],
        checked_at: datetime,
    ) -> bool:
        saver = self._check_context_saver
        if saver is None:
            if not isinstance(task, NegotiationTask):
                return False
            saver = save_negotiation_check_context

        try:
            return await saver(
                task_id=task_id,
                supplier_messages=supplier_messages,
                check_result=check_result,
                checked_at=checked_at,
            )
        except Exception as exc:
            logger.warning("check_1688_reply_context_save_failed task_id=%s error=%s", task_id, sanitize_error(exc))
            return False

    async def _save_pending_suggested_reply(
        self,
        *,
        task: Any,
        task_id: int,
        telegram_user_id: int,
        suggested_reply_text: str,
        supplier_message_hash: str | None,
        supplier_reply_text: str | None,
        supplier_messages: list[dict[str, Any]],
        checked_at: datetime,
    ) -> bool:
        saver = self._suggested_reply_saver
        if saver is None:
            if not isinstance(task, NegotiationTask):
                return False
            saver = save_pending_1688_reply_suggestion

        try:
            payload = await saver(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                suggested_reply_text=suggested_reply_text,
                supplier_message_hash=supplier_message_hash,
                supplier_reply_text=supplier_reply_text,
                supplier_messages=supplier_messages,
                created_at=checked_at,
            )
        except Exception as exc:
            logger.warning("check_1688_reply_pending_suggestion_save_failed task_id=%s error=%s", task_id, sanitize_error(exc))
            return False
        return bool(payload)

    def _write_audit(self, audit: dict[str, Any]) -> None:
        audit.setdefault("translation_status", "not_run")
        audit.setdefault("suggested_reply_status", "not_run")
        audit.setdefault("suggested_reply_saved", False)
        if audit.get("final_result"):
            audit["read_only_result"] = audit.get("final_result")
        try:
            self._audit_writer(audit)
        except Exception as exc:
            logger.warning("check_1688_reply_audit_write_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)


def _apply_negotiation_memory_guard(
    analysis: NegotiationReplyAnalysis | None,
    *,
    memory: NegotiationMemory,
    plan: NegotiationMemoryPlan,
    force_missing_fields_draft: bool = False,
) -> tuple[NegotiationReplyAnalysis | None, tuple[str, ...], bool]:
    if analysis is None:
        return None, (), False
    repeated_fields = disallowed_suggested_reply_fields(
        analysis.chinese_draft_reply,
        memory=memory,
        plan=plan,
    )
    guarded_analysis = replace(analysis, missing_info=list(plan.missing_fields))
    if guarded_analysis.chinese_draft_reply and not repeated_fields and not force_missing_fields_draft:
        return guarded_analysis, (), False

    fallback_draft = build_safe_missing_fields_draft(plan)
    guarded = replace(
        guarded_analysis,
        missing_info=list(plan.missing_fields),
        reasoning_summary="Deterministic negotiation memory limited the draft to unresolved fields.",
        recommended_next_step_ru=(
            "Уточнить только оставшиеся неизвестные параметры без повторения уже полученных ответов."
        ),
        chinese_draft_reply=fallback_draft,
    )
    return guarded, repeated_fields, True


def _base_audit(*, task_id: int, checked_at: datetime) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "checked_at": checked_at.isoformat(),
        "offer_id": None,
        "supplier_chat_url": None,
        "supplier_chat_url_raw_for_navigation": None,
        "supplier_chat_url_redacted_for_display": None,
        "current_url": None,
        "current_url_raw_for_validation": None,
        "current_url_raw_host": None,
        "current_url_raw_path": None,
        "raw_url_loaded": False,
        "navigation_started": False,
        "navigation_error": None,
        "browser_started": False,
        "no_message_sent": True,
        "reason": None,
        "user_data_dir": "",
        "profile_dir_lock_files": [],
        "matching_profile_process_count": 0,
        "browser_profile_busy": False,
        "strict_chat_url_valid": False,
        "chat_opened": False,
        "chat_iframe_found": False,
        "chat_ui_ready": False,
        "open_wait_duration_ms": 0,
        "no_contact_visible": False,
        "loading_chat_visible": False,
        "reconnect_visible": False,
        "conversation_present": False,
        "current_contact_selected": False,
        "active_contact_text": "",
        "chat_history_loaded": False,
        "central_message_area_found": False,
        "final_readiness_reason": "",
        "read_only_loaded_by_central_history": False,
        "read_only_loaded_override_no_contact": False,
        "read_only_result": "",
        "force_reanalyze": False,
        "read_only_supplier_message_count": 0,
        "read_only_real_supplier_message_count": 0,
        "read_only_clean_supplier_message_count": 0,
        "read_only_own_message_count": 0,
        "read_only_ignored_feedback_marker_count": 0,
        "read_only_platform_wait_notice_count": 0,
        "message_candidates_count": 0,
        "incoming_candidates_count": 0,
        "outgoing_candidates_count": 0,
        "ignored_system_candidates_count": 0,
        "latest_supplier_messages": [],
        "newest_incoming_text": "",
        "newest_incoming_hash": None,
        "last_seen_supplier_message_hash_before": None,
        "last_seen_platform_wait_notice_hash_before": None,
        "platform_wait_notice_detected": False,
        "platform_wait_notice_text": "",
        "platform_wait_notice_hash": None,
        "is_new_platform_wait_notice": False,
        "is_new_reply": False,
        "translation_status": "not_run",
        "suggested_reply_status": "not_run",
        "suggested_reply_saved": False,
        "negotiation_memory_saved": False,
        "negotiation_memory_known_facts": {},
        "negotiation_memory_missing_fields": [],
        "negotiation_memory_repeated_fields": [],
        "negotiation_memory_fallback_used": False,
        "final_result": "",
    }


def _add_message_counts_to_audit(audit: dict[str, Any], read_result: BrowserChatReadResult) -> None:
    messages = list(read_result.messages or [])
    incoming = _incoming_supplier_candidates(read_result)
    platform_wait_notices = _platform_wait_notice_candidates(read_result)
    ignored_feedback = _ignored_feedback_marker_count(read_result)
    outgoing = [
        message
        for message in messages
        if _candidate_zone(message) == "central_chat"
        and _sender_guess(message) == "user"
        and _message_type(message) == "message"
        and _message_text(message)
    ]
    audit.update(
        {
            "message_candidates_count": len(messages),
            "incoming_candidates_count": len(incoming),
            "outgoing_candidates_count": len(outgoing),
            "ignored_system_candidates_count": max(0, len(messages) - len(incoming) - len(outgoing)),
            "read_only_supplier_message_count": len(incoming),
            "read_only_real_supplier_message_count": len(incoming),
            "read_only_clean_supplier_message_count": len(incoming),
            "read_only_own_message_count": len(outgoing),
            "read_only_ignored_feedback_marker_count": ignored_feedback,
            "read_only_platform_wait_notice_count": len(platform_wait_notices),
        }
    )


def _add_readiness_to_audit(audit: dict[str, Any], read_result: BrowserChatReadResult) -> None:
    messages = list(read_result.messages or [])
    no_contact_visible = bool(getattr(read_result, "no_contact_visible", False))
    loading_chat_visible = bool(getattr(read_result, "loading_chat_visible", False))
    reconnect_visible = bool(getattr(read_result, "reconnect_visible", False))
    conversation_present = bool(getattr(read_result, "conversation_present", False))
    current_contact_selected = bool(getattr(read_result, "current_contact_selected", False))
    chat_history_loaded = bool(getattr(read_result, "chat_history_loaded", False)) or bool(messages)
    central_message_area_found = bool(getattr(read_result, "central_message_area_found", False)) or bool(messages)
    active_contact_text = sanitize_text(getattr(read_result, "active_contact_text", ""), max_length=500) or ""
    audit.update(
        {
            "no_contact_visible": no_contact_visible,
            "loading_chat_visible": loading_chat_visible,
            "reconnect_visible": reconnect_visible,
            "conversation_present": conversation_present,
            "current_contact_selected": current_contact_selected,
            "active_contact_text": active_contact_text,
            "chat_history_loaded": chat_history_loaded,
            "central_message_area_found": central_message_area_found,
            "final_readiness_reason": _final_readiness_reason_for_result(read_result),
            "read_only_loaded_by_central_history": _readiness_loaded_by_central_history(read_result),
            "read_only_loaded_override_no_contact": _readiness_overrides_no_contact(read_result),
        }
    )


def _readiness_loaded_by_central_history(read_result: BrowserChatReadResult) -> bool:
    if _readiness_has_real_central_history(read_result):
        return True
    if bool(getattr(read_result, "loading_chat_visible", False)):
        return False
    if bool(getattr(read_result, "reconnect_visible", False)):
        return False
    messages = list(read_result.messages or [])
    return bool(getattr(read_result, "central_message_area_found", False)) or bool(
        getattr(read_result, "chat_history_loaded", False)
    ) or bool(messages)


def _readiness_overrides_no_contact(read_result: BrowserChatReadResult) -> bool:
    stale_blocker_visible = bool(getattr(read_result, "no_contact_visible", False)) or bool(
        getattr(read_result, "reconnect_visible", False)
    )
    return stale_blocker_visible and _readiness_has_real_central_history(read_result)


def _readiness_allows_no_new_reply(read_result: BrowserChatReadResult) -> bool:
    if _readiness_has_real_central_history(read_result):
        return True
    if _readiness_lacks_selected_contact(read_result):
        return False
    if _readiness_loaded_by_central_history(read_result):
        return True
    if bool(getattr(read_result, "loading_chat_visible", False)):
        return False
    if bool(getattr(read_result, "reconnect_visible", False)):
        return False
    if bool(getattr(read_result, "no_contact_visible", False)):
        return False
    browser_reason = sanitize_text(getattr(read_result, "final_readiness_reason", ""), max_length=120) or ""
    return bool(getattr(read_result, "conversation_present", False)) and browser_reason == "ready"


def _reply_candidate_readiness_block_reason(read_result: BrowserChatReadResult) -> str | None:
    if _readiness_has_real_central_history(read_result):
        return None
    if not bool(getattr(read_result, "current_contact_selected", False)):
        return "current_contact_not_selected"
    if bool(getattr(read_result, "no_contact_visible", False)):
        return "no_contact_visible"
    return None


def _readiness_lacks_selected_contact(read_result: BrowserChatReadResult) -> bool:
    if _readiness_has_real_central_history(read_result):
        return False
    if bool(getattr(read_result, "loading_chat_visible", False)):
        return False
    if bool(getattr(read_result, "reconnect_visible", False)):
        return False
    if _readiness_has_real_conversation_messages(read_result):
        return False
    return not bool(getattr(read_result, "current_contact_selected", False))


def _readiness_has_real_conversation_messages(read_result: BrowserChatReadResult) -> bool:
    if not bool(getattr(read_result, "conversation_present", False)):
        return False
    if not (
        bool(getattr(read_result, "central_message_area_found", False))
        and bool(getattr(read_result, "chat_history_loaded", False))
    ):
        return False

    for message in _clean_read_result_message_candidates(list(read_result.messages or [])):
        text = _message_text(message)
        if not text or _candidate_zone(message) != "central_chat":
            continue
        if _sender_guess(message) not in {"supplier", "user"} or _message_type(message) != "message":
            continue
        if _looks_like_ignored_text(text) or _looks_like_no_contact_ui_text(text):
            continue
        return True
    return False


def _readiness_has_real_central_history(read_result: BrowserChatReadResult) -> bool:
    raw_or_strict_url_loaded = bool(getattr(read_result, "raw_url_loaded", False)) or bool(
        getattr(read_result, "strict_chat_url_valid", False)
    )
    return (
        raw_or_strict_url_loaded
        and bool(getattr(read_result, "chat_iframe_found", False))
        and _readiness_has_real_conversation_messages(read_result)
    )


def _looks_like_no_contact_ui_text(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip().casefold()
    return any(marker.casefold() in normalized for marker in READINESS_NO_CONTACT_TEXT_MARKERS)


def _final_readiness_reason_for_result(read_result: BrowserChatReadResult) -> str:
    browser_reason = sanitize_text(getattr(read_result, "final_readiness_reason", ""), max_length=120) or ""
    if _readiness_has_real_central_history(read_result):
        return "ready"
    if bool(getattr(read_result, "loading_chat_visible", False)):
        return "loading_chat_visible"
    if bool(getattr(read_result, "reconnect_visible", False)):
        return "reconnect_visible"
    if _readiness_loaded_by_central_history(read_result):
        if _readiness_lacks_selected_contact(read_result):
            return "current_contact_not_selected"
        return "ready"
    if browser_reason and browser_reason != "ready":
        return browser_reason
    if bool(getattr(read_result, "no_contact_visible", False)):
        return "no_contact_visible"
    if _readiness_lacks_selected_contact(read_result):
        return "current_contact_not_selected"
    messages = list(read_result.messages or [])
    conversation_loaded = bool(getattr(read_result, "current_contact_selected", False)) or bool(
        getattr(read_result, "conversation_present", False)
    )
    if not conversation_loaded:
        return "conversation_not_selected"
    central_message_area_found = bool(getattr(read_result, "central_message_area_found", False)) or bool(messages)
    chat_history_loaded = bool(getattr(read_result, "chat_history_loaded", False)) or bool(messages)
    if not (central_message_area_found or chat_history_loaded):
        return "central_message_area_not_found"
    return "ready"


def _incoming_supplier_candidates(
    read_result: BrowserChatReadResult,
    *,
    last_sent_message_zh: str | None = None,
) -> list[BrowserChatMessageCandidate]:
    source = _clean_read_result_message_candidates(list(read_result.latest_supplier_messages or []))
    candidates = [message for message in source if _is_supplier_reply_candidate(message)]
    if candidates:
        return candidates
    source = _clean_read_result_message_candidates(list(read_result.messages or []))
    candidates = [message for message in source if _is_supplier_reply_candidate(message)]
    if not candidates or not last_sent_message_zh:
        return candidates
    last_own_index = _last_matching_own_message_index(source, last_sent_message_zh)
    if last_own_index is None:
        return candidates
    return [
        message
        for index, message in enumerate(source)
        if index > last_own_index and _is_supplier_reply_candidate(message)
    ]


def _conversation_supplier_candidates(read_result: BrowserChatReadResult) -> list[BrowserChatMessageCandidate]:
    source = _clean_read_result_message_candidates(list(read_result.messages or []))
    candidates = [message for message in source if _is_supplier_reply_candidate(message)]
    if candidates:
        return candidates
    source = _clean_read_result_message_candidates(list(read_result.latest_supplier_messages or []))
    return [message for message in source if _is_supplier_reply_candidate(message)]


def _conversation_own_candidates(read_result: BrowserChatReadResult) -> list[BrowserChatMessageCandidate]:
    source = _clean_read_result_message_candidates(list(read_result.messages or []))
    return [
        message
        for message in source
        if _candidate_zone(message) == "central_chat"
        and _sender_guess(message) == "user"
        and _message_type(message) == "message"
        and _message_text(message)
        and not _looks_like_ignored_text(_message_text(message))
        and not _looks_like_no_contact_ui_text(_message_text(message))
    ]


def _memory_message_payloads(messages: list[Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for message in messages:
        text = sanitize_text(_message_text(message), max_length=1000)
        if not text:
            continue
        payload.append(
            {
                "text": text,
                "timestamp": _message_value(message, "timestamp", None),
                "source": "own_message" if _sender_guess(message) == "user" else "supplier_message",
            }
        )
    return payload


def _platform_wait_notice_candidates(
    read_result: BrowserChatReadResult,
    *,
    last_sent_message_zh: str | None = None,
) -> list[BrowserChatMessageCandidate]:
    source = _clean_read_result_message_candidates(list(read_result.latest_supplier_messages or []))
    candidates = [message for message in source if _is_platform_wait_notice_candidate(message)]
    if candidates:
        return candidates
    source = _clean_read_result_message_candidates(list(read_result.messages or []))
    candidates = [message for message in source if _is_platform_wait_notice_candidate(message)]
    if not candidates or not last_sent_message_zh:
        return candidates
    last_own_index = _last_matching_own_message_index(source, last_sent_message_zh)
    if last_own_index is None:
        return candidates
    return [
        message
        for index, message in enumerate(source)
        if index > last_own_index and _is_platform_wait_notice_candidate(message)
    ]


def _clean_read_result_message_candidates(messages: list[Any]) -> list[BrowserChatMessageCandidate]:
    cleaned: list[BrowserChatMessageCandidate] = []
    for message in messages:
        if not isinstance(message, BrowserChatMessageCandidate):
            continue
        message_candidates, _ignored = clean_chat_message_candidate_lines(message)
        cleaned.extend(message_candidates)
    return cleaned


def _is_supplier_reply_candidate(message: Any) -> bool:
    text = _message_text(message)
    if not text:
        return False
    if _candidate_zone(message) != "central_chat":
        return False
    if _sender_guess(message) != "supplier":
        return False
    if _message_type(message) != "message":
        return False
    if _looks_like_ignored_text(text):
        return False
    return True


def _is_platform_wait_notice_candidate(message: Any) -> bool:
    text = _message_text(message)
    if not text:
        return False
    if _candidate_zone(message) != "central_chat":
        return False
    if _sender_guess(message) != "supplier":
        return False
    if _message_type(message) not in {"", "message", "notice"}:
        return False
    return _looks_like_platform_wait_notice_text(text)


def _looks_like_ignored_text(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip().casefold()
    if not normalized:
        return True
    if _looks_like_platform_wait_notice_text(normalized):
        return True
    if _looks_like_feedback_rating_marker(normalized):
        return True
    if _looks_like_history_load_more_marker(normalized):
        return True
    if normalized in {"unread", "new messages", "ai", "assistant", "0 / 500"}:
        return True
    return any(marker.casefold() in normalized for marker in IGNORED_TEXT_MARKERS)


def _last_matching_own_message_index(messages: list[Any], last_sent_message_zh: str) -> int | None:
    last_index: int | None = None
    normalized_sent = _normalize_message_for_match(last_sent_message_zh)
    if not normalized_sent:
        return None
    for index, message in enumerate(messages):
        text = _message_text(message)
        if _sender_guess(message) != "user" or _message_type(message) != "message":
            continue
        normalized_text = _normalize_message_for_match(text)
        if normalized_text == normalized_sent or normalized_sent in normalized_text:
            last_index = index
    return last_index


def _join_message_texts(messages: list[Any]) -> str:
    return "\n".join(text for text in (_message_text(message) for message in messages) if text)


def _looks_like_feedback_rating_marker(normalized: str) -> bool:
    normalized = re.sub(r"\s+", " ", normalized or "").strip().casefold()
    if not normalized:
        return False
    compact = re.sub(r"\s+", "", normalized)
    if any(marker in normalized or marker in compact for marker in FEEDBACK_RATING_PHRASE_MARKERS):
        return True
    stripped = normalized.strip(" .,!?:;\u3002\uff0c\uff01\uff1f\uff1a\uff1b")
    compact_stripped = re.sub(r"\s+", "", stripped)
    if stripped in FEEDBACK_RATING_EXACT_MARKERS or compact_stripped in FEEDBACK_RATING_EXACT_MARKERS:
        return True
    marker_hits = sum(
        1
        for marker in FEEDBACK_RATING_EXACT_MARKERS
        if marker in normalized or marker in compact
    )
    return marker_hits >= 2


def _ignored_feedback_marker_count(read_result: BrowserChatReadResult) -> int:
    seen: set[tuple[str, str, str]] = set()
    count = 0
    for message in list(read_result.messages or []) + list(read_result.latest_supplier_messages or []):
        text = _message_text(message)
        key = (text, str(_message_value(message, "timestamp", "")), str(_message_value(message, "dom_order", "")))
        if key in seen:
            continue
        seen.add(key)
        if text and _candidate_zone(message) == "central_chat" and _looks_like_feedback_rating_marker(text):
            count += 1
    try:
        browser_count = int(getattr(read_result, "ignored_feedback_marker_count", 0) or 0)
    except (TypeError, ValueError):
        browser_count = 0
    return max(count, browser_count)


def _looks_like_history_load_more_marker(normalized: str) -> bool:
    if any(marker in normalized for marker in HISTORY_LOAD_MORE_TEXT_MARKERS):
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


def _looks_like_platform_wait_notice_text(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text or "")
    compact = re.sub(r"\s+", "", normalized).casefold()
    if not compact:
        return False
    return any(marker.casefold() in compact for marker in PLATFORM_WAIT_NOTICE_MARKERS)


def _supplier_messages_payload(messages: list[Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for message in messages:
        text = sanitize_text(_message_text(message), max_length=1000)
        if not text:
            continue
        payload.append(
            {
                "text": text,
                "sender_guess": _sender_guess(message),
                "message_type": _message_type(message),
                "timestamp": _message_value(message, "timestamp", None),
                "candidate_zone": _message_value(message, "candidate_zone", None),
                "sender_reason": _message_value(message, "sender_reason", None),
                "message_hash": _message_hash(text),
            }
        )
    return payload


def _check_result_payload(
    *,
    task: Any,
    checked_at: datetime,
    final_result: str,
    read_result: BrowserChatReadResult,
    current_url: str,
    strict_chat_url_valid: bool,
    newest_incoming_text: str,
    newest_incoming_hash: str | None,
    last_seen_supplier_message_hash: str | None,
    analysis: NegotiationReplyAnalysis | None,
    translation_ru: str | None,
    translation_status: str,
    suggested_reply_status: str,
    force_reanalyze: bool = False,
    negotiation_memory_context: dict[str, Any] | None = None,
    missing_fields: list[str] | None = None,
    repeated_fields: list[str] | None = None,
    memory_fallback_used: bool = False,
    supplier_reply_quality: str | None = None,
    draft_explanation_ru: str | None = None,
    risk_notes: list[str] | None = None,
) -> dict[str, Any]:
    existing = _coerce_json_object(getattr(task, "last_check_result_json", None))
    payload = dict(existing)
    payload.update(
        {
            "status": final_result,
            "final_result": final_result,
            "checked_at": checked_at.isoformat(),
            "last_reply_check_at": checked_at.isoformat(),
            "supplier_chat_url": read_result.supplier_chat_url or getattr(task, "supplier_chat_url", None),
            "current_url": current_url,
            "strict_chat_url_valid": strict_chat_url_valid,
            "message_counts": {
                "own": read_result.own_messages_count,
                "supplier": read_result.supplier_messages_count,
                "system": read_result.system_messages_count,
                "product_card": read_result.product_card_messages_count,
            },
            "conversation_readiness": {
                "no_contact_visible": bool(getattr(read_result, "no_contact_visible", False)),
                "loading_chat_visible": bool(getattr(read_result, "loading_chat_visible", False)),
                "reconnect_visible": bool(getattr(read_result, "reconnect_visible", False)),
                "conversation_present": bool(getattr(read_result, "conversation_present", False)),
                "current_contact_selected": bool(getattr(read_result, "current_contact_selected", False)),
                "active_contact_text": sanitize_text(getattr(read_result, "active_contact_text", ""), max_length=500) or "",
                "chat_history_loaded": bool(getattr(read_result, "chat_history_loaded", False)) or bool(read_result.messages),
                "central_message_area_found": bool(getattr(read_result, "central_message_area_found", False)) or bool(read_result.messages),
                "final_readiness_reason": _final_readiness_reason_for_result(read_result),
            },
            "newest_incoming_text": newest_incoming_text,
            "newest_incoming_hash": newest_incoming_hash,
            "last_seen_supplier_message_hash": last_seen_supplier_message_hash,
            "last_seen_supplier_message_at": _message_seen_at(checked_at, read_result, newest_incoming_hash),
            "force_reanalyze": bool(force_reanalyze),
            "translation_ru": translation_ru,
            "translation_status": translation_status,
            "suggested_reply_status": suggested_reply_status,
            "negotiation_memory_context": negotiation_memory_context,
            "negotiation_memory_missing_fields": list(missing_fields or []),
            "negotiation_memory_repeated_fields": list(repeated_fields or []),
            "negotiation_memory_fallback_used": bool(memory_fallback_used),
            "supplier_reply_quality": supplier_reply_quality,
            "draft_explanation_ru": draft_explanation_ru,
            "risk_notes": list(risk_notes or []),
        }
    )
    if analysis is not None:
        payload.update(
            {
                "supplier_reply_summary_ru": analysis.supplier_reply_summary_ru,
                "ai_summary": analysis.supplier_reply_summary_ru,
                "extracted_facts": analysis.extracted_facts,
                "decision": analysis.decision,
                "ai_decision": analysis.decision,
                "reasoning_summary": analysis.reasoning_summary,
                "recommended_next_step_ru": analysis.recommended_next_step_ru,
                "recommended_next_step": analysis.recommended_next_step_ru,
                "chinese_draft_reply": analysis.chinese_draft_reply,
                "chinese_draft_from_check": analysis.chinese_draft_reply,
                "missing_info": analysis.missing_info,
                "risk_notes": list(dict.fromkeys([*analysis.risk_notes, *(risk_notes or [])])),
                "deal_score": analysis.deal_score,
                "confidence": analysis.confidence,
            }
        )
    return payload


def _message_seen_at(checked_at: datetime, read_result: BrowserChatReadResult, message_hash: str | None) -> str | None:
    if not message_hash:
        return None
    for message in list(read_result.latest_supplier_messages or []) + list(read_result.messages or []):
        text = _message_text(message)
        if text and _message_hash(text) == message_hash:
            timestamp = _message_value(message, "timestamp", None)
            if timestamp:
                return str(timestamp)
    return checked_at.isoformat()


def _existing_supplier_messages(task: Any) -> list[dict[str, Any]]:
    value = getattr(task, "last_supplier_messages_json", None)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _last_seen_supplier_message_hash(task: Any) -> str | None:
    context = _coerce_json_object(getattr(task, "last_check_result_json", None))
    direct = context.get("last_seen_supplier_message_hash") or context.get("newest_incoming_hash")
    if direct:
        return str(direct)
    messages = _existing_supplier_messages(task)
    for item in reversed(messages):
        text = sanitize_text(item.get("text"), max_length=1000)
        if text:
            return str(item.get("message_hash") or _message_hash(text))
    return None


def _last_seen_platform_wait_notice_hash(task: Any) -> str | None:
    context = _coerce_json_object(getattr(task, "last_check_result_json", None))
    value = context.get("last_seen_platform_wait_notice_hash") or context.get("platform_wait_notice_hash")
    return str(value) if value else None


def _message_hash(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_message_for_match(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = re.sub(r"\s+", "", normalized)
    normalized = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", normalized)
    return normalized.strip().casefold()


def _message_text(message: Any) -> str:
    return str(_message_value(message, "text", "") or "").strip()


def _sender_guess(message: Any) -> str:
    return str(_message_value(message, "sender_guess", "unknown") or "unknown").casefold()


def _message_type(message: Any) -> str:
    return str(_message_value(message, "message_type", "message") or "message").casefold()


def _candidate_zone(message: Any) -> str:
    return str(_message_value(message, "candidate_zone", "unknown") or "unknown").casefold()


def _message_value(message: Any, key: str, default: Any) -> Any:
    if isinstance(message, dict):
        return message.get(key, default)
    return getattr(message, key, default)


def _coerce_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(loaded) if isinstance(loaded, dict) else {}
    return {}


def _raw_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _url_host_path(raw_url: str | None) -> tuple[str | None, str | None]:
    if not raw_url:
        return None, None
    parsed = urlparse(raw_url)
    return parsed.hostname, parsed.path or None


def _invalid_supplier_chat_url_reason(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").casefold()
    raw_lower = raw_url.casefold()
    if host == "detail.1688.com" or "/offer/" in raw_lower:
        return "product_url"
    if not _is_strict_air_1688_chat_url(raw_url, offer_id=None):
        return "invalid_chat_url"
    return None


def _redact_url_for_audit(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    if not parsed.query:
        return raw_url
    params = parse_qs(parsed.query, keep_blank_values=True)
    safe_parts: list[str] = []
    for key, values in params.items():
        if key.casefold() == "sourcevalue":
            safe_parts.append(f"{key}=<omitted>")
            continue
        for value in values or [""]:
            safe_parts.append(f"{key}={value}")
    query = "&".join(safe_parts)
    return parsed._replace(query=query).geturl()


def _is_strict_air_1688_chat_url(raw_url: str | None, *, offer_id: str | None = None) -> bool:
    if not raw_url:
        return False
    parsed = urlparse(raw_url)
    host_path = f"{parsed.hostname or ''} {parsed.path or ''}".casefold()
    if any(marker in host_path for marker in NON_CHAT_AIR_MARKERS):
        return False
    return _is_strict_air_1688_chat_url_shape(raw_url, offer_id=offer_id)


def _is_strict_air_1688_chat_url_shape(raw_url: str | None, *, offer_id: str | None = None) -> bool:
    if not raw_url:
        return False
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").casefold() != "air.1688.com":
        return False
    path = parsed.path.casefold()
    if "def_cbu_web_im" not in path and "def_cbu_web_im_core" not in path:
        return False
    return _chat_url_matches_offer_id(raw_url, offer_id)


def _chat_url_matches_offer_id(raw_url: str | None, offer_id: str | None) -> bool:
    if not offer_id:
        return True
    if not raw_url:
        return False
    if str(offer_id) in raw_url:
        return True
    params = parse_qs(urlparse(raw_url).query)
    query_values = [value for values in params.values() for value in values]
    return any(str(offer_id) in value for value in query_values)


def _final_result_for_read_failure(read_result: BrowserChatReadResult, *, strict_chat_url_valid: bool) -> str:
    error = str(read_result.error or "")
    if error == FINAL_BROWSER_PROFILE_BUSY or bool(getattr(read_result, "browser_profile_busy", False)):
        return FINAL_BROWSER_PROFILE_BUSY
    if error in {"chat_not_ready", FINAL_CHAT_NOT_LOADED}:
        return FINAL_CHAT_NOT_LOADED
    if error == "login_required" or error == "captcha_or_checkpoint":
        return FINAL_LOGIN_REQUIRED
    if not read_result.browser_started or not read_result.chat_opened:
        return FINAL_CHAT_OPEN_FAILED
    if error in {"chat_open_timeout", "chat_open_failed"}:
        return FINAL_CHAT_OPEN_FAILED
    if read_result.manual_required:
        return FINAL_MANUAL_ACTION_REQUIRED
    if strict_chat_url_valid:
        return FINAL_EXTRACTION_FAILED
    return FINAL_CHAT_OPEN_FAILED


def _offer_id_for_task(task: Any) -> str | None:
    for value in (
        getattr(task, "product_url", None),
        getattr(task, "supplier_url", None),
        getattr(task, "supplier_chat_url", None),
    ):
        offer_id = _offer_id_from_url(value)
        if offer_id:
            return offer_id
    return None


def _offer_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        return path_match.group(1)
    params = parse_qs(parsed.query)
    for key in ("offerId", "offerid", "offer_id", "itemId", "itemid", "item_id", "id"):
        values = params.get(key)
        if values and values[0].isdigit():
            return values[0]
    source_value = _source_value_json(params)
    if source_value:
        for key in ("offerId", "offer_id", "itemId", "item_id", "id"):
            value = source_value.get(key)
            if value and str(value).isdigit():
                return str(value)
    return None


def _supplier_name_for_task(task: Any, *, supplier_chat_url: str | None) -> str | None:
    for attr in ("supplier_name", "seller_name", "shop_name"):
        value = sanitize_text(getattr(task, attr, None), max_length=200)
        if value:
            return value
    if not supplier_chat_url:
        return None
    params = parse_qs(urlparse(supplier_chat_url).query)
    source_value = _source_value_json(params)
    if source_value:
        for key in ("targetLoginId", "loginId", "sellerLoginId", "sellerNick"):
            value = sanitize_text(source_value.get(key), max_length=200)
            if value:
                return value
    for key in ("targetLoginId", "loginId", "sellerLoginId", "touid"):
        values = params.get(key)
        if values:
            value = sanitize_text(values[0], max_length=200)
            if value:
                return value
    return None


def _source_value_json(params: dict[str, list[str]]) -> dict[str, Any]:
    values = params.get("sourceValue") or params.get("sourcevalue")
    if not values:
        return {}
    try:
        loaded = json.loads(unquote(values[0]))
    except (json.JSONDecodeError, TypeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_reply_check_audit(payload: dict[str, Any]) -> None:
    REPLY_CHECK_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPLY_CHECK_AUDIT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )


check_1688_reply_service = Check1688ReplyService()
