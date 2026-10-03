"""Canonical, evidence-first semantic authority for the primary 1688 check flow."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from app.domain.negotiation_memory import (
    CANONICAL_NEGOTIATION_SCHEMA_VERSION,
    NEGOTIATION_FACT_FIELDS,
    NegotiationConflict,
    NegotiationEvidence,
    NegotiationMemory,
    NegotiationObservation,
    NegotiationRequirement,
    NegotiationStateConflict,
    PendingNegotiationDraft,
    SupplierQuestion,
    SupplierFact,
    parse_negotiation_memory,
)


_ORIGINAL_REQUIREMENT = "original_buyer_requirement"
_SENT_QUESTION = "sent_buyer_question"
_PRODUCT_METADATA = "product_metadata"
_INTERNAL_DEFAULT = "internal_default"
_SUPPLIER_REPLY = "supplier_reply"
_CONSOLIDATION_WAREHOUSE_ROUTE = "supplier_to_consolidation_warehouse"
# Conditional follow-up slot: only live once the direct-shipping question is
# closed with a confirmed NEGATIVE supplier fact and the forwarder route exists.
_TRANSIT_WAREHOUSE_FOLLOWUP_KEY = "transit_warehouse_logistics"
# Fixed normalized substring that identifies the follow-up inside any sent
# outbound text, so it is never proposed twice even when the address changes.
_TRANSIT_WAREHOUSE_FOLLOWUP_SENT_CORE = "发货到转运仓库的国内运费是多少"
# Topic-linkage map for the sent-question exclusion: the transit-warehouse
# follow-up asks for the domestic shipping cost to the warehouse in the same
# sentence, so once that topic has been sent, the standalone
# domestic_shipping_cost question counts as already asked.  The 2A wording
# guard only sees exact question texts and cannot catch this overlap.
# Normalized substrings that prove the transit-warehouse topic has been sent
# even when the exact canonical question text does not match byte-for-byte.
_TRANSIT_WAREHOUSE_SENT_TOPIC_MARKERS = ("转运仓库",)
_TOPIC_ALREADY_ASKED_LINKS: dict[str, tuple[str, ...]] = {
    _TRANSIT_WAREHOUSE_FOLLOWUP_KEY: ("domestic_shipping_cost",),
}
# Per-source normalized substrings proving the source topic has been sent even
# when the exact canonical question text does not match byte-for-byte.
_TOPIC_SENT_DETECTORS: dict[str, tuple[str, ...]] = {
    _TRANSIT_WAREHOUSE_FOLLOWUP_KEY: (
        _TRANSIT_WAREHOUSE_FOLLOWUP_SENT_CORE,
        *_TRANSIT_WAREHOUSE_SENT_TOPIC_MARKERS,
    ),
}

_REQUIREMENT_ORDER = (
    "box_dimensions",
    "carton_weight",
    "pieces_per_box",
    "material",
    "available_sizes",
    "available_colors",
    "production_cycle",
    "lead_time",
    "transit_time",
    "shipping_method",
    "freight_calculation",
    "domestic_shipping_cost",
    "direct_kazakhstan_shipping",
    "packaging_details",
    "protective_packaging",
    "individual_pair_box",
    "size_chart",
    "china_forwarder_shipping",
    "unit_weight",
    "unit_price",
    "total_price",
    "currency",
    "payment_terms",
    "trade_terms",
    "customization_available",
    "quantity_context",
)

_SELF_PROVIDED_KEYS = {"quantity_context"}

_REQUIREMENT_MARKERS: dict[str, tuple[str, ...]] = {
    "box_dimensions": (
        "包装尺寸",
        "包装箱尺寸",
        "外箱尺寸",
        "箱规",
        "размер упаков",
        "размер короб",
        "packaging dimensions",
        "carton dimensions",
        "box dimensions",
    ),
    "carton_weight": ("毛重", "общий вес", "вес брутто", "gross weight", "carton weight"),
    "pieces_per_box": (
        "每箱数量",
        "每箱",
        "一箱装",
        "количество в короб",
        "штук в короб",
        "pieces per carton",
        "pieces per box",
    ),
    "lead_time": (
        "发货时间",
        "多久发货",
        "几天发货",
        "什么时候发货",
        "什么时候要货",
        "交期",
        "货期",
        "交货时间",
        "срок отправ",
        "когда отправ",
        "shipping time",
        "dispatch time",
        "lead time",
    ),
    "transit_time": (
        "运输时效",
        "运输时间",
        "到货时间",
        "在途时间",
        "大概需要多长时间",
        "срок доставки",
        "время в пути",
        "транзитное время",
        "сколько примерно занимает доставка",
        "сколько времени занимает доставка",
        "сколько занимает доставка",
        "transit time",
        "delivery time",
        "how long does delivery take",
    ),
    "shipping_method": (
        "运输方式",
        "物流方式",
        "发货方式",
        "способ доставки",
        "метод доставки",
        "способ отправки",
        "каким способом отправляете",
        "каким способом отправляется",
        "shipping method",
        "delivery method",
    ),
    "production_cycle": (
        "生产周期",
        "生产时间",
        "производственный цикл",
        "срок производства",
        "production cycle",
        "production time",
    ),
    "freight_calculation": (
        "运费",
        "物流费用",
        "стоимость доставки",
        "расчёт доставки",
        "расчет доставки",
        "freight cost",
        "shipping cost",
        "freight calculation",
    ),
    "protective_packaging": (
        "加固包装",
        "包装加固",
        "защитная упаков",
        "усиленная упаков",
        "protective packaging",
        "reinforced packaging",
        "protection",
        "damage risk",
        "prevent damage",
        "защита",
        "защищён от повреж",
        "защищен от повреж",
        "риск повреж",
        "предотвратить повреж",
        "безопасная ли доставка",
        "безопасна ли доставка",
        "сохранность при доставке",
        "防止损坏",
        "防止运输损坏",
        "运输过程中防护",
        "容易损坏",
        "防止破损",
        "防破损",
        "防震",
    ),
    "packaging_details": (
        "包装方式",
        "包装情况",
        "使用什么包装",
        "用什么包装",
        "упаков",
        "как упаковывают",
        "как упакован товар",
        "packaging",
        "packing method",
    ),
    "china_forwarder_shipping": (
        "货代仓库",
        "转运仓",
        "中国仓库",
        "склад в китае",
        "карго в китае",
        "china forwarder",
    ),
    "unit_weight": ("单件重量", "单个重量", "单重", "净重", "вес единицы", "unit weight", "item weight"),
    "unit_price": (
        "单价",
        "报价",
        "价格",
        "точная цена",
        "цена за",
        "unit price",
        "exact price",
        "ask price",
        "quote",
    ),
    "total_price": (
        "总价",
        "订单总额",
        "общая стоимость",
        "итоговая стоимость",
        "сумма заказа",
        "total price",
        "order total",
    ),
    "currency": ("币种", "валюта", "currency"),
    "payment_terms": (
        "付款条件",
        "支付条件",
        "оплата",
        "условия оплаты",
        "payment terms",
        "payment conditions",
    ),
    "trade_terms": (
        "贸易条款",
        "交货条款",
        "условия поставки",
        "торговые условия",
        "trade terms",
        "incoterms",
    ),
    "material": ("材质", "材料", "материал", "material"),
    "available_sizes": (
        "可选尺寸",
        "可选颜色/尺寸",
        "可选颜色和尺寸",
        "доступные размеры",
        "available sizes",
    ),
    "available_colors": (
        "可选颜色",
        "可选颜色/尺寸",
        "可选颜色和尺寸",
        "доступные цвета",
        "available colors",
    ),
    "size_chart": ("尺码表", "таблица размеров", "size chart"),
    "individual_pair_box": (
        "一双一盒",
        "每双单独盒",
        "每双单独装盒",
        "отдельная коробка для каждой пары",
        "individual pair box",
        "separate box for every pair",
    ),
    "customization_available": ("定制", "кастомизац", "customization", "customisation"),
    "quantity_context": (
        "多少数量",
        "数量是多少",
        "需要多少数量",
        "要多少数量",
        "订多少",
        "多少双",
        "多少个",
        "订单数量",
        "数量要求",
    ),
    "domestic_shipping_cost": (
        "国内运费",
        "доставка по китаю",
        "domestic shipping cost",
        "china domestic freight",
    ),
}

_REQUIREMENT_LABELS_RU = {
    _CONSOLIDATION_WAREHOUSE_ROUTE: "Доставка поставщиком до консолидационного склада",
    "box_dimensions": "Размеры упаковки",
    "carton_weight": "Общий вес",
    "pieces_per_box": "Количество в коробке",
    "lead_time": "Срок отправки",
    "transit_time": "Срок перевозки до Казахстана",
    "shipping_method": "Способ доставки",
    "freight_calculation": "Расчёт стоимости доставки",
    "domestic_shipping_cost": "Стоимость доставки по Китаю",
    "direct_kazakhstan_shipping": "Возможность прямой доставки в Казахстан",
    "packaging_details": "Способ упаковки",
    "protective_packaging": "Защитная упаковка для международной перевозки",
    "china_forwarder_shipping": "Отправка на склад/карго в Китае",
    "unit_weight": "Вес единицы",
    "unit_price": "Точная цена",
    "total_price": "Общая стоимость заказа",
    "currency": "Валюта цены",
    "payment_terms": "Условия оплаты",
    "trade_terms": "Условия поставки / Incoterms",
    "material": "Материал",
    "available_sizes": "Доступные размеры",
    "available_colors": "Доступные цвета",
    "size_chart": "Таблица размеров",
    "production_cycle": "Производственный цикл",
    "individual_pair_box": "Отдельная коробка для каждой пары",
    "stock_status": "Наличие товара",
    "customization_available": "Возможность кастомизации",
    "quantity_context": "Количество для расчёта",
}

_QUESTION_RU = {
    "box_dimensions": "Уточните, пожалуйста, размеры упаковки/коробки (Д×Ш×В).",
    "carton_weight": "Уточните, пожалуйста, общий вес каждой коробки.",
    "pieces_per_box": "Уточните, пожалуйста, количество товара в каждой коробке.",
    "lead_time": "Уточните, пожалуйста, срок отправки.",
    "transit_time": "Уточните, пожалуйста, срок перевозки до Казахстана.",
    "shipping_method": "Уточните, пожалуйста, способ доставки.",
    "freight_calculation": "Уточните, пожалуйста, как рассчитывается стоимость доставки.",
    "domestic_shipping_cost": "Уточните, пожалуйста, стоимость доставки по Китаю.",
    "direct_kazakhstan_shipping": "Возможна ли прямая доставка в Казахстан?",
    "packaging_details": "Уточните, пожалуйста, способ упаковки.",
    "protective_packaging": "Можно ли усилить упаковку для международной перевозки?",
    "china_forwarder_shipping": "Можно ли отправить товар на склад/карго в Китае?",
    "unit_weight": "Уточните, пожалуйста, вес одной единицы.",
    "unit_price": "Уточните, пожалуйста, точную цену.",
    "total_price": "Подтвердите, пожалуйста, общую стоимость заказа.",
    "currency": "Уточните, пожалуйста, валюту цены.",
    "payment_terms": "Уточните, пожалуйста, условия и порядок оплаты.",
    "trade_terms": "Уточните, пожалуйста, условия поставки / Incoterms.",
    "material": "Уточните, пожалуйста, материал товара.",
    "available_sizes": "Уточните, пожалуйста, доступные размеры.",
    "available_colors": "Уточните, пожалуйста, доступные цвета.",
    "size_chart": "Пришлите, пожалуйста, таблицу размеров.",
    "production_cycle": "Уточните, пожалуйста, производственный цикл.",
    "individual_pair_box": "Предусмотрена ли отдельная коробка для каждой пары?",
    "customization_available": "Возможна ли кастомизация?",
    _TRANSIT_WAREHOUSE_FOLLOWUP_KEY: (
        "Подскажите, пожалуйста: возможна ли отправка на наш склад/карго в Китае "
        "и сколько стоит доставка по Китаю до этого склада?"
    ),
}

_QUESTION_ZH = {
    "box_dimensions": "请提供包装/纸箱尺寸（长×宽×高）。",
    "carton_weight": "请提供每箱毛重。",
    "pieces_per_box": "请提供每箱数量。",
    "lead_time": "请确认发货时间。",
    "transit_time": "请确认到哈萨克斯坦的运输时效。",
    "shipping_method": "请说明发往哈萨克斯坦的运输方式。",
    "freight_calculation": "请说明运费如何计算。",
    "domestic_shipping_cost": "请提供中国境内运费。",
    "direct_kazakhstan_shipping": "请问可以直接发货到哈萨克斯坦吗？",
    "packaging_details": "请说明包装方式。",
    "protective_packaging": "请问国际运输可以加固包装并防止损坏吗？",
    "china_forwarder_shipping": "可以发货到中国境内的货代仓库吗？",
    "unit_weight": "请提供单件重量。",
    "unit_price": "请提供准确单价。",
    "total_price": "请确认订单总价。",
    "currency": "请确认报价币种。",
    "payment_terms": "请确认付款条件。",
    "trade_terms": "请确认贸易条款（Incoterms）。",
    "material": "请确认产品材质。",
    "available_sizes": "请提供可选尺寸。",
    "available_colors": "请提供可选颜色。",
    "size_chart": "请提供尺码表。",
    "production_cycle": "请确认生产周期。",
    "individual_pair_box": "请确认是否每双单独装盒。",
    "customization_available": "请问支持定制吗？",
    _TRANSIT_WAREHOUSE_FOLLOWUP_KEY: "请问可以发货到我们指定的转运仓库吗？如果可以，发货到转运仓库的国内运费是多少？",
}

_NATURAL_DRAFT_WORDING_VARIANTS: dict[str, dict[str, str]] = {
    "pieces_per_box": {"natural_1": "请问每箱装多少双？"},
    "freight_calculation": {"natural_1": "请问运费如何计算？"},
    "direct_kazakhstan_shipping": {"natural_1": "请问可以直接发货到哈萨克斯坦吗？"},
    "material": {"natural_1": "请问这款是什么材质？"},
    "available_sizes": {"natural_1": "请问有哪些可选尺寸？"},
    "available_colors": {"natural_1": "请问有哪些可选颜色？"},
    "individual_pair_box": {"natural_1": "请问是否每双单独装盒？"},
    "size_chart": {"natural_1": "请问可以提供尺码表吗？"},
    "protective_packaging": {"natural_1": "请问国际运输可以加固包装吗？"},
    _TRANSIT_WAREHOUSE_FOLLOWUP_KEY: {"natural_1": "请问能发货到我们的转运仓库吗？国内运费到仓库怎么算？"},
}

# The model selects only these IDs. It never supplies Chinese draft text.
_CANONICAL_DRAFT_WORDING_VARIANT_CATALOG: dict[str, dict[str, str]] = {
    semantic_key: {
        f"{semantic_key}:canonical": canonical_question_zh,
        **{
            f"{semantic_key}:{variant_id}": variant_text
            for variant_id, variant_text in _NATURAL_DRAFT_WORDING_VARIANTS.get(
                semantic_key,
                {},
            ).items()
        },
    }
    for semantic_key, canonical_question_zh in _QUESTION_ZH.items()
}


def _normalized_supplier_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", normalized).casefold().strip()


def _question_zh_texts(semantic_key: str) -> tuple[str, ...]:
    texts = [_QUESTION_ZH.get(semantic_key, "")]
    texts.extend(_CANONICAL_DRAFT_WORDING_VARIANT_CATALOG.get(semantic_key, {}).values())
    return tuple(dict.fromkeys(text for text in texts if text))


def _already_sent_question_keys(
    requirements: Sequence[NegotiationRequirement],
    already_sent_texts: Sequence[str],
) -> set[str]:
    """Canonical questions whose known Chinese wording already left the chat.

    A composed outbound message wraps the question inside greeting/thanks
    framing, so membership is a normalized substring test of the question
    inside each sent text, never the reverse.
    """

    sent_keys = [_normalized_supplier_text_key(text) for text in already_sent_texts]
    sent_keys = [key for key in sent_keys if key]
    if not sent_keys:
        return set()
    sent_fields: set[str] = set()
    for requirement in requirements:
        for question_text in _question_zh_texts(requirement.semantic_key):
            question_key = _normalized_supplier_text_key(question_text)
            if question_key and any(question_key in sent_key for sent_key in sent_keys):
                sent_fields.add(requirement.semantic_key)
                break
    return _extend_with_linked_already_asked_fields(sent_fields, sent_keys)


def _extend_with_linked_already_asked_fields(
    sent_fields: set[str],
    sent_keys: Sequence[str],
) -> set[str]:
    """Grow the already-asked set by the deterministic topic-linkage map.

    A sent source topic (for example the transit-warehouse follow-up) may
    implicitly ask a linked topic (the domestic shipping cost to that
    warehouse); the wording guard alone would re-ask the linked topic in
    different words.
    """

    linked: set[str] = set()
    for source_key, targets in _TOPIC_ALREADY_ASKED_LINKS.items():
        markers = _TOPIC_SENT_DETECTORS.get(source_key, ())
        source_sent = source_key in sent_fields or any(
            marker in sent_key for sent_key in sent_keys for marker in markers
        )
        if source_sent:
            linked.update(targets)
    return sent_fields | linked


@dataclass(frozen=True, slots=True)
class CanonicalBrainResult:
    state: NegotiationMemory
    semantic_changed: bool

    @property
    def unresolved_asked_requirements(self) -> tuple[NegotiationRequirement, ...]:
        return tuple(
            requirement
            for requirement in self.state.requirements
            if requirement.relevant
            and requirement.asked_to_supplier
            and requirement.status in {"unresolved", "partially_answered", "contradicted"}
        )

    @property
    def not_asked_requirements(self) -> tuple[NegotiationRequirement, ...]:
        return tuple(
            requirement
            for requirement in self.state.requirements
            if requirement.relevant
            and requirement.origin == _ORIGINAL_REQUIREMENT
            and requirement.status == "not_asked"
        )


@dataclass(frozen=True, slots=True)
class CanonicalDraftGuardPlan:
    """Canonical, draft-only view of which supplier questions remain actionable."""

    actionable_fields: tuple[str, ...]
    deferred_fields: tuple[str, ...]
    actionable_requirement_ids: tuple[str, ...]
    actionable_question_slots: tuple["CanonicalDraftQuestionSlot", ...]
    known_requirement_ids: tuple[str, ...]
    deferred_requirement_ids: tuple[str, ...]
    fallback_draft_zh: str
    sent_question_fields: tuple[str, ...] = ()
    answer_part_ru: str = ""
    answer_part_zh: str = ""


@dataclass(frozen=True, slots=True)
class CanonicalDraftQuestionSlot:
    """One canonical semantic requirement that may receive wording-only variation."""

    requirement_id: str
    semantic_key: str
    canonical_question_zh: str
    variants: tuple["CanonicalDraftWordingVariant", ...]


@dataclass(frozen=True, slots=True)
class CanonicalDraftWordingVariant:
    """Application-owned Chinese wording for exactly one canonical semantic field."""

    variant_id: str
    chinese: str


@dataclass(frozen=True, slots=True)
class CanonicalDraftQuestionSelection:
    """Untrusted model choice of one application-owned wording variant."""

    requirement_id: str
    variant_id: str


@dataclass(frozen=True, slots=True)
class CanonicalDraftWording:
    """Structured variant choices; it cannot carry arbitrary message text."""

    questions: tuple[CanonicalDraftQuestionSelection, ...]


@dataclass(frozen=True, slots=True)
class CanonicalDraftContractValidation:
    """Validation of untrusted IDs against application-owned wording variants."""

    malformed_structure: bool
    selected_fields: tuple[str, ...]
    missing_requirement_ids: tuple[str, ...]
    extra_requirement_ids: tuple[str, ...]
    duplicate_requirement_ids: tuple[str, ...]
    unknown_variant_requirement_ids: tuple[str, ...]
    foreign_variant_requirement_ids: tuple[str, ...]

    @property
    def is_valid(self) -> bool:
        return (
            not self.malformed_structure
            and not self.missing_requirement_ids
            and not self.extra_requirement_ids
            and not self.duplicate_requirement_ids
            and not self.unknown_variant_requirement_ids
            and not self.foreign_variant_requirement_ids
        )


def _transit_warehouse_followup_slot(
    owner_answers: Mapping[str, OwnerTopicAnswer],
) -> CanonicalDraftQuestionSlot:
    """Application-owned conditional slot; wording stays inside the catalog."""

    address = owner_answers.get("transit_warehouse_address")
    suffix = f"仓库地址：{address.value_text}。" if address is not None else ""
    catalog = _CANONICAL_DRAFT_WORDING_VARIANT_CATALOG.get(_TRANSIT_WAREHOUSE_FOLLOWUP_KEY, {})
    return CanonicalDraftQuestionSlot(
        requirement_id=f"requirement:owner_slot:{_TRANSIT_WAREHOUSE_FOLLOWUP_KEY}",
        semantic_key=_TRANSIT_WAREHOUSE_FOLLOWUP_KEY,
        canonical_question_zh=_QUESTION_ZH[_TRANSIT_WAREHOUSE_FOLLOWUP_KEY] + suffix,
        variants=tuple(
            CanonicalDraftWordingVariant(variant_id=variant_id, chinese=variant_text + suffix)
            for variant_id, variant_text in catalog.items()
        ),
    )


def build_canonical_draft_guard_plan(
    state: NegotiationMemory,
    *,
    already_sent_question_texts: Sequence[str] = (),
) -> CanonicalDraftGuardPlan:
    """Project canonical requirement resolution into the draft guard without recomputing truth.

    Question slots whose canonical Chinese wording already appears inside a sent
    outbound text are excluded from the actionable set, so the projected draft
    can only propose the next unsent question.
    """

    remaining = _remaining_requirements(state.requirements)
    deferred_fields = _deferred_fact_keys(state.supplier_facts)
    sent_question_fields = _already_sent_question_keys(remaining, already_sent_question_texts)
    actionable_requirements = tuple(
        requirement
        for requirement in remaining
        if requirement.semantic_key not in deferred_fields
        and requirement.semantic_key not in sent_question_fields
    )
    actionable = tuple(requirement.semantic_key for requirement in actionable_requirements)
    deferred_requirements = tuple(
        requirement
        for requirement in state.requirements
        if requirement.relevant and requirement.semantic_key in deferred_fields
    )
    known_requirements = tuple(
        requirement
        for requirement in state.requirements
        if requirement.relevant
        and requirement.status == "confirmed"
        and requirement.semantic_key not in deferred_fields
    )
    owner_answers_map = owner_topic_answers(state)
    supplier_texts = [
        item.raw_text
        for item in state.observations
        if item.actor == "supplier" and item.validity == "active"
    ]
    answer_ru, answer_zh = _owner_answer_composition(supplier_texts, owner_answers_map)
    followup_already_sent = any(
        _TRANSIT_WAREHOUSE_FOLLOWUP_SENT_CORE in _normalized_supplier_text_key(text)
        for text in already_sent_question_texts
    )
    include_followup = (
        not followup_already_sent
        and _forwarder_route_confirmed(state.supplier_facts)
        and _direct_shipping_closed_negative(state.supplier_facts)
    )
    pending = state.pending_draft
    if (
        sent_question_fields
        or followup_already_sent
        or pending is None
        or pending.based_on_state_revision != state.revision
    ):
        pending_source_requirements = (
            [
                requirement
                for requirement in state.requirements
                if requirement.semantic_key not in sent_question_fields
            ]
            if sent_question_fields
            else state.requirements
        )
        pending = _pending_draft(
            pending_source_requirements,
            state.supplier_facts,
            revision=state.revision,
            supplier_texts=supplier_texts,
            owner_answers=owner_answers_map,
            include_transit_warehouse_question=not followup_already_sent,
        )
    conditional_slots: tuple[CanonicalDraftQuestionSlot, ...] = ()
    if include_followup:
        conditional_slots = (_transit_warehouse_followup_slot(owner_answers_map),)
    return CanonicalDraftGuardPlan(
        actionable_fields=actionable,
        deferred_fields=tuple(sorted(deferred_fields, key=_semantic_sort_key)),
        actionable_requirement_ids=tuple(
            requirement.requirement_id for requirement in actionable_requirements
        ),
        actionable_question_slots=tuple(
            CanonicalDraftQuestionSlot(
                requirement_id=requirement.requirement_id,
                semantic_key=requirement.semantic_key,
                canonical_question_zh=_QUESTION_ZH.get(requirement.semantic_key, ""),
                variants=tuple(
                    CanonicalDraftWordingVariant(
                        variant_id=variant_id,
                        chinese=variant_text,
                    )
                    for variant_id, variant_text in _CANONICAL_DRAFT_WORDING_VARIANT_CATALOG.get(
                        requirement.semantic_key,
                        {},
                    ).items()
                ),
            )
            for requirement in actionable_requirements
        )
        + conditional_slots,
        known_requirement_ids=tuple(
            requirement.requirement_id for requirement in known_requirements
        ),
        deferred_requirement_ids=tuple(
            requirement.requirement_id for requirement in deferred_requirements
        ),
        fallback_draft_zh=pending.chinese,
        sent_question_fields=tuple(sorted(sent_question_fields, key=_semantic_sort_key)),
        answer_part_ru=answer_ru,
        answer_part_zh=answer_zh,
    )


def validate_canonical_draft_contract(
    wording: CanonicalDraftWording | None,
    *,
    plan: CanonicalDraftGuardPlan,
) -> CanonicalDraftContractValidation:
    """Validate model-selected IDs without interpreting model-authored text."""

    well_structured = (
        isinstance(wording, CanonicalDraftWording)
        and isinstance(wording.questions, tuple)
        and all(
            isinstance(question, CanonicalDraftQuestionSelection)
            and isinstance(question.requirement_id, str)
            and isinstance(question.variant_id, str)
            for question in wording.questions
        )
    )
    questions = wording.questions if well_structured else ()
    expected_by_id = {
        slot.requirement_id: slot
        for slot in plan.actionable_question_slots
    }
    expected_ids = tuple(expected_by_id)
    provided_ids = tuple(question.requirement_id for question in questions)
    counts = Counter(provided_ids)
    duplicate_ids = tuple(
        requirement_id
        for requirement_id in provided_ids
        if counts[requirement_id] > 1
    )
    duplicate_ids = tuple(dict.fromkeys(duplicate_ids))
    extra_ids = tuple(
        requirement_id for requirement_id in provided_ids if requirement_id not in expected_by_id
    )
    extra_ids = tuple(dict.fromkeys(extra_ids))
    missing_ids = tuple(
        requirement_id for requirement_id in expected_ids if requirement_id not in counts
    )

    all_variant_ids = {
        variant_id
        for variants in _CANONICAL_DRAFT_WORDING_VARIANT_CATALOG.values()
        for variant_id in variants
    }
    selected_fields: set[str] = set()
    unknown_variant_ids: list[str] = []
    foreign_variant_ids: list[str] = []
    for question in questions:
        slot = expected_by_id.get(question.requirement_id)
        if slot is None:
            continue
        allowed_variant_ids = {variant.variant_id for variant in slot.variants}
        if question.variant_id in allowed_variant_ids:
            selected_fields.add(slot.semantic_key)
        elif question.variant_id in all_variant_ids:
            foreign_variant_ids.append(question.requirement_id)
        else:
            unknown_variant_ids.append(question.requirement_id)

    return CanonicalDraftContractValidation(
        malformed_structure=not well_structured,
        selected_fields=tuple(sorted(selected_fields, key=_semantic_sort_key)),
        missing_requirement_ids=missing_ids,
        extra_requirement_ids=extra_ids,
        duplicate_requirement_ids=duplicate_ids,
        unknown_variant_requirement_ids=tuple(dict.fromkeys(unknown_variant_ids)),
        foreign_variant_requirement_ids=tuple(dict.fromkeys(foreign_variant_ids)),
    )


def assemble_canonical_draft_wording(
    wording: CanonicalDraftWording,
    *,
    plan: CanonicalDraftGuardPlan,
) -> str:
    """Render only validated question slots inside canonical safe message framing."""

    selected_variant_by_requirement_id = {
        question.requirement_id: question.variant_id
        for question in wording.questions
    }
    question_texts = [
        next(
            variant.chinese
            for variant in slot.variants
            if variant.variant_id == selected_variant_by_requirement_id[slot.requirement_id]
        )
        for slot in plan.actionable_question_slots
    ]
    if not question_texts and not plan.deferred_fields:
        return plan.fallback_draft_zh
    return _compose_pending_draft_chinese(
        question_texts=question_texts,
        deferred_fields=plan.deferred_fields,
        answer_part_zh=plan.answer_part_zh,
    )


@dataclass(frozen=True, slots=True)
class _FactProposal:
    semantic_key: str
    normalized_value: Any
    raw_value: str
    status: str
    evidence_id: str


class CanonicalNegotiationBrain:
    """Merge observations and resolve negotiation truth exactly once."""

    def ingest(
        self,
        *,
        task_id: int,
        previous_state: NegotiationMemory | Mapping[str, Any] | str | None,
        observations: Sequence[NegotiationObservation | Mapping[str, Any]],
        processed_at: datetime | None = None,
    ) -> CanonicalBrainResult:
        previous = parse_negotiation_memory(previous_state)
        now = _as_utc(processed_at) or datetime.now(timezone.utc)
        current_observations = _coerce_observations(observations)
        previous_observations = _reconcile_previous_observations(
            previous.observations,
            current_observations,
        )
        all_observations = _refresh_trust_from_current(
            _merge_observations(
                [*previous_observations, *_legacy_supplier_observations(previous), *current_observations]
            ),
            current_observations,
        )
        active_observations = [
            observation
            for observation in all_observations
            if observation.validity == "active"
        ]
        commercial_supplier_observations = [
            observation
            for observation in active_observations
            if not _is_translation_evidence(observation)
        ]
        supplier_questions = _supplier_questions_from_observations(
            commercial_supplier_observations
        )
        buyer_response_required = bool(supplier_questions)

        requirements = _requirements_from_observations(active_observations, previous.requirements)
        relevant_keys = {requirement.semantic_key for requirement in requirements if requirement.relevant}
        supplier_facts, state_conflicts = _supplier_facts_from_observations(
            commercial_supplier_observations,
            relevant_keys=relevant_keys,
        )
        requirements = _resolve_requirements(requirements, supplier_facts)
        _assert_requirement_invariant(requirements)

        risks = _risk_notes(state_conflicts)
        negotiation_status = _negotiation_status(requirements)
        recommendation, recommendation_reason = _recommendation(
            requirements,
            supplier_facts,
            supplier_questions=supplier_questions,
        )
        owner_answers_map = owner_topic_answers_from_observations(active_observations)
        supplier_texts = [
            item.raw_text
            for item in commercial_supplier_observations
            if item.actor == "supplier"
        ]
        draft_template = _pending_draft(
            requirements,
            supplier_facts,
            revision=0,
            supplier_texts=supplier_texts,
            owner_answers=owner_answers_map,
        )

        semantic_payload = _semantic_payload(
            requirements=requirements,
            supplier_facts=supplier_facts,
            state_conflicts=state_conflicts,
            risks=risks,
            negotiation_status=negotiation_status,
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
            pending_draft=draft_template,
            supplier_questions=supplier_questions,
            buyer_response_required=buyer_response_required,
            owner_answers=_owner_answer_payload(active_observations),
        )
        previous_semantic_payload = _semantic_payload(
            requirements=previous.requirements,
            supplier_facts=previous.supplier_facts,
            state_conflicts=previous.state_conflicts,
            risks=previous.risks,
            negotiation_status=previous.negotiation_status,
            recommendation=previous.recommendation,
            recommendation_reason=previous.recommendation_reason,
            pending_draft=previous.pending_draft,
            supplier_questions=previous.supplier_questions,
            buyer_response_required=previous.buyer_response_required,
            owner_answers=_owner_answer_payload(
                [item for item in previous.observations if item.validity == "active"]
            ),
        )
        semantic_changed = (
            previous.schema_version < CANONICAL_NEGOTIATION_SCHEMA_VERSION
            or semantic_payload != previous_semantic_payload
        )
        revision = max(1, previous.revision + (1 if semantic_changed else 0))
        pending_draft = _pending_draft(
            requirements,
            supplier_facts,
            revision=revision,
            supplier_texts=supplier_texts,
            owner_answers=owner_answers_map,
        )

        legacy_values, legacy_evidence, legacy_confidence, legacy_conflicts = _legacy_fact_projection(
            supplier_facts,
            state_conflicts,
            all_observations,
        )
        deferred_keys = _deferred_fact_keys(supplier_facts)
        unanswered_fields = [
            requirement.semantic_key
            for requirement in _remaining_requirements(requirements)
            if requirement.semantic_key not in deferred_keys
        ]
        known_ids = {observation.observation_id for observation in previous.observations}
        has_new_observation = any(
            observation.observation_id not in known_ids for observation in current_observations
        )
        state = NegotiationMemory(
            schema_version=CANONICAL_NEGOTIATION_SCHEMA_VERSION,
            task_id=task_id,
            revision=revision,
            observations=all_observations,
            supplier_questions=supplier_questions,
            buyer_response_required=buyer_response_required,
            requirements=requirements,
            supplier_facts=supplier_facts,
            state_conflicts=state_conflicts,
            risks=risks,
            negotiation_status=negotiation_status,
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
            pending_draft=pending_draft,
            unanswered_fields=_dedupe(unanswered_fields),
            evidence=legacy_evidence,
            confidence=legacy_confidence,
            updated_at=now if semantic_changed or has_new_observation else previous.updated_at,
            conflicts=legacy_conflicts,
            **legacy_values,
        )
        return CanonicalBrainResult(state=state, semantic_changed=semantic_changed)


def build_negotiation_observation(
    *,
    actor: str,
    origin: str,
    raw_text: object,
    translation_ru: object = None,
    translation_source: str | None = None,
    translation_status: str | None = None,
    observed_at: datetime | str | None = None,
    order: int | None = None,
    source_hash: str | None = None,
    source_kind: str | None = None,
    source_scope: str | None = None,
    source_trust: str = "legacy_unverified",
    source_snapshot_id: str | None = None,
    translation_for_observation_id: str | None = None,
    logical_message_key: str | None = None,
) -> NegotiationObservation | None:
    raw = _clean_text(raw_text)
    if not raw:
        return None
    normalized = _normalize_text(raw)
    parsed_time = _as_utc(observed_at)
    logical_key = _clean_text(logical_message_key)
    if logical_key:
        identity = "|".join(
            (
                "logical_message_v1",
                actor,
                origin,
                str(source_kind or ""),
                str(source_scope or ""),
                logical_key,
            )
        )
    else:
        identity = "|".join(
            (
                actor,
                origin,
                str(source_hash or ""),
                normalized,
                parsed_time.isoformat() if parsed_time is not None else "",
                str(order if order is not None else ""),
            )
        )
    observation_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    translated = _clean_text(translation_ru)
    return NegotiationObservation(
        observation_id=observation_id,
        actor=actor if actor in {"buyer", "supplier", "system"} else "system",
        origin=origin,
        raw_text=raw,
        normalized_text=normalized,
        translation_ru=translated or None,
        translation_source=translation_source if translated else None,
        translation_status=translation_status if translated else (translation_status or "unavailable"),
        observed_at=parsed_time,
        order=order,
        source_kind=source_kind,
        source_scope=source_scope,
        source_trust=source_trust,
        source_message_hash=source_hash,
        source_snapshot_id=source_snapshot_id,
        translation_for_observation_id=translation_for_observation_id,
    )


def canonical_supplier_fact_mapping(state: NegotiationMemory) -> dict[str, Any]:
    return {
        fact.semantic_key: fact.normalized_value
        for fact in state.supplier_facts
        if fact.status == "confirmed"
    }


def canonical_translation_ru(state: NegotiationMemory) -> str | None:
    return "\n".join(canonical_translation_values(state)) or None


def canonical_translation_values(state: NegotiationMemory) -> list[str]:
    """Project exactly one display translation for each supplier original.

    Browser translation fallbacks are evidence, not separate supplier speech.
    A deterministic translation stored on the original keeps the established
    preference; trusted browser evidence is used only when that translation is
    unavailable.
    """

    originals = [
        item
        for item in _ordered_observations(state.observations)
        if item.actor == "supplier"
        and item.validity == "active"
        and not _is_translation_evidence(item)
    ]
    fallback_by_original: dict[str, list[NegotiationObservation]] = {}
    for item in _ordered_observations(state.observations):
        if (
            item.actor != "supplier"
            or item.validity != "active"
            or not _is_translation_evidence(item)
            or not item.translation_for_observation_id
        ):
            continue
        fallback_by_original.setdefault(item.translation_for_observation_id, []).append(item)

    translations: list[str] = []
    for original in originals:
        translated = _accepted_translation(original)
        if not translated:
            for fallback in fallback_by_original.get(original.observation_id, []):
                translated = fallback.raw_text
                if translated:
                    break
        if translated and translated not in translations:
            translations.append(translated)
    return translations


def canonical_untranslated_supplier_texts(state: NegotiationMemory) -> tuple[str, ...]:
    """Deduped supplier originals with no accepted translation and no trusted fallback.

    Mirror of :func:`canonical_translation_values`: a text counts as translated
    when any active observation of the same content carries an accepted RU
    translation, or trusted browser fallback evidence exists for it.  Anything
    left here must stay visible in the brief, never silently dropped.
    """

    originals = [
        item
        for item in _ordered_observations(state.observations)
        if item.actor == "supplier"
        and item.validity == "active"
        and not _is_translation_evidence(item)
    ]
    fallback_by_original: dict[str, list[NegotiationObservation]] = {}
    for item in state.observations:
        if (
            item.actor != "supplier"
            or item.validity != "active"
            or not _is_translation_evidence(item)
            or not item.translation_for_observation_id
        ):
            continue
        fallback_by_original.setdefault(item.translation_for_observation_id, []).append(item)

    # A re-scanned duplicate of one bubble may sort before its translated row,
    # so translation coverage is decided per content key across ALL rows first.
    translated_keys: set[str] = set()
    for original in originals:
        text_key = _normalized_supplier_text_key(original.raw_text)
        if not text_key or text_key in translated_keys:
            continue
        if _accepted_translation(original):
            translated_keys.add(text_key)
            continue
        if any(
            _clean_text(fallback.raw_text)
            for fallback in fallback_by_original.get(original.observation_id, ())
        ):
            translated_keys.add(text_key)

    texts: list[str] = []
    seen_keys: set[str] = set()
    for original in originals:
        text_key = _normalized_supplier_text_key(original.raw_text)
        if not text_key or text_key in seen_keys or text_key in translated_keys:
            continue
        seen_keys.add(text_key)
        texts.append(original.raw_text)
    return tuple(texts)


def canonical_supplier_summary_ru(state: NegotiationMemory) -> str | None:
    lines = [canonical_supplier_fact_ru(fact) for fact in state.supplier_facts if fact.status == "confirmed"]
    lines = [line for line in lines if line]
    return " ".join(lines) or None


def canonical_supplier_fact_ru(fact: SupplierFact) -> str:
    value = fact.normalized_value
    if fact.semantic_key == _CONSOLIDATION_WAREHOUSE_ROUTE and fact.status == "confirmed":
        return "Поставщик доставляет товар до консолидационного склада."
    if fact.semantic_key == "lead_time" and isinstance(value, Mapping):
        details: list[str] = []
        if value.get("usual_dispatch") == "same_day":
            details.append("обычно в день заказа")
        if value.get("maximum_hours") is not None:
            hours = int(value["maximum_hours"])
            details.append(f"заявленный предел — до {hours} {_ru_hour_word(hours)}")
        if value.get("maximum_days") is not None:
            days = int(value["maximum_days"])
            details.append(f"заявленный предел — до {days} {_ru_day_word(days)}")
        return "Срок отправки: " + ", ".join(details) + "." if details else ""
    if fact.semantic_key == "unit_price" and isinstance(value, Mapping):
        amount = value.get("amount")
        currency = value.get("currency")
        unit = "за пару" if value.get("unit") == "pair" else "за единицу"
        quantity = value.get("quantity_context")
        quantity_note = ""
        if isinstance(quantity, Mapping) and quantity.get("amount") is not None:
            quantity_note = f" при объёме {quantity['amount']} пар"
        return f"Цена: {amount} {currency} {unit}{quantity_note}."
    if fact.semantic_key == "domestic_shipping_cost" and isinstance(value, Mapping):
        if value.get("cost") == "free" and value.get("scope") == "china_domestic":
            destinations = ", ".join(str(item) for item in value.get("destinations", ()))
            return f"Доставка по Китаю: бесплатно в {destinations}."
    if fact.semantic_key == "stock_status" and value == "in_stock":
        return "Наличие товара: товар в наличии."
    if (
        fact.status == "partially_answered"
        and isinstance(value, Mapping)
        and value.get("state") == "deferred"
    ):
        label = _REQUIREMENT_LABELS_RU.get(fact.semantic_key, fact.semantic_key)
        return f"{label}: поставщик обещал предоставить данные после упаковки."
    label = _REQUIREMENT_LABELS_RU.get(fact.semantic_key, fact.semantic_key)
    return f"{label}: {_display_value(value)}."


def requirement_label_ru(semantic_key: str) -> str:
    return _REQUIREMENT_LABELS_RU.get(semantic_key, semantic_key)


def _coerce_observations(
    values: Sequence[NegotiationObservation | Mapping[str, Any]],
) -> list[NegotiationObservation]:
    observations: list[NegotiationObservation] = []
    for value in values:
        observation = NegotiationObservation.from_value(value)
        if observation is not None:
            observations.append(observation)
    return observations


def _merge_observations(values: Sequence[NegotiationObservation]) -> list[NegotiationObservation]:
    merged: dict[str, NegotiationObservation] = {}
    for value in values:
        existing = merged.get(value.observation_id)
        if existing is None or _observation_preference(value) > _observation_preference(existing):
            merged[value.observation_id] = value
    return _ordered_observations(list(merged.values()))


def _observation_identity_compatibility_signature(
    observation: NegotiationObservation,
) -> tuple[str, str, str, str, str, datetime] | None:
    observed_at = _as_utc(observation.observed_at)
    required_strings = (
        observation.origin,
        observation.source_scope,
        observation.source_message_hash,
        observation.normalized_text,
    )
    if (
        observation.actor != "supplier"
        or observation.validity != "active"
        or observation.source_kind != "browser_chat_reader"
        or observation.source_trust != "owner_validated_conversation_snapshot"
        or any(not isinstance(value, str) or not value.strip() for value in required_strings)
        or observed_at is None
    ):
        return None
    return (
        observation.actor,
        observation.origin,
        observation.source_scope,
        observation.source_message_hash,
        observation.normalized_text,
        observed_at,
    )


def _compatible_observation_identity_aliases(
    previous: Sequence[NegotiationObservation],
    current: Sequence[NegotiationObservation],
) -> dict[str, NegotiationObservation]:
    previous_by_signature: dict[tuple[Any, ...], dict[str, NegotiationObservation]] = {}
    current_by_signature: dict[tuple[Any, ...], dict[str, NegotiationObservation]] = {}
    for values, grouped in (
        (previous, previous_by_signature),
        (current, current_by_signature),
    ):
        for observation in values:
            signature = _observation_identity_compatibility_signature(observation)
            if signature is not None:
                grouped.setdefault(signature, {})[observation.observation_id] = observation

    aliases: dict[str, NegotiationObservation] = {}
    for signature, current_by_id in current_by_signature.items():
        previous_by_id = previous_by_signature.get(signature, {})
        if len(previous_by_id) == 1 and len(current_by_id) == 1:
            prior = next(iter(previous_by_id.values()))
            current_observation = next(iter(current_by_id.values()))
            if prior.observation_id != current_observation.observation_id:
                aliases[prior.observation_id] = current_observation
            continue

        if len(current_by_id) != 1:
            continue
        current_observation = next(iter(current_by_id.values()))
        persisted_current = previous_by_id.get(current_observation.observation_id)
        if persisted_current is None:
            continue
        prior_alternates = [
            observation
            for observation_id, observation in previous_by_id.items()
            if observation_id != current_observation.observation_id
        ]
        if len(prior_alternates) != 1:
            continue
        prior = prior_alternates[0]
        # The exact current ID proves which generation survived the latest
        # structural read.  The two persisted generations must additionally
        # share both concrete snapshot identity and concrete order; either one
        # alone can collide across distinct equal-text bubbles.  The next
        # read's snapshot/order may drift and is deliberately not used.
        if (
            not isinstance(persisted_current.source_snapshot_id, str)
            or not persisted_current.source_snapshot_id.strip()
            or not isinstance(prior.source_snapshot_id, str)
            or not prior.source_snapshot_id.strip()
            or prior.source_snapshot_id != persisted_current.source_snapshot_id
            or persisted_current.order is None
            or prior.order is None
            or prior.order != persisted_current.order
        ):
            continue
        aliases[prior.observation_id] = current_observation
    return aliases


def _refresh_trust_from_current(
    merged: list[NegotiationObservation],
    current: Sequence[NegotiationObservation],
) -> list[NegotiationObservation]:
    """2D trust refresh: an authoritative re-read of a known message lifts the
    saved generation to the fresh trust fields instead of leaving the pre-2D
    untrusted row (snapshot_id=None) in place forever.

    Matching key: (actor, origin, source_scope, normalized_text) — the same
    tuple the reader dedup treats as one message; the fresh owner-validated
    copy (with the current source_snapshot_id) wins.  Genuine duplicates with
    identical text stay collapsed, which is the documented content+direction
    identity collision behavior."""
    fresh_by_key: dict[tuple[str, str, str, str], NegotiationObservation] = {}
    for observation in current:
        if (
            observation.validity == "active"
            and observation.source_kind == "browser_chat_reader"
            and observation.source_trust == "owner_validated_conversation_snapshot"
            and observation.source_snapshot_id
        ):
            fresh_by_key.setdefault(
                (
                    observation.actor,
                    observation.origin,
                    observation.source_scope or "",
                    observation.normalized_text,
                ),
                observation,
            )
    if not fresh_by_key:
        return merged
    refreshed: list[NegotiationObservation] = []
    for observation in merged:
        fresh = fresh_by_key.get(
            (
                observation.actor,
                observation.origin,
                observation.source_scope or "",
                observation.normalized_text,
            )
        )
        refreshed.append(fresh if fresh is not None else observation)
    return _ordered_observations(refreshed)


def _reconcile_previous_observations(
    previous: Sequence[NegotiationObservation],
    current: Sequence[NegotiationObservation],
) -> list[NegotiationObservation]:
    trusted_snapshots = {
        (item.source_scope, item.source_snapshot_id)
        for item in current
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_trust == "owner_validated_conversation_snapshot"
        and item.source_scope
        and item.source_snapshot_id
    }
    if len(trusted_snapshots) != 1:
        return list(previous)
    source_scope, snapshot_id = next(iter(trusted_snapshots))
    identity_aliases = _compatible_observation_identity_aliases(previous, current)
    trusted_fallback_values = [
        item
        for item in current
        if _is_trusted_translation_evidence(item, source_scope=source_scope, snapshot_id=snapshot_id)
    ]
    trusted_fallbacks: dict[tuple[str, int | None] | None, NegotiationObservation] = {}
    ambiguous_fallback_identities: set[tuple[str, int | None] | None] = set()
    for fallback in trusted_fallback_values:
        identity = _translation_evidence_identity(fallback)
        if identity in trusted_fallbacks:
            ambiguous_fallback_identities.add(identity)
            continue
        trusted_fallbacks[identity] = fallback
    orderless_fallbacks_by_hash: dict[str, list[NegotiationObservation]] = {}
    for fallback in trusted_fallback_values:
        if fallback.order is None and fallback.source_message_hash:
            orderless_fallbacks_by_hash.setdefault(fallback.source_message_hash, []).append(fallback)
    historical_anchor_ids_by_translation = _validated_historical_translation_anchor_ids(
        previous=previous,
        current=current,
        source_scope=source_scope,
        snapshot_id=snapshot_id,
    )
    reconciled: list[NegotiationObservation] = []
    for item in previous:
        current_identity = identity_aliases.get(item.observation_id)
        if current_identity is not None:
            reconciled.append(
                replace(
                    item,
                    validity="invalidated",
                    invalidated_reason="superseded_by_compatible_current_observation_identity",
                    invalidated_by_snapshot_id=current_identity.source_snapshot_id,
                )
            )
            continue
        current_parent = identity_aliases.get(item.translation_for_observation_id or "")
        if (
            current_parent is not None
            and item.actor == "supplier"
            and item.origin == current_parent.origin
            and item.validity == "active"
            and item.source_kind == "browser_translation_fallback"
            and item.source_trust == "owner_validated_conversation_snapshot"
            and item.source_scope == current_parent.source_scope
            and item.source_message_hash
        ):
            item = replace(
                item,
                translation_for_observation_id=current_parent.observation_id,
            )
        fallback_identity = _translation_evidence_identity(item)
        fallback = (
            None
            if fallback_identity in ambiguous_fallback_identities
            else trusted_fallbacks.get(fallback_identity)
        )
        if fallback is None and item.source_message_hash:
            candidates = orderless_fallbacks_by_hash.get(item.source_message_hash, [])
            if len(candidates) == 1:
                fallback = candidates[0]
        if fallback is not None and _legacy_translation_matches_current_fallback(item, fallback):
            item = replace(
                item,
                source_kind="browser_translation_fallback",
                source_scope=source_scope,
                source_trust="owner_validated_conversation_snapshot",
                source_snapshot_id=snapshot_id,
                translation_for_observation_id=fallback.translation_for_observation_id,
                validity=(
                    "active"
                    if item.observation_id == fallback.observation_id
                    else "invalidated"
                ),
                invalidated_reason=(
                    None
                    if item.observation_id == fallback.observation_id
                    else "superseded_by_trusted_browser_translation_evidence"
                ),
                invalidated_by_snapshot_id=(
                    None if item.observation_id == fallback.observation_id else snapshot_id
                ),
            )
            reconciled.append(item)
            continue
        historical_anchor_ids = historical_anchor_ids_by_translation.get(
            _translation_anchor_identity(item),
            set(),
        )
        if historical_anchor_ids and _is_historical_translation_cleanup_target(
            item,
            source_scope=source_scope,
            anchor_ids=historical_anchor_ids,
        ):
            reconciled.append(
                replace(
                    item,
                    validity="invalidated",
                    invalidated_reason="superseded_by_trusted_browser_translation_evidence",
                    invalidated_by_snapshot_id=snapshot_id,
                )
            )
            continue
        is_legacy_supplier_evidence = (
            item.actor == "supplier"
            and item.validity == "active"
            and item.source_trust == "legacy_unverified"
            and (item.source_scope is None or item.source_scope == source_scope)
        )
        if is_legacy_supplier_evidence:
            item = replace(
                item,
                validity="invalidated",
                invalidated_reason="superseded_by_owner_validated_conversation_snapshot",
                invalidated_by_snapshot_id=snapshot_id,
            )
        reconciled.append(item)
    return reconciled


def _is_translation_evidence(observation: NegotiationObservation) -> bool:
    return observation.source_kind == "browser_translation_fallback"


def _accepted_translation(observation: NegotiationObservation) -> str | None:
    if observation.translation_status in {"unavailable", "failed"}:
        return None
    return observation.translation_ru


def _translation_evidence_identity(observation: NegotiationObservation) -> tuple[str, int | None] | None:
    source_hash = observation.source_message_hash
    if not source_hash:
        return None
    return (source_hash, observation.order)


def _is_trusted_translation_evidence(
    observation: NegotiationObservation,
    *,
    source_scope: str,
    snapshot_id: str,
) -> bool:
    return (
        observation.actor == "supplier"
        and observation.validity == "active"
        and _is_translation_evidence(observation)
        and bool(observation.translation_for_observation_id)
        and observation.source_trust == "owner_validated_conversation_snapshot"
        and observation.source_scope == source_scope
        and observation.source_snapshot_id == snapshot_id
        and _translation_evidence_identity(observation) is not None
    )


def _validated_historical_translation_anchor_ids(
    *,
    previous: Sequence[NegotiationObservation],
    current: Sequence[NegotiationObservation],
    source_scope: str,
    snapshot_id: str,
) -> dict[tuple[str, str], set[str]]:
    """Reuse trusted diagnostic evidence only after its supplier parent is re-confirmed.

    The reader may legitimately omit a browser translation on later checks.  Its
    old orderless diagnostic remains a cleanup anchor only when an authoritative
    current snapshot independently confirms the same supplier original.
    """

    current_parent_identities = {
        identity
        for item in current
        if (identity := _current_trusted_supplier_original_identity(
            item,
            source_scope=source_scope,
            snapshot_id=snapshot_id,
        ))
        is not None
    }
    current_genuine_originals = set(current_parent_identities)
    previous_by_id = {item.observation_id: item for item in previous}
    anchors_by_translation: dict[tuple[str, str], dict[tuple[str, str], set[str]]] = {}
    for anchor in previous:
        if not _is_historical_translation_anchor(anchor, source_scope=source_scope):
            continue
        parent = previous_by_id.get(anchor.translation_for_observation_id or "")
        parent_identity = (
            _historical_anchor_parent_identity(parent, source_scope=source_scope)
            if parent is not None
            else None
        )
        if parent_identity is None or parent_identity not in current_parent_identities:
            continue
        translation_identity = _translation_anchor_identity(anchor)
        if translation_identity is None:
            continue
        anchors_by_translation.setdefault(translation_identity, {}).setdefault(
            parent_identity,
            set(),
        ).add(anchor.observation_id)

    validated: dict[tuple[str, str], set[str]] = {}
    for translation_identity, anchors_by_parent in anchors_by_translation.items():
        # Multiple current DOM copies of one parent collapse to the stable
        # (hash, normalized-text) identity.  Different validating parents are
        # ambiguous and therefore cannot authorize cleanup.
        if len(anchors_by_parent) != 1 or translation_identity in current_genuine_originals:
            continue
        validated[translation_identity] = next(iter(anchors_by_parent.values()))
    return validated


def _translation_anchor_identity(observation: NegotiationObservation) -> tuple[str, str] | None:
    if not observation.source_message_hash or not observation.normalized_text:
        return None
    return (observation.source_message_hash, observation.normalized_text)


def _current_trusted_supplier_original_identity(
    observation: NegotiationObservation,
    *,
    source_scope: str,
    snapshot_id: str,
) -> tuple[str, str] | None:
    if (
        observation.actor != "supplier"
        or observation.validity != "active"
        or observation.source_kind != "browser_chat_reader"
        or observation.source_trust != "owner_validated_conversation_snapshot"
        or observation.source_scope != source_scope
        or observation.source_snapshot_id != snapshot_id
    ):
        return None
    return _translation_anchor_identity(observation)


def _is_historical_translation_anchor(
    observation: NegotiationObservation,
    *,
    source_scope: str,
) -> bool:
    return (
        observation.actor == "supplier"
        and observation.validity == "active"
        and observation.source_kind == "browser_translation_fallback"
        and observation.source_trust == "owner_validated_conversation_snapshot"
        and observation.order is None
        and observation.source_scope == source_scope
        and bool(observation.source_message_hash)
        and bool(observation.translation_for_observation_id)
    )


def _historical_anchor_parent_identity(
    observation: NegotiationObservation,
    *,
    source_scope: str,
) -> tuple[str, str] | None:
    if (
        observation.actor != "supplier"
        or observation.validity != "active"
        or observation.source_kind != "browser_chat_reader"
        or observation.source_trust != "owner_validated_conversation_snapshot"
        or observation.source_scope != source_scope
    ):
        return None
    return _translation_anchor_identity(observation)


def _is_historical_translation_cleanup_target(
    observation: NegotiationObservation,
    *,
    source_scope: str,
    anchor_ids: set[str],
) -> bool:
    if (
        observation.actor != "supplier"
        or observation.validity != "active"
        or observation.source_scope != source_scope
        or observation.observation_id in anchor_ids
    ):
        return False
    if observation.source_kind == "browser_chat_reader":
        return True
    return (
        observation.source_kind == "browser_translation_fallback"
        and (
            not observation.translation_for_observation_id
            or observation.order is not None
        )
    )


def _legacy_translation_matches_current_fallback(
    previous: NegotiationObservation,
    current: NegotiationObservation,
) -> bool:
    is_legacy_or_malformed_translation = (
        previous.source_kind in {None, "browser_chat_reader"}
        or (
            previous.source_kind == "browser_translation_fallback"
            and not previous.translation_for_observation_id
        )
    )
    is_stale_linked_dom_fallback = (
        previous.source_kind == "browser_translation_fallback"
        and previous.order is not None
        and bool(previous.translation_for_observation_id)
        and current.order is None
        and previous.translation_for_observation_id == current.translation_for_observation_id
        and previous.observation_id != current.observation_id
    )
    return (
        previous.actor == "supplier"
        and previous.validity == "active"
        # A fallback with no parent link is malformed legacy provenance.  A
        # linked fallback is eligible only when a unique orderless trusted
        # diagnostic has the same parent, so unrelated translation evidence
        # remains protected.
        and (is_legacy_or_malformed_translation or is_stale_linked_dom_fallback)
        and (previous.source_scope is None or previous.source_scope == current.source_scope)
        and previous.source_message_hash == current.source_message_hash
        # The existing saved reader diagnostic retains the rejected-line
        # provenance but not DOM order.  In that narrow, unique-match case,
        # the explicit browser rejection is stronger than a legacy order.
        and (current.order is None or previous.order == current.order)
        and previous.normalized_text == current.normalized_text
    )


def _observation_preference(value: NegotiationObservation) -> tuple[int, int, int, int]:
    trust_rank = {
        "legacy_unverified": 0,
        "task_metadata": 1,
        "reader_candidate": 2,
        "owner_validated_conversation_snapshot": 3,
    }
    return (
        trust_rank.get(value.source_trust, 0),
        1 if value.validity == "active" else 0,
        1 if value.source_kind == "browser_translation_fallback" else 0,
        1 if value.translation_ru else 0,
    )


def _ordered_observations(values: Sequence[NegotiationObservation]) -> list[NegotiationObservation]:
    return sorted(
        values,
        key=lambda value: (
            value.observed_at or datetime.min.replace(tzinfo=timezone.utc),
            value.order if value.order is not None else 2**31,
            value.observation_id,
        ),
    )


def _legacy_supplier_observations(memory: NegotiationMemory) -> list[NegotiationObservation]:
    if memory.observations:
        return []
    observations: list[NegotiationObservation] = []
    for entries in memory.evidence.values():
        for evidence in entries:
            source = str(evidence.source or "").casefold()
            if "supplier" not in source or "translation" in source or not evidence.text:
                continue
            observation = build_negotiation_observation(
                actor="supplier",
                origin="legacy_supplier_evidence",
                raw_text=evidence.text,
                observed_at=evidence.observed_at,
            )
            if observation is not None:
                observations.append(observation)
    return observations


def _requirements_from_observations(
    observations: Sequence[NegotiationObservation],
    previous: Sequence[NegotiationRequirement],
) -> list[NegotiationRequirement]:
    buckets: dict[tuple[str, str], tuple[bool, set[str]]] = {}
    active_observation_ids = {observation.observation_id for observation in observations}
    for observation in observations:
        if observation.origin not in {
            _ORIGINAL_REQUIREMENT,
            _SENT_QUESTION,
            _PRODUCT_METADATA,
            _INTERNAL_DEFAULT,
        }:
            continue
        for semantic_key in _semantic_keys(observation.normalized_text):
            relevant = observation.origin in {_ORIGINAL_REQUIREMENT, _SENT_QUESTION}
            key = (observation.origin, semantic_key)
            current_relevant, evidence_ids = buckets.get(key, (relevant, set()))
            evidence_ids.add(observation.observation_id)
            buckets[key] = (current_relevant or relevant, evidence_ids)

    for requirement in previous:
        key = (requirement.origin, requirement.semantic_key)
        relevant, evidence_ids = buckets.get(key, (requirement.relevant, set()))
        evidence_ids.update(
            evidence_id
            for evidence_id in requirement.evidence_ids
            if evidence_id in active_observation_ids
        )
        buckets[key] = (relevant or requirement.relevant, evidence_ids)

    sent_keys = {semantic_key for origin, semantic_key in buckets if origin == _SENT_QUESTION}
    requirements: list[NegotiationRequirement] = []
    for (origin, semantic_key), (relevant, evidence_ids) in buckets.items():
        asked = origin == _SENT_QUESTION or (
            origin == _ORIGINAL_REQUIREMENT and semantic_key in sent_keys
        )
        status = "not_applicable" if origin in {_PRODUCT_METADATA, _INTERNAL_DEFAULT} else "unresolved"
        if semantic_key in _SELF_PROVIDED_KEYS:
            status = "not_applicable"
        requirements.append(
            NegotiationRequirement(
                requirement_id=f"requirement:{origin}:{semantic_key}",
                semantic_key=semantic_key,
                origin=origin,
                relevant=relevant,
                asked_to_supplier=asked,
                status=status,
                evidence_ids=_canonical_ids(evidence_ids),
            )
        )
    return sorted(requirements, key=_requirement_sort_key)


def _semantic_keys(text: str) -> tuple[str, ...]:
    normalized = text.casefold()
    compact = re.sub(r"\s+", "", normalized)
    keys: list[str] = []
    for semantic_key, markers in _REQUIREMENT_MARKERS.items():
        if any(marker.casefold() in normalized or marker.casefold() in compact for marker in markers):
            keys.append(semantic_key)
    if "domestic_shipping_cost" in keys:
        keys = [key for key in keys if key != "freight_calculation"]

    has_protective_delivery_requirement = any(
        marker in normalized
        for marker in (
            "как упаковывают",
            "как упакован товар",
            "способ упаковки",
            "безопасная ли доставка",
            "безопасна ли доставка",
            "сохранность при доставке",
        )
    )
    if has_protective_delivery_requirement:
        keys.append("protective_packaging")

    if (
        "packaging_details" in keys
        and "protective_packaging" in keys
        and not _has_independent_packaging_requirement(normalized)
    ):
        keys = [key for key in keys if key != "packaging_details"]

    has_kazakhstan = any(marker in normalized for marker in ("哈萨克斯坦", "казахстан", "kazakhstan"))
    has_shipping = any(
        marker in normalized
        for marker in ("发货", "运输", "物流", "достав", "отправ", "shipping", "delivery")
    )
    if has_shipping and any(
        marker in normalized
        for marker in (
            "сколько она стоит",
            "сколько стоит доставка",
            "сколько доставка стоит",
            "how much does delivery cost",
        )
    ):
        keys.append("freight_calculation")
    if has_kazakhstan and has_shipping:
        keys.append("direct_kazakhstan_shipping")

    if re.search(r"\b\d+\s*(?:pcs?|pieces?|шт\.?|штук)\b", normalized) or re.search(
        r"\d+\s*件", compact
    ):
        keys.append("quantity_context")
    return tuple(_dedupe(keys))


def _has_independent_packaging_requirement(text: str) -> bool:
    without_protection = re.sub(
        r"(?:protective|reinforced)\s+packaging|"
        r"(?:защитн\w*|усиленн\w*)\s+упаков\w*|"
        r"加固包装|包装加固",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s+", "", without_protection)
    return bool(
        "包装方式" in compact
        or "包装情况" in compact
        or "使用什么包装" in compact
        or "用什么包装" in compact
        or re.search(r"\bpackaging\b|\bpacking\s+method\b", without_protection, re.IGNORECASE)
        or re.search(
            r"\b(?:упаковка|упаковку|упаковки|упаковке|упаковкой)\b",
            without_protection,
            re.IGNORECASE,
        )
    )


def _is_supplier_question(text: str) -> bool:
    """Classify explicit supplier questions without inferring an answer."""

    normalized = _normalize_text(text).strip()
    if not normalized:
        return False
    if re.search(r"[?？](?:[。.!！\s]*)$", normalized):
        return True
    compact = re.sub(r"[\s。.!！]+$", "", normalized)
    return bool(re.search(r"(?:吗|么|嘛|呢)$", compact))


def _supplier_questions_from_observations(
    observations: Sequence[NegotiationObservation],
) -> list[SupplierQuestion]:
    questions: list[SupplierQuestion] = []
    seen_ids: set[str] = set()
    for observation in observations:
        if (
            observation.actor != "supplier"
            or observation.validity != "active"
            or observation.observation_id in seen_ids
            or not _is_supplier_question(observation.normalized_text)
        ):
            continue
        questions.append(
            SupplierQuestion(
                observation_id=observation.observation_id,
                raw_text=observation.raw_text,
                translation_ru=observation.translation_ru,
            )
        )
        seen_ids.add(observation.observation_id)
    return questions


# --- Owner-provided data (Phase 2B) ---------------------------------------
#
# Numbers, prices and timing belong to the task owner, never to the bot.
# The owner enters them with the Telegram /data command; the payload is stored
# verbatim as a canonical buyer observation (actor=buyer, origin=owner_provided)
# and parsed deterministically here.  No LLM and no DB schema change: the only
# storage is the existing negotiation_memory_json observation list.

OWNER_DATA_ACTOR = "buyer"
OWNER_DATA_ORIGIN = "owner_provided"
OWNER_DATA_SOURCE_KIND = "telegram_owner_input"
OWNER_DATA_SOURCE_TRUST = "owner_direct_input"

# Fixed evasive default: with no owner data the draft promises to come back
# with figures instead of inventing them.
EVASIVE_ANSWER_RU = "Сейчас уточню и вернусь с цифрами."
EVASIVE_ANSWER_ZH = "这个问题我需要确认一下，稍后回复您具体数字。"

# Owner key dictionary: priority order matters (most specific keys first).
# Keys are matched case-folded with ё folded to е.
_OWNER_TOPIC_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "transit_warehouse_address",
        ("адрес склада", "адрес карго", "адрес консолидации", "транзитный склад", "адрес", "склад", "карго"),
    ),
    ("quantity_context", ("количество", "кол-во", "объем")),
    ("lead_time", ("срок отправки", "срок производства", "срок", "сроки", "дедлайн")),
    ("unit_price", ("цена за единицу", "цена за штуку", "стоимость за штуку", "цена")),
    ("total_price", ("общая стоимость", "общая цена", "сумма", "итого")),
    ("payment_terms", ("оплата", "предоплата")),
    ("shipping_method", ("способ доставки", "доставка")),
)

_OWNER_TOPIC_LABELS_RU = {
    "quantity_context": "Количество",
    "lead_time": "Срок отправки",
    "unit_price": "Цена за единицу",
    "total_price": "Общая стоимость заказа",
    "payment_terms": "Оплата",
    "shipping_method": "Способ доставки",
    "transit_warehouse_address": "Адрес склада/карго в Китае",
}

_OWNER_TOPIC_HINT_KEYS = {
    "quantity_context": "количество",
    "lead_time": "срок",
    "unit_price": "цена",
    "total_price": "сумма",
    "payment_terms": "оплата",
    "shipping_method": "доставка",
    "transit_warehouse_address": "адрес",
}

# Deterministic Chinese answer templates.  A topic without a template can
# carry owner data but never produces a Chinese answer line.
_OWNER_TOPIC_TEMPLATES_ZH = {
    "quantity_context": "数量",
    "lead_time": "交货期",
    "unit_price": "单价",
    "total_price": "总价",
}

_OWNER_VALUE_UNIT_ZH = {
    "день": "天",
    "дня": "天",
    "дней": "天",
    "неделя": "周",
    "недели": "周",
    "недель": "周",
    "месяц": "个月",
    "месяца": "个月",
    "месяцев": "个月",
    "час": "小时",
    "часа": "小时",
    "часов": "小时",
    "шт": "件",
    "шт.": "件",
    "штука": "件",
    "штуки": "件",
    "штук": "件",
    "пара": "双",
    "пары": "双",
    "пар": "双",
    "юань": "元",
    "юаня": "元",
    "юаней": "元",
    "тенге": "坚戈",
    "доллар": "美元",
    "доллара": "美元",
    "долларов": "美元",
    "usd": "美元",
    "$": "美元",
    "руб": "卢布",
    "руб.": "卢布",
    "рубля": "卢布",
    "рублей": "卢布",
}

_OWNER_TOPIC_ALTERNATION = "|".join(
    re.escape(key)
    for _, keys in _OWNER_TOPIC_KEYS
    for key in sorted(keys, key=len, reverse=True)
)
# A comma starts a new entry only when a known owner key follows it, so an
# address value such as "ул. Ленина 5, офис 3" stays one value.
_OWNER_TOPIC_SPLIT_RE = re.compile(
    r"[;\n\r]+|,(?=\s*(?:" + _OWNER_TOPIC_ALTERNATION + r")\s*[=:：])",
    flags=re.IGNORECASE,
)
_OWNER_TOPIC_ENTRY_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = tuple(
    (
        topic,
        re.compile(
            r"^(?:"
            + "|".join(re.escape(key) for key in sorted(keys, key=len, reverse=True))
            + r")(?:\s*[=:：]\s*|\s+)(?P<value>\S.*?)\s*$",
            flags=re.IGNORECASE,
        ),
    )
    for topic, keys in _OWNER_TOPIC_KEYS
)
_OWNER_NUMBER_TOKEN_RE = re.compile(r"[0-9]+(?:[.,][0-9]+)?(?:-[0-9]+(?:[.,][0-9]+)?)?")


@dataclass(frozen=True, slots=True)
class OwnerTopicAnswer:
    """One owner-provided value mapped to a canonical topic."""

    semantic_key: str
    value_text: str
    chinese: str | None


def _parse_owner_data_part(fragment: str) -> tuple[str, str] | None:
    folded = fragment.casefold().replace("ё", "е")
    for topic, pattern in _OWNER_TOPIC_ENTRY_PATTERNS:
        match = pattern.match(folded)
        if match is None:
            continue
        if len(folded) == len(fragment):
            value = fragment[match.start("value") : match.end("value")].strip()
        else:
            value = match.group("value").strip()
        return topic, value
    return None


def parse_owner_data_entries(text: object) -> tuple[list[OwnerTopicAnswer], list[str]]:
    """Deterministic /data payload parsing into owner topic answers.

    Returns the recognized entries plus the fragments that carried no
    recognizable owner key (they stay stored verbatim inside the observation).
    """

    raw = _clean_text(str(text or ""))
    if not raw:
        return [], []
    entries: list[OwnerTopicAnswer] = []
    unrecognized: list[str] = []
    for part in _OWNER_TOPIC_SPLIT_RE.split(raw):
        fragment = " ".join(part.split())
        if not fragment:
            continue
        parsed = _parse_owner_data_part(fragment)
        if parsed is None:
            unrecognized.append(fragment)
            continue
        key, value_text = parsed
        entries.append(
            OwnerTopicAnswer(
                semantic_key=key,
                value_text=value_text,
                chinese=_owner_value_chinese(key, value_text),
            )
        )
    return entries, unrecognized


def _owner_number_zh(value_text: str) -> str | None:
    """Render digits plus a closed unit dictionary; anything else is unrenderable."""

    rendered: list[str] = []
    for token in _clean_text(value_text).casefold().replace("ё", "е").split(" "):
        stripped = token.strip(".,")
        if not stripped:
            continue
        if _OWNER_NUMBER_TOKEN_RE.fullmatch(stripped):
            rendered.append(stripped.replace(",", "."))
            continue
        mapped = _OWNER_VALUE_UNIT_ZH.get(stripped)
        if mapped is None:
            return None
        rendered.append(mapped)
    return "".join(rendered) or None


def _owner_value_chinese(key: str, value_text: str) -> str | None:
    if key == "transit_warehouse_address":
        return f"转运仓库地址：{_clean_text(value_text)}"
    template = _OWNER_TOPIC_TEMPLATES_ZH.get(key)
    if template is None:
        return None
    rendered = _owner_number_zh(value_text)
    return f"{template}：{rendered}" if rendered else None


def owner_topic_answers_from_observations(
    observations: Sequence[NegotiationObservation],
) -> dict[str, OwnerTopicAnswer]:
    """Latest active owner observation wins per topic."""

    answers: dict[str, OwnerTopicAnswer] = {}
    for observation in _ordered_observations(list(observations)):
        if (
            observation.actor != OWNER_DATA_ACTOR
            or observation.origin != OWNER_DATA_ORIGIN
            or observation.validity != "active"
        ):
            continue
        entries, _ = parse_owner_data_entries(observation.raw_text)
        for entry in entries:
            answers[entry.semantic_key] = entry
    return answers


def owner_topic_answers(state: NegotiationMemory) -> dict[str, OwnerTopicAnswer]:
    return owner_topic_answers_from_observations(state.observations)


def owner_topic_label_ru(semantic_key: str) -> str:
    return _OWNER_TOPIC_LABELS_RU.get(semantic_key, semantic_key)


def owner_topic_hint_key(semantic_key: str) -> str:
    return _OWNER_TOPIC_HINT_KEYS.get(semantic_key, semantic_key)


def _owner_answer_payload(
    observations: Sequence[NegotiationObservation],
) -> tuple[tuple[str, str], ...]:
    """Stable semantic fingerprint of the owner data for change detection."""

    answers = owner_topic_answers_from_observations(observations)
    return tuple(sorted((key, answer.value_text) for key, answer in answers.items()))


# Supplier messages that REQUEST buyer data are answer topics even when they
# are polite imperatives rather than syntactic questions ("请告诉我们您的订单
# 数量和交货时间要求" — the 1688 auto-greeting form).
_SUPPLIER_DATA_REQUEST_MARKERS = (
    "请告诉我们",
    "请告知",
    "请提供",
    "麻烦提供",
    "请说明",
    "请发我",
    "请发给我",
    "提供一下",
)


def _supplier_data_request_topic_keys(
    supplier_texts: Sequence[str],
) -> list[str]:
    """Topics the supplier asked the buyer to provide, in message order."""

    keys: list[str] = []
    for text in supplier_texts:
        normalized = text or ""
        if not (
            _is_supplier_question(normalized)
            or any(marker in normalized for marker in _SUPPLIER_DATA_REQUEST_MARKERS)
        ):
            continue
        for key in _semantic_keys(normalized):
            if key not in keys:
                keys.append(key)
    return keys


def _owner_answer_composition(
    supplier_texts: Sequence[str],
    owner_answers: Mapping[str, OwnerTopicAnswer],
) -> tuple[str, str]:
    """Deterministic ANSWER part for the topics the supplier asked about.

    Returns (ru, zh).  Topics with renderable owner data become explicit
    answer lines; topics without usable data get the single fixed evasive
    sentence — the bot never invents numbers.  The address topic is answered
    inside the transit-warehouse follow-up question instead.
    """

    topics = [
        key
        for key in _supplier_data_request_topic_keys(supplier_texts)
        if key in _OWNER_TOPIC_LABELS_RU and key != "transit_warehouse_address"
    ]
    if not topics:
        return "", ""
    ru_lines: list[str] = []
    zh_lines: list[str] = []
    missing = False
    for key in topics:
        answer = owner_answers.get(key)
        if answer is not None and answer.chinese is not None:
            ru_lines.append(f"{owner_topic_label_ru(key)}: {answer.value_text}")
            zh_lines.append(answer.chinese)
        else:
            missing = True
    ru_part = ""
    if ru_lines:
        ru_part = "По вашим вопросам: " + "; ".join(ru_lines) + "."
    if missing:
        ru_part = (ru_part + " " if ru_part else "") + EVASIVE_ANSWER_RU
    # Answer lines join with a proper sentence separator; bare concatenation
    # produced run-ons like 交货期：2周数量：2.
    zh_answer = "。".join(line.rstrip("。") for line in zh_lines if line)
    zh_part = (zh_answer + "。" if zh_answer else "") + (EVASIVE_ANSWER_ZH if missing else "")
    return ru_part, zh_part


def _forwarder_route_confirmed(supplier_facts: Sequence[SupplierFact]) -> bool:
    return any(
        fact.semantic_key == "china_forwarder_shipping"
        and fact.status == "confirmed"
        and fact.normalized_value is True
        for fact in supplier_facts
    )


def _direct_shipping_closed_negative(supplier_facts: Sequence[SupplierFact]) -> bool:
    return any(
        fact.semantic_key == "direct_kazakhstan_shipping"
        and fact.status == "confirmed"
        and fact.normalized_value is False
        for fact in supplier_facts
    )


def _transit_warehouse_followup_question(
    supplier_facts: Sequence[SupplierFact],
    owner_answers: Mapping[str, OwnerTopicAnswer],
) -> tuple[str, str]:
    """Conditional follow-up: only after the direct-shipping question closed negative."""

    if not _forwarder_route_confirmed(supplier_facts):
        return "", ""
    if not _direct_shipping_closed_negative(supplier_facts):
        return "", ""
    ru = _QUESTION_RU[_TRANSIT_WAREHOUSE_FOLLOWUP_KEY]
    zh = _QUESTION_ZH[_TRANSIT_WAREHOUSE_FOLLOWUP_KEY]
    address = owner_answers.get("transit_warehouse_address")
    if address is not None:
        ru += f" Адрес склада: {address.value_text}."
        zh += f"仓库地址：{address.value_text}。"
    return ru, zh


def supplier_question_topics_waiting_owner_data(
    state: NegotiationMemory,
) -> tuple[str, ...]:
    """Supplier data-request topics (plus the transit-warehouse address) the owner must fill."""

    supplier_texts = [
        item.raw_text
        for item in state.observations
        if item.actor == "supplier" and item.validity == "active"
    ]
    answers = owner_topic_answers(state)
    waiting = [
        key
        for key in _supplier_data_request_topic_keys(supplier_texts)
        if key in _OWNER_TOPIC_LABELS_RU
        and key != "transit_warehouse_address"
        and key not in answers
    ]
    if (
        _forwarder_route_confirmed(state.supplier_facts)
        and _direct_shipping_closed_negative(state.supplier_facts)
        and "transit_warehouse_address" not in answers
    ):
        waiting.append("transit_warehouse_address")
    return tuple(waiting)


def draft_has_owner_answer_part(draft_zh: object) -> bool:
    text = draft_zh if isinstance(draft_zh, str) else ""
    return bool(text) and any(
        f"{template}：" in text for template in _OWNER_TOPIC_TEMPLATES_ZH.values()
    )


def _supplier_facts_from_observations(
    observations: Sequence[NegotiationObservation],
    *,
    relevant_keys: set[str],
) -> tuple[list[SupplierFact], list[NegotiationStateConflict]]:
    proposals: list[_FactProposal] = []
    previous_by_id = _contextual_previous_by_id(observations)
    for observation in observations:
        if observation.actor != "supplier":
            continue
        proposals.extend(_supplier_fact_proposals(observation, relevant_keys=relevant_keys))
        previous = previous_by_id.get(observation.observation_id)
        short_answer = _contextual_short_answer_target(previous, observation)
        if short_answer is None:
            short_answer = _topic_history_short_answer_target(
                observations,
                observation,
                relevant_keys=relevant_keys,
            )
        if short_answer is not None:
            target, positive = short_answer
            if target in relevant_keys:
                proposals.append(
                    _FactProposal(
                        semantic_key=target,
                        normalized_value=positive,
                        raw_value=observation.raw_text,
                        status="confirmed",
                        evidence_id=observation.observation_id,
                    )
                )

    grouped: dict[str, list[_FactProposal]] = {}
    for proposal in proposals:
        grouped.setdefault(proposal.semantic_key, []).append(proposal)

    facts: list[SupplierFact] = []
    conflicts: list[NegotiationStateConflict] = []
    for semantic_key in sorted(grouped, key=_semantic_sort_key):
        fact, fact_conflicts = _collapse_fact(semantic_key, grouped[semantic_key])
        if fact is not None:
            facts.append(fact)
        conflicts.extend(fact_conflicts)
    return facts, sorted(
        conflicts,
        key=lambda conflict: (
            _semantic_sort_key(conflict.semantic_key),
            _stable_json(conflict.existing_value),
            _stable_json(conflict.incoming_value),
            conflict.evidence_ids,
        ),
    )


def _contextual_previous_by_id(
    observations: Sequence[NegotiationObservation],
) -> dict[str, NegotiationObservation | None]:
    """Map trusted messages to the previous distinct message in one snapshot.

    Contextual resolution uses the canonical logical order supplied by the
    reader adapter, not arithmetic on raw DOM order.  Any missing/duplicate
    order, backward timestamp, or repeated equal-text buyer question makes the
    affected snapshot fail closed.
    """

    grouped: dict[tuple[str, str], list[NegotiationObservation]] = {}
    for observation in observations:
        if (
            observation.validity != "active"
            or observation.actor not in {"buyer", "supplier"}
            or observation.source_kind != "browser_chat_reader"
            or observation.source_trust != "owner_validated_conversation_snapshot"
            or not observation.source_scope
            or not observation.source_snapshot_id
        ):
            continue
        grouped.setdefault(
            (observation.source_scope, observation.source_snapshot_id),
            [],
        ).append(observation)

    previous_by_id: dict[str, NegotiationObservation | None] = {}
    for group in grouped.values():
        if any(item.order is None or item.observed_at is None for item in group):
            continue
        concrete_orders = [item.order for item in group]
        if len(concrete_orders) != len(set(concrete_orders)):
            continue
        ordered = sorted(group, key=lambda item: item.order)
        if any(
            ordered[index - 1].observed_at > ordered[index].observed_at
            for index in range(1, len(ordered))
        ):
            continue
        prior_buyer_text_counts: Counter[str] = Counter()
        for index, observation in enumerate(ordered):
            previous = ordered[index - 1] if index else None
            if (
                previous is not None
                and previous.actor == "buyer"
                and prior_buyer_text_counts[previous.normalized_text] != 1
            ):
                previous = None
            previous_by_id[observation.observation_id] = previous
            if observation.actor == "buyer":
                prior_buyer_text_counts[observation.normalized_text] += 1
    return previous_by_id


def _supplier_fact_proposals(
    observation: NegotiationObservation,
    *,
    relevant_keys: set[str],
) -> list[_FactProposal]:
    text = observation.normalized_text
    compact = re.sub(r"\s+", "", text).casefold()
    proposals: list[_FactProposal] = []

    if _is_supplier_question(text):
        return proposals
    if _is_acknowledgement_only(text):
        return proposals

    def add(key: str, value: Any, *, status: str = "confirmed") -> None:
        proposals.append(
            _FactProposal(
                semantic_key=key,
                normalized_value=value,
                raw_value=observation.raw_text,
                status=status,
                evidence_id=observation.observation_id,
            )
        )

    if "lead_time" in relevant_keys or any(marker in compact for marker in ("发货", "交期", "货期")):
        hours = re.search(r"(\d{1,4})\s*小时", text)
        if hours:
            add("lead_time", {"maximum_hours": int(hours.group(1))})
        if "当天发货" in compact or "当日发货" in compact or "今天发货" in compact:
            add("lead_time", {"usual_dispatch": "same_day"})
        day_range = re.search(r"(\d{1,3})\s*[-~至到]\s*(\d{1,3})\s*天", compact)
        if day_range:
            add(
                "lead_time",
                {
                    "minimum_days": int(day_range.group(1)),
                    "maximum_days": int(day_range.group(2)),
                },
            )
        else:
            days = re.search(r"(\d{1,3})\s*天(?:内)?发货", compact) or re.search(
                r"发货(?:时间)?[^0-9]{0,8}(\d{1,3})\s*天", compact
            )
            if days:
                add("lead_time", {"maximum_days": int(days.group(1))})

    dimension = re.search(
        r"(?:包装尺寸|外箱尺寸|箱规)?\s*[:：]?\s*(\d+(?:[.,]\d+)?\s*[xX*×]\s*\d+(?:[.,]\d+)?\s*[xX*×]\s*\d+(?:[.,]\d+)?\s*(?:cm|厘米|公分)?)",
        text,
        flags=re.IGNORECASE,
    )
    if dimension:
        add("box_dimensions", re.sub(r"\s*[xX*×]\s*", "×", dimension.group(1)).strip())

    promised_after_packing = bool(
        re.search(
            r"装箱后.{0,20}(?:提供|给您).{0,20}(?:包装箱尺寸|包装尺寸|外箱尺寸|尺寸).{0,12}(?:重量|毛重)",
            text,
        )
    )
    if promised_after_packing:
        deferred_value = {
            "state": "deferred",
            "note": "supplier_will_provide_after_packing",
        }
        add("box_dimensions", deferred_value, status="partial")
        add("carton_weight", deferred_value, status="partial")

    gross = re.search(r"毛重\s*(?:是|为|[:：])?\s*(\d+(?:[.,]\d+)?)\s*(kg|公斤|千克|克|g)", text, re.I)
    if gross:
        add("carton_weight", f"{gross.group(1)} {gross.group(2)}")

    carton_qty = re.search(r"(?:每箱数量|每箱|一箱(?:可以)?装)\s*(?:是|为|[:：])?\s*(\d+)\s*(?:件|个|双|对)?", text)
    if carton_qty:
        add("pieces_per_box", int(carton_qty.group(1)))

    unit_weight = re.search(
        r"(?:单件重量|单个重量|单重|净重)\s*(?:是|为|[:：])?\s*(?:大约|约)?\s*(\d+(?:[.,]\d+)?)\s*(kg|公斤|千克|克|g)",
        text,
        re.I,
    )
    if unit_weight:
        add("unit_weight", f"{unit_weight.group(1)} {unit_weight.group(2)}")

    pair_quantity = re.search(r"(?:采购|订购|购买)?\s*(\d+)\s*(?:双|对)", text)
    pair_price = re.search(
        r"每(?:双|对)(?:单价)?[^0-9]{0,12}(\d+(?:[.,]\d+)?)\s*(元|人民币|RMB|CNY)",
        text,
        re.I,
    )
    price = pair_price or re.search(
        r"(?:单价|报价|价格)[^0-9]{0,12}(\d+(?:[.,]\d+)?)\s*(元|人民币|美元|USD|RMB|CNY)",
        text,
        re.I,
    )
    if price:
        currency = price.group(2).upper()
        currency = "CNY" if currency in {"元", "人民币", "RMB"} else currency
        if pair_price:
            quantity_context = (
                {"amount": int(pair_quantity.group(1)), "unit": "pair"}
                if pair_quantity
                else None
            )
            quote: dict[str, Any] = {
                "amount": _number_value(price.group(1)),
                "currency": currency,
                "unit": "pair",
                "supplier_confirmed": True,
            }
            if quantity_context is not None:
                quote["quantity_context"] = quantity_context
                add(
                    "quantity_context",
                    {**quantity_context, "supplier_confirmed": True},
                )
            add("unit_price", quote)
        else:
            add("unit_price", _number_value(price.group(1)))
        add("currency", currency)

    total_price = re.search(
        r"(?:总价|订单总额|total\s+price|order\s+total|общая\s+стоимость|"
        r"итоговая\s+стоимость|сумма\s+заказа)[^0-9]{0,16}"
        r"(\d+(?:[.,]\d+)?)\s*(元|人民币|美元|USD|RMB|CNY)?",
        text,
        re.I,
    )
    if total_price:
        currency = (total_price.group(2) or "").upper()
        currency = "CNY" if currency in {"元", "人民币", "RMB"} else currency
        total: dict[str, Any] = {"amount": _number_value(total_price.group(1))}
        if currency:
            total["currency"] = currency
        add("total_price", total)
        if currency:
            add("currency", currency)

    payment_clause = _clause_containing(text, _REQUIREMENT_MARKERS["payment_terms"])
    if _mentions_semantic_key(text, "payment_terms") and re.search(
        r"(?:\d{1,3}\s*%|定金|预付|尾款|全款|支付宝|微信|银行转账|"
        r"\bT/?T\b|\bL/?C\b|deposit|advance|balance|предоплат|постоплат)",
        payment_clause,
        re.I,
    ):
        add("payment_terms", payment_clause)

    incoterm = re.search(
        r"(?<![A-Za-z])(EXW|FCA|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DDP)(?![A-Za-z])",
        text,
        re.I,
    )
    if incoterm:
        add("trade_terms", {"incoterm": incoterm.group(1).upper()})

    if any(marker in compact for marker in ("现货批发", "现货供应", "现货")):
        add("stock_status", "in_stock")

    free_domestic_destinations: list[str] = []
    if any(marker in compact for marker in ("广东省", "广东")):
        free_domestic_destinations.append("Guangdong")
    if any(marker in compact for marker in ("浙江省", "浙江")):
        free_domestic_destinations.append("Zhejiang")
    free_domestic_shipping = bool(
        free_domestic_destinations
        and any(marker in compact for marker in ("免运费", "包邮"))
    )

    if any(marker in compact for marker in ("运费", "物流费用")):
        freight_requires_delivery_address = bool(
            re.search(
                r"(?:提供|需要|给).{0,8}(?:收货|收件|送货)地址.{0,8}"
                r"(?:才能|才可|才可以|后才能).{0,8}(?:计算|核算)运费",
                compact,
            )
        )
        if freight_requires_delivery_address:
            add(
                "freight_calculation",
                {
                    "state": "deferred",
                    "pending": "buyer_delivery_address",
                    "prerequisite": "receiving_or_delivery_address_required",
                },
                status="partial",
            )
        elif free_domestic_shipping:
            add(
                "freight_calculation",
                {
                    "scope": "china_domestic",
                    "answer": "free_shipping_to_named_provinces",
                    "remaining_scope": "other_destinations",
                },
                status="partial",
            )
        elif any(marker in compact for marker in ("系统计算", "系统核算", "下单计算", "按实际", "根据地址", "结算时")):
            add("freight_calculation", "calculated by system/order details")
        else:
            add("freight_calculation", "supplier mentioned freight without calculation details", status="partial")

    direct_shipping = _explicit_seller_kazakhstan_shipping(text)
    if direct_shipping is not None:
        add("direct_kazakhstan_shipping", direct_shipping)

    if _seller_delivers_to_consolidation_warehouse(text):
        add(
            _CONSOLIDATION_WAREHOUSE_ROUTE,
            {"responsible_party": "supplier", "destination": "consolidation_warehouse"},
        )

    if any(marker in compact for marker in ("货代仓库", "转运仓", "中国仓库")):
        forwarder_clause = _clause_containing(text, ("货代仓库", "转运仓", "中国仓库"))
        negative = bool(_TOPIC_NEGATIVE_RE.search(forwarder_clause))
        add("china_forwarder_shipping", not negative)

    domestic_match = re.search(
        r"国内运费\s*(?:是|为|[:：])?\s*(\d+(?:[.,]\d+)?)\s*(元|人民币|RMB|CNY)",
        text,
        re.I,
    )
    if domestic_match:
        add(
            "domestic_shipping_cost",
            {
                "amount": _number_value(domestic_match.group(1)),
                "currency": "CNY",
            },
        )
    elif free_domestic_shipping:
        add(
            "domestic_shipping_cost",
            {
                "cost": "free",
                "destinations": free_domestic_destinations,
                "scope": "china_domestic",
            },
        )

    if any(marker in compact for marker in ("加固包装", "包装加固")):
        negative = bool(_TOPIC_NEGATIVE_RE.search(compact))
        add("protective_packaging", not negative)

    material = re.search(r"(?:材质|材料)\s*(?:是|为|[:：])?\s*([A-Za-z0-9\u4e00-\u9fff]{1,40})", text)
    if material:
        add("material", material.group(1))

    proposed_keys = {proposal.semantic_key for proposal in proposals}
    for semantic_key in relevant_keys:
        if semantic_key in proposed_keys or semantic_key in {"quantity_context", "currency"}:
            continue
        if _mentions_semantic_key(text, semantic_key):
            add(
                semantic_key,
                f"supplier mentioned {semantic_key} without complete details",
                status="partial",
            )
    return proposals


# Negated topic clauses close the matching requirement in the negative
# polarity.  没有 is not counted before 问题/关系/影响 so that
# "转运仓库没有问题" stays an affirmative statement.
_TOPIC_NEGATIVE_RE = re.compile(r"不能|不可以|无法|不支持|发不了|没有(?!问题|关系|影响)|不发(?!货款)")


def _is_acknowledgement_only(text: str) -> bool:
    """A generic acknowledgement is message evidence, never term evidence."""

    normalized = re.sub(
        r"[\s，。,.!！?？:：;；\"'`]+",
        "",
        _normalize_text(text).casefold(),
    )
    return normalized in {
        "明白",
        "明白了",
        "知道",
        "知道了",
        "了解",
        "了解了",
        "收到",
        "收到了",
        "好的",
        "понял",
        "поняла",
        "понятно",
        "хорошо",
        "принято",
        "understood",
        "gotit",
        "noted",
        "okay",
        "ok",
    }


def _seller_delivers_to_consolidation_warehouse(text: str) -> bool:
    """Record only the seller's stated leg; a warehouse gives no country or onward terms."""

    for clause in re.split(r"(?<=[?？])|[，。；;,.!！]|然后|随后|之后", text):
        compact = re.sub(r"\s+", "", clause)
        if (
            "?" in compact
            or "？" in compact
            or "吗" in compact
            or any(actor in compact for actor in ("货代", "转运商", "物流公司"))
            or re.search(r"(?:不是|并非|不由|没由)我们", compact)
        ):
            continue
        if re.search(r"我们(?:这边)?(?:只)?(?:负责)?(?:发货?到|送到|运到)集运仓", compact):
            return True
    return False


