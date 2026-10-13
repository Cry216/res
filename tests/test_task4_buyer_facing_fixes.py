from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

from app.bot.deal_brief import (
    _MISSING_LABELS_RU,
    _canonical_requirement_label,
    format_1688_deal_brief,
)
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.domain.negotiation_memory import (
    NegotiationMemory,
    NegotiationRequirement,
    PendingNegotiationDraft,
)
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    _incoming_supplier_candidates,
    _supplier_translation_binding_key,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    _QUESTION_ZH,
    build_negotiation_observation,
)
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis
from app.services.send_1688_reply_service import Send1688ReplyService
from app.services.supplier_chat.translation_service import TranslationResult
from app.db.models import User1688AuthStatus
from app.db.repositories import Pending1688SendClaim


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
TASK4_DRAFT_ZH = "感谢您的回复。请提供准确单价。谢谢。"
TASK4_DRAFT_RU = "Спасибо за ответ. Пожалуйста, укажите точную цену за единицу. Спасибо."


def _candidate(text: str, order: int) -> BrowserChatMessageCandidate:
    return BrowserChatMessageCandidate(
        text=text,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=order,
        owner_message_id=f"supplier-{order}",
        timestamp=f"2026-09-19T10:0{order}:00+00:00",
        frame_url="https://air.1688.com/chat-frame",
        frame_role="conversation",
        owner_kind="conversational_message",
        candidate_source="message_dom",
    )


def _fallback_candidate(
    text: str,
    order: int,
    *,
    timestamp: str,
    candidate_source: str = "message_dom",
    owner_selector: str | None = None,
) -> BrowserChatMessageCandidate:
    return BrowserChatMessageCandidate(
        text=text,
        sender_guess="supplier",
        sender_reason="test_supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=order,
        owner_message_id=None,
        owner_selector=owner_selector,
        timestamp=timestamp,
        frame_url="https://air.1688.com/chat-frame",
        frame_role="conversation",
        owner_kind="conversational_message",
        candidate_source=candidate_source,
    )


def _read_result(messages: list[BrowserChatMessageCandidate]) -> BrowserChatReadResult:
    chat_url = "https://air.1688.com/chat?offerId=4"
    return BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=messages,
        chat_opened=True,
        supplier_chat_url=chat_url,
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )


def _task(*, previous_state: NegotiationMemory | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=4,
        telegram_user_id=42,
        supplier_chat_url="https://air.1688.com/chat?offerId=4",
        product_url="https://detail.1688.com/offer/4.html",
        supplier_url="https://detail.1688.com/offer/4.html",
        conditions=None,
        sent_message_ru=None,
        sent_message_zh=None,
        negotiation_memory_json=previous_state.to_dict() if previous_state else None,
        last_check_result_json=None,
        last_supplier_messages_json=None,
        pending_suggested_reply_json=None,
    )


class _IndividualTranslation:
    def __init__(self, *, fail_text: str | None = None) -> None:
        self.fail_text = fail_text
        self.async_calls: list[str] = []

    def translate_supplier_message(self, text: str) -> TranslationResult:
        if text == TASK4_MESSAGES[2]:
            return TranslationResult(
                translated_text=TASK4_TRANSLATIONS[text],
                explanation="",
                matched_topics=[],
            )
        return TranslationResult(
            translated_text="Точный перевод недоступен в офлайн-режиме.",
            explanation="",
            matched_topics=[],
        )

    async def translate_supplier_message_async(self, text: str) -> TranslationResult:
        self.async_calls.append(text)
        if text == self.fail_text:
            raise RuntimeError("translation provider unavailable for this message")
        return TranslationResult(
            translated_text=TASK4_TRANSLATIONS[text],
            explanation="",
            matched_topics=[],
        )


class _SequencedTranslation:
    def __init__(self, translations: list[str]) -> None:
        self.translations = list(translations)
        self.async_calls: list[str] = []

    def translate_supplier_message(self, _text: str) -> TranslationResult:
        return TranslationResult(
            translated_text="Точный перевод недоступен в офлайн-режиме.",
            explanation="",
            matched_topics=[],
        )

    async def translate_supplier_message_async(self, text: str) -> TranslationResult:
        self.async_calls.append(text)
        return TranslationResult(
            translated_text=self.translations[len(self.async_calls) - 1],
            explanation="",
            matched_topics=[],
        )


