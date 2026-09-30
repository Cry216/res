from __future__ import annotations

import asyncio
import random
from collections.abc import Mapping, Sequence
from typing import Any

from src.browser.im_automation import IMAutomation
from src.core.config import NegotiatorSettings, settings
from src.domain.negotiation import (
    DialogueMessage,
    NegotiationCriteria,
    NegotiationResult,
    NegotiationStatus,
    NegotiationTurnEvaluation,
    SOFT_STALL_MANAGER_CHECK_ZH,
)
from src.services.llm_client import DialogueLLM, NegotiationLLMClient

FIRST_GREETING_ZH = (
    "您好，我对这个产品感兴趣。请问可以介绍一下最小起订量、价格区间和包装信息吗？谢谢。"
)
CLOSING_MANAGER_CHECK_ZH = SOFT_STALL_MANAGER_CHECK_ZH

_CRITERIA_STATUS_ALIASES = {
    "target_quantity": "target_quantity_agreed",
    "target_quantity_agreed": "target_quantity_agreed",
    "quantity": "target_quantity_agreed",
    "quantity_agreed": "target_quantity_agreed",
    "target_quantity_available": "target_quantity_agreed",
    "free_shipping": "free_shipping_agreed",
    "require_free_shipping": "free_shipping_agreed",
    "free_shipping_agreed": "free_shipping_agreed",
    "shipping_free": "free_shipping_agreed",
    "discount": "discount_agreed",
    "require_discount": "discount_agreed",
    "discount_agreed": "discount_agreed",
}


