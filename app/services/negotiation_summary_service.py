from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from app.db.repositories import (
    get_negotiation_task,
    list_negotiation_messages_for_task,
    validate_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import (
    CANONICAL_NEGOTIATION_SCHEMA_VERSION,
    NegotiationMemory,
    NegotiationObservation,
    parse_negotiation_memory,
)
from app.services.negotiation_brain_service import (
    build_canonical_draft_guard_plan,
    canonical_supplier_fact_mapping,
    owner_topic_hint_key,
    owner_topic_label_ru,
    supplier_question_topics_waiting_owner_data,
)
from app.services.supplier_display import supplier_display_name
from app.services.security.sanitizer import sanitize_error, sanitize_text

logger = logging.getLogger(__name__)

STATUS_NEEDS_MORE_INFO = "needs_more_info"
STATUS_WAITING_SUPPLIER = "waiting_supplier"
STATUS_READY_FOR_USER_DECISION = "ready_for_user_decision"
STATUS_BLOCKED_BY_SUPPLIER = "blocked_by_supplier"
STATUS_NEEDS_MANUAL_REVIEW = "needs_manual_review"


@dataclass(frozen=True, slots=True)
class NegotiationKnownFacts:
    requested_quantity: str | None = None
    exact_unit_price: str | None = None
    total_price: str | None = None
    moq: str | None = None
    direct_international_shipping_available: bool | None = None
    direct_international_shipping_refused: bool = False
    china_warehouse_forwarder_available: bool | None = None
    china_domestic_shipping_cost: str | None = None
    kazakhstan_international_shipping_cost: str | None = None
    shipping_method: str | None = None
    shipping_time_dispatch_time: str | None = None
    package_weight: str | None = None
    package_dimensions: str | None = None
    packaging_details: str | None = None
    product_availability_stock: str | None = None
    supplier_refusal_cannot_ship_answer: bool = False
    risk_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NegotiationMissingFields:
    fields: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NegotiationSummaryResult:
    task_id: int
    status: str
    telegram_text: str
    known_facts: NegotiationKnownFacts = field(default_factory=NegotiationKnownFacts)
    missing_fields: NegotiationMissingFields = field(default_factory=NegotiationMissingFields)
    recommended_next_step: str | None = None
    deferred_fields: NegotiationMissingFields = field(default_factory=NegotiationMissingFields)
    canonical_state_available: bool = False
    canonical_state_revision: int | None = None
    canonical_negotiation_status: str | None = None
    canonical_conflicts: list[dict[str, Any]] = field(default_factory=list)
    latest_pending_suggested_reply: dict[str, Any] | None = None
    latest_sent_followup: dict[str, Any] | None = None
    latest_supplier_messages: list[str] = field(default_factory=list)
    latest_outgoing_messages: list[str] = field(default_factory=list)
    check_context_exists: bool = False
    supplier_messages_count: int = 0
    followup_messages_count: int = 0
    current_context_followup_sent: bool = False
    browser_opened: bool = False
    message_sent: bool = False


@dataclass(frozen=True, slots=True)
class _CanonicalSummaryProjection:
    state: NegotiationMemory
    known_facts: NegotiationKnownFacts
    missing_fields: tuple[str, ...]
    deferred_fields: tuple[str, ...]
    conflicts: tuple[dict[str, Any], ...]
    compatibility_status: str
    not_asked_fields: tuple[str, ...] = ()


class NegotiationSummaryService:
    """Builds a read-only Telegram summary from saved negotiation state."""

    async def build_1688_summary(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> NegotiationSummaryResult:
        task = await get_negotiation_task(task_id=task_id)
        if task is None:
            return NegotiationSummaryResult(
                task_id=task_id,
                status="task_not_found",
                telegram_text=(
                    f"Заявка #{task_id} не найдена.\n\n"
                    "Браузер не открывался, ничего не отправлено."
                ),
            )

        if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            return NegotiationSummaryResult(
                task_id=task_id,
                status="forbidden",
                telegram_text=(
                    f"Заявка #{task_id} принадлежит другому пользователю.\n\n"
                    "Браузер не открывался, ничего не отправлено."
                ),
            )

        check_context = _saved_check_context(task)
        supplier_messages = _saved_supplier_message_texts(task, check_context)
        check_context_exists = _has_saved_check_context(task, check_context)
        if not check_context_exists:
            return NegotiationSummaryResult(
                task_id=task_id,
                status="no_check_context",
                telegram_text=_format_1688_missing_check_context(task=task, task_id=task_id),
                check_context_exists=False,
                supplier_messages_count=len(supplier_messages),
            )

        outgoing_rows = await _load_outgoing_messages(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
        )
        outgoing_messages = _latest_outgoing_texts(task, outgoing_rows)
        pending = _pending_suggested_reply(task)
        sent_followup = _latest_sent_followup_action(task, outgoing_rows)
        projection = _canonical_summary_projection(
            task=task,
            task_id=task_id,
            check_context=check_context,
            supplier_messages=supplier_messages,
        )
        if projection is None:
            return _canonical_state_unavailable_summary(
                task=task,
                task_id=task_id,
                supplier_messages=supplier_messages,
                outgoing_messages=outgoing_messages,
                pending=pending,
                sent_followup=sent_followup,
                check_context_exists=True,
            )

        known_facts = projection.known_facts
        missing_fields = NegotiationMissingFields(list(projection.missing_fields))
        deferred_fields = NegotiationMissingFields(list(projection.deferred_fields))
        status = projection.compatibility_status
        recommended_next_step = projection.state.recommendation
        return NegotiationSummaryResult(
            task_id=task_id,
            status=status,
            telegram_text=_format_1688_summary_text(
                task=task,
                task_id=task_id,
                status=status,
                state=projection.state,
                missing_fields=missing_fields.fields,
                deferred_fields=deferred_fields.fields,
                not_asked_fields=projection.not_asked_fields,
                known_facts=known_facts,
                pending=pending,
                sent_followup=sent_followup,
            ),
            known_facts=known_facts,
            missing_fields=missing_fields,
            recommended_next_step=recommended_next_step,
            deferred_fields=deferred_fields,
            canonical_state_available=True,
            canonical_state_revision=projection.state.revision,
            canonical_negotiation_status=projection.state.negotiation_status,
            canonical_conflicts=list(projection.conflicts),
            latest_pending_suggested_reply=pending,
            latest_sent_followup=sent_followup,
            latest_supplier_messages=list(supplier_messages),
            latest_outgoing_messages=outgoing_messages,
            check_context_exists=True,
            supplier_messages_count=len(supplier_messages),
            followup_messages_count=len(outgoing_rows),
        )

    async def build_structured_summary(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> NegotiationSummaryResult:
        task = await get_negotiation_task(task_id=task_id)
        if task is None or int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            return NegotiationSummaryResult(
                task_id=task_id,
                status=STATUS_NEEDS_MANUAL_REVIEW,
                telegram_text="",
                recommended_next_step="Проверьте номер заявки и владельца.",
            )

        check_context = _saved_check_context(task)
        supplier_messages = _saved_supplier_message_texts(task, check_context)
        check_context_exists = _has_saved_check_context(task, check_context)
        outgoing_rows = await _load_outgoing_messages(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
        )
        outgoing_messages = _latest_outgoing_texts(task, outgoing_rows)
        pending = _pending_suggested_reply(task)
        projection = _canonical_summary_projection(
            task=task,
            task_id=task_id,
            check_context=check_context,
            supplier_messages=supplier_messages,
        )
        if projection is None:
            return _canonical_state_unavailable_summary(
                task=task,
                task_id=task_id,
                supplier_messages=supplier_messages,
                outgoing_messages=outgoing_messages,
                pending=pending,
                sent_followup=None,
                check_context_exists=check_context_exists,
            )

        known_facts = projection.known_facts
        missing_fields = NegotiationMissingFields(list(projection.missing_fields))
        deferred_fields = NegotiationMissingFields(list(projection.deferred_fields))
        status = projection.compatibility_status
        recommended_next_step = projection.state.recommendation
        return NegotiationSummaryResult(
            task_id=task_id,
            status=status,
            telegram_text=_format_structured_summary_text(
                task_id=task_id,
                status=status,
                known_facts=known_facts,
                missing_fields=missing_fields.fields,
                deferred_fields=deferred_fields.fields,
                recommended_next_step=recommended_next_step,
                pending=pending,
            ),
            known_facts=known_facts,
            missing_fields=missing_fields,
            recommended_next_step=recommended_next_step,
            deferred_fields=deferred_fields,
            canonical_state_available=True,
            canonical_state_revision=projection.state.revision,
            canonical_negotiation_status=projection.state.negotiation_status,
            canonical_conflicts=list(projection.conflicts),
            latest_pending_suggested_reply=pending,
            latest_supplier_messages=list(supplier_messages),
            latest_outgoing_messages=outgoing_messages,
            check_context_exists=check_context_exists,
            supplier_messages_count=len(supplier_messages),
            followup_messages_count=len(outgoing_rows),
        )

    async def build_summary(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> NegotiationSummaryResult:
        """Compatibility alias for the sole canonical buyer-summary projection."""

        return await self.build_1688_summary(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
        )


async def _load_followup_messages(*, task_id: int, telegram_user_id: int) -> list[Any]:
    try:
        return await list_negotiation_messages_for_task(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            direction="outgoing",
            message_type="follow_up",
            limit=25,
        )
    except Exception as exc:
        logger.warning(
            "negotiation_summary_followup_load_failed task_id=%s error=%s",
            task_id,
            sanitize_error(exc) or exc.__class__.__name__,
        )
        return []


async def _load_outgoing_messages(*, task_id: int, telegram_user_id: int) -> list[Any]:
    try:
        return await list_negotiation_messages_for_task(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            direction="outgoing",
            message_type=None,
            limit=25,
        )
    except Exception as exc:
        logger.warning(
            "negotiation_summary_outgoing_load_failed task_id=%s error=%s",
            task_id,
            sanitize_error(exc) or exc.__class__.__name__,
        )
        return []


# The canonical state has already resolved commercial meaning.  These helpers
# only project its stored fields into the long-lived summary DTO; they never
# inspect supplier text or derive a replacement recommendation/status.
def _canonical_summary_projection(
    *,
    task: Any,
    task_id: int,
    check_context: Mapping[str, Any],
    supplier_messages: Sequence[str],
) -> _CanonicalSummaryProjection | None:
    state = parse_negotiation_memory(getattr(task, "negotiation_memory_json", None))
    if not _canonical_state_is_available(state=state, task_id=task_id):
        return None

    facts = canonical_supplier_fact_mapping(state)
    freight_calculation_context = facts.get("freight_calculation")
    if freight_calculation_context is None:
        freight_calculation_context = next(
            (
                fact.normalized_value
                for fact in state.supplier_facts
                if fact.semantic_key == "freight_calculation"
                and fact.status == "partially_answered"
            ),
            None,
        )
    guard_plan = build_canonical_draft_guard_plan(state)
    missing_fields = guard_plan.actionable_fields
    deferred_fields = guard_plan.deferred_fields
    requirements_by_id = {
        requirement.requirement_id: requirement for requirement in state.requirements
    }
    not_asked_fields = tuple(
        requirements_by_id[requirement_id].semantic_key
        for requirement_id in guard_plan.actionable_requirement_ids
        if requirement_id in requirements_by_id
        and requirements_by_id[requirement_id].origin == "original_buyer_requirement"
        and requirements_by_id[requirement_id].status == "not_asked"
    )
    conflicts = tuple(conflict.to_dict() for conflict in state.state_conflicts)
    if state.negotiation_status == "needs_review" or conflicts:
        compatibility_status = STATUS_NEEDS_MANUAL_REVIEW
    elif state.negotiation_status == "requirements_confirmed":
        compatibility_status = STATUS_READY_FOR_USER_DECISION
    elif state.negotiation_status == "needs_clarification":
        compatibility_status = (
            STATUS_WAITING_SUPPLIER
            if _canonical_waiting_operationally(
                check_context=check_context,
                supplier_messages=supplier_messages,
                missing_fields=missing_fields,
                deferred_fields=deferred_fields,
            )
            else STATUS_NEEDS_MORE_INFO
        )
    else:
        return None

    return _CanonicalSummaryProjection(
        state=state,
        known_facts=_canonical_known_facts(
            facts,
            freight_calculation_context=freight_calculation_context,
            risks=state.risks,
        ),
        missing_fields=missing_fields,
        deferred_fields=deferred_fields,
        conflicts=conflicts,
        compatibility_status=compatibility_status,
        not_asked_fields=not_asked_fields,
    )


def _canonical_state_is_available(*, state: NegotiationMemory, task_id: int) -> bool:
    return bool(
        state.schema_version == CANONICAL_NEGOTIATION_SCHEMA_VERSION
        and state.task_id == task_id
        and state.revision > 0
        and state.negotiation_status in {
            "needs_clarification",
            "needs_review",
            "requirements_confirmed",
        }
        and state.recommendation
    )


def _canonical_waiting_operationally(
    *,
    check_context: Mapping[str, Any],
    supplier_messages: Sequence[str],
    missing_fields: Sequence[str],
    deferred_fields: Sequence[str],
) -> bool:
    if deferred_fields and not missing_fields:
        return True
    if supplier_messages:
        return False
    # This is browser/check metadata, not an interpretation of supplier prose.
    return str(check_context.get("final_result") or check_context.get("status") or "").strip() in {
        "platform_wait_notice",
        "no_new_reply",
    }


def _canonical_known_facts(
    facts: Mapping[str, Any],
    *,
    freight_calculation_context: Any = None,
    risks: Sequence[str],
) -> NegotiationKnownFacts:
    direct_shipping = facts.get("direct_kazakhstan_shipping")
    forwarder_shipping = facts.get("china_forwarder_shipping")
    return NegotiationKnownFacts(
        requested_quantity=_canonical_fact_text(facts.get("quantity_context")),
        exact_unit_price=_canonical_fact_text(facts.get("unit_price")),
        direct_international_shipping_available=(
            direct_shipping if isinstance(direct_shipping, bool) else None
        ),
        direct_international_shipping_refused=direct_shipping is False,
        china_warehouse_forwarder_available=(
            forwarder_shipping if isinstance(forwarder_shipping, bool) else None
        ),
        china_domestic_shipping_cost=_canonical_fact_text(facts.get("domestic_shipping_cost")),
        shipping_method=_canonical_freight_calculation_text(freight_calculation_context),
        shipping_time_dispatch_time=_canonical_fact_text(facts.get("lead_time")),
        package_weight=_canonical_fact_text(facts.get("carton_weight") or facts.get("unit_weight")),
        package_dimensions=_canonical_fact_text(facts.get("box_dimensions")),
        packaging_details=_canonical_fact_text(facts.get("pieces_per_box")),
        product_availability_stock=_canonical_fact_text(facts.get("stock_status")),
        supplier_refusal_cannot_ship_answer=(
            direct_shipping is False or forwarder_shipping is False
        ),
        risk_notes=list(risks),
    )


def _canonical_freight_calculation_text(value: Any) -> str | None:
    if isinstance(value, Mapping):
        if (
            value.get("state") == "deferred"
            and value.get("pending") == "buyer_delivery_address"
        ):
            return "deferred pending buyer delivery address; no freight amount quoted"
    return _canonical_fact_text(value)


def _canonical_fact_text(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, Mapping):
        amount = value.get("amount")
        currency = value.get("currency")
        if amount is not None and currency:
            unit = " per pair" if value.get("unit") == "pair" else ""
            return f"{amount} {currency}{unit}"
        return json.dumps(dict(value), ensure_ascii=False, sort_keys=True)
    return str(value)


def _canonical_state_unavailable_summary(
    *,
    task: Any,
    task_id: int,
    supplier_messages: Sequence[str],
    outgoing_messages: Sequence[str],
    pending: dict[str, Any] | None,
    sent_followup: dict[str, Any] | None,
    check_context_exists: bool,
) -> NegotiationSummaryResult:
    del task, pending, sent_followup
    return NegotiationSummaryResult(
        task_id=task_id,
        status="canonical_state_unavailable",
        telegram_text=(
            f"Заявка #{task_id}: подробный разбор ещё не готов.\n"
            f"Сначала выполните /check {task_id} — после проверки пришлю разбор.\n\n"
            "Браузер не открывался, ничего не отправлено."
        ),
        latest_supplier_messages=list(supplier_messages),
        latest_outgoing_messages=list(outgoing_messages),
        check_context_exists=check_context_exists,
        supplier_messages_count=len(supplier_messages),
        canonical_state_available=False,
    )


# Legacy semantic helpers below are isolated from the canonical summary and
# Watch paths.  build_summary(), the un-migrated /negotiation_summary command,
# continues to use its own explicitly legacy formatting helpers further below.
def _known_facts_from_saved_state(
    *,
    task: Any,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
    outgoing_messages: Sequence[str],
) -> NegotiationKnownFacts:
    facts = _facts_from_context(check_context)
    combined_supplier_text = "\n".join(supplier_messages)
    combined_text = "\n".join(
        part
        for part in (
            getattr(task, "conditions", None),
            getattr(task, "sent_message_ru", None),
            getattr(task, "sent_message_zh", None),
            combined_supplier_text,
            "\n".join(outgoing_messages),
        )
        if part
    )
    direct_refused = _direct_international_shipping_refused(combined_supplier_text)
    china_available = _china_warehouse_forwarder_available(combined_supplier_text)
    supplier_cannot_answer = _supplier_cannot_answer(combined_supplier_text)
    risk_notes = _coerce_string_list(_context_value(check_context, "risk_notes"))
    if direct_refused:
        risk_notes.append("supplier does not ship directly abroad")
    if supplier_cannot_answer:
        risk_notes.append("supplier cannot answer at least one requested detail")

    return NegotiationKnownFacts(
        requested_quantity=_first_text_value(
            facts.get("requested_quantity"),
            _extract_quantity(combined_text),
        ),
        exact_unit_price=_first_text_value(
            facts.get("exact_unit_price"),
            facts.get("unit_price"),
            facts.get("price"),
            _extract_unit_price(combined_supplier_text),
        ),
        total_price=_first_text_value(facts.get("total_price"), _extract_total_price(combined_supplier_text)),
        moq=_first_text_value(facts.get("moq"), _extract_moq(combined_supplier_text)),
        direct_international_shipping_available=_direct_international_shipping_available(
            combined_supplier_text,
            direct_refused=direct_refused,
            facts=facts,
        ),
        direct_international_shipping_refused=direct_refused,
        china_warehouse_forwarder_available=china_available,
        china_domestic_shipping_cost=_first_text_value(
            facts.get("china_domestic_shipping_cost"),
            facts.get("domestic_shipping_cost"),
            _extract_domestic_shipping_cost(combined_supplier_text),
        ),
        kazakhstan_international_shipping_cost=_first_text_value(
            facts.get("kazakhstan_international_shipping_cost"),
            facts.get("international_shipping_cost"),
            facts.get("shipping_cost") if not direct_refused else None,
            _extract_kazakhstan_shipping_cost(combined_supplier_text),
        ),
        shipping_method=_first_text_value(facts.get("shipping_method"), facts.get("shipping")),
        shipping_time_dispatch_time=_first_text_value(
            facts.get("shipping_time_dispatch_time"),
            facts.get("shipping_time"),
            facts.get("dispatch_time"),
            facts.get("production_time"),
            _extract_dispatch_time(combined_supplier_text),
        ),
        package_weight=_first_text_value(facts.get("package_weight"), facts.get("weight"), _extract_weight(combined_supplier_text)),
        package_dimensions=_first_text_value(
            facts.get("package_dimensions"),
            facts.get("dimensions"),
            _extract_dimensions(combined_supplier_text),
        ),
        packaging_details=_first_text_value(facts.get("packaging_details"), facts.get("packaging")),
        product_availability_stock=_first_text_value(
            facts.get("product_availability_stock"),
            facts.get("stock"),
            facts.get("availability"),
        ),
        supplier_refusal_cannot_ship_answer=bool(direct_refused or supplier_cannot_answer),
        risk_notes=_dedupe(risk_notes),
    )


def _structured_missing_fields(
    *,
    task: Any,
    known_facts: NegotiationKnownFacts,
    supplier_messages: Sequence[str],
    check_context_exists: bool,
) -> list[str]:
    quantity = known_facts.requested_quantity or _extract_quantity(getattr(task, "conditions", None)) or "requested quantity"
    missing: list[str] = []
    if not known_facts.exact_unit_price:
        missing.append(f"exact unit price for {quantity} pcs")
    if not known_facts.moq and _task_text_requests(task, ("moq", "起订", "起訂", "minimum order")):
        missing.append("MOQ")
    if known_facts.direct_international_shipping_refused:
        if known_facts.china_warehouse_forwarder_available is not True:
            missing.append("whether supplier can ship to China warehouse/freight forwarder")
        if not known_facts.china_domestic_shipping_cost:
            missing.append("China domestic shipping cost")
    else:
        if known_facts.direct_international_shipping_available is not True and not known_facts.china_warehouse_forwarder_available:
            missing.append("shipping path")
        if not known_facts.kazakhstan_international_shipping_cost and not known_facts.china_domestic_shipping_cost:
            missing.append("Kazakhstan/international shipping cost")
    if not known_facts.shipping_time_dispatch_time:
        missing.append("dispatch time")
    if not known_facts.package_weight or not known_facts.package_dimensions:
        missing.append("package weight/dimensions")
    if not known_facts.packaging_details and _task_text_requests(task, ("packaging", "package details", "包装")):
        missing.append("packaging details")
    if not check_context_exists and not supplier_messages:
        missing.append("latest supplier reply")
    return _dedupe(missing)


def _structured_status(
    *,
    known_facts: NegotiationKnownFacts,
    missing_fields: Sequence[str],
    supplier_messages: Sequence[str],
    outgoing_messages: Sequence[str],
) -> str:
    combined_supplier_text = "\n".join(supplier_messages)
    if known_facts.direct_international_shipping_refused and _china_warehouse_forwarder_refused(combined_supplier_text):
        return STATUS_BLOCKED_BY_SUPPLIER
    if _ready_for_user_decision(known_facts):
        return STATUS_READY_FOR_USER_DECISION
    if missing_fields:
        return STATUS_NEEDS_MORE_INFO if supplier_messages else STATUS_WAITING_SUPPLIER
    if outgoing_messages and not supplier_messages:
        return STATUS_WAITING_SUPPLIER
    return STATUS_NEEDS_MANUAL_REVIEW


def _platform_wait_notice_only(
    *,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
) -> bool:
    if supplier_messages:
        return False
    final_result = str(check_context.get("final_result") or check_context.get("status") or "").strip()
    notice_detected = bool(check_context.get("platform_wait_notice_detected")) or final_result == "platform_wait_notice"
    if not notice_detected:
        return False
    return check_context.get("useful_supplier_details_received") is not True


def _structured_recommended_next_step(
    *,
    known_facts: NegotiationKnownFacts,
    missing_fields: Sequence[str],
    pending: dict[str, Any] | None,
    status: str,
    platform_wait_notice_only: bool = False,
) -> str:
    if platform_wait_notice_only:
        return "Ждём поставщика: 1688 показал служебное сообщение, полезных деталей пока нет."
    if known_facts.direct_international_shipping_refused and known_facts.china_warehouse_forwarder_available is not True:
        return (
            "Спросить поставщика про отправку на склад/карго в Китае, точную цену, "
            "доставку по Китаю, срок отправки, вес и габариты посылки."
        )
    if status == STATUS_BLOCKED_BY_SUPPLIER:
        return "Поставщик, похоже, отказал по всем путям доставки. Проверьте вручную, прежде чем продолжать."
    if status == STATUS_READY_FOR_USER_DECISION:
        return "Сверьте сохранённые цену и условия доставки и решите, подтверждать ли следующий шаг."
    if pending and _pending_suggested_reply_text(pending):
        return "Проверьте последний черновик ответа, прежде чем что-то отправлять."
    if status == STATUS_WAITING_SUPPLIER:
        return "Ждём ответ поставщика: новых данных о цене и доставке пока нет."
    if missing_fields:
        return (
            "Спросить у поставщика: "
            + ", ".join(missing_field_label_ru(field) for field in missing_fields[:6])
            + "."
        )
    return "Проверьте сохранённые данные вручную, прежде чем продолжать."


def _format_structured_summary_text(
    *,
    task_id: int,
    status: str,
    known_facts: NegotiationKnownFacts,
    missing_fields: Sequence[str],
    deferred_fields: Sequence[str],
    recommended_next_step: str,
    pending: dict[str, Any] | None,
) -> str:
    lines = [
        f"Заявка #{task_id}",
        f"Статус: {negotiation_status_label_ru(status)}",
        "",
        "Что известно:",
        f"* Запрошенное количество: {_fact_text(known_facts.requested_quantity)}",
        f"* Точная цена за единицу: {_fact_text(known_facts.exact_unit_price)}",
        f"* Прямая международная доставка отказана: {str(known_facts.direct_international_shipping_refused).lower()}",
        f"* Отправка через склад/карго в Китае доступна: {_fact_text(known_facts.china_warehouse_forwarder_available)}",
        f"* Доставка по Китаю: {_fact_text(known_facts.china_domestic_shipping_cost)}",
        f"* Срок отправки: {_fact_text(known_facts.shipping_time_dispatch_time)}",
        f"* Вес посылки: {_fact_text(known_facts.package_weight)}",
        f"* Габариты посылки: {_fact_text(known_facts.package_dimensions)}",
        "",
        "Не хватает данных:",
        _bullet_list([missing_field_label_ru(field) for field in missing_fields], empty="нет", limit=12),
        "",
        "Отложено (не срочно):",
        _bullet_list([missing_field_label_ru(field) for field in deferred_fields], empty="нет", limit=12),
        "",
        "Рекомендация:",
        recommended_next_step,
    ]
    if pending:
        lines.extend(
            [
                "",
                "Последний черновик ответа:",
                "Черновик сохранён и проверен. Посмотреть: /draft.",
            ]
        )
    lines.extend(["", "Браузер не открывался, ничего не отправлено."])
    return _fit_telegram("\n".join(lines))


def _format_1688_missing_check_context(*, task: Any, task_id: int) -> str:
    lines = [
        f"Заявка #{task_id}: проверок ещё не было — данных о переговорах нет.",
        f"Поставщик: {_supplier_text(task)}",
        f"Товар 1688: {_offer_id_for_task(task)}",
        "",
        f"Сначала выполните /check {task_id}.",
        "",
        "Браузер не открывался, ничего не отправлено.",
    ]
    return _fit_telegram("\n".join(lines))


def _format_1688_summary_text(
    *,
    task: Any,
    task_id: int,
    status: str,
    state: NegotiationMemory,
    missing_fields: Sequence[str],
    deferred_fields: Sequence[str],
    not_asked_fields: Sequence[str],
    known_facts: NegotiationKnownFacts,
    pending: dict[str, Any] | None,
    sent_followup: dict[str, Any] | None,
) -> str:
    lines = [
        f"Заявка #{task_id} — {negotiation_status_label_ru(status)}",
        f"Поставщик: {_supplier_text(task)}",
        f"Товар 1688: {_offer_id_for_task(task)}",
    ]
    original_request = _original_request_text(task)
    if original_request:
        lines.extend(["", "Исходный запрос:", original_request])

    supplier_answers = _supplier_answers_block(state)
    if supplier_answers:
        lines.extend(["", "Поставщик ответил:", supplier_answers])

    lines.extend(["", "Что выяснили:", _known_fact_sentences(state)])
    lines.extend(
        [
            "",
            "Чего ждём:",
            _waiting_lines(
                state=state,
                missing_fields=missing_fields,
                deferred_fields=deferred_fields,
                not_asked_fields=not_asked_fields,
            ),
        ]
    )
    lines.extend(["", "Риски:", _risk_note_lines(known_facts.risk_notes)])
    owner_topics = supplier_question_topics_waiting_owner_data(state)
    if owner_topics:
        owner_lines = "\n".join(
            f"- {owner_topic_label_ru(key)} — пришли данные: "
            f"/data {task_id} {owner_topic_hint_key(key)}=<значение>"
            for key in owner_topics
        )
        lines.extend(["", "Поставщик ждёт от тебя:", owner_lines])
    lines.extend(
        [
            "",
            "Что имеет смысл сделать дальше:",
            _state_recommendation_ru(
                status=status,
                task_id=task_id,
                state=state,
                pending=pending,
                missing_fields=missing_fields,
                owner_topics=owner_topics,
            ),
        ]
    )
    lines.extend(["", *_latest_followup_action_lines(pending=pending, sent_followup=sent_followup)])
    lines.extend(["", "Браузер не открывался, ничего не отправлено."])
    return _fit_telegram("\n".join(lines))


# Client vocabulary for the human summary.  It mirrors app/bot/deal_brief.py
# (battle-accepted wording); the two stay in sync until a shared display module
# lands.  burn-in-hf3 keeps every change inside this service per the approved
# work-order file list, and renders ONLY fields already stored in the canonical
# state — no new AI/browser reads, no invented facts.
_FACT_LABELS_RU = {
    "unit_price": "Цена за единицу",
    "total_price": "Общая стоимость заказа",
    "quantity_context": "Количество для расчёта",
    "payment_terms": "Условия оплаты",
    "trade_terms": "Условия поставки / Incoterms",
    "moq": "Минимальный заказ",
    "discount": "Скидка",
    "packaging": "Упаковка",
    "unit_weight": "Вес единицы",
    "shipping": "Условия доставки",
    "direct_kazakhstan_shipping": "Прямая отправка в Казахстан",
    "china_forwarder_shipping": "Отправка на склад/карго в Китае",
    "domestic_shipping_cost": "Доставка по Китаю",
    "international_shipping_cost": "Международная доставка",
    "lead_time": "Срок производства/отправки",
    "box_dimensions": "Размеры коробки / упаковки",
    "pieces_per_box": "Количество в коробке",
    "carton_weight": "Вес брутто",
    "photos": "Реальные фото/видео",
    "material": "Материал",
    "available_sizes": "Доступные размеры",
    "available_colors": "Доступные цвета",
    "size_chart": "Таблица размеров",
    "production_cycle": "Производственный цикл",
    "individual_pair_box": "Отдельная коробка для каждой пары",
    "stock_status": "Наличие товара",
    "customization_available": "Кастомизация",
    "freight_calculation": "Расчёт стоимости доставки",
    "protective_packaging": "Защитная упаковка для международной перевозки",
    "transit_time": "Срок доставки",
    "shipping_method": "Способ доставки",
    "packaging_details": "Детали упаковки",
    "transit_warehouse_logistics": "Доставка через склад/карго в Китае",
}

_MISSING_LABELS_RU = {
    **_FACT_LABELS_RU,
    "price": "точная цена",
    "currency": "валюта цены",
    "weight": "вес",
    "production_time": "срок производства/отправки",
    "direct_international_shipping": "возможность прямой международной доставки",
}

_SUMMARY_INTERNAL_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

# 1688 renders this exact RU notice as a chat-shaped system bubble for message
# types the web client cannot display (same key as the canonical brief).
_CHAT_UI_PLACEHOLDER_TEXT_KEY = "тип сообщения, который временно не поддерживается"


def _summary_fact_label(semantic_key: str) -> str:
    key = str(semantic_key or "").strip()
    label = _FACT_LABELS_RU.get(key)
    if label:
        return label
    if not key or _SUMMARY_INTERNAL_KEY_RE.fullmatch(key):
        return "Дополнительный факт"
    return key


def _requirement_label(semantic_key: str) -> str:
    key = str(semantic_key or "").strip()
    label = _MISSING_LABELS_RU.get(key)
    if not label:
        label = "Дополнительный параметр" if (
            not key or _SUMMARY_INTERNAL_KEY_RE.fullmatch(key)
        ) else key
    return label[:1].upper() + label[1:]


def _summary_value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return _shorten(value, limit=220) or "Пока нет данных"


def _fact_sentence(semantic_key: str, value: Any, status: str) -> str:
    if semantic_key == "supplier_to_consolidation_warehouse" and status == "confirmed":
        return "Продавец отвечает за доставку товара до консолидационного/экспедиторского склада."
    if semantic_key == "lead_time" and isinstance(value, Mapping):
        details: list[str] = []
        if value.get("usual_dispatch") == "same_day":
            details.append("обычно в день заказа")
        maximum_hours = value.get("maximum_hours")
        if maximum_hours is not None:
            details.append(f"заявленный предел — до {maximum_hours} часов")
        maximum_days = value.get("maximum_days")
        if maximum_days is not None:
            details.append(f"заявленный предел — до {maximum_days} дней")
        return "Срок отправки: " + ", ".join(details) + "." if details else ""
    if semantic_key == "unit_price" and isinstance(value, Mapping):
        amount = value.get("amount")
        currency = value.get("currency")
        unit = "за пару" if value.get("unit") == "pair" else "за единицу"
        quantity = value.get("quantity_context")
        quantity_note = ""
        if isinstance(quantity, Mapping) and quantity.get("amount") is not None:
            quantity_note = f" при объёме {quantity['amount']} пар"
        return f"Цена: {amount} {currency} {unit}{quantity_note}."
    if semantic_key == "currency":
        return f"Валюта: {_summary_value_text(value)}."
    if semantic_key == "quantity_context" and isinstance(value, Mapping):
        amount = value.get("amount")
        unit = value.get("unit")
        if amount is not None and unit == "pair":
            return f"Объём расчёта: {amount} пар."
    if semantic_key == "domestic_shipping_cost" and isinstance(value, Mapping):
        if value.get("cost") == "free" and value.get("scope") == "china_domestic":
            destinations = ", ".join(str(item) for item in value.get("destinations", ()))
            return f"Доставка по Китаю: бесплатно в {destinations}."
    if semantic_key == "stock_status" and value == "in_stock":
        return "Наличие товара: товар в наличии."
    if (
        status == "partially_answered"
        and isinstance(value, Mapping)
        and value.get("state") == "deferred"
    ):
        return f"{_summary_fact_label(semantic_key)}: поставщик предоставит данные после упаковки."
    return f"{_summary_fact_label(semantic_key)}: {_summary_value_text(value)}."


def _known_fact_sentences(state: NegotiationMemory) -> str:
    lines: list[str] = []
    for fact in state.supplier_facts:
        if fact.status != "confirmed":
            continue
        sentence = _fact_sentence(fact.semantic_key, fact.normalized_value, fact.status)
        if sentence:
            lines.append(f"- {sentence}")
    return "\n".join(lines) if lines else "- Пока нет данных"


def _waiting_lines(
    *,
    state: NegotiationMemory,
    missing_fields: Sequence[str],
    deferred_fields: Sequence[str],
    not_asked_fields: Sequence[str],
) -> str:
    lines: list[str] = []
    deferred_keys = set(deferred_fields)
    not_asked_keys = set(not_asked_fields)
    for fact in state.supplier_facts:
        if fact.semantic_key not in deferred_keys:
            continue
        sentence = _fact_sentence(fact.semantic_key, fact.normalized_value, fact.status)
        if sentence:
            lines.append(f"- {sentence}")
    for key in missing_fields:
        label = _requirement_label(key)
        if key in not_asked_keys:
            lines.append(f"- {label} — ещё не спрашивали у поставщика.")
        else:
            lines.append(f"- {label} — спросили у поставщика, ответа пока нет.")
    for question in state.supplier_questions:
        text = _shorten(question.translation_ru or question.raw_text, limit=300)
        if text:
            lines.append(f"- Вопрос поставщика: «{text}»")
    if not lines:
        lines.append("- Открытых вопросов нет.")
    return "\n".join(lines)


def _summary_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", normalized).casefold().strip()


def _summary_messages_plural_ru(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} сообщение"
    if count % 10 in {2, 3, 4} and count % 100 not in {12, 13, 14}:
        return f"{count} сообщения"
    return f"{count} сообщений"


def _supplier_answer_translations(
    state: NegotiationMemory,
    originals: Sequence[NegotiationObservation],
) -> list[str]:
    fallback_by_original: dict[str, list[str]] = {}
    for item in state.observations:
        if (
            item.actor != "supplier"
            or item.validity != "active"
            or item.source_kind != "browser_translation_fallback"
        ):
            continue
        parent_id = str(item.translation_for_observation_id or "").strip()
        text = _shorten(item.raw_text, limit=1200)
        if parent_id and text:
            fallback_by_original.setdefault(parent_id, []).append(text)
    translations: list[str] = []
    for original in originals:
        translated = ""
        if original.translation_status not in {"unavailable", "failed"}:
            translated = _shorten(original.translation_ru, limit=1200)
        if not translated:
            original_id = str(original.observation_id or "").strip()
            for fallback in fallback_by_original.get(original_id, []):
                translated = fallback
                if translated:
                    break
        translations.append(translated)
    return translations


def _supplier_answers_block(state: NegotiationMemory) -> str:
    originals = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind != "browser_translation_fallback"
    ]
    if not originals:
        return ""
    translations = _supplier_answer_translations(state, originals)
    rows: list[str] = []
    seen: set[str] = set()
    untranslated: set[str] = set()
    for original, translated in zip(originals, translations):
        text_key = _summary_text_key(original.raw_text)
        if not text_key or text_key == _CHAT_UI_PLACEHOLDER_TEXT_KEY:
            continue
        if text_key in seen:
            continue
        if not translated:
            untranslated.add(text_key)
            continue
        seen.add(text_key)
        rows.append(translated)
    if not rows:
        return "Перевод ответов поставщика пока не готов."
    lines = [f"— {row}" for row in rows[:8]]
    if untranslated:
        lines.append(f"Ожидают перевода: {_summary_messages_plural_ru(len(untranslated))}")
    return "\n".join(lines)


def _state_recommendation_ru(
    *,
    status: str,
    task_id: int,
    state: NegotiationMemory,
    pending: dict[str, Any] | None,
    missing_fields: Sequence[str],
    owner_topics: Sequence[str],
) -> str:
    if status == STATUS_NEEDS_MANUAL_REVIEW:
        conflict_labels = [
            _requirement_label(conflict.semantic_key).casefold()
            for conflict in state.state_conflicts
        ]
        if conflict_labels:
            joined = "», «".join(conflict_labels)
            field_word = "полю" if len(conflict_labels) == 1 else "полям"
            return (
                f"Поставщик дал противоречивые данные по {field_word} «{joined}» — "
                "сверь их с перепиской и реши следующий шаг."
            )
        return "Разбор требует твоей проверки — сверь данные выше с перепиской и реши следующий шаг."
    if status == STATUS_READY_FOR_USER_DECISION:
        return "Данных по всем вопросам достаточно — сверь цену и условия выше и реши следующий шаг."
    if status == STATUS_WAITING_SUPPLIER:
        return f"Ждём ответа поставщика — новых данных пока нет. Проверить чат ещё раз: /check {task_id}."
    if pending and _pending_suggested_reply_text(pending):
        return f"Готов черновик ответа поставщику — проверь и отправь: /reply {task_id}."
    if owner_topics:
        return "Пришли данные из раздела «Поставщик ждёт от тебя» — после этого продолжу переговоры."
    if state.buyer_response_required and state.supplier_questions:
        return (
            f"Поставщик ждёт твоего ответа на его вопрос — запусти /check {task_id}, "
            "и я подготовлю черновик ответа."
        )
    if missing_fields:
        labels = ", ".join(_requirement_label(key).casefold() for key in missing_fields[:6])
        return (
            f"Дозапроси у поставщика: {labels}. Запусти /check {task_id}, "
            "и я подготовлю черновик с этими вопросами."
        )
    return f"Запусти /check {task_id} — обновлю разбор и подскажу следующий шаг."


_STATUS_LABELS_RU = {
    "needs_more_info": "уточняем детали у поставщика",
    "waiting_supplier": "ждём ответ поставщика",
    "ready_for_user_decision": "ответ получен, нужно решение",
    "blocked_by_supplier": "поставщик отказал",
    "needs_manual_review": "нужна проверка",
}


def negotiation_status_label_ru(status: str) -> str:
    return _STATUS_LABELS_RU.get(str(status or "").strip(), str(status or ""))


_MISSING_FIELD_LABELS_RU = {
    "MOQ": "минимальный заказ",
    "material": "материал",
    "dispatch time": "срок отправки",
    "package weight/dimensions": "вес и габариты посылки",
    "packaging details": "детали упаковки",
    "shipping path": "путь доставки",
    "latest supplier reply": "последний ответ поставщика",
    "China domestic shipping cost": "стоимость доставки по Китаю",
    "Kazakhstan/international shipping cost": "стоимость доставки до Казахстана",
    "whether supplier can ship to China warehouse/freight forwarder": "отправит ли поставщик на склад/карго в Китае",
    "requested quantity": "запрошенное количество",
}


def missing_field_label_ru(field: str) -> str:
    text = _shorten(field, limit=240)
    if text.startswith("exact unit price for "):
        rest = text.removeprefix("exact unit price for ").strip()
        return f"точная цена за {rest}"
    return _MISSING_FIELD_LABELS_RU.get(text, text)


def _risk_note_lines(risk_notes: Sequence[str]) -> str:
    if not risk_notes:
        return "- Явных рисков не видно."
    return "\n".join(f"- {_shorten(note, limit=300)}" for note in risk_notes if _shorten(note, limit=300))


def _latest_pending_reply_line(pending: dict[str, Any] | None) -> str:
    return "черновик сохранён" if pending else "черновика нет"


def _latest_followup_action_lines(
    *,
    pending: dict[str, Any] | None,
    sent_followup: dict[str, Any] | None,
) -> list[str]:
    if pending:
        return [
            "Последний черновик ответа:",
            "Черновик сохранён и проверен. Посмотреть: /draft.",
            "Ещё не отправлен.",
        ]

    sent_text = _sent_followup_text(sent_followup)
    if sent_text:
        return [
            "Последнее отправленное сообщение:",
            _shorten(sent_text, limit=1200),
            "Отправлено после вашего подтверждения.",
        ]

    return [
        "Черновики и отправленные сообщения:",
        "Пока ничего нет.",
    ]


def _pending_suggested_reply(task: Any) -> dict[str, Any] | None:
    pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None))
    return validate_pending_1688_reply_suggestion(
        task=task,
        pending=pending,
        task_id=int(getattr(task, "task_id", 0) or 0),
    )


def _latest_sent_followup_action(task: Any, outgoing_rows: Sequence[Any]) -> dict[str, Any] | None:
    sent_pending = _sent_pending_suggested_reply(task)
    if sent_pending:
        return sent_pending

    for row in outgoing_rows:
        if _message_status(row) != "sent":
            continue
        if str(_message_value(row, "message_type", "") or "").lower() != "follow_up":
            continue
        text = _message_text(row)
        if text:
            return {
                "outgoing_message_text": text,
                "sent_at": _message_value(row, "sent_at"),
            }
    return None


def _sent_pending_suggested_reply(task: Any) -> dict[str, Any] | None:
    pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None))
    if not pending or pending.get("sent") is not True:
        return None
    return pending if _sent_followup_text(pending) else None