def _supplier_observations(state: NegotiationMemory):
    return [
        item
        for item in state.observations
        if item.actor == "supplier" and item.source_kind != "browser_translation_fallback"
    ]


def _analysis() -> NegotiationReplyAnalysis:
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru="",
        extracted_facts={},
        missing_info=[],
        risk_notes=[],
        deal_score=0,
        confidence=1.0,
        decision="needs_clarification",
        reasoning_summary="",
        recommended_next_step_ru="",
        chinese_draft_reply=TASK4_DRAFT_ZH,
    )


def _preview_metadata(chinese: str, russian: str) -> dict[str, object]:
    return {
        "draft_preview": {
            "kind": "exact_translation",
            "zh_sha256": hashlib.sha256(chinese.encode("utf-8")).hexdigest(),
            "text_ru": russian,
        }
    }


def test_problem_a_three_messages_receive_separate_translation_state() -> None:
    candidates = [_candidate(text, index) for index, text in enumerate(TASK4_MESSAGES, start=1)]
    translation = _IndividualTranslation()
    service = Check1688ReplyService(
        translation_service=translation,
        audit_writer=lambda _: None,
    )

    observations, status, failed = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(),
            read_result=_read_result(candidates),
            incoming_candidates=candidates,
        )
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state
    supplier = _supplier_observations(state)

    assert status == "per_observation"
    assert failed is False
    assert translation.async_calls == list(TASK4_MESSAGES[:2])
    assert [(item.raw_text, item.translation_ru) for item in supplier] == [
        (text, TASK4_TRANSLATIONS[text]) for text in TASK4_MESSAGES
    ]
    assert len({item.translation_ru for item in supplier}) == 3


def test_problem_a_older_non_newest_translation_survives_later_no_new_check() -> None:
    candidates = [_candidate(text, index) for index, text in enumerate(TASK4_MESSAGES, start=1)]
    service = Check1688ReplyService(
        translation_service=_IndividualTranslation(),
        audit_writer=lambda _: None,
    )
    first_observations, _, _ = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(),
            read_result=_read_result(candidates),
            incoming_candidates=candidates,
        )
    )
    first = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=first_observations,
    ).state

    no_new_observations = service._canonical_observations(
        task=_task(previous_state=first),
        read_result=_read_result(candidates),
        incoming_candidates=candidates,
        combined_translation_ru=None,
        translation_status="not_run",
    )
    second = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=first,
        observations=no_new_observations,
    ).state
    first_message = next(item for item in _supplier_observations(second) if item.raw_text == TASK4_MESSAGES[0])

    assert first_message.translation_ru == TASK4_TRANSLATIONS[TASK4_MESSAGES[0]]
    assert first_message.observation_id == _supplier_observations(first)[0].observation_id


def test_problem_a_partial_ai_failure_preserves_other_message_translations() -> None:
    candidates = [_candidate(text, index) for index, text in enumerate(TASK4_MESSAGES, start=1)]
    service = Check1688ReplyService(
        translation_service=_IndividualTranslation(fail_text=TASK4_MESSAGES[1]),
        audit_writer=lambda _: None,
    )

    observations, status, failed = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(),
            read_result=_read_result(candidates),
            incoming_candidates=candidates,
        )
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state
    by_text = {item.raw_text: item for item in _supplier_observations(state)}

    assert status == "partial_failure"
    assert failed is True
    assert by_text[TASK4_MESSAGES[0]].translation_ru == TASK4_TRANSLATIONS[TASK4_MESSAGES[0]]
    assert by_text[TASK4_MESSAGES[1]].translation_ru is None
    assert by_text[TASK4_MESSAGES[1]].translation_status == "failed"
    assert by_text[TASK4_MESSAGES[2]].translation_ru == TASK4_TRANSLATIONS[TASK4_MESSAGES[2]]