def _explicit_seller_kazakhstan_shipping(text: str) -> bool | None:
    """Do not assign a forwarder's Kazakhstan leg to the supplier."""

    forwarder_mentioned = any(
        actor in text.casefold()
        for actor in ("货代", "转运商", "物流公司", "forwarder", "экспедитор")
    )
    # "We only ship domestically" (我们只发国内快递) is a complete negative
    # answer to any direct international-shipping question, even when the
    # destination country is never named in the same message.
    compact_text = re.sub(r"\s+", "", text.casefold())
    if re.search(r"只(?:发|走|寄|做|送)国内", compact_text):
        return False
    for clause in re.split(r"(?<=[?？])|[，。；;,.!！]|然后|随后|之后|再由|并由", text.casefold()):
        compact = re.sub(r"\s+", "", clause).lstrip("”’\"'")
        if (
            not any(name in compact for name in ("哈萨克斯坦", "казахстан", "kazakhstan"))
            or "?" in compact
            or "？" in compact
            or "吗" in compact
        ):
            continue
        if "哈萨克斯坦" in compact:
            if re.match(r"^(?:我们(?:这边)?|我方)?(?:不能|不可以|不会|无法|不支持|不直接|不负责)(?:直接)?(?:发货?到|送到|运到|运输到)哈萨克斯坦", compact):
                return False
            if forwarder_mentioned:
                continue
            if re.match(r"^(?:我们(?:这边)?|我方)(?:也)?(?:可以|能够|支持)?直接(?:发货?到|送到|运到|运输到)哈萨克斯坦", compact):
                return True
            if re.match(r"^(?:可以|能够|支持)直接(?:发货?到|送到|运到|运输到)哈萨克斯坦", compact):
                return True
        elif "казахстан" in compact:
            if re.match(r"^мы(?:неможем|недоставляем|неотправляем)[^,.!?]{0,40}казахстан", compact):
                return False
            if forwarder_mentioned:
                continue
            if re.match(r"^мы(?:можем)?напрямую(?:достав|отправ)[^,.!?]{0,30}казахстан", compact):
                return True
            if re.match(r"^мы(?:можем)?(?:достав|отправ)[^,.!?]{0,20}напрямую[^,.!?]{0,20}казахстан", compact):
                return True
        elif "kazakhstan" in compact:
            if re.match(r"^we(?:cannot|can't|won't|willnot|don't|donot|areunableto)(?:directly)?(?:ship|deliver)(?:directly)?(?:to)?kazakhstan", compact):
                return False
            if forwarder_mentioned:
                continue
            if re.match(r"^we(?:can|will)?(?:ship|deliver)directly(?:to)?kazakhstan", compact):
                return True
            if re.match(r"^we(?:can|will)?directly(?:ship|deliver)(?:to)?kazakhstan", compact):
                return True
    return None


