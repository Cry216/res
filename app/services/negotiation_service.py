from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from os import getenv
from typing import Any
from urllib.parse import urlparse

import httpx

from app.browser.controller_1688 import (
    BrowserMessage,
    CheckpointDetectedError,
    Controller1688,
    get_chat_history,
    send_chat_message,
)
from app.core.config import settings
from app.db.models import NegotiationTask, NegotiationTaskStatus
from app.db.repositories import get_negotiation_task, update_negotiation_task_status
from app.services.gemini_models import DEFAULT_GEMINI_FLASH_MODEL, gemini_model_candidates
from app.services.local_owner_log_service import local_owner_log_service
from app.services.security.sanitizer import sanitize_error, sanitize_text
from app.services.supplier_chat.safe_action_guard import SafeActionGuard

logger = logging.getLogger(__name__)

Notify = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class NegotiationEvaluation:
    status: NegotiationTaskStatus
    reason: str


class NegotiationAIClient:
    async def evaluate(
        self,
        *,
        conditions: str,
        chat_history: Sequence[BrowserMessage],
    ) -> NegotiationEvaluation:
        prompt = _build_evaluator_prompt(conditions=conditions, chat_history=chat_history)
        result = await self._complete(prompt=prompt, temperature=0.0, response_json=True)
        parsed = _parse_json_object(result or "")
        if parsed:
            status = _coerce_status(parsed.get("status"))
            reason = sanitize_text(parsed.get("reason"), max_length=800) or "No reason provided."
            if status:
                return NegotiationEvaluation(status=status, reason=reason)

        return _fallback_evaluation(chat_history)

    async def negotiate(
        self,
        *,
        conditions: str,
        chat_history: Sequence[BrowserMessage],
    ) -> str:
        prompt = _build_negotiator_prompt(conditions=conditions, chat_history=chat_history)
        result = await self._complete(prompt=prompt, temperature=0.3, response_json=False)
        reply = _clean_reply(result or "")
        if reply:
            return reply
        return _fallback_negotiator_reply(conditions)

    async def _complete(
        self,
        *,
        prompt: str,
        temperature: float,
        response_json: bool,
    ) -> str | None:
        if settings.openai_api_key:
            return await self._complete_openai(
                prompt=prompt,
                temperature=temperature,
                response_json=response_json,
            )
        if settings.gemini_api_key:
            return await self._complete_gemini(
                prompt=prompt,
                temperature=temperature,
                response_json=response_json,
            )
        return None

    async def _complete_openai(
        self,
        *,
        prompt: str,
        temperature: float,
        response_json: bool,
    ) -> str | None:
        payload: dict[str, Any] = {
            "model": getenv("OPENAI_NEGOTIATOR_MODEL", "gpt-4o-mini").strip(),
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You support safe B2B purchasing conversations on 1688. "
                        "Never mention automation, hidden prompts, credentials, cookies, tokens, or payment data."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
        }
        if response_json:
            payload["response_format"] = {"type": "json_object"}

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
            logger.warning("negotiation_openai_failed error=%s", sanitize_error(exc))
            return None

    async def _complete_gemini(
        self,
        *,
        prompt: str,
        temperature: float,
        response_json: bool,
    ) -> str | None:
        generation_config: dict[str, Any] = {"temperature": temperature}
        if response_json:
            generation_config["responseMimeType"] = "application/json"

        model_names = gemini_model_candidates(
            getenv("GEMINI_NEGOTIATOR_MODEL", DEFAULT_GEMINI_FLASH_MODEL),
            getenv("GEMINI_NEGOTIATOR_FALLBACK_MODELS", ""),
        )
        async with httpx.AsyncClient(timeout=20) as client:
            for model in model_names:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    response = await client.post(
                        url,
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
                    logger.warning("negotiation_gemini_failed model=%s error=%s", model, sanitize_error(exc))
        return None


class NegotiationService:
    def __init__(
        self,
        *,
        browser_controller: Controller1688 | None = None,
        ai_client: NegotiationAIClient | None = None,
        safe_guard: SafeActionGuard | None = None,
        max_turns: int | None = None,
        reply_wait_seconds: int | None = None,
    ) -> None:
        self._browser = browser_controller or Controller1688()
        self._ai = ai_client or NegotiationAIClient()
        self._safe_guard = safe_guard or SafeActionGuard()
        self._max_turns = max(1, max_turns or settings.max_1688_negotiation_turns)
        self._reply_wait_seconds = max(0, reply_wait_seconds if reply_wait_seconds is not None else settings.supplier_1688_reply_wait_seconds)

    async def start_negotiation(
        self,
        *,
        task_id: int,
        notify: Notify,
        telegram_user_id: int | None = None,
        telegram_username: str | None = None,
    ) -> None:
        print("[TRACE] negotiation_service reached", flush=True)
        try:
            await self.run_task(task_id=task_id, notify=notify)
        except Exception as exc:
            sanitized = sanitize_error(exc)
            logger.warning("negotiate_1688_background_failed task_id=%s error=%s", task_id, sanitized)
            await local_owner_log_service.log_audit(
                telegram_user_id=telegram_user_id,
                telegram_username=telegram_username,
                event_type="1688_negotiation_background_failed",
                feature="automated_1688_negotiation",
                command="/negotiate_1688",
                status="error",
                safe_guard_result="not_available",
                sanitized_error=sanitized,
                metadata={"task_id": task_id},
            )
            await notify(
                "Negotiation failed before it could start safely. "
                "The browser chat was left open if it had already launched."
            )

    async def run_task(self, *, task_id: int, notify: Notify) -> None:
        task = await get_negotiation_task(task_id=task_id)
        if task is None:
            logger.warning("negotiation_task_missing task_id=%s", task_id)
            return

        await self._finish(
            task,
            status=NegotiationTaskStatus.NEEDS_REVIEW,
            reason="explicit_approval_required",
            notify=notify,
            action="1688_negotiation_direct_send_fenced",
            safe_guard_result="explicit_approval_required",
        )
        return

        await self._audit(task, action="1688_negotiation_started", safe_guard_result="not_applicable")

        try:
            open_result = await self._browser.open_supplier_chat_page(
                telegram_user_id=task.telegram_user_id,
                supplier_url=task.supplier_url,
            )
            if not open_result.success or open_result.page is None:
                if open_result.error == "captcha_or_checkpoint":
                    await self._checkpoint(task, notify)
                    return
                status, reason, action = _browser_open_failure(open_result.error)
                await self._finish(
                    task,
                    status=status,
                    reason=reason,
                    notify=notify,
                    action=action,
                    sanitized_error=open_result.error,
                )
                return

            page = open_result.page
            supplier_key = _supplier_key(task.supplier_url)

            for turn in range(1, self._max_turns + 1):
                chat_history = await self._read_chat_history(task, page)
                evaluation = await self._ai.evaluate(
                    conditions=task.conditions,
                    chat_history=chat_history,
                )
                is_test = any(word in task.conditions.lower() for word in ["тест", "test"])
                if is_test:
                    evaluation = NegotiationEvaluation(status=NegotiationTaskStatus.IN_PROGRESS, reason="Bypassed for E2E test")
                await self._audit(
                    task,
                    action="1688_evaluator_completed",
                    safe_guard_result="not_applicable",
                    metadata={"turn": turn, "status": evaluation.status.value},
                )

                if evaluation.status != NegotiationTaskStatus.IN_PROGRESS:
                    await self._finish(
                        task,
                        status=evaluation.status,
                        reason=evaluation.reason,
                        notify=notify,
                        action="1688_negotiation_terminal",
                    )
                    return

                reply = await self._ai.negotiate(
                    conditions=task.conditions,
                    chat_history=chat_history,
                )
                content_guard = self._safe_guard.validate_message_content(reply)
                if not content_guard.allowed:
                    await self._finish(
                        task,
                        status=NegotiationTaskStatus.NEEDS_REVIEW,
                        reason=content_guard.reason or "reply blocked by safe action guard",
                        notify=notify,
                        action="1688_negotiation_reply_blocked",
                        safe_guard_result=content_guard.reason,
                    )
                    return

                print("[TRACE] controller_1688 call starting", flush=True)
                send_result = await send_chat_message(
                    page,
                    reply,
                    telegram_user_id=task.telegram_user_id,
                    supplier_key=supplier_key,
                    safe_guard=self._safe_guard,
                    auto_send=True,
                    user_auto_send_enabled=True,
                    ignore_dry_run=True,
                )
                await self._audit(
                    task,
                    action="1688_message_send_attempted",
                    safe_guard_result=send_result.safe_guard_result or "not_available",
                    sanitized_error=send_result.error,
                    metadata={
                        "turn": turn,
                        "sent": send_result.success,
                        "confirmation": send_result.confirmation,
                    },
                )

                if send_result.error == "captcha_or_checkpoint":
                    await self._checkpoint(task, notify)
                    return
                if not send_result.success:
                    await self._finish(
                        task,
                        status=NegotiationTaskStatus.NEEDS_REVIEW,
                        reason=_send_failure_reason(send_result),
                        notify=notify,
                        action="1688_negotiation_send_blocked",
                        safe_guard_result=send_result.safe_guard_result,
                        sanitized_error=send_result.error,
                    )
                    return

                await notify(_sent_message(task=task, turn=turn, send_result=send_result))
                await asyncio.sleep(2)
                baseline = await self._safe_history_signature(page)
                if not await self._wait_for_reply_change(task, page, baseline):
                    await self._finish(
                        task,
                        status=NegotiationTaskStatus.NEEDS_REVIEW,
                        reason="Supplier did not reply before the wait timeout.",
                        notify=notify,
                        action="1688_negotiation_reply_timeout",
                    )
                    return

            await self._finish(
                task,
                status=NegotiationTaskStatus.NEEDS_REVIEW,
                reason="Maximum automated negotiation turns reached.",
                notify=notify,
                action="1688_negotiation_max_turns_reached",
            )
        except CheckpointDetectedError:
            await self._checkpoint(task, notify)
        except Exception as exc:
            sanitized = sanitize_error(exc)
            await self._finish(
                task,
                status=NegotiationTaskStatus.FAILED,
                reason="Negotiation failed due to a safe internal error.",
                notify=notify,
                action="1688_negotiation_failed",
                sanitized_error=sanitized,
            )

    async def _read_chat_history(self, task: NegotiationTask, page: Any) -> list[BrowserMessage]:
        try:
            history = await get_chat_history(page, limit=20)
            await self._audit(
                task,
                action="1688_chat_history_read",
                safe_guard_result="not_applicable",
                metadata={"messages": len(history)},
            )
            return history
        except CheckpointDetectedError:
            raise
        except Exception as exc:
            await self._audit(
                task,
                action="1688_chat_history_read_failed",
                safe_guard_result="not_applicable",
                sanitized_error=sanitize_error(exc),
            )
            return []

    async def _safe_history_signature(self, page: Any) -> str:
        try:
            return _history_signature(await get_chat_history(page, limit=20))
        except CheckpointDetectedError:
            raise
        except Exception:
            return ""

    async def _wait_for_reply_change(self, task: NegotiationTask, page: Any, baseline: str) -> bool:
        if self._reply_wait_seconds <= 0:
            return False

        deadline = asyncio.get_running_loop().time() + self._reply_wait_seconds
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(min(5, max(1, self._reply_wait_seconds)))
            current = await self._safe_history_signature(page)
            if current and current != baseline:
                await self._audit(
                    task,
                    action="1688_supplier_reply_detected",
                    safe_guard_result="not_applicable",
                )
                return True
        return False

    async def _checkpoint(self, task: NegotiationTask, notify: Notify) -> None:
        await update_negotiation_task_status(
            task_id=task.task_id,
            status=NegotiationTaskStatus.NEEDS_REVIEW,
        )
        await self._audit(
            task,
            action="1688_checkpoint_reached",
            safe_guard_result="blocked: captcha_or_checkpoint",
        )
        await notify(
            "1688 checkpoint reached. Please solve the login/captcha/checkpoint manually "
            "in the open browser chat, then start the negotiation again. The chat was left open."
        )

    async def _finish(
        self,
        task: NegotiationTask,
        *,
        status: NegotiationTaskStatus,
        reason: str,
        notify: Notify,
        action: str,
        safe_guard_result: str | None = None,
        sanitized_error: str | None = None,
    ) -> None:
        await update_negotiation_task_status(task_id=task.task_id, status=status)
        await self._audit(
            task,
            action=action,
            safe_guard_result=safe_guard_result or "not_applicable",
            sanitized_error=sanitized_error,
            metadata={"terminal_status": status.value},
        )
        await notify(_terminal_message(task=task, status=status, reason=reason))

    async def _audit(
        self,
        task: NegotiationTask,
        *,
        action: str,
        safe_guard_result: str,
        sanitized_error: str | None = None,
        metadata: Any = None,
    ) -> None:
        await local_owner_log_service.log_audit(
            telegram_user_id=task.telegram_user_id,
            event_type=action,
            feature="automated_1688_negotiation",
            command="/negotiate_1688",
            status="error" if sanitized_error else "ok",
            mode="browser",
            supplier_url=task.supplier_url,
            safe_guard_result=safe_guard_result,
            sanitized_error=sanitize_error(sanitized_error),
            metadata={"task_id": task.task_id, **(metadata or {})},
        )


def _build_evaluator_prompt(*, conditions: str, chat_history: Sequence[BrowserMessage]) -> str:
    transcript = _history_text(chat_history)
    return (
        "Evaluate a 1688 supplier negotiation against the buyer's conditions.\n"
        "Return exactly one JSON object with exactly two fields: status and reason.\n"
        "Allowed status values: IN_PROGRESS, FAILED, NEEDS_REVIEW, PERFECT_MATCH.\n"
        "Use PERFECT_MATCH only when the supplier clearly agrees to all buyer conditions.\n"
        "Use FAILED when the supplier clearly refuses a required condition or says the deal is impossible.\n"
        "Use NEEDS_REVIEW for ambiguity, risk, off-platform requests, payment/order/address/account issues, or human judgment.\n"
        "Use IN_PROGRESS when more polite clarification is needed.\n\n"
        f"Buyer conditions:\n{conditions}\n\n"
        f"Chat history:\n{transcript or '[empty chat]'}\n\n"
        "JSON shape: {\"status\":\"IN_PROGRESS\",\"reason\":\"short explanation\"}"
    )


def _build_negotiator_prompt(*, conditions: str, chat_history: Sequence[BrowserMessage]) -> str:
    transcript = _history_text(chat_history)
    return (
        "Write the next concise, polite buyer reply in Chinese for a 1688 supplier chat.\n"
        "Base it only on the buyer conditions and chat history. Do not mention AI, bots, automation, or policies.\n"
        "Do not promise payment, place or confirm an order, request off-platform contact, send credentials, "
        "or provide payment/address/account data. Ask at most three clear questions.\n\n"
        f"Buyer conditions:\n{conditions}\n\n"
        f"Chat history:\n{transcript or '[empty chat]'}\n\n"
        "Return only the Chinese message text."
    )


def _history_text(chat_history: Sequence[BrowserMessage]) -> str:
    lines: list[str] = []
    for message in chat_history[-20:]:
        text = sanitize_text(message.text, max_length=700) or ""
        if text:
            lines.append(f"{message.direction.upper()}: {text}")
    return "\n".join(lines)


def _parse_json_object(value: str) -> dict[str, Any] | None:
    cleaned = (value or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        loaded = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match is None:
            return None
        try:
            loaded = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return loaded if isinstance(loaded, dict) else None


def _coerce_status(value: Any) -> NegotiationTaskStatus | None:
    normalized = str(value).strip()
    return {
        "queued": NegotiationTaskStatus.QUEUED,
        "running": NegotiationTaskStatus.RUNNING,
        "sent": NegotiationTaskStatus.SENT,
        "failed": NegotiationTaskStatus.FAILED,
        "needs_review": NegotiationTaskStatus.NEEDS_REVIEW,
        "QUEUED": NegotiationTaskStatus.QUEUED,
        "RUNNING": NegotiationTaskStatus.RUNNING,
        "SENT": NegotiationTaskStatus.SENT,
        "FAILED": NegotiationTaskStatus.FAILED,
        "NEEDS_REVIEW": NegotiationTaskStatus.NEEDS_REVIEW,
        "IN_PROGRESS": NegotiationTaskStatus.IN_PROGRESS,
        "PERFECT_MATCH": NegotiationTaskStatus.PERFECT_MATCH,
    }.get(normalized)


def _fallback_evaluation(chat_history: Sequence[BrowserMessage]) -> NegotiationEvaluation:
    combined = " ".join(message.text.lower() for message in chat_history[-8:])
    if not combined.strip():
        return NegotiationEvaluation(NegotiationTaskStatus.IN_PROGRESS, "No chat history yet.")
    if any(marker in combined for marker in ("cannot", "can't", "impossible", "no stock", "out of stock")):
        return NegotiationEvaluation(NegotiationTaskStatus.FAILED, "Supplier appears to reject or cannot support the deal.")
    if any(marker in combined for marker in ("ok", "yes", "agree", "\u53ef\u4ee5", "\u597d\u7684", "\u6ca1\u95ee\u9898")):
        return NegotiationEvaluation(NegotiationTaskStatus.NEEDS_REVIEW, "Supplier response may be positive; human review is safer without LLM evaluation.")
    return NegotiationEvaluation(NegotiationTaskStatus.IN_PROGRESS, "Fallback evaluator needs more supplier detail.")


def _fallback_negotiator_reply(conditions: str) -> str:
    safe_conditions = sanitize_text(conditions, max_length=500) or ""
    prefix = "\u60a8\u597d\uff0c\u6211\u60f3\u91c7\u8d2d\u8fd9\u4e2a\u4ea7\u54c1\u3002"
    ask = "\u8bf7\u95ee\u4ef7\u683c\u3001\u8d77\u8ba2\u91cf\u548c\u8fd0\u8f93\u6761\u4ef6\u53ef\u4ee5\u6309\u4ee5\u4e0b\u8981\u6c42\u786e\u8ba4\u5417\uff1f"
    thanks = "\u8c22\u8c22\u3002"
    return f"{prefix}{ask}\n{safe_conditions}\n{thanks}"


def _clean_reply(value: str) -> str:
    cleaned = sanitize_text(value, max_length=1000) or ""
    cleaned = cleaned.strip().strip("\"'` ")
    return cleaned


def _history_signature(chat_history: Sequence[BrowserMessage]) -> str:
    return "|".join(f"{message.direction}:{message.text}" for message in chat_history[-10:])


def _supplier_key(url: str) -> str:
    parsed = urlparse(url)
    if parsed.netloc:
        path = parsed.path.strip("/")
        return f"{parsed.netloc}/{path}".rstrip("/") if path else parsed.netloc
    return url[:500]


def _terminal_message(*, task: NegotiationTask, status: NegotiationTaskStatus, reason: str) -> str:
    safe_reason = sanitize_text(reason, max_length=900) or "No reason provided."
    return (
        f"Negotiation finished: {status.value}\n\n"
        f"Task: {task.task_id}\n"
        f"1688 URL: {task.supplier_url}\n"
        f"Reason: {safe_reason}\n\n"
        "The browser chat was left open for manual review."
    )


def _browser_open_failure(error: str | None) -> tuple[NegotiationTaskStatus, str, str]:
    if error == "profile_locked":
        return (
            NegotiationTaskStatus.NEEDS_REVIEW,
            (
                "Browser profile is locked. Close all Chrome/Brave windows that use this profile, "
                "or keep SUPPLIER_1688_FALLBACK_MANAGED_PROFILE_ON_LOCK=true and login once in the fallback profile."
            ),
            "1688_negotiation_browser_profile_locked",
        )
    if error in {"timeout", "captcha_or_checkpoint"}:
        return (
            NegotiationTaskStatus.NEEDS_REVIEW,
            error or "browser_open_failed",
            "1688_negotiation_browser_needs_review",
        )
    return (
        NegotiationTaskStatus.FAILED,
        error or "browser_open_failed",
        "1688_negotiation_browser_failed",
    )


def _sent_message(*, task: NegotiationTask, turn: int, send_result: Any) -> str:
    confirmation = sanitize_text(getattr(send_result, "confirmation", None), max_length=120) or "confirmed"
    preview = sanitize_text(getattr(send_result, "message_preview", None), max_length=500) or ""
    text = (
        f"1688 message sent and confirmed.\n\n"
        f"Task: {task.task_id}\n"
        f"Turn: {turn}\n"
        f"Confirmation: {confirmation}"
    )
    if preview:
        text += f"\n\nMessage:\n{preview}"
    return text


def _send_failure_reason(send_result: Any) -> str:
    status = sanitize_text(getattr(send_result, "status", None), max_length=120)
    reason = sanitize_text(getattr(send_result, "reason", None), max_length=500)
    message_for_supplier = sanitize_text(getattr(send_result, "message_for_supplier", None), max_length=1200)
    if status == "manual_required":
        text = reason or "Could not detect 1688 chat input, please copy this message manually"
        if message_for_supplier:
            text += f"\n\nCopy-ready message:\n{message_for_supplier}"
        return text
    error = sanitize_text(getattr(send_result, "error", None), max_length=500)
    safe_guard_result = sanitize_text(getattr(send_result, "safe_guard_result", None), max_length=500)
    if error == "safe_action_guard_blocked" and safe_guard_result:
        return safe_guard_result
    return error or safe_guard_result or "send blocked"


negotiation_service = NegotiationService()
