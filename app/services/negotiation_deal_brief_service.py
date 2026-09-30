from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.domain.negotiation_memory import (
    NEGOTIATION_FACT_FIELDS,
    NegotiationMemory,
    merge_negotiation_memory,
    parse_negotiation_memory,
)
from app.services.negotiation_memory_service import (
    NegotiationMemoryPlan,
    build_safe_missing_fields_draft,
    disallowed_suggested_reply_fields,
    extract_negotiation_memory,
    negotiation_memory_prompt_context,
    plan_missing_negotiation_fields,
)
from app.services.negotiation_brain_service import (
    build_canonical_draft_guard_plan,
    canonical_supplier_fact_mapping,
    canonical_supplier_summary_ru,
    canonical_translation_ru,
)


WEAK_NO_NEW_INFO = "weak_no_new_info"
WEAK_NO_NEW_INFO_RISK_RU = "Поставщик не дал новых данных и ссылается на предыдущие сообщения."

_WEAK_REFERENCE_MARKERS = (
    "already answered above",
    "see previous messages",
    "already told you",
    "look at chat history",
    "see chat history",
    "上面说过",
    "前面说了",
    "看上面",
    "已经回复过",
)

_FIELD_MEANING_RU = {
    "unit_price": "точную цену за единицу",
    "total_price": "общую стоимость заказа",
    "currency": "валюту цены",
    "quantity_context": "количество товара для расчёта",
    "payment_terms": "условия оплаты",
    "trade_terms": "условия поставки / Incoterms",
    "direct_kazakhstan_shipping": "возможность прямой отправки в Казахстан",
    "china_forwarder_shipping": "возможность отправки на склад посредника в Китае",
    "lead_time": "срок производства или отправки",
    "unit_weight": "вес одной единицы товара",
    "box_dimensions": "размер коробки",
    "pieces_per_box": "количество штук в коробке",
    "domestic_shipping_cost": "стоимость доставки по Китаю до склада посредника",
}

_LOGISTICS_FIELDS = {
    "direct_kazakhstan_shipping",
    "china_forwarder_shipping",
    "lead_time",
    "unit_weight",
    "box_dimensions",
    "pieces_per_box",
    "domestic_shipping_cost",
}


@dataclass(frozen=True, slots=True)
class SavedDealBriefView:
    task_id: int
    translation_ru: str | None = None
    summary_ru: str | None = None
    known_facts: dict[str, Any] = field(default_factory=dict)
    analysis_facts: dict[str, Any] = field(default_factory=dict)
    missing_fields: tuple[str, ...] = ()
    deferred_fields: tuple[str, ...] = ()
    risk_notes: tuple[str, ...] = ()
    state_conflicts: tuple[dict[str, Any], ...] = ()
    negotiation_status: str | None = None
    recommended_next_step_ru: str | None = None
    reasoning_summary: str | None = None
    supplier_questions: tuple[str, ...] = ()
    buyer_response_required: bool = False
    draft_explanation_fields: tuple[str, ...] = ()
    draft_explanation_ru: str | None = None
    suggested_reply_zh: str | None = None
    read_only_note: str | None = None
    canonical_state: NegotiationMemory | None = None


def build_canonical_deal_brief_view(
    *,
    state: NegotiationMemory | Mapping[str, Any] | str,
    authoritative_suggested_reply_zh: str | None = None,
    authoritative_draft_preview_ru: str | None = None,
    read_only_note: str | None = None,
) -> SavedDealBriefView:
    """Project canonical state; callers may explicitly inject verified draft text."""

    canonical = parse_negotiation_memory(state)
    guard_plan = build_canonical_draft_guard_plan(canonical)
    return SavedDealBriefView(
        task_id=int(canonical.task_id or 0),
        translation_ru=canonical_translation_ru(canonical),
        summary_ru=canonical_supplier_summary_ru(canonical),
        known_facts=canonical_supplier_fact_mapping(canonical),
        analysis_facts={},
        missing_fields=guard_plan.actionable_fields,
        deferred_fields=guard_plan.deferred_fields,
        risk_notes=tuple(canonical.risks),
        state_conflicts=tuple(conflict.to_dict() for conflict in canonical.state_conflicts),
        negotiation_status=canonical.negotiation_status,
        recommended_next_step_ru=canonical.recommendation,
        reasoning_summary=canonical.recommendation_reason,
        supplier_questions=tuple(question.raw_text for question in canonical.supplier_questions),
        buyer_response_required=canonical.buyer_response_required,
        draft_explanation_fields=guard_plan.actionable_fields,
        draft_explanation_ru=authoritative_draft_preview_ru,
        suggested_reply_zh=authoritative_suggested_reply_zh,
        read_only_note=read_only_note,
        canonical_state=canonical,
    )