_CONTEXTUAL_AFFIRMATIVE_ANSWERS = {
    "可以",
    "可以的",
    "亲可以的",
    "是的",
    "好的",
    "没问题",
    "能",
    "有",
    "可以的哦",
}
_CONTEXTUAL_NEGATIVE_ANSWERS = {
    "不能",
    "不能哦",
    "不能哦亲",
    "不可以",
    "不可以的",
    "不行",
    "无法",
    "发不了",
    "没有",
    "没有的",
    "不发货",
    "不做",
    "亲不能",
}


_BUYER_QUESTION_TOPIC_PATTERNS = {
    "direct_kazakhstan_shipping": r"(?:直接)?(?:发货?到|送到|运到|运输到)哈萨克斯坦",
    "protective_packaging": r"(?:加固包装|包装加固)",
    "china_forwarder_shipping": r"(?:发货?到|送到|运到)(?:货代仓库|转运仓|中国仓库)",
    "individual_pair_box": r"(?:一双一盒|每双单独盒|每双单独装盒)",
    "customization_available": r"定制",
}
_BUYER_QUESTION_PREFIX_RE = r"(?:请问)?(?:你们|贵方)?(?:可以|能否|是否|可不可以)"
_SHORT_ANSWER_MAX_TOPICS = 3

# 2C-v3: bare yes/no answers close only YES/NO-CLOSABLE topics — the boolean
# topics the question parser can ask.  WH-question tracks (unit_price,
# total_price, lead_time, ...) are answered with numbers and must never
# compete as candidates for a bare yes/no answer.
_YES_NO_CLOSABLE_TOPICS = frozenset(_BUYER_QUESTION_TOPIC_PATTERNS)
_ANSWER_GREETING_SHELL_RE = re.compile(r"^(?:您好|你好|亲您好|老板您好|老板你好|哈喽)+")


