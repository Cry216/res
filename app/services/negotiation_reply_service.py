from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any

import httpx

from app.core.config import settings
from app.db.repositories import (
    get_negotiation_task,
    save_negotiation_message,
    save_pending_1688_reply_suggestion,
    sent_followup_message_exists,
)
from app.services.gemini_models import DEFAULT_GEMINI_FLASH_MODEL, gemini_model_candidates
from app.services.security.sanitizer import sanitize_error, sanitize_text
from app.services.supplier_chat.safe_action_guard import SafeActionGuard

logger = logging.getLogger(__name__)
MISSING_CHECK_CONTEXT_WARNING = "Нет сохранённого ответа поставщика. Сначала выполните /negotiation_check <task_id>."


@dataclass(frozen=True, slots=True)
class NegotiationReplyDraft:
    task_id: int
    status: str
    draft_zh: str
    summary_ru: str
    send_requested: bool
    send_disabled_reason: str | None = None
    error: str | None = None
    context_missing: bool = False
    warning_ru: str | None = None
    loaded_check_context: bool = False
    supplier_context_messages_count: int = 0
    manual_required_reason: str | None = None
    duplicate_blocked: bool = False
    browser_opened: bool = False
    inserted_verified: bool = False
    sent_verified: bool = False
    message_sent: bool = False
    supplier_chat_url_exists: bool = False


@dataclass(frozen=True, slots=True)
class FollowupIdempotency:
    instruction_normalized: str
    context_hash: str
    idempotency_key: str
    check_context_at: datetime | None
    has_check_context: bool