def classify_supplier_reply_quality(
    supplier_reply_text: object,
    *,
    previous_memory: NegotiationMemory | Mapping[str, Any] | str | None,
) -> str | None:
    normalized = " ".join(str(supplier_reply_text or "").casefold().split())
    if not normalized or not any(marker.casefold() in normalized for marker in _WEAK_REFERENCE_MARKERS):
        return None
    supplier_memory = extract_negotiation_memory(
        [{"text": str(supplier_reply_text or ""), "source": "supplier_message"}]
    )
    candidate_memory = merge_negotiation_memory(previous_memory, supplier_memory)
    if _new_useful_fact_fields(previous_memory, candidate_memory):
        return None
    return WEAK_NO_NEW_INFO


def risk_notes_for_reply_quality(quality: str | None) -> tuple[str, ...]:
    return (WEAK_NO_NEW_INFO_RISK_RU,) if quality == WEAK_NO_NEW_INFO else ()


def build_missing_fields_draft_meaning_ru(plan: NegotiationMemoryPlan) -> str:
    fields = tuple(question.field for question in plan.questions)
    return _build_draft_meaning_ru(fields)


def build_deterministic_supplier_meaning_ru(supplier_reply_text: object) -> str | None:
    memory = extract_negotiation_memory(
        [{"text": str(supplier_reply_text or ""), "source": "supplier_message"}]
    )
    details: list[str] = []
    if _has_value(memory.box_dimensions):
        details.append(f"размер упаковки {_format_dimensions_ru(memory.box_dimensions)}")
    if _has_value(memory.carton_weight):
        details.append(f"вес брутто {_format_weight_ru(memory.carton_weight)}")
    elif _has_value(memory.unit_weight):
        details.append(f"вес {_format_weight_ru(memory.unit_weight)}")
    if _has_value(memory.pieces_per_box):
        details.append(f"{_format_carton_quantity_ru(memory.pieces_per_box)} в коробке")
    if memory.lead_time == "today":
        details.append("отправка сегодня")
    elif _has_value(memory.lead_time):
        details.append(f"срок отправки {memory.lead_time}")

    shipping_is_system_calculated = memory.domestic_shipping_cost == "system-calculated at checkout"
    if not details and not shipping_is_system_calculated:
        return None

    sentences: list[str] = []
    if details:
        sentences.append("Поставщик ответил: " + ", ".join(details) + ".")
    if shipping_is_system_calculated:
        sentences.append(
            "Доставка/стоимость доставки рассчитывается системой при фактическом оформлении заказа."
        )
    return " ".join(sentences)


def prefer_deterministic_supplier_meaning_ru(
    supplier_reply_text: object,
    translation_ru: object,
) -> str:
    current = str(translation_ru or "").strip()
    deterministic = build_deterministic_supplier_meaning_ru(supplier_reply_text)
    if not deterministic:
        return current
    normalized = current.casefold()
    unhelpful_markers = (
        "точный перевод недоступен в офлайн-режиме",
        "пока нет данных",
        "поставщик пишет про условия закупки:",
        "поставщик упоминает",
    )
    if not current or any(marker in normalized for marker in unhelpful_markers):
        return deterministic
    return current


def _build_draft_meaning_ru(fields: Sequence[str]) -> str:
    if not fields:
        return "Благодарим поставщика и подтверждаем, что информация зафиксирована."

    labels = [_FIELD_MEANING_RU.get(field, field) for field in fields]
    joined = _join_ru(labels)
    if all(field in _LOGISTICS_FIELDS for field in fields):
        return f"Уточняем только оставшиеся логистические данные: {joined}."
    return f"Уточняем только оставшиеся данные: {joined}."


def _build_recommended_next_step_ru(fields: Sequence[str]) -> str:
    if not fields:
        return "Дополнительных уточнений по текущему списку не требуется."

    labels = [_FIELD_MEANING_RU.get(field, field) for field in fields]
    joined = _join_ru(labels)
    if all(field in _LOGISTICS_FIELDS for field in fields):
        return f"Уточнить только действительно недостающие логистические данные: {joined}."
    return f"Уточнить только действительно недостающие данные: {joined}."


