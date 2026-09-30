"""Deterministic extraction and missing-field planning for negotiation memory."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from app.domain.negotiation_memory import (
    NEGOTIATION_FACT_FIELDS,
    NegotiationEvidence,
    NegotiationMemory,
    merge_negotiation_memory,
    parse_negotiation_memory,
)


QuestionReason = Literal["missing", "conflict"]


@dataclass(frozen=True, slots=True)
class NegotiationMemoryQuestion:
    field: str
    reason: QuestionReason
    prompt_zh: str


@dataclass(frozen=True, slots=True)
class NegotiationMemoryPlan:
    missing_fields: tuple[str, ...]
    conflicting_fields: tuple[str, ...]
    questions: tuple[NegotiationMemoryQuestion, ...]


@dataclass(frozen=True, slots=True)
class _MessagePart:
    text: str
    source: str
    observed_at: datetime | None


_MISSING_FIELD_PRIORITY = (
    "unit_price",
    "currency",
    "quantity_context",
    "direct_kazakhstan_shipping",
    "china_forwarder_shipping",
    "lead_time",
    "unit_weight",
    "box_dimensions",
    "pieces_per_box",
    "domestic_shipping_cost",
)

_MISSING_QUESTIONS_ZH = {
    "unit_price": "请确认当前数量对应的单价。",
    "currency": "请确认报价使用的币种。",
    "quantity_context": "请确认这次报价和交期对应的采购数量。",
    "direct_kazakhstan_shipping": "请确认是否可以直接发货到哈萨克斯坦。",
    "china_forwarder_shipping": "请确认是否可以发到中国境内的货代仓库。",
    "lead_time": "请确认当前数量的生产或发货时间。",
    "unit_weight": "请确认单件产品的重量。",
    "box_dimensions": "请提供外箱尺寸（长×宽×高）。",
    "pieces_per_box": "请确认每箱装多少件。",
    "domestic_shipping_cost": "请确认发到中国货代仓库的国内运费。",
}

_FIELD_LABELS = {
    "unit_price": "单价",
    "currency": "币种",
    "quantity_context": "采购数量",
    "direct_kazakhstan_shipping": "直发哈萨克斯坦",
    "china_forwarder_shipping": "发到中国货代仓库",
    "lead_time": "交期",
    "unit_weight": "单件重量",
    "domestic_shipping_cost": "国内运费",
    "box_dimensions": "外箱尺寸",
    "pieces_per_box": "每箱数量",
}

_DRAFT_QUESTION_MARKERS = {
    "unit_price": ("单价", "价格", "报价"),
    "currency": ("币种", "人民币", "美元"),
    "quantity_context": ("采购数量", "订购数量", "需要多少件"),
    "direct_kazakhstan_shipping": ("哈萨克斯坦", "直发", "直接发国外"),
    "china_forwarder_shipping": ("货代仓库", "转运仓", "中国仓库"),
    "lead_time": ("交期", "货期", "发货时间", "多久发货", "几天发货", "今天发货", "今日发货"),
    "unit_weight": ("单件重量", "单重", "每件重量", "毛重", "重量"),
    "box_dimensions": ("外箱尺寸", "箱规", "纸箱尺寸", "包装尺寸"),
    "pieces_per_box": ("每箱", "一箱装", "每箱数量", "装箱数量"),
    "domestic_shipping_cost": ("国内运费", "货代仓库的运费", "发到货代"),
}

_QUESTION_CUES = (
    "请问",
    "请确认",
    "请提供",
    "多少",
    "多久",
    "几天",
    "是否",
    "能否",
    "可以吗",
    "吗",
    "？",
    "?",
)

_TEXT_KEYS = ("text", "message_text", "content", "original_text")
_TRANSLATION_KEYS = (
    "translated_text",
    "translation",
    "translation_ru",
    "translated_ru",
    "translated_en",
    "text_ru",
    "text_en",
)
_SERVICE_NOISE_LINES = {"智能客户专员"}
_MESSAGE_TIMESTAMP_RE = re.compile(
    r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?$"
)


def extract_negotiation_memory(
    supplier_messages: Sequence[Any] | Any,
    *,
    own_messages: Sequence[Any] | Any = (),
    extracted_at: datetime | None = None,
) -> NegotiationMemory:
    """Extract facts from chronological supplier messages and buyer context."""

    memory = NegotiationMemory()
    parts = [
        *_message_parts(supplier_messages, default_source="supplier_message"),
        *_message_parts(own_messages, default_source="own_message", force_source=True),
    ]
    for part in parts:
        incoming = _extract_message_part(part)
        memory = merge_negotiation_memory(
            memory,
            incoming,
            merged_at=part.observed_at or extracted_at,
        )

    plan = plan_missing_negotiation_fields(memory)
    memory.unanswered_fields = list(plan.missing_fields)
    if extracted_at is not None:
        memory.updated_at = _as_utc(extracted_at)
    return memory


def plan_missing_negotiation_fields(memory: NegotiationMemory | Mapping[str, Any] | str) -> NegotiationMemoryPlan:
    """Plan only unresolved useful questions, with conflicts clarified first."""

    parsed = parse_negotiation_memory(memory)
    conflicting_fields = tuple(
        field
        for field in _MISSING_FIELD_PRIORITY
        if parsed.conflicts.get(field)
    )
    missing_fields = tuple(
        field
        for field in _MISSING_FIELD_PRIORITY
        if field not in conflicting_fields
        and _field_is_relevant(field, parsed)
        and not _known(getattr(parsed, field))
    )

    questions: list[NegotiationMemoryQuestion] = []
    for field in conflicting_fields:
        questions.append(
            NegotiationMemoryQuestion(
                field=field,
                reason="conflict",
                prompt_zh=_conflict_question(field, parsed),
            )
        )
    for field in missing_fields:
        questions.append(
            NegotiationMemoryQuestion(
                field=field,
                reason="missing",
                prompt_zh=_MISSING_QUESTIONS_ZH[field],
            )
        )
    return NegotiationMemoryPlan(
        missing_fields=missing_fields,
        conflicting_fields=conflicting_fields,
        questions=tuple(questions),
    )


def negotiation_memory_prompt_context(
    memory: NegotiationMemory | Mapping[str, Any] | str,
) -> dict[str, Any]:
    parsed = parse_negotiation_memory(memory)
    return {
        "known_facts": {
            field: getattr(parsed, field)
            for field in NEGOTIATION_FACT_FIELDS
            if _known(getattr(parsed, field))
        },
        "conflicts": {
            field: [entry.to_dict() for entry in entries]
            for field, entries in parsed.conflicts.items()
            if entries
        },
        "updated_at": parsed.updated_at.isoformat() if parsed.updated_at is not None else None,
    }


def disallowed_suggested_reply_fields(
    draft: str,
    *,
    memory: NegotiationMemory | Mapping[str, Any] | str,
    plan: NegotiationMemoryPlan,
) -> tuple[str, ...]:
    allowed = set(plan.missing_fields) | set(plan.conflicting_fields)
    asked = _asked_draft_fields(draft)
    return tuple(
        field
        for field in _MISSING_FIELD_PRIORITY
        if field in asked and field not in allowed
    )


def build_safe_missing_fields_draft(plan: NegotiationMemoryPlan) -> str:
    if not plan.questions:
        return "谢谢，已记录这些信息。"
    prompts = [question.prompt_zh.rstrip("。") for question in plan.questions]
    return "您好，" + "；".join(prompts) + "。谢谢。"


def _extract_message_part(part: _MessagePart) -> NegotiationMemory:
    text = _clean_text(part.text)
    if not text:
        return NegotiationMemory(updated_at=part.observed_at)

    facts: dict[str, Any] = {}
    confidence: dict[str, float] = {}
    evidence: dict[str, list[NegotiationEvidence]] = {}
    own_message = part.source.startswith("own_message")

    quantity = _extract_quantity_context(text)
    if quantity is not None:
        _record_fact(
            facts,
            confidence,
            evidence,
            field="quantity_context",
            value=quantity,
            source=part.source,
            text=text,
            confidence=_source_confidence(part.source, 0.93),
            observed_at=part.observed_at,
        )

    if not own_message:
        extractors = (
            ("unit_price", _extract_unit_price, 0.97),
            ("lead_time", _extract_lead_time, 0.94),
            ("unit_weight", _extract_unit_weight, 0.95),
            ("carton_weight", _extract_carton_weight, 0.96),
            ("direct_kazakhstan_shipping", _extract_direct_kazakhstan_shipping, 0.98),
            ("china_forwarder_shipping", _extract_china_forwarder_shipping, 0.97),
            ("domestic_shipping_cost", _extract_domestic_shipping_cost, 0.95),
            ("box_dimensions", _extract_box_dimensions, 0.96),
            ("pieces_per_box", _extract_pieces_per_box, 0.96),
        )
        for field, extractor, base_confidence in extractors:
            value = extractor(text)
            if value is None:
                continue
            _record_fact(
                facts,
                confidence,
                evidence,
                field=field,
                value=value,
                source=part.source,
                text=text,
                confidence=_source_confidence(part.source, base_confidence),
                observed_at=part.observed_at,
            )

        currency = _currency_from_text(text) if "unit_price" in facts else None
        if currency is not None:
            _record_fact(
                facts,
                confidence,
                evidence,
                field="currency",
                value=currency,
                source=part.source,
                text=text,
                confidence=_source_confidence(part.source, 0.97),
                observed_at=part.observed_at,
            )

    return NegotiationMemory(
        **facts,
        evidence=evidence,
        confidence=confidence,
        updated_at=part.observed_at,
    )


def _record_fact(
    facts: dict[str, Any],
    confidence_by_field: dict[str, float],
    evidence_by_field: dict[str, list[NegotiationEvidence]],
    *,
    field: str,
    value: Any,
    source: str,
    text: str,
    confidence: float,
    observed_at: datetime | None,
) -> None:
    facts[field] = value
    confidence_by_field[field] = confidence
    evidence_by_field[field] = [
        NegotiationEvidence(
            value=value,
            source=source,
            text=text[:1000],
            confidence=confidence,
            observed_at=observed_at,
        )
    ]


def _message_parts(
    messages: Sequence[Any] | Any,
    *,
    default_source: str,
    force_source: bool = False,
) -> list[_MessagePart]:
    values = (
        list(messages)
        if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes, Mapping))
        else [messages]
    )
    parts: list[_MessagePart] = []
    for item in values:
        if item is None:
            continue
        if isinstance(item, str):
            text = _clean_supplier_message_text(item)
            if text:
                parts.append(_MessagePart(text=text, source=default_source, observed_at=None))
            continue

        source = default_source if force_source else _message_source(item, default=default_source)
        observed_at = _message_datetime(item)
        text = _first_value(item, _TEXT_KEYS)
        if text:
            parts.append(_MessagePart(text=text, source=source, observed_at=observed_at))
        for translated_text in _all_values(item, _TRANSLATION_KEYS):
            if translated_text and _clean_text(translated_text) != _clean_text(text):
                parts.append(
                    _MessagePart(
                        text=translated_text,
                        source=f"{source}_translation",
                        observed_at=observed_at,
                    )
                )
    return parts


def _message_source(value: Any, *, default: str) -> str:
    outgoing = _value(value, "is_outgoing")
    if isinstance(outgoing, bool):
        return "own_message" if outgoing else "supplier_message"
    raw = str(
        _value(value, "source")
        or _value(value, "role")
        or _value(value, "direction")
        or _value(value, "sender")
        or ""
    ).casefold()
    if raw in {"own", "self", "buyer", "user", "outgoing", "sent"}:
        return "own_message"
    if raw in {"supplier", "seller", "incoming", "received"}:
        return "supplier_message"
    return default


def _message_datetime(value: Any) -> datetime | None:
    for key in ("observed_at", "created_at", "timestamp", "sent_at", "read_at"):
        parsed = _parse_datetime(_value(value, key))
        if parsed is not None:
            return parsed
    return None


def _extract_unit_price(text: str) -> int | float | None:
    patterns = (
        r"(?:单价|价格|报价)(?:是|为|:|：)?\s*[￥¥]?\s*(\d+(?:[.,]\d+)?)\s*(?:元|人民币|rmb|cny|yuan)?(?:\s*(?:/|每|一)\s*(?:个|件|只))?",
        r"[￥¥]?\s*(\d+(?:[.,]\d+)?)\s*(?:元|人民币|rmb|cny|yuan)\s*(?:/|每|一|per\s*)?(?:个|件|只|pcs?|pieces?|unit|item)",
        r"(?:unit\s+price|price)(?:\s+is|\s*[:=])?\s*[￥¥$]?\s*(\d+(?:[.,]\d+)?)\s*(?:rmb|cny|yuan|元)?(?:\s*(?:per|/|each)\s*(?:piece|unit|item|pc)?)?",
        r"(\d+(?:[.,]\d+)?)\s*(?:rmb|cny|yuan)\s*(?:per\s+(?:piece|unit|item)|each)",
        r"(?:цена|стоимость)(?:\s+за\s+(?:штуку|единицу))?\s*(?:составляет|равна|:|—|-)?\s*(\d+(?:[.,]\d+)?)\s*(?:юан(?:ь|я|ей)?|rmb|cny)",
        r"(\d+(?:[.,]\d+)?)\s*(?:юан(?:ь|я|ей)?|rmb|cny)\s+за\s+(?:штуку|единицу)",
    )
    match = _first_match(text, patterns)
    return _number(match) if match is not None else None


def _currency_from_text(text: str) -> str | None:
    if re.search(r"(?:人民币|rmb|cny|yuan|юан(?:ь|я|ей)?|[￥¥]|\d\s*元)", text, flags=re.IGNORECASE):
        return "CNY"
    if re.search(r"(?:usd|us\s*dollars?|доллар(?:ов|а)?|\$)", text, flags=re.IGNORECASE):
        return "USD"
    if re.search(r"(?:kzt|тенге|₸)", text, flags=re.IGNORECASE):
        return "KZT"
    return None


def _extract_quantity_context(text: str) -> str | None:
    patterns = (
        r"(?:数量|订购|采购|需要|购买|要)(?:是|为|:|：)?\s*(\d{1,7})\s*(?:个|件|只|套)",
        r"(\d{1,7})\s*(?:个|件|只|套)\s*(?:大概|大约|约|预计)?\s*\d{1,3}\s*(?:[-~—到至]\s*\d{1,3}\s*)?天",
        r"(?:quantity|order(?:ing)?|need|buy|for)\D{0,10}(\d{1,7})\s*(?:pcs?|pieces?|units?|items?)",
        r"(?:нужно|заказ(?:ать|ано|а)?|количество|покупаем|для)\D{0,10}(\d{1,7})\s*(?:шт(?:ук[аи]?|\.)?|единиц(?:а|ы)?)",
    )
    match = _first_match(text, patterns)
    if match is not None:
        return f"{int(match)} pieces"

    generic_patterns = (
        r"(?<!\d)(\d{1,7})\s*(?:个|件|只|套)",
        r"(?<!\d)(\d{1,7})\s*(?:pcs?|pieces?|units?|шт(?:ук[аи]?|\.)?)(?!\w)",
    )
    for pattern in generic_patterns:
        generic = re.search(pattern, text, flags=re.IGNORECASE)
        if generic and not _carton_context(text, generic.start(), generic.end()):
            return f"{int(generic.group(1))} pieces"
    return None


def _extract_lead_time(text: str) -> str | None:
    if re.search(r"(?:今天|今日)\s*(?:可以|可)?\s*发货", text, flags=re.IGNORECASE):
        return "today"

    range_match = re.search(
        r"(?<!\d)(\d{1,3})\s*(?:-|~|—|到|至)\s*(\d{1,3})\s*(?:天|日|days?(?!\w)|дн(?:я|ей)?(?!\w))",
        text,
        flags=re.IGNORECASE,
    )
    if range_match:
        return f"{int(range_match.group(1))}-{int(range_match.group(2))} days"

    patterns = (
        r"(?:交期|货期|生产周期|发货时间|生产时间|lead\s*time|dispatch\s*time|ready\s+in|takes?)\D{0,12}(\d{1,3})\s*(?:天|日|days?)",
        r"(?:срок|изготовление|производство|отправка|готовность)\D{0,16}(\d{1,3})\s*(?:день|дня|дней)",
    )
    match = _first_match(text, patterns)
    return f"{int(match)} days" if match is not None else None


def _extract_unit_weight(text: str) -> str | None:
    patterns = (
        r"(?:单重|单个(?:产品)?重量|每(?:个|件|只)(?:产品)?(?:重量)?|净重)(?:是|为|约|大约|:|：)?\s*(\d+(?:[.,]\d+)?)\s*(克|g|kg|公斤|千克)",
        r"(\d+(?:[.,]\d+)?)\s*(克|g|kg|公斤|千克)\s*(?:/|每|一个|一件|一只|per\s*)?(?:个|件|只|piece|unit|item)",
        r"(?:unit\s+weight|weight\s+per\s+(?:piece|unit)|each\s+(?:piece|unit)\s+weighs?)\D{0,10}(\d+(?:[.,]\d+)?)\s*(g|kg|grams?|kilograms?)",
        r"(?:вес\s+(?:одной|одного|единицы|штуки)|кажд(?:ая|ый)\s+\w+\s+весит)\D{0,10}(\d+(?:[.,]\d+)?)\s*(г|гр|кг|gram|kg)",
    )
    match = _first_groups(text, patterns)
    if match is None:
        return None
    return f"{_format_number(match[0])} {_weight_unit(match[1])}"


def _extract_carton_weight(text: str) -> str | None:
    match = _first_groups(
        text,
        (
            r"毛重(?:是|为|约|大约|:|：)?\s*(\d+(?:[.,]\d+)?)\s*(克|g|kg|公斤|千克)",
            r"(?:gross\s+weight|вес\s+брутто)\D{0,10}(\d+(?:[.,]\d+)?)\s*(g|kg|grams?|kilograms?|г|гр|кг)",
        ),
    )
    if match is None:
        return None
    return f"{_format_number(match[0])} {_weight_unit(match[1])}"


def _extract_direct_kazakhstan_shipping(text: str) -> bool | None:
    negative_patterns = (
        r"(?:不能|无法|不可以|没法|不支持|没有办法|不)\s*(?:直接)?(?:发|寄|运|配送)[^。；\n]{0,24}(?:哈萨克斯坦|国外|境外)",
        r"(?:哈萨克斯坦|国外|境外)[^。；\n]{0,24}(?:不能|无法|不可以|没法|不支持)(?:发|寄|运|配送)",
        r"(?:cannot|can't|do\s+not|don't|does\s+not|doesn't|no)\s+(?:ship|send|deliver|direct\s+shipping)[^.\n]{0,35}(?:kazakhstan|abroad|international)",
        r"direct\s+(?:shipping|delivery)\s+to\s+kazakhstan[^.\n]{0,20}(?:unavailable|not\s+available|not\s+supported)",
        r"(?:не\s+(?:можем|может|отправляем|доставляем)|нет\s+прямой\s+доставки)[^.\n]{0,40}(?:казахстан|за\s+границу)",
        r"(?:напрямую\s+)?(?:в\s+)?казахстан[^.\n]{0,25}не\s+(?:отправляем|доставляем|можем)",
        r"прям(?:ой|ая)\s+доставк(?:и|а)[^.\n]{0,25}(?:в\s+)?казахстан[^.\n]{0,20}нет",
    )
    positive_patterns = (
        r"(?:可以|能|支持)\s*(?:直接)?(?:发|寄|运|配送)[^。；\n]{0,24}哈萨克斯坦",
        r"(?:can|able\s+to)\s+(?:ship|send|deliver)[^.\n]{0,30}(?:directly\s+)?to\s+kazakhstan",
        r"(?:можем|можно)\s+(?:напрямую\s+)?(?:отправить|доставить)[^.\n]{0,30}(?:в\s+)?казахстан",
    )
    return _extract_boolean(text, negative_patterns=negative_patterns, positive_patterns=positive_patterns)


def _extract_china_forwarder_shipping(text: str) -> bool | None:
    destination = r"(?:中国境内|国内|中国)?(?:货代|转运|中转)?仓库|(?:中国境内|国内)?货代"
    negative_patterns = (
        rf"(?:不能|无法|不可以|没法|不支持)\s*(?:发|寄|运|配送)[^。；，,\n]{{0,24}}(?:{destination})",
        r"(?:cannot|can't|do\s+not|don't|does\s+not|doesn't)\s+(?:ship|send|deliver)[^.,;\n]{0,35}(?:china|chinese|domestic)[^.,;\n]{0,18}(?:warehouse|freight\s+forwarder)",
        r"(?:cannot|can't|do\s+not|don't|does\s+not|doesn't)\s+(?:ship|send|deliver)[^.,;\n]{0,35}(?:warehouse|freight\s+forwarder)[^.,;\n]{0,18}(?:in\s+china|chinese|domestic)",
        r"не\s+(?:можем|может|отправляем|доставляем)[^.,;\n]{0,40}(?:склад|карго|посредник|форвардер)[^.,;\n]{0,20}(?:в\s+китае|китайск)",
        r"не\s+(?:можем|может|отправляем|доставляем)[^.,;\n]{0,30}китайск[^.,;\n]{0,15}(?:склад|карго|посредник|форвардер)",
    )
    positive_patterns = (
        rf"(?:可以|能|支持)\s*(?:发|寄|运|配送)[^。；\n]{{0,24}}(?:{destination})",
        rf"(?:{destination})[^。；\n]{{0,24}}(?:可以|能)(?:发|寄|运|配送)?",
        r"(?:can|able\s+to)\s+(?:ship|send|deliver)[^.\n]{0,35}(?:china|chinese|domestic)[^.\n]{0,18}(?:warehouse|freight\s+forwarder)",
        r"(?:can|able\s+to)\s+(?:ship|send|deliver)[^.\n]{0,35}(?:warehouse|freight\s+forwarder)[^.\n]{0,18}(?:in\s+china|chinese|domestic)",
        r"(?:можем|можно)\s+(?:отправить|доставить)[^.\n]{0,40}(?:на\s+)?(?:склад|карго|посредник|форвардер)[^.\n]{0,20}(?:в\s+китае|китайск)",
        r"(?:можем|можно)\s+(?:отправить|доставить)[^.\n]{0,30}(?:на\s+)?китайск[^.\n]{0,15}(?:склад|карго|посредник|форвардер)",
    )
    return _extract_boolean(text, negative_patterns=negative_patterns, positive_patterns=positive_patterns)


def _extract_domestic_shipping_cost(text: str) -> str | None:
    if re.search(
        r"运费\s*(?:按|以)\s*(?:实际)?\s*下单(?:时)?\s*(?:由)?\s*系统\s*(?:计算|核算)",
        text,
        flags=re.IGNORECASE,
    ):
        return "system-calculated at checkout"

    patterns = (
        r"(?:国内运费|国内物流费|国内快递费|发到[^。；\n]{0,20}(?:货代|转运|国内|中国)[^。；\n]{0,12}(?:仓库)?(?:的)?(?:运费|物流费|快递费))(?:是|为|:|：)?\s*[￥¥]?\s*(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|yuan)?",
        r"(?:运费|物流费|快递费)(?:是|为|:|：)?\s*[￥¥]?\s*(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|yuan)[^。；\n]{0,24}(?:货代|转运|国内|中国)(?:仓库)?",
        r"(?:domestic\s+(?:shipping|freight)|shipping\s+to\s+(?:the\s+)?(?:china|chinese)\s+(?:warehouse|forwarder))\D{0,20}(\d+(?:[.,]\d+)?)\s*(?:rmb|cny|yuan)",
        r"(?:shipping|freight)(?:\s+cost)?\D{0,12}(\d+(?:[.,]\d+)?)\s*(?:rmb|cny|yuan)[^.\n]{0,25}(?:china|chinese)\s+(?:warehouse|forwarder)",
        r"(?:доставка|перевозка)\s+до\s+(?:китайского\s+)?(?:склада|карго|посредника|форвардера)[^\d]{0,20}(\d+(?:[.,]\d+)?)\s*(?:юан(?:ь|я|ей)?|rmb|cny)",
        r"(?:доставка|перевозка)\D{0,12}(\d+(?:[.,]\d+)?)\s*(?:юан(?:ь|я|ей)?|rmb|cny)[^.\n]{0,25}до\s+(?:китайского\s+)?(?:склада|карго|посредника|форвардера)",
    )
    match = _first_match(text, patterns)
    if match is None:
        return None
    currency = _currency_from_text(text) or "CNY"
    return f"{_format_number(match)} {currency}"


def _extract_box_dimensions(text: str) -> str | None:
    patterns = (
        r"(?:外箱尺寸|纸箱尺寸|箱规|包装尺寸)(?:是|为|:|：)?\s*(\d+(?:[.,]\d+)?)\s*[xX*×]\s*(\d+(?:[.,]\d+)?)\s*[xX*×]\s*(\d+(?:[.,]\d+)?)\s*(cm|厘米|公分|mm|毫米)?",
        r"(?:carton|box|package)\s+(?:dimensions?|size)\D{0,12}(\d+(?:[.,]\d+)?)\s*[xX*×]\s*(\d+(?:[.,]\d+)?)\s*[xX*×]\s*(\d+(?:[.,]\d+)?)\s*(cm|mm|centimeters?|millimeters?)?",
        r"(?:размер(?:ы)?\s+(?:коробки|короба|картона))\D{0,12}(\d+(?:[.,]\d+)?)\s*[xX*×хХ]\s*(\d+(?:[.,]\d+)?)\s*[xX*×хХ]\s*(\d+(?:[.,]\d+)?)\s*(см|мм|cm|mm)?",
    )
    match = _first_groups(text, patterns)
    if match is None:
        return None
    unit = _dimension_unit(match[3] if len(match) > 3 else None)
    values = " x ".join(_format_number(value) for value in match[:3])
    return f"{values} {unit}"


def _extract_pieces_per_box(text: str) -> int | str | None:
    chinese_match = re.search(
        r"(?:每箱|一箱|每个外箱)(?:可以)?(?:装|装箱|有|含)?\s*(\d{1,6})\s*(双|个|件|只|套)",
        text,
        flags=re.IGNORECASE,
    )
    if chinese_match:
        quantity = int(chinese_match.group(1))
        return f"{quantity} pairs" if chinese_match.group(2) == "双" else quantity

    patterns = (
        r"(?:装箱数量|每箱数量)(?:是|为|:|：)?\s*(\d{1,6})",
        r"(\d{1,6})\s*(?:pcs?|pieces?|units?|items?)\s+(?:per|in\s+(?:each|one))\s+(?:carton|box)",
        r"(?:carton|box)\s+(?:contains?|holds?|has)\s*(\d{1,6})\s*(?:pcs?|pieces?|units?|items?)",
        r"(?:в\s+(?:одной|каждой)\s+коробке|коробка\s+содержит)\D{0,8}(\d{1,6})\s*(?:шт(?:ук[аи]?|\.)?|единиц)",
        r"(\d{1,6})\s*(?:шт(?:ук[аи]?|\.)?|единиц)\s+в\s+(?:коробке|коробе)",
    )
    match = _first_match(text, patterns)
    return int(match) if match is not None else None


def _field_is_relevant(field: str, memory: NegotiationMemory) -> bool:
    if field == "currency":
        return _known(memory.unit_price)
    if field == "china_forwarder_shipping":
        return memory.direct_kazakhstan_shipping is False
    if field == "domestic_shipping_cost":
        return memory.china_forwarder_shipping is True
    if field == "unit_weight":
        return not _known(memory.carton_weight)
    return True


def _asked_draft_fields(draft: str) -> set[str]:
    normalized = _clean_text(draft)
    if not normalized:
        return set()
    segments = [segment for segment in re.split(r"(?<=[。！？!?；;])|\n+", normalized) if segment]
    asked: set[str] = set()
    for segment in segments:
        compact = re.sub(r"\s+", "", segment).casefold()
        if not any(cue.casefold() in compact for cue in _QUESTION_CUES):
            continue
        for field, markers in _DRAFT_QUESTION_MARKERS.items():
            if any(_marker_is_asked(compact, marker.casefold()) for marker in markers):
                asked.add(field)
    return asked


def _marker_is_asked(segment: str, marker: str) -> bool:
    start = segment.find(marker)
    if start < 0:
        return False
    window = segment[max(0, start - 12) : start + len(marker) + 16]
    return any(cue.casefold() in window for cue in _QUESTION_CUES)


def _conflict_question(field: str, memory: NegotiationMemory) -> str:
    conflict = memory.conflicts[field][-1]
    label = _FIELD_LABELS.get(field, field)
    kept = _display_value(conflict.kept_value)
    incoming = _display_value(conflict.conflicting_value)
    return f"关于{label}，现有信息有冲突（{kept} / {incoming}）。请确认当前准确值。"


def _source_confidence(source: str, base: float) -> float:
    if source.startswith("own_message"):
        return min(base, 0.9)
    if source.endswith("_translation"):
        return max(0.7, round(base - 0.08, 2))
    return base


def _extract_boolean(
    text: str,
    *,
    negative_patterns: Sequence[str],
    positive_patterns: Sequence[str],
) -> bool | None:
    if any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in negative_patterns):
        return False
    if any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in positive_patterns):
        return True
    return None


def _first_match(text: str, patterns: Sequence[str]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _first_groups(text: str, patterns: Sequence[str]) -> tuple[str, ...] | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return tuple(group for group in match.groups() if group is not None)
    return None


def _carton_context(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - 20) : min(len(text), end + 20)].casefold()
    return any(
        marker in window
        for marker in ("每箱", "一箱", "装箱", "carton", "per box", "per carton", "в коробке")
    )


def _number(value: str) -> int | float:
    parsed = float(value.replace(",", "."))
    return int(parsed) if parsed.is_integer() else parsed


def _format_number(value: str) -> str:
    normalized = value.replace(",", ".")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized


def _weight_unit(value: str) -> str:
    return "kg" if value.casefold() in {"kg", "公斤", "千克", "kilogram", "kilograms", "кг"} else "g"


def _dimension_unit(value: str | None) -> str:
    return "mm" if str(value or "").casefold() in {"mm", "毫米", "millimeter", "millimeters", "мм"} else "cm"


def _display_value(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _known(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (Sequence, Mapping)) and not isinstance(value, (str, bytes)):
        return bool(value)
    return True


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _clean_supplier_message_text(value: Any) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return ""

    timestamp_index = next(
        (index for index, line in enumerate(lines) if _MESSAGE_TIMESTAMP_RE.fullmatch(line)),
        None,
    )
    if timestamp_index is not None and 0 < timestamp_index <= 2 and timestamp_index + 1 < len(lines):
        # Wrapped diagnostics put the supplier/display name before the timestamp.
        lines = lines[timestamp_index + 1 :]
    else:
        lines = [line for line in lines if not _MESSAGE_TIMESTAMP_RE.fullmatch(line)]

    lines = [line for line in lines if line not in _SERVICE_NOISE_LINES]
    return _clean_text(" ".join(lines))


def _first_value(value: Any, keys: Sequence[str]) -> str:
    for key in keys:
        text = _clean_supplier_message_text(_value(value, key))
        if text:
            return text
    return ""


def _all_values(value: Any, keys: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for key in keys:
        text = _clean_supplier_message_text(_value(value, key))
        normalized = text.casefold()
        if text and normalized not in seen:
            seen.add(normalized)
            result.append(text)
    return result


def _value(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return _as_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


assert set(_MISSING_FIELD_PRIORITY).issubset(NEGOTIATION_FACT_FIELDS)
