from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from os import getenv
from typing import Any, Protocol, Sequence

import httpx

from app.core.config import settings
from app.services.negotiation_brain_service import (
    CanonicalDraftQuestionSelection,
    CanonicalDraftQuestionSlot,
    CanonicalDraftWording,
)
from app.services.gemini_models import DEFAULT_GEMINI_FLASH_MODEL, gemini_model_candidates
from app.services.security.sanitizer import sanitize_error, sanitize_text

logger = logging.getLogger(__name__)

ALLOWED_DECISIONS = {
    "WAIT_FOR_SUPPLIER",
    "CONTINUE_NEGOTIATION",
    "ASK_FOR_PRICE",
    "ASK_FOR_DISCOUNT",
    "ASK_FOR_MOQ",
    "ASK_FOR_PHOTOS",
    "ASK_FOR_PACKAGING",
    "ASK_FOR_SHIPPING",
    "NEEDS_HUMAN_REVIEW",
    "GOOD_DEAL",
    "BAD_DEAL",
}

FACT_KEYS = (
    "price",
    "currency",
    "moq",
    "discount",
    "packaging",
    "weight",
    "photos",
    "shipping",
    "production_time",
)


@dataclass(frozen=True, slots=True)
class RequestedReplyGoals:
    quantity: str | None
    destination_zh: str | None
    destination_ru: str | None
    fields: tuple[str, ...]


class ReplyAnalysisLLM(Protocol):
    async def analyze_reply_json(
        self,
        *,
        task: Any,
        last_sent_message_zh: str | None,
        supplier_reply_text: str,
        user_original_instruction: str | None,
        negotiation_memory_context: dict[str, Any] | None = None,
        missing_fields: list[str] | None = None,
    ) -> dict[str, Any] | None:
        ...


class CanonicalDraftWordingLLM(Protocol):
    async def rewrite_canonical_draft_json(
        self,
        *,
        canonical_draft_zh: str,
        canonical_question_variants: Sequence[dict[str, Any]],
        known_requirement_ids: Sequence[str],
        deferred_requirement_ids: Sequence[str],
        supplier_tone_text: str,
    ) -> dict[str, Any] | None:
        ...


@dataclass(frozen=True, slots=True)
class NegotiationReplyAnalysis:
    supplier_reply_summary_ru: str
    extracted_facts: dict[str, Any]
    missing_info: list[str]
    risk_notes: list[str]
    deal_score: int
    confidence: float
    decision: str
    reasoning_summary: str
    recommended_next_step_ru: str
    chinese_draft_reply: str
    draft_candidate_source: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "supplier_reply_summary_ru": self.supplier_reply_summary_ru,
            "extracted_facts": dict(self.extracted_facts),
            "missing_info": list(self.missing_info),
            "risk_notes": list(self.risk_notes),
            "deal_score": self.deal_score,
            "confidence": self.confidence,
            "decision": self.decision,
            "reasoning_summary": self.reasoning_summary,
            "recommended_next_step_ru": self.recommended_next_step_ru,
            "chinese_draft_reply": self.chinese_draft_reply,
            "draft_candidate_source": self.draft_candidate_source,
        }


class NegotiationReplyAnalyzer:
    def __init__(
        self,
        *,
        llm_client: ReplyAnalysisLLM | None = None,
        use_llm: bool | None = None,
    ) -> None:
        self._llm = llm_client or ConfiguredReplyAnalysisLLM()
        self._use_llm = bool(settings.openai_api_key or settings.gemini_api_key) if use_llm is None else use_llm

    async def analyze(
        self,
        *,
        task: Any,
        last_sent_message_zh: str | None,
        chat_messages: list[Any],
        user_original_instruction: str | None = None,
        negotiation_memory_context: dict[str, Any] | None = None,
        missing_fields: list[str] | None = None,
    ) -> NegotiationReplyAnalysis:
        supplier_messages = _supplier_messages_for_analysis(
            chat_messages,
            last_sent_message_zh=last_sent_message_zh,
        )
        if not supplier_messages:
            return _wait_for_supplier_analysis()

        supplier_reply_text = "\n".join(_message_text(message) for message in supplier_messages if _message_text(message))
        fallback = _fallback_analysis(
            task=task,
            supplier_reply_text=supplier_reply_text,
            user_original_instruction=user_original_instruction,
        )
        fallback = replace(fallback, draft_candidate_source="fallback")

        if self._use_llm:
            llm_payload = await self._safe_llm_payload(
                task=task,
                last_sent_message_zh=last_sent_message_zh,
                supplier_reply_text=supplier_reply_text,
                user_original_instruction=user_original_instruction,
                negotiation_memory_context=negotiation_memory_context,
                missing_fields=missing_fields,
            )
            if llm_payload:
                return _normalize_analysis_payload(
                    llm_payload,
                    fallback=fallback,
                    supplier_reply_text=supplier_reply_text,
                )

        return fallback

    async def rewrite_canonical_draft(
        self,
        *,
        canonical_draft_zh: str,
        question_slots: Sequence[CanonicalDraftQuestionSlot],
        known_requirement_ids: Sequence[str],
        deferred_requirement_ids: Sequence[str],
        supplier_messages: Sequence[Any],
    ) -> CanonicalDraftWording | None:
        """Rewrite established canonical meaning only; never synthesize negotiation truth."""

        canonical_draft = _clean_chinese_draft(canonical_draft_zh)
        if not canonical_draft or not self._use_llm:
            return None
        rewrite = getattr(self._llm, "rewrite_canonical_draft_json", None)
        if not callable(rewrite):
            return None
        supplier_tone_text = "\n".join(
            _message_text(message)
            for message in supplier_messages[-3:]
            if _message_text(message)
        )
        try:
            payload = await rewrite(
                canonical_draft_zh=canonical_draft,
                canonical_question_variants=[
                    {
                        "requirement_id": slot.requirement_id,
                        "canonical_question_zh": slot.canonical_question_zh,
                        "allowed_variants": [
                            {
                                "variant_id": variant.variant_id,
                                "chinese": variant.chinese,
                            }
                            for variant in slot.variants
                        ],
                    }
                    for slot in question_slots
                ],
                known_requirement_ids=tuple(known_requirement_ids),
                deferred_requirement_ids=tuple(deferred_requirement_ids),
                supplier_tone_text=sanitize_text(supplier_tone_text, max_length=1200) or "",
            )
        except Exception as exc:
            logger.warning("canonical_draft_wording_llm_failed error=%s", sanitize_error(exc))
            return None
        return _canonical_draft_wording_from_payload(payload, question_slots=question_slots)

    async def _safe_llm_payload(
        self,
        *,
        task: Any,
        last_sent_message_zh: str | None,
        supplier_reply_text: str,
        user_original_instruction: str | None,
        negotiation_memory_context: dict[str, Any] | None,
        missing_fields: list[str] | None,
    ) -> dict[str, Any] | None:
        try:
            return await self._llm.analyze_reply_json(
                task=task,
                last_sent_message_zh=last_sent_message_zh,
                supplier_reply_text=supplier_reply_text,
                user_original_instruction=user_original_instruction,
                negotiation_memory_context=negotiation_memory_context,
                missing_fields=missing_fields,
            )
        except Exception as exc:
            logger.warning("negotiation_reply_llm_failed error=%s", sanitize_error(exc))
            return None