class NegotiationReplyService:
    """Generates safe follow-up drafts and sends them only with explicit approval."""

    def __init__(
        self,
        *,
        sender: Any | None = None,
        safe_guard: SafeActionGuard | None = None,
    ) -> None:
        self._sender = sender
        self._safe_guard = safe_guard or SafeActionGuard()

    async def generate_draft(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        instruction: str,
        send_requested: bool = False,
        username: str | None = None,
    ) -> NegotiationReplyDraft:
        _log("[NEGOTIATION_REPLY] handler_reached=true")
        _log("[NEGOTIATION_REPLY] task_id=%s", task_id)
        _log("[NEGOTIATION_REPLY] send_requested=%s", str(send_requested).lower())

        task = await get_negotiation_task(task_id=task_id)
        task_loaded = task is not None
        _log("[NEGOTIATION_REPLY] task_loaded=%s", str(task_loaded).lower())

        if task is None:
            _log_draft_only_send_state(final_status="not_found")
            return NegotiationReplyDraft(
                task_id=task_id,
                status="not_found",
                draft_zh="",
                summary_ru="",
                send_requested=send_requested,
                error=f"Task {task_id} not found.",
            )

        owner_id = int(getattr(task, "telegram_user_id", 0) or 0)
        if owner_id != int(telegram_user_id):
            _log_draft_only_send_state(final_status="forbidden")
            return NegotiationReplyDraft(
                task_id=task_id,
                status="forbidden",
                draft_zh="",
                summary_ru="",
                send_requested=send_requested,
                error="This task belongs to another user.",
            )

        # Build context from task
        product_url = getattr(task, "product_url", None) or getattr(task, "supplier_url", None) or ""
        supplier_chat_url = getattr(task, "supplier_chat_url", None) or ""
        sent_message_zh = getattr(task, "sent_message_zh", None) or ""
        conditions = getattr(task, "conditions", None) or ""
        check_context = _saved_check_context(task)
        supplier_messages = _saved_supplier_message_texts(task, check_context)
        loaded_check_context = _has_saved_check_context(task, check_context)
        context_missing = not loaded_check_context
        warning_ru = MISSING_CHECK_CONTEXT_WARNING if context_missing else None

        _log("[NEGOTIATION_REPLY] loaded_check_context=%s", str(loaded_check_context).lower())
        _log("[NEGOTIATION_REPLY] supplier_context_messages_count=%s", len(supplier_messages))

        identity = _build_followup_idempotency(
            task_id=task_id,
            instruction=instruction,
            task=task,
            check_context=check_context,
            supplier_messages=supplier_messages,
            has_check_context=loaded_check_context,
        )

        if send_requested:
            duplicate_result = await self._check_send_duplicate(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                identity=identity,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=len(supplier_messages),
                supplier_chat_url_exists=bool(supplier_chat_url),
            )
            if duplicate_result is not None:
                return duplicate_result

        # Try AI draft generation
        draft_zh, summary_ru = await self._generate_draft_with_ai(
            instruction=instruction,
            product_url=product_url,
            sent_message_zh=sent_message_zh,
            conditions=conditions,
            supplier_messages=supplier_messages,
            check_context=check_context,
        )

        if not send_requested:
            await _save_followup_message_safe(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=draft_zh,
                message_ru=summary_ru,
                instruction=instruction,
                instruction_normalized=identity.instruction_normalized,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                status="drafted",
                metadata={
                    "loaded_check_context": loaded_check_context,
                    "supplier_context_messages_count": len(supplier_messages),
                },
            )
            _log("[NEGOTIATION_REPLY] draft_only=true")
            _log("[NEGOTIATION_REPLY_SEND] supplier_chat_url_exists=%s", str(bool(supplier_chat_url)).lower())
            _log("[NEGOTIATION_REPLY_SEND] duplicate_followup_blocked=false")
            _log("[NEGOTIATION_REPLY_SEND] browser_opened=false")
            _log("[NEGOTIATION_REPLY_SEND] inserted_verified=false")
            _log("[NEGOTIATION_REPLY_SEND] sent_verified=false")
            _log("[NEGOTIATION_REPLY_SEND] final_status=draft_ready")
            _log("[NEGOTIATION_REPLY] message_sent=false")
            return NegotiationReplyDraft(
                task_id=task_id,
                status="draft_ready",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=send_requested,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=len(supplier_messages),
                supplier_chat_url_exists=bool(supplier_chat_url),
            )

        return await self._send_followup(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            username=username,
            instruction=instruction,
            supplier_chat_url=supplier_chat_url,
            draft_zh=draft_zh,
            summary_ru=summary_ru,
            identity=identity,
            context_missing=context_missing,
            warning_ru=warning_ru,
            loaded_check_context=loaded_check_context,
            supplier_context_messages_count=len(supplier_messages),
        )

    async def _check_send_duplicate(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        identity: FollowupIdempotency,
        context_missing: bool,
        warning_ru: str | None,
        loaded_check_context: bool,
        supplier_context_messages_count: int,
        supplier_chat_url_exists: bool,
    ) -> NegotiationReplyDraft | None:
        _log("[NEGOTIATION_REPLY_SEND] duplicate_check_started=true")
        _log("[NEGOTIATION_REPLY_SEND] instruction_normalized=%s", identity.instruction_normalized)
        _log("[NEGOTIATION_REPLY_SEND] context_hash=%s", identity.context_hash)
        _log("[NEGOTIATION_REPLY_SEND] idempotency_key=%s", identity.idempotency_key)
        try:
            existing_followup = await sent_followup_message_exists(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                has_check_context=identity.has_check_context,
            )
        except Exception as exc:
            reason = sanitize_error(exc) or "duplicate guard unavailable"
            _log("[NEGOTIATION_REPLY_SEND] existing_followup_after_check=false")
            _log_send_state(
                duplicate_followup_blocked=False,
                browser_opened=False,
                inserted_verified=False,
                sent_verified=False,
                final_status="manual_required",
                message_sent=False,
            )
            return NegotiationReplyDraft(
                task_id=task_id,
                status="manual_required",
                draft_zh="",
                summary_ru="",
                send_requested=True,
                manual_required_reason=reason,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                supplier_chat_url_exists=supplier_chat_url_exists,
            )

        _log("[NEGOTIATION_REPLY_SEND] existing_followup_after_check=%s", str(existing_followup).lower())
        if not existing_followup:
            _log("[NEGOTIATION_REPLY_SEND] duplicate_followup_blocked=false")
            return None

        _log_send_state(
            duplicate_followup_blocked=True,
            browser_opened=False,
            inserted_verified=False,
            sent_verified=False,
            final_status="duplicate_blocked",
            message_sent=False,
        )
        return NegotiationReplyDraft(
            task_id=task_id,
            status="duplicate_blocked",
            draft_zh="",
            summary_ru="",
            send_requested=True,
            duplicate_blocked=True,
            manual_required_reason="A follow-up message was already sent for this supplier reply context.",
            context_missing=context_missing,
            warning_ru=warning_ru,
            loaded_check_context=loaded_check_context,
            supplier_context_messages_count=supplier_context_messages_count,
            supplier_chat_url_exists=supplier_chat_url_exists,
        )

    async def _send_followup(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        username: str | None,
        instruction: str,
        supplier_chat_url: str,
        draft_zh: str,
        summary_ru: str,
        identity: FollowupIdempotency,
        context_missing: bool,
        warning_ru: str | None,
        loaded_check_context: bool,
        supplier_context_messages_count: int,
    ) -> NegotiationReplyDraft:
        _log("[NEGOTIATION_REPLY] draft_only=false")
        _log("[NEGOTIATION_REPLY_SEND] started=true")
        _log("[NEGOTIATION_REPLY_SEND] supplier_chat_url_exists=%s", str(bool(supplier_chat_url)).lower())
        pending = await save_pending_1688_reply_suggestion(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            suggested_reply_text=draft_zh,
            supplier_message_hash=identity.context_hash,
            draft_kind="reply",
            target_url=supplier_chat_url or None,
        )
        if pending is None:
            return NegotiationReplyDraft(
                task_id=task_id,
                status="blocked_policy_error",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=True,
                error="pending_draft_save_failed",
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                supplier_chat_url_exists=bool(supplier_chat_url),
            )
        return NegotiationReplyDraft(
            task_id=task_id,
            status="approval_required",
            draft_zh=draft_zh,
            summary_ru=summary_ru,
            send_requested=True,
            manual_required_reason="explicit_approval_required",
            context_missing=context_missing,
            warning_ru=warning_ru,
            loaded_check_context=loaded_check_context,
            supplier_context_messages_count=supplier_context_messages_count,
            supplier_chat_url_exists=bool(supplier_chat_url),
        )

        safe_result = self._safe_guard.validate_message_content(draft_zh)
        if not safe_result.allowed:
            reason = safe_result.reason or "draft failed safety validation"
            await _save_followup_message_safe(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=draft_zh,
                message_ru=summary_ru,
                instruction=instruction,
                instruction_normalized=identity.instruction_normalized,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                status="failed",
                metadata={"reason": reason, "stage": "draft_validation"},
            )
            _log_send_state(
                duplicate_followup_blocked=False,
                browser_opened=False,
                inserted_verified=False,
                sent_verified=False,
                final_status="failed",
                message_sent=False,
            )
            return NegotiationReplyDraft(
                task_id=task_id,
                status="failed",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=True,
                error=reason,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                supplier_chat_url_exists=bool(supplier_chat_url),
            )

        if not supplier_chat_url:
            reason = "supplier_chat_url is missing"
            await _save_followup_message_safe(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=draft_zh,
                message_ru=summary_ru,
                instruction=instruction,
                instruction_normalized=identity.instruction_normalized,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                status="manual_required",
                metadata={"reason": reason},
            )
            _log_send_state(
                duplicate_followup_blocked=False,
                browser_opened=False,
                inserted_verified=False,
                sent_verified=False,
                final_status="manual_required",
                message_sent=False,
            )
            return NegotiationReplyDraft(
                task_id=task_id,
                status="manual_required",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=True,
                manual_required_reason=reason,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                supplier_chat_url_exists=False,
            )

        try:
            raise RuntimeError("legacy_followup_send_disabled")
        except Exception as exc:
            reason = sanitize_error(exc) or exc.__class__.__name__
            await _save_followup_message_safe(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=draft_zh,
                message_ru=summary_ru,
                instruction=instruction,
                instruction_normalized=identity.instruction_normalized,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                status="manual_required",
                metadata={"reason": reason, "stage": "send_exception"},
            )
            _log_send_state(
                duplicate_followup_blocked=False,
                browser_opened=False,
                inserted_verified=False,
                sent_verified=False,
                final_status="manual_required",
                message_sent=False,
            )
            return NegotiationReplyDraft(
                task_id=task_id,
                status="manual_required",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=True,
                manual_required_reason=reason,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                supplier_chat_url_exists=True,
            )

        browser_opened = bool(getattr(send_result, "supplier_chat_url", None)) or bool(getattr(send_result, "sent", False))
        inserted_verified = bool(getattr(send_result, "draft_filled", False)) or bool(getattr(send_result, "sent", False))
        sent_verified = bool(getattr(send_result, "sent", False))
        if sent_verified:
            sent_at = datetime.now(timezone.utc)
            await _save_followup_message_safe(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=draft_zh,
                message_ru=summary_ru,
                instruction=instruction,
                instruction_normalized=identity.instruction_normalized,
                idempotency_key=identity.idempotency_key,
                context_hash=identity.context_hash,
                check_context_at=identity.check_context_at,
                status="sent",
                sent_at=sent_at,
                metadata={
                    "supplier_chat_url": getattr(send_result, "supplier_chat_url", None),
                    "inserted_verified": inserted_verified,
                },
            )
            _log_send_state(
                duplicate_followup_blocked=False,
                browser_opened=browser_opened,
                inserted_verified=inserted_verified,
                sent_verified=True,
                final_status="sent",
                message_sent=True,
            )
            return NegotiationReplyDraft(
                task_id=task_id,
                status="sent",
                draft_zh=draft_zh,
                summary_ru=summary_ru,
                send_requested=True,
                context_missing=context_missing,
                warning_ru=warning_ru,
                loaded_check_context=loaded_check_context,
                supplier_context_messages_count=supplier_context_messages_count,
                browser_opened=browser_opened,
                inserted_verified=inserted_verified,
                sent_verified=True,
                message_sent=True,
                supplier_chat_url_exists=True,
            )

        final_status = "failed" if getattr(send_result, "status", None) == "failed" else "manual_required"
        reason = _send_result_reason(send_result)
        await _save_followup_message_safe(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            message_zh=draft_zh,
            message_ru=summary_ru,
            instruction=instruction,
            instruction_normalized=identity.instruction_normalized,
            idempotency_key=identity.idempotency_key,
            context_hash=identity.context_hash,
            check_context_at=identity.check_context_at,
            status=final_status,
            metadata={
                "reason": reason,
                "supplier_chat_url": getattr(send_result, "supplier_chat_url", None),
                "blocked_reason": getattr(send_result, "blocked_reason", None),
                "browser_error": getattr(send_result, "browser_error", None),
                "status": getattr(send_result, "status", None),
            },
        )
        _log_send_state(
            duplicate_followup_blocked=False,
            browser_opened=browser_opened,
            inserted_verified=inserted_verified,
            sent_verified=False,
            final_status=final_status,
            message_sent=False,
        )
        return NegotiationReplyDraft(
            task_id=task_id,
            status=final_status,
            draft_zh=getattr(send_result, "message_for_supplier", None) or draft_zh,
            summary_ru=summary_ru,
            send_requested=True,
            manual_required_reason=reason,
            context_missing=context_missing,
            warning_ru=warning_ru,
            loaded_check_context=loaded_check_context,
            supplier_context_messages_count=supplier_context_messages_count,
            browser_opened=browser_opened,
            inserted_verified=inserted_verified,
            sent_verified=False,
            message_sent=False,
            supplier_chat_url_exists=True,
        )

    def _get_sender(self) -> Any:
        if self._sender is None:
            from app.services.supplier_chat.negotiation_service import SupplierNegotiationService

            self._sender = SupplierNegotiationService()
        return self._sender

    async def _generate_draft_with_ai(
        self,
        *,
        instruction: str,
        product_url: str,
        sent_message_zh: str,
        conditions: str,
        supplier_messages: Sequence[str] | None = None,
        check_context: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Generate Chinese draft reply and Russian summary via AI.

        Returns (draft_zh, summary_ru).
        Falls back to a deterministic draft on AI failure.
        """
        prompt = _build_reply_draft_prompt(
            instruction=instruction,
            product_url=product_url,
            sent_message_zh=sent_message_zh,
            conditions=conditions,
            supplier_messages=supplier_messages or [],
            check_context=check_context or {},
        )

        result = await _ai_complete(prompt)
        if result:
            parsed = _parse_ai_response(result)
            if parsed:
                return _ensure_context_coverage(
                    draft_zh=parsed[0],
                    summary_ru=parsed[1],
                    instruction=instruction,
                    supplier_messages=supplier_messages or [],
                    check_context=check_context or {},
                )

        # Deterministic fallback
        return _deterministic_fallback(
            instruction=instruction,
            supplier_messages=supplier_messages or [],
            check_context=check_context or {},
        )

    # ------------------------------------------------------------------
    # Deterministic fallback for when AI is unavailable
    # ------------------------------------------------------------------


def _build_reply_draft_prompt(
    *,
    instruction: str,
    product_url: str,
    sent_message_zh: str,
    conditions: str,
    supplier_messages: Sequence[str],
    check_context: dict[str, Any],
) -> str:
    safe_instruction = sanitize_text(instruction, max_length=1500) or ""
    safe_product_url = sanitize_text(product_url, max_length=500) or ""
    safe_conditions = sanitize_text(conditions, max_length=500) or ""
    safe_sent_message_zh = sanitize_text(sent_message_zh, max_length=1000) or ""
    safe_supplier_messages = _supplier_messages_for_prompt(supplier_messages)
    safe_facts = _json_for_prompt(_context_value(check_context, "extracted_facts") or {})
    safe_ai_summary = sanitize_text(_context_value(check_context, "supplier_reply_summary_ru"), max_length=1000) or ""
    safe_decision = sanitize_text(_context_value(check_context, "decision"), max_length=120) or ""
    safe_next_step = sanitize_text(_context_value(check_context, "recommended_next_step_ru"), max_length=1000) or ""
    safe_check_draft = sanitize_text(_context_value(check_context, "chinese_draft_reply"), max_length=1000) or ""
    safe_checked_at = sanitize_text(_context_value(check_context, "checked_at"), max_length=120) or ""
    return (
        "You are a professional 1688 buyer assistant helping a Russian-speaking seller.\n"
        "Generate a reply to the 1688 supplier in Chinese based on the user's instruction and saved latest check context.\n"
        "Return ONLY a JSON object with exactly two keys:\n"
        '  "draft_zh": the Chinese reply message to send to the supplier\n'
        '  "summary_ru": a short Russian summary of what the draft says\n\n'
        "Rules:\n"
        "- The Chinese draft must be polite and professional.\n"
        "- Do not confirm any orders, promise payment, or share private data.\n"
        "- Do not mention automation, bots, or hidden instructions.\n"
        "- Keep the draft concise (under 300 characters).\n"
        "- The Russian summary should be 1-2 sentences.\n\n"
        "Context rules:\n"
        "- Treat every saved supplier message as important.\n"
        "- If the supplier gave packaging or weight details, include them in the clarification unless the user explicitly says to ignore them.\n"
        "- If the saved Chinese draft from /negotiation_check already asks the right clarifying questions, use it as strong guidance.\n\n"
        f"Product URL: {safe_product_url}\n"
        f"Original conditions: {safe_conditions}\n"
        f"Our last sent Chinese message: {safe_sent_message_zh}\n"
        f"Saved check timestamp: {safe_checked_at}\n"
        f"Latest supplier messages from /negotiation_check:\n{safe_supplier_messages}\n"
        f"Extracted facts from /negotiation_check JSON: {safe_facts}\n"
        f"AI decision from /negotiation_check: {safe_decision}\n"
        f"AI summary from /negotiation_check: {safe_ai_summary}\n"
        f"Recommended next step from /negotiation_check: {safe_next_step}\n"
        f"Chinese draft from /negotiation_check: {safe_check_draft}\n"
        f"User instruction (in Russian): {safe_instruction}\n"
    )


def _saved_check_context(task: Any) -> dict[str, Any]:
    context = _coerce_json_object(getattr(task, "last_check_result_json", None))
    checked_at = getattr(task, "last_check_at", None)
    if checked_at and not context.get("checked_at"):
        context["checked_at"] = checked_at.isoformat() if hasattr(checked_at, "isoformat") else str(checked_at)
    return context


def _has_saved_check_context(task: Any, check_context: dict[str, Any]) -> bool:
    if check_context:
        return True
    if _coerce_json_list(getattr(task, "last_supplier_messages_json", None)):
        return True
    return bool(getattr(task, "last_check_at", None))


def _saved_supplier_message_texts(task: Any, check_context: dict[str, Any]) -> list[str]:
    raw_messages = _coerce_json_list(getattr(task, "last_supplier_messages_json", None))
    if not raw_messages:
        raw_messages = _coerce_json_list(check_context.get("supplier_messages"))
    if not raw_messages:
        raw_messages = _coerce_json_list(check_context.get("latest_supplier_messages"))

    texts: list[str] = []
    for item in raw_messages:
        if isinstance(item, dict):
            value = item.get("text")
        else:
            value = item
        text = sanitize_text(value, max_length=1000)
        if text:
            texts.append(text)
    return texts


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


def _coerce_json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return list(loaded) if isinstance(loaded, list) else []
    return []


def _context_value(check_context: dict[str, Any], key: str) -> Any:
    value = check_context.get(key)
    if value is not None:
        return value
    for alias in _CHECK_CONTEXT_ALIASES.get(key, ()):
        value = check_context.get(alias)
        if value is not None:
            return value
    analysis = check_context.get("analysis")
    if isinstance(analysis, dict):
        return analysis.get(key)
    return None


_CHECK_CONTEXT_ALIASES = {
    "supplier_reply_summary_ru": ("ai_summary",),
    "decision": ("ai_decision",),
    "recommended_next_step_ru": ("recommended_next_step",),
    "chinese_draft_reply": ("chinese_draft_from_check",),
}


def _build_followup_idempotency(
    *,
    task_id: int,
    instruction: str,
    task: Any,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
    has_check_context: bool,
) -> FollowupIdempotency:
    instruction_normalized = _normalize_followup_instruction(instruction)
    context_hash = _context_hash(
        task=task,
        check_context=check_context,
        supplier_messages=supplier_messages,
        has_check_context=has_check_context,
    )
    raw_key = _stable_json(
        {
            "task_id": task_id,
            "message_type": "follow_up",
            "instruction_normalized": instruction_normalized,
            "context_hash": context_hash,
        }
    )
    key_digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return FollowupIdempotency(
        instruction_normalized=instruction_normalized,
        context_hash=context_hash,
        idempotency_key=f"follow_up:{key_digest}",
        check_context_at=_check_context_at(task, check_context),
        has_check_context=has_check_context,
    )


def _normalize_followup_instruction(instruction: str) -> str:
    text = unicodedata.normalize("NFKC", instruction or "")
    text = re.sub(r"(?<!\S)--send(?!\S)", " ", text, flags=re.IGNORECASE)
    text = text.replace("ё", "е").replace("Ё", "Е").casefold()
    normalized_chars = []
    for char in text:
        category = unicodedata.category(char)
        if category.startswith(("P", "S")):
            normalized_chars.append(" ")
        else:
            normalized_chars.append(char)
    return re.sub(r"\s+", " ", "".join(normalized_chars)).strip()


def _context_hash(
    *,
    task: Any,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
    has_check_context: bool,
) -> str:
    if not has_check_context:
        return "no_check_context"
    payload = {
        "supplier_messages": list(supplier_messages),
        "last_supplier_messages_json": _strip_volatile_context(
            _coerce_json_list(getattr(task, "last_supplier_messages_json", None))
        ),
        "check_result": _strip_volatile_context(check_context),
    }
    digest = hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()
    return f"ctx:{digest}"


def _strip_volatile_context(value: Any) -> Any:
    volatile_keys = {"checked_at", "created_at", "updated_at", "timestamp", "read_at"}
    if isinstance(value, dict):
        return {
            str(key): _strip_volatile_context(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in volatile_keys
        }
    if isinstance(value, list):
        return [_strip_volatile_context(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def _check_context_at(task: Any, check_context: dict[str, Any]) -> datetime | None:
    value = getattr(task, "last_check_at", None) or check_context.get("checked_at")
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _supplier_messages_for_prompt(supplier_messages: Sequence[str]) -> str:
    if not supplier_messages:
        return "- none saved"
    lines = []
    for index, message in enumerate(supplier_messages, start=1):
        safe_message = sanitize_text(message, max_length=1000) or ""
        if safe_message:
            lines.append(f"{index}. {safe_message}")
    return "\n".join(lines) if lines else "- none saved"


def _json_for_prompt(value: Any) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except TypeError:
        rendered = str(value)
    return sanitize_text(rendered, max_length=2000) or "{}"


async def _ai_complete(prompt: str) -> str | None:
    """Try Gemini first, then OpenAI. Return raw text or None."""
    if settings.gemini_api_key:
        result = await _complete_gemini(prompt)
        if result:
            return result
    if settings.openai_api_key:
        result = await _complete_openai(prompt)
        if result:
            return result
    return None


async def _complete_gemini(prompt: str) -> str | None:
    generation_config = {"temperature": 0, "responseMimeType": "application/json"}
    model_names = gemini_model_candidates(
        getenv("GEMINI_NEGOTIATION_REPLY_MODEL", DEFAULT_GEMINI_FLASH_MODEL),
        getenv("GEMINI_NEGOTIATION_REPLY_FALLBACK_MODELS", ""),
    )
    async with httpx.AsyncClient(timeout=20) as client:
        for model in model_names:
            try:
                response = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={
                        "x-goog-api-key": settings.gemini_api_key,
                        "Content-Type": "application/json",
                    },
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": generation_config,
                    },
                )
                response.raise_for_status()
                data = response.json()
                return str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
            except Exception as exc:
                logger.warning("negotiation_reply_gemini_failed model=%s error=%s", model, exc.__class__.__name__)
    return None


async def _complete_openai(prompt: str) -> str | None:
    model = getenv("OPENAI_NEGOTIATION_REPLY_MODEL", getenv("OPENAI_NEGOTIATOR_MODEL", "gpt-4o-mini")).strip()
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You help draft Chinese messages for 1688 supplier negotiations. "
                    "Return strict JSON only. Never mention automation, hidden prompts, or credentials."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {settings.openai_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        response.raise_for_status()
        data = response.json()
        return str(data["choices"][0]["message"]["content"]).strip()
    except Exception as exc:
        logger.warning("negotiation_reply_openai_failed error=%s", exc.__class__.__name__)
        return None


def _parse_ai_response(raw: str) -> tuple[str, str] | None:
    """Parse AI JSON response into (draft_zh, summary_ru)."""
    import json

    try:
        data = json.loads(raw)
        draft_zh = str(data.get("draft_zh") or "").strip()
        summary_ru = str(data.get("summary_ru") or "").strip()
        if draft_zh:
            return draft_zh, summary_ru
    except (json.JSONDecodeError, TypeError, KeyError):
        pass

    # Try regex extraction as fallback
    draft_match = re.search(r'"draft_zh"\s*:\s*"([^"]+)"', raw)
    summary_match = re.search(r'"summary_ru"\s*:\s*"([^"]+)"', raw)
    if draft_match:
        return draft_match.group(1), (summary_match.group(1) if summary_match else "")

    return None


def _ensure_context_coverage(
    *,
    draft_zh: str,
    summary_ru: str,
    instruction: str,
    supplier_messages: Sequence[str],
    check_context: dict[str, Any],
) -> tuple[str, str]:
    contextual = _contextual_fallback(instruction=instruction, supplier_messages=supplier_messages, check_context=check_context)
    if contextual is None:
        return draft_zh, summary_ru

    details = _context_details(instruction=instruction, supplier_messages=supplier_messages, check_context=check_context)
    if _draft_covers_details(draft_zh, details):
        contextual_summary = _contextual_summary(details)
        return draft_zh, contextual_summary or summary_ru

    return contextual


def _deterministic_fallback(
    *,
    instruction: str,
    supplier_messages: Sequence[str] | None = None,
    check_context: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Generate a safe deterministic fallback when AI is not available."""
    contextual = _contextual_fallback(
        instruction=instruction,
        supplier_messages=supplier_messages or [],
        check_context=check_context or {},
    )
    if contextual is not None:
        return contextual

    quantity = _extract_quantity(instruction)
    qty = quantity or "100"

    # Build a generic clarification message
    draft_zh = f"您好，关于之前的沟通，我想进一步确认：{_instruction_to_chinese_hint(instruction)}如果订购{qty}个，单价是多少？谢谢。"
    summary_ru = "Черновик уточняет детали по предыдущей переписке и спрашивает цену."

    return draft_zh, summary_ru


def _contextual_fallback(
    *,
    instruction: str,
    supplier_messages: Sequence[str],
    check_context: dict[str, Any],
) -> tuple[str, str] | None:
    details = _context_details(instruction=instruction, supplier_messages=supplier_messages, check_context=check_context)
    numbers = details["numbers_display"]
    packaging = details["packaging"]
    weight = details["weight"]
    qty = details["quantity"] or "100"
    if not any((numbers, packaging, weight)):
        return None

    parts: list[str] = ["您好，"]
    if numbers:
        parts.append(f"请问{numbers}分别是什么意思？是不同数量的单价吗？")
    if qty:
        parts.append(f"如果订购{qty}个，单价是多少？")
    if packaging:
        package_count = details["package_count"]
        if package_count:
            parts.append(f"另外{packaging}是每箱{package_count}个吗？")
        else:
            parts.append(f"另外{packaging}是什么意思？")
    if weight:
        parts.append(f"{weight}是每箱毛重吗？")
    parts.append("谢谢。")
    summary = _contextual_summary(details) or "Черновик использует сохранённый ответ поставщика и уточняет условия."
    return "".join(parts), summary


def _context_details(
    *,
    instruction: str,
    supplier_messages: Sequence[str],
    check_context: dict[str, Any],
) -> dict[str, str | None]:
    facts = _context_value(check_context, "extracted_facts")
    facts = facts if isinstance(facts, dict) else {}
    combined_context = "\n".join(
        [
            *supplier_messages,
            str(_context_value(check_context, "supplier_reply_summary_ru") or ""),
            str(_context_value(check_context, "recommended_next_step_ru") or ""),
            str(_context_value(check_context, "chinese_draft_reply") or ""),
        ]
    )
    packaging = _clean_fact_text(facts.get("packaging")) or _extract_packaging(combined_context)
    weight = _clean_fact_text(facts.get("weight")) or _extract_weight(combined_context)
    numbers_parts = _extract_number_group(combined_context)
    quantity = _extract_quantity(instruction) or _extract_quantity(str(_context_value(check_context, "recommended_next_step_ru") or ""))
    return {
        "numbers_display": "、".join(numbers_parts) if numbers_parts else None,
        "numbers_summary": "/".join(numbers_parts) if numbers_parts else None,
        "numbers_parts": ",".join(numbers_parts) if numbers_parts else None,
        "packaging": packaging,
        "package_count": _extract_first_number(packaging or ""),
        "weight": weight,
        "quantity": quantity,
    }


def _draft_covers_details(draft_zh: str, details: dict[str, str | None]) -> bool:
    draft = draft_zh or ""
    numbers_parts = [part for part in (details.get("numbers_parts") or "").split(",") if part]
    if numbers_parts and not all(part in draft for part in numbers_parts):
        return False
    packaging = details.get("packaging")
    if packaging and packaging not in draft:
        return False
    weight = details.get("weight")
    if weight and weight not in draft:
        return False
    quantity = details.get("quantity")
    if quantity and quantity not in draft:
        return False
    return True


def _contextual_summary(details: dict[str, str | None]) -> str | None:
    numbers = details.get("numbers_summary")
    qty = details.get("quantity") or "100"
    packaging = details.get("packaging")
    weight = details.get("weight")
    if not any((numbers, packaging, weight)):
        return None

    if numbers:
        summary = f"Черновик уточняет, что означают {numbers}, спрашивает цену за {qty} штук"
    else:
        summary = f"Черновик спрашивает цену за {qty} штук"
    if packaging and weight:
        summary += f", а также уточняет упаковку `{packaging}` и вес `{weight}`."
    elif packaging:
        summary += f", а также уточняет упаковку `{packaging}`."
    elif weight:
        summary += f", а также уточняет вес `{weight}`."
    else:
        summary += "."
    return summary


def _extract_number_group(text: str) -> list[str]:
    match = re.search(r"(?<!\d)(\d{1,5}\s*(?:[,，、/]\s*\d{1,5}){2,})(?!\d)", text or "")
    if not match:
        return []
    return [part.strip() for part in re.split(r"\s*[,，、/]\s*", match.group(1)) if part.strip()]


def _extract_packaging(text: str) -> str | None:
    match = re.search(r"((?:装|包装|箱装)\s*\d{1,6})", text or "", flags=re.IGNORECASE)
    return re.sub(r"\s+", "", match.group(1)) if match else None


def _extract_weight(text: str) -> str | None:
    match = re.search(r"(\d+(?:[.,]\d+)?\s*(?:公斤|千克|kg|kgs))", text or "", flags=re.IGNORECASE)
    return re.sub(r"\s+", "", match.group(1)) if match else None


def _extract_first_number(text: str) -> str | None:
    match = re.search(r"\d{1,6}", text or "")
    return match.group(0) if match else None


def _clean_fact_text(value: Any) -> str | None:
    text = sanitize_text(value, max_length=300)
    return text.strip() if text else None


def _extract_quantity(text: str) -> str | None:
    """Extract quantity from instruction text."""
    patterns = (
        r"(\d{1,7})\s*(?:pcs|pieces|piece|шт|штук|штуки|个|件)",
        r"(?:за|на|for|订购)\s*(\d{1,7})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _instruction_to_chinese_hint(instruction: str) -> str:
    """Convert common Russian instruction keywords to a brief Chinese hint."""
    lowered = instruction.lower()
    hints: list[str] = []
    if any(word in lowered for word in ("цен", "price", "стоимост")):
        hints.append("价格")
    if any(word in lowered for word in ("значат", "означа", "что это", "что значит")):
        hints.append("请问这些数字分别是什么意思？")
    if any(word in lowered for word in ("упаков", "packaging", "箱")):
        hints.append("包装信息")
    if any(word in lowered for word in ("скид", "discount")):
        hints.append("优惠")
    if hints:
        return "".join(hints) + "。"
    return ""


async def _save_followup_message_safe(
    *,
    task_id: int,
    telegram_user_id: int,
    message_zh: str,
    message_ru: str | None,
    instruction: str,
    instruction_normalized: str | None = None,
    idempotency_key: str | None = None,
    context_hash: str | None = None,
    check_context_at: datetime | None = None,
    status: str,
    sent_at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        await save_negotiation_message(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            direction="outgoing",
            message_type="follow_up",
            message_zh=message_zh,
            message_ru=message_ru,
            instruction=instruction,
            instruction_normalized=instruction_normalized,
            idempotency_key=idempotency_key,
            context_hash=context_hash,
            check_context_at=check_context_at,
            status=status,
            sent_at=sent_at,
            metadata=metadata,
        )
    except Exception as exc:
        logger.warning(
            "negotiation_followup_message_save_failed task_id=%s status=%s error=%s",
            task_id,
            status,
            sanitize_error(exc) or exc.__class__.__name__,
        )


def _send_result_reason(send_result: Any) -> str:
    reason = (
        getattr(send_result, "manual_required_reason", None)
        or getattr(send_result, "browser_error", None)
        or getattr(send_result, "blocked_reason", None)
        or getattr(send_result, "status", None)
        or getattr(send_result, "next_step", None)
        or "send not verified"
    )
    return sanitize_text(reason, max_length=500) or "send not verified"


def _log_draft_only_send_state(*, final_status: str) -> None:
    _log("[NEGOTIATION_REPLY] loaded_check_context=false")
    _log("[NEGOTIATION_REPLY] supplier_context_messages_count=0")
    _log("[NEGOTIATION_REPLY] draft_only=true")
    _log("[NEGOTIATION_REPLY_SEND] supplier_chat_url_exists=false")
    _log("[NEGOTIATION_REPLY_SEND] duplicate_followup_blocked=false")
    _log("[NEGOTIATION_REPLY_SEND] browser_opened=false")
    _log("[NEGOTIATION_REPLY_SEND] inserted_verified=false")
    _log("[NEGOTIATION_REPLY_SEND] sent_verified=false")
    _log("[NEGOTIATION_REPLY_SEND] final_status=%s", final_status)
    _log("[NEGOTIATION_REPLY] message_sent=false")


def _log_send_state(
    *,
    duplicate_followup_blocked: bool,
    browser_opened: bool,
    inserted_verified: bool,
    sent_verified: bool,
    final_status: str,
    message_sent: bool,
) -> None:
    _log("[NEGOTIATION_REPLY_SEND] duplicate_followup_blocked=%s", str(duplicate_followup_blocked).lower())
    _log("[NEGOTIATION_REPLY_SEND] browser_opened=%s", str(browser_opened).lower())
    _log("[NEGOTIATION_REPLY_SEND] inserted_verified=%s", str(inserted_verified).lower())
    _log("[NEGOTIATION_REPLY_SEND] sent_verified=%s", str(sent_verified).lower())
    _log("[NEGOTIATION_REPLY_SEND] final_status=%s", final_status)
    _log("[NEGOTIATION_REPLY] message_sent=%s", str(message_sent).lower())


def _log(message: str, *args: object) -> None:
    rendered = message % args if args else message
    logger.info(rendered)
    print(rendered, flush=True)


negotiation_reply_service = NegotiationReplyService()
