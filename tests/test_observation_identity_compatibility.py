from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from app.bot.deal_brief import _canonical_internal_identifier, format_1688_deal_brief
from app.domain.negotiation_memory import NegotiationMemory
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    build_negotiation_observation,
    canonical_supplier_fact_mapping,
    canonical_translation_values,
)
from app.services.security.sanitizer import REDACTED, sanitize_text


SOURCE_SCOPE = "task:4:central_conversation"
TASK4_MESSAGES = (
    "我知道了",
    "亲 可以的",
    "我们这边负责发到集运仓",
)
TASK4_TRANSLATIONS = {
    "我知道了": "Я понял.",
    "亲 可以的": "Да, можно.",
    "我们这边负责发到集运仓": "Мы отвечаем за отправку до консолидационного склада.",
}
TASK4_LEGACY_IDS = {
    "亲 可以的": "a720e3a237726548b688aed5a5cb7cbea4cd538ac9e9fdba6cd61144cd52d877",
    "我们这边负责发到集运仓": "996f1bb75cf346495745f229e8683fd761bed990e60e4c1a314cbf30dc92652f",
}
TASK4_CURRENT_IDS = {
    "亲 可以的": "e5f005a3f20c9b7076dac2c2d021d033b202915f8886721e8cbb0745dd9d848f",
    "我们这边负责发到集运仓": "7684addf5bcd0d2e06caab83ffe8787ae29b736f943418a0cd5fcc0a5a1439e4",
}


def _id(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _message_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _reader_observation(
    text: str,
    *,
    observation_id: str,
    observed_at: datetime,
    order: int | None,
    snapshot_id: str,
    translation_ru: str | None = None,
):
    observation = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text=text,
        translation_ru=translation_ru,
        translation_source="test_translation" if translation_ru else None,
        translation_status="accepted" if translation_ru else "unavailable",
        observed_at=observed_at,
        order=order,
        source_hash=_message_hash(text),
        source_kind="browser_chat_reader",
        source_scope=SOURCE_SCOPE,
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=snapshot_id,
        logical_message_key=observation_id,
    )
    assert observation is not None
    return replace(observation, observation_id=observation_id)


def _linked_translation(parent_id: str, *, text: str, snapshot_id: str):
    observation = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text=text,
        observed_at="2026-09-19T17:00:00+00:00",
        order=None,
        source_hash=_message_hash(text),
        source_kind="browser_translation_fallback",
        source_scope=SOURCE_SCOPE,
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=snapshot_id,
        translation_for_observation_id=parent_id,
        logical_message_key=parent_id,
    )
    assert observation is not None
    return observation


def _state(*observations, revision: int = 3) -> NegotiationMemory:
    return NegotiationMemory(
        schema_version=2,
        task_id=4,
        revision=revision,
        observations=list(observations),
        negotiation_status="needs_clarification",
        recommendation="Уточнить оставшиеся параметры.",
        recommendation_reason="Не все требования подтверждены.",
    )


def _active_originals(state: NegotiationMemory):
    return [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind == "browser_chat_reader"
    ]


def _task4_duplicate_shape():
    previous = []
    current = []
    for index, text in enumerate(TASK4_MESSAGES, start=1):
        observed_at = datetime(2026, 9, 19, 16, index, tzinfo=timezone.utc)
        current_id = TASK4_CURRENT_IDS.get(text, _id(f"task4-current:{text}"))
        persisted_current = _reader_observation(
            text,
            observation_id=current_id,
            observed_at=observed_at,
            order=index * 10,
            snapshot_id="task4-2026-09-19-23-25",
            translation_ru=TASK4_TRANSLATIONS[text],
        )
        previous.append(persisted_current)
        if text in TASK4_LEGACY_IDS:
            previous.append(
                replace(
                    persisted_current,
                    observation_id=TASK4_LEGACY_IDS[text],
                )
            )
        current.append(
            replace(
                persisted_current,
                order=index * 10 + 100,
                source_snapshot_id="task4-next-authorized-check",
            )
        )
    return _state(*previous), current