def _sent_followup_text(payload: dict[str, Any] | None) -> str:
    if not payload:
        return ""
    for key in ("outgoing_message_text", "suggested_reply_text", "message_zh", "message_ru"):
        text = _shorten(payload.get(key), limit=1200)
        if text:
            return text
    return ""


def _pending_suggested_reply_text(pending: dict[str, Any] | None) -> str:
    if not pending:
        return ""
    return _shorten(pending.get("suggested_reply_text"), limit=1200)


def _latest_outgoing_texts(task: Any, rows: Sequence[Any]) -> list[str]:
    texts: list[str] = []
    first_message = _first_message(task)
    if first_message:
        texts.append(first_message)
    for row in rows:
        text = _message_text(row)
        if text:
            texts.append(text)
    return _dedupe(texts)


def _ready_for_user_decision(known_facts: NegotiationKnownFacts) -> bool:
    has_shipping_path = bool(
        known_facts.direct_international_shipping_available is True
        or known_facts.china_warehouse_forwarder_available is True
    )
    has_shipping_cost = bool(
        known_facts.kazakhstan_international_shipping_cost
        or known_facts.china_domestic_shipping_cost
    )
    return bool(
        known_facts.exact_unit_price
        and has_shipping_path
        and has_shipping_cost
        and known_facts.shipping_time_dispatch_time
        and known_facts.package_weight
        and known_facts.package_dimensions
    )