def _short_answer_polarity(text: str) -> bool | None:
    """Polarity of a bare yes/no answer; a greeting shell (你好×N) is stripped."""

    answer = re.sub(r"[\s，。,.!！?？:：;；]+", "", text)
    answer = _ANSWER_GREETING_SHELL_RE.sub("", answer)
    if answer in _CONTEXTUAL_AFFIRMATIVE_ANSWERS:
        return True
    if answer in _CONTEXTUAL_NEGATIVE_ANSWERS:
        return False
    return None


def _buyer_message_question_topics(text: str) -> tuple[str, ...]:
    """Yes/no-closable topics, one per terminal question (max 3 per message).

    Only strict provable shapes close from a short answer; wh-questions
    (价格是多少) map to requirement tracks but are never yes/no-closable.
    """

    compact = re.sub(r"\s+", "", text)
    topics: list[str] = []
    for segment in re.findall(r"[^?？]*[?？]", compact):
        body = segment[:-1]
        # 2C-v2: battle task-7 — the composed follow-up opens with a thank-you
        # shell (感谢您的回复。); without stripping it the terminal question
        # fails the strict fullmatch and the topic vanishes from question
        # history.  The strict prefix+subject+吗 fullmatch still applies.
        greeting = re.match(
            r"^(?:您好|你好|老板您好|亲您好|感谢您的回复|感谢回复|谢谢您的回复|谢谢回复)[，,。.!！]*",
            body,
        )
        if greeting is not None:
            body = body[greeting.end() :]
        interest = re.match(r"^我对(?:这个|该)?产品(?:很)?感兴趣[，,。.!！]*", body)
        if interest is not None:
            body = body[interest.end() :]
        for semantic_key, subject in _BUYER_QUESTION_TOPIC_PATTERNS.items():
            if semantic_key in topics:
                continue
            if re.fullmatch(_BUYER_QUESTION_PREFIX_RE + subject + r"吗", body):
                topics.append(semantic_key)
                break
        if len(topics) >= _SHORT_ANSWER_MAX_TOPICS:
            break
    return tuple(topics)