def test_unique_legacy_identity_is_reconciled_to_current_identity() -> None:
    observed_at = datetime(2026, 9, 19, 16, 3, tzinfo=timezone.utc)
    legacy = _reader_observation(
        "我们这边负责发到集运仓",
        observation_id=_id("legacy-warehouse"),
        observed_at=observed_at,
        order=30,
        snapshot_id="legacy-snapshot",
    )
    current = _reader_observation(
        legacy.raw_text,
        observation_id=_id("current-warehouse"),
        observed_at=observed_at,
        order=30,
        snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(legacy),
        observations=[current],
    ).state

    assert [item.observation_id for item in _active_originals(result)] == [
        current.observation_id
    ]
    invalidated = next(item for item in result.observations if item.observation_id == legacy.observation_id)
    assert invalidated.validity == "invalidated"
    assert invalidated.invalidated_reason == "superseded_by_compatible_current_observation_identity"
    assert invalidated.source_trust == legacy.source_trust
    assert canonical_supplier_fact_mapping(result)["supplier_to_consolidation_warehouse"] == {
        "destination": "consolidation_warehouse",
        "responsible_party": "supplier",
    }


def test_linked_legacy_translation_fallback_is_rebound_to_current_identity() -> None:
    observed_at = datetime(2026, 9, 19, 16, 2, tzinfo=timezone.utc)
    legacy = _reader_observation(
        "亲 可以的",
        observation_id=_id("legacy-affirmative"),
        observed_at=observed_at,
        order=20,
        snapshot_id="legacy-snapshot",
    )
    persisted_current = _reader_observation(
        legacy.raw_text,
        observation_id=_id("current-affirmative"),
        observed_at=observed_at,
        order=20,
        snapshot_id="legacy-snapshot",
    )
    current = replace(
        persisted_current,
        order=200,
        source_snapshot_id="current-snapshot",
    )
    fallback = _linked_translation(
        legacy.observation_id,
        text="Да, можно.",
        snapshot_id="legacy-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(legacy, persisted_current, fallback),
        observations=[current],
    ).state

    rebound = next(item for item in result.observations if item.observation_id == fallback.observation_id)
    assert rebound.validity == "active"
    assert rebound.translation_for_observation_id == current.observation_id
    assert rebound.source_trust == fallback.source_trust
    assert rebound.source_snapshot_id == fallback.source_snapshot_id
    assert canonical_translation_values(result) == ["Да, можно."]


def test_task4_persisted_duplicate_pairs_self_heal_to_three_buyer_rows() -> None:
    previous, current = _task4_duplicate_shape()

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=previous,
        observations=current,
    ).state
    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=result,
            suggested_reply_zh=None,
            draft_preview_ru=None,
            draft_preview_status=None,
            read_only_note="Сообщение поставщику не отправлялось.",
        )
    )

    assert [item.raw_text for item in _active_originals(result)] == list(TASK4_MESSAGES)
    assert rendered.count("🇨🇳") == 3
    assert rendered.count("🇷🇺") == 3
    assert all(rendered.count(text) == 1 for text in TASK4_MESSAGES)


def test_task4_compatibility_reconciliation_is_idempotent() -> None:
    previous, current = _task4_duplicate_shape()
    first = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=previous,
        observations=current,
    ).state
    repeated = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=first,
        observations=current,
    )

    assert [item.raw_text for item in _active_originals(repeated.state)] == list(TASK4_MESSAGES)
    assert len({item.observation_id for item in _active_originals(repeated.state)}) == 3
    assert repeated.semantic_changed is False
    assert repeated.state.to_dict() == first.to_dict()