def _direct_international_shipping_refused(text: str) -> bool:
    normalized = _compact_text(text)
    markers = (
        "ж€‘д»¬жІЎжњ‰з›ґжЋҐеЏ‘е›Ѕе¤–зљ„",
        "没有直接发国外",
        "沒有直接發國外",
        "不直接发国外",
        "不能直接发国外",
        "不发国外",
        "不能发国外",
        "不能发到国外",
        "do not ship directly abroad",
        "don't ship directly abroad",
        "no direct overseas",
        "cannot ship directly overseas",
        "we do not ship abroad directly",
    )
    return any(_compact_text(marker) in normalized for marker in markers)


def _direct_international_shipping_available(
    text: str,
    *,
    direct_refused: bool,
    facts: dict[str, Any],
) -> bool | None:
    direct = facts.get("direct_international_shipping_available")
    if isinstance(direct, bool):
        return False if direct_refused else direct
    if direct_refused:
        return False
    normalized = _compact_text(text)
    positive_markers = (
        "可以发国外",
        "可以发到国外",
        "可以发哈萨克斯坦",
        "can ship abroad",
        "can ship to kazakhstan",
        "direct shipping available",
    )
    if any(_compact_text(marker) in normalized for marker in positive_markers):
        return True
    return None


def _china_warehouse_forwarder_available(text: str) -> bool | None:
    normalized = _compact_text(text)
    positive_markers = (
        "可以发到国内仓库",
        "可以发国内仓库",
        "可以发货代",
        "可以发转运仓",
        "can ship to china warehouse",
        "can ship to domestic warehouse",
        "can ship to freight forwarder",
    )
    negative_markers = (
        "不能发到国内仓库",
        "不能发国内仓库",
        "不能发货代",
        "不能发转运仓",
        "cannot ship to china warehouse",
        "cannot ship to freight forwarder",
    )
    if any(_compact_text(marker) in normalized for marker in negative_markers):
        return False
    if any(_compact_text(marker) in normalized for marker in positive_markers):
        return True
    return None