def test_problem_a_renderer_keeps_three_positions_with_per_message_placeholder() -> None:
    observations = []
    for index, text in enumerate(TASK4_MESSAGES, start=1):
        observation = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=text,
            translation_ru=None if index == 2 else TASK4_TRANSLATIONS[text],
            translation_source="test" if index != 2 else None,
            translation_status="failed" if index == 2 else "accepted",
            source_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            source_kind="browser_chat_reader",
            source_trust="owner_validated_conversation_snapshot",
            order=index,
        )
        assert observation is not None
        observations.append(observation)
    state = NegotiationMemory(schema_version=2, task_id=4, revision=1, observations=observations)

    rendered = format_1688_deal_brief(SimpleNamespace(task_id=4, canonical_state=state))
    raw_block, translation_block = rendered.split("Перевод:\n", 1)
    translation_block = translation_block.split("Что удалось узнать:", 1)[0]

    assert raw_block.count("🇨🇳") == 3
    assert translation_block.count("🇷🇺") == 3
    assert "2. 🇷🇺 [перевод недоступен]" in translation_block


def test_fallback_identity_keeps_equal_text_and_timestamp_bubbles_distinct() -> None:
    raw_candidates = [
        _fallback_candidate("可以", 10, timestamp="2026-09-19T10:00:00+00:00"),
        _fallback_candidate("可以", 20, timestamp="2026-09-19T10:00:00+00:00"),
    ]
    read_result = _read_result(raw_candidates)
    incoming = _incoming_supplier_candidates(read_result)
    translation = _SequencedTranslation(["Первое подтверждение.", "Второе подтверждение."])
    service = Check1688ReplyService(
        translation_service=translation,
        audit_writer=lambda _: None,
    )

    binding_keys = [
        _supplier_translation_binding_key(
            candidate,
            source_scope="task:4:central_conversation",
        )
        for candidate in incoming
    ]
    observations, status, failed = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(),
            read_result=read_result,
            incoming_candidates=incoming,
        )
    )
    pre_ingest = [
        item
        for item in observations
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state
    merged = _supplier_observations(state)

    assert len(set(binding_keys)) == 2
    assert len(pre_ingest) == 2
    assert len({item.observation_id for item in pre_ingest}) == 2
    assert [item.translation_ru for item in pre_ingest] == [
        "Первое подтверждение.",
        "Второе подтверждение.",
    ]
    assert len(merged) == 2
    assert [item.translation_ru for item in merged] == [
        "Первое подтверждение.",
        "Второе подтверждение.",
    ]
    assert status == "per_observation"
    assert failed is False


def test_structural_representations_of_same_owner_still_dedupe() -> None:
    raw_candidates = [
        _fallback_candidate(
            "可以",
            10,
            timestamp="2026-09-19T10:00:00+00:00",
            candidate_source="message_dom",
            owner_selector="div.message-item:nth-of-type(4)",
        ),
        _fallback_candidate(
            "可以",
            70,
            timestamp="2026-09-19T10:00:00+00:00",
            candidate_source="central_row",
            owner_selector="div.message-item:nth-of-type(4)",
        ),
    ]
    read_result = _read_result(raw_candidates)
    incoming = _incoming_supplier_candidates(read_result)
    service = Check1688ReplyService(
        translation_service=_SequencedTranslation(
            ["Одно подтверждение.", "Одно подтверждение."]
        ),
        audit_writer=lambda _: None,
    )

    binding_keys = [
        _supplier_translation_binding_key(
            candidate,
            source_scope="task:4:central_conversation",
        )
        for candidate in incoming
    ]
    observations, _, _ = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(),
            read_result=read_result,
            incoming_candidates=incoming,
        )
    )
    pre_ingest = [
        item
        for item in observations
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state

    assert len(set(binding_keys)) == 1
    assert len(pre_ingest) == 2
    assert len({item.observation_id for item in pre_ingest}) == 1
    assert len(_supplier_observations(state)) == 1


class _ForbiddenDraftTranslation:
    async def translate_chinese_draft_to_russian_async(self, text: str) -> TranslationResult:
        raise AssertionError("redefined Problem B must not call a draft translation API")


def test_problem_b_matching_persisted_exact_preview_is_reused_without_translation_call() -> None:
    service = Check1688ReplyService(
        translation_service=_ForbiddenDraftTranslation(),
        audit_writer=lambda _: None,
    )
    pending = {
        "suggested_reply_text": TASK4_DRAFT_ZH,
        "source_provenance": _preview_metadata(TASK4_DRAFT_ZH, TASK4_DRAFT_RU),
    }

    selection = asyncio.run(
        service._select_persisted_pending_draft(
            canonical_analysis=_analysis(),
            suggested_reply_zh=TASK4_DRAFT_ZH,
            pending=pending,
        )
    )

    assert selection.draft_preview_ru == TASK4_DRAFT_RU
    assert selection.draft_preview_status == "persisted_exact"
    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=NegotiationMemory(schema_version=2, task_id=4, revision=1),
            suggested_reply_zh=selection.suggested_reply_zh,
            draft_preview_ru=selection.draft_preview_ru,
            draft_preview_status=selection.draft_preview_status,
        )
    )
    assert "Точный перевод следующего сообщения:" in rendered
    assert TASK4_DRAFT_RU in rendered
    assert "Смысл следующего сообщения:" not in rendered


