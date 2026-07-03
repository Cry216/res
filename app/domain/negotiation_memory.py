"""Structured, merge-safe memory for one 1688 negotiation task."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


NEGOTIATION_FACT_FIELDS = (
    "unit_price",
    "currency",
    "quantity_context",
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


@dataclass(slots=True)
class NegotiationMemory:
    """Known facts plus per-field confidence, evidence, and unresolved conflicts."""

    unit_price: Any = None
    currency: Any = None
    quantity_context: Any = None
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
        return NegotiationMemory(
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