def _trusted_snapshot_observation(observation: NegotiationObservation) -> bool:
    return (
        observation.source_kind == "browser_chat_reader"
        and observation.source_trust == "owner_validated_conversation_snapshot"
        and bool(observation.source_scope)
        and bool(observation.source_snapshot_id)
    )


def _topic_history_short_answer_target(
    observations: Sequence[NegotiationObservation],
    supplier: NegotiationObservation,
    *,
    relevant_keys: set[str],
) -> tuple[str, bool] | None:
    """Close an open topic from sent_buyer_question history without adjacency.

    Strict guards: the answer is a bare yes/no on a trusted snapshot; at least
    one distinct trusted sent_buyer_question text asks the topic (the bot
    legitimately re-asks a topic in composed follow-ups, so several distinct
    phrases per topic are normal in real negotiations; distinct phrases are
    counted by normalized text key); the newest question must not be newer
    than the answer; the answer carries no other-topic confirmed evidence; and
    no other supplier message already proves the opposite boolean for the
    topic (never overrides a confirmed fact).  With more than one asked
    relevant topic the target is ambiguous and the path fails closed.
    """

    positive = _short_answer_polarity(supplier.normalized_text)
    if positive is None or not _trusted_snapshot_observation(supplier):
        return None
    if supplier.observed_at is None:
        return None
    questions_by_topic: dict[str, set[str]] = {}
    for observation in observations:
        if (
            observation.actor != "buyer"
            or observation.origin != _SENT_QUESTION
            or observation.validity != "active"
            or observation.observed_at is None
            or observation.observed_at > supplier.observed_at
            or not _trusted_snapshot_observation(observation)
        ):
            continue
        for semantic_key in _buyer_message_question_topics(observation.normalized_text):
            questions_by_topic.setdefault(semantic_key, set()).add(observation.normalized_text)
    # 2C-v2: count DISTINCT trusted sent phrases per topic (normalized text
    # key).  The bot re-asks topics in composed follow-ups, so a real topic
    # normally accumulates several phrases over a negotiation; requiring
    # exactly one made every re-asked topic un-closable (task-7 battle:
    # two trusted phrases asked direct_kazakhstan_shipping, the bare 发不了
    # never closed it).  Topic-level ambiguity is handled by the unchanged
    # single-candidate check below, and every other guard stays strict.
    # 2C-v3: candidates are YES/NO-CLOSABLE topics only.  WH-question tracks
    # (unit_price, total_price, lead_time, ...) are answered with numbers and
    # must never compete as candidates for a bare yes/no answer — a bare
    # refusal means "no" to the asked yes/no topic, never "no" to a price.
    candidates = [
        semantic_key
        for semantic_key, texts in questions_by_topic.items()
        if semantic_key in relevant_keys and texts and semantic_key in _YES_NO_CLOSABLE_TOPICS
    ]
    if len(candidates) != 1:
        return None
    target = candidates[0]
    answer_proposals = _supplier_fact_proposals(supplier, relevant_keys=relevant_keys)
    if any(
        proposal.semantic_key != target and proposal.status == "confirmed"
        for proposal in answer_proposals
    ):
        return None
    for observation in observations:
        if (
            observation.actor != "supplier"
            or observation.observation_id == supplier.observation_id
        ):
            continue
        for proposal in _supplier_fact_proposals(observation, relevant_keys=relevant_keys):
            if (
                proposal.semantic_key == target
                and proposal.status == "confirmed"
                and isinstance(proposal.normalized_value, bool)
                and proposal.normalized_value != positive
            ):
                return None
    return target, positive