def _china_warehouse_forwarder_refused(text: str) -> bool:
    return _china_warehouse_forwarder_available(text) is False


def _supplier_cannot_answer(text: str) -> bool:
    normalized = _compact_text(text)
    markers = (
        "ж€‘дёЌзџҐйЃ“е“Ћ",
        "不知道",
        "不清楚",
        "不能回答",
        "无法回答",
        "i do not know",
        "i don't know",
        "cannot answer",
    )
    return any(_compact_text(marker) in normalized for marker in markers)


def _extract_unit_price(text: str) -> str | None:
    patterns = (
        r"(?:unit\s*price|price|单价|單價|价格|價錢|价钱)[^\d￥¥]{0,20}([￥¥]?\s*\d+(?:\.\d+)?\s*(?:rmb|yuan|元)?)",
        r"([￥¥]\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:rmb|yuan|元))\s*(?:/|per|每|一个|件|pcs?)",
    )
    return _first_regex(text, patterns)


def _extract_total_price(text: str) -> str | None:
    return _first_regex(text, (r"(?:total|合计|总价|總價)[^\d￥¥]{0,20}([￥¥]?\s*\d+(?:\.\d+)?\s*(?:rmb|yuan|元)?)",))


def _extract_moq(text: str) -> str | None:
    return _first_regex(text, (r"(?:moq|起订|起訂|最低起订)[^\d]{0,20}(\d{1,7}\s*(?:pcs|pieces|个|件)?)",))