class ConfiguredReplyAnalysisLLM:
    async def analyze_reply_json(
        self,
        *,
        task: Any,
        last_sent_message_zh: str | None,
        supplier_reply_text: str,
        user_original_instruction: str | None,
        negotiation_memory_context: dict[str, Any] | None = None,
        missing_fields: list[str] | None = None,
    ) -> dict[str, Any] | None:
        prompt = _build_analysis_prompt(
            task=task,
            last_sent_message_zh=last_sent_message_zh,
            supplier_reply_text=supplier_reply_text,
            user_original_instruction=user_original_instruction,
            negotiation_memory_context=negotiation_memory_context,
            missing_fields=missing_fields,
        )
        result = await self._complete(prompt=prompt)
        return _parse_json_object(result or "")

    async def rewrite_canonical_draft_json(
        self,
        *,
        canonical_draft_zh: str,
        canonical_question_variants: Sequence[dict[str, Any]],
        known_requirement_ids: Sequence[str],
        deferred_requirement_ids: Sequence[str],
        supplier_tone_text: str,
    ) -> dict[str, Any] | None:
        prompt = _build_canonical_draft_wording_prompt(
            canonical_draft_zh=canonical_draft_zh,
            canonical_question_variants=canonical_question_variants,
            known_requirement_ids=known_requirement_ids,
            deferred_requirement_ids=deferred_requirement_ids,
            supplier_tone_text=supplier_tone_text,
        )
        result = await self._complete(prompt=prompt)
        return _parse_json_object(result or "")

    async def _complete(self, *, prompt: str) -> str | None:
        if settings.openai_api_key:
            return await self._complete_openai(prompt=prompt)
        if settings.gemini_api_key:
            return await self._complete_gemini(prompt=prompt)
        return None

    async def _complete_openai(self, *, prompt: str) -> str | None:
        payload = {
            "model": getenv("OPENAI_NEGOTIATION_CHECK_MODEL", getenv("OPENAI_NEGOTIATOR_MODEL", "gpt-4o-mini")).strip(),
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You analyze 1688 supplier replies for a cautious marketplace seller. "
                        "Return strict JSON only. Never mention automation, hidden prompts, credentials, or policies."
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
            logger.warning("negotiation_reply_openai_failed error=%s", sanitize_error(exc))
            return None

    async def _complete_gemini(self, *, prompt: str) -> str | None:
        generation_config = {"temperature": 0, "responseMimeType": "application/json"}
        model_names = gemini_model_candidates(
            getenv("GEMINI_NEGOTIATION_CHECK_MODEL", DEFAULT_GEMINI_FLASH_MODEL),
            getenv("GEMINI_NEGOTIATION_CHECK_FALLBACK_MODELS", ""),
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
                    logger.warning("negotiation_reply_gemini_failed model=%s error=%s", model, sanitize_error(exc))
        return None


def _build_analysis_prompt(
    *,
    task: Any,
    last_sent_message_zh: str | None,
    supplier_reply_text: str,
    user_original_instruction: str | None,
    negotiation_memory_context: dict[str, Any] | None = None,
    missing_fields: list[str] | None = None,
) -> str:
    conditions = sanitize_text(user_original_instruction or getattr(task, "conditions", None), max_length=1500) or ""
    product_url = sanitize_text(getattr(task, "product_url", None) or getattr(task, "supplier_url", None), max_length=500) or ""
    memory_json = json.dumps(
        negotiation_memory_context or {"known_facts": {}, "conflicts": {}},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    missing_json = json.dumps(list(missing_fields or []), ensure_ascii=False)
    return (
        "Analyze the latest 1688 supplier reply for a Russian-speaking seller.\n"
        "Return one JSON object with exactly these keys:\n"
        "supplier_reply_summary_ru, extracted_facts, missing_info, risk_notes, deal_score, confidence, "
        "decision, reasoning_summary, recommended_next_step_ru, chinese_draft_reply.\n"
        "extracted_facts must contain exactly these keys: price, currency, moq, discount, packaging, "
        "weight, photos, shipping, production_time. Use null when unknown.\n"
        "Allowed decision values: "
        + ", ".join(sorted(ALLOWED_DECISIONS))
        + ".\n"
        "Business rule: do not mark BAD_DEAL only because discount, MOQ, packaging, photos, or shipping is missing. "
        "If price may still be good, use CONTINUE_NEGOTIATION or NEEDS_HUMAN_REVIEW. "
        "1688 slang and attachment note: 亲/亲亲/宝贝 are standard polite marketplace address (like 'dear'), never "
        "romantic; bracketed markers [图片]/[视频]/[语音]/[文件] mean the supplier sent a photo/video/voice/file "
        "attachment with no text — mention the attachment in the summary, never invent its content, and recommend "
        "asking about it only when a requested detail depends on it. "
        "Analyze the supplier reply against the buyer original instruction, not as a generic chat. "
        "The summary must clearly say which requested details are still missing. "
        "The Chinese draft must ask only for missing important details from the buyer original instruction. "
        "Treat deterministic negotiation memory as authoritative. Do not ask for any known fact. "
        "Ask only fields listed in missing_fields, except that memory conflicts may be clarified explicitly. "
        "If the supplier says they already answered above, refer to known facts and ask only unresolved missing_fields. "
        "Do not add MOQ, packaging, weight, photos, or discount questions unless the buyer asked for them. "
        "If the supplier already answered a requested detail, do not ask it again unless the answer is unclear. "
        "Adapt to supplier context and do not repeat an already answered or rejected delivery path. "
        "If direct international delivery is rejected, ask about a China domestic warehouse/freight forwarder only when "
        "china_forwarder_shipping is still missing. If that route is already known, do not ask it again. "
        "If unclear, ask one clear follow-up question. The Chinese draft must be concise and must not confirm an order, "
        "promise payment, request off-platform contact, or send private data. Do not auto-send anything.\n\n"
        f"Product URL: {product_url}\n"
        f"Buyer original instruction: {conditions}\n"
        f"Our last sent Chinese message: {last_sent_message_zh or ''}\n"
        f"Deterministic negotiation memory: {memory_json}\n"
        f"missing_fields: {missing_json}\n"
        f"Latest supplier reply text:\n{supplier_reply_text}\n"
    )


def _build_canonical_draft_wording_prompt(
    *,
    canonical_draft_zh: str,
    canonical_question_variants: Sequence[dict[str, Any]],
    known_requirement_ids: Sequence[str],
    deferred_requirement_ids: Sequence[str],
    supplier_tone_text: str,
) -> str:
    """Ask the model to select trusted wording only; the canonical draft remains the contract."""

    return (
        "Select one allowed application-owned wording variant for each canonical requirement.\n"
        "Return exactly one JSON object with one key: questions.\n"
        "questions must be an array of objects with exactly requirement_id and variant_id.\n"
        "Return exactly one question for every canonical requirement_id, with no missing, extra, or duplicate IDs.\n"
        "variant_id must be one of that requirement's supplied allowed_variants.\n"
        "Never write Chinese or any other free-form text in the response.\n"
        "Do not extract facts or decide what is known, missing, accepted, refused, or recommended.\n\n"
        "The application, not you, adds the greeting, deferred acknowledgement, and closing.\n\n"
        f"Canonical deterministic Chinese draft for meaning only:\n{canonical_draft_zh}\n\n"
        f"Canonical question slots and allowed variants: {json.dumps(list(canonical_question_variants), ensure_ascii=False)}\n"
        f"Canonical known requirement IDs: {json.dumps(list(known_requirement_ids), ensure_ascii=False)}\n"
        f"Canonical deferred requirement IDs: {json.dumps(list(deferred_requirement_ids), ensure_ascii=False)}\n"
        f"Latest supplier messages, for tone only:\n{supplier_tone_text}\n"
    )


def _canonical_draft_wording_from_payload(
    payload: object,
    *,
    question_slots: Sequence[CanonicalDraftQuestionSlot],
) -> CanonicalDraftWording | None:
    if not isinstance(payload, dict) or set(payload) != {"questions"}:
        return None
    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list):
        return None
    allowed_variants_by_requirement_id = {
        slot.requirement_id: {variant.variant_id for variant in slot.variants}
        for slot in question_slots
    }
    questions: list[CanonicalDraftQuestionSelection] = []
    seen_requirement_ids: set[str] = set()
    for raw_question in raw_questions:
        if not isinstance(raw_question, dict) or set(raw_question) != {"requirement_id", "variant_id"}:
            return None
        requirement_id = sanitize_text(raw_question.get("requirement_id"), max_length=300) or ""
        variant_id = sanitize_text(raw_question.get("variant_id"), max_length=300) or ""
        if (
            not requirement_id
            or not variant_id
            or requirement_id in seen_requirement_ids
            or variant_id not in allowed_variants_by_requirement_id.get(requirement_id, set())
        ):
            return None
        seen_requirement_ids.add(requirement_id)
        questions.append(
            CanonicalDraftQuestionSelection(
                requirement_id=requirement_id,
                variant_id=variant_id,
            )
        )
    if seen_requirement_ids != set(allowed_variants_by_requirement_id):
        return None
    return CanonicalDraftWording(questions=tuple(questions))


def _supplier_messages_for_analysis(
    chat_messages: list[Any],
    *,
    last_sent_message_zh: str | None,
) -> list[Any]:
    supplier_messages = [
        message
        for message in chat_messages
        if _sender_guess(message) == "supplier" and _message_type(message) == "message" and _message_text(message)
    ]
    if supplier_messages:
        return supplier_messages

    fallback_messages = [
        message
        for message in chat_messages
        if _sender_guess(message) == "unknown"
        and _message_type(message) == "message"
        and _message_text(message)
        and not _messages_match(_message_text(message), last_sent_message_zh or "")
    ]
    return fallback_messages[-1:] if fallback_messages else []


def _wait_for_supplier_analysis() -> NegotiationReplyAnalysis:
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru="Ответа поставщика пока нет.",
        extracted_facts=_empty_facts(),
        missing_info=[],
        risk_notes=[],
        deal_score=0,
        confidence=0.95,
        decision="WAIT_FOR_SUPPLIER",
        reasoning_summary="В чате не найдено новых сообщений от поставщика после нашего последнего сообщения.",
        recommended_next_step_ru="Проверить чат позже.",
        chinese_draft_reply="",
    )


def _fallback_analysis(
    *,
    task: Any,
    supplier_reply_text: str,
    user_original_instruction: str | None,
) -> NegotiationReplyAnalysis:
    facts = _extract_facts(supplier_reply_text)
    goals = _requested_reply_goals(task=task, user_original_instruction=user_original_instruction)
    missing_goal_fields = _missing_requested_goal_fields(facts, goals)
    missing_info = list(missing_goal_fields) if missing_goal_fields else _missing_info(facts)
    risk_notes = _risk_notes(supplier_reply_text)
    quantity = goals.quantity or _extract_quantity(
        " ".join([user_original_instruction or "", getattr(task, "conditions", "") or ""])
    )
    unclear = _is_unclear_reply(supplier_reply_text, facts)
    asks_clarification = _supplier_asks_clarification(supplier_reply_text)
    clear_rejection = _clear_rejection(supplier_reply_text)
    international_shipping_refused = _direct_international_shipping_refused(supplier_reply_text)

    ambiguous_packaging = _ambiguous_numeric_packaging_context(supplier_reply_text, facts)
    if ambiguous_packaging:
        return _ambiguous_numeric_packaging_analysis(
            facts=facts,
            quantity=quantity,
            numbers=ambiguous_packaging["numbers"],
            packaging=ambiguous_packaging.get("packaging"),
            package_count=ambiguous_packaging.get("package_count"),
            weight=ambiguous_packaging.get("weight"),
        )

    if international_shipping_refused and _goals_include_delivery(goals):
        return _direct_international_shipping_refusal_analysis(
            facts=facts,
            goals=goals,
            quantity=quantity,
        )

    if missing_goal_fields and not clear_rejection:
        return _requested_goal_missing_analysis(
            facts=facts,
            goals=goals,
            missing_fields=missing_goal_fields,
            risk_notes=risk_notes,
            unclear=unclear,
        )

    if _generic_lowest_price_without_details(supplier_reply_text, facts):
        return _generic_lowest_price_without_details_analysis(facts=facts, quantity=quantity)

    if _supplier_available_reply(supplier_reply_text) and not any(facts.get(key) for key in FACT_KEYS) and not risk_notes:
        return _supplier_available_analysis(facts=facts, quantity=quantity)

    if clear_rejection:
        decision = "BAD_DEAL"
    elif risk_notes:
        decision = "NEEDS_HUMAN_REVIEW"
    elif unclear:
        decision = "NEEDS_HUMAN_REVIEW"
    elif asks_clarification and not any(facts.get(key) for key in FACT_KEYS):
        decision = "CONTINUE_NEGOTIATION"
    elif facts["price"] and not facts["discount"]:
        decision = "ASK_FOR_DISCOUNT"
    elif not facts["price"]:
        decision = "ASK_FOR_PRICE"
    elif not facts["moq"]:
        decision = "ASK_FOR_MOQ"
    elif not facts["packaging"]:
        decision = "ASK_FOR_PACKAGING"
    else:
        decision = "CONTINUE_NEGOTIATION"

    summary = _summary_ru(supplier_reply_text, facts, asks_clarification=asks_clarification, unclear=unclear)
    recommended = _recommended_next_step(decision, facts, quantity=quantity, unclear=unclear)
    draft = _build_chinese_draft(decision, facts, quantity=quantity, asks_clarification=asks_clarification)
    confidence = _confidence_for(facts, unclear=unclear, risk_notes=risk_notes)

    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=summary,
        extracted_facts=facts,
        missing_info=missing_info,
        risk_notes=risk_notes,
        deal_score=_deal_score(facts, risk_notes=risk_notes, clear_rejection=clear_rejection),
        confidence=confidence,
        decision=decision,
        reasoning_summary=_reasoning_summary(decision, facts, unclear=unclear),
        recommended_next_step_ru=recommended,
        chinese_draft_reply=draft,
    )