def _format_dimensions_ru(value: object) -> str:
    text = re.sub(r"\s*[xX*×]\s*", "×", str(value or "").strip())
    return re.sub(r"\s*cm$", " см", text, flags=re.IGNORECASE)


def _format_weight_ru(value: object) -> str:
    text = str(value or "").strip()
    text = re.sub(r"\s*kg$", " кг", text, flags=re.IGNORECASE)
    return re.sub(r"\s*g$", " г", text, flags=re.IGNORECASE)


def _format_carton_quantity_ru(value: object) -> str:
    text = str(value or "").strip()
    pair_match = re.fullmatch(r"(\d+)\s+pairs?", text, flags=re.IGNORECASE)
    if pair_match:
        return f"{pair_match.group(1)} пар"
    return text


def build_fresh_deal_brief_view(
    *,
    task_id: int,
    supplier_reply_text: object,
    negotiation_memory: NegotiationMemory | Mapping[str, Any] | str | None,
    translation_ru: object,
    summary_ru: object,
    analysis_facts: Mapping[str, object] | None,
    missing_fields: Sequence[str],
    risk_notes: Sequence[str],
    reasoning_summary: object,
    suggested_reply_zh: object,
    read_only_note: str | None = None,
) -> SavedDealBriefView:
    """Legacy-only read model; canonical buyer UI must use the canonical projection."""

    supplier_text = str(supplier_reply_text or "").strip()
    extracted_memory = extract_negotiation_memory(
        [{"text": supplier_text, "source": "supplier_message"}] if supplier_text else []
    )
    memory = merge_negotiation_memory(extracted_memory, negotiation_memory)
    view, _ = _build_contradiction_safe_deal_brief_view(
        task_id=task_id,
        supplier_texts=(supplier_text,) if supplier_text else (),
        memory=memory,
        translation_ru=translation_ru,
        summary_ru=summary_ru,
        analysis_facts=analysis_facts,
        fallback_missing_fields=missing_fields,
        risk_notes=risk_notes,
        reasoning_summary=reasoning_summary,
        suggested_reply_zh=suggested_reply_zh,
        read_only_note=read_only_note,
    )
    return view


def build_saved_deal_brief_view(
    *,
    task_id: int,
    task: object,
    pending: Mapping[str, object],
    read_only_note: str | None = "Браузер не открывался. Сообщение поставщику не отправлялось.",
) -> SavedDealBriefView | None:
    """Legacy-only reconstruction; canonical /pending and /check never call this."""

    check_context = _mapping(getattr(task, "last_check_result_json", None))
    pending_payload = _mapping(pending)

    pending_hash = str(pending_payload.get("supplier_message_hash") or pending_payload.get("context_hash") or "")
    check_hash = str(check_context.get("newest_incoming_hash") or check_context.get("last_seen_supplier_message_hash") or "")
    if pending_hash and check_hash and pending_hash != check_hash:
        return None

    supplier_texts = _saved_supplier_reply_texts(
        task=task,
        pending=pending_payload,
        check_context=check_context,
    )
    extracted_memory = extract_negotiation_memory(
        [{"text": text, "source": "supplier_message"} for text in supplier_texts]
    )
    memory = merge_negotiation_memory(
        extracted_memory,
        parse_negotiation_memory(getattr(task, "negotiation_memory_json", None)),
    )
    saved_memory_context = _mapping(check_context.get("negotiation_memory_context"))
    memory = merge_negotiation_memory(
        memory,
        parse_negotiation_memory(_mapping(saved_memory_context.get("known_facts"))),
    )
    suggested_reply_zh = _optional_text(
        pending_payload.get("suggested_reply_text")
        or check_context.get("chinese_draft_reply")
        or check_context.get("chinese_draft_from_check")
    )

    if not supplier_texts and not _memory_has_fact(memory):
        return None

    rebuilt, plan = _build_contradiction_safe_deal_brief_view(
        task_id=task_id,
        supplier_texts=supplier_texts,
        memory=memory,
        translation_ru=check_context.get("translation_ru"),
        summary_ru=check_context.get("supplier_reply_summary_ru") or check_context.get("ai_summary"),
        analysis_facts=_mapping(check_context.get("extracted_facts")),
        fallback_missing_fields=_strings(check_context.get("negotiation_memory_missing_fields")),
        risk_notes=_strings(check_context.get("risk_notes")),
        reasoning_summary=check_context.get("reasoning_summary"),
        suggested_reply_zh=suggested_reply_zh,
        read_only_note=read_only_note,
    )
    saved = _saved_deal_brief_view(
        task_id=task_id,
        value=check_context.get("deal_brief"),
        read_only_note=read_only_note,
    )
    if saved is not None and _saved_deal_brief_is_complete(
        saved,
        rebuilt=rebuilt,
        memory=memory,
        plan=plan,
        saved_payload=_mapping(check_context.get("deal_brief")),
        expected_hash=pending_hash or check_hash,
    ):
        return saved
    return rebuilt