def _extract_domestic_shipping_cost(text: str) -> str | None:
    return _first_regex(
        text,
        (
            r"(?:国内运费|国内物流|domestic\s+shipping|china\s+shipping)[^\d￥¥]{0,30}([￥¥]?\s*\d+(?:\.\d+)?\s*(?:rmb|yuan|元)?)",
        ),
    )


def _extract_kazakhstan_shipping_cost(text: str) -> str | None:
    return _first_regex(
        text,
        (
            r"(?:哈萨克斯坦|kazakhstan|国外|international)[^\d￥¥]{0,40}(?:运费|shipping|freight)[^\d￥¥]{0,20}([￥¥]?\s*\d+(?:\.\d+)?\s*(?:rmb|yuan|元)?)",
            r"(?:shipping|freight)[^\d￥¥]{0,30}(?:哈萨克斯坦|kazakhstan|international)[^\d￥¥]{0,20}([￥¥]?\s*\d+(?:\.\d+)?\s*(?:rmb|yuan|元)?)",
        ),
    )


def _extract_dispatch_time(text: str) -> str | None:
    return _first_regex(
        text,
        (
            r"(?:dispatch|ship(?:ping)?\s*time|lead\s*time|发货时间|发货|出货|生产时间)[^\d]{0,20}(\d{1,3}\s*(?:days?|天|日|working days?))",
        ),
    )


