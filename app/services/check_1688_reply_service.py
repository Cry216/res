from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlparse

from app.browser.controller_1688 import (
    BrowserChatMessageCandidate,
    BrowserChatReadResult,
    STRUCTURAL_CHAT_CANDIDATE_SOURCES,
    canonical_chat_candidate_source,
    clean_chat_message_candidate_lines,
)
from app.browser.hello_1688 import read_1688_chat_messages_with_uc
from app.core.config import ROOT_DIR, settings
from app.db.models import NegotiationTask
from app.db.repositories import (
    get_negotiation_task,
    get_pending_1688_reply_suggestion,
    save_negotiation_check_context,
    save_negotiation_memory,
    save_negotiation_message,
    save_pending_1688_reply_suggestion,
    validate_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import NegotiationMemory, merge_negotiation_memory, parse_negotiation_memory
from app.services.negotiation_deal_brief_service import (
    build_canonical_deal_brief_view,
    build_fresh_deal_brief_view,
    classify_supplier_reply_quality,
    prefer_deterministic_supplier_meaning_ru,
    risk_notes_for_reply_quality,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    CanonicalDraftGuardPlan,
    CanonicalDraftWording,
    assemble_canonical_draft_wording,
    build_negotiation_observation,
    build_canonical_draft_guard_plan,
    canonical_supplier_fact_mapping,
    canonical_untranslated_supplier_texts,
    validate_canonical_draft_contract,
    _TOPIC_ALREADY_ASKED_LINKS,
    _TOPIC_SENT_DETECTORS,
    _question_zh_texts,
)
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis, NegotiationReplyAnalyzer
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.security.sanitizer import sanitize_error, sanitize_text
from app.services.supplier_chat.translation_service import TranslationService

logger = logging.getLogger(__name__)

REPLY_CHECK_AUDIT_PATH = Path("data/diagnostics/1688_reply_check_audit.json")
READ_ONLY_CHAT_CANDIDATE_DIAGNOSTIC_TEMPLATE = "1688_read_only_chat_candidates_task_{task_id}.json"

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

_DRAFT_PREVIEW_PROVENANCE_KEY = "draft_preview"
_DRAFT_PREVIEW_KIND_EXACT = "exact_translation"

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
        source_provenance: dict[str, Any] | None = None,
        canonical_state_revision: int | None = None,
        created_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        ...


class PendingSuggestedReplyLoader(Protocol):
    async def __call__(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> tuple[Any | None, dict[str, Any] | None]:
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
    draft_preview_ru: str | None = None
    draft_preview_status: str = "not_run"
    suggested_reply_status: str = "not_run"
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
    canonical_state: NegotiationMemory | None = None
    read_only_note: str | None = None
    draft_already_sent: bool = False
    # UX-стандарт: русский перевод черновика ответа (снимок на момент создания).
    draft_message_ru: str | None = None


@dataclass(frozen=True, slots=True)
class _GuardedDraftSelection:
    """Draft-only projection selected against canonical negotiation memory."""

    persisted_analysis: NegotiationReplyAnalysis
    suggested_reply_zh: str
    suggested_reply_status: str
    suggested_reply_failed: bool
    draft_preview_ru: str | None
    draft_preview_status: str
    repeated_fields: tuple[str, ...]
    memory_fallback_used: bool
    shadow_comparison: dict[str, Any]
    draft_already_sent: bool = False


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
        pending_suggested_reply_loader: PendingSuggestedReplyLoader | None = None,
        audit_writer: ReplyCheckAuditWriter | None = None,
        brain: CanonicalNegotiationBrain | None = None,
        close_after_read: bool = False,
    ) -> None:
        self._browser = browser_controller or UcReadOnly1688Browser()
        self._analyzer = analyzer or NegotiationReplyAnalyzer()
        self._translation = translation_service or TranslationService()
        self._check_context_saver = check_context_saver
        self._negotiation_memory_saver = negotiation_memory_saver
        self._suggested_reply_saver = suggested_reply_saver
        self._uses_default_pending_suggested_reply_loader = pending_suggested_reply_loader is None
        self._pending_suggested_reply_loader = (
            pending_suggested_reply_loader or get_pending_1688_reply_suggestion
        )
        self._audit_writer = audit_writer or write_reply_check_audit
        self._brain = brain or CanonicalNegotiationBrain()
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

            readiness_supplier_candidates = _conversation_supplier_candidates(read_result)
            reply_candidate_block_reason = (
                _reply_candidate_readiness_block_reason(read_result)
                if readiness_supplier_candidates
                else None
            )
            seen_supplier_hashes = _previously_seen_supplier_hashes(task)
            unseen_candidates = _unseen_supplier_candidates(
                readiness_supplier_candidates,
                seen_supplier_hashes,
            )
            if seen_supplier_hashes:
                # Order-free new-reply rule: cross-run DOM orders are not
                # comparable, so a supplier text is new exactly when its
                # normalized hash was never accepted into canonical or checked
                # state.  List position and raw order never decide this.
                incoming_candidates = unseen_candidates
                new_reply_detection = "hash_set"
            else:
                # No canonical state yet (first check): keep the legacy
                # positional window after our last outbound message.
                incoming_candidates = _incoming_supplier_candidates(
                    read_result,
                    last_sent_message_zh=last_sent_message_zh,
                )
                new_reply_detection = "positional_fallback"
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
            audit_supplier_candidates = (
                readiness_supplier_candidates if reply_candidate_block_reason else incoming_candidates
            )
            audit_newest = audit_supplier_candidates[-1] if audit_supplier_candidates else None
            audit_newest_text = _message_text(audit_newest) if audit_newest else ""
            audit_newest_hash = _message_hash(audit_newest_text) if audit_newest_text else None
            previous_hash = audit.get("last_seen_supplier_message_hash_before")
            is_new_reply = bool(
                newest_text
                and newest_hash
                and (
                    force_reanalyze
                    or newest_hash != previous_hash
                    or bool(unseen_candidates)
                )
            )
            audit.update(
                {
                    "newest_incoming_text": audit_newest_text,
                    "newest_incoming_hash": audit_newest_hash,
                    "new_reply_detection": new_reply_detection,
                    "seen_supplier_hashes_count": len(seen_supplier_hashes),
                    "unseen_supplier_candidates_count": len(unseen_candidates),
                    "incoming_candidates_count": len(audit_supplier_candidates),
                    "read_only_supplier_message_count": len(audit_supplier_candidates),
                    "latest_supplier_messages": [
                        text for text in (_message_text(message) for message in audit_supplier_candidates) if text
                    ],
                    "read_only_real_supplier_message_count": len(audit_supplier_candidates),
                    "read_only_clean_supplier_message_count": len(audit_supplier_candidates),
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
                # A complete owner-validated snapshot is still current evidence even
                # when its newest supplier bubble was handled by an earlier check.
                # Reconcile it through the same brain before exposing a no-new result;
                # otherwise a cached legacy analysis can contradict the live history.
                # Candidate trust equals the observation trust the brain would see:
                # build_negotiation_observation copies _candidate_source_trust as is.
                has_trusted_supplier_snapshot = any(
                    _candidate_source_trust(message) == "owner_validated_conversation_snapshot"
                    for message in readiness_supplier_candidates
                )
                if has_trusted_supplier_snapshot:
                    # Accepted supplier texts without a stored translation are
                    # translated here through the same gated loop (bounded to
                    # the newest three fresh provider calls), so a reply is
                    # never left permanently invisible in the brief.
                    observations, reconcile_translation_status, reconcile_translation_failed = (
                        await self._canonical_observations_with_individual_translations(
                            task=task,
                            read_result=read_result,
                            incoming_candidates=readiness_supplier_candidates,
                            max_fresh_translation_attempts=3,
                        )
                    )
                    brain_result = self._brain.ingest(
                        task_id=task_id,
                        previous_state=getattr(task, "negotiation_memory_json", None),
                        observations=observations,
                        processed_at=checked_at,
                    )
                    negotiation_memory, negotiation_memory_saved = await self._save_canonical_negotiation_state(
                        task=task,
                        task_id=task_id,
                        state=brain_result.state,
                        checked_at=checked_at,
                    )
                    fresh_deal_brief = build_canonical_deal_brief_view(
                        state=negotiation_memory,
                        read_only_note="Сообщение поставщику не отправлялось.",
                    )
                    memory_context = _canonical_memory_context(negotiation_memory)
                    canonical_missing_fields = list(fresh_deal_brief.missing_fields)
                    analysis = _canonical_compatibility_analysis(
                        state=negotiation_memory,
                        deal_brief=fresh_deal_brief,
                    )
                    canonical_supplier_candidates = _conversation_supplier_candidates(read_result)
                    canonical_supplier_reply_text = _join_message_texts(canonical_supplier_candidates)
                    canonical_newest = canonical_supplier_candidates[-1] if canonical_supplier_candidates else None
                    canonical_newest_text = _message_text(canonical_newest) if canonical_newest else newest_text
                    canonical_newest_hash = (
                        _message_hash(canonical_newest_text) if canonical_newest_text else newest_hash
                    )
                    supplier_messages_payload = _supplier_messages_payload(canonical_supplier_candidates)
                    already_sent_texts = _sent_outbound_texts(task, negotiation_memory)
                    draft_refresh_needed = False
                    if brain_result.semantic_changed:
                        draft_selection = await self._select_guarded_draft(
                            supplier_messages=canonical_supplier_candidates,
                            negotiation_memory=negotiation_memory,
                            canonical_analysis=analysis,
                            pending=_coerce_json_object(
                                getattr(task, "pending_suggested_reply_json", None)
                            ),
                            already_sent_texts=already_sent_texts,
                        )
                    else:
                        persisted_pending = await self._load_valid_pending_suggested_reply(
                            task=task,
                            task_id=task_id,
                            telegram_user_id=telegram_user_id,
                        )
                        if persisted_pending is not None:
                            persisted_pending_text = str(
                                persisted_pending.get("suggested_reply_text") or ""
                            )
                            if _persisted_pending_linked_topic_stale(
                                persisted_pending_text, already_sent_texts
                            ):
                                # 2B-v3: the persisted pre-linkage pending asks a
                                # topic the topic-linkage already treats as sent.
                                # Recompose once through the same guarded selection
                                # as the stale-revision refresh instead of
                                # re-offering the stale draft.
                                draft_refresh_needed = True
                                draft_selection = await self._select_guarded_draft(
                                    supplier_messages=canonical_supplier_candidates,
                                    negotiation_memory=negotiation_memory,
                                    canonical_analysis=analysis,
                                    pending=_coerce_json_object(
                                        getattr(task, "pending_suggested_reply_json", None)
                                    ),
                                    already_sent_texts=already_sent_texts,
                                )
                                if (
                                    draft_selection.suggested_reply_zh
                                    == persisted_pending_text
                                ):
                                    # Recompose converged on the same text; keep the
                                    # persisted selection so the pending is not
                                    # re-saved on every check.
                                    draft_refresh_needed = False
                                    draft_selection = await self._select_persisted_pending_draft(
                                        canonical_analysis=analysis,
                                        suggested_reply_zh=persisted_pending_text,
                                        pending=persisted_pending,
                                        already_sent_texts=already_sent_texts,
                                    )
                            else:
                                draft_selection = await self._select_persisted_pending_draft(
                                    canonical_analysis=analysis,
                                    suggested_reply_zh=persisted_pending_text,
                                    pending=persisted_pending,
                                    already_sent_texts=already_sent_texts,
                                )
                        elif _pending_canonical_revision_stale(
                            task, negotiation_memory
                        ) and _canonical_pending_state_text(negotiation_memory):
                            # Owner data entry (/data) bumped the canonical revision,
                            # so the persisted draft no longer validates.  Recompose it
                            # once through the same guarded selection and re-save below.
                            draft_refresh_needed = True
                            draft_selection = await self._select_guarded_draft(
                                supplier_messages=canonical_supplier_candidates,
                                negotiation_memory=negotiation_memory,
                                canonical_analysis=analysis,
                                pending=_coerce_json_object(
                                    getattr(task, "pending_suggested_reply_json", None)
                                ),
                                already_sent_texts=already_sent_texts,
                            )
                        else:
                            draft_selection = self._no_valid_pending_draft_selection(
                                canonical_analysis=analysis,
                            )
                    suggested_reply_zh = draft_selection.suggested_reply_zh
                    draft_explanation_ru = draft_selection.draft_preview_ru
                    suggested_reply_saved = False
                    draft_message_ru = ""
                    if (brain_result.semantic_changed or draft_refresh_needed) and suggested_reply_zh:
                        suggested_reply_saved, draft_message_ru = await self._save_pending_suggested_reply(
                            task=task,
                            task_id=task_id,
                            telegram_user_id=telegram_user_id,
                            suggested_reply_text=suggested_reply_zh,
                            supplier_message_hash=canonical_newest_hash,
                            supplier_reply_text=canonical_supplier_reply_text,
                            supplier_messages=supplier_messages_payload,
                            canonical_state_revision=negotiation_memory.revision,
                            checked_at=checked_at,
                        )
                        if not suggested_reply_saved:
                            draft_selection = self._no_valid_pending_draft_selection(
                                canonical_analysis=analysis,
                            )
                            suggested_reply_zh = ""
                            draft_explanation_ru = None
                    audit.update(
                        {
                            "translation_status": "canonical_observation"
                            if fresh_deal_brief.translation_ru
                            else "unavailable",
                            "reconcile_translation_status": reconcile_translation_status,
                            "reconcile_translation_failed": reconcile_translation_failed,
                            "canonical_untranslated_supplier_count": len(
                                canonical_untranslated_supplier_texts(negotiation_memory)
                            ),
                            "suggested_reply_status": draft_selection.suggested_reply_status,
                            "draft_already_sent": draft_selection.draft_already_sent,
                            "canonical_draft_refresh": draft_refresh_needed,
                            "negotiation_memory_saved": negotiation_memory_saved,
                            "canonical_schema_version": negotiation_memory.schema_version,
                            "canonical_state_revision": negotiation_memory.revision,
                            "canonical_semantic_changed": brain_result.semantic_changed,
                            "canonical_shadow_comparison": draft_selection.shadow_comparison,
                            "negotiation_memory_known_facts": memory_context.get("known_facts", {}),
                            "negotiation_memory_missing_fields": canonical_missing_fields,
                            "negotiation_memory_repeated_fields": list(draft_selection.repeated_fields),
                            "negotiation_memory_fallback_used": draft_selection.memory_fallback_used,
                            "chinese_draft_reply": suggested_reply_zh,
                            "draft_preview_ru": draft_selection.draft_preview_ru,
                            "draft_preview_status": draft_selection.draft_preview_status,
                            "suggested_reply_saved": suggested_reply_saved,
                            "final_result": FINAL_NO_NEW_REPLY,
                        }
                    )
                    check_context_saved = await self._save_reply_check_context(
                        task=task,
                        task_id=task_id,
                        supplier_messages=supplier_messages_payload,
                        checked_at=checked_at,
                        check_result=_check_result_payload(
                            task=task,
                            checked_at=checked_at,
                            final_result=FINAL_NO_NEW_REPLY,
                            read_result=read_result,
                            current_url=current_url,
                            strict_chat_url_valid=True,
                            newest_incoming_text=canonical_newest_text,
                            newest_incoming_hash=canonical_newest_hash,
                            last_seen_supplier_message_hash=previous_hash or canonical_newest_hash,
                            analysis=draft_selection.persisted_analysis,
                            translation_ru=fresh_deal_brief.translation_ru,
                            translation_status=(
                                "canonical_observation" if fresh_deal_brief.translation_ru else "unavailable"
                            ),
                            suggested_reply_status=draft_selection.suggested_reply_status,
                            force_reanalyze=force_reanalyze,
                            negotiation_memory_context=memory_context,
                            missing_fields=canonical_missing_fields,
                            repeated_fields=list(draft_selection.repeated_fields),
                            memory_fallback_used=draft_selection.memory_fallback_used,
                            draft_explanation_ru=draft_explanation_ru,
                            draft_preview_ru=draft_selection.draft_preview_ru,
                            draft_preview_status=draft_selection.draft_preview_status,
                            risk_notes=list(fresh_deal_brief.risk_notes),
                            canonical_state=negotiation_memory,
                            shadow_comparison=draft_selection.shadow_comparison,
                        ),
                    )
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
                        original_text=canonical_supplier_reply_text or None,
                        translation_ru=fresh_deal_brief.translation_ru,
                        summary_ru=fresh_deal_brief.summary_ru,
                        suggested_reply_zh=suggested_reply_zh or None,
                        draft_preview_ru=draft_selection.draft_preview_ru,
                        draft_preview_status=draft_selection.draft_preview_status,
                        suggested_reply_status=draft_selection.suggested_reply_status,
                        newest_incoming_hash=canonical_newest_hash,
                        previous_supplier_message_hash=previous_hash,
                        suggested_reply_failed=draft_selection.suggested_reply_failed,
                        check_context_saved=check_context_saved,
                        suggested_reply_saved=suggested_reply_saved,
                        draft_message_ru=draft_message_ru or None,
                        draft_already_sent=draft_selection.draft_already_sent,
                        browser_started=bool(getattr(read_result, "browser_started", False)),
                        force_reanalyze=force_reanalyze,
                        known_facts=fresh_deal_brief.known_facts,
                        analysis_facts=fresh_deal_brief.analysis_facts,
                        missing_fields=fresh_deal_brief.missing_fields,
                        risk_notes=fresh_deal_brief.risk_notes,
                        recommended_next_step_ru=fresh_deal_brief.recommended_next_step_ru,
                        reasoning_summary=fresh_deal_brief.reasoning_summary,
                        draft_explanation_fields=fresh_deal_brief.draft_explanation_fields,
                        draft_explanation_ru=draft_explanation_ru,
                        canonical_state=negotiation_memory,
                        read_only_note="Сообщение поставщику не отправлялось.",
                    )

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

            observations, translation_status, translation_failed = (
                await self._canonical_observations_with_individual_translations(
                    task=task,
                    read_result=read_result,
                    incoming_candidates=incoming_candidates,
                )
            )
            translation_ru: str | None = None
            brain_result = self._brain.ingest(
                task_id=task_id,
                previous_state=getattr(task, "negotiation_memory_json", None),
                observations=observations,
                processed_at=checked_at,
            )
            negotiation_memory, negotiation_memory_saved = await self._save_canonical_negotiation_state(
                task=task,
                task_id=task_id,
                state=brain_result.state,
                checked_at=checked_at,
            )
            fresh_deal_brief = build_canonical_deal_brief_view(state=negotiation_memory)
            translation_ru = fresh_deal_brief.translation_ru or translation_ru
            if fresh_deal_brief.translation_ru:
                if translation_status not in {"partial_failure", "failed"}:
                    translation_status = "canonical_observation"

            memory_context = _canonical_memory_context(negotiation_memory)
            canonical_missing_fields = list(fresh_deal_brief.missing_fields)
            analysis = _canonical_compatibility_analysis(
                state=negotiation_memory,
                deal_brief=fresh_deal_brief,
            )
            already_sent_texts = _sent_outbound_texts(task, negotiation_memory)
            draft_selection = await self._select_guarded_draft(
                supplier_messages=incoming_candidates,
                negotiation_memory=negotiation_memory,
                canonical_analysis=analysis,
                pending=_coerce_json_object(
                    getattr(task, "pending_suggested_reply_json", None)
                ),
                already_sent_texts=already_sent_texts,
            )
            supplier_messages_payload = _supplier_messages_payload(incoming_candidates)
            suggested_reply_saved = False
            draft_message_ru = ""
            if draft_selection.suggested_reply_zh:
                suggested_reply_saved, draft_message_ru = await self._save_pending_suggested_reply(
                    task=task,
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    suggested_reply_text=draft_selection.suggested_reply_zh,
                    supplier_message_hash=newest_hash,
                    supplier_reply_text=supplier_reply_text,
                    supplier_messages=supplier_messages_payload,
                    canonical_state_revision=negotiation_memory.revision,
                    checked_at=checked_at,
                )
                if not suggested_reply_saved:
                    draft_selection = self._no_valid_pending_draft_selection(
                        canonical_analysis=analysis,
                    )
            suggested_reply_zh = draft_selection.suggested_reply_zh
            suggested_reply_status = draft_selection.suggested_reply_status
            suggested_reply_failed = draft_selection.suggested_reply_failed
            draft_preview_ru = draft_selection.draft_preview_ru
            draft_preview_status = draft_selection.draft_preview_status
            supplier_reply_quality = None
            quality_risk_notes = tuple(negotiation_memory.risks)
            summary_ru = fresh_deal_brief.summary_ru or ""
            draft_explanation_fields = fresh_deal_brief.draft_explanation_fields
            draft_explanation_ru = draft_preview_ru
            audit.update(
                {
                    "translation_status": translation_status,
                    "canonical_untranslated_supplier_count": len(
                        canonical_untranslated_supplier_texts(negotiation_memory)
                    ),
                    "suggested_reply_status": suggested_reply_status,
                    "draft_already_sent": draft_selection.draft_already_sent,
                    "negotiation_memory_saved": negotiation_memory_saved,
                    "canonical_schema_version": negotiation_memory.schema_version,
                    "canonical_state_revision": negotiation_memory.revision,
                    "canonical_semantic_changed": brain_result.semantic_changed,
                    "canonical_shadow_comparison": draft_selection.shadow_comparison,
                    "negotiation_memory_known_facts": memory_context.get("known_facts", {}),
                    "negotiation_memory_missing_fields": canonical_missing_fields,
                    "negotiation_memory_repeated_fields": list(draft_selection.repeated_fields),
                    "negotiation_memory_fallback_used": draft_selection.memory_fallback_used,
                    "chinese_draft_reply": suggested_reply_zh,
                    "draft_preview_ru": draft_preview_ru,
                    "draft_preview_status": draft_preview_status,
                    "supplier_reply_quality": supplier_reply_quality,
                    "final_result": FINAL_REPLY_FOUND,
                }
            )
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
                    analysis=draft_selection.persisted_analysis,
                    translation_ru=translation_ru,
                    translation_status=translation_status,
                    suggested_reply_status=suggested_reply_status,
                    force_reanalyze=force_reanalyze,
                    negotiation_memory_context=memory_context,
                    missing_fields=canonical_missing_fields,
                    repeated_fields=list(draft_selection.repeated_fields),
                    memory_fallback_used=draft_selection.memory_fallback_used,
                    supplier_reply_quality=supplier_reply_quality,
                    draft_explanation_ru=draft_explanation_ru,
                    draft_preview_ru=draft_preview_ru,
                    draft_preview_status=draft_preview_status,
                    risk_notes=list(quality_risk_notes),
                    canonical_state=negotiation_memory,
                    shadow_comparison=draft_selection.shadow_comparison,
                ),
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
                draft_preview_ru=draft_preview_ru,
                draft_preview_status=draft_preview_status,
                suggested_reply_status=suggested_reply_status,
                newest_incoming_hash=newest_hash,
                previous_supplier_message_hash=previous_hash,
                translation_failed=translation_failed,
                suggested_reply_failed=suggested_reply_failed,
                check_context_saved=check_context_saved,
                suggested_reply_saved=suggested_reply_saved,
                draft_message_ru=draft_message_ru or None,
                draft_already_sent=draft_selection.draft_already_sent,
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
                canonical_state=negotiation_memory,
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

    async def _translate_supplier_text(self, text: str, context: str | None = None) -> tuple[str, str, bool]:
        try:
            result = await self._translation.translate_supplier_message_async(text, context=context)
            translated = sanitize_text(getattr(result, "translated_text", ""), max_length=2000) or ""
            return translated, "ok", False
        except Exception as exc:
            logger.warning("check_1688_reply_translation_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)
            return "", "failed", True

    async def _select_guarded_draft(
        self,
        *,
        supplier_messages: list[BrowserChatMessageCandidate],
        negotiation_memory: NegotiationMemory,
        canonical_analysis: NegotiationReplyAnalysis,
        pending: Mapping[str, Any] | None = None,
        already_sent_texts: Sequence[str] = (),
    ) -> _GuardedDraftSelection:
        """Allow AI to change wording only after the canonical contract accepts it."""

        canonical_guard_plan = build_canonical_draft_guard_plan(
            negotiation_memory,
            already_sent_question_texts=already_sent_texts,
        )
        wording, wording_status, wording_failed = await self._rewrite_canonical_draft(
            supplier_messages=supplier_messages,
            plan=canonical_guard_plan,
        )
        contract = validate_canonical_draft_contract(
            wording,
            plan=canonical_guard_plan,
        )
        memory_fallback_used = wording is not None and not contract.is_valid

        if wording is not None and contract.is_valid:
            suggested_reply_zh = assemble_canonical_draft_wording(
                wording,
                plan=canonical_guard_plan,
            )
            suggested_reply_status = "ai_guarded"
            suggested_reply_failed = False
        else:
            suggested_reply_zh = canonical_guard_plan.fallback_draft_zh
            if wording_failed:
                suggested_reply_status = "wording_failed_canonical_fallback"
            elif wording is not None:
                suggested_reply_status = "canonical_contract_fallback"
            else:
                suggested_reply_status = "wording_unavailable_canonical_fallback"
            suggested_reply_failed = wording_failed

        if _text_matches_any_sent_outbound(suggested_reply_zh, already_sent_texts) or (
            canonical_guard_plan.sent_question_fields
            and not canonical_guard_plan.actionable_question_slots
        ):
            return self._already_sent_draft_selection(canonical_analysis=canonical_analysis)

        draft_preview_ru = _persisted_exact_draft_preview_ru(
            pending,
            suggested_reply_zh=suggested_reply_zh,
        )
        draft_preview_status = "persisted_exact" if draft_preview_ru else "semantic_only"
        return _GuardedDraftSelection(
            persisted_analysis=replace(canonical_analysis, chinese_draft_reply=suggested_reply_zh),
            suggested_reply_zh=suggested_reply_zh,
            suggested_reply_status=suggested_reply_status,
            suggested_reply_failed=suggested_reply_failed,
            draft_preview_ru=draft_preview_ru,
            draft_preview_status=draft_preview_status,
            repeated_fields=(),
            memory_fallback_used=memory_fallback_used,
            shadow_comparison={
                "status": wording_status,
                "available": wording is not None,
                "canonical_contract_valid": contract.is_valid,
                "selected_fields": list(contract.selected_fields),
                "missing_requirement_ids": list(contract.missing_requirement_ids),
                "extra_requirement_ids": list(contract.extra_requirement_ids),
                "duplicate_requirement_ids": list(contract.duplicate_requirement_ids),
                "unknown_variant_requirement_ids": list(contract.unknown_variant_requirement_ids),
                "foreign_variant_requirement_ids": list(contract.foreign_variant_requirement_ids),
            },
        )

    async def _select_persisted_pending_draft(
        self,
        *,
        canonical_analysis: NegotiationReplyAnalysis,
        suggested_reply_zh: str,
        pending: Mapping[str, Any] | None = None,
        already_sent_texts: Sequence[str] = (),
    ) -> _GuardedDraftSelection:
        """Reuse the exact sendable text when the canonical state did not change."""

        if _text_matches_any_sent_outbound(suggested_reply_zh, already_sent_texts):
            return self._already_sent_draft_selection(canonical_analysis=canonical_analysis)

        draft_preview_ru = _persisted_exact_draft_preview_ru(
            pending,
            suggested_reply_zh=suggested_reply_zh,
        )
        draft_preview_status = "persisted_exact" if draft_preview_ru else "semantic_only"
        return _GuardedDraftSelection(
            persisted_analysis=replace(canonical_analysis, chinese_draft_reply=suggested_reply_zh),
            suggested_reply_zh=suggested_reply_zh,
            suggested_reply_status="pending_reused",
            suggested_reply_failed=False,
            draft_preview_ru=draft_preview_ru,
            draft_preview_status=draft_preview_status,
            repeated_fields=(),
            memory_fallback_used=False,
            shadow_comparison={"status": "not_run", "reason": "canonical_semantics_unchanged"},
        )

    @staticmethod
    def _no_valid_pending_draft_selection(
        *,
        canonical_analysis: NegotiationReplyAnalysis,
    ) -> _GuardedDraftSelection:
        """Do not advertise an unsaved analyzer draft as the message `/send` would use."""

        return _GuardedDraftSelection(
            persisted_analysis=replace(canonical_analysis, chinese_draft_reply=""),
            suggested_reply_zh="",
            suggested_reply_status="no_valid_pending",
            suggested_reply_failed=False,
            draft_preview_ru=None,
            draft_preview_status="not_run",
            repeated_fields=(),
            memory_fallback_used=False,
            shadow_comparison={"status": "not_run", "reason": "no_valid_pending"},
        )

    @staticmethod
    def _already_sent_draft_selection(
        *,
        canonical_analysis: NegotiationReplyAnalysis,
    ) -> _GuardedDraftSelection:
        """Never offer a draft whose text equals an already-sent outbound message."""

        return _GuardedDraftSelection(
            persisted_analysis=replace(canonical_analysis, chinese_draft_reply=""),
            suggested_reply_zh="",
            suggested_reply_status="already_sent_awaiting_supplier",
            suggested_reply_failed=False,
            draft_preview_ru=None,
            draft_preview_status="not_run",
            repeated_fields=(),
            memory_fallback_used=False,
            draft_already_sent=True,
            shadow_comparison={"status": "not_run", "reason": "draft_already_sent"},
        )

    async def _canonical_observations_with_individual_translations(
        self,
        *,
        task: Any,
        read_result: BrowserChatReadResult,
        incoming_candidates: list[BrowserChatMessageCandidate],
        max_fresh_translation_attempts: int | None = None,
    ) -> tuple[list[Any], str, bool]:
        """Translate unresolved supplier originals independently and bind by identity."""

        source_scope = _canonical_observation_scope(task)
        individual_translations: dict[str, tuple[str | None, str | None, str]] = {}
        stored_translations = _stored_supplier_translation_hashes(
            getattr(task, "negotiation_memory_json", None)
        )
        # Translations accepted during this loop must be visible to later
        # candidates of the same supplier text (DOM duplicates of one bubble
        # carry different binding identities but the same content).
        fresh_translations: dict[str, tuple[str, str]] = {}
        # When bounded, only the newest supplier texts still lacking any RU get
        # a fresh provider call; older gaps stay visible through the brief
        # marker instead of silently delaying the reconcile.
        fresh_attempt_bindings = (
            _newest_translation_attempt_bindings(
                messages=incoming_candidates,
                task=task,
                translation=self._translation,
                source_scope=source_scope,
                limit=max_fresh_translation_attempts,
            )
            if max_fresh_translation_attempts is not None
            else None
        )
        attempted = 0
        accepted = 0
        failed = 0
        for message in incoming_candidates:
            if _supplier_observation_source_kind(message) == "browser_translation_fallback":
                continue
            text = sanitize_text(_message_text(message), max_length=2000) or ""
            if not text:
                continue
            binding_key = _supplier_translation_binding_key(
                message,
                source_scope=source_scope,
            )
            if not binding_key:
                continue
            text_key = _normalized_supplier_text_key(text)
            fresh_hit = fresh_translations.get(text_key)
            if fresh_hit is not None:
                individual_translations[binding_key] = (fresh_hit[0], fresh_hit[1], "accepted")
                logger.info(
                    "check_1688_reply_translation_gate source=in_loop binding=%s", binding_key
                )
                continue
            stored_translation = stored_translations.get(_message_hash(text))
            if stored_translation:
                individual_translations[binding_key] = (
                    stored_translation,
                    "stored_canonical_translation",
                    "accepted",
                )
                if text_key:
                    fresh_translations[text_key] = (
                        stored_translation,
                        "stored_canonical_translation",
                    )
                logger.info(
                    "check_1688_reply_translation_gate source=stored binding=%s", binding_key
                )
                continue
            if not _newest_supplier_text_needs_translation(
                task=task,
                incoming_candidates=[message],
                translation=self._translation,
            ):
                logger.info(
                    "check_1688_reply_translation_gate source=deterministic binding=%s",
                    binding_key,
                )
                continue
            if fresh_attempt_bindings is not None and binding_key not in fresh_attempt_bindings:
                logger.info(
                    "check_1688_reply_translation_gate source=fresh_bound binding=%s",
                    binding_key,
                )
                continue
            attempted += 1
            logger.info("check_1688_reply_translation_attempt binding=%s", binding_key)
            neighbor_lines = [
                f"Earlier supplier message: {neighbor_text}"
                for neighbor_text in (
                    sanitize_text(_message_text(other), max_length=600) or ""
                    for other in incoming_candidates
                    if other is not message
                )
                if neighbor_text
            ]
            sent_zh = sanitize_text(getattr(task, "sent_message_zh", None), max_length=600) or ""
            if sent_zh:
                neighbor_lines.insert(0, f"Our last sent Chinese message: {sent_zh}")
            neighbor_context = "\n".join(neighbor_lines)[-1200:] or None
            translated, _status, translation_failed = await self._translate_supplier_text(
                text, context=neighbor_context
            )
            usable = _usable_translation_text(translated)
            if usable:
                accepted += 1
                individual_translations[binding_key] = (
                    usable,
                    "translation_service_individual",
                    "accepted",
                )
                if text_key:
                    fresh_translations[text_key] = (
                        usable,
                        "translation_service_individual",
                    )
            else:
                failed += int(translation_failed)
                logger.warning(
                    "check_1688_reply_translation_unusable binding=%s outcome=%s reason=%s",
                    binding_key,
                    "failed" if translation_failed else "unavailable",
                    (
                        "provider_error"
                        if translation_failed
                        else _translation_unusable_reason(translated)
                    ),
                )
                individual_translations[binding_key] = (
                    None,
                    None,
                    "failed" if translation_failed else "unavailable",
                )
        if not attempted:
            logger.warning(
                "check_1688_reply_translation_skipped reason=no_accepted_supplier_text incoming_candidates=%s",
                len(incoming_candidates),
            )
        if failed and accepted:
            translation_status = "partial_failure"
        elif failed:
            translation_status = "failed"
        elif accepted:
            translation_status = "per_observation"
        elif attempted:
            translation_status = "unavailable"
        else:
            translation_status = "deterministic"
        observations = self._canonical_observations(
            task=task,
            read_result=read_result,
            incoming_candidates=incoming_candidates,
            combined_translation_ru=None,
            translation_status=translation_status,
            individual_translations=individual_translations,
        )
        return observations, translation_status, bool(failed)

    def _canonical_observations(
        self,
        *,
        task: Any,
        read_result: BrowserChatReadResult,
        incoming_candidates: list[BrowserChatMessageCandidate],
        combined_translation_ru: str | None,
        translation_status: str,
        individual_translations: Mapping[
            str, tuple[str | None, str | None, str]
        ] | None = None,
    ) -> list[Any]:
        observations: list[Any] = []
        source_scope = _canonical_observation_scope(task)
        own_candidates = _conversation_own_candidates(read_result)
        supplier_candidates = _conversation_supplier_candidates(read_result)
        target_chat_url = (
            _raw_text(getattr(task, "supplier_chat_url", None))
            or _raw_text(read_result.supplier_chat_url)
        )
        logical_positions = _trusted_conversation_logical_positions(
            read_result=read_result,
            source_scope=source_scope,
            target_chat_url=target_chat_url,
        )

        original = build_negotiation_observation(
            actor="buyer",
            origin="original_buyer_requirement",
            raw_text=getattr(task, "conditions", None),
            source_kind="task_requirements",
            source_scope=source_scope,
            source_trust="task_metadata",
        )
        if original is not None:
            observations.append(original)

        history_sent_hashes: set[str] = set()
        seen_own_logical_keys: set[str] = set()
        for message in own_candidates:
            text = sanitize_text(_message_text(message), max_length=2000)
            if not text:
                continue
            logical_message_key = _candidate_logical_message_key(
                message,
                source_scope=source_scope,
                conversation_boundary=_trusted_candidate_conversation_boundary(
                    message,
                    target_chat_url=target_chat_url,
                ),
            )
            logical_position = logical_positions.get(logical_message_key or "")
            if logical_position is not None and logical_message_key in seen_own_logical_keys:
                continue
            if logical_position is not None and logical_message_key:
                seen_own_logical_keys.add(logical_message_key)
            history_sent_hashes.add(_message_hash(text))
            observation = build_negotiation_observation(
                actor="buyer",
                origin="sent_buyer_question",
                raw_text=text,
                observed_at=_message_value(message, "timestamp", None),
                order=(
                    logical_position.order
                    if logical_position is not None
                    else _safe_int(_message_value(message, "dom_order", None))
                ),
                source_hash=_message_hash(text),
                source_kind="browser_chat_reader",
                source_scope=source_scope,
                source_trust=_candidate_source_trust(message),
                source_snapshot_id=(
                    logical_position.snapshot_id if logical_position is not None else None
                ),
                logical_message_key=logical_message_key,
            )
            if observation is not None:
                observations.append(observation)

        metadata_sent_hashes = set(history_sent_hashes)
        for value in (getattr(task, "sent_message_ru", None), getattr(task, "sent_message_zh", None)):
            text = sanitize_text(value, max_length=2000)
            if not text:
                continue
            message_hash = _message_hash(text)
            if message_hash in metadata_sent_hashes:
                continue
            metadata_sent_hashes.add(message_hash)
            observation = build_negotiation_observation(
                actor="buyer",
                origin="sent_buyer_question",
                raw_text=text,
                source_hash=message_hash,
                source_kind="task_sent_message",
                source_scope=source_scope,
                source_trust="task_metadata",
            )
            if observation is not None:
                observations.append(observation)

        incoming_hashes = {_message_hash(_message_text(message)) for message in incoming_candidates}
        newest_incoming_hash = (
            _message_hash(_message_text(incoming_candidates[-1])) if incoming_candidates else None
        )
        supplier_snapshot_ids = {
            position.snapshot_id
            for message in supplier_candidates
            if (
                position := logical_positions.get(
                    _candidate_logical_message_key(
                        message,
                        source_scope=source_scope,
                        conversation_boundary=_trusted_candidate_conversation_boundary(
                            message,
                            target_chat_url=target_chat_url,
                        ),
                    )
                    or ""
                )
            )
        }
        diagnostic_snapshot_id = (
            next(iter(supplier_snapshot_ids)) if len(supplier_snapshot_ids) == 1 else None
        )
        diagnostic_translation_evidence = _trusted_browser_translation_diagnostic_evidence(
            task_id=_safe_int(getattr(task, "task_id", None)),
            read_result=read_result,
            supplier_candidates=supplier_candidates,
            snapshot_id=diagnostic_snapshot_id,
        )
        combined_translation = _usable_translation_text(combined_translation_ru)
        bound_translations = individual_translations or {}
        supplier_observations: list[tuple[Any, Any]] = []
        for message in supplier_candidates:
            text = sanitize_text(_message_text(message), max_length=2000)
            if not text:
                continue
            message_hash = _message_hash(text)
            source_kind = _supplier_observation_source_kind(message)
            translation_parent = (
                _browser_translation_parent_observation(message, supplier_observations)
                if source_kind == "browser_translation_fallback"
                else None
            )
            logical_message_key = (
                getattr(translation_parent, "observation_id", None)
                if translation_parent is not None
                else _candidate_logical_message_key(
                    message,
                    source_scope=source_scope,
                    conversation_boundary=_trusted_candidate_conversation_boundary(
                        message,
                        target_chat_url=target_chat_url,
                    ),
                )
            )
            logical_position = logical_positions.get(logical_message_key or "")
            translation_binding_key = _supplier_translation_binding_key(
                message,
                source_scope=source_scope,
            )
            translated = ""
            translated_source: str | None = None
            translated_status: str | None = None
            try:
                deterministic = self._translation.translate_supplier_message(text)
                translated = _usable_translation_text(getattr(deterministic, "translated_text", None))
            except Exception:
                translated = ""
            if translated:
                translated_source = "translation_service_deterministic"
                translated_status = "accepted"
            elif translation_binding_key in bound_translations:
                bound_text, bound_source, bound_status = bound_translations[
                    translation_binding_key
                ]
                translated = _usable_translation_text(bound_text)
                translated_source = bound_source if translated else None
                translated_status = "accepted" if translated else bound_status
            elif (
                combined_translation
                and len(incoming_candidates) == 1
                and message_hash == newest_incoming_hash
            ):
                translated = combined_translation
                translated_source = "translation_service_single_message"
                translated_status = "accepted"
            elif message_hash in incoming_hashes:
                translated_status = "unavailable" if translation_status != "failed" else "failed"

            observation = build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=text,
                translation_ru=translated,
                translation_source=translated_source,
                translation_status=translated_status,
                observed_at=_message_value(message, "timestamp", None),
                order=(
                    logical_position.order
                    if logical_position is not None
                    else _safe_int(_message_value(message, "dom_order", None))
                ),
                source_hash=message_hash,
                source_kind=source_kind,
                source_scope=source_scope,
                source_trust=_candidate_source_trust(message),
                source_snapshot_id=(
                    logical_position.snapshot_id if logical_position is not None else None
                ),
                translation_for_observation_id=(
                    getattr(translation_parent, "observation_id", None)
                    if translation_parent is not None
                    else None
                ),
                logical_message_key=logical_message_key,
            )
            if observation is not None:
                observations.append(observation)
                supplier_observations.append((message, observation))

        supplier_observation_by_hash = {
            _message_hash(_message_text(message)): observation
            for message, observation in supplier_observations
            if _supplier_observation_source_kind(message) != "browser_translation_fallback"
        }
        for parent_hash, translated_text in diagnostic_translation_evidence:
            parent = supplier_observation_by_hash.get(parent_hash)
            if parent is None:
                continue
            observation = build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=translated_text,
                source_hash=_message_hash(translated_text),
                source_kind="browser_translation_fallback",
                source_scope=source_scope,
                source_trust="owner_validated_conversation_snapshot",
                source_snapshot_id=getattr(parent, "source_snapshot_id", None),
                # The persisted diagnostic shape intentionally does not expose the
                # reader DOM order.  The direct rejected-line parent is the
                # authority; reconciliation handles this orderless evidence
                # conservatively by exact text/hash and a unique current match.
                order=None,
                translation_for_observation_id=getattr(parent, "observation_id", None),
                logical_message_key=getattr(parent, "observation_id", None),
            )
            if observation is not None:
                observations.append(observation)
        return observations

    async def _save_canonical_negotiation_state(
        self,
        *,
        task: Any,
        task_id: int,
        state: NegotiationMemory,
        checked_at: datetime,
    ) -> tuple[NegotiationMemory, bool]:
        saver = self._negotiation_memory_saver
        if saver is None:
            if self._check_context_saver is not None or not isinstance(task, NegotiationTask):
                return state, False
            saver = save_negotiation_memory
        try:
            saved = await saver(task_id=task_id, memory=state, updated_at=checked_at)
        except Exception as exc:
            logger.warning(
                "check_1688_reply_canonical_state_save_failed task_id=%s error=%s",
                task_id,
                sanitize_error(exc),
            )
            return state, False
        if isinstance(saved, (NegotiationMemory, dict, str)):
            return parse_negotiation_memory(saved), True
        return state, bool(saved)

    async def _rewrite_canonical_draft(
        self,
        *,
        supplier_messages: list[BrowserChatMessageCandidate],
        plan: CanonicalDraftGuardPlan,
    ) -> tuple[CanonicalDraftWording | None, str, bool]:
        """Use the analyzer as a wording renderer without exposing semantic inputs."""

        rewrite = getattr(self._analyzer, "rewrite_canonical_draft", None)
        if not callable(rewrite):
            return None, "unavailable", False
        try:
            rewritten_draft = await rewrite(
                canonical_draft_zh=plan.fallback_draft_zh,
                question_slots=plan.actionable_question_slots,
                known_requirement_ids=plan.known_requirement_ids,
                deferred_requirement_ids=plan.deferred_requirement_ids,
                supplier_messages=supplier_messages,
            )
        except Exception as exc:
            logger.warning("check_1688_reply_wording_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)
            return None, "failed", True
        if not isinstance(rewritten_draft, CanonicalDraftWording):
            return None, "malformed", False
        return rewritten_draft, "ok", False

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
        canonical_state_revision: int,
        checked_at: datetime,
    ) -> bool:
        saver = self._suggested_reply_saver
        if saver is None:
            if not isinstance(task, NegotiationTask):
                return False, ""
            saver = save_pending_1688_reply_suggestion

        source_provenance = _pending_source_provenance(task)
        if not _persisted_exact_draft_preview_ru(
            {"source_provenance": source_provenance},
            suggested_reply_zh=suggested_reply_text,
        ):
            source_provenance.pop(_DRAFT_PREVIEW_PROVENANCE_KEY, None)
        save_kwargs: dict[str, Any] = {
            "task_id": task_id,
            "telegram_user_id": telegram_user_id,
            "suggested_reply_text": suggested_reply_text,
            "supplier_message_hash": supplier_message_hash,
            "supplier_reply_text": supplier_reply_text,
            "supplier_messages": supplier_messages,
            "canonical_state_revision": canonical_state_revision,
            "created_at": checked_at,
        }
        if source_provenance:
            save_kwargs["source_provenance"] = source_provenance
        try:
            payload = await saver(**save_kwargs)
        except Exception as exc:
            logger.warning("check_1688_reply_pending_suggestion_save_failed task_id=%s error=%s", task_id, sanitize_error(exc))
            return False, ""
        if not payload:
            return False, ""
        draft_message_ru = await self._translate_and_store_draft_ru(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            draft_zh=suggested_reply_text,
        )
        return True, draft_message_ru

    async def _translate_and_store_draft_ru(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        draft_zh: str,
    ) -> str:
        """UX-стандарт: перевод черновика один раз при создании (TranslationService).

        Результат сохраняется в negotiation_messages.message_ru; если перевод
        не удался — возвращается пустая строка, секцию перевода форматтер не
        показывает. Неудача хранения перевода не ломает уже сохранённый черновик.
        """

        draft_text = str(draft_zh or "").strip()
        if not draft_text:
            return ""
        try:
            translated = await self._translation.translate_supplier_message_async(draft_text)
        except Exception as exc:
            logger.warning(
                "check_1688_reply_draft_translation_failed task_id=%s error=%s",
                task_id,
                sanitize_error(exc),
            )
            return ""
        draft_ru = str(getattr(translated, "translated_text", None) or "").strip() if translated is not None else ""
        if not draft_ru:
            return ""
        try:
            await save_negotiation_message(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                direction="outgoing",
                message_type="draft_reply",
                message_zh=draft_text,
                message_ru=draft_ru,
                status="draft",
            )
        except Exception as exc:
            logger.warning(
                "check_1688_reply_draft_translation_store_failed task_id=%s error=%s",
                task_id,
                sanitize_error(exc),
            )
        return draft_ru

    async def _load_valid_pending_suggested_reply_text(
        self,
        *,
        task: Any,
        task_id: int,
        telegram_user_id: int,
    ) -> str | None:
        """Return only the exact unsent draft that the protected sender can consume."""

        validated_pending = await self._load_valid_pending_suggested_reply(
            task=task,
            task_id=task_id,
            telegram_user_id=telegram_user_id,
        )
        return (
            str(validated_pending.get("suggested_reply_text") or "")
            if validated_pending is not None
            else None
        )

    async def _load_valid_pending_suggested_reply(
        self,
        *,
        task: Any,
        task_id: int,
        telegram_user_id: int,
    ) -> dict[str, Any] | None:
        """Load the integrity-valid pending draft together with presentation metadata."""

        if self._uses_default_pending_suggested_reply_loader and not isinstance(task, NegotiationTask):
            return None
        try:
            pending_task, pending = await self._pending_suggested_reply_loader(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )
        except Exception as exc:
            logger.warning("check_1688_reply_pending_suggestion_load_failed task_id=%s error=%s", task_id, sanitize_error(exc))
            return None
        validated_pending = validate_pending_1688_reply_suggestion(
            task=pending_task,
            pending=pending,
            task_id=task_id,
            telegram_user_id=telegram_user_id,
        )
        return validated_pending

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