class SupplierNegotiatorAgent:
    def __init__(
        self,
        *,
        browser: IMAutomation | None = None,
        llm: DialogueLLM | None = None,
        config: NegotiatorSettings = settings,
        criteria: NegotiationCriteria | Mapping[str, Any] | None = None,
    ) -> None:
        self._browser = browser or IMAutomation(config)
        self._llm = llm or NegotiationLLMClient(config)
        self._settings = config
        self._criteria = _coerce_criteria(criteria) if criteria is not None else None

    async def run(
        self,
        *,
        telegram_id: int,
        product_url: str,
        criteria: NegotiationCriteria | Mapping[str, Any] | None = None,
        resume_existing: bool = False,
        negotiation_prompt: str | None = None,
    ) -> NegotiationResult:
        return NegotiationResult(
            telegram_id=telegram_id,
            product_url=product_url,
            status="PENDING_HUMAN_REVIEW",
            summary="Automatic supplier messaging is disabled until this legacy worker is migrated to the task approval flow.",
            dialogue=[
                DialogueMessage(
                    direction="system",
                    text="explicit_approval_required",
                )
            ],
            error="explicit_approval_required",
        )
        effective_criteria = _coerce_criteria(criteria) if criteria is not None else self._criteria
        dialogue: list[DialogueMessage] = []
        seen_texts: set[str] = set()
        terminal_status: NegotiationStatus | None = None
        pending_supplier_reply: str | None = None

        async with self._browser.open_chat_session(
            telegram_id=telegram_id,
            product_url=product_url,
        ) as chat:
            if resume_existing:
                for message in await _maybe_get_existing_dialogue(chat):
                    normalized = _clean_next_message(message.text)
                    if not normalized:
                        continue
                    seen_texts.add(normalized)
                    dialogue.append(
                        DialogueMessage(
                            direction="agent" if message.direction == "agent" else "supplier",
                            text=normalized,
                        )
                    )
                if dialogue and dialogue[-1].direction == "supplier":
                    pending_supplier_reply = dialogue[-1].text

            if not dialogue:
                raise RuntimeError("legacy_autonomous_send_disabled")
                seen_texts.add(FIRST_GREETING_ZH)
                dialogue.append(DialogueMessage(direction="agent", text=FIRST_GREETING_ZH))

            for _turn_number in range(1, self._settings.max_negotiation_turns):
                if pending_supplier_reply is not None:
                    supplier_reply_text = pending_supplier_reply
                    pending_supplier_reply = None
                else:
                    supplier_reply = await chat.wait_for_supplier_reply(
                        seen_texts=seen_texts,
                        timeout_seconds=self._settings.supplier_reply_timeout_seconds,
                    )
                    if supplier_reply is None:
                        dialogue.append(
                            DialogueMessage(
                                direction="system",
                                text="Supplier reply timeout reached; negotiation stopped safely.",
                            )
                        )
                        break
                    supplier_reply_text = supplier_reply.text

                if supplier_reply_text not in seen_texts:
                    seen_texts.add(supplier_reply_text)
                    dialogue.append(DialogueMessage(direction="supplier", text=supplier_reply_text))

                await self._human_think_delay()
                if effective_criteria is None:
                    next_question = await self._llm.formulate_next_question(
                        supplier_reply=supplier_reply_text,
                        history=tuple(dialogue),
                        negotiation_prompt=negotiation_prompt,
                    )
                else:
                    evaluation = await self.evaluate_supplier_response(
                        supplier_reply=supplier_reply_text,
                        history=tuple(dialogue),
                        criteria=effective_criteria,
                        negotiation_prompt=negotiation_prompt,
                    )
                    criteria_status = _normalize_criteria_status(evaluation.criteria_status)

                    if self._should_stop_for_failed_criteria(
                        evaluation=evaluation,
                        criteria_status=criteria_status,
                        criteria=effective_criteria,
                    ):
                        stall_message = _soft_stall_message(evaluation)
                        raise RuntimeError("legacy_autonomous_send_disabled")
                        seen_texts.add(stall_message)
                        dialogue.append(
                            DialogueMessage(direction="agent", text=stall_message)
                        )
                        terminal_status = "PENDING_HUMAN_REVIEW"
                        break

                    if _supplier_agreed_to_required_terms(criteria_status, effective_criteria):
                        terminal_status = "SUCCESS_AGREED"
                        break

                    next_question = _clean_next_message(evaluation.next_message_cn)
                    if not next_question:
                        next_question = await self._llm.formulate_next_question(
                            supplier_reply=supplier_reply_text,
                            history=tuple(dialogue),
                            negotiation_prompt=negotiation_prompt,
                        )

                raise RuntimeError("legacy_autonomous_send_disabled")
                seen_texts.add(next_question)
                dialogue.append(DialogueMessage(direction="agent", text=next_question))

        summary = await self._llm.summarize_dialogue(
            dialogue=tuple(dialogue),
            language=self._settings.summary_language,
        )
        if isinstance(summary, bytes):
            summary = summary.decode("utf-8", errors="replace")
        elif isinstance(summary, str):
            summary = summary.encode("utf-8", errors="replace").decode("utf-8")
        status = terminal_status or (
            "completed" if any(item.direction == "supplier" for item in dialogue) else "partial"
        )
        return NegotiationResult(
            telegram_id=telegram_id,
            product_url=product_url,
            status=status,
            summary=summary,
            dialogue=dialogue,
        )

    async def open_active_chat(self, *, telegram_id: int, product_url: str) -> None:
        opener = getattr(self._browser, "open_active_chat", None)
        if not callable(opener):
            raise RuntimeError("manual_takeover_not_supported")
        await opener(telegram_id=telegram_id, product_url=product_url)

    async def _human_think_delay(self) -> None:
        min_delay = getattr(self._settings, "think_delay_min_seconds", 5.0)
        max_delay = max(min_delay, getattr(self._settings, "think_delay_max_seconds", 15.0))
        if min_delay == 0 and max_delay == 0:
            await asyncio.sleep(0)
            return
        await asyncio.sleep(random.uniform(5.0, 15.0))

    async def evaluate_supplier_response(
        self,
        *,
        supplier_reply: str,
        history: Sequence[DialogueMessage],
        criteria: NegotiationCriteria,
        negotiation_prompt: str | None = None,
    ) -> NegotiationTurnEvaluation:
        evaluator = getattr(self._llm, "evaluate_negotiation_turn", None)
        if callable(evaluator):
            raw_evaluation = await evaluator(
                supplier_reply=supplier_reply,
                history=history,
                criteria=criteria,
                negotiation_prompt=negotiation_prompt,
            )
            return NegotiationTurnEvaluation.model_validate(raw_evaluation)

        next_message = await self._llm.formulate_next_question(
            supplier_reply=supplier_reply,
            history=history,
            negotiation_prompt=negotiation_prompt,
        )
        return NegotiationTurnEvaluation(
            next_message_cn=next_message,
            criteria_status={},
            stop_negotiation=False,
        )

    def _should_stop_for_failed_criteria(
        self,
        *,
        evaluation: NegotiationTurnEvaluation,
        criteria_status: Mapping[str, bool],
        criteria: NegotiationCriteria,
    ) -> bool:
        if evaluation.stop_negotiation:
            return True
        if _has_rejected_required_term(criteria_status, criteria):
            return True
        return _rejected_condition_count(criteria_status) > criteria.max_allowed_failures