def test_task4_deal_brief_keeps_sha256_translation_fallbacks_with_their_parents() -> None:
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    unavailable_id = "b6bf36b1895f78e9491b1ffa30492e93ab69c628101a8213e75bdecc9e8df6fb"
    affirmative_id = "e5f005a3f20c9b7076dac2c2d021d033b202915f8886721e8cbb0745dd9d848f"
    warehouse_id = "7684addf5bcd0d2e06caab83ffe8787ae29b736f943418a0cd5fcc0a5a1439e4"
    unavailable = _reader_observation(
        "我知道了",
        observation_id=unavailable_id,
        observed_at=observed_at,
        order=10,
        snapshot_id="task4-production-snapshot",
    )
    affirmative = _reader_observation(
        "亲 可以的",
        observation_id=affirmative_id,
        observed_at=observed_at,
        order=20,
        snapshot_id="task4-production-snapshot",
    )
    warehouse = _reader_observation(
        "我们这边负责发到集运仓",
        observation_id=warehouse_id,
        observed_at=observed_at,
        order=30,
        snapshot_id="task4-production-snapshot",
    )
    warehouse_fallback = _linked_translation(
        warehouse_id,
        text="Мы отвечаем за доставку до контейнерного склада",
        snapshot_id="task4-production-snapshot",
    )
    affirmative_fallback = _linked_translation(
        affirmative_id,
        text="Дорогой, все в порядке.",
        snapshot_id="task4-production-snapshot",
    )
    state = _state(
        unavailable,
        affirmative,
        warehouse,
        warehouse_fallback,
        affirmative_fallback,
    )

    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=state,
            suggested_reply_zh=None,
            draft_preview_ru=None,
            draft_preview_status=None,
            read_only_note="Сообщение поставщику не отправлялось.",
        )
    )
    translation_block = rendered.split("Перевод:\n", 1)[1].split(
        "Что удалось узнать:", 1
    )[0]

    assert len({unavailable_id, affirmative_id, warehouse_id}) == 3
    assert {
        _canonical_internal_identifier(f"  {observation_id}  ")
        for observation_id in (unavailable_id, affirmative_id, warehouse_id)
    } == {unavailable_id, affirmative_id, warehouse_id}
    assert {
        sanitize_text(observation_id, max_length=200)
        for observation_id in (unavailable_id, affirmative_id, warehouse_id)
    } == {REDACTED}
    assert "1. 🇷🇺 [перевод недоступен]" in translation_block
    assert "2. 🇷🇺 Дорогой, все в порядке." in translation_block
    assert "3. 🇷🇺 Мы отвечаем за доставку до контейнерного склада" in translation_block
    assert translation_block.count("Мы отвечаем за доставку до контейнерного склада") == 1
    assert translation_block.count("🇷🇺") == 3


def test_different_snapshots_with_same_order_are_not_reconciled() -> None:
    text = "可以"
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    first = _reader_observation(
        text,
        observation_id=_id("ambiguous-first"),
        observed_at=observed_at,
        order=40,
        snapshot_id="legacy-snapshot",
    )
    second = _reader_observation(
        text,
        observation_id=_id("ambiguous-second"),
        observed_at=observed_at,
        order=40,
        snapshot_id="distinct-legacy-snapshot",
    )
    current = _reader_observation(
        text,
        observation_id=first.observation_id,
        observed_at=observed_at,
        order=400,
        snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(first, second),
        observations=[current],
    ).state

    active_ids = {item.observation_id for item in _active_originals(result)}
    assert active_ids == {
        first.observation_id,
        second.observation_id,
    }
    assert all(item.validity == "active" for item in result.observations)


def test_same_snapshot_with_different_order_is_not_reconciled() -> None:
    text = "可以"
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    persisted_current = _reader_observation(
        text,
        observation_id=_id("different-order-current"),
        observed_at=observed_at,
        order=40,
        snapshot_id="shared-legacy-snapshot",
    )
    alternate = _reader_observation(
        text,
        observation_id=_id("different-order-alternate"),
        observed_at=observed_at,
        order=50,
        snapshot_id="shared-legacy-snapshot",
    )
    current = replace(
        persisted_current,
        order=400,
        source_snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(persisted_current, alternate),
        observations=[current],
    ).state

    assert {item.observation_id for item in _active_originals(result)} == {
        persisted_current.observation_id,
        alternate.observation_id,
    }