def _canonical_memory_context(state: NegotiationMemory) -> dict[str, Any]:
    return {
        "schema_version": state.schema_version,
        "revision": state.revision,
        "known_facts": canonical_supplier_fact_mapping(state),
        "requirements": [requirement.to_dict() for requirement in state.requirements],
        "supplier_facts": [fact.to_dict() for fact in state.supplier_facts],
        "conflicts": [conflict.to_dict() for conflict in state.state_conflicts],
    }


def _canonical_compatibility_analysis(
    *,
    state: NegotiationMemory,
    deal_brief: Any,
) -> NegotiationReplyAnalysis:
    known_facts = canonical_supplier_fact_mapping(state)
    missing_fields = list(getattr(deal_brief, "missing_fields", ()) or ())
    summary = str(
        getattr(deal_brief, "summary_ru", None)
        or getattr(deal_brief, "translation_ru", None)
        or "Ответ поставщика зафиксирован в каноническом состоянии."
    )
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=summary,
        extracted_facts=known_facts,
        missing_info=missing_fields,
        risk_notes=list(state.risks),
        deal_score=70 if known_facts else 40,
        confidence=0.95 if known_facts else 0.6,
        decision=state.negotiation_status or "needs_clarification",
        reasoning_summary=state.recommendation_reason or "",
        recommended_next_step_ru=state.recommendation or "",
        chinese_draft_reply=(state.pending_draft.chinese if state.pending_draft else ""),
    )