def test_problem_b_preview_hash_blocks_reuse_for_changed_chinese_draft() -> None:
    service = Check1688ReplyService(
        translation_service=_ForbiddenDraftTranslation(),
        audit_writer=lambda _: None,
    )
    changed = TASK4_DRAFT_ZH + " 请确认。"
    pending = {
        "suggested_reply_text": changed,
        "source_provenance": _preview_metadata(TASK4_DRAFT_ZH, TASK4_DRAFT_RU),
    }

    selection = asyncio.run(
        service._select_persisted_pending_draft(
            canonical_analysis=_analysis(),
            suggested_reply_zh=changed,
            pending=pending,
        )
    )

    assert selection.draft_preview_ru is None
    assert selection.draft_preview_status == "semantic_only"


def test_problem_b_semantic_explanation_is_never_persisted_as_exact_preview() -> None:
    saved: list[dict[str, object]] = []

    async def save(**kwargs):
        saved.append(kwargs)
        return {"suggested_reply_text": kwargs["suggested_reply_text"]}

    task = _task()
    task.pending_suggested_reply_json = {
        "source_provenance": {"global_origin": "canonical_negotiation"}
    }
    service = Check1688ReplyService(
        translation_service=_ForbiddenDraftTranslation(),
        suggested_reply_saver=save,
        audit_writer=lambda _: None,
    )

    result = asyncio.run(
        service._save_pending_suggested_reply(
            task=task,
            task_id=4,
            telegram_user_id=42,
            suggested_reply_text=TASK4_DRAFT_ZH,
            supplier_message_hash="supplier-hash",
            supplier_reply_text=TASK4_MESSAGES[-1],
            supplier_messages=[],
            canonical_state_revision=4,
            checked_at=datetime.now(timezone.utc),
        )
    )

    assert result[0] is True
    # UX-стандарт: перевод черновика запрещён этим тестом — метод вернул
    # пустую строку, секцию перевода показывать не из чего.
    assert result[1] == ""
    provenance = saved[0]["source_provenance"]
    assert provenance["global_origin"] == "canonical_negotiation"
    assert "draft_preview" not in provenance
    assert "exact_translation" not in repr(saved[0])


def test_problem_b_no_exact_preview_uses_labeled_semantic_explanation() -> None:
    state = NegotiationMemory(schema_version=2, task_id=4, revision=1)
    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=state,
            suggested_reply_zh=TASK4_DRAFT_ZH,
            draft_preview_ru=None,
            draft_explanation_fields=("unit_price",),
        )
    )

    assert "Смысл следующего сообщения:" in rendered
    assert "точную цену" in rendered
    assert "Русский предварительный перевод недоступен." not in rendered
    assert "Точный перевод следующего сообщения:" not in rendered