def test_multiple_prior_candidates_are_not_reconciled() -> None:
    text = "可以"
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    persisted_current = _reader_observation(
        text,
        observation_id=_id("multi-prior-current"),
        observed_at=observed_at,
        order=40,
        snapshot_id="shared-legacy-snapshot",
    )
    alternates = [
        replace(persisted_current, observation_id=_id("multi-prior-alternate-a")),
        replace(persisted_current, observation_id=_id("multi-prior-alternate-b")),
    ]
    current = replace(
        persisted_current,
        order=400,
        source_snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(persisted_current, *alternates),
        observations=[current],
    ).state

    assert {item.observation_id for item in _active_originals(result)} == {
        persisted_current.observation_id,
        *(item.observation_id for item in alternates),
    }


def test_multiple_current_candidates_are_not_reconciled() -> None:
    text = "可以"
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    legacy = _reader_observation(
        text,
        observation_id=_id("multi-current-legacy"),
        observed_at=observed_at,
        order=40,
        snapshot_id="legacy-snapshot",
    )
    current = [
        _reader_observation(
            text,
            observation_id=_id("multi-current-a"),
            observed_at=observed_at,
            order=400,
            snapshot_id="current-snapshot",
        ),
        _reader_observation(
            text,
            observation_id=_id("multi-current-b"),
            observed_at=observed_at,
            order=400,
            snapshot_id="current-snapshot",
        ),
    ]

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(legacy),
        observations=current,
    ).state

    assert {item.observation_id for item in _active_originals(result)} == {
        legacy.observation_id,
        *(item.observation_id for item in current),
    }


def test_blank_origin_is_ineligible_for_compatibility_aliasing() -> None:
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    persisted_current = replace(
        _reader_observation(
            "可以",
            observation_id=_id("blank-origin-current"),
            observed_at=observed_at,
            order=40,
            snapshot_id="legacy-snapshot",
        ),
        origin="   ",
    )
    alternate = replace(
        persisted_current,
        observation_id=_id("blank-origin-alternate"),
    )
    current = replace(
        persisted_current,
        order=400,
        source_snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(persisted_current, alternate),
        observations=[current],
    ).state

    assert {item.observation_id for item in _active_originals(result)} == {
        persisted_current.observation_id,
        alternate.observation_id,
    }


def test_missing_persisted_snapshot_id_is_not_reconciled() -> None:
    observed_at = datetime(2026, 9, 19, 16, 4, tzinfo=timezone.utc)
    persisted_current = _reader_observation(
        "可以",
        observation_id=_id("missing-snapshot-current"),
        observed_at=observed_at,
        order=40,
        snapshot_id="",
    )
    alternate = replace(
        persisted_current,
        observation_id=_id("missing-snapshot-alternate"),
    )
    current = replace(
        persisted_current,
        order=400,
        source_snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(persisted_current, alternate),
        observations=[current],
    ).state

    assert {item.observation_id for item in _active_originals(result)} == {
        persisted_current.observation_id,
        alternate.observation_id,
    }


def test_untrusted_prior_candidate_is_not_reconciled_or_promoted() -> None:
    observed_at = datetime(2026, 9, 19, 16, 5, tzinfo=timezone.utc)
    untrusted = replace(
        _reader_observation(
            "可以",
            observation_id=_id("untrusted-prior"),
            observed_at=observed_at,
            order=60,
            snapshot_id="untrusted-snapshot",
        ),
        source_trust="reader_candidate",
    )
    current = _reader_observation(
        untrusted.raw_text,
        observation_id=_id("trusted-current"),
        observed_at=observed_at,
        order=60,
        snapshot_id="current-snapshot",
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=_state(untrusted),
        observations=[current],
    ).state

    retained = next(
        item for item in result.observations if item.observation_id == untrusted.observation_id
    )
    assert retained.validity == "active"
    assert retained.source_trust == "reader_candidate"
    assert {item.observation_id for item in _active_originals(result)} == {
        untrusted.observation_id,
        current.observation_id,
    }