def _usable_translation_text(value: object) -> str:
    text = sanitize_text(value, max_length=2000) or ""
    normalized = text.casefold()
    unavailable_markers = (
        "точный перевод недоступен",
        "поставщик пишет про условия закупки",
        "сообщение пустое",
    )
    return "" if any(marker in normalized for marker in unavailable_markers) else text


def _stored_supplier_translation_hashes(memory_payload: Any) -> dict[str, str]:
    """Map accepted supplier raw-text hashes to their stored RU translations."""

    state = _coerce_json_object(memory_payload)
    stored: dict[str, str] = {}
    for item in state.get("observations") or []:
        if not isinstance(item, Mapping):
            continue
        if item.get("actor") != "supplier" or item.get("validity", "active") != "active":
            continue
        if item.get("source_kind") == "browser_translation_fallback":
            continue
        if item.get("translation_status") in {"unavailable", "failed"}:
            continue
        translated = _usable_translation_text(item.get("translation_ru"))
        raw_text = str(item.get("raw_text") or "").strip()
        if translated and raw_text:
            stored[_message_hash(raw_text)] = translated
    return stored


def _newest_supplier_text_needs_translation(
    *,
    task: Any,
    incoming_candidates: list[Any],
    translation: Any,
) -> bool:
    """True only when the newest supplier text has no stored and no deterministic RU."""

    if not incoming_candidates:
        return False
    newest_text = sanitize_text(_message_text(incoming_candidates[-1]), max_length=2000) or ""
    if not newest_text:
        return False
    if _message_hash(newest_text) in _stored_supplier_translation_hashes(
        getattr(task, "negotiation_memory_json", None)
    ):
        return False
    try:
        deterministic = translation.translate_supplier_message(newest_text)
    except Exception:
        return True
    return not _usable_translation_text(getattr(deterministic, "translated_text", None))