class SeniorTurnBasedNegotiatorAgent(SupplierNegotiatorAgent):
    pass


def dialogue_text(dialogue: Sequence[DialogueMessage]) -> str:
    return "\n".join(f"{item.direction}: {item.text}" for item in dialogue)


def _coerce_criteria(
    criteria: NegotiationCriteria | Mapping[str, Any],
) -> NegotiationCriteria:
    if isinstance(criteria, NegotiationCriteria):
        return criteria
    return NegotiationCriteria.model_validate(criteria)


def _normalize_criteria_status(criteria_status: Mapping[str, bool]) -> dict[str, bool]:
    normalized: dict[str, bool] = {}
    for raw_key, raw_value in criteria_status.items():
        key = _CRITERIA_STATUS_ALIASES.get(str(raw_key).strip().lower(), str(raw_key))
        value = bool(raw_value)
        if key in normalized:
            normalized[key] = normalized[key] and value
        else:
            normalized[key] = value
    return normalized


def _required_status_keys(criteria: NegotiationCriteria) -> tuple[str, ...]:
    keys = ["target_quantity_agreed"]
    if criteria.require_free_shipping:
        keys.append("free_shipping_agreed")
    if criteria.require_discount:
        keys.append("discount_agreed")
    return tuple(keys)


def _supplier_agreed_to_required_terms(
    criteria_status: Mapping[str, bool],
    criteria: NegotiationCriteria,
) -> bool:
    return all(criteria_status.get(key) is True for key in _required_status_keys(criteria))


def _has_rejected_required_term(
    criteria_status: Mapping[str, bool],
    criteria: NegotiationCriteria,
) -> bool:
    return any(criteria_status.get(key) is False for key in _required_status_keys(criteria))


def _rejected_condition_count(criteria_status: Mapping[str, bool]) -> int:
    return sum(1 for value in criteria_status.values() if value is False)


def _clean_next_message(value: str) -> str:
    cleaned = value.strip().strip("\"'` ")
    if len(cleaned) <= 500:
        return cleaned
    return cleaned[:500].rsplit(" ", maxsplit=1)[0].strip() or cleaned[:500].strip()


async def _maybe_get_existing_dialogue(chat: Any) -> list[Any]:
    getter = getattr(chat, "get_recent_messages", None)
    if not callable(getter):
        return []
    try:
        messages = await getter(limit=40)
    except Exception:
        return []
    return list(messages) if isinstance(messages, list) else []


def _soft_stall_message(evaluation: NegotiationTurnEvaluation) -> str:
    candidate = _clean_next_message(evaluation.next_message_cn)
    if _looks_like_soft_stall(candidate):
        return candidate
    return SOFT_STALL_MANAGER_CHECK_ZH


def _looks_like_soft_stall(message: str) -> bool:
    if not message:
        return False
    has_manager = any(token in message for token in ("\u7ecf\u7406", "\u8001\u677f"))
    has_later_reply = any(
        token in message
        for token in ("\u7a0d\u540e", "\u665a\u70b9", "\u56de\u590d", "\u518d\u8054\u7cfb")
    )
    return has_manager and has_later_reply