def _contextual_short_answer_target(
    previous: NegotiationObservation | None,
    supplier: NegotiationObservation,
) -> tuple[str, bool] | None:
    """Accept a short yes/no only for the adjacent buyer message with exactly
    one yes/no topic; multi-question messages map each question to its topic
    and close only when a single closable topic is provable."""

    if previous is None:
        return None
    positive = _short_answer_polarity(supplier.normalized_text)
    if positive is None:
        return None
    if (
        previous.actor != "buyer"
        or previous.origin != _SENT_QUESTION
        or previous.source_kind != "browser_chat_reader"
        or supplier.source_kind != "browser_chat_reader"
        or previous.source_trust != "owner_validated_conversation_snapshot"
        or supplier.source_trust != "owner_validated_conversation_snapshot"
        or not previous.source_scope
        or previous.source_scope != supplier.source_scope
        or not previous.source_snapshot_id
        or previous.source_snapshot_id != supplier.source_snapshot_id
        or previous.observed_at is None
        or supplier.observed_at is None
        or previous.observed_at > supplier.observed_at
        or previous.order is None
        or supplier.order is None
        or previous.order >= supplier.order
    ):
        return None
    topics = _buyer_message_question_topics(previous.normalized_text)
    if len(topics) != 1:
        return None
    return topics[0], positive