def _extract_weight(text: str) -> str | None:
    return _first_regex(text, (r"(\d+(?:\.\d+)?\s*(?:kg|kgs|公斤|千克|кг))",))


def _extract_dimensions(text: str) -> str | None:
    return _first_regex(text, (r"(\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?\s*(?:cm|厘米|mm|毫米)?)",))


def _first_regex(text: str, patterns: Sequence[str]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text or "", flags=re.IGNORECASE)
        if match:
            return _shorten(match.group(1), limit=120)
    return None


def _first_text_value(*values: Any) -> str | None:
    for value in values:
        text = _fact_text(value, default="")
        if text:
            return text
    return None


def _compact_text(value: Any) -> str:
    text = str(value or "").casefold()
    text = re.sub(r"\s+", "", text)
    return text


def _task_text_requests(task: Any, markers: Sequence[str]) -> bool:
    text = "\n".join(
        str(value or "")
        for value in (
            getattr(task, "conditions", None),
            getattr(task, "sent_message_ru", None),
            getattr(task, "sent_message_zh", None),
        )
    ).casefold()
    compact = _compact_text(text)
    return any(marker.casefold() in text or _compact_text(marker) in compact for marker in markers)


def _direct_refusal_supplier_quote(supplier_messages: Sequence[str]) -> str:
    for message in supplier_messages:
        if _direct_international_shipping_refused(message):
            return _shorten(message, limit=240)
    return ""