def _build_contradiction_safe_deal_brief_view(
    *,
    task_id: int,
    supplier_texts: Sequence[str],
    memory: NegotiationMemory,
    translation_ru: object,
    summary_ru: object,
    analysis_facts: Mapping[str, object] | None,
    fallback_missing_fields: Sequence[str],
    risk_notes: Sequence[str],
    reasoning_summary: object,
    suggested_reply_zh: object,
    read_only_note: str | None,
) -> tuple[SavedDealBriefView, NegotiationMemoryPlan]:
    memory_context = negotiation_memory_prompt_context(memory)
    known_facts = dict(_mapping(memory_context.get("known_facts")))
    plan = plan_missing_negotiation_fields(memory)
    missing_fields = plan.missing_fields
    if not known_facts and not _memory_has_fact(memory):
        missing_fields = tuple(_strings(fallback_missing_fields))

    unresolved_fields = tuple(question.field for question in plan.questions) or missing_fields
    supplier_reply_text = "\n".join(supplier_texts)
    safe_draft = _optional_text(suggested_reply_zh)
    if safe_draft and disallowed_suggested_reply_fields(
        safe_draft,
        memory=memory,
        plan=plan,
    ):
        safe_draft = build_safe_missing_fields_draft(plan)

    deterministic_summary_ru = build_deterministic_supplier_meaning_ru(supplier_reply_text)
    safe_translation_ru = prefer_deterministic_supplier_meaning_ru(supplier_reply_text, translation_ru)
    return (
        SavedDealBriefView(
            task_id=task_id,
            translation_ru=_optional_text(safe_translation_ru),
            summary_ru=_optional_text(deterministic_summary_ru or summary_ru),
            known_facts=known_facts,
            analysis_facts=dict(_mapping(analysis_facts)),
            missing_fields=missing_fields,
            risk_notes=tuple(_strings(risk_notes)),
            recommended_next_step_ru=_build_recommended_next_step_ru(unresolved_fields),
            reasoning_summary=_optional_text(reasoning_summary),
            draft_explanation_fields=unresolved_fields,
            draft_explanation_ru=_build_draft_meaning_ru(unresolved_fields),
            suggested_reply_zh=safe_draft,
            read_only_note=read_only_note,
        ),
        plan,
    )


def _saved_supplier_reply_texts(
    *,
    task: object,
    pending: Mapping[str, object],
    check_context: Mapping[str, object],
) -> tuple[str, ...]:
    texts = list(_negotiation_memory_evidence_texts(getattr(task, "negotiation_memory_json", None)))
    seen_keys = {
        key
        for key in (_normalized_supplier_text_key(text) for text in texts)
        if key
    }
    sources = (
        (check_context.get("newest_incoming_text"),),
        (pending.get("supplier_reply_text"),),
        pending.get("supplier_messages"),
        getattr(task, "last_supplier_messages_json", None),
        check_context.get("supplier_messages"),
    )
    for source in sources:
        for item in _sequence(source):
            text = _message_text(item)
            if not text:
                continue
            text_key = _normalized_supplier_text_key(text)
            if not text_key or text_key in seen_keys:
                continue
            seen_keys.add(text_key)
            texts.append(text)
    return tuple(texts)


def _negotiation_memory_evidence_texts(value: object) -> tuple[str, ...]:
    memory = parse_negotiation_memory(value)
    texts: list[str] = []
    for evidence_entries in memory.evidence.values():
        for evidence in evidence_entries:
            text = _optional_text(evidence.text)
            if text and text not in texts:
                texts.append(text)
    return tuple(texts)