def _bounded_contextual_question(text: str) -> str | None:
    """Expose one supported terminal question behind a tiny greeting/closing shell."""

    compact = re.sub(r"\s+", "", text)
    if len(re.findall(r"[?？]", compact)) != 1:
        return None
    match = re.fullmatch(r"(?P<body>.*?)(?P<mark>[?？])(?P<closing>.*)", compact)
    if match is None:
        return None
    closing = match.group("closing")
    if not re.fullmatch(
        r"[。.!！]*(?:(?:谢谢|谢谢您|感谢|感谢您|麻烦了|辛苦了)[。.!！]*)?",
        closing,
    ):
        return None
    body = match.group("body")
    greeting = re.match(r"^(?:您好|你好|老板您好|亲您好)[，,。.!！]*", body)
    if greeting is not None:
        body = body[greeting.end() :]
    interest = re.match(r"^我对(?:这个|该)?产品(?:很)?感兴趣[，,。.!！]*", body)
    if interest is not None:
        body = body[interest.end() :]
    question = body + match.group("mark")
    if not body or re.search(r"[，。；;,.!！]", body):
        return None
    return question


def _mentions_semantic_key(text: str, semantic_key: str) -> bool:
    normalized = text.casefold()
    compact = re.sub(r"\s+", "", normalized)
    return any(
        marker.casefold() in normalized or marker.casefold() in compact
        for marker in _REQUIREMENT_MARKERS.get(semantic_key, ())
    )


def _clause_containing(text: str, markers: Sequence[str]) -> str:
    clauses = re.split(r"[，。；;,.!?！？]", text.casefold())
    for clause in clauses:
        compact_clause = re.sub(r"\s+", "", clause)
        if any(marker.casefold() in compact_clause for marker in markers):
            return compact_clause
    return re.sub(r"\s+", "", text.casefold())


def _collapse_fact(
    semantic_key: str,
    proposals: Sequence[_FactProposal],
) -> tuple[SupplierFact | None, list[NegotiationStateConflict]]:
    confirmed = [proposal for proposal in proposals if proposal.status == "confirmed"]
    partial = [proposal for proposal in proposals if proposal.status != "confirmed"]
    evidence_ids = _canonical_ids([proposal.evidence_id for proposal in proposals])
    raw_values = _dedupe([proposal.raw_value for proposal in proposals])
    raw_value: Any = raw_values[0] if len(raw_values) == 1 else raw_values

    if semantic_key == "lead_time" and confirmed:
        return _collapse_lead_time(confirmed, partial, raw_value=raw_value)
    if not confirmed and partial:
        return (
            SupplierFact(
                semantic_key=semantic_key,
                normalized_value=partial[0].normalized_value,
                raw_value=raw_value,
                status="partially_answered",
                evidence_ids=evidence_ids,
            ),
            [],
        )
    if not confirmed:
        return None, []

    values: dict[str, tuple[Any, list[_FactProposal]]] = {}
    for proposal in confirmed:
        key = _stable_json(proposal.normalized_value)
        value, entries = values.get(key, (proposal.normalized_value, []))
        entries.append(proposal)
        values[key] = (value, entries)
    first_value = next(iter(values.values()))[0]
    conflicts: list[NegotiationStateConflict] = []
    if len(values) > 1:
        first_key = next(iter(values))
        first_entries = values[first_key][1]
        for key, (value, entries) in list(values.items())[1:]:
            del key
            conflicts.append(
                NegotiationStateConflict(
                    semantic_key=semantic_key,
                    existing_value=first_value,
                    incoming_value=value,
                    evidence_ids=_canonical_ids(
                        [entry.evidence_id for entry in first_entries]
                        + [entry.evidence_id for entry in entries]
                    ),
                )
            )
    return (
        SupplierFact(
            semantic_key=semantic_key,
            normalized_value=first_value,
            raw_value=raw_value,
            status="contradicted" if conflicts else "confirmed",
            evidence_ids=evidence_ids,
        ),
        conflicts,
    )


def _collapse_lead_time(
    confirmed: Sequence[_FactProposal],
    partial: Sequence[_FactProposal],
    *,
    raw_value: Any,
) -> tuple[SupplierFact, list[NegotiationStateConflict]]:
    del partial
    hours = sorted(
        {int(proposal.normalized_value["maximum_hours"]) for proposal in confirmed if "maximum_hours" in proposal.normalized_value}
    )
    days = sorted(
        {int(proposal.normalized_value["maximum_days"]) for proposal in confirmed if "maximum_days" in proposal.normalized_value}
    )
    minimum_days = sorted(
        {int(proposal.normalized_value["minimum_days"]) for proposal in confirmed if "minimum_days" in proposal.normalized_value}
    )
    same_day = any(proposal.normalized_value.get("usual_dispatch") == "same_day" for proposal in confirmed)
    normalized: dict[str, Any] = {}
    if same_day:
        normalized["usual_dispatch"] = "same_day"
    if hours:
        normalized["maximum_hours"] = hours[0]
    if minimum_days:
        normalized["minimum_days"] = minimum_days[0]
    if days:
        normalized["maximum_days"] = days[0]

    conflicts: list[NegotiationStateConflict] = []
    evidence_ids = _canonical_ids([proposal.evidence_id for proposal in confirmed])
    if len(hours) > 1:
        conflicts.append(
            NegotiationStateConflict(
                semantic_key="lead_time",
                existing_value={"maximum_hours": hours[0]},
                incoming_value={"maximum_hours": hours[-1]},
                evidence_ids=evidence_ids,
            )
        )
    if len(days) > 1 or (days and hours):
        incoming = {"maximum_days": days[-1]} if days else {"maximum_hours": hours[-1]}
        conflicts.append(
            NegotiationStateConflict(
                semantic_key="lead_time",
                existing_value={"maximum_hours": hours[0]} if hours else {"maximum_days": days[0]},
                incoming_value=incoming,
                evidence_ids=evidence_ids,
            )
        )
    return (
        SupplierFact(
            semantic_key="lead_time",
            normalized_value=normalized,
            raw_value=raw_value,
            status="contradicted" if conflicts else "confirmed",
            evidence_ids=evidence_ids,
        ),
        conflicts,
    )