def _supplier_text(task: Any) -> str:
    for attr in ("supplier_name", "seller_name", "shop_name"):
        value = sanitize_text(getattr(task, attr, None), max_length=200)
        if value:
            return supplier_display_name(value)

    chat_url = str(getattr(task, "supplier_chat_url", None) or "")
    params = parse_qs(urlparse(chat_url).query)
    for key in ("targetLoginId", "loginId", "sellerLoginId", "touid"):
        values = params.get(key)
        if values:
            value = sanitize_text(unquote(values[0]), max_length=200)
            if value:
                return supplier_display_name(value)

    return _shorten(getattr(task, "supplier_url", None) or chat_url or "unknown", limit=100) or "unknown"


def _offer_id_for_task(task: Any) -> str:
    for value in (
        getattr(task, "product_url", None),
        getattr(task, "supplier_url", None),
        getattr(task, "supplier_chat_url", None),
    ):
        offer_id = _offer_id_from_url(str(value or ""))
        if offer_id:
            return offer_id
    return "unknown"


def _offer_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        return path_match.group(1)
    query_match = re.search(r"(?:offerId|offer_id|itemId|item_id|id)=(\d+)", parsed.query)
    return query_match.group(1) if query_match else None


def _original_request_text(task: Any) -> str:
    return _shorten(
        getattr(task, "conditions", None) or getattr(task, "sent_message_ru", None) or "",
        limit=900,
    )


def _format_missing_check_context(*, task: Any, task_id: int, sent_followups: Sequence[Any]) -> str:
    lines = [
        f"Task ID: {task_id}",
        f"Status: {_status_text(getattr(task, 'status', 'unknown'))}",
        "",
        f"Product: {_shorten(_product_url(task), limit=120)}",
        f"Chat saved: {'yes' if getattr(task, 'supplier_chat_url', None) else 'no'}",
        "",
        f"No supplier reply context saved yet. Run /negotiation_check {task_id} first.",
    ]
    if not sent_followups:
        lines.extend(
            [
                "",
                (
                    "No follow-up sent yet. You can prepare a draft with "
                    f"/negotiation_reply {task_id} <instruction>."
                ),
            ]
        )
    else:
        latest = _latest_sent_followup(sent_followups)
        lines.extend(["", "Follow-up sent:", _shorten(_message_text(latest), limit=700)])
    lines.extend(["", "No browser opened. No message was sent."])
    return _fit_telegram("\n".join(lines))


def _format_full_summary(
    *,
    task: Any,
    task_id: int,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
    followup_messages: Sequence[Any],
    sent_followups: Sequence[Any],
    current_context_followup_sent: bool,
) -> str:
    facts = _facts_from_context(check_context)
    missing_info = _missing_info_from_context_or_facts(
        check_context=check_context,
        facts=facts,
        supplier_messages=supplier_messages,
        task=task,
    )
    ai_recommendation = _recommendation_text(
        task_id=task_id,
        check_context=check_context,
        current_context_followup_sent=current_context_followup_sent,
    )
    followup_text = _followup_sent_text(
        task_id=task_id,
        sent_followups=sent_followups,
    )
    guard_text = _current_context_guard_text(
        task_id=task_id,
        current_context_followup_sent=current_context_followup_sent,
        followup_messages=followup_messages,
    )

    blocks = [
        f"Task ID: {task_id}",
        f"Status: {_status_text(getattr(task, 'status', 'unknown'))}",
        "",
        f"Product: {_shorten(_product_url(task), limit=120)}",
        f"Chat saved: {'yes' if getattr(task, 'supplier_chat_url', None) else 'no'}",
        "",
        "First message:",
        _shorten(_first_message(task), limit=700) or "not saved",
        "",
        "Supplier replies:",
        _bullet_list(supplier_messages, empty="none saved", limit=8),
        "",
        "Extracted facts:",
        _fact_lines(facts),
        "",
        "Follow-up sent:",
        followup_text,
        "",
        "Missing info:",
        _bullet_list(missing_info, empty="none", limit=10),
        "",
        "AI recommendation:",
        ai_recommendation,
        "",
        guard_text,
        "",
        "Next safe commands:",
        f"* /negotiation_check {task_id}",
        f"* /negotiation_reply {task_id} <instruction>",
        _send_command_hint(task_id, current_context_followup_sent=current_context_followup_sent),
        "",
        "No browser opened. No message was sent.",
    ]
    return _fit_telegram("\n".join(part for part in blocks if part is not None))


def _fact_lines(facts: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"* Price: {_price_text(facts)}",
            f"* MOQ: {_fact_text(facts.get('moq'))}",
            f"* Packaging: {_fact_text(facts.get('packaging'))}",
            f"* Weight: {_fact_text(facts.get('weight'))}",
            f"* Discount: {_fact_text(facts.get('discount'))}",
            f"* Shipping: {_fact_text(facts.get('shipping'))}",
            f"* Production time: {_fact_text(facts.get('production_time'))}",
        ]
    )


def _followup_sent_text(*, task_id: int, sent_followups: Sequence[Any]) -> str:
    latest = _latest_sent_followup(sent_followups)
    if latest is None:
        return (
            "Пока ничего не отправлял. Подготовить сообщение: "
            f"/negotiation_reply {task_id} <инструкция>."
        )
    return _shorten(_message_text(latest), limit=900) or "отправленное сообщение есть, но текст пуст"


def _current_context_guard_text(
    *,
    task_id: int,
    current_context_followup_sent: bool,
    followup_messages: Sequence[Any],
) -> str:
    if current_context_followup_sent:
        return (
            "На текущий ответ поставщика уже отправлено сообщение. "
            "Дождитесь ответа, прежде чем писать снова."
        )
    if any(_message_status(message) == "sent" for message in followup_messages):
        return "Для последнего сохранённого ответа поставщика отправленных сообщений нет."
    return "Пока ничего не отправлял."


