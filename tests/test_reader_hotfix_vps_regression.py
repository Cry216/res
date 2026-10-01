"""Phase 1.1-R hotfix regression: reader placeholder rejection, supplier
message dedup, and the brief translation invariant — ported to the LIVE VPS
module APIs (bases sha256 recorded 2026-10-01, see backups/reader_hotfix_vps_20261001).

Phase 2A additions (2026-10-01, bases in backups/phase2a_20261001): draft
re-offer suppression for already-sent outbound texts, in-loop translation
dedup with the source=stored / source=in_loop gate lines, and the single
bounded no_result retry of the translation provider.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import app.browser.controller_1688 as controller
from app.bot.deal_brief import draft_matches_sent_outbound_text, format_1688_deal_brief
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    _dedupe_supplier_messages_by_text,
    _message_hash,
    _newest_supplier_text_needs_translation,
    _normalized_supplier_text_key,
    _sent_outbound_texts,
    _stored_supplier_translation_hashes,
    _supplier_messages_payload,
    _text_matches_any_sent_outbound,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    build_canonical_draft_guard_plan,
    build_negotiation_observation,
)
from app.services.negotiation_deal_brief_service import _saved_supplier_reply_texts
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis
from app.domain.negotiation_memory import (
    NegotiationMemory,
    NegotiationRequirement,
    PendingNegotiationDraft,
)

# 1688 renders this exact RU UI notice as a chat-shaped system bubble
# (~1118px wide plus ~386px variants) for message types the web client
# cannot display.  It is platform UI, never supplier speech.
PLACEHOLDER_RU = "Тип сообщения, который временно не поддерживается"
PLACEHOLDER_RU_MARKER = "тип сообщения, который временно не поддерживается"
SUPPLIER_ZH = "您好，包装尺寸30×20×12cm，毛重0.8kg，每箱40双，今天发货。"
SUPPLIER_ZH_TRANSLATION_RU = (
    "Здравствуйте, размеры упаковки 30×20×12 см, вес брутто 0.8 кг, "
    "40 пар в коробке, отправка сегодня."
)
SUPPLIER_RU = "Здравствуйте! Отправка в Казахстан есть, срок 5 дней."

CENTRAL_PANEL = {
    "x": 300,
    "y": 80,
    "left": 300,
    "top": 80,
    "right": 1000,
    "bottom": 700,
    "width": 700,
    "height": 620,
}
COMPOSER = {
    "x": 300,
    "y": 710,
    "left": 300,
    "top": 710,
    "right": 1000,
    "bottom": 850,
    "width": 700,
    "height": 140,
}


def _rect(left: int, top: int, right: int, bottom: int) -> dict[str, int]:
    return {
        "x": left,
        "y": top,
        "left": left,
        "top": top,
        "right": right,
        "bottom": bottom,
        "width": right - left,
        "height": bottom - top,
    }


def _candidate_from_raw(
    *,
    text: str,
    bubble_rect: dict[str, int],
    candidate_zone: str = "central_chat",
    candidate_source: str = "central_row",
    class_name: str = "message-item-line incoming",
) -> controller.BrowserChatMessageCandidate:
    raw: dict[str, Any] = {
        "text": text,
        "raw_text": text,
        "sender_guess": "unknown",
        "candidate_zone": candidate_zone,
        "candidate_source": candidate_source,
        "className": class_name,
        "owner_kind": "conversational_message",
        "owner_selector": "div.message-item-line.incoming",
        "owner_class": "message-item-line incoming",
        "message_type": "message",
        "bounding_box": bubble_rect,
        "bubble_rect": bubble_rect,
        "row_rect": _rect(310, bubble_rect["top"] - 4, 990, bubble_rect["bottom"] + 4),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "inside_central_panel": True,
        "is_displayed": True,
    }
    candidate = controller._chat_message_candidate_from_raw(
        raw,
        frame_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html",
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
    )
    assert candidate is not None
    return candidate


def test_placeholder_bubble_is_rejected_as_ui_text_marker() -> None:
    wide = _candidate_from_raw(text=PLACEHOLDER_RU, bubble_rect=_rect(340, 120, 1458, 180))
    narrow = _candidate_from_raw(text=PLACEHOLDER_RU, bubble_rect=_rect(340, 200, 726, 240))
    spaced = _candidate_from_raw(
        text="ТИП  сообщения, который временно не поддерживается",
        bubble_rect=_rect(340, 260, 726, 300),
    )

    assert controller._chat_reader_ui_placeholder_marker(PLACEHOLDER_RU) == PLACEHOLDER_RU_MARKER
    for candidate in (wide, narrow, spaced):
        assert controller._chat_reader_candidate_rejection_reason(candidate) == "ui_text_marker"


def test_placeholder_line_is_rejected_in_line_pipeline() -> None:
    assert (
        controller._chat_reader_line_rejection_reason(
            PLACEHOLDER_RU,
            metadata_names=set(),
            candidate_has_chinese=False,
        )
        == "ui_text_marker"
    )


def test_placeholder_is_never_kept_as_browser_translation_fallback() -> None:
    candidate = _candidate_from_raw(
        text=PLACEHOLDER_RU,
        bubble_rect=_rect(340, 120, 1458, 180),
        candidate_source="message_dom",
    )

    assert (
        controller._should_keep_browser_translation_fallback(
            candidate,
            original_message_captured=False,
        )
        is False
    )


def test_real_chinese_and_russian_supplier_text_stays_accepted() -> None:
    chinese = _candidate_from_raw(text=SUPPLIER_ZH, bubble_rect=_rect(340, 120, 930, 200))
    russian = _candidate_from_raw(text=SUPPLIER_RU, bubble_rect=_rect(340, 220, 930, 280))

    assert controller._chat_reader_candidate_rejection_reason(chinese) is None
    assert controller._chat_reader_candidate_rejection_reason(russian) is None


def test_supplier_messages_payload_dedupes_by_normalized_text() -> None:
    messages = [
        SimpleNamespace(text="Здравствуйте,  есть доставка?"),
        SimpleNamespace(text="здравствуйте, есть доставка?"),
        SimpleNamespace(text="Другое сообщение"),
        SimpleNamespace(text="   "),
    ]

    payload = _supplier_messages_payload(messages)

    assert [item["text"] for item in payload] == [
        "Здравствуйте,  есть доставка?",
        "Другое сообщение",
    ]
    assert [item["repeat_count"] for item in payload] == [2, 1]
    assert _normalized_supplier_text_key("  Здравствуйте,\tесть доставка? ") == (
        "здравствуйте, есть доставка?"
    )


def test_dedupe_keeps_first_occurrence_metadata() -> None:
    payload = [
        {"text": "первое", "message_hash": "hash_first", "timestamp": "t1"},
        {"text": "ПЕРВОЕ", "message_hash": "hash_second", "timestamp": "t2"},
    ]

    deduped = _dedupe_supplier_messages_by_text(payload)

    assert len(deduped) == 1
    assert deduped[0]["text"] == "первое"
    assert deduped[0]["message_hash"] == "hash_first"
    assert deduped[0]["timestamp"] == "t1"
    assert deduped[0]["repeat_count"] == 2


def _supplier_observation(
    *,
    raw_text: str,
    order: int,
    translation_ru: str | None = None,
    translation_status: str | None = None,
) -> Any:
    return build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text=raw_text,
        translation_ru=translation_ru,
        translation_source="translation_service_deterministic" if translation_ru else None,
        translation_status=translation_status if translation_ru else "unavailable",
        observed_at=datetime(2026, 9, 30, 17, 46, tzinfo=timezone.utc),
        order=order,
        source_hash=_message_hash(raw_text),
        source_kind="browser_chat_reader",
        source_scope="task:4:central_conversation",
        source_trust="owner_validated_conversation_snapshot",
    )


def _canonical_state(observations: list[Any]) -> dict[str, Any]:
    result = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    )
    return result.state.to_dict()


def test_brief_lists_translated_rows_once_and_omits_untranslated() -> None:
    state = _canonical_state(
        [
            _supplier_observation(
                raw_text=SUPPLIER_ZH,
                order=0,
                translation_ru=SUPPLIER_ZH_TRANSLATION_RU,
                translation_status="accepted",
            ),
            # The same greeting re-accepted by a later run as a second DOM
            # bubble: a second observation identity for the same text.
            _supplier_observation(raw_text=SUPPLIER_ZH, order=1),
            _supplier_observation(raw_text=SUPPLIER_RU, order=2),
            _supplier_observation(raw_text=PLACEHOLDER_RU, order=3),
        ]
    )
    outcome = SimpleNamespace(
        task_id=4,
        canonical_state=state,
        suggested_reply_zh=None,
        read_only_note="Сообщение поставщику не отправлялось.",
    )

    brief = format_1688_deal_brief(outcome)

    assert brief.count(f"🇨🇳 {SUPPLIER_ZH}") == 1
    assert f"🇷🇺 {SUPPLIER_ZH_TRANSLATION_RU}" in brief
    assert f"🇨🇳 {SUPPLIER_RU}" not in brief
    assert PLACEHOLDER_RU not in brief


def test_brief_dedupes_rows_differing_only_by_whitespace() -> None:
    # Storage-level cleaning collapses the whitespace variants to one text; the
    # repeated greeting accepted across runs must still render exactly once.
    state = _canonical_state(
        [
            _supplier_observation(
                raw_text="Да, отправляем в Казахстан.",
                order=0,
                translation_ru="Да, отправляем в Казахстан.",
                translation_status="accepted",
            ),
            _supplier_observation(
                raw_text="Да,  отправляем в Казахстан.",
                order=1,
                translation_ru="Да, отправляем в Казахстан.",
                translation_status="accepted",
            ),
        ]
    )
    outcome = SimpleNamespace(task_id=4, canonical_state=state, suggested_reply_zh=None)

    brief = format_1688_deal_brief(outcome)

    assert brief.count("🇨🇳 Да, отправляем в Казахстан.") == 1
    assert brief.count("🇷🇺 Да, отправляем в Казахстан.") == 1


def test_saved_supplier_reply_texts_dedupes_across_sources() -> None:
    task = SimpleNamespace(
        negotiation_memory_json=None,
        last_supplier_messages_json=[
            {"text": "Здравствуйте,  есть доставка"},
            {"text": "другое сообщение"},
        ],
    )
    pending = {"supplier_reply_text": "здравствуйте, есть доставка", "supplier_messages": ()}

    texts = _saved_supplier_reply_texts(task=task, pending=pending, check_context={})

    # First occurrence in scan order wins: the pending text precedes the
    # stored supplier messages, so the stored whitespace variant is the repeat.
    assert texts == ("здравствуйте, есть доставка", "другое сообщение")


def _stored_translation_state() -> dict[str, Any]:
    return _canonical_state(
        [
            _supplier_observation(
                raw_text=SUPPLIER_ZH,
                order=0,
                translation_ru=SUPPLIER_ZH_TRANSLATION_RU,
                translation_status="accepted",
            ),
        ]
    )


def test_stored_supplier_translation_hashes_match_accepted_observations() -> None:
    hashes = _stored_supplier_translation_hashes(_stored_translation_state())

    assert _message_hash(SUPPLIER_ZH) in hashes


def test_reconcile_translation_gate_respects_stored_and_deterministic_sources() -> None:
    newest_candidate = [SimpleNamespace(text=SUPPLIER_ZH)]
    no_stub = SimpleNamespace(translate_supplier_message=lambda text: SimpleNamespace(translated_text=None))
    deterministic_stub = SimpleNamespace(
        translate_supplier_message=lambda text: SimpleNamespace(translated_text="Перевод")
    )

    # No stored translation and no deterministic translation -> needs the AI call.
    assert (
        _newest_supplier_text_needs_translation(
            task=SimpleNamespace(negotiation_memory_json=None),
            incoming_candidates=newest_candidate,
            translation=no_stub,
        )
        is True
    )
    # Stored accepted translation for the same text -> never call the provider.
    assert (
        _newest_supplier_text_needs_translation(
            task=SimpleNamespace(negotiation_memory_json=_stored_translation_state()),
            incoming_candidates=newest_candidate,
            translation=no_stub,
        )
        is False
    )
    # Deterministic translation available -> never call the provider.
    assert (
        _newest_supplier_text_needs_translation(
            task=SimpleNamespace(negotiation_memory_json=None),
            incoming_candidates=newest_candidate,
            translation=deterministic_stub,
        )
        is False
    )
    # Nothing new to list -> no call at all.
    assert (
        _newest_supplier_text_needs_translation(
            task=SimpleNamespace(negotiation_memory_json=None),
            incoming_candidates=[],
            translation=no_stub,
        )
        is False
    )


# ---------------------------------------------------------------------------
# Phase 2A: draft-repeat suppression, in-loop translation dedup, no_result retry
# ---------------------------------------------------------------------------

SENT_ZH = "感谢您的回复。请问可以直接发货到哈萨克斯坦吗？谢谢。"
KAZAKHSTAN_QUESTION_ZH = "请问可以直接发货到哈萨克斯坦吗？"
NEXT_QUESTION_ZH = "请提供准确单价。"
REPLY_48H_ZH = "亲，我这边给您安排加急，一般48小时内发货。"
REPLY_48H_TRANSLATION_RU = "Срок отправки: до 48 часов."
GATE_LOGGER = "app.services.check_1688_reply_service"


def _analysis() -> NegotiationReplyAnalysis:
    return NegotiationReplyAnalysis(
        supplier_reply_summary_ru="Поставщик ответил по сроку отправки.",
        extracted_facts={},
        missing_info=[],
        risk_notes=[],
        deal_score=0,
        confidence={},
        decision="keep",
        reasoning_summary="r",
        recommended_next_step_ru=None,
        chinese_draft_reply=None,
    )


def _plan_state(*, pending_chinese: str, with_unit_price: bool = True) -> NegotiationMemory:
    requirements = [
        NegotiationRequirement(
            requirement_id="requirement:sent_buyer_question:direct_kazakhstan_shipping",
            semantic_key="direct_kazakhstan_shipping",
            origin="sent_buyer_question",
            relevant=True,
            asked_to_supplier=True,
            status="unresolved",
        )
    ]
    if with_unit_price:
        requirements.append(
            NegotiationRequirement(
                requirement_id="requirement:original_buyer_requirement:unit_price",
                semantic_key="unit_price",
                origin="original_buyer_requirement",
                relevant=True,
                asked_to_supplier=False,
                status="not_asked",
            )
        )
    return NegotiationMemory(
        schema_version=2,
        task_id=4,
        revision=2,
        requirements=requirements,
        pending_draft=PendingNegotiationDraft(
            russian="Спасибо за ответ.",
            chinese=pending_chinese,
            addresses_requirement_ids=(),
            based_on_state_revision=2,
        ),
    )


def test_guard_plan_excludes_already_sent_question_and_proposes_next_unsent() -> None:
    state = _plan_state(pending_chinese=SENT_ZH)

    unfiltered = build_canonical_draft_guard_plan(state)
    assert unfiltered.sent_question_fields == ()
    assert [slot.semantic_key for slot in unfiltered.actionable_question_slots] == [
        "direct_kazakhstan_shipping",
        "unit_price",
    ]
    assert unfiltered.fallback_draft_zh == SENT_ZH

    plan = build_canonical_draft_guard_plan(
        state,
        already_sent_question_texts=[SENT_ZH],
    )
    assert plan.sent_question_fields == ("direct_kazakhstan_shipping",)
    assert [slot.semantic_key for slot in plan.actionable_question_slots] == ["unit_price"]
    assert KAZAKHSTAN_QUESTION_ZH not in plan.fallback_draft_zh
    assert NEXT_QUESTION_ZH in plan.fallback_draft_zh


def test_guarded_draft_with_only_sent_question_is_suppressed() -> None:
    service = Check1688ReplyService(audit_writer=lambda payload: None)
    selection = asyncio.run(
        service._select_guarded_draft(
            supplier_messages=[],
            negotiation_memory=_plan_state(
                pending_chinese=SENT_ZH,
                with_unit_price=False,
            ),
            canonical_analysis=_analysis(),
            already_sent_texts=[SENT_ZH],
        )
    )

    assert selection.draft_already_sent is True
    assert selection.suggested_reply_zh == ""
    assert selection.suggested_reply_status == "already_sent_awaiting_supplier"


def test_guarded_draft_proposes_next_unsent_question_instead_of_sent_text() -> None:
    service = Check1688ReplyService(audit_writer=lambda payload: None)
    selection = asyncio.run(
        service._select_guarded_draft(
            supplier_messages=[],
            negotiation_memory=_plan_state(pending_chinese=SENT_ZH),
            canonical_analysis=_analysis(),
            already_sent_texts=[SENT_ZH],
        )
    )

    assert selection.draft_already_sent is False
    assert KAZAKHSTAN_QUESTION_ZH not in selection.suggested_reply_zh
    assert NEXT_QUESTION_ZH in selection.suggested_reply_zh


def test_persisted_pending_draft_matching_sent_text_is_suppressed() -> None:
    service = Check1688ReplyService(audit_writer=lambda payload: None)
    selection = asyncio.run(
        service._select_persisted_pending_draft(
            canonical_analysis=_analysis(),
            suggested_reply_zh=SENT_ZH,
            already_sent_texts=[SENT_ZH],
        )
    )

    assert selection.draft_already_sent is True
    assert selection.suggested_reply_zh == ""
    assert selection.suggested_reply_status == "already_sent_awaiting_supplier"


def test_sent_outbound_texts_collect_task_and_memory_sources() -> None:
    memory = SimpleNamespace(
        observations=[
            SimpleNamespace(
                actor="buyer",
                origin="sent_buyer_question",
                validity="active",
                raw_text="感谢您的回复。谢谢。",
            ),
            SimpleNamespace(
                actor="supplier",
                origin="supplier_reply",
                validity="active",
                raw_text="Это сообщение поставщика — не исходящее.",
            ),
            SimpleNamespace(
                actor="buyer",
                origin="sent_buyer_question",
                validity="invalidated",
                raw_text="Недействительное исходящее не учитывается.",
            ),
        ]
    )
    task = SimpleNamespace(sent_message_zh=SENT_ZH)

    texts = _sent_outbound_texts(task, memory)

    assert texts == (SENT_ZH, "感谢您的回复。谢谢。")
    # Normalized equality: surrounding whitespace is ignored, but an extra
    # inner space is a different text and must not match.
    assert _text_matches_any_sent_outbound(
        "  感谢您的回复。请问可以直接发货到哈萨克斯坦吗？谢谢。 ", texts
    )
    assert (
        _text_matches_any_sent_outbound(
            "感谢您的回复。 请问可以直接发货到哈萨克斯坦吗？谢谢。", texts
        )
        is False
    )
    assert _text_matches_any_sent_outbound(NEXT_QUESTION_ZH, texts) is False
    assert draft_matches_sent_outbound_text(SENT_ZH, SENT_ZH)
    assert not draft_matches_sent_outbound_text(NEXT_QUESTION_ZH, SENT_ZH)


def test_brief_renders_already_sent_note_without_send_suggestion() -> None:
    state = _stored_48h_state()
    outcome = SimpleNamespace(
        task_id=4,
        canonical_state=state,
        suggested_reply_zh=None,
        draft_already_sent=True,
    )

    brief = format_1688_deal_brief(outcome)

    assert "Этот вопрос уже отправлен — ожидаем ответа поставщика." in brief
    assert "/send_1688_reply" not in brief
    assert "Следующее сообщение на китайском" not in brief


def test_brief_with_fresh_draft_keeps_send_suggestion() -> None:
    state = _stored_48h_state()
    outcome = SimpleNamespace(
        task_id=4,
        canonical_state=state,
        suggested_reply_zh=NEXT_QUESTION_ZH + "谢谢。",
        draft_already_sent=False,
    )

    brief = format_1688_deal_brief(outcome)

    assert "/send_1688_reply 4" in brief


def test_pending_view_blocks_draft_equal_to_sent_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.bot.negotiation_1688 as negotiation_module

    monkeypatch.setattr(
        negotiation_module,
        "validate_pending_1688_reply_suggestion",
        lambda **kwargs: {"suggested_reply_text": SENT_ZH},
    )
    task = SimpleNamespace(task_id=4, sent_message_zh=SENT_ZH, telegram_user_id=1)

    blocked = negotiation_module.format_pending_1688_reply_result(
        task_id=4,
        task=task,
        pending={"suggested_reply_text": SENT_ZH},
    )
    assert "Этот вопрос уже отправлен — ожидаем ответа поставщика." in blocked
    assert "/send_1688_reply" not in blocked

    monkeypatch.setattr(
        negotiation_module,
        "validate_pending_1688_reply_suggestion",
        lambda **kwargs: {"suggested_reply_text": NEXT_QUESTION_ZH},
    )
    fresh = negotiation_module.format_pending_1688_reply_result(
        task_id=4,
        task=task,
        pending={"suggested_reply_text": NEXT_QUESTION_ZH},
    )
    assert "Этот вопрос уже отправлен" not in fresh


def _48h_candidates() -> list[Any]:
    # Two DOM rows of one supplier bubble: full reader-shaped candidates at
    # different vertical positions, exactly how 1688 renders a repeated text.
    return [
        _candidate_from_raw(text=REPLY_48H_ZH, bubble_rect=_rect(340, 120, 930, 200)),
        _candidate_from_raw(text=REPLY_48H_ZH, bubble_rect=_rect(340, 220, 930, 300)),
    ]


def _48h_read_result() -> Any:
    candidates = _48h_candidates()
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=4&touid=SupplierFour"
    )
    return controller.BrowserChatReadResult(
        success=True,
        messages=list(candidates),
        latest_supplier_messages=list(candidates),
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
    )


class _CountingTranslation:
    """Deterministic path never covers; async path answers after N calls."""

    def __init__(self, *, async_answer: str | None = "Отправим в Казахстан, да.") -> None:
        self.async_calls = 0
        self._async_answer = async_answer

    def translate_supplier_message(self, text: str) -> Any:
        return SimpleNamespace(translated_text=None)

    async def translate_supplier_message_async(self, text: str, context: str | None = None) -> Any:
        self.async_calls += 1
        return SimpleNamespace(translated_text=self._async_answer)


def test_translation_loop_binds_duplicate_rows_without_second_provider_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    translation = _CountingTranslation()
    service = Check1688ReplyService(translation_service=translation, audit_writer=lambda payload: None)

    observations, status, failed = asyncio.run(
        service._canonical_observations_with_individual_translations(
            task=SimpleNamespace(
                task_id=4,
                negotiation_memory_json=None,
                conditions=None,
                sent_message_ru=None,
                sent_message_zh=None,
                supplier_chat_url=None,
            ),
            read_result=_48h_read_result(),
            incoming_candidates=_48h_candidates(),
        )
    )

    # One provider call total: the second DOM row of the same text reuses the
    # in-loop accepted translation instead of calling Gemini again.
    assert translation.async_calls == 1
    assert failed is False
    assert status == "per_observation"
    ru_rows = [
        observation.translation_ru
        for observation in observations
        if observation.actor == "supplier"
        and observation.source_kind != "browser_translation_fallback"
    ]
    assert ru_rows == ["Отправим в Казахстан, да.", "Отправим в Казахстан, да."]


def test_translation_gate_binds_stored_translation_without_provider_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    translation = _CountingTranslation()
    service = Check1688ReplyService(translation_service=translation, audit_writer=lambda payload: None)
    memory_json = json.dumps(_stored_48h_state())

    with caplog.at_level(logging.INFO, logger=GATE_LOGGER):
        observations, status, failed = asyncio.run(
            service._canonical_observations_with_individual_translations(
                task=SimpleNamespace(
                    task_id=4,
                    negotiation_memory_json=memory_json,
                    conditions=None,
                    sent_message_ru=None,
                    sent_message_zh=None,
                    supplier_chat_url=None,
                ),
                read_result=_48h_read_result(),
                incoming_candidates=_48h_candidates(),
            )
        )

    assert translation.async_calls == 0
    assert failed is False
    assert "check_1688_reply_translation_gate source=stored" in caplog.text
    ru_rows = [
        observation.translation_ru
        for observation in observations
        if observation.actor == "supplier"
        and observation.source_kind != "browser_translation_fallback"
    ]
    assert ru_rows == [REPLY_48H_TRANSLATION_RU, REPLY_48H_TRANSLATION_RU]
    assert status == "deterministic"


def _stored_48h_state() -> dict[str, Any]:
    return _canonical_state(
        [
            build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=REPLY_48H_ZH,
                translation_ru=REPLY_48H_TRANSLATION_RU,
                translation_source="translation_service_individual",
                translation_status="accepted",
                observed_at=datetime(2026, 10, 1, 1, 6, tzinfo=timezone.utc),
                order=2,
                source_hash=_message_hash(REPLY_48H_ZH),
                source_kind="browser_chat_reader",
                source_scope="task:4:central_conversation",
                source_trust="owner_validated_conversation_snapshot",
            )
        ]
    )


def test_translation_no_result_retries_once_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.supplier_chat import translation_service as translation_module

    calls = {"gemini": 0}
    sleeps: list[float] = []

    async def fake_gemini(self: Any, text: str, context: str | None = None) -> str | None:
        calls["gemini"] += 1
        if calls["gemini"] >= 2:
            return "Готово к отправке в течение 48 часов."
        return None

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key=None, gemini_api_key="test-key"),
    )
    monkeypatch.setattr(translation_module.TranslationService, "_translate_with_gemini", fake_gemini)
    monkeypatch.setattr(translation_module.asyncio, "sleep", fake_sleep)

    result = asyncio.run(translation_module.TranslationService()._translate_with_configured_ai(REPLY_48H_ZH))

    assert result == "Готово к отправке в течение 48 часов."
    assert calls["gemini"] == 2
    assert sleeps == [translation_module._TRANSLATION_NO_RESULT_RETRY_DELAY_SECONDS]


def test_translation_no_result_gives_up_after_single_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.supplier_chat import translation_service as translation_module

    calls = {"gemini": 0}
    sleeps: list[float] = []

    async def fake_gemini(self: Any, text: str, context: str | None = None) -> str | None:
        calls["gemini"] += 1
        return None

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key=None, gemini_api_key="test-key"),
    )
    monkeypatch.setattr(translation_module.TranslationService, "_translate_with_gemini", fake_gemini)
    monkeypatch.setattr(translation_module.asyncio, "sleep", fake_sleep)

    result = asyncio.run(translation_module.TranslationService()._translate_with_configured_ai(REPLY_48H_ZH))

    assert result is None
    assert calls["gemini"] == 2
    assert sleeps == [translation_module._TRANSLATION_NO_RESULT_RETRY_DELAY_SECONDS]


def test_translation_without_providers_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.supplier_chat import translation_service as translation_module

    calls = {"gemini": 0}

    async def fake_gemini(self: Any, text: str, context: str | None = None) -> str | None:
        calls["gemini"] += 1
        return None

    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key=None, gemini_api_key=None),
    )
    monkeypatch.setattr(translation_module.TranslationService, "_translate_with_gemini", fake_gemini)

    result = asyncio.run(translation_module.TranslationService()._translate_with_configured_ai(REPLY_48H_ZH))

    assert result is None
    assert calls["gemini"] == 0


def test_send_path_refuses_draft_matching_sent_outbound_before_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.send_1688_reply_service as send_module
    from app.bot.negotiation_1688 import format_send_1688_reply_result

    class ExplodingSender:
        async def send_message(self, **kwargs: Any) -> Any:
            raise AssertionError("send must not be called for an already-sent draft")

    async def run() -> None:
        async def load_pending(*, task_id: int, telegram_user_id: int):
            task = SimpleNamespace(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                sent_message_zh=SENT_ZH,
                negotiation_memory_json=None,
                supplier_chat_url="https://air.1688.com/app/x/?offerId=4&touid=S",
                pending_draft_sent_at=None,
            )
            pending = {
                "task_id": task_id,
                "suggested_reply_text": SENT_ZH,
                "draft_revision": 3,
                "sent": False,
            }
            return task, pending

        service = send_module.Send1688ReplyService(pending_loader=load_pending, sender=ExplodingSender())
        outcome = await service.send_latest_pending_reply(task_id=4, telegram_user_id=1)

        assert outcome.final_result == "draft_already_sent"
        # The pending row is refused verbatim: nothing cleared, nothing altered.
        assert outcome.pending is not None
        assert outcome.pending["sent"] is False
        assert "sent_at" not in outcome.pending

        text = format_send_1688_reply_result(outcome)
        assert "Status: draft_already_sent" in text
        assert "Этот вопрос уже отправлен — ожидаем ответа поставщика." in text
        assert "No browser was opened. No message was sent." in text

    asyncio.run(run())


def test_send_path_proceeds_when_draft_differs_from_sent_outbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    import app.services.send_1688_reply_service as send_module
    from app.db.models import User1688AuthStatus

    calls = {"send": 0, "mark": 0}

    async def run() -> None:
        fresh_draft = NEXT_QUESTION_ZH + "谢谢。"

        class FakeSender:
            async def send_message(self, **kwargs: Any) -> Any:
                calls["send"] += 1
                return SimpleNamespace(
                    success=True,
                    message_sent=True,
                    error=None,
                    send_verified_by="new_outgoing_contains_planned_message",
                    inserted_text=kwargs["message_text"],
                    composer_text_after_insert=kwargs["message_text"],
                    send_clicked=True,
                    exact_outgoing_message_text=kwargs["message_text"],
                    exact_outgoing_message_sha256=hashlib.sha256(
                        kwargs["message_text"].encode("utf-8")
                    ).hexdigest(),
                    supplier_chat_url=kwargs["chat_url"],
                )

        async def load_pending(*, task_id: int, telegram_user_id: int):
            task = SimpleNamespace(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                sent_message_zh=SENT_ZH,
                negotiation_memory_json=None,
                supplier_chat_url="https://air.1688.com/app/x/?offerId=4&touid=S",
                pending_draft_sent_at=None,
                offer_id="4",
            )
            pending = {
                "task_id": task_id,
                "suggested_reply_text": fresh_draft,
                "draft_revision": 4,
                "sent": False,
            }
            return task, pending

        async def fake_auth_loader(telegram_user_id: int) -> Any:
            return SimpleNamespace(auth_status=User1688AuthStatus.CONNECTED.value)

        async def fake_mode_loader(**kwargs: Any) -> Any:
            return SimpleNamespace(mode="manual")

        async def fake_send_claim(**kwargs: Any) -> Any:
            return SimpleNamespace(claim_token="claim-1")

        async def fake_sent_marker(**kwargs: Any) -> Any:
            calls["mark"] += 1
            return {"sent": True, "sent_at": "2026-10-01T02:00:00+00:00"}

        async def fake_profile_lock(**kwargs: Any) -> Any:
            return SimpleNamespace(
                acquired=True,
                profile_key="profile",
                release=lambda: None,
            )

        service = send_module.Send1688ReplyService(
            pending_loader=load_pending,
            sender=FakeSender(),
            auth_loader=fake_auth_loader,
            mode_loader=fake_mode_loader,
            profile_lock_acquirer=fake_profile_lock,
            send_claim=fake_send_claim,
            sent_marker=fake_sent_marker,
        )
        monkeypatch.setattr(
            send_module,
            "resolve_browser_profile_identity",
            lambda uid: SimpleNamespace(commercial=False, telegram_user_id=uid, user_data_dir="x"),
        )

        outcome = await service.send_latest_pending_reply(
            task_id=4,
            telegram_user_id=1,
            approval_token="token-1",
            approval_revision=4,
            approval_draft_hash=hashlib.sha256(fresh_draft.encode("utf-8")).hexdigest(),
        )

        assert outcome.final_result == "sent"
        assert outcome.sent is True
        assert calls["send"] == 1
        assert calls["mark"] == 1

    asyncio.run(run())