def _ambiguous_numeric_packaging_analysis(
    *,
    facts: dict[str, Any],
    quantity: str | None,
    numbers: str,
    packaging: str | None,
    package_count: str | None,
    weight: str | None,
) -> NegotiationReplyAnalysis:
    qty = quantity or "100"
    facts = dict(facts)
    if packaging:
        facts["packaging"] = packaging
    if weight:
        facts["weight"] = weight

    packaging_summary = f", а также указал упаковку {package_count} штук" if package_count else ""
    weight_summary = f" и вес {_weight_ru_text(weight)}" if weight else ""
    packaging_question = (
        f"另外{packaging}是每箱{package_count}个吗？" if packaging and package_count else "另外包装是每箱多少个？"
    )
    weight_question = f"{weight}是每箱毛重吗？" if weight else ""
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=(
            f"Поставщик ответил числами {numbers}{packaging_summary}{weight_summary}. "
            f"Нужно уточнить, что означают {numbers.replace(', ', '/')}: цены, варианты или количество."
        ),
        extracted_facts=facts,
        missing_info=["price", "MOQ", "discount"],
        risk_notes=[],
        deal_score=35,
        confidence=0.55,
        decision="NEEDS_HUMAN_REVIEW",
        reasoning_summary="Ответ содержит коммерческие числа без пояснения, поэтому безопаснее уточнить смысл перед следующим шагом.",
        recommended_next_step_ru=(
            f"Уточнить, что означают {numbers}, и запросить точную цену за {qty} штук."
        ),
        chinese_draft_reply=(
            f"您好，请问{numbers.replace(', ', '、')}分别是什么意思？是不同数量的单价吗？"
            f"如果订购{qty}个，单价是多少？{packaging_question}{weight_question}"
        ),
    )