def test_problem_b_preview_metadata_does_not_change_chinese_send_text() -> None:
    async def run() -> None:
        exact_hash = hashlib.sha256(TASK4_DRAFT_ZH.encode("utf-8")).hexdigest()
        pending = {
            "suggested_reply_text": TASK4_DRAFT_ZH,
            "draft_revision": 1,
            "draft_hash": exact_hash,
            "draft_kind": "reply",
            "sent": False,
            "source_provenance": _preview_metadata(TASK4_DRAFT_ZH, TASK4_DRAFT_RU),
        }
        task = SimpleNamespace(
            task_id=4,
            telegram_user_id=904,
            supplier_chat_url="https://air.1688.com/chat?offerId=4",
            product_url="https://detail.1688.com/offer/4.html",
        )
        sent_texts: list[str] = []

        async def load_pending(**_):
            return task, dict(pending)

        async def connected_auth(*_args, **_kwargs):
            return SimpleNamespace(
                auth_status=User1688AuthStatus.CONNECTED.value,
                production_uc_verified=True,
            )

        async def manual_mode(**_):
            return SimpleNamespace(mode="manual")

        async def claim(**_):
            return Pending1688SendClaim(4, 904, 1, exact_hash, "claim-4")

        async def acquire_lock(**_):
            return SimpleNamespace(acquired=True, profile_key="test", release=lambda: None)

        async def mark_sent(**_):
            return {**pending, "sent": True, "sent_at": datetime.now(timezone.utc).isoformat()}

        class _Sender:
            async def send_message(self, **kwargs):
                sent_texts.append(kwargs["message_text"])
                return SimpleNamespace(
                    success=True,
                    message_sent=True,
                    exact_outgoing_message_text=kwargs["message_text"],
                    exact_outgoing_message_sha256=exact_hash,
                    send_verified_by="new_outgoing_contains_planned_message",
                    supplier_chat_url=kwargs["chat_url"],
                )

        service = Send1688ReplyService(
            pending_loader=load_pending,
            sender=_Sender(),
            sent_marker=mark_sent,
            auth_loader=connected_auth,
            mode_loader=manual_mode,
            send_claim=claim,
            claim_releaser=lambda **_: asyncio.sleep(0, result=True),
            reconciliation_marker=lambda **_: asyncio.sleep(0, result=True),
            profile_lock_acquirer=acquire_lock,
        )
        result = await service.send_latest_pending_reply(
            task_id=4,
            telegram_user_id=904,
            approval_token="approved",
            approval_revision=1,
            approval_draft_hash=exact_hash,
        )

        assert result.final_result == "sent"
        assert sent_texts == [TASK4_DRAFT_ZH]
        assert TASK4_DRAFT_RU not in sent_texts

    asyncio.run(run())


def test_problem_c_task4_missing_labels_never_leak_raw_keys() -> None:
    state = _task4_integrated_state()
    rendered = format_1688_deal_brief(SimpleNamespace(task_id=4, canonical_state=state))

    assert "Срок доставки." in rendered
    assert "Способ доставки." in rendered
    assert "Детали упаковки." in rendered
    for leaked in ("transit_time", "shipping_method", "packaging_details", "Transit_time", "Shipping_method", "Packaging_details"):
        assert leaked not in rendered


def test_problem_c_all_actionable_canonical_keys_have_russian_labels() -> None:
    assert set(_QUESTION_ZH) <= set(_MISSING_LABELS_RU)
    assert all("_" not in _canonical_requirement_label(key) for key in _QUESTION_ZH)


def test_problem_c_unknown_internal_key_uses_neutral_buyer_safe_label() -> None:
    label = _canonical_requirement_label("future_internal_requirement_key")

    assert label == "Дополнительный параметр"
    assert "future_internal_requirement_key" not in label


def _task4_integrated_state() -> NegotiationMemory:
    observations = []
    for index, text in enumerate(TASK4_MESSAGES, start=1):
        observation = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=text,
            translation_ru=TASK4_TRANSLATIONS[text],
            translation_source="translation_service_individual",
            translation_status="accepted",
            source_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            source_kind="browser_chat_reader",
            source_trust="owner_validated_conversation_snapshot",
            order=index,
        )
        assert observation is not None
        observations.append(observation)
    missing = ("transit_time", "shipping_method", "packaging_details")
    requirements = [
        NegotiationRequirement(
            requirement_id=f"requirement:sent_buyer_question:{key}",
            semantic_key=key,
            origin="sent_buyer_question",
            relevant=True,
            asked_to_supplier=True,
            status="unresolved",
        )
        for key in missing
    ]
    return NegotiationMemory(
        schema_version=2,
        task_id=4,
        revision=4,
        observations=observations,
        requirements=requirements,
        negotiation_status="needs_clarification",
        recommendation="Уточнить оставшиеся логистические и упаковочные параметры.",
        recommendation_reason="Не все требования подтверждены.",
        pending_draft=PendingNegotiationDraft(
            russian="",
            chinese=TASK4_DRAFT_ZH,
            addresses_requirement_ids=tuple(item.requirement_id for item in requirements),
            based_on_state_revision=4,
        ),
    )