def _previously_seen_supplier_hashes(task: Any) -> frozenset[str]:
    """Every supplier text hash already accepted into canonical or checked state.

    The set-membership anchor for new-reply detection: raw DOM order values are
    assigned per browser scan and are not comparable across runs, so only the
    normalized-text hashes survive as cross-run identity.
    """

    hashes: set[str] = set()
    state = _coerce_json_object(getattr(task, "negotiation_memory_json", None))
    for item in state.get("observations") or []:
        if not isinstance(item, Mapping):
            continue
        if item.get("actor") != "supplier" or item.get("validity", "active") != "active":
            continue
        if item.get("source_kind") == "browser_translation_fallback":
            continue
        raw_text = str(item.get("raw_text") or "").strip()
        if raw_text:
            hashes.add(_message_hash(raw_text))
        stored_hash = str(item.get("source_message_hash") or "").strip()
        if stored_hash:
            hashes.add(stored_hash)
    for item in _existing_supplier_messages(task):
        text = sanitize_text(item.get("text"), max_length=2000)
        if not text:
            continue
        stored_hash = str(item.get("message_hash") or "").strip()
        hashes.add(stored_hash or _message_hash(text))
    direct = _last_seen_supplier_message_hash(task)
    if direct:
        hashes.add(direct)
    return frozenset(hashes)