def _supplier_available_analysis(*, facts: dict[str, Any], quantity: str | None) -> NegotiationReplyAnalysis:
    qty = quantity or "100"
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru="Поставщик ответил, что он на связи, но пока не дал цену или детали.",
        extracted_facts=facts,
        missing_info=["price", "MOQ", "packaging"],
        risk_notes=[],
        deal_score=20,
        confidence=0.7,
        decision="CONTINUE_NEGOTIATION",
        reasoning_summary="Поставщик подтвердил, что он на связи; нужно повторить конкретный коммерческий вопрос.",
        recommended_next_step_ru=f"Повторить конкретный вопрос о цене за {qty} штук и упаковке.",
        chinese_draft_reply=f"您好，谢谢回复。请问如果订购{qty}个，单价是多少？包装尺寸、毛重和每箱数量是多少？",
    )


def _generic_lowest_price_without_details(text: str, facts: dict[str, Any]) -> bool:
    if any(facts.get(key) for key in ("price", "shipping", "production_time")):
        return False
    clean = _clean_text(text)
    has_lowest_price = _contains_any(clean, ("\u6700\u4f4e\u4ef7", "\u6700\u4f4e\u4ef7\u683c"))
    has_greeting = _contains_any(clean, ("\u6b22\u8fce\u5149\u4e34", "\u4eb2", "hello", "welcome"))
    return has_lowest_price and has_greeting


def _generic_lowest_price_without_details_analysis(
    *,
    facts: dict[str, Any],
    quantity: str | None,
) -> NegotiationReplyAnalysis:
    qty = quantity or "10"
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=(
            "Поставщик не дал конкретную цену, срок отправки или стоимость доставки. "
            "Он только поприветствовал и написал общую фразу про минимальную цену."
        ),
        extracted_facts=facts,
        missing_info=["price", "shipping", "production_time"],
        risk_notes=[],
        deal_score=15,
        confidence=0.85,
        decision="ASK_FOR_PRICE",
        reasoning_summary=(
            "В ответе нет конкретной цены, стоимости доставки в Казахстан или срока отправки."
        ),
        recommended_next_step_ru=(
            "Повторно запросить точную цену, стоимость доставки в Казахстан и срок отправки."
        ),
        chinese_draft_reply=(
            f"您好，请问订购{qty}个的具体单价是多少？"
            "发货到哈萨克斯坦的运费是多少？发货时间大概多久？谢谢。"
        ),
    )


def _requested_goal_missing_analysis(
    *,
    facts: dict[str, Any],
    goals: RequestedReplyGoals,
    missing_fields: list[str],
    risk_notes: list[str],
    unclear: bool,
) -> NegotiationReplyAnalysis:
    decision = _decision_for_missing_goal_fields(missing_fields)
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=_requested_goal_summary_ru(facts=facts, goals=goals, missing_fields=missing_fields),
        extracted_facts=facts,
        missing_info=list(missing_fields),
        risk_notes=risk_notes,
        deal_score=_deal_score(facts, risk_notes=risk_notes, clear_rejection=False),
        confidence=_confidence_for(facts, unclear=unclear, risk_notes=risk_notes),
        decision=decision,
        reasoning_summary=_requested_goal_reasoning_ru(missing_fields),
        recommended_next_step_ru=_requested_goal_recommended_ru(goals=goals, missing_fields=missing_fields),
        chinese_draft_reply=_build_requested_goal_chinese_draft(goals=goals, missing_fields=missing_fields),
    )


def _normalize_analysis_payload(
    payload: dict[str, Any],
    *,
    fallback: NegotiationReplyAnalysis,
    supplier_reply_text: str,
) -> NegotiationReplyAnalysis:
    if _should_prefer_fallback_for_ambiguous_numeric_reply(supplier_reply_text):
        return fallback

    facts = _normalize_facts(payload.get("extracted_facts"), fallback.extracted_facts)
    decision = str(payload.get("decision") or fallback.decision).strip()
    if decision not in ALLOWED_DECISIONS:
        decision = fallback.decision
    if decision == "BAD_DEAL" and not _clear_rejection(supplier_reply_text):
        decision = "CONTINUE_NEGOTIATION" if facts.get("price") else "NEEDS_HUMAN_REVIEW"

    draft = _clean_chinese_draft(str(payload.get("chinese_draft_reply") or ""))
    draft_candidate_source = "llm"
    if decision != "WAIT_FOR_SUPPLIER" and not draft:
        draft = fallback.chinese_draft_reply
        draft_candidate_source = "fallback"
    if decision == "WAIT_FOR_SUPPLIER":
        draft = ""

    if _should_prefer_goal_fallback_payload(draft, fallback):
        return fallback
    if _should_prefer_direct_shipping_refusal_fallback(
        draft=draft,
        fallback=fallback,
        supplier_reply_text=supplier_reply_text,
    ):
        return fallback

    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=sanitize_text(payload.get("supplier_reply_summary_ru"), max_length=800)
        or fallback.supplier_reply_summary_ru,
        extracted_facts=facts,
        missing_info=_string_list(payload.get("missing_info")) or fallback.missing_info,
        risk_notes=_string_list(payload.get("risk_notes")) or fallback.risk_notes,
        deal_score=_clamp_int(payload.get("deal_score"), minimum=0, maximum=100, default=fallback.deal_score),
        confidence=_clamp_float(payload.get("confidence"), minimum=0, maximum=1, default=fallback.confidence),
        decision=decision,
        reasoning_summary=sanitize_text(payload.get("reasoning_summary"), max_length=800) or fallback.reasoning_summary,
        recommended_next_step_ru=sanitize_text(payload.get("recommended_next_step_ru"), max_length=800)
        or fallback.recommended_next_step_ru,
        chinese_draft_reply=draft,
        draft_candidate_source=draft_candidate_source,
    )