def _send_command_hint(task_id: int, *, current_context_followup_sent: bool) -> str:
    if current_context_followup_sent:
        return f"* /negotiation_reply {task_id} <инструкция> --send — только после нового ответа поставщика"
    return f"* /negotiation_reply {task_id} <инструкция> --send — когда будете готовы отправить"


def _recommendation_text(
    *,
    task_id: int,
    check_context: dict[str, Any],
    current_context_followup_sent: bool,
) -> str:
    if current_context_followup_sent:
        return f"Wait for supplier reply, then run:\n/negotiation_check {task_id}"
    recommendation = _context_value(check_context, "recommended_next_step_ru")
    return _shorten(recommendation, limit=700) or (
        "Review the saved supplier reply, then prepare a safe draft with "
        f"/negotiation_reply {task_id} <instruction>."
    )


def _facts_from_context(check_context: dict[str, Any]) -> dict[str, Any]:
    facts = _context_value(check_context, "extracted_facts")
    if isinstance(facts, dict):
        return dict(facts)
    return {}


def _missing_info_from_context_or_facts(
    *,
    check_context: dict[str, Any],
    facts: dict[str, Any],
    supplier_messages: Sequence[str],
    task: Any,
) -> list[str]:
    saved = _coerce_string_list(_context_value(check_context, "missing_info"))
    if saved:
        return saved

    quantity = _extract_quantity(getattr(task, "conditions", None)) or "100"
    combined = "\n".join(supplier_messages)
    missing: list[str] = []
    if not _has_value(facts.get("price")):
        missing.append(f"exact price for {quantity} pcs")
    numbers = _extract_number_group(combined)
    if numbers:
        missing.append(f"meaning of {'/'.join(numbers)}")
    packaging = _fact_text(facts.get("packaging"), default="")
    if packaging:
        count = _extract_first_number(packaging)
        if count:
            missing.append(f"whether {packaging} means {count} pcs per carton")
        else:
            missing.append(f"meaning of {packaging}")
    else:
        missing.append("packaging details")
    weight = _fact_text(facts.get("weight"), default="")
    if weight:
        missing.append(f"whether {weight} is gross weight per carton or per {quantity} pcs")
    else:
        missing.append("weight")
    if not _has_value(facts.get("moq")):
        missing.append("MOQ")
    if not _has_value(facts.get("shipping")) and not _has_value(facts.get("production_time")):
        missing.append("shipping/production time")
    return _dedupe(missing)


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
        value = item.get("text") if isinstance(item, dict) else item
        text = sanitize_text(value, max_length=1000)
        if text:
            texts.append(text)
    return texts


def _current_context_followup_sent(
    *,
    task: Any,
    check_context: dict[str, Any],
    supplier_messages: Sequence[str],
    check_context_exists: bool,
    sent_followups: Sequence[Any],
) -> bool:
    if not sent_followups:
        return False
    if not check_context_exists:
        return True

    current_context_hash = _context_hash(
        task=task,
        check_context=check_context,
        supplier_messages=supplier_messages,
        has_check_context=True,
    )
    current_check_at = _check_context_at(task, check_context)
    for message in sent_followups:
        if _message_value(message, "context_hash") == current_context_hash:
            return True
        message_check_at = _datetime_from_value(_message_value(message, "check_context_at"))
        if current_check_at is not None and message_check_at is not None and message_check_at == current_check_at:
            return True
        sent_at = _datetime_from_value(_message_value(message, "sent_at"))
        if current_check_at is not None and sent_at is not None and sent_at >= current_check_at:
            return True
    return False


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
    return _datetime_from_value(value)


def _sent_followup_messages(messages: Sequence[Any]) -> list[Any]:
    return [message for message in messages if _message_status(message) == "sent"]


def _latest_sent_followup(messages: Sequence[Any]) -> Any | None:
    for message in messages:
        if _message_status(message) == "sent":
            return message
    return messages[0] if messages else None


def _message_status(message: Any) -> str:
    return str(_message_value(message, "status", "") or "").lower()


def _message_text(message: Any | None) -> str:
    if message is None:
        return ""
    return (
        _shorten(_message_value(message, "message_zh"), limit=900)
        or _shorten(_message_value(message, "message_ru"), limit=900)
        or _shorten(_message_value(message, "instruction"), limit=900)
    )


def _message_value(message: Any, key: str, default: Any = None) -> Any:
    if isinstance(message, dict):
        return message.get(key, default)
    return getattr(message, key, default)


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


def _first_message(task: Any) -> str:
    return (
        _shorten(getattr(task, "sent_message_zh", None), limit=700)
        or _shorten(getattr(task, "sent_message_ru", None), limit=700)
        or _shorten(getattr(task, "conditions", None), limit=700)
    )


def _product_url(task: Any) -> str:
    return str(getattr(task, "product_url", None) or getattr(task, "supplier_url", "") or "")


def _price_text(facts: dict[str, Any]) -> str:
    price = facts.get("price")
    if not _has_value(price):
        return "неизвестна"
    currency = facts.get("currency")
    if _has_value(currency):
        return f"{_fact_text(price)} {_fact_text(currency)}"
    return _fact_text(price)


def _fact_text(value: Any, default: str = "не указано") -> str:
    if not _has_value(value):
        return default
    if isinstance(value, (list, tuple, set)):
        parts = [_shorten(item, limit=120) for item in value]
        return ", ".join(part for part in parts if part) or default
    if isinstance(value, dict):
        try:
            return _shorten(json.dumps(value, ensure_ascii=False, sort_keys=True), limit=240) or default
        except TypeError:
            return _shorten(value, limit=240) or default
    return _shorten(value, limit=240) or default


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    if isinstance(value, (list, tuple, set, dict)) and not value:
        return False
    return True


def _bullet_list(values: Sequence[Any], *, empty: str, limit: int) -> str:
    rendered = []
    for value in values[:limit]:
        text = _shorten(value, limit=350)
        if text:
            rendered.append(f"* {text}")
    return "\n".join(rendered) if rendered else empty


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


def _coerce_string_list(value: Any) -> list[str]:
    values = _coerce_json_list(value)
    if not values and isinstance(value, (tuple, set)):
        values = list(value)
    rendered: list[str] = []
    for item in values:
        text = _shorten(item.get("text") if isinstance(item, dict) else item, limit=250)
        if text:
            rendered.append(text)
    return rendered


def _datetime_from_value(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _status_text(status: Any) -> str:
    return str(getattr(status, "value", status) or "unknown")


def _shorten(value: Any, *, limit: int) -> str:
    text = sanitize_text(value, max_length=None) or ""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _fit_telegram(text: str, *, limit: int = 3900) -> str:
    if len(text) <= limit:
        return text
    note = "\n\nSummary truncated for Telegram. Key facts are shown above."
    return text[: max(0, limit - len(note))].rstrip() + note


def _extract_quantity(text: Any) -> str | None:
    value = str(text or "")
    patterns = (
        r"(\d{1,7})\s*(?:pcs|pieces|piece|шт|штук|штуки|个|件)",
        r"(?:за|на|for|订购)\s*(\d{1,7})",
    )
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _extract_number_group(text: str) -> list[str]:
    match = re.search(r"(?<!\d)(\d{1,5}\s*(?:[,，、/]\s*\d{1,5}){2,})(?!\d)", text or "")
    if not match:
        return []
    return [part.strip() for part in re.split(r"\s*[,，、/]\s*", match.group(1)) if part.strip()]


def _extract_first_number(text: str) -> str | None:
    match = re.search(r"\d{1,6}", text or "")
    return match.group(0) if match else None


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _log_summary_state(
    *,
    check_context_exists: bool,
    supplier_messages_count: int,
    followup_messages_count: int,
) -> None:
    _log("[NEGOTIATION_SUMMARY] check_context_exists=%s", str(check_context_exists).lower())
    _log("[NEGOTIATION_SUMMARY] supplier_messages_count=%s", supplier_messages_count)
    _log("[NEGOTIATION_SUMMARY] followup_messages_count=%s", followup_messages_count)
    _log("[NEGOTIATION_SUMMARY] browser_opened=false")
    _log("[NEGOTIATION_SUMMARY] message_sent=false")


def _log(message: str, *args: object) -> None:
    rendered = message % args if args else message
    logger.info(rendered)
    print(rendered, flush=True)


negotiation_summary_service = NegotiationSummaryService()
