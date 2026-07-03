from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.browser.controller_1688 import (
    CONTACT_INFO_BLOCKER_ERROR,
    BrowserChatReadResult,
    Controller1688,
)
from app.db.models import NegotiationTask
from app.db.repositories import get_negotiation_task, save_negotiation_check_context
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis, NegotiationReplyAnalyzer
from app.services.security.sanitizer import sanitize_error, sanitize_text

logger = logging.getLogger(__name__)
CheckContextSaver = Callable[..., Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class NegotiationCheckOutcome:
    task_id: int
    status: str
    task: Any | None = None
    read_result: BrowserChatReadResult | None = None
    analysis: NegotiationReplyAnalysis | None = None
    error: str | None = None
    manual_required: bool = False
    saved_chat_url: str | None = None
    check_context_saved: bool = False
    supplier_messages_saved_count: int = 0


class NegotiationCheckService:
    def __init__(
        self,
        *,
        browser_controller: Controller1688 | None = None,
        analyzer: NegotiationReplyAnalyzer | None = None,
        close_after_read: bool = True,
        check_context_saver: CheckContextSaver | None = None,
    ) -> None:
        self._browser = browser_controller or Controller1688()
        self._analyzer = analyzer or NegotiationReplyAnalyzer()
        self._close_after_read = close_after_read
        self._check_context_saver = check_context_saver

    async def check_task(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> NegotiationCheckOutcome:
        _required_log("[NEGOTIATION_CHECK] task_id=%s", task_id)
        task = await get_negotiation_task(task_id=task_id)
        _required_log("[NEGOTIATION_CHECK] task_loaded=%s", str(task is not None).lower())
        if task is None:
            _required_log("[NEGOTIATION_CHECK] saved_chat_url=%s", "none")
            _required_log("[NEGOTIATION_CHECK] browser_started=false")
            _required_log("[NEGOTIATION_CHECK] chat_opened=false")
            _log_check_context_saved(False, 0)
            return NegotiationCheckOutcome(task_id=task_id, status="not_found")

        saved_chat_url = getattr(task, "supplier_chat_url", None)
        _required_log("[NEGOTIATION_CHECK] saved_chat_url=%s", saved_chat_url or "none")
        if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            _required_log("[NEGOTIATION_CHECK] browser_started=false")
            _required_log("[NEGOTIATION_CHECK] chat_opened=false")
            _log_check_context_saved(False, 0)
            return NegotiationCheckOutcome(
                task_id=task_id,
                status="forbidden",
                task=task,
                saved_chat_url=saved_chat_url,
            )

        chat_url = saved_chat_url or getattr(task, "product_url", None) or getattr(task, "supplier_url", None)
        if not chat_url:
            _required_log("[NEGOTIATION_CHECK] browser_started=false")
            _required_log("[NEGOTIATION_CHECK] chat_opened=false")
            _log_check_context_saved(False, 0)
            return NegotiationCheckOutcome(
                task_id=task_id,
                status="manual_required",
                task=task,
                error="missing_chat_or_product_url",
                manual_required=True,
                saved_chat_url=saved_chat_url,
            )

        read_result: BrowserChatReadResult | None = None
        analysis: NegotiationReplyAnalysis | None = None
        try:
            read_result = await self._browser.read_chat_messages(
                telegram_user_id=telegram_user_id,
                chat_url=saved_chat_url,
                product_url=getattr(task, "product_url", None) or getattr(task, "supplier_url", None),
                last_sent_message_zh=getattr(task, "sent_message_zh", None),
                diagnostic_task_id=task_id,
            )
            _required_log("[NEGOTIATION_CHECK] browser_started=%s", str(read_result.browser_started).lower())
            _required_log("[NEGOTIATION_CHECK] chat_opened=%s", str(read_result.chat_opened).lower())
            if _read_result_has_contact_info_blocker(read_result):
                _log_check_context_saved(False, 0)
                return NegotiationCheckOutcome(
                    task_id=task_id,
                    status="manual_required",
                    task=task,
                    read_result=read_result,
                    error=CONTACT_INFO_BLOCKER_ERROR,
                    manual_required=True,
                    saved_chat_url=saved_chat_url,
                )
            if not read_result.success:
                _log_check_context_saved(False, 0)
                return NegotiationCheckOutcome(
                    task_id=task_id,
                    status="manual_required",
                    task=task,
                    read_result=read_result,
                    error=read_result.error,
                    manual_required=True,
                    saved_chat_url=saved_chat_url,
                )

            analysis = await self._analyzer.analyze(
                task=task,
                last_sent_message_zh=getattr(task, "sent_message_zh", None),
                chat_messages=read_result.messages or read_result.latest_supplier_messages,
                user_original_instruction=getattr(task, "conditions", None),
            )
            _required_log("[NEGOTIATION_AI] decision=%s", analysis.decision)
            _required_log("[NEGOTIATION_AI] confidence=%s", analysis.confidence)
            _required_log("[NEGOTIATION_AI] draft_ready=%s", str(bool(analysis.chinese_draft_reply)).lower())
            supplier_messages_payload = _supplier_messages_payload(read_result)
            checked_at = datetime.now(timezone.utc)
            check_result_payload = _check_result_payload(
                status="ok",
                read_result=read_result,
                analysis=analysis,
                saved_chat_url=saved_chat_url,
                checked_at=checked_at,
            )
            check_context_saved = await self._persist_check_context(
                task=task,
                task_id=task_id,
                supplier_messages=supplier_messages_payload,
                check_result=check_result_payload,
                checked_at=checked_at,
            )
            _log_check_context_saved(check_context_saved, len(supplier_messages_payload))
            return NegotiationCheckOutcome(
                task_id=task_id,
                status="ok",
                task=task,
                read_result=read_result,
                analysis=analysis,
                saved_chat_url=saved_chat_url,
                check_context_saved=check_context_saved,
                supplier_messages_saved_count=len(supplier_messages_payload),
            )
        except Exception as exc:
            error = sanitize_error(exc) or exc.__class__.__name__
            logger.warning("negotiation_check_failed task_id=%s error=%s", task_id, error)
            _required_log("[NEGOTIATION_CHECK] browser_started=%s", str(bool(read_result and read_result.browser_started)).lower())
            _required_log("[NEGOTIATION_CHECK] chat_opened=%s", str(bool(read_result and read_result.chat_opened)).lower())
            _log_check_context_saved(False, 0)
            return NegotiationCheckOutcome(
                task_id=task_id,
                status="manual_required",
                task=task,
                read_result=read_result,
                error=error,
                manual_required=True,
                saved_chat_url=saved_chat_url,
            )
        finally:
            should_close = (
                self._close_after_read
                and read_result is not None
                and read_result.success
                and not read_result.manual_required
                and (analysis is None or analysis.decision != "NEEDS_HUMAN_REVIEW")
            )
            if should_close:
                try:
                    await self._browser.close_browser(telegram_user_id=telegram_user_id)
                except Exception as exc:
                    logger.info("negotiation_check_browser_close_failed task_id=%s error=%s", task_id, sanitize_error(exc))

    async def _persist_check_context(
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
            logger.warning("negotiation_check_context_save_failed task_id=%s error=%s", task_id, sanitize_error(exc))
            return False


def _supplier_messages_payload(read_result: BrowserChatReadResult) -> list[dict[str, Any]]:
    messages = list(read_result.latest_supplier_messages or [])
    if not messages:
        messages = [
            message
            for message in list(read_result.messages or [])
            if _message_value(message, "sender_guess", "unknown") == "supplier"
            and _message_value(message, "message_type", "message") == "message"
            and _message_text(message)
        ]

    payload: list[dict[str, Any]] = []
    for message in messages:
        text = sanitize_text(_message_text(message), max_length=1000)
        if not text:
            continue
        payload.append(
            {
                "text": text,
                "sender_guess": _message_value(message, "sender_guess", "unknown"),
                "message_type": _message_value(message, "message_type", "message"),
                "timestamp": _message_value(message, "timestamp", None),
                "candidate_zone": _message_value(message, "candidate_zone", None),
                "sender_reason": _message_value(message, "sender_reason", None),
            }
        )
    return payload


def _check_result_payload(
    *,
    status: str,
    read_result: BrowserChatReadResult,
    analysis: NegotiationReplyAnalysis,
    saved_chat_url: str | None,
    checked_at: datetime,
) -> dict[str, Any]:
    return {
        "status": status,
        "checked_at": checked_at.isoformat(),
        "supplier_chat_url": read_result.supplier_chat_url or saved_chat_url,
        "message_counts": {
            "own": read_result.own_messages_count,
            "supplier": read_result.supplier_messages_count,
            "system": read_result.system_messages_count,
            "product_card": read_result.product_card_messages_count,
        },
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
        "risk_notes": analysis.risk_notes,
        "deal_score": analysis.deal_score,
        "confidence": analysis.confidence,
    }


def _message_text(message: Any) -> str:
    return str(_message_value(message, "text", "") or "").strip()


def _message_value(message: Any, key: str, default: Any) -> Any:
    if isinstance(message, dict):
        return message.get(key, default)
    return getattr(message, key, default)


def _read_result_has_contact_info_blocker(read_result: BrowserChatReadResult) -> bool:
    return (
        bool(getattr(read_result, "blocker_detected", False))
        or getattr(read_result, "blocker_type", None) == CONTACT_INFO_BLOCKER_ERROR
        or getattr(read_result, "error", None) == CONTACT_INFO_BLOCKER_ERROR
    )


def _log_check_context_saved(saved: bool, supplier_messages_count: int) -> None:
    _required_log("[NEGOTIATION_CHECK] saved_check_context=%s", str(saved).lower())
    _required_log("[NEGOTIATION_CHECK] supplier_messages_saved_count=%s", supplier_messages_count)


def _required_log(message: str, *args: object) -> None:
    rendered = message % args if args else message
    logger.info(rendered)
    print(rendered, flush=True)


negotiation_check_service = NegotiationCheckService()