def _requested_reply_goals(*, task: Any, user_original_instruction: str | None) -> RequestedReplyGoals:
    source = _clean_text(
        " ".join(
            str(part)
            for part in (
                user_original_instruction,
                getattr(task, "conditions", None),
                getattr(task, "sent_message_zh", None),
            )
            if part
        )
    )
    fields: list[str] = []

    def add(field: str) -> None:
        if field not in fields:
            fields.append(field)

    if _contains_any(source, ("price", "unit price", "exact price", "цена", "цену", "单价", "价格", "报价")):
        add("price")

    shipping_requested = _contains_any(
        source,
        (
            "shipping",
            "delivery",
            "freight",
            "dispatch",
            "достав",
            "логист",
            "отправ",
            "运费",
            "物流",
            "发货",
            "快递",
        ),
    )
    if shipping_requested:
        add("shipping_cost")
        add("production_time")

    if _contains_any(
        source,
        ("delivery method", "shipping method", "logistics method", "способ", "вариант доставки", "物流方式", "运输方式"),
    ):
        add("shipping_method")

    if _contains_any(source, ("moq", "minimum", "min order", "минималь", "起订", "起批", "最少")):
        add("moq")
    if _contains_any(source, ("packaging", "package", "carton", "упаков", "короб", "размер", "包装", "箱规", "每箱", "尺寸")):
        add("packaging")
    if _contains_any(source, ("weight", "gross weight", "вес", "кг", "kg", "毛重", "重量")):
        add("weight")
    if _contains_any(source, ("discount", "скид", "дешев", "优惠", "折扣", "便宜")):
        add("discount")
    if _contains_any(source, ("photo", "picture", "video", "фото", "видео", "图片", "照片", "视频", "实拍")):
        add("photos")

    destination_zh, destination_ru = _destination_for_instruction(source)
    quantity = _extract_quantity(source)
    return RequestedReplyGoals(
        quantity=quantity,
        destination_zh=destination_zh,
        destination_ru=destination_ru,
        fields=tuple(fields),
    )


def _goals_include_delivery(goals: RequestedReplyGoals) -> bool:
    return bool(
        goals.destination_zh
        or any(field in goals.fields for field in ("shipping_cost", "shipping_method", "production_time"))
    )


def _direct_international_shipping_refusal_analysis(
    *,
    facts: dict[str, Any],
    goals: RequestedReplyGoals,
    quantity: str | None,
) -> NegotiationReplyAnalysis:
    updated_facts = dict(facts)
    updated_facts["shipping"] = "Поставщик сообщил, что не отправляет напрямую за границу."
    missing_info = ["china_warehouse_shipping"]
    if not updated_facts.get("price"):
        missing_info.append("price")
    missing_info.append("domestic_shipping_cost")
    if not updated_facts.get("production_time"):
        missing_info.append("production_time")
    if not updated_facts.get("weight"):
        missing_info.append("weight")
    if not updated_facts.get("packaging"):
        missing_info.append("packaging")

    summary = (
        "Поставщик сообщил, что не отправляет напрямую за границу. Следующий шаг — уточнить, может ли он "
        "отправить товар на склад/форвардер внутри Китая, а также цену, внутреннюю доставку, срок отправки, "
        "вес и размеры."
    )
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru=summary,
        extracted_facts=updated_facts,
        missing_info=missing_info,
        risk_notes=[],
        deal_score=_deal_score(updated_facts, risk_notes=[], clear_rejection=False),
        confidence=0.78,
        decision="CONTINUE_NEGOTIATION",
        reasoning_summary=(
            "Прямую международную доставку уже отвергли, поэтому следующий вопрос должен перейти на сценарий "
            "склада или форвардера внутри Китая и закрыть оставшиеся коммерческие детали."
        ),
        recommended_next_step_ru=summary,
        chinese_draft_reply=_build_china_warehouse_chinese_draft(
            facts=updated_facts,
            goals=goals,
            quantity=quantity,
        ),
    )


def _destination_for_instruction(text: str) -> tuple[str | None, str | None]:
    if _contains_any(text, ("kazakhstan", "казахстан", "қазақстан", "哈萨克斯坦")):
        return "哈萨克斯坦", "Казахстан"
    return None, None


def _missing_requested_goal_fields(facts: dict[str, Any], goals: RequestedReplyGoals) -> list[str]:
    return [field for field in goals.fields if not _requested_goal_field_answered(field, facts)]


def _requested_goal_field_answered(field: str, facts: dict[str, Any]) -> bool:
    if field == "shipping_cost":
        return _shipping_cost_answered(facts)
    if field == "shipping_method":
        return _shipping_method_answered(facts)
    if field == "production_time":
        return bool(facts.get("production_time"))
    return bool(facts.get(field))


def _shipping_cost_answered(facts: dict[str, Any]) -> bool:
    shipping = str(facts.get("shipping") or "")
    if not shipping:
        return False
    if _contains_any(shipping, ("包邮", "free shipping", "free delivery", "бесплат")):
        return True
    if not _contains_any(shipping, ("运费", "freight", "shipping", "delivery", "достав")):
        return False
    return bool(
        _first_match(
            shipping,
            (
                r"[¥￥]\s*(\d+(?:[.,]\d+)?)",
                r"(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|yuan|usd|\$)",
                r"(?:cost|price|стоимость)[^\d]{0,20}(\d+(?:[.,]\d+)?)",
            ),
        )
    )


def _shipping_method_answered(facts: dict[str, Any]) -> bool:
    shipping = str(facts.get("shipping") or "")
    return bool(
        shipping
        and _contains_any(
            shipping,
            ("快递", "物流", "空运", "海运", "铁路", "cargo", "air", "sea", "rail", "карго", "авиа", "поезд"),
        )
    )


def _requested_goal_summary_ru(
    *,
    facts: dict[str, Any],
    goals: RequestedReplyGoals,
    missing_fields: list[str],
) -> str:
    missing_text = ", ".join(_requested_goal_ru_label(field, goals=goals) for field in missing_fields)
    answered_parts: list[str] = []
    if facts.get("price") and "price" not in missing_fields:
        answered_parts.append(f"Поставщик сообщил цену {facts['price']} {facts.get('currency') or 'yuan'}.")
    if facts.get("moq") and "moq" not in missing_fields:
        answered_parts.append(f"MOQ указан: {facts['moq']}.")
    if facts.get("shipping") and "shipping_cost" not in missing_fields:
        answered_parts.append("Поставщик дал часть информации по доставке.")
    if answered_parts:
        return f"{' '.join(answered_parts)} Не хватает: {missing_text}."
    return f"Поставщик ответил, но не ответил на запрошенные детали: {missing_text}."


def _requested_goal_ru_label(field: str, *, goals: RequestedReplyGoals) -> str:
    qty = goals.quantity
    destination = goals.destination_ru
    labels = {
        "price": f"точная цена за {qty} шт." if qty else "точная цена",
        "shipping_cost": f"стоимость доставки в {destination}" if destination else "стоимость доставки",
        "production_time": "срок отправки",
        "shipping_method": "способ доставки",
        "moq": "MOQ/минимальный заказ",
        "packaging": "упаковка",
        "weight": "вес",
        "discount": "скидка",
        "photos": "фото или видео",
    }
    return labels.get(field, field)


def _requested_goal_recommended_ru(*, goals: RequestedReplyGoals, missing_fields: list[str]) -> str:
    missing_text = ", ".join(_requested_goal_ru_label(field, goals=goals) for field in missing_fields)
    return f"Запросить только недостающие детали из исходной задачи: {missing_text}."


