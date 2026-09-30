"""Structured, merge-safe memory for one 1688 negotiation task."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


NEGOTIATION_FACT_FIELDS = (
    "unit_price",
    "total_price",
    "currency",
    "quantity_context",
    "payment_terms",
    "trade_terms",
    "lead_time",
    "unit_weight",
    "direct_kazakhstan_shipping",
    "china_forwarder_shipping",
    "domestic_shipping_cost",
    "international_shipping_cost",
    "box_dimensions",
    "pieces_per_box",
    "carton_weight",
    "material",
    "customization_available",
)
HIGH_CONFIDENCE_THRESHOLD = 0.7
CANONICAL_NEGOTIATION_SCHEMA_VERSION = 2

NEGOTIATION_ACTORS = {"buyer", "supplier", "system"}
OBSERVATION_VALIDITIES = {"active", "superseded", "invalidated"}
REQUIREMENT_ORIGINS = {
    "original_buyer_requirement",
    "sent_buyer_question",
    "product_metadata",
    "internal_default",
}
REQUIREMENT_STATUSES = {
    "not_asked",
    "unresolved",
    "partially_answered",
    "confirmed",
    "contradicted",
    "waived",
    "not_applicable",
}


@dataclass(frozen=True, slots=True)
class NegotiationEvidence:
    value: Any
    source: str | None = None
    text: str | None = None
    confidence: float | None = None
    observed_at: datetime | None = None

    @classmethod
    def from_value(cls, value: Any, *, fallback_value: Any = None) -> "NegotiationEvidence":
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            return cls(
                value=_normalize_fact_value(value.get("value", fallback_value)),
                source=_optional_text(value.get("source")),
                text=_optional_text(value.get("text") or value.get("message_text")),
                confidence=_optional_confidence(value.get("confidence")),
                observed_at=_optional_datetime(value.get("observed_at") or value.get("timestamp")),
            )
        return cls(value=_normalize_fact_value(fallback_value), text=_optional_text(value))

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": _json_safe(self.value),
            "source": self.source,
            "text": self.text,
            "confidence": self.confidence,
            "observed_at": _datetime_text(self.observed_at),
        }


@dataclass(frozen=True, slots=True)
class NegotiationConflict:
    kept_value: Any
    conflicting_value: Any
    kept_confidence: float
    conflicting_confidence: float
    detected_at: datetime | None = None

    @classmethod
    def from_value(cls, value: Any) -> "NegotiationConflict | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        kept_value = _normalize_fact_value(value.get("kept_value", value.get("existing_value")))
        conflicting_value = _normalize_fact_value(value.get("conflicting_value", value.get("incoming_value")))
        if not _has_value(kept_value) or not _has_value(conflicting_value):
            return None
        return cls(
            kept_value=kept_value,
            conflicting_value=conflicting_value,
            kept_confidence=_confidence(value.get("kept_confidence", value.get("existing_confidence"))),
            conflicting_confidence=_confidence(
                value.get("conflicting_confidence", value.get("incoming_confidence"))
            ),
            detected_at=_optional_datetime(value.get("detected_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kept_value": _json_safe(self.kept_value),
            "conflicting_value": _json_safe(self.conflicting_value),
            "kept_confidence": self.kept_confidence,
            "conflicting_confidence": self.conflicting_confidence,
            "detected_at": _datetime_text(self.detected_at),
        }


@dataclass(frozen=True, slots=True)
class NegotiationObservation:
    observation_id: str
    actor: str
    origin: str
    raw_text: str
    normalized_text: str
    translation_ru: str | None = None
    translation_source: str | None = None
    translation_status: str | None = None
    observed_at: datetime | None = None
    order: int | None = None
    source_kind: str | None = None
    source_scope: str | None = None
    source_trust: str = "legacy_unverified"
    source_message_hash: str | None = None
    source_snapshot_id: str | None = None
    translation_for_observation_id: str | None = None
    validity: str = "active"
    invalidated_reason: str | None = None
    invalidated_by_snapshot_id: str | None = None

    @classmethod
    def from_value(cls, value: Any) -> "NegotiationObservation | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        observation_id = _optional_text(value.get("observation_id") or value.get("id") or value.get("hash"))
        raw_text = _optional_text(value.get("raw_text") or value.get("text"))
        if not observation_id or not raw_text:
            return None
        actor = _optional_text(value.get("actor")) or "system"
        if actor not in NEGOTIATION_ACTORS:
            actor = "system"
        validity = _optional_text(value.get("validity")) or "active"
        if validity not in OBSERVATION_VALIDITIES:
            validity = "active"
        return cls(
            observation_id=observation_id,
            actor=actor,
            origin=_optional_text(value.get("origin")) or "unknown",
            raw_text=raw_text,
            normalized_text=(
                _optional_text(value.get("normalized_text"))
                or " ".join(raw_text.split())
            ),
            translation_ru=_optional_text(value.get("translation_ru")),
            translation_source=_optional_text(value.get("translation_source")),
            translation_status=_optional_text(value.get("translation_status")),
            observed_at=_optional_datetime(value.get("observed_at") or value.get("timestamp")),
            order=_optional_int(value.get("order")),
            source_kind=_optional_text(value.get("source_kind")),
            source_scope=_optional_text(value.get("source_scope")),
            source_trust=_optional_text(value.get("source_trust")) or "legacy_unverified",
            source_message_hash=_optional_text(value.get("source_message_hash")),
            source_snapshot_id=_optional_text(value.get("source_snapshot_id")),
            translation_for_observation_id=_optional_text(
                value.get("translation_for_observation_id")
            ),
            validity=validity,
            invalidated_reason=_optional_text(value.get("invalidated_reason")),
            invalidated_by_snapshot_id=_optional_text(
                value.get("invalidated_by_snapshot_id")
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.observation_id,
            "hash": self.observation_id,
            "actor": self.actor,
            "origin": self.origin,
            "raw_text": self.raw_text,
            "normalized_text": self.normalized_text,
            "translation_ru": self.translation_ru,
            "translation_source": self.translation_source,
            "translation_status": self.translation_status,
            "observed_at": _datetime_text(self.observed_at),
            "order": self.order,
            "source_kind": self.source_kind,
            "source_scope": self.source_scope,
            "source_trust": self.source_trust,
            "source_message_hash": self.source_message_hash,
            "source_snapshot_id": self.source_snapshot_id,
            "translation_for_observation_id": self.translation_for_observation_id,
            "validity": self.validity,
            "invalidated_reason": self.invalidated_reason,
            "invalidated_by_snapshot_id": self.invalidated_by_snapshot_id,
        }


@dataclass(frozen=True, slots=True)
class SupplierQuestion:
    """A supplier-authored question linked to its canonical observation."""

    observation_id: str
    raw_text: str
    translation_ru: str | None = None

    @classmethod
    def from_value(cls, value: Any) -> "SupplierQuestion | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        observation_id = _optional_text(value.get("observation_id") or value.get("evidence_id"))
        raw_text = _optional_text(value.get("raw_text") or value.get("text"))
        if not observation_id or not raw_text:
            return None
        return cls(
            observation_id=observation_id,
            raw_text=raw_text,
            translation_ru=_optional_text(value.get("translation_ru")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "raw_text": self.raw_text,
            "translation_ru": self.translation_ru,
        }


@dataclass(frozen=True, slots=True)
class NegotiationRequirement:
    requirement_id: str
    semantic_key: str
    origin: str
    relevant: bool
    asked_to_supplier: bool
    status: str
    evidence_ids: tuple[str, ...] = ()

    @classmethod
    def from_value(cls, value: Any) -> "NegotiationRequirement | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        semantic_key = _optional_text(value.get("semantic_key") or value.get("field"))
        origin = _optional_text(value.get("origin"))
        if not semantic_key or origin not in REQUIREMENT_ORIGINS:
            return None
        requirement_id = _optional_text(value.get("requirement_id") or value.get("id"))
        if not requirement_id:
            requirement_id = f"requirement:{origin}:{semantic_key}"
        status = _optional_text(value.get("status")) or "unresolved"
        if status not in REQUIREMENT_STATUSES:
            status = "unresolved"
        return cls(
            requirement_id=requirement_id,
            semantic_key=semantic_key,
            origin=origin,
            relevant=bool(value.get("relevant", True)),
            asked_to_supplier=bool(value.get("asked_to_supplier", False)),
            status=status,
            evidence_ids=tuple(_parse_string_sequence(value.get("evidence_ids"))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.requirement_id,
            "semantic_key": self.semantic_key,
            "origin": self.origin,
            "relevant": self.relevant,
            "asked_to_supplier": self.asked_to_supplier,
            "status": self.status,
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass(frozen=True, slots=True)
class SupplierFact:
    semantic_key: str
    normalized_value: Any
    raw_value: Any
    status: str
    evidence_ids: tuple[str, ...]

    @classmethod
    def from_value(cls, value: Any) -> "SupplierFact | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        semantic_key = _optional_text(value.get("semantic_key") or value.get("field"))
        if not semantic_key:
            return None
        evidence_ids = tuple(_parse_string_sequence(value.get("evidence_ids")))
        if not evidence_ids:
            return None
        return cls(
            semantic_key=semantic_key,
            normalized_value=_normalize_fact_value(value.get("normalized_value", value.get("value"))),
            raw_value=_normalize_fact_value(value.get("raw_value")),
            status=_optional_text(value.get("status")) or "confirmed",
            evidence_ids=evidence_ids,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_key": self.semantic_key,
            "normalized_value": _json_safe(self.normalized_value),
            "raw_value": _json_safe(self.raw_value),
            "status": self.status,
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass(frozen=True, slots=True)
class NegotiationStateConflict:
    semantic_key: str
    existing_value: Any
    incoming_value: Any
    evidence_ids: tuple[str, ...]

    @classmethod
    def from_value(cls, value: Any) -> "NegotiationStateConflict | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        semantic_key = _optional_text(value.get("semantic_key") or value.get("field"))
        if not semantic_key:
            return None
        existing_value = (
            value.get("existing_value")
            if "existing_value" in value
            else value.get("kept_value")
        )
        incoming_value = (
            value.get("incoming_value")
            if "incoming_value" in value
            else value.get("conflicting_value")
        )
        return cls(
            semantic_key=semantic_key,
            existing_value=_normalize_fact_value(existing_value),
            incoming_value=_normalize_fact_value(incoming_value),
            evidence_ids=tuple(_parse_string_sequence(value.get("evidence_ids"))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_key": self.semantic_key,
            "existing_value": _json_safe(self.existing_value),
            "incoming_value": _json_safe(self.incoming_value),
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass(frozen=True, slots=True)
class PendingNegotiationDraft:
    russian: str
    chinese: str
    addresses_requirement_ids: tuple[str, ...]
    based_on_state_revision: int

    @classmethod
    def from_value(cls, value: Any) -> "PendingNegotiationDraft | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        russian = _optional_text(value.get("russian")) or ""
        chinese = _optional_text(value.get("chinese")) or ""
        if not russian and not chinese:
            return None
        return cls(
            russian=russian,
            chinese=chinese,
            addresses_requirement_ids=tuple(
                _parse_string_sequence(value.get("addresses_requirement_ids"))
            ),
            based_on_state_revision=_optional_int(value.get("based_on_state_revision")) or 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "russian": self.russian,
            "chinese": self.chinese,
            "addresses_requirement_ids": list(self.addresses_requirement_ids),
            "based_on_state_revision": self.based_on_state_revision,
        }


@dataclass(slots=True)
class NegotiationMemory:
    """Known facts plus per-field confidence, evidence, and unresolved conflicts."""

    schema_version: int = 1
    task_id: int | None = None
    revision: int = 0
    observations: list[NegotiationObservation] = field(default_factory=list)
    supplier_questions: list[SupplierQuestion] = field(default_factory=list)
    buyer_response_required: bool = False
    requirements: list[NegotiationRequirement] = field(default_factory=list)
    supplier_facts: list[SupplierFact] = field(default_factory=list)
    state_conflicts: list[NegotiationStateConflict] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    negotiation_status: str | None = None
    recommendation: str | None = None
    recommendation_reason: str | None = None
    pending_draft: PendingNegotiationDraft | None = None
    unit_price: Any = None
    total_price: Any = None
    currency: Any = None
    quantity_context: Any = None
    payment_terms: Any = None
    trade_terms: Any = None
    lead_time: Any = None
    unit_weight: Any = None
    direct_kazakhstan_shipping: Any = None
    china_forwarder_shipping: Any = None
    domestic_shipping_cost: Any = None
    international_shipping_cost: Any = None
    box_dimensions: Any = None
    pieces_per_box: Any = None
    carton_weight: Any = None
    material: Any = None
    customization_available: Any = None
    unanswered_fields: list[str] = field(default_factory=list)
    evidence: dict[str, list[NegotiationEvidence]] = field(default_factory=dict)
    confidence: dict[str, float] = field(default_factory=dict)
    updated_at: datetime | None = None
    conflicts: dict[str, list[NegotiationConflict]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "NegotiationMemory":
        payload = value or {}
        facts = {name: _normalize_fact_value(payload.get(name)) for name in NEGOTIATION_FACT_FIELDS}
        return cls(
            schema_version=_optional_int(payload.get("schema_version")) or 1,
            task_id=_optional_int(payload.get("task_id")),
            revision=_optional_int(payload.get("revision")) or 0,
            observations=_parse_model_sequence(payload.get("observations"), NegotiationObservation.from_value),
            supplier_questions=_parse_model_sequence(
                payload.get("supplier_questions"), SupplierQuestion.from_value
            ),
            buyer_response_required=bool(payload.get("buyer_response_required", False)),
            requirements=_parse_model_sequence(payload.get("requirements"), NegotiationRequirement.from_value),
            supplier_facts=_parse_model_sequence(payload.get("supplier_facts"), SupplierFact.from_value),
            state_conflicts=_parse_model_sequence(
                payload.get("state_conflicts"), NegotiationStateConflict.from_value
            ),
            risks=_parse_string_sequence(payload.get("risks")),
            negotiation_status=_optional_text(payload.get("negotiation_status")),
            recommendation=_optional_text(payload.get("recommendation")),
            recommendation_reason=_optional_text(payload.get("recommendation_reason")),
            pending_draft=PendingNegotiationDraft.from_value(payload.get("pending_draft")),
            **facts,
            unanswered_fields=_parse_unanswered_fields(payload.get("unanswered_fields")),
            evidence=_parse_evidence(payload.get("evidence"), facts=facts),
            confidence=_parse_confidence(payload.get("confidence"), facts=facts),
            updated_at=_optional_datetime(payload.get("updated_at")),
            conflicts=_parse_conflicts(payload.get("conflicts")),
        )

    def to_dict(self) -> dict[str, Any]:
        payload = {name: _json_safe(getattr(self, name)) for name in NEGOTIATION_FACT_FIELDS}
        payload.update(
            {
                "schema_version": self.schema_version,
                "task_id": self.task_id,
                "revision": self.revision,
                "observations": [entry.to_dict() for entry in self.observations],
                "supplier_questions": [entry.to_dict() for entry in self.supplier_questions],
                "buyer_response_required": self.buyer_response_required,
                "requirements": [entry.to_dict() for entry in self.requirements],
                "supplier_facts": [entry.to_dict() for entry in self.supplier_facts],
                "state_conflicts": [entry.to_dict() for entry in self.state_conflicts],
                "risks": list(self.risks),
                "negotiation_status": self.negotiation_status,
                "recommendation": self.recommendation,
                "recommendation_reason": self.recommendation_reason,
                "pending_draft": self.pending_draft.to_dict() if self.pending_draft is not None else None,
                "unanswered_fields": list(self.unanswered_fields),
                "evidence": {
                    name: [entry.to_dict() for entry in self.evidence.get(name, [])]
                    for name in NEGOTIATION_FACT_FIELDS
                    if self.evidence.get(name)
                },
                "confidence": {
                    name: _confidence(self.confidence[name])
                    for name in NEGOTIATION_FACT_FIELDS
                    if name in self.confidence
                },
                "updated_at": _datetime_text(self.updated_at),
                "conflicts": {
                    name: [entry.to_dict() for entry in self.conflicts.get(name, [])]
                    for name in NEGOTIATION_FACT_FIELDS
                    if self.conflicts.get(name)
                },
            }
        )
        return payload

    def merge(
        self,
        incoming: "NegotiationMemory",
        *,
        merged_at: datetime | None = None,
        high_confidence_threshold: float = HIGH_CONFIDENCE_THRESHOLD,
    ) -> "NegotiationMemory":
        result_values = {name: getattr(self, name) for name in NEGOTIATION_FACT_FIELDS}
        result_confidence = {
            name: _confidence(value)
            for name, value in self.confidence.items()
            if name in NEGOTIATION_FACT_FIELDS
        }
        result_evidence = _copy_evidence(self.evidence)
        result_conflicts = _copy_conflicts(self.conflicts)
        changed = _merge_evidence(result_evidence, incoming.evidence)
        changed = _merge_conflicts(result_conflicts, incoming.conflicts) or changed

        merge_time = _merge_timestamp(self.updated_at, incoming.updated_at, merged_at)
        for name in NEGOTIATION_FACT_FIELDS:
            existing_value = result_values[name]
            incoming_value = getattr(incoming, name)
            if not _has_value(incoming_value):
                continue

            incoming_confidence = _fact_confidence(incoming, name)
            existing_confidence = _fact_confidence(self, name)
            if not _has_value(existing_value):
                changed = _ensure_evidence(
                    result_evidence,
                    name=name,
                    value=incoming_value,
                    confidence=incoming_confidence,
                    observed_at=incoming.updated_at,
                ) or changed
                if incoming_confidence >= high_confidence_threshold:
                    result_values[name] = incoming_value
                    result_confidence[name] = incoming_confidence
                    changed = True
                continue

            if _values_equal(existing_value, incoming_value):
                next_confidence = max(existing_confidence, incoming_confidence)
                if next_confidence != existing_confidence:
                    result_confidence[name] = next_confidence
                    changed = True
                continue

            changed = _ensure_evidence(
                result_evidence,
                name=name,
                value=existing_value,
                confidence=existing_confidence,
                observed_at=self.updated_at,
            ) or changed
            changed = _ensure_evidence(
                result_evidence,
                name=name,
                value=incoming_value,
                confidence=incoming_confidence,
                observed_at=incoming.updated_at,
            ) or changed
            conflict = NegotiationConflict(
                kept_value=existing_value,
                conflicting_value=incoming_value,
                kept_confidence=existing_confidence,
                conflicting_confidence=incoming_confidence,
                detected_at=merge_time,
            )
            changed = _append_conflict(result_conflicts, name=name, conflict=conflict) or changed

        unanswered_fields = _dedupe_strings([*self.unanswered_fields, *incoming.unanswered_fields])
        unanswered_fields = [name for name in unanswered_fields if not _has_value(result_values.get(name))]
        if unanswered_fields != self.unanswered_fields:
            changed = True

        result_updated_at = (
            merge_time
            if changed or merged_at is not None
            else _latest_datetime(self.updated_at, incoming.updated_at)
        )
        canonical = _merge_canonical_payload(self, incoming)
        if _canonical_signature(self) != _canonical_signature_from_payload(canonical):
            result_updated_at = merge_time
        return NegotiationMemory(
            **canonical,
            **result_values,
            unanswered_fields=unanswered_fields,
            evidence=result_evidence,
            confidence=result_confidence,
            updated_at=result_updated_at,
            conflicts=result_conflicts,
        )


def parse_negotiation_memory(value: Any) -> NegotiationMemory:
    if isinstance(value, NegotiationMemory):
        return value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            value = {}
    return NegotiationMemory.from_dict(value if isinstance(value, Mapping) else {})


def serialize_negotiation_memory(value: Any) -> dict[str, Any]:
    return parse_negotiation_memory(value).to_dict()


def merge_negotiation_memory(
    existing: Any,
    incoming: Any,
    *,
    merged_at: datetime | None = None,
    high_confidence_threshold: float = HIGH_CONFIDENCE_THRESHOLD,
) -> NegotiationMemory:
    return parse_negotiation_memory(existing).merge(
        parse_negotiation_memory(incoming),
        merged_at=merged_at,
        high_confidence_threshold=high_confidence_threshold,
    )


def _parse_unanswered_fields(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return _dedupe_strings(value)


def _parse_string_sequence(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return _dedupe_strings(value)


def _parse_model_sequence(value: Any, parser: Any) -> list[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    parsed: list[Any] = []
    for item in value:
        model = parser(item)
        if model is not None:
            parsed.append(model)
    return parsed


def _merge_canonical_payload(
    current: NegotiationMemory,
    incoming: NegotiationMemory,
) -> dict[str, Any]:
    if incoming.schema_version >= CANONICAL_NEGOTIATION_SCHEMA_VERSION:
        observations = _merge_models_by_key(
            current.observations,
            incoming.observations,
            key=lambda value: value.observation_id,
        )
        return {
            "schema_version": incoming.schema_version,
            "task_id": incoming.task_id or current.task_id,
            "revision": max(current.revision, incoming.revision),
            "observations": observations,
            "supplier_questions": list(incoming.supplier_questions),
            "buyer_response_required": incoming.buyer_response_required,
            "requirements": list(incoming.requirements),
            "supplier_facts": list(incoming.supplier_facts),
            "state_conflicts": list(incoming.state_conflicts),
            "risks": list(incoming.risks),
            "negotiation_status": incoming.negotiation_status,
            "recommendation": incoming.recommendation,
            "recommendation_reason": incoming.recommendation_reason,
            "pending_draft": incoming.pending_draft,
        }
    return {
        "schema_version": current.schema_version,
        "task_id": current.task_id,
        "revision": current.revision,
        "observations": list(current.observations),
        "supplier_questions": list(current.supplier_questions),
        "buyer_response_required": current.buyer_response_required,
        "requirements": list(current.requirements),
        "supplier_facts": list(current.supplier_facts),
        "state_conflicts": list(current.state_conflicts),
        "risks": list(current.risks),
        "negotiation_status": current.negotiation_status,
        "recommendation": current.recommendation,
        "recommendation_reason": current.recommendation_reason,
        "pending_draft": current.pending_draft,
    }


def _merge_models_by_key(current: Sequence[Any], incoming: Sequence[Any], *, key: Any) -> list[Any]:
    merged: dict[str, Any] = {str(key(value)): value for value in current}
    for value in incoming:
        merged[str(key(value))] = value
    return list(merged.values())


def _canonical_signature(memory: NegotiationMemory) -> str:
    return _canonical_signature_from_payload(
        {
            "schema_version": memory.schema_version,
            "task_id": memory.task_id,
            "revision": memory.revision,
            "observations": memory.observations,
            "supplier_questions": memory.supplier_questions,
            "buyer_response_required": memory.buyer_response_required,
            "requirements": memory.requirements,
            "supplier_facts": memory.supplier_facts,
            "state_conflicts": memory.state_conflicts,
            "risks": memory.risks,
            "negotiation_status": memory.negotiation_status,
            "recommendation": memory.recommendation,
            "recommendation_reason": memory.recommendation_reason,
            "pending_draft": memory.pending_draft,
        }
    )


def _canonical_signature_from_payload(payload: Mapping[str, Any]) -> str:
    def model_dict(value: Any) -> Any:
        return value.to_dict() if hasattr(value, "to_dict") else value

    return _stable_json(
        {
            "schema_version": payload.get("schema_version"),
            "task_id": payload.get("task_id"),
            "revision": payload.get("revision"),
            "supplier_questions": [
                model_dict(value) for value in payload.get("supplier_questions", [])
            ],
            "buyer_response_required": bool(payload.get("buyer_response_required", False)),
            "requirements": [model_dict(value) for value in payload.get("requirements", [])],
            "supplier_facts": [model_dict(value) for value in payload.get("supplier_facts", [])],
            "state_conflicts": [model_dict(value) for value in payload.get("state_conflicts", [])],
            "risks": list(payload.get("risks", [])),
            "negotiation_status": payload.get("negotiation_status"),
            "recommendation": payload.get("recommendation"),
            "recommendation_reason": payload.get("recommendation_reason"),
            "pending_draft": model_dict(payload.get("pending_draft")),
        }
    )


def _parse_confidence(value: Any, *, facts: Mapping[str, Any]) -> dict[str, float]:
    if isinstance(value, Mapping):
        return {
            name: _confidence(value[name])
            for name in NEGOTIATION_FACT_FIELDS
            if name in value and _optional_confidence(value[name]) is not None
        }
    scalar = _optional_confidence(value)
    if scalar is None:
        return {}
    return {name: scalar for name, fact_value in facts.items() if _has_value(fact_value)}


def _parse_evidence(value: Any, *, facts: Mapping[str, Any]) -> dict[str, list[NegotiationEvidence]]:
    parsed: dict[str, list[NegotiationEvidence]] = {}
    if isinstance(value, Mapping):
        for name in NEGOTIATION_FACT_FIELDS:
            raw_entries = value.get(name)
            if raw_entries is None:
                continue
            entries = (
                raw_entries
                if isinstance(raw_entries, Sequence) and not isinstance(raw_entries, (str, bytes))
                else [raw_entries]
            )
            for raw_entry in entries:
                _append_evidence(
                    parsed,
                    name=name,
                    evidence=NegotiationEvidence.from_value(raw_entry, fallback_value=facts.get(name)),
                )
        return parsed

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for raw_entry in value:
            if not isinstance(raw_entry, Mapping):
                continue
            name = str(raw_entry.get("field") or "").strip()
            if name not in NEGOTIATION_FACT_FIELDS:
                continue
            _append_evidence(
                parsed,
                name=name,
                evidence=NegotiationEvidence.from_value(raw_entry, fallback_value=facts.get(name)),
            )
    return parsed


def _parse_conflicts(value: Any) -> dict[str, list[NegotiationConflict]]:
    if not isinstance(value, Mapping):
        return {}
    parsed: dict[str, list[NegotiationConflict]] = {}
    for name in NEGOTIATION_FACT_FIELDS:
        raw_entries = value.get(name)
        if raw_entries is None:
            continue
        entries = (
            raw_entries
            if isinstance(raw_entries, Sequence) and not isinstance(raw_entries, (str, bytes))
            else [raw_entries]
        )
        for raw_entry in entries:
            conflict = NegotiationConflict.from_value(raw_entry)
            if conflict is not None:
                _append_conflict(parsed, name=name, conflict=conflict)
    return parsed


def _fact_confidence(memory: NegotiationMemory, name: str) -> float:
    explicit = _optional_confidence(memory.confidence.get(name))
    if explicit is not None:
        return explicit
    matching = [
        entry.confidence
        for entry in memory.evidence.get(name, [])
        if entry.confidence is not None and _values_equal(entry.value, getattr(memory, name))
    ]
    return max(matching, default=0.0)


def _copy_evidence(value: Mapping[str, Sequence[NegotiationEvidence]]) -> dict[str, list[NegotiationEvidence]]:
    return {name: list(entries) for name, entries in value.items() if name in NEGOTIATION_FACT_FIELDS}


def _copy_conflicts(value: Mapping[str, Sequence[NegotiationConflict]]) -> dict[str, list[NegotiationConflict]]:
    return {name: list(entries) for name, entries in value.items() if name in NEGOTIATION_FACT_FIELDS}


def _merge_evidence(
    target: dict[str, list[NegotiationEvidence]],
    incoming: Mapping[str, Sequence[NegotiationEvidence]],
) -> bool:
    changed = False
    for name, entries in incoming.items():
        if name not in NEGOTIATION_FACT_FIELDS:
            continue
        for entry in entries:
            changed = _append_evidence(target, name=name, evidence=entry) or changed
    return changed


def _merge_conflicts(
    target: dict[str, list[NegotiationConflict]],
    incoming: Mapping[str, Sequence[NegotiationConflict]],
) -> bool:
    changed = False
    for name, entries in incoming.items():
        if name not in NEGOTIATION_FACT_FIELDS:
            continue
        for entry in entries:
            changed = _append_conflict(target, name=name, conflict=entry) or changed
    return changed


def _ensure_evidence(
    target: dict[str, list[NegotiationEvidence]],
    *,
    name: str,
    value: Any,
    confidence: float,
    observed_at: datetime | None,
) -> bool:
    entries = target.get(name, [])
    if any(_values_equal(entry.value, value) for entry in entries):
        return False
    return _append_evidence(
        target,
        name=name,
        evidence=NegotiationEvidence(
            value=value,
            source="negotiation_memory",
            confidence=confidence,
            observed_at=observed_at,
        ),
    )


def _append_evidence(
    target: dict[str, list[NegotiationEvidence]],
    *,
    name: str,
    evidence: NegotiationEvidence,
) -> bool:
    entries = target.setdefault(name, [])
    key = _stable_json(evidence.to_dict())
    if any(_stable_json(entry.to_dict()) == key for entry in entries):
        return False
    entries.append(evidence)
    return True


def _append_conflict(
    target: dict[str, list[NegotiationConflict]],
    *,
    name: str,
    conflict: NegotiationConflict,
) -> bool:
    entries = target.setdefault(name, [])
    key = _conflict_key(conflict)
    if any(_conflict_key(entry) == key for entry in entries):
        return False
    entries.append(conflict)
    return True


def _conflict_key(value: NegotiationConflict) -> str:
    return _stable_json(
        {
            "kept_value": value.kept_value,
            "conflicting_value": value.conflicting_value,
            "kept_confidence": value.kept_confidence,
            "conflicting_confidence": value.conflicting_confidence,
        }
    )


def _normalize_fact_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = " ".join(value.split())
        return normalized or None
    if isinstance(value, Mapping):
        normalized = {str(key): _normalize_fact_value(item) for key, item in value.items()}
        return normalized or None
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        normalized = [_normalize_fact_value(item) for item in value]
        return normalized or None
    if isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (Mapping, Sequence)) and not isinstance(value, (str, bytes)):
        return bool(value)
    return True


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, str) and isinstance(right, str):
        return " ".join(left.split()).casefold() == " ".join(right.split()).casefold()
    return _stable_json(left) == _stable_json(right)


def _confidence(value: Any) -> float:
    parsed = _optional_confidence(value)
    return parsed if parsed is not None else 0.0


def _optional_confidence(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _optional_datetime(value: Any) -> datetime | None:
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


def _merge_timestamp(
    existing: datetime | None,
    incoming: datetime | None,
    merged_at: datetime | None,
) -> datetime:
    explicit = _optional_datetime(merged_at)
    if explicit is not None:
        return explicit
    return _latest_datetime(existing, incoming) or datetime.now(timezone.utc)


def _latest_datetime(*values: datetime | None) -> datetime | None:
    parsed = [item for value in values if (item := _optional_datetime(value)) is not None]
    return max(parsed) if parsed else None


def _datetime_text(value: datetime | None) -> str | None:
    parsed = _optional_datetime(value)
    return parsed.isoformat() if parsed is not None else None


def _dedupe_strings(values: Sequence[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = " ".join(str(value or "").split())
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return _datetime_text(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _stable_json(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