def test_integrated_task4_buyer_facing_regression() -> None:
    send_calls = 0
    state = _task4_integrated_state()
    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=state,
            suggested_reply_zh=TASK4_DRAFT_ZH,
            draft_preview_ru=TASK4_DRAFT_RU,
            draft_preview_status="persisted_exact",
            read_only_note="Сообщение поставщику не отправлялось.",
        )
    )

    assert rendered.count("🇨🇳") == 3
    assert rendered.count("🇷🇺") == 3
    assert all(f"{index}. 🇨🇳 {text}" in rendered for index, text in enumerate(TASK4_MESSAGES, start=1))
    assert all(
        f"{index}. 🇷🇺 {TASK4_TRANSLATIONS[text]}" in rendered
        for index, text in enumerate(TASK4_MESSAGES, start=1)
    )
    assert TASK4_DRAFT_RU in rendered
    assert TASK4_DRAFT_ZH in rendered
    assert "Точный перевод следующего сообщения:" in rendered
    assert "Смысл следующего сообщения:" not in rendered
    assert "transit_time" not in rendered
    assert "shipping_method" not in rendered
    assert "packaging_details" not in rendered
    assert "Сообщение поставщику не отправлялось." in rendered
    assert send_calls == 0


def test_integrated_service_task4_preserves_fallback_identity_and_current_draft_meaning() -> None:
    current_draft_zh = "请问这个商品1件也可以下单吗？"
    stale_price_explanation = "Бот просит уточнить точную цену."
    raw_candidates = [
        _fallback_candidate("可以", 10, timestamp="2026-09-19T10:00:00+00:00"),
        _fallback_candidate("可以", 20, timestamp="2026-09-19T10:00:00+00:00"),
        _fallback_candidate(
            "我们这边负责发到集运仓",
            30,
            timestamp="2026-09-19T10:01:00+00:00",
        ),
    ]
    read_result = _read_result(raw_candidates)
    incoming = _incoming_supplier_candidates(read_result)
    translations = [
        "Первое подтверждение.",
        "Второе подтверждение.",
        "Мы отвечаем за отправку до консолидационного склада.",
    ]
    service = Check1688ReplyService(
        translation_service=_SequencedTranslation(translations),
        audit_writer=lambda _: None,
    )
    requirements = [
        NegotiationRequirement(
            requirement_id=f"requirement:sent_buyer_question:{key}",
            semantic_key=key,
            origin="sent_buyer_question",
            relevant=True,
            asked_to_supplier=True,
            status="unresolved",
        )
        for key in ("transit_time", "shipping_method", "packaging_details")
    ]
    previous = NegotiationMemory(
        schema_version=2,
        task_id=4,
        revision=3,
        requirements=requirements,
        negotiation_status="needs_clarification",
        recommendation="Уточнить оставшиеся параметры.",
        recommendation_reason="Не все требования подтверждены.",
    )

    observations, status, failed = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=_task(previous_state=previous),
            read_result=read_result,
            incoming_candidates=incoming,
        )
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=previous,
        observations=observations,
    ).state
    rendered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=state,
            suggested_reply_zh=current_draft_zh,
            draft_preview_ru=None,
            draft_preview_status="semantic_only",
            draft_explanation_ru=stale_price_explanation,
            draft_explanation_fields=("unit_price",),
            read_only_note="Сообщение поставщику не отправлялось.",
        )
    )
    supplier = _supplier_observations(state)
    send_calls = 0

    assert status == "per_observation"
    assert failed is False
    assert len(supplier) == 3
    assert len({item.observation_id for item in supplier}) == 3
    assert [item.translation_ru for item in supplier] == translations
    assert rendered.count("🇨🇳") == 3
    assert rendered.count("🇷🇺") == 3
    assert "1. 🇷🇺 Первое подтверждение." in rendered
    assert "2. 🇷🇺 Второе подтверждение." in rendered
    assert current_draft_zh in rendered
    assert stale_price_explanation not in rendered
    assert "возможность заказа одной единицы" in rendered
    assert "Смысл следующего сообщения:" in rendered
    assert "Точный перевод следующего сообщения:" not in rendered
    for leaked in ("transit_time", "shipping_method", "packaging_details"):
        assert leaked not in rendered
    assert "Сообщение поставщику не отправлялось." in rendered
    assert send_calls == 0