def _requested_goal_reasoning_ru(missing_fields: list[str]) -> str:
    return (
        "Ответ поставщика сверяется с исходной задачей покупателя; следующий draft должен закрывать только "
        f"недостающие пункты: {', '.join(missing_fields)}."
    )


def _decision_for_missing_goal_fields(missing_fields: list[str]) -> str:
    if "price" in missing_fields:
        return "ASK_FOR_PRICE"
    if "shipping_cost" in missing_fields or "production_time" in missing_fields or "shipping_method" in missing_fields:
        return "ASK_FOR_SHIPPING"
    if "moq" in missing_fields:
        return "ASK_FOR_MOQ"
    if "packaging" in missing_fields or "weight" in missing_fields:
        return "ASK_FOR_PACKAGING"
    if "photos" in missing_fields:
        return "ASK_FOR_PHOTOS"
    if "discount" in missing_fields:
        return "ASK_FOR_DISCOUNT"
    return "CONTINUE_NEGOTIATION"


def _build_requested_goal_chinese_draft(*, goals: RequestedReplyGoals, missing_fields: list[str]) -> str:
    questions: list[str] = []
    qty = goals.quantity
    destination = goals.destination_zh
    if "price" in missing_fields:
        questions.append(f"请问订购{qty}个的具体单价是多少？" if qty else "请问具体单价是多少？")
    if "shipping_cost" in missing_fields:
        questions.append(f"发货到{destination}的运费是多少？" if destination else "运费是多少？")
    if "production_time" in missing_fields:
        questions.append("发货时间大概多久？")
    if "shipping_method" in missing_fields:
        questions.append(f"发货到{destination}可以使用什么物流方式？" if destination else "可以使用什么物流方式？")
    if "moq" in missing_fields:
        questions.append("最小起订量是多少？")
    if "packaging" in missing_fields:
        questions.append("包装尺寸和每箱数量是多少？")
    if "weight" in missing_fields:
        questions.append("毛重是多少？")
    if "discount" in missing_fields:
        questions.append(f"订购{qty}个可以优惠吗？" if qty else "价格可以优惠吗？")
    if "photos" in missing_fields:
        questions.append("可以发实拍图片或视频吗？")
    if not questions:
        return ""
    return "您好，" + "".join(questions) + "谢谢。"


def _should_prefer_goal_fallback_payload(draft: str, fallback: NegotiationReplyAnalysis) -> bool:
    missing = set(fallback.missing_info)
    goal_fields = {
        "price",
        "shipping_cost",
        "production_time",
        "shipping_method",
        "moq",
        "packaging",
        "weight",
        "discount",
        "photos",
    }
    if not fallback.chinese_draft_reply or not missing.intersection(goal_fields):
        return False
    if not draft:
        return True
    if "packaging" not in missing and _contains_any(draft, ("包装", "每箱", "箱规", "尺寸")):
        return True
    if "weight" not in missing and _contains_any(draft, ("毛重", "重量", "公斤", "kg")):
        return True
    if "moq" not in missing and _contains_any(draft, ("起订", "起批", "最小起订", "MOQ")):
        return True

    required_markers = {
        "price": ("单价", "价格", "报价"),
        "shipping_cost": ("运费", "物流费用", "运输费"),
        "production_time": ("发货时间", "多久", "交期", "几天"),
        "shipping_method": ("物流方式", "运输方式", "快递"),
        "moq": ("起订", "起批", "最小"),
        "packaging": ("包装", "每箱", "箱规", "尺寸"),
        "weight": ("毛重", "重量", "公斤", "kg"),
        "discount": ("优惠", "折扣", "便宜"),
        "photos": ("图片", "照片", "视频", "实拍"),
    }
    return any(not _contains_any(draft, required_markers[field]) for field in missing if field in required_markers)


def _should_prefer_direct_shipping_refusal_fallback(
    *,
    draft: str,
    fallback: NegotiationReplyAnalysis,
    supplier_reply_text: str,
) -> bool:
    if not _direct_international_shipping_refused(supplier_reply_text):
        return False
    if "china_warehouse_shipping" not in fallback.missing_info:
        return False
    if not draft:
        return True
    if _contains_any(draft, ("发货到哈萨克斯坦", "哈萨克斯坦运费", "发国外的运费", "国外运费")):
        return True
    return not _contains_any(draft, ("中国境内", "转运仓", "货代仓", "国内仓库", "国内发货"))


def _build_china_warehouse_chinese_draft(
    *,
    facts: dict[str, Any],
    goals: RequestedReplyGoals,
    quantity: str | None,
) -> str:
    qty = goals.quantity or quantity
    questions = ["如果不能直接发到国外，可以发到中国境内的转运仓/货代仓吗？"]
    if not facts.get("price"):
        questions.append(f"另外请问订购{qty}个的具体单价是多少？" if qty else "另外请问具体单价是多少？")
    questions.append("发到中国境内仓库的运费是多少？")
    if not facts.get("production_time"):
        questions.append("发货时间大概多久？")
    if not facts.get("weight") or not facts.get("packaging"):
        questions.append("每箱重量和尺寸是多少？")
    return "您好，" + "".join(questions) + "谢谢。"


def _extract_facts(text: str) -> dict[str, Any]:
    clean = _clean_text(text)
    facts = _empty_facts()
    price = _first_match(
        clean,
        (
            r"(?:价格|报价|单价|每个|每件|price|unit price)[^\d¥￥]{0,20}[¥￥]?\s*(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|yuan)?",
            r"[¥￥]\s*(\d+(?:[.,]\d+)?)",
            r"(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|yuan)(?:\b|$)?",
        ),
    )
    if price:
        facts["price"] = _format_number(price)
        facts["currency"] = _currency_from_text(clean) or "yuan"

    moq = _first_match(
        clean,
        (
            r"(?:起订量|起订|起批|最少|MOQ|moq|minimum)[^\d]{0,20}(\d{1,7})\s*(?:个|件|只|pcs|pieces|台)?",
            r"(\d{1,7})\s*(?:个|件|只|pcs|pieces|台)\s*(?:起订|起批|起)",
        ),
    )
    if moq:
        facts["moq"] = moq

    if _contains_any(clean, ("没有优惠", "不能优惠", "不优惠", "不议价", "no discount", "cannot discount")):
        facts["discount"] = "нет скидки"
    elif _contains_any(clean, ("优惠", "折扣", "便宜", "discount", "lower price")):
        discount_value = _first_match(clean, (r"(\d+(?:[.,]\d+)?)\s*折", r"discount[^\d]{0,10}(\d+(?:[.,]\d+)?)\s*%"))
        facts["discount"] = f"{_format_number(discount_value)}%" if discount_value and "%" in clean else "упоминается"

    facts["packaging"] = _sentence_with_marker(clean, ("包装", "箱规", "外箱", "毛重", "尺寸", "carton", "package", "packaging"))
    facts["photos"] = _sentence_with_marker(clean, ("实拍", "图片", "照片", "视频", "photo", "video", "picture"))
    facts["shipping"] = _sentence_with_marker(clean, ("运费", "物流", "发货", "shipping", "freight", "delivery"))
    facts["production_time"] = _sentence_with_marker(clean, ("交期", "生产", "现货", "天发货", "lead time", "production"))
    return facts