def _unseen_supplier_candidates(
    candidates: list[Any],
    seen_hashes: frozenset[str],
) -> list[Any]:
    """Candidate supplier texts whose normalized hash was never seen before.

    Order-free: a text is new because its hash is unknown, never because of
    where it sits in this scan's candidate list.
    """

    unseen: list[Any] = []
    for message in candidates:
        text = _message_text(message)
        if not text:
            continue
        message_hash = _message_hash(text)
        if message_hash in seen_hashes:
            continue
        unseen.append(message)
    return unseen


def _message_timestamp_sort_key(message: Any) -> tuple[int, str]:
    """Sortable bubble-timestamp class for newest-first ordering.

    Prefers parseable DOM bubble timestamps (full date, then today/yesterday
    relative markers, then bare time-of-day); unparseable rows sort oldest and
    fall back to within-scan candidate position.  Never used to decide
    newness — that is hash-set membership.
    """

    raw = str(_message_value(message, "timestamp", "") or "").strip()
    if not raw:
        return (0, "")
    time_match = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", raw)
    time_part = (
        f"{time_match.group(1).zfill(2)}:{time_match.group(2)}:{(time_match.group(3) or '00')}"
        if time_match
        else ""
    )
    date_match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    if date_match:
        return (
            3,
            f"{date_match.group(1)}-{date_match.group(2).zfill(2)}-"
            f"{date_match.group(3).zfill(2)} {time_part or '00:00:00'}",
        )
    if "今天" in raw:
        return (2, time_part)
    if "昨天" in raw or "前天" in raw:
        return (1, time_part)
    if time_part:
        return (1, time_part)
    return (0, raw)


def _newest_translation_attempt_bindings(
    *,
    messages: list[Any],
    task: Any,
    translation: Any,
    source_scope: str,
    limit: int,
) -> set[str]:
    """Binding keys of the newest supplier texts that still need a fresh RU.

    Mirrors the gated loop without provider calls: texts already covered by a
    stored or in-loop translation (by content key) never consume budget, DOM
    duplicate rows collapse onto one slot, and the remaining gaps are ordered
    newest-first by bubble timestamp (position as tie-break).
    """

    if limit <= 0:
        return set()
    stored_translations = _stored_supplier_translation_hashes(
        getattr(task, "negotiation_memory_json", None)
    )
    covered_text_keys: set[str] = set()
    needing: list[tuple[tuple[int, str, int], str, str]] = []
    for position, message in enumerate(messages):
        if _supplier_observation_source_kind(message) == "browser_translation_fallback":
            continue
        text = sanitize_text(_message_text(message), max_length=2000) or ""
        if not text:
            continue
        binding_key = _supplier_translation_binding_key(message, source_scope=source_scope)
        if not binding_key:
            continue
        text_key = _normalized_supplier_text_key(text)
        if text_key and text_key in covered_text_keys:
            continue
        stored_translation = stored_translations.get(_message_hash(text))
        if stored_translation:
            if text_key:
                covered_text_keys.add(text_key)
            continue
        if not _newest_supplier_text_needs_translation(
            task=task,
            incoming_candidates=[message],
            translation=translation,
        ):
            if text_key:
                covered_text_keys.add(text_key)
            continue
        needing.append(
            (
                (*_message_timestamp_sort_key(message), position),
                binding_key,
                text_key or binding_key,
            )
        )
    needing.sort(key=lambda item: item[0], reverse=True)
    selected: set[str] = set()
    selected_text_keys: set[str] = set()
    for _sort_key, binding_key, text_key in needing:
        if text_key in selected_text_keys:
            continue
        selected_text_keys.add(text_key)
        selected.add(binding_key)
        if len(selected) >= limit:
            break
    return selected


def _translation_unusable_reason(translated: object) -> str:
    """One structured reason for a translation that produced no usable text."""

    text = sanitize_text(translated, max_length=2000) or ""
    normalized = text.strip().casefold()
    if not normalized:
        return "empty_translation_result"
    if "сообщение пустое" in normalized:
        return "empty_text"
    if "точный перевод недоступен" in normalized or "поставщик пишет про условия закупки" in normalized:
        if not settings.openai_api_key and not settings.gemini_api_key:
            return "provider_disabled_offline_fallback"
        return "provider_returned_no_result"
    return "unusable_translation_result"


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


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
        "new_reply_detection": "",
        "seen_supplier_hashes_count": 0,
        "unseen_supplier_candidates_count": 0,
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
        "draft_preview_status": "not_run",
        "negotiation_memory_saved": False,
        "negotiation_memory_known_facts": {},
        "negotiation_memory_missing_fields": [],
        "negotiation_memory_repeated_fields": [],
        "negotiation_memory_fallback_used": False,
        "final_result": "",
    }


def _add_message_counts_to_audit(audit: dict[str, Any], read_result: BrowserChatReadResult) -> None:
    messages = _structural_source_messages(read_result.messages)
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
    messages = _structural_source_messages(read_result.messages)
    no_contact_visible = bool(getattr(read_result, "no_contact_visible", False))
    loading_chat_visible = bool(getattr(read_result, "loading_chat_visible", False))
    reconnect_visible = bool(getattr(read_result, "reconnect_visible", False))
    conversation_present = bool(getattr(read_result, "conversation_present", False))
    current_contact_selected = bool(getattr(read_result, "current_contact_selected", False))
    readiness_proven = bool(messages) or _readiness_has_independently_proven_conversation(read_result)
    chat_history_loaded = readiness_proven
    central_message_area_found = readiness_proven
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
    if _readiness_has_independently_proven_conversation(read_result):
        return True
    messages = _structural_source_messages(read_result.messages)
    return bool(messages)


def _readiness_overrides_no_contact(read_result: BrowserChatReadResult) -> bool:
    stale_blocker_visible = bool(getattr(read_result, "no_contact_visible", False)) or bool(
        getattr(read_result, "reconnect_visible", False)
    )
    return stale_blocker_visible and (
        _readiness_has_real_central_history(read_result)
        or _readiness_has_independently_proven_conversation(read_result)
    )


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
    return False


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