def _resolve_requirements(
    requirements: Sequence[NegotiationRequirement],
    supplier_facts: Sequence[SupplierFact],
) -> list[NegotiationRequirement]:
    facts = {fact.semantic_key: fact for fact in supplier_facts}
    resolved: list[NegotiationRequirement] = []
    for requirement in requirements:
        fact = facts.get(requirement.semantic_key)
        if requirement.origin in {_PRODUCT_METADATA, _INTERNAL_DEFAULT} or requirement.semantic_key in _SELF_PROVIDED_KEYS:
            status = "not_applicable"
        elif fact is not None and fact.status == "confirmed":
            status = "confirmed"
        elif fact is not None and fact.status == "partially_answered":
            status = "partially_answered"
        elif fact is not None and fact.status == "contradicted":
            status = "contradicted"
        elif requirement.origin == _ORIGINAL_REQUIREMENT and not requirement.asked_to_supplier:
            status = "not_asked"
        else:
            status = "unresolved"
        evidence_ids = list(requirement.evidence_ids)
        if fact is not None:
            evidence_ids.extend(fact.evidence_ids)
        resolved.append(
            NegotiationRequirement(
                requirement_id=requirement.requirement_id,
                semantic_key=requirement.semantic_key,
                origin=requirement.origin,
                relevant=requirement.relevant,
                asked_to_supplier=requirement.asked_to_supplier,
                status=status,
                evidence_ids=_canonical_ids(evidence_ids),
            )
        )
    return resolved


def _assert_requirement_invariant(requirements: Sequence[NegotiationRequirement]) -> None:
    confirmed = {item.requirement_id for item in requirements if item.status == "confirmed"}
    unresolved = {
        item.requirement_id
        for item in requirements
        if item.status in {"unresolved", "partially_answered"}
    }
    if confirmed & unresolved:
        raise ValueError("canonical requirement resolution invariant violated")


def _risk_notes(conflicts: Sequence[NegotiationStateConflict]) -> list[str]:
    return [
        f"Поставщик дал противоречивые данные по полю «{requirement_label_ru(conflict.semantic_key)}»."
        for conflict in conflicts
    ]


def _negotiation_status(requirements: Sequence[NegotiationRequirement]) -> str:
    statuses = {requirement.status for requirement in requirements if requirement.relevant}
    if "contradicted" in statuses:
        return "needs_review"
    if statuses & {"unresolved", "partially_answered", "not_asked"}:
        return "needs_clarification"
    return "requirements_confirmed"


def _remaining_requirements(
    requirements: Sequence[NegotiationRequirement],
) -> list[NegotiationRequirement]:
    selected = [
        requirement
        for requirement in requirements
        if requirement.relevant
        and (
            requirement.status in {"unresolved", "partially_answered", "contradicted"}
            or (requirement.origin == _ORIGINAL_REQUIREMENT and requirement.status == "not_asked")
        )
    ]
    deduped: dict[str, NegotiationRequirement] = {}
    for requirement in selected:
        existing = deduped.get(requirement.semantic_key)
        if existing is None or (requirement.asked_to_supplier and not existing.asked_to_supplier):
            deduped[requirement.semantic_key] = requirement
    return sorted(deduped.values(), key=_requirement_sort_key)


def _recommendation(
    requirements: Sequence[NegotiationRequirement],
    supplier_facts: Sequence[SupplierFact],
    *,
    supplier_questions: Sequence[SupplierQuestion] = (),
) -> tuple[str, str]:
    remaining = _remaining_requirements(requirements)
    deferred_keys = _deferred_fact_keys(supplier_facts)
    buyer_address_deferred_keys = {
        fact.semantic_key
        for fact in supplier_facts
        if fact.semantic_key in deferred_keys
        and isinstance(fact.normalized_value, Mapping)
        and fact.normalized_value.get("pending") == "buyer_delivery_address"
    }
    supplier_deferred_keys = deferred_keys - buyer_address_deferred_keys
    actionable = [
        requirement
        for requirement in remaining
        if requirement.semantic_key not in deferred_keys
    ]
    if supplier_questions:
        question_text = " / ".join(question.raw_text for question in supplier_questions)
        remaining_note = ""
        if actionable:
            labels = ", ".join(
                requirement_label_ru(item.semantic_key).casefold() for item in actionable
            )
            remaining_note = f" После ответа остаётся уточнить: {labels}."
        return (
            "Сначала получить от покупателя ответ на вопрос поставщика; автоматический ответ не формировать.",
            f"Поставщик задал вопрос: «{question_text}». Ответ покупателя неизвестен.{remaining_note}",
        )
    if not actionable and not deferred_keys:
        return (
            "Дополнительных уточнений по текущим требованиям не требуется.",
            "Все релевантные требования подтверждены или не требуют ответа поставщика.",
        )
    if not actionable and buyer_address_deferred_keys and not supplier_deferred_keys:
        return (
            "Предоставить адрес доставки для расчёта стоимости, не повторяя поставщику уже отвеченный вопрос.",
            "Для расчёта стоимости доставки поставщик ожидает адрес получателя от покупателя.",
        )
    if not actionable and buyer_address_deferred_keys:
        supplier_deferred_labels = ", ".join(
            requirement_label_ru(key).casefold()
            for key in sorted(supplier_deferred_keys, key=_semantic_sort_key)
        )
        return (
            "Предоставить адрес доставки и дождаться отдельно обещанных поставщиком данных.",
            f"После упаковки ожидаются: {supplier_deferred_labels}. "
            "Для расчёта стоимости доставки нужен адрес получателя от покупателя.",
        )
    if not actionable:
        deferred_labels = ", ".join(
            requirement_label_ru(key).casefold() for key in sorted(deferred_keys, key=_semantic_sort_key)
        )
        return (
            "Дождаться обещанных поставщиком данных после упаковки, не повторяя вопрос немедленно.",
            f"Поставщик обещал предоставить после упаковки: {deferred_labels}.",
        )
    labels = ", ".join(requirement_label_ru(item.semantic_key).casefold() for item in actionable)
    deferred_note = ""
    if supplier_deferred_keys:
        deferred_labels = ", ".join(
            requirement_label_ru(key).casefold()
            for key in sorted(supplier_deferred_keys, key=_semantic_sort_key)
        )
        deferred_note = f" После упаковки дождаться обещанных данных: {deferred_labels}."
    if buyer_address_deferred_keys:
        deferred_note += " Для расчёта стоимости доставки нужно предоставить адрес получателя."
    return (
        "Задать оставшиеся релевантные вопросы один раз, не повторяя подтверждённые или обещанные данные.",
        f"Осталось уточнить: {labels}.{deferred_note}",
    )


def _compose_pending_draft_chinese(
    *,
    question_texts: Sequence[str],
    deferred_fields: Sequence[str],
    answer_part_zh: str = "",
) -> str:
    chinese_parts = ["感谢您的回复。"]
    if answer_part_zh:
        chinese_parts.append(answer_part_zh)
    if question_texts:
        chinese_parts.append("".join(question_texts))
    deferred_field_set = set(deferred_fields)
    if deferred_field_set.intersection({"box_dimensions", "carton_weight"}):
        chinese_parts.append("包装箱尺寸和重量我们会按您所说等待装箱后提供。")
    if "freight_calculation" in deferred_field_set:
        chinese_parts.append("收货地址我们会另行提供，以便计算运费。")
    return "".join(chinese_parts) + "谢谢。"


def _pending_draft(
    requirements: Sequence[NegotiationRequirement],
    supplier_facts: Sequence[SupplierFact],
    *,
    revision: int,
    supplier_texts: Sequence[str] = (),
    owner_answers: Mapping[str, OwnerTopicAnswer] | None = None,
    include_transit_warehouse_question: bool = True,
) -> PendingNegotiationDraft:
    remaining = _remaining_requirements(requirements)
    deferred_keys = _deferred_fact_keys(supplier_facts)
    actionable = [
        requirement
        for requirement in remaining
        if requirement.semantic_key not in deferred_keys
    ]
    answers_map = owner_answers if owner_answers is not None else {}
    answer_ru, answer_zh = _owner_answer_composition(supplier_texts, answers_map)
    if not actionable and not deferred_keys:
        followup_ru, followup_zh = ("", "")
        if include_transit_warehouse_question:
            followup_ru, followup_zh = _transit_warehouse_followup_question(
                supplier_facts,
                answers_map,
            )
        if not answer_ru and not followup_ru:
            return PendingNegotiationDraft(
                russian="Спасибо, информация зафиксирована.",
                chinese="谢谢，已记录这些信息。",
                addresses_requirement_ids=(),
                based_on_state_revision=revision,
            )
        russian_parts = ["Спасибо за ответ."]
        if answer_ru:
            russian_parts.append(answer_ru)
        if followup_ru:
            russian_parts.append(followup_ru)
        return PendingNegotiationDraft(
            russian=" ".join(russian_parts),
            chinese=_compose_pending_draft_chinese(
                question_texts=[followup_zh] if followup_zh else [],
                deferred_fields=(),
                answer_part_zh=answer_zh,
            ),
            addresses_requirement_ids=(),
            based_on_state_revision=revision,
        )
    has_warehouse_route = any(
        fact.semantic_key == _CONSOLIDATION_WAREHOUSE_ROUTE and fact.status == "confirmed"
        for fact in supplier_facts
    )
    russian_questions = [
        _QUESTION_RU[item.semantic_key]
        for item in actionable
        if item.semantic_key in _QUESTION_RU
        and not (has_warehouse_route and item.semantic_key == "direct_kazakhstan_shipping")
    ]
    chinese_questions = [
        _QUESTION_ZH[item.semantic_key]
        for item in actionable
        if item.semantic_key in _QUESTION_ZH
        and not (has_warehouse_route and item.semantic_key == "direct_kazakhstan_shipping")
    ]
    if has_warehouse_route and any(
        item.semantic_key == "direct_kazakhstan_shipping" for item in actionable
    ):
        russian_questions.insert(
            0,
            "Уточните, пожалуйста, где находится консолидационный склад и кто отвечает за перевозку от него до Казахстана — вы или экспедитор?",
        )
        chinese_questions.insert(
            0,
            "请问集运仓具体在哪里？从集运仓到哈萨克斯坦由谁负责运输，贵方是否负责国际段？",
        )
    if include_transit_warehouse_question:
        followup_ru, followup_zh = _transit_warehouse_followup_question(
            supplier_facts,
            answers_map,
        )
        if followup_ru:
            russian_questions.insert(0, followup_ru)
            chinese_questions.insert(0, followup_zh)
    russian_parts = ["Спасибо за ответ."]
    if answer_ru:
        russian_parts.append(answer_ru)
    if russian_questions:
        russian_parts.append(" ".join(russian_questions))
    if deferred_keys.intersection({"box_dimensions", "carton_weight"}):
        russian_parts.append(
            "Размеры и вес упаковочной коробки ожидаем после упаковки, как вы сообщили."
        )
    if "freight_calculation" in deferred_keys:
        russian_parts.append(
            "Адрес доставки предоставим отдельно для расчёта стоимости доставки."
        )
    russian = " ".join(russian_parts)
    chinese = _compose_pending_draft_chinese(
        question_texts=chinese_questions,
        deferred_fields=tuple(sorted(deferred_keys, key=_semantic_sort_key)),
        answer_part_zh=answer_zh,
    )
    return PendingNegotiationDraft(
        russian=russian,
        chinese=chinese,
        addresses_requirement_ids=_canonical_ids(
            [item.requirement_id for item in actionable]
        ),
        based_on_state_revision=revision,
    )


def _deferred_fact_keys(supplier_facts: Sequence[SupplierFact]) -> set[str]:
    return {
        fact.semantic_key
        for fact in supplier_facts
        if fact.status == "partially_answered"
        and isinstance(fact.normalized_value, Mapping)
        and fact.normalized_value.get("state") == "deferred"
    }


def _legacy_fact_projection(
    supplier_facts: Sequence[SupplierFact],
    state_conflicts: Sequence[NegotiationStateConflict],
    observations: Sequence[NegotiationObservation],
) -> tuple[
    dict[str, Any],
    dict[str, list[NegotiationEvidence]],
    dict[str, float],
    dict[str, list[NegotiationConflict]],
]:
    values = {field_name: None for field_name in NEGOTIATION_FACT_FIELDS}
    evidence: dict[str, list[NegotiationEvidence]] = {}
    confidence: dict[str, float] = {}
    conflicts: dict[str, list[NegotiationConflict]] = {}
    observations_by_id = {item.observation_id: item for item in observations}
    for fact in supplier_facts:
        if fact.semantic_key not in values or fact.status not in {"confirmed", "contradicted"}:
            continue
        values[fact.semantic_key] = fact.normalized_value
        confidence[fact.semantic_key] = 0.95 if fact.status == "confirmed" else 0.5
        for evidence_id in fact.evidence_ids:
            observation = observations_by_id.get(evidence_id)
            if observation is None or observation.actor != "supplier":
                continue
            evidence.setdefault(fact.semantic_key, []).append(
                NegotiationEvidence(
                    value=fact.normalized_value,
                    source="supplier_message",
                    text=observation.raw_text,
                    confidence=confidence[fact.semantic_key],
                    observed_at=observation.observed_at,
                )
            )
    for conflict in state_conflicts:
        if conflict.semantic_key not in values:
            continue
        conflicts.setdefault(conflict.semantic_key, []).append(
            NegotiationConflict(
                kept_value=conflict.existing_value,
                conflicting_value=conflict.incoming_value,
                kept_confidence=0.95,
                conflicting_confidence=0.95,
                detected_at=None,
            )
        )
    return values, evidence, confidence, conflicts


def _semantic_payload(
    *,
    requirements: Sequence[NegotiationRequirement],
    supplier_facts: Sequence[SupplierFact],
    state_conflicts: Sequence[NegotiationStateConflict],
    risks: Sequence[str],
    negotiation_status: str | None,
    recommendation: str | None,
    recommendation_reason: str | None,
    pending_draft: PendingNegotiationDraft | None,
    supplier_questions: Sequence[SupplierQuestion],
    buyer_response_required: bool,
    owner_answers: Sequence[tuple[str, str]] = (),
) -> str:
    return _stable_json(
        {
            "requirements": [
                {
                    "id": item.requirement_id,
                    "key": item.semantic_key,
                    "origin": item.origin,
                    "relevant": item.relevant,
                    "asked": item.asked_to_supplier,
                    "status": item.status,
                }
                for item in requirements
            ],
            "supplier_facts": [
                {
                    "key": item.semantic_key,
                    "value": item.normalized_value,
                    "status": item.status,
                }
                for item in supplier_facts
            ],
            "conflicts": [
                {
                    "key": item.semantic_key,
                    "existing": item.existing_value,
                    "incoming": item.incoming_value,
                }
                for item in state_conflicts
            ],
            "risks": list(risks),
            "supplier_questions": [item.to_dict() for item in supplier_questions],
            "buyer_response_required": buyer_response_required,
            "owner_answers": [[key, value] for key, value in owner_answers],
            "negotiation_status": negotiation_status,
            "recommendation": recommendation,
            "recommendation_reason": recommendation_reason,
            "pending_draft": {
                "russian": pending_draft.russian,
                "chinese": pending_draft.chinese,
                "addresses": list(pending_draft.addresses_requirement_ids),
            }
            if pending_draft is not None
            else None,
        }
    )


def _requirement_sort_key(requirement: NegotiationRequirement) -> tuple[int, int, str]:
    origin_order = {
        _SENT_QUESTION: 0,
        _ORIGINAL_REQUIREMENT: 1,
        _PRODUCT_METADATA: 2,
        _INTERNAL_DEFAULT: 3,
    }
    return (
        origin_order.get(requirement.origin, 99),
        _semantic_order(requirement.semantic_key),
        requirement.requirement_id,
    )


def _semantic_sort_key(value: str) -> tuple[int, str]:
    return (_semantic_order(value), value)


def _semantic_order(value: str) -> int:
    try:
        return _REQUIREMENT_ORDER.index(value)
    except ValueError:
        return len(_REQUIREMENT_ORDER)


def _display_value(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, Mapping):
        return ", ".join(f"{key}={item}" for key, item in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _number_value(value: str) -> int | float:
    normalized = value.replace(",", ".")
    number = float(normalized)
    return int(number) if number.is_integer() else number


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split()).strip()


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _as_utc(value: datetime | str | None) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _dedupe(values: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _canonical_ids(values: Sequence[str] | set[str]) -> tuple[str, ...]:
    return tuple(sorted(_dedupe(list(values)), key=str.casefold))


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _ru_hour_word(value: int) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return "час"
    if value % 10 in {2, 3, 4} and value % 100 not in {12, 13, 14}:
        return "часа"
    return "часов"


def _ru_day_word(value: int) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return "дня"
    return "дней"