def _ambiguous_numeric_packaging_context(text: str, facts: dict[str, Any]) -> dict[str, str | None] | None:
    clean = _clean_text(text)
    clean = clean.replace("，", ",").replace("、", ",")
    number_group = _first_match(
        clean,
        (
            r"(?<!\d)(\d+(?:\s*[,，、/]\s*\d+){1,})(?!\d)",
        ),
    )
    packaging = _extract_packaging_text(clean)
    weight = _extract_weight_text(clean)
    if weight:
        facts["weight"] = weight
    if packaging:
        facts["packaging"] = packaging
    if not number_group or not (packaging or weight):
        return None
    return {
        "numbers": _normalize_number_group(number_group),
        "packaging": packaging,
        "package_count": _extract_package_count(packaging or ""),
        "weight": weight,
    }


def _extract_packaging_text(text: str) -> str | None:
    actual_match = re.search(r"((?:装|包装|每箱|一箱|箱装)\s*\d{1,6}\s*(?:个|件|只|pcs|pieces)?)", text, flags=re.IGNORECASE)
    if actual_match:
        return _clean_text(actual_match.group(1))
    match = re.search(r"((?:装|每箱|一箱|箱装)\s*\d{1,6}\s*(?:个|件|只|pcs|pieces)?)", text, flags=re.IGNORECASE)
    if match:
        return _clean_text(match.group(1))
    return _sentence_with_marker(text, ("\u5305\u88c5", "\u7bb1\u89c4", "\u5916\u7bb1", "carton", "package", "packaging"))


def _extract_package_count(text: str) -> str | None:
    match = re.search(r"(\d{1,6})", text)
    return match.group(1) if match else None


def _extract_weight_text(text: str) -> str | None:
    actual_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(公斤|千克|kg|kgs)", text, flags=re.IGNORECASE)
    if actual_match:
        number = _format_number(actual_match.group(1))
        unit = actual_match.group(2)
        return f"{number}{unit}"
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(公斤|千克|kg|kgs)", text, flags=re.IGNORECASE)
    if not match:
        return None
    number = _format_number(match.group(1))
    unit = match.group(2)
    return f"{number}{unit}"


def _normalize_number_group(text: str) -> str:
    text = text.replace("，", ",").replace("、", ",")
    values = [part for part in re.split(r"\s*[,，、/]\s*", text) if part]
    return ", ".join(values)


def _weight_ru_text(weight: str | None) -> str:
    if not weight:
        return ""
    match = re.search(r"(\d+(?:[.,]\d+)?)", weight)
    return f"{_format_number(match.group(1))} кг" if match else weight


def _summary_ru(text: str, facts: dict[str, Any], *, asks_clarification: bool, unclear: bool) -> str:
    if unclear:
        return "Ответ поставщика неясный; точные условия по цене, MOQ и упаковке не подтверждены."
    parts: list[str] = []
    if facts.get("price"):
        currency = facts.get("currency") or "yuan"
        parts.append(f"Поставщик сообщил цену {facts['price']} {currency}.")
    if facts.get("moq"):
        parts.append(f"MOQ указан: {facts['moq']}.")
    if facts.get("discount"):
        parts.append(f"По скидке: {facts['discount']}.")
    if asks_clarification:
        parts.append("Поставщик задал уточняющий вопрос.")
    if not parts:
        sample = sanitize_text(text, max_length=180) or "сообщение без понятных условий"
        parts.append(f"Поставщик ответил: {sample}")
    return " ".join(parts)


def _missing_info(facts: dict[str, Any]) -> list[str]:
    labels = {
        "price": "price",
        "moq": "moq",
        "discount": "discount",
        "packaging": "packaging",
        "photos": "photos",
        "shipping": "shipping",
        "production_time": "production_time",
    }
    return [label for key, label in labels.items() if not facts.get(key)]


def _risk_notes(text: str) -> list[str]:
    lowered = text.lower()
    notes: list[str] = []
    if any(marker in lowered for marker in ("wechat", "whatsapp", "telegram", "微信", "加我", "手机号", "phone")):
        notes.append("Поставщик может пытаться увести общение во внешний канал.")
    if any(marker in lowered for marker in ("付款", "定金", "转账", "bank", "payment", "deposit", "предоплат")):
        notes.append("Есть упоминание оплаты или предоплаты; нужна ручная проверка до любых действий.")
    return notes


def _recommended_next_step(decision: str, facts: dict[str, Any], *, quantity: str | None, unclear: bool) -> str:
    qty_text = f" для {quantity} шт." if quantity else ""
    if decision == "WAIT_FOR_SUPPLIER":
        return "Подождать ответа поставщика и проверить чат позже."
    if decision == "NEEDS_HUMAN_REVIEW":
        return "Проверить ответ вручную и задать один безопасный уточняющий вопрос." if unclear else "Проверить рисковые детали вручную."
    if decision == "ASK_FOR_PRICE":
        return f"Запросить цену{qty_text}, MOQ и базовые параметры упаковки."
    if decision == "ASK_FOR_DISCOUNT":
        return f"Продолжить переговоры: попросить цену ниже{qty_text} и уточнить упаковку."
    if decision == "ASK_FOR_MOQ":
        return "Уточнить минимальный заказ и ценовые ступени."
    if decision == "ASK_FOR_PACKAGING":
        return "Уточнить размеры упаковки, вес брутто и количество в коробке."
    if decision == "ASK_FOR_PHOTOS":
        return "Попросить реальные фото или видео товара."
    if decision == "ASK_FOR_SHIPPING":
        return "Уточнить срок отправки и логистические условия."
    if decision == "BAD_DEAL":
        return "Не продолжать без ручной проверки: поставщик явно отказал или товар недоступен."
    if facts.get("price"):
        return "Продолжить переговоры и закрыть недостающие коммерческие детали."
    return "Задать короткий уточняющий вопрос по цене, MOQ и упаковке."


def _build_chinese_draft(
    decision: str,
    facts: dict[str, Any],
    *,
    quantity: str | None,
    asks_clarification: bool,
) -> str:
    qty = quantity or "100"
    if decision == "WAIT_FOR_SUPPLIER":
        return ""
    if decision == "BAD_DEAL":
        return "您好，谢谢回复。我们先和团队确认一下，稍后再联系您。"
    if decision == "NEEDS_HUMAN_REVIEW":
        return "您好，麻烦您再确认一下具体的单价、起订量和包装信息，谢谢。"
    if asks_clarification and not facts.get("price"):
        return f"您好，我们计划先采购{qty}个，请问这个数量的单价、起订量和包装信息是多少？"
    if decision in {"ASK_FOR_PRICE", "CONTINUE_NEGOTIATION"} and not facts.get("price"):
        return f"您好，如果订购{qty}个，请问单价、起订量和包装尺寸/毛重是多少？"
    if decision == "ASK_FOR_DISCOUNT" or (facts.get("price") and not facts.get("discount")):
        return f"您好，如果我们订购{qty}个，价格可以再优惠一点吗？另外请问包装尺寸、毛重和每箱数量是多少？"
    if decision == "ASK_FOR_MOQ":
        return "您好，请问这个产品的最小起订量是多少？如果数量增加，价格可以再优惠吗？"
    if decision == "ASK_FOR_PHOTOS":
        return "您好，可以发一下产品实拍图片或视频吗？另外请确认包装尺寸和毛重，谢谢。"
    if decision == "ASK_FOR_PACKAGING":
        return "您好，请问包装尺寸、毛重和每箱数量是多少？方便的话请发一下包装照片，谢谢。"
    if decision == "ASK_FOR_SHIPPING":
        return "您好，请问现在有现货吗？发货时间和运费/物流方式怎么计算？"
    return f"您好，如果订购{qty}个，请问价格还能优惠吗？包装尺寸、毛重和每箱数量是多少？"