def _readiness_has_independently_proven_conversation(read_result: BrowserChatReadResult) -> bool:
    if bool(getattr(read_result, "loading_chat_visible", False)):
        return False
    if bool(getattr(read_result, "reconnect_visible", False)):
        return False
    active_contact_text = sanitize_text(getattr(read_result, "active_contact_text", ""), max_length=500) or ""
    if not active_contact_text or _looks_like_no_contact_ui_text(active_contact_text):
        return False
    browser_reason = sanitize_text(getattr(read_result, "final_readiness_reason", ""), max_length=120) or ""
    return (
        bool(getattr(read_result, "success", False))
        and bool(getattr(read_result, "conversation_present", False))
        and bool(getattr(read_result, "current_contact_selected", False))
        and bool(getattr(read_result, "central_message_area_found", False))
        and bool(getattr(read_result, "chat_history_loaded", False))
        and browser_reason == "ready"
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
    if _readiness_lacks_selected_contact(read_result):
        return "current_contact_not_selected"
    if bool(getattr(read_result, "no_contact_visible", False)):
        return "no_contact_visible"
    conversation_loaded = bool(getattr(read_result, "current_contact_selected", False)) or bool(
        getattr(read_result, "conversation_present", False)
    )
    if not conversation_loaded:
        return "conversation_not_selected"
    return "central_message_area_not_found"


def _incoming_supplier_candidates(
    read_result: BrowserChatReadResult,
    *,
    last_sent_message_zh: str | None = None,
) -> list[BrowserChatMessageCandidate]:
    latest_source = _clean_read_result_message_candidates(list(read_result.latest_supplier_messages or []))
    latest_candidates = [message for message in latest_source if _is_supplier_reply_candidate(message)]
    if not last_sent_message_zh and latest_candidates:
        return latest_candidates
    source = _clean_read_result_message_candidates(list(read_result.messages or []))
    candidates = [message for message in source if _is_supplier_reply_candidate(message)]
    if not candidates or not last_sent_message_zh:
        return candidates
    last_own_index = _last_matching_own_message_index(source, last_sent_message_zh)
    if last_own_index is None:
        return []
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
    return [message for message in source if _is_conversation_own_candidate(message)]


def _is_conversation_own_candidate(message: Any) -> bool:
    return (
        _has_admissible_message_ownership(message)
        and _candidate_source_trust(message) == "owner_validated_conversation_snapshot"
        and _candidate_zone(message) == "central_chat"
        and _sender_guess(message) == "user"
        and _message_type(message) == "message"
        and bool(_message_text(message))
        and not _looks_like_ignored_text(_message_text(message))
        and not _looks_like_no_contact_ui_text(_message_text(message))
    )


def _canonical_observation_scope(task: Any) -> str:
    task_id = _safe_int(getattr(task, "task_id", None)) or 0
    return f"task:{task_id}:central_conversation"


def _candidate_source_trust(message: Any) -> str:
    if not isinstance(message, BrowserChatMessageCandidate):
        return "reader_candidate"
    if canonical_chat_candidate_source(
        _message_value(message, "candidate_source", None)
    ) not in STRUCTURAL_CHAT_CANDIDATE_SOURCES:
        return "reader_candidate"
    if (
        str(_message_value(message, "frame_role", "") or "").casefold() == "conversation"
        and str(_message_value(message, "owner_kind", "") or "").casefold()
        == "conversational_message"
    ):
        return "owner_validated_conversation_snapshot"
    return "reader_candidate"


def _supplier_observation_source_kind(message: Any) -> str:
    sender_reason = str(_message_value(message, "sender_reason", "") or "")
    if "browser_translation_fallback" in sender_reason.split("|"):
        return "browser_translation_fallback"
    return "browser_chat_reader"


def _browser_translation_parent_observation(
    fallback: Any,
    preceding: list[tuple[Any, Any]],
) -> Any | None:
    """Link a reader-marked fallback to its immediately preceding supplier bubble.

    The reader's marker is the provenance authority.  This function requires
    the same structural message owner, using its stable DOM id when available
    and its owner selector only within the current snapshot.  DOM order merely
    establishes precedence; language and geometry are never used.
    """

    fallback_order = _safe_int(_message_value(fallback, "dom_order", None))
    if fallback_order is None:
        return None
    for candidate, observation in reversed(preceding):
        if _supplier_observation_source_kind(candidate) == "browser_translation_fallback":
            continue
        candidate_order = _safe_int(_message_value(candidate, "dom_order", None))
        if candidate_order is None or candidate_order >= fallback_order:
            continue
        if not _same_conversation_message_structure(candidate, fallback):
            continue
        if not _same_conversation_message_owner(candidate, fallback):
            continue
        return observation
    return None


def _browser_translation_parent_observation_id(
    fallback: Any,
    preceding: list[tuple[Any, Any]],
) -> str | None:
    parent = _browser_translation_parent_observation(fallback, preceding)
    return getattr(parent, "observation_id", None) if parent is not None else None


def _same_conversation_message_owner(first: Any, second: Any) -> bool:
    first_message_id = _diagnostic_text_value(_message_value(first, "owner_message_id", ""))
    second_message_id = _diagnostic_text_value(_message_value(second, "owner_message_id", ""))
    if first_message_id or second_message_id:
        return bool(first_message_id and second_message_id and first_message_id == second_message_id)
    first_selector = _diagnostic_text_value(_message_value(first, "owner_selector", ""))
    second_selector = _diagnostic_text_value(_message_value(second, "owner_selector", ""))
    return bool(first_selector and second_selector and first_selector == second_selector)


def _same_conversation_message_structure(first: Any, second: Any) -> bool:
    return (
        _sender_guess(first) == _sender_guess(second) == "supplier"
        and _candidate_zone(first) == _candidate_zone(second) == "central_chat"
        and _message_type(first) == _message_type(second) == "message"
        and str(_message_value(first, "candidate_source", "") or "").casefold()
        == str(_message_value(second, "candidate_source", "") or "").casefold()
        == "message_dom"
        and str(_message_value(first, "frame_url", "") or "").casefold()
        == str(_message_value(second, "frame_url", "") or "").casefold()
        and str(_message_value(first, "frame_role", "") or "").casefold()
        == str(_message_value(second, "frame_role", "") or "").casefold()
        == "conversation"
        and str(_message_value(first, "owner_kind", "") or "").casefold()
        == str(_message_value(second, "owner_kind", "") or "").casefold()
        == "conversational_message"
    )


def _candidate_logical_message_key(
    message: Any,
    *,
    source_scope: str,
    conversation_boundary: str | None = None,
) -> str | None:
    """Return the strongest available deterministic physical-message key."""

    frame_url = _diagnostic_text_value(_message_value(message, "frame_url", "")).casefold()
    owner_kind = _diagnostic_text_value(_message_value(message, "owner_kind", "")).casefold()
    owner_message_id = _diagnostic_text_value(_message_value(message, "owner_message_id", ""))
    owner_selector = _diagnostic_text_value(_message_value(message, "owner_selector", ""))
    timestamp = _diagnostic_text_value(_message_value(message, "timestamp", ""))
    if owner_message_id:
        payload = {
            "version": 1,
            "source_scope": source_scope,
            "frame_url": frame_url,
            "owner_kind": owner_kind,
            "owner_message_id": owner_message_id,
        }
    else:
        text = sanitize_text(_message_text(message), max_length=2000)
        if not text:
            return None
        if owner_selector:
            payload = {
                "version": 2,
                "source_scope": source_scope,
                "frame_url": frame_url,
                "owner_kind": owner_kind,
                "owner_selector": owner_selector,
                "owner_timestamp": timestamp,
                "message_hash": _message_hash(text),
            }
        elif timestamp:
            structural_order = _safe_int(_message_value(message, "dom_order", None))
            if structural_order is None:
                return None
            payload = {
                "version": 2,
                "source_scope": source_scope,
                "frame_url": frame_url,
                "owner_kind": owner_kind,
                "owner_timestamp": timestamp,
                "message_hash": _message_hash(text),
                "structural_order": structural_order,
            }
        else:
            return None
    if conversation_boundary:
        payload["conversation_boundary"] = conversation_boundary
    return _message_hash(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


def _supplier_translation_binding_key(message: Any, *, source_scope: str) -> str | None:
    """Bind one translation to one observation without positional guessing."""

    logical_message_key = _candidate_logical_message_key(
        message,
        source_scope=source_scope,
    )
    if logical_message_key:
        return f"logical:{logical_message_key}"
    text = sanitize_text(_message_text(message), max_length=2000)
    if not text:
        return None
    payload = {
        "version": 1,
        "source_scope": source_scope,
        "source_kind": _supplier_observation_source_kind(message),
        "message_hash": _message_hash(text),
        "timestamp": _diagnostic_text_value(_message_value(message, "timestamp", "")),
        "order": _safe_int(_message_value(message, "dom_order", None)),
    }
    return "observation:" + _message_hash(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


@dataclass(frozen=True, slots=True)
class _TrustedConversationPosition:
    order: int
    snapshot_id: str


def _trusted_conversation_logical_positions(
    *,
    read_result: BrowserChatReadResult,
    source_scope: str,
    target_chat_url: str | None,
) -> dict[str, _TrustedConversationPosition]:
    """Return per-conversation positions for proven physical chat messages.

    One browser read may aggregate several pages.  Page/frame provenance first
    partitions the structural candidates; ordering and duplicate collapse then
    happen independently inside each proven target-conversation boundary.
    """

    if not (
        read_result.success
        and read_result.strict_chat_url_valid
        and read_result.chat_history_loaded
        and read_result.central_message_area_found
        and (read_result.conversation_present or read_result.current_contact_selected)
    ):
        return {}

    grouped: dict[
        str,
        list[tuple[BrowserChatMessageCandidate, str, str]],
    ] = {}
    page_provenance: set[str] = set()
    for message in _clean_read_result_message_candidates(list(read_result.messages or [])):
        if _is_conversation_own_candidate(message):
            actor = "buyer"
        elif _is_supplier_reply_candidate(message):
            if _candidate_source_trust(message) != "owner_validated_conversation_snapshot":
                return {}
            actor = "supplier"
        else:
            continue
        page_identity = _canonical_url_provenance(
            _message_value(message, "page_url", None)
        )
        if page_identity:
            page_provenance.add(page_identity)
        boundary = _trusted_candidate_conversation_boundary(
            message,
            target_chat_url=target_chat_url,
        )
        if not boundary or not page_identity:
            continue
        logical_key = _candidate_logical_message_key(
            message,
            source_scope=source_scope,
            conversation_boundary=boundary,
        )
        if not logical_key:
            continue
        grouped.setdefault(boundary, []).append((message, actor, logical_key))

    pages_count = _safe_int(getattr(read_result, "pages_count", None)) or 0
    if pages_count > 1 and len(page_provenance) < pages_count:
        # Candidate metadata has no page-object handle.  When several page
        # objects collapse to fewer concrete URLs, their physical origin is
        # ambiguous even if the visible URLs happen to be identical.
        return {}

    positions: dict[str, _TrustedConversationPosition] = {}
    for boundary, entries in grouped.items():
        signatures: dict[str, tuple[str, str, str]] = {}
        logical_orders: dict[str, int] = {}
        last_key: str | None = None
        next_order = 1
        valid = True
        for message, actor, logical_key in entries:
            # 2D: a repeated read of the SAME physical bubble carries the same
            # bubble timestamp; two genuinely different messages with the same
            # text differ in their bubble time (or have none — those keep the
            # fail-closed behavior).  Non-adjacent repeats of the identical
            # signature are reader generations of one bubble, not chronology
            # violations.
            signature = (
                actor,
                _message_hash(_message_text(message)),
                str(_message_value(message, "timestamp", "") or ""),
            )
            existing_signature = signatures.get(logical_key)
            if existing_signature is not None:
                # 2D: the reader emits several generations of the SAME physical
                # bubble (central_row + message_dom + text_node passes); a
                # non-adjacent repeat of the identical signature is one more
                # generation, not a chronology violation.  A DIFFERENT
                # signature under the same logical key (different time, actor
                # or text — e.g. a bot genuinely re-asking the same question)
                # still fails the whole boundary closed.
                if existing_signature != signature:
                    valid = False
                    break
                continue
            signatures[logical_key] = signature
            logical_orders[logical_key] = next_order
            next_order += 1
            last_key = logical_key
        if not valid:
            continue
        supplier_candidates = [
            message for message, actor, _key in entries if actor == "supplier"
        ]
        own_candidates = [
            message for message, actor, _key in entries if actor == "buyer"
        ]
        snapshot_id = _trusted_supplier_snapshot_id(
            read_result=read_result,
            supplier_candidates=supplier_candidates,
            own_candidates=own_candidates,
            source_scope=source_scope,
            conversation_boundary=boundary,
        )
        if not snapshot_id:
            continue
        for logical_key, order in logical_orders.items():
            positions[logical_key] = _TrustedConversationPosition(
                order=order,
                snapshot_id=snapshot_id,
            )
    return positions


def _trusted_candidate_conversation_boundary(
    message: Any,
    *,
    target_chat_url: str | None,
) -> str | None:
    if _candidate_source_trust(message) != "owner_validated_conversation_snapshot":
        return None
    page_url = _diagnostic_text_value(_message_value(message, "page_url", ""))
    frame_url = _diagnostic_text_value(_message_value(message, "frame_url", ""))
    if not page_url or not frame_url or not target_chat_url:
        return None
    target_identity = _chat_conversation_identity(target_chat_url)
    page_identity = _chat_conversation_identity(page_url)
    if target_identity is None or page_identity != target_identity:
        return None
    try:
        frame = urlparse(frame_url)
    except (TypeError, ValueError):
        return None
    if (
        (frame.hostname or "").casefold() != "air.1688.com"
        or "def_cbu_web_im" not in (frame.path or "").casefold()
    ):
        return None
    target_offer_id, target_seller_id = target_identity
    frame_offer = _offer_identity_resolution_from_url(frame_url)
    frame_seller = _seller_identity_resolution_from_chat_url(frame_url)
    if not frame_offer.valid or not frame_seller.valid:
        return None
    frame_offer_id = frame_offer.value
    frame_seller_id = frame_seller.value
    if frame_offer_id and frame_offer_id != target_offer_id:
        return None
    if frame_seller_id and frame_seller_id.casefold() != target_seller_id:
        return None
    page_provenance = _canonical_url_provenance(page_url)
    frame_provenance = _canonical_url_provenance(frame_url)
    if not page_provenance or not frame_provenance:
        return None
    payload = {
        "version": 1,
        "target_offer_id": target_offer_id,
        "target_seller_id": target_seller_id,
        "page": page_provenance,
        "frame": frame_provenance,
        "frame_role": "conversation",
        "owner_kind": "conversational_message",
    }
    return _message_hash(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


def _chat_conversation_identity(raw_url: str | None) -> tuple[str, str] | None:
    if not _is_strict_air_1688_chat_url_shape(raw_url, offer_id=None):
        return None
    offer = _offer_identity_resolution_from_url(raw_url)
    seller = _seller_identity_resolution_from_chat_url(raw_url)
    if not offer.valid or not seller.valid or not offer.value or not seller.value:
        return None
    return offer.value, seller.value


@dataclass(frozen=True, slots=True)
class _UrlIdentityResolution:
    value: str | None
    valid: bool


class _SourceValueObjectPairs(list):
    """Preserve repeated JSON object keys while parsing identity provenance."""


def _normalize_offer_identity_value(raw_value: object) -> str | None:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (str, int)):
        return None
    value = str(raw_value).strip()
    if not value or len(value) > 200 or not value.isdigit():
        return None
    return value


def _normalize_seller_identity_value(raw_value: object) -> str | None:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (str, int)):
        return None
    value = str(raw_value).strip()
    if (
        not value
        or len(value) > 200
        or any(unicodedata.category(character).startswith("C") for character in value)
    ):
        return None
    return value.casefold()


def _source_value_identity_pairs(
    params: Mapping[str, list[str]],
) -> tuple[list[tuple[str, Any]], bool]:
    pairs: list[tuple[str, Any]] = []
    for key, values in params.items():
        if key not in {"sourceValue", "sourcevalue"}:
            continue
        if not values:
            return [], False
        for encoded in values:
            if not encoded:
                return [], False
            try:
                loaded = json.loads(
                    unquote(encoded),
                    object_pairs_hook=_SourceValueObjectPairs,
                )
            except (json.JSONDecodeError, TypeError, ValueError):
                return [], False
            if not isinstance(loaded, _SourceValueObjectPairs):
                return [], False
            pairs.extend(loaded)
    return pairs, True


def _offer_identity_resolution_from_url(raw_url: str | None) -> _UrlIdentityResolution:
    if not raw_url:
        return _UrlIdentityResolution(value=None, valid=True)
    try:
        parsed = urlparse(raw_url)
        params = parse_qs(parsed.query, keep_blank_values=True)
    except (TypeError, ValueError):
        return _UrlIdentityResolution(value=None, valid=False)

    values: set[str] = set()
    for match in re.finditer(r"/offer/(\d+)(?:\.html)?", parsed.path):
        values.add(match.group(1))

    direct_keys = (
        "offerId",
        "offerid",
        "offer_id",
        "itemId",
        "itemid",
        "item_id",
        "id",
    )
    for key in direct_keys:
        for raw_value in params.get(key, []):
            value = _normalize_offer_identity_value(raw_value)
            if value is None:
                return _UrlIdentityResolution(value=None, valid=False)
            values.add(value)

    source_pairs, source_valid = _source_value_identity_pairs(params)
    if not source_valid:
        return _UrlIdentityResolution(value=None, valid=False)
    source_keys = {"offerId", "offer_id", "itemId", "item_id", "id"}
    for key, raw_value in source_pairs:
        if key not in source_keys:
            continue
        value = _normalize_offer_identity_value(raw_value)
        if value is None:
            return _UrlIdentityResolution(value=None, valid=False)
        values.add(value)

    if len(values) > 1:
        return _UrlIdentityResolution(value=None, valid=False)
    return _UrlIdentityResolution(
        value=next(iter(values)) if values else None,
        valid=True,
    )


def _seller_identity_resolution_from_chat_url(
    raw_url: str | None,
) -> _UrlIdentityResolution:
    if not raw_url:
        return _UrlIdentityResolution(value=None, valid=True)
    try:
        params = parse_qs(urlparse(raw_url).query, keep_blank_values=True)
    except (TypeError, ValueError):
        return _UrlIdentityResolution(value=None, valid=False)

    values: set[str] = set()
    direct_keys = {
        "targetloginid",
        "loginid",
        "sellerloginid",
        "sellernick",
        "touid",
    }
    for key, raw_values in params.items():
        if key.casefold() not in direct_keys:
            continue
        for raw_value in raw_values:
            value = _normalize_seller_identity_value(raw_value)
            if value is None:
                return _UrlIdentityResolution(value=None, valid=False)
            values.add(value)

    source_pairs, source_valid = _source_value_identity_pairs(params)
    if not source_valid:
        return _UrlIdentityResolution(value=None, valid=False)
    source_keys = {"targetLoginId", "loginId", "sellerLoginId", "sellerNick"}
    for key, raw_value in source_pairs:
        if key not in source_keys:
            continue
        value = _normalize_seller_identity_value(raw_value)
        if value is None:
            return _UrlIdentityResolution(value=None, valid=False)
        values.add(value)

    if len(values) > 1:
        # 2D: 1688 writes the seller in two spellings of the SAME identity —
        # the siteid-prefixed login in touid (cnalichn<nick>) and the bare
        # nick in sourceValue.targetLoginId.  Collapse the siteid prefix
        # before declaring a conflict; two genuinely different sellers still
        # stay invalid.
        siteids = {
            str(value).strip().casefold()
            for value in params.get("siteid", [])
            if str(value).strip()
        }
        stripped = set()
        for value in values:
            base = value
            for prefix in siteids:
                if base.casefold().startswith(prefix) and len(base) > len(prefix):
                    base = base[len(prefix) :]
                    break
            stripped.add(base)
        if len(stripped) != 1:
            return _UrlIdentityResolution(value=None, valid=False)
        values = stripped
    return _UrlIdentityResolution(
        value=next(iter(values)) if values else None,
        valid=True,
    )


def _seller_identity_from_chat_url(raw_url: str | None) -> str | None:
    resolution = _seller_identity_resolution_from_chat_url(raw_url)
    return resolution.value if resolution.valid else None


def _canonical_url_provenance(raw_url: object) -> str | None:
    text = _diagnostic_text_value(raw_url)
    if not text:
        return None
    try:
        parsed = urlparse(text)
        query = parse_qs(parsed.query, keep_blank_values=True)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        return None
    payload = {
        "scheme": parsed.scheme.casefold(),
        "host": parsed.hostname.casefold(),
        "port": port,
        "path": (parsed.path or "/").rstrip("/").casefold() or "/",
        "query": [
            (key.casefold(), tuple(sorted(str(value) for value in values)))
            for key, values in sorted(query.items(), key=lambda item: item[0].casefold())
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _trusted_supplier_snapshot_id(
    *,
    read_result: BrowserChatReadResult,
    supplier_candidates: list[BrowserChatMessageCandidate],
    own_candidates: list[BrowserChatMessageCandidate] | None = None,
    source_scope: str,
    conversation_boundary: str | None = None,
) -> str | None:
    history_supplier_candidates = (
        list(supplier_candidates)
        if conversation_boundary
        else [
            message
            for message in _clean_read_result_message_candidates(list(read_result.messages or []))
            if _is_supplier_reply_candidate(message)
        ]
    )
    snapshot_is_authoritative = (
        read_result.success
        and read_result.strict_chat_url_valid
        and read_result.chat_history_loaded
        and read_result.central_message_area_found
        and (read_result.conversation_present or read_result.current_contact_selected)
        and bool(history_supplier_candidates)
        and bool(supplier_candidates)
        and all(
            _candidate_source_trust(message) == "owner_validated_conversation_snapshot"
            for message in supplier_candidates
        )
        and all(
            _candidate_source_trust(message) == "owner_validated_conversation_snapshot"
            for message in (own_candidates or [])
        )
    )
    if not snapshot_is_authoritative:
        return None
    payload = [
        {
            "actor": "buyer" if _sender_guess(message) == "user" else "supplier",
            "message_hash": _message_hash(_message_text(message)),
            "dom_order": _safe_int(_message_value(message, "dom_order", None)),
            "page_url": _canonical_url_provenance(
                _message_value(message, "page_url", None)
            ),
            "frame_url": _canonical_url_provenance(
                _message_value(message, "frame_url", None)
            ),
            "frame_role": str(_message_value(message, "frame_role", "") or "").casefold(),
            "owner_kind": str(_message_value(message, "owner_kind", "") or "").casefold(),
        }
        for message in [*(own_candidates or []), *supplier_candidates]
    ]
    serialized = json.dumps(
        {
            "source_scope": source_scope,
            "conversation_boundary": conversation_boundary,
            "messages": payload,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _message_hash(serialized)


def _trusted_browser_translation_diagnostic_evidence(
    *,
    task_id: int | None,
    read_result: BrowserChatReadResult,
    supplier_candidates: list[BrowserChatMessageCandidate],
    snapshot_id: str | None,
) -> list[tuple[str, str]]:
    """Return rejected browser translations only when their accepted parents match.

    The public reader result deliberately exposes accepted chat messages only.
    Its existing per-task diagnostic artifact is written before that result is
    returned and retains the rejected-line decision plus DOM ownership.  This
    adapter never promotes such a row to a chat message: it merely preserves
    provenance required to reconcile legacy state.
    """

    if not snapshot_id or not task_id:
        return []
    path = ROOT_DIR / "data" / "diagnostics" / READ_ONLY_CHAT_CANDIDATE_DIAGNOSTIC_TEMPLATE.format(
        task_id=task_id
    )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict) or _safe_int(payload.get("task_id")) != task_id:
        return []

    expected_parents = {
        _diagnostic_parent_identity(message): message
        for message in supplier_candidates
        if _supplier_observation_source_kind(message) != "browser_translation_fallback"
    }
    if not expected_parents:
        return []

    matched_parents: set[tuple[str, str]] = set()
    evidence: list[tuple[str, str]] = []
    seen_evidence: set[tuple[str, str]] = set()
    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        return []
    for diagnostic in candidates:
        if not _is_structural_message_element_diagnostic(diagnostic):
            continue
        frame_url = _diagnostic_text_value(diagnostic.get("frame_url")).casefold()
        line_decisions = diagnostic.get("line_decisions")
        if not isinstance(line_decisions, list):
            continue
        parent_hashes = {
            _message_hash(text)
            for decision in line_decisions
            if isinstance(decision, dict)
            and decision.get("accepted") is True
            and (text := sanitize_text(decision.get("text"), max_length=2000))
        }
        parent_keys = {
            (message_hash, frame_url)
            for message_hash in parent_hashes
            if (message_hash, frame_url) in expected_parents
        }
        if not parent_keys:
            continue
        matched_parents.update(parent_keys)
        for decision in line_decisions:
            if not isinstance(decision, dict):
                continue
            translated_text = sanitize_text(decision.get("text"), max_length=2000)
            if (
                not translated_text
                or decision.get("accepted") is not False
                or str(decision.get("reason") or "") != "browser_translation_duplicate"
            ):
                continue
            for parent_hash, _frame_url in sorted(parent_keys):
                key = (parent_hash, translated_text)
                if key not in seen_evidence:
                    seen_evidence.add(key)
                    evidence.append(key)

    # Fail closed when the diagnostic did not cover every accepted supplier
    # original in this trusted snapshot.  A partial/old diagnostic must never
    # migrate commercial history.
    if matched_parents != set(expected_parents):
        return []
    return evidence


def _diagnostic_parent_identity(message: BrowserChatMessageCandidate) -> tuple[str, str]:
    return (
        _message_hash(_message_text(message)),
        _diagnostic_text_value(_message_value(message, "frame_url", "")).casefold(),
    )


def _is_structural_message_element_diagnostic(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return (
        str(value.get("candidate_source") or "").casefold() == "message_element"
        and str(value.get("sender_guess") or "").casefold() == "supplier"
        and str(value.get("candidate_zone") or "").casefold() == "central_chat"
        and str(value.get("frame_role") or "").casefold() == "conversation"
        and str(value.get("owner_kind") or "").casefold() == "conversational_message"
    )


def _diagnostic_text_value(value: object) -> str:
    return str(value or "").strip()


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
    for message in _structural_source_messages(messages):
        if not isinstance(message, BrowserChatMessageCandidate):
            continue
        message_candidates, _ignored = clean_chat_message_candidate_lines(message)
        cleaned.extend(message_candidates)
    return cleaned


def _structural_source_messages(messages: Any) -> list[Any]:
    return [
        message
        for message in list(messages or [])
        if isinstance(message, BrowserChatMessageCandidate)
        and canonical_chat_candidate_source(
            _message_value(message, "candidate_source", None)
        ) in STRUCTURAL_CHAT_CANDIDATE_SOURCES
    ]


def _is_supplier_reply_candidate(message: Any) -> bool:
    if not isinstance(message, BrowserChatMessageCandidate):
        return False
    if canonical_chat_candidate_source(
        _message_value(message, "candidate_source", None)
    ) not in STRUCTURAL_CHAT_CANDIDATE_SOURCES:
        return False
    text = _message_text(message)
    if not text:
        return False
    # This provenance is a browser reader rejection, not a supplier reply.
    # The canonical path may recover it only from the separately trusted
    # diagnostic adapter, where it is linked to an accepted supplier original.
    if _supplier_observation_source_kind(message) == "browser_translation_fallback":
        return False
    if not _has_admissible_message_ownership(message):
        return False
    if (
        str(_message_value(message, "frame_role", "") or "").strip().casefold()
        != "conversation"
        or str(_message_value(message, "owner_kind", "") or "").strip().casefold()
        != "conversational_message"
    ):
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


def _has_admissible_message_ownership(message: Any) -> bool:
    """Reject affirmative UI ownership while preserving legacy bubble evidence."""

    frame_role = str(_message_value(message, "frame_role", "") or "").strip().casefold()
    owner_kind = str(_message_value(message, "owner_kind", "") or "").strip().casefold()
    if frame_role == "commerce_assistant":
        return False
    return owner_kind not in {
        "rich_template",
        "commerce_card",
        "product_card",
        "assistant_ui",
        "recommendation_card",
        "quick_action",
        "system_message",
    }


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


def _translation_context(*, incoming_candidates: list[Any], last_sent_message_zh: str | None) -> str | None:
    """Neighbor lines giving the translator negotiation context; never translated."""

    lines: list[str] = []
    if last_sent_message_zh:
        lines.append(f"Our last sent Chinese message: {last_sent_message_zh}")
    for candidate in list(incoming_candidates or [])[:-1]:
        text = _message_text(candidate)
        if text:
            lines.append(f"Earlier supplier message: {text}")
    context = "\n".join(lines)
    return context[-1200:] or None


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


def _normalized_supplier_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", normalized).casefold().strip()


def _canonical_pending_state_text(memory: NegotiationMemory) -> str:
    pending = memory.pending_draft
    return pending.chinese if pending is not None else ""


def _pending_canonical_revision_stale(task: Any, memory: NegotiationMemory) -> bool:
    """True when the persisted draft was saved against an older canonical revision."""

    raw_pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None))
    raw_revision = raw_pending.get("canonical_state_revision")
    if raw_revision is None:
        return False
    try:
        return int(raw_revision) != int(memory.revision)
    except (TypeError, ValueError):
        return False


def _sent_outbound_texts(task: Any, memory: Any = None) -> tuple[str, ...]:
    """Exact outbound buyer texts from the canonical sent observations.

    2B-v3: raw task.sent_message_zh is deliberately NOT a source — the
    first-message service writes it at task CREATION with the planned draft,
    so it is creation-poisoned and would self-match every initial-contact
    draft.  Real sends are recorded as canonical buyer observations
    (origin=sent_buyer_question); the immediate re-send of the same pending
    stays blocked by the pending row's sent flag and the send-claim mechanics.
    """

    texts: list[str] = []
    for observation in getattr(memory, "observations", None) or ():
        if getattr(observation, "actor", "") != "buyer":
            continue
        if getattr(observation, "validity", "active") != "active":
            continue
        if getattr(observation, "origin", "") != "sent_buyer_question":
            continue
        text = sanitize_text(getattr(observation, "raw_text", None), max_length=2000)
        if text:
            texts.append(text)
    return tuple(dict.fromkeys(texts))


def _text_matches_any_sent_outbound(text: str, sent_texts: Sequence[str]) -> bool:
    """Normalized equality against every already-sent outbound message."""

    key = _normalized_supplier_text_key(text)
    if not key:
        return False
    return any(
        key == _normalized_supplier_text_key(sent_text) for sent_text in sent_texts if sent_text
    )


def _persisted_pending_linked_topic_stale(
    pending_text: str,
    already_sent_texts: Sequence[str],
) -> bool:
    """True when a persisted pre-linkage pending asks a topic the 2B-v2
    topic-linkage already treats as sent.

    The persisted-reuse guard only knows normalized EQUALITY against sent
    texts, so a stale pending can re-offer the linked target question in
    fresh words (请提供中国境内运费 after the transit-warehouse follow-up
    发货到转运仓库的国内运费是多少 already left the chat) or re-offer the
    linked source follow-up itself.  Battle task-4 shape, 2026-10-01 23:15.
    """

    pending_key = _normalized_supplier_text_key(pending_text)
    if not pending_key:
        return False
    sent_keys = [
        key for key in (_normalized_supplier_text_key(text) for text in already_sent_texts) if key
    ]
    if not sent_keys:
        return False
    for source_key, targets in _TOPIC_ALREADY_ASKED_LINKS.items():
        markers = _TOPIC_SENT_DETECTORS.get(source_key, ())
        if not markers:
            continue
        source_sent = any(
            marker in sent_key for sent_key in sent_keys for marker in markers
        )
        if not source_sent:
            continue
        pending_is_source = any(marker in pending_key for marker in markers)
        pending_asks_linked = any(
            question_key in pending_key
            for target in targets
            for question_text in _question_zh_texts(target)
            if (question_key := _normalized_supplier_text_key(question_text))
        )
        if pending_is_source or pending_asks_linked:
            return True
    return False


def _dedupe_supplier_messages_by_text(payload: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cross-run dedup by normalized text; first occurrence wins, repeats counted."""

    deduped: list[dict[str, Any]] = []
    by_text_key: dict[str, dict[str, Any]] = {}
    for item in payload:
        text_key = _normalized_supplier_text_key(str(item.get("text") or ""))
        if not text_key:
            continue
        seen = by_text_key.get(text_key)
        if seen is None:
            entry = dict(item)
            entry["repeat_count"] = 1
            by_text_key[text_key] = entry
            deduped.append(entry)
        else:
            seen["repeat_count"] = int(seen.get("repeat_count") or 1) + 1
    return deduped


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
    return _dedupe_supplier_messages_by_text(payload)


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
    draft_preview_ru: str | None = None,
    draft_preview_status: str = "not_run",
    risk_notes: list[str] | None = None,
    canonical_state: NegotiationMemory | None = None,
    shadow_comparison: dict[str, Any] | None = None,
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
                "chat_history_loaded": _readiness_loaded_by_central_history(read_result),
                "central_message_area_found": _readiness_loaded_by_central_history(read_result),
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
            "draft_preview_ru": draft_preview_ru,
            "draft_preview_status": draft_preview_status,
            "negotiation_memory_context": negotiation_memory_context,
            "negotiation_memory_missing_fields": list(missing_fields or []),
            "negotiation_memory_repeated_fields": list(repeated_fields or []),
            "negotiation_memory_fallback_used": bool(memory_fallback_used),
            "supplier_reply_quality": supplier_reply_quality,
            "draft_explanation_ru": draft_explanation_ru,
            "risk_notes": list(risk_notes or []),
            "canonical_schema_version": canonical_state.schema_version if canonical_state else None,
            "canonical_state_revision": canonical_state.revision if canonical_state else None,
            "canonical_negotiation_status": canonical_state.negotiation_status if canonical_state else None,
            "canonical_shadow_comparison": dict(shadow_comparison or {}),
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
    for message in _structural_source_messages(read_result.latest_supplier_messages) + _structural_source_messages(read_result.messages):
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


def _exact_text_sha256(text: str) -> str:
    """Hash the exact UTF-8 Chinese draft consumed by the protected sender."""

    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _pending_source_provenance(task: Any) -> dict[str, Any]:
    pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None))
    provenance = pending.get("source_provenance")
    return dict(provenance) if isinstance(provenance, Mapping) else {}


def _persisted_exact_draft_preview_ru(
    pending: Mapping[str, Any] | None,
    *,
    suggested_reply_zh: str,
) -> str | None:
    """Return only persisted exact-preview metadata bound to these Chinese bytes."""

    if not isinstance(pending, Mapping):
        return None
    provenance = pending.get("source_provenance")
    if not isinstance(provenance, Mapping):
        return None
    preview = provenance.get(_DRAFT_PREVIEW_PROVENANCE_KEY)
    if not isinstance(preview, Mapping):
        return None
    if preview.get("kind") != _DRAFT_PREVIEW_KIND_EXACT:
        return None
    expected_hash = _exact_text_sha256(suggested_reply_zh)
    stored_hash = str(preview.get("zh_sha256") or "").strip().casefold()
    if stored_hash != expected_hash:
        return None
    return _usable_translation_text(preview.get("text_ru")) or None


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
    resolution = _offer_identity_resolution_from_url(raw_url)
    return resolution.value if resolution.valid else None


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