def _saved_deal_brief_view(
    *,
    task_id: int,
    value: object,
    read_only_note: str | None,
) -> SavedDealBriefView | None:
    payload = _mapping(value)
    if not payload:
        return None
    return SavedDealBriefView(
        task_id=task_id,
        translation_ru=_optional_text(payload.get("translation_ru")),
        summary_ru=_optional_text(payload.get("summary_ru") or payload.get("supplier_reply_summary_ru")),
        known_facts=dict(_mapping(payload.get("known_facts"))),
        analysis_facts=dict(_mapping(payload.get("analysis_facts") or payload.get("extracted_facts"))),
        missing_fields=tuple(_strings(payload.get("missing_fields"))),
        risk_notes=tuple(_strings(payload.get("risk_notes"))),
        recommended_next_step_ru=_optional_text(payload.get("recommended_next_step_ru")),
        reasoning_summary=_optional_text(payload.get("reasoning_summary")),
        draft_explanation_fields=tuple(_strings(payload.get("draft_explanation_fields"))),
        draft_explanation_ru=_optional_text(payload.get("draft_explanation_ru")),
        suggested_reply_zh=_optional_text(payload.get("suggested_reply_zh") or payload.get("chinese_draft_reply")),
        read_only_note=read_only_note,
    )


def _saved_deal_brief_is_complete(
    saved: SavedDealBriefView,
    *,
    rebuilt: SavedDealBriefView,
    memory: NegotiationMemory,
    plan: NegotiationMemoryPlan,
    saved_payload: Mapping[str, object],
    expected_hash: str,
) -> bool:
    saved_hash = str(saved_payload.get("supplier_message_hash") or saved_payload.get("context_hash") or "")
    if expected_hash and saved_hash and saved_hash != expected_hash:
        return False
    if _is_placeholder_text(saved.translation_ru):
        return False
    if set(rebuilt.known_facts) - set(saved.known_facts):
        return False
    for field, value in rebuilt.known_facts.items():
        if _normalized_fact_value(saved.known_facts.get(field)) != _normalized_fact_value(value):
            return False
    if tuple(saved.missing_fields) != tuple(rebuilt.missing_fields):
        return False
    if _normalized_fact_value(saved.summary_ru) != _normalized_fact_value(rebuilt.summary_ru):
        return False
    if _normalized_fact_value(saved.recommended_next_step_ru) != _normalized_fact_value(
        rebuilt.recommended_next_step_ru
    ):
        return False
    if rebuilt.suggested_reply_zh and not saved.suggested_reply_zh:
        return False
    if saved.suggested_reply_zh and disallowed_suggested_reply_fields(
        saved.suggested_reply_zh,
        memory=memory,
        plan=plan,
    ):
        return False
    return True


def _normalized_supplier_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", normalized).casefold().strip()


def _message_text(value: object) -> str | None:
    if isinstance(value, Mapping):
        for key in ("text", "message_text", "content", "original_text"):
            text = _optional_text(value.get(key))
            if text:
                return text
        return None
    return _optional_text(value)


def _sequence(value: object) -> Sequence[object]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value
    return ()


def _is_placeholder_text(value: object) -> bool:
    normalized = " ".join(str(value or "").casefold().split())
    return not normalized or normalized in {"пока нет данных", "нет данных"} or "точный перевод недоступен" in normalized


def _normalized_fact_value(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _new_useful_fact_fields(
    previous_memory: NegotiationMemory | Mapping[str, Any] | str | None,
    current_memory: NegotiationMemory | Mapping[str, Any] | str | None,
) -> tuple[str, ...]:
    previous = parse_negotiation_memory(previous_memory)
    current = parse_negotiation_memory(current_memory)
    changed: list[str] = []
    for field_name in NEGOTIATION_FACT_FIELDS:
        before = getattr(previous, field_name)
        after = getattr(current, field_name)
        if _has_value(after) and after != before:
            changed.append(field_name)
            continue
        if len(current.conflicts.get(field_name, ())) > len(previous.conflicts.get(field_name, ())):
            changed.append(field_name)
    return tuple(changed)


def _memory_has_fact(memory: NegotiationMemory) -> bool:
    return any(_has_value(getattr(memory, field_name)) for field_name in NEGOTIATION_FACT_FIELDS)


def _has_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (Sequence, Mapping)) and not isinstance(value, (str, bytes, bytearray)):
        return bool(value)
    return True


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _join_ru(values: Sequence[str]) -> str:
    if len(values) <= 1:
        return values[0] if values else ""
    return ", ".join(values[:-1]) + " и " + values[-1]