def _deal_score(facts: dict[str, Any], *, risk_notes: list[str], clear_rejection: bool) -> int:
    if clear_rejection:
        return 5
    score = 20
    if facts.get("price"):
        score += 35
    if facts.get("moq"):
        score += 10
    if facts.get("discount"):
        score += 10
    if facts.get("packaging"):
        score += 10
    if facts.get("photos"):
        score += 5
    if facts.get("shipping") or facts.get("production_time"):
        score += 5
    if risk_notes:
        score -= 20
    return max(0, min(100, score))


def _confidence_for(facts: dict[str, Any], *, unclear: bool, risk_notes: list[str]) -> float:
    if unclear:
        return 0.35
    confidence = 0.45
    confidence += 0.2 if facts.get("price") else 0
    confidence += 0.1 if facts.get("moq") else 0
    confidence += 0.1 if facts.get("packaging") else 0
    confidence -= 0.15 if risk_notes else 0
    return max(0.1, min(0.9, round(confidence, 2)))


def _reasoning_summary(decision: str, facts: dict[str, Any], *, unclear: bool) -> str:
    if unclear:
        return "Ответ короткий или неоднозначный, поэтому безопаснее запросить подтверждение ключевых условий."
    if decision == "ASK_FOR_DISCOUNT":
        return "Цена есть, но скидка или ценовая уступка не подтверждена; это не делает сделку плохой."
    if decision == "ASK_FOR_PRICE":
        return "Без цены нельзя оценить экономику закупки."
    if decision == "BAD_DEAL":
        return "В ответе есть явный отказ или недоступность товара."
    if facts.get("price"):
        return "Есть часть коммерческих условий, но нужно закрыть недостающие детали перед закупкой."
    return "Нужно продолжить уточнение условий."


def _is_unclear_reply(text: str, facts: dict[str, Any]) -> bool:
    clean = _clean_text(text)
    if not clean:
        return True
    if facts.get("price") or facts.get("moq") or facts.get("packaging"):
        return False
    normalized = clean.lower().strip(" .,!?:;，。！？")
    vague_values = {
        "ok",
        "yes",
        "no",
        "hello",
        "好的",
        "可以",
        "嗯",
        "在的",
        "有的",
        "亲",
    }
    return normalized in vague_values or len(normalized) <= 3


def _supplier_available_reply(text: str) -> bool:
    normalized = re.sub(r"[\s，。,.!！?？:：;；\"'`]+", "", _clean_text(text).lower())
    availability_values = {
        "在的亲",
        "在的",
        "在呢",
        "在亲",
        "有的",
        "可以",
        "亲在的",
        "yes",
        "ok",
    }
    return normalized in availability_values


def _direct_international_shipping_refused(text: str) -> bool:
    normalized = re.sub(r"[\s，。,.!！?？:：;；\"'`]+", "", _clean_text(text).lower())
    return _contains_any(
        normalized,
        (
            "我们没有直接发国外的",
            "没有直接发国外",
            "不发国外",
            "不直接发国外",
            "不能发国外",
            "只发国内",
            "只能发国内",
            "国外不发",
            "没有发国外",
            "不发海外",
            "不能发海外",
            "海外不发",
            "只发中国国内",
            "不支持发国外",
            "不支持发海外",
        ),
    )


def _supplier_asks_clarification(text: str) -> bool:
    clean = _clean_text(text)
    if "?" in clean or "？" in clean:
        return True
    return _contains_any(clean, ("请问", "多少", "什么", "哪个", "几", "颜色", "尺寸", "数量", "要求"))


def _clear_rejection(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "没货",
            "无货",
            "不能做",
            "做不了",
            "不可以",
            "不支持",
            "停产",
            "out of stock",
            "cannot",
            "can't",
            "impossible",
        )
    )


def _empty_facts() -> dict[str, Any]:
    return {key: None for key in FACT_KEYS}


def _should_prefer_fallback_for_ambiguous_numeric_reply(supplier_reply_text: str) -> bool:
    facts = _empty_facts()
    context = _ambiguous_numeric_packaging_context(supplier_reply_text, facts)
    return bool(context and context.get("numbers") and facts.get("packaging") and facts.get("weight"))


def _normalize_facts(value: Any, fallback: dict[str, Any]) -> dict[str, Any]:
    facts = _empty_facts()
    source = value if isinstance(value, dict) else fallback
    for key in FACT_KEYS:
        item = source.get(key) if isinstance(source, dict) else None
        facts[key] = sanitize_text(item, max_length=300) if item is not None else None
    return facts


def _message_text(message: Any) -> str:
    if isinstance(message, dict):
        return _clean_text(str(message.get("text") or ""))
    return _clean_text(str(getattr(message, "text", "") or ""))


def _sender_guess(message: Any) -> str:
    if isinstance(message, dict):
        return str(message.get("sender_guess") or "unknown")
    return str(getattr(message, "sender_guess", "unknown") or "unknown")


def _message_type(message: Any) -> str:
    if isinstance(message, dict):
        return str(message.get("message_type") or "message")
    return str(getattr(message, "message_type", "message") or "message")


def _first_match(text: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _sentence_with_marker(text: str, markers: tuple[str, ...]) -> str | None:
    if not _contains_any(text, markers):
        return None
    chunks = re.split(r"(?<=[。！？!?])|\n|；|;", text)
    for chunk in chunks:
        clean = _clean_text(chunk)
        if clean and _contains_any(clean, markers):
            return sanitize_text(clean, max_length=220)
    return sanitize_text(text, max_length=220)


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in markers)


def _currency_from_text(text: str) -> str | None:
    lowered = text.lower()
    if any(marker in lowered for marker in ("元", "¥", "￥", "rmb", "cny", "yuan")):
        return "yuan"
    if "$" in lowered or "usd" in lowered:
        return "USD"
    return None


def _extract_quantity(text: str) -> str | None:
    match = re.search(r"(\d{1,7})\s*(?:pcs|pieces|piece|шт|штук|个|件|只)", text, flags=re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"(?:заказ|order|订购|采购|数量)\D{0,12}(\d{1,7})", text, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _format_number(value: str) -> str:
    return value.replace(",", ".").strip()


def _clean_chinese_draft(value: str) -> str:
    cleaned = (sanitize_text(value, max_length=500) or "").strip().strip("\"'` ")
    if not cleaned:
        return ""
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    cleaned = " ".join(lines)
    if len(cleaned) > 260:
        cleaned = cleaned[:260].rsplit("。", maxsplit=1)[0].strip() or cleaned[:260].strip()
    return cleaned if re.search(r"[\u3400-\u9fff]", cleaned) else ""


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = sanitize_text(item, max_length=300)
        if text:
            result.append(text)
    return result


def _clamp_int(value: Any, *, minimum: int, maximum: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _clamp_float(value: Any, *, minimum: float, maximum: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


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


def _messages_match(left: str, right: str) -> bool:
    normalized_left = re.sub(r"\s+", "", (left or "").strip().lower())
    normalized_right = re.sub(r"\s+", "", (right or "").strip().lower())
    return bool(normalized_left and normalized_right and normalized_left == normalized_right)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())
