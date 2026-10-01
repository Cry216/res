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


def test_sent_outbound_texts_collect_canonical_memory_sources_only() -> None:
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

    # 2B-v3: raw task.sent_message_zh is creation-poisoned (the first-message
    # service writes the PLANNED draft there at task creation) and is never a
    # sent-record source; canonical memory observations stay authoritative.
    assert texts == ("感谢您的回复。谢谢。",)
    assert _sent_outbound_texts(task, None) == ()
    # Normalized equality: surrounding whitespace is ignored, but an extra
    # inner space is a different text and must not match.
    memory_with_sent = SimpleNamespace(
        observations=[
            SimpleNamespace(
                actor="buyer",
                origin="sent_buyer_question",
                validity="active",
                raw_text=SENT_ZH,
            )
        ]
    )
    sent_texts = _sent_outbound_texts(task, memory_with_sent)
    assert _text_matches_any_sent_outbound(f"  {SENT_ZH} ", sent_texts)
    assert (
        _text_matches_any_sent_outbound(
            "感谢您的回复。 请问可以直接发货到哈萨克斯坦吗？谢谢。", sent_texts
        )
        is False
    )
    assert _text_matches_any_sent_outbound(NEXT_QUESTION_ZH, sent_texts) is False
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
        # 2B-v3 battle shape (task 4): the refusal must key on the canonical
        # sent observation, never on raw task.sent_message_zh — the metadata
        # field here differs from the pending text on purpose.
        buyer_sent = build_negotiation_observation(
            actor="buyer",
            origin="sent_buyer_question",
            raw_text=SENT_ZH,
            source_kind="task_sent_message",
            source_trust="task_metadata",
        )
        memory_json = json.dumps(
            CanonicalNegotiationBrain()
            .ingest(task_id=4, previous_state=None, observations=[buyer_sent])
            .state.to_dict()
        )

        async def load_pending(*, task_id: int, telegram_user_id: int):
            task = SimpleNamespace(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                status="needs_review",
                sent_message_zh="感谢您的回复。谢谢。",
                negotiation_memory_json=memory_json,
                supplier_chat_url="https://air.1688.com/app/x/?offerId=4&touid=S",
                pending_draft_sent_at=None,
            )
            pending = {
                "task_id": task_id,
                "suggested_reply_text": SENT_ZH,
                "draft_revision": 3,
                "draft_kind": "reply",
                "sent": False,
            }
            return task, pending

        service = send_module.Send1688ReplyService(pending_loader=load_pending, sender=ExplodingSender())
        outcome = await service.send_latest_pending_reply(task_id=4, telegram_user_id=1)

        assert outcome.final_result == "draft_already_sent"
        assert outcome.error == "pending_reply_text_matches_sent_outbound"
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


# --- Phase 2B additions (2026-10-01): owner-in-the-loop negotiation intelligence.
# Bases in backups/phase2b_20261001.  Positive AND negative answer recognition,
# /data owner observations, draft answer part with the fixed evasive default,
# and the conditional transit-warehouse follow-up slot.

from app.services.check_1688_reply_service import (
    _canonical_pending_state_text,
    _pending_canonical_revision_stale,
)
from app.services.negotiation_brain_service import (
    EVASIVE_ANSWER_RU,
    supplier_question_topics_waiting_owner_data,
    EVASIVE_ANSWER_ZH,
    owner_topic_answers,
    parse_owner_data_entries,
)

_2B_SCOPE = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=4"
_2B_SNAPSHOT = "snapshot-phase2b"

BUYER_KZ_QUESTION_ZH = "请问可以直接发货到哈萨克斯坦吗？"
SUPPLIER_NEGATIVE_SHORT_ZH = "不能哦亲"
SUPPLIER_ONLY_DOMESTIC_ZH = "我们只发国内快递"
SUPPLIER_FORWARDER_POSITIVE_ZH = "可以发到到您的转运仓库"
SUPPLIER_GREETING_QUESTIONS_ZH = "您好，请问您需要多少数量？什么时候要货？"


def _2b_conversation_observation(
    *,
    actor: str,
    origin: str,
    text: str,
    order: int,
    at: str,
    translation_ru: str | None = None,
) -> Any:
    observation = build_negotiation_observation(
        actor=actor,
        origin=origin,
        raw_text=text,
        translation_ru=translation_ru,
        observed_at=at,
        order=order,
        source_kind="browser_chat_reader",
        source_scope=_2B_SCOPE,
        source_snapshot_id=_2B_SNAPSHOT,
        source_trust="owner_validated_conversation_snapshot",
        source_hash=f"2b-hash-{order}",
    )
    assert observation is not None
    return observation


def _2b_owner_observation(text: str, *, order: int = 90) -> Any:
    observation = build_negotiation_observation(
        actor="buyer",
        origin="owner_provided",
        raw_text=text,
        observed_at="2026-10-01T09:00:00+00:00",
        order=order,
        source_kind="telegram_owner_input",
        source_trust="owner_direct_input",
    )
    assert observation is not None
    return observation


def _2b_battle_conversation() -> list[Any]:
    """Task-4 battle shape: buyer KZ question, negative answer, forwarder offer."""

    return [
        _2b_conversation_observation(
            actor="buyer",
            origin="sent_buyer_question",
            text=BUYER_KZ_QUESTION_ZH,
            order=1,
            at="2026-10-01T05:00:00+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_NEGATIVE_SHORT_ZH,
            order=2,
            at="2026-10-01T05:03:00+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_ONLY_DOMESTIC_ZH,
            order=3,
            at="2026-10-01T05:03:10+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_FORWARDER_POSITIVE_ZH,
            order=4,
            at="2026-10-01T05:03:20+00:00",
        ),
    ]


def _2b_ingest(observations: list[Any]) -> Any:
    return CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    )


def test_negative_short_answer_closes_direct_kz_requirement() -> None:
    result = _2b_ingest(_2b_battle_conversation())
    facts = {fact.semantic_key: fact for fact in result.state.supplier_facts}

    direct = facts["direct_kazakhstan_shipping"]
    assert direct.normalized_value is False
    assert direct.status == "confirmed"
    # The answer text is recorded as evidence on the fact.
    assert SUPPLIER_NEGATIVE_SHORT_ZH in direct.raw_value

    requirement = next(
        item
        for item in result.state.requirements
        if item.semantic_key == "direct_kazakhstan_shipping"
        and item.origin == "sent_buyer_question"
    )
    assert requirement.status == "confirmed"

    plan = build_canonical_draft_guard_plan(result.state)
    assert "direct_kazakhstan_shipping" not in [
        slot.semantic_key for slot in plan.actionable_question_slots
    ]


def test_only_domestic_answer_is_a_negative_direct_shipping_fact() -> None:
    result = _2b_ingest(_2b_battle_conversation())
    facts = {fact.semantic_key: fact for fact in result.state.supplier_facts}
    assert facts["direct_kazakhstan_shipping"].normalized_value is False
    assert SUPPLIER_ONLY_DOMESTIC_ZH in facts["direct_kazakhstan_shipping"].raw_value


def test_forwarder_offer_stays_confirmed_positive() -> None:
    result = _2b_ingest(_2b_battle_conversation())
    facts = {fact.semantic_key: fact for fact in result.state.supplier_facts}
    assert facts["china_forwarder_shipping"].normalized_value is True


def test_hypothetical_kz_clause_does_not_close_direct_shipping() -> None:
    observation = _2b_conversation_observation(
        actor="supplier",
        origin="supplier_reply",
        text="如果可以直接发货到哈萨克斯坦就好了",
        order=1,
        at="2026-10-01T05:03:00+00:00",
    )
    result = _2b_ingest([observation])
    facts = {fact.semantic_key: fact for fact in result.state.supplier_facts}
    assert "direct_kazakhstan_shipping" not in facts


def test_positive_domestic_phrase_is_not_a_negative_direct_answer() -> None:
    observation = _2b_conversation_observation(
        actor="supplier",
        origin="supplier_reply",
        text="国内快递我们可以发的",
        order=1,
        at="2026-10-01T05:03:00+00:00",
    )
    result = _2b_ingest([observation])
    facts = {fact.semantic_key: fact for fact in result.state.supplier_facts}
    assert "direct_kazakhstan_shipping" not in facts


def test_forwarder_clause_negatives_and_problem_guard() -> None:
    negative = _2b_ingest(
        [
            _2b_conversation_observation(
                actor="supplier",
                origin="supplier_reply",
                text="我们没有转运仓库",
                order=1,
                at="2026-10-01T05:03:00+00:00",
            )
        ]
    )
    facts = {fact.semantic_key: fact for fact in negative.state.supplier_facts}
    assert facts["china_forwarder_shipping"].normalized_value is False

    positive = _2b_ingest(
        [
            _2b_conversation_observation(
                actor="supplier",
                origin="supplier_reply",
                text="转运仓库没有问题",
                order=1,
                at="2026-10-01T05:03:00+00:00",
            )
        ]
    )
    facts = {fact.semantic_key: fact for fact in positive.state.supplier_facts}
    assert facts["china_forwarder_shipping"].normalized_value is True


def test_owner_data_entries_parse_key_value_pairs() -> None:
    entries, unrecognized = parse_owner_data_entries("количество=100, срок=2 недели")
    assert unrecognized == []
    by_key = {entry.semantic_key: entry for entry in entries}
    assert by_key["quantity_context"].value_text == "100"
    assert by_key["quantity_context"].chinese == "数量：100"
    assert by_key["lead_time"].value_text == "2 недели"
    assert by_key["lead_time"].chinese == "交货期：2周"


def test_owner_address_value_survives_inner_comma() -> None:
    entries, unrecognized = parse_owner_data_entries("адрес=ул. Ленина 5, офис 3")
    assert unrecognized == []
    assert len(entries) == 1
    assert entries[0].semantic_key == "transit_warehouse_address"
    assert entries[0].value_text == "ул. Ленина 5, офис 3"
    assert entries[0].chinese == "转运仓库地址：ул. Ленина 5, офис 3"


def test_owner_data_unrecognized_fragments_are_reported() -> None:
    entries, unrecognized = parse_owner_data_entries("привет как дела")
    assert entries == []
    assert unrecognized == ["привет как дела"]


def test_owner_observation_changes_semantics_without_touching_requirements() -> None:
    base = _2b_ingest(_2b_battle_conversation())
    with_owner = _2b_ingest([*_2b_battle_conversation(), _2b_owner_observation("количество=100")])

    base_keys = {(item.origin, item.semantic_key) for item in base.state.requirements}
    owner_keys = {(item.origin, item.semantic_key) for item in with_owner.state.requirements}
    assert base_keys == owner_keys
    assert with_owner.state.supplier_facts == base.state.supplier_facts

    answers = owner_topic_answers(with_owner.state)
    assert answers["quantity_context"].value_text == "100"
    # The owner data bump must be visible as a semantic change for the revision.
    assert with_owner.state.revision >= base.state.revision


def _2b_draft_conversation(*owner_extra: Any) -> list[Any]:
    return [
        _2b_conversation_observation(
            actor="buyer",
            origin="original_buyer_requirement",
            text="мне нужна точная цена",
            order=1,
            at="2026-10-01T04:50:00+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_GREETING_QUESTIONS_ZH,
            translation_ru="Здравствуйте, какое вам нужно количество? Когда нужна поставка?",
            order=2,
            at="2026-10-01T04:55:00+00:00",
        ),
        *owner_extra,
    ]


def test_draft_answers_supplier_questions_from_owner_data() -> None:
    result = _2b_ingest(
        _2b_draft_conversation(_2b_owner_observation("количество=100, срок=2 недели"))
    )
    state = result.state

    plan = build_canonical_draft_guard_plan(state)
    assert "数量：100" in plan.fallback_draft_zh
    assert "交货期：2周" in plan.fallback_draft_zh
    assert EVASIVE_ANSWER_ZH not in plan.fallback_draft_zh
    # The draft still appends the next UNSENT canonical question.
    assert "请提供准确单价" in plan.fallback_draft_zh
    assert state.pending_draft is not None
    assert "Количество: 100" in state.pending_draft.russian
    assert "Срок отправки: 2 недели" in state.pending_draft.russian


def test_draft_uses_fixed_evasive_default_without_owner_data() -> None:
    result = _2b_ingest(_2b_draft_conversation())
    plan = build_canonical_draft_guard_plan(result.state)

    assert EVASIVE_ANSWER_ZH in plan.fallback_draft_zh
    assert "数量：" not in plan.fallback_draft_zh
    assert result.state.pending_draft is not None
    assert EVASIVE_ANSWER_RU in result.state.pending_draft.russian


def test_unrenderable_owner_value_falls_back_to_evasive() -> None:
    result = _2b_ingest(
        _2b_draft_conversation(_2b_owner_observation("срок=как можно быстрее"))
    )
    plan = build_canonical_draft_guard_plan(result.state)

    answers = owner_topic_answers(result.state)
    assert answers["lead_time"].chinese is None
    assert EVASIVE_ANSWER_ZH in plan.fallback_draft_zh


def test_brief_lists_waiting_owner_topics_with_data_hint() -> None:
    without_owner = _2b_ingest(_2b_draft_conversation())
    brief = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=without_owner.state.to_dict(),
            suggested_reply_zh=None,
            draft_already_sent=False,
        )
    )
    assert "Поставщик ждёт от тебя:" in brief
    assert "/data 4 количество=<значение>" in brief

    with_owner = _2b_ingest(
        _2b_draft_conversation(_2b_owner_observation("количество=100, срок=2 недели"))
    )
    brief_answered = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=with_owner.state.to_dict(),
            suggested_reply_zh=None,
            draft_already_sent=False,
        )
    )
    assert "Поставщик ждёт от тебя:" not in brief_answered


def test_brief_draft_meaning_shows_owner_answer_in_russian() -> None:
    result = _2b_ingest(
        _2b_draft_conversation(_2b_owner_observation("количество=100, срок=2 недели"))
    )
    plan = build_canonical_draft_guard_plan(result.state)
    brief = format_1688_deal_brief(
        SimpleNamespace(
            task_id=4,
            canonical_state=result.state.to_dict(),
            suggested_reply_zh=plan.fallback_draft_zh,
            draft_already_sent=False,
        )
    )
    assert "Количество: 100" in brief
    assert "Следующее сообщение на китайском" in brief
    assert "数量：100" in brief


def test_transit_warehouse_followup_proposed_after_negative_direct_answer() -> None:
    result = _2b_ingest(_2b_battle_conversation())
    plan = build_canonical_draft_guard_plan(result.state)

    assert "transit_warehouse_logistics" in [
        slot.semantic_key for slot in plan.actionable_question_slots
    ]
    assert "请问可以发货到我们指定的转运仓库吗" in plan.fallback_draft_zh
    assert "发货到转运仓库的国内运费" in plan.fallback_draft_zh


def test_transit_warehouse_followup_includes_owner_address() -> None:
    result = _2b_ingest(
        [*_2b_battle_conversation(), _2b_owner_observation("адрес=Жибек Жолы 5")]
    )
    plan = build_canonical_draft_guard_plan(result.state)

    slot = next(
        slot
        for slot in plan.actionable_question_slots
        if slot.semantic_key == "transit_warehouse_logistics"
    )
    assert "仓库地址：Жибек Жолы 5。" in slot.canonical_question_zh
    assert "仓库地址：Жибек Жолы 5。" in plan.fallback_draft_zh


def test_transit_warehouse_followup_not_proposed_while_direct_question_open() -> None:
    result = _2b_ingest(
        [
            _2b_conversation_observation(
                actor="supplier",
                origin="supplier_reply",
                text=SUPPLIER_FORWARDER_POSITIVE_ZH,
                order=1,
                at="2026-10-01T05:03:00+00:00",
            )
        ]
    )
    plan = build_canonical_draft_guard_plan(result.state)
    assert "transit_warehouse_logistics" not in [
        slot.semantic_key for slot in plan.actionable_question_slots
    ]


def test_transit_warehouse_followup_not_proposed_without_forwarder_fact() -> None:
    result = _2b_ingest(
        [
            _2b_conversation_observation(
                actor="buyer",
                origin="sent_buyer_question",
                text=BUYER_KZ_QUESTION_ZH,
                order=1,
                at="2026-10-01T05:00:00+00:00",
            ),
            _2b_conversation_observation(
                actor="supplier",
                origin="supplier_reply",
                text=SUPPLIER_NEGATIVE_SHORT_ZH,
                order=2,
                at="2026-10-01T05:03:00+00:00",
            ),
        ]
    )
    plan = build_canonical_draft_guard_plan(result.state)
    assert "transit_warehouse_logistics" not in [
        slot.semantic_key for slot in plan.actionable_question_slots
    ]


def test_transit_warehouse_followup_suppressed_when_already_sent() -> None:
    result = _2b_ingest(_2b_battle_conversation())
    sent_followup = (
        "感谢您的回复。请问可以发货到我们指定的转运仓库吗？"
        "如果可以，发货到转运仓库的国内运费是多少？谢谢。"
    )
    plan = build_canonical_draft_guard_plan(
        result.state,
        already_sent_question_texts=[sent_followup],
    )

    assert "transit_warehouse_logistics" not in [
        slot.semantic_key for slot in plan.actionable_question_slots
    ]
    assert "请问可以发货到我们指定的转运仓库吗" not in plan.fallback_draft_zh


def test_stale_pending_revision_detector() -> None:
    memory = SimpleNamespace(
        revision=3,
        pending_draft=PendingNegotiationDraft(
            russian="r",
            chinese="感谢您的回复。谢谢。",
            addresses_requirement_ids=(),
            based_on_state_revision=3,
        ),
    )
    stale_task = SimpleNamespace(
        pending_suggested_reply_json={"canonical_state_revision": 2},
    )
    fresh_task = SimpleNamespace(
        pending_suggested_reply_json={"canonical_state_revision": 3},
    )
    missing_task = SimpleNamespace(pending_suggested_reply_json={})

    assert _pending_canonical_revision_stale(stale_task, memory) is True
    assert _pending_canonical_revision_stale(fresh_task, memory) is False
    assert _pending_canonical_revision_stale(missing_task, memory) is False
    assert _canonical_pending_state_text(memory) == "感谢您的回复。谢谢。"


def test_request_form_greeting_topics_are_detected_without_question_mark() -> None:
    """The 1688 auto-greeting requests data politely (no "?"): 订单数量 + 交货时间."""

    greeting = (
        "您好！感谢您对我们产品的关注。请告诉我们您的订单数量和交货时间要求，"
        "我们将核实库存并尽快为您安排发货。"
    )
    observations = [
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=greeting,
            translation_ru=(
                "Здравствуйте! Спасибо за интерес к нашему товару. Сообщите количество "
                "в заказе и желаемые сроки доставки."
            ),
            order=1,
            at="2026-10-01T04:40:00+00:00",
        ),
        _2b_conversation_observation(
            actor="buyer",
            origin="sent_buyer_question",
            text=BUYER_KZ_QUESTION_ZH,
            order=2,
            at="2026-10-01T05:00:00+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_NEGATIVE_SHORT_ZH,
            order=3,
            at="2026-10-01T05:03:00+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_ONLY_DOMESTIC_ZH,
            order=4,
            at="2026-10-01T05:03:10+00:00",
        ),
        _2b_conversation_observation(
            actor="supplier",
            origin="supplier_reply",
            text=SUPPLIER_FORWARDER_POSITIVE_ZH,
            order=5,
            at="2026-10-01T05:03:20+00:00",
        ),
    ]

    result = _2b_ingest(observations)
    waiting = supplier_question_topics_waiting_owner_data(result.state)
    assert "quantity_context" in waiting
    assert "lead_time" in waiting
    assert "transit_warehouse_address" in waiting

    plan = build_canonical_draft_guard_plan(result.state)
    assert EVASIVE_ANSWER_ZH in plan.fallback_draft_zh
    assert "请问可以发货到我们指定的转运仓库吗" in plan.fallback_draft_zh

    with_owner = _2b_ingest(
        [*observations, _2b_owner_observation("количество=100, срок=2 недели")]
    )
    plan_answered = build_canonical_draft_guard_plan(with_owner.state)
    assert "数量：100" in plan_answered.fallback_draft_zh
    assert "交货期：2周" in plan_answered.fallback_draft_zh
    assert EVASIVE_ANSWER_ZH not in plan_answered.fallback_draft_zh


# --- Phase 2B-v2 additions (2026-10-01): hash-set new-reply detection,
# reconcile-path translation of invisible untranslated rows (bounded newest 3),
# the brief "Ожидают перевода" marker, and the transit-warehouse topic linkage.

from app.services.check_1688_reply_service import (
    _message_text,
    _previously_seen_supplier_hashes,
    _unseen_supplier_candidates,
)
from app.services.negotiation_brain_service import canonical_untranslated_supplier_texts

_2BV2_CHAT_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    "def_cbu_web_im/?offerId=4&touid=SupplierFour"
)
# Battle task-4 shape: the supplier's fresh reply (17:36) scanned in a later
# run whose DOM order values are incomparable with the stored 17:22 bubble.
_2BV2_SEEN_ZH = SUPPLIER_FORWARDER_POSITIVE_ZH
_2BV2_NEW_ZH = "都是5元的基础运费的，偏远地区20起步另算的"
_2BV2_NEW_RU = "Базовая стоимость доставки 5 юаней, отдалённые районы — от 20 отдельно."


class _StaticBrowser:
    def __init__(self, read_result: Any) -> None:
        self.read_result = read_result
        self.read_calls = 0

    async def read_chat_messages(self, **kwargs: Any) -> Any:
        self.read_calls += 1
        return self.read_result

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        return True


class _NoRewriteAnalyzer:
    """Forces the deterministic canonical fallback; never touches a provider."""


def _2bv2_task(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "task_id": 4,
        "telegram_user_id": 77,
        "product_url": "https://detail.1688.com/offer/4.html",
        "supplier_url": None,
        "supplier_chat_url": _2BV2_CHAT_URL,
        "sent_message_zh": BUYER_KZ_QUESTION_ZH,
        "sent_message_ru": None,
        "conditions": None,
        "negotiation_memory_json": None,
        "last_check_result_json": None,
        "last_supplier_messages_json": None,
        "pending_suggested_reply_json": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _2bv2_read_result(candidates: list[Any]) -> Any:
    return controller.BrowserChatReadResult(
        success=True,
        messages=list(candidates),
        latest_supplier_messages=list(candidates),
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=_2BV2_CHAT_URL,
        raw_url_loaded=True,
        current_url_raw_for_validation=_2BV2_CHAT_URL,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
        final_readiness_reason="ready",
    )


def _2bv2_seen_state() -> dict[str, Any]:
    # The older 17:22 bubble was already translated by an earlier check.
    return _canonical_state(
        [
            _supplier_observation(
                raw_text=_2BV2_SEEN_ZH,
                order=490000,
                translation_ru="Можем отправить на ваш трансферный склад",
                translation_status="accepted",
            ),
        ]
    )


def test_new_reply_detection_is_hash_set_not_dom_order() -> None:
    task = _2bv2_task(
        negotiation_memory_json=json.dumps(_2bv2_seen_state()),
        last_check_result_json={
            "last_seen_supplier_message_hash": _message_hash(_2BV2_SEEN_ZH)
        },
    )
    seen = _previously_seen_supplier_hashes(task)
    assert _message_hash(_2BV2_SEEN_ZH) in seen
    assert _message_hash(_2BV2_NEW_ZH) not in seen

    # Candidate list in battle order: the NEW text first, the older already
    # seen bubble last — position must not decide newness.
    new_candidate = _candidate_from_raw(text=_2BV2_NEW_ZH, bubble_rect=_rect(340, 120, 930, 200))
    seen_candidate = _candidate_from_raw(
        text=_2BV2_SEEN_ZH, bubble_rect=_rect(340, 220, 930, 300)
    )
    unseen = _unseen_supplier_candidates([new_candidate, seen_candidate], seen)
    assert [_message_text(message) for message in unseen] == [_2BV2_NEW_ZH]

    # A fresh task without any state sees nothing as previously known.
    assert _previously_seen_supplier_hashes(_2bv2_task()) == frozenset()


def test_check_reply_detects_lower_order_new_reply_and_translates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    task = _2bv2_task(
        negotiation_memory_json=json.dumps(_2bv2_seen_state()),
        last_check_result_json={
            "last_seen_supplier_message_hash": _message_hash(_2BV2_SEEN_ZH)
        },
    )

    async def fake_get_task(*, task_id: int) -> Any:
        return task

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task", fake_get_task
    )
    translation = _CountingTranslation(async_answer=_2BV2_NEW_RU)
    captured: dict[str, Any] = {}
    saved_memory: dict[str, Any] = {}

    async def fake_memory_saver(*, task_id: int, memory: Any, updated_at: Any = None) -> Any:
        saved_memory["state"] = memory
        return memory

    async def fake_context_saver(
        *,
        task_id: int,
        supplier_messages: list[Any],
        check_result: dict[str, Any],
        checked_at: Any = None,
    ) -> bool:
        captured["check_result"] = check_result
        return True

    async def fake_draft_saver(**kwargs: Any) -> dict[str, Any]:
        captured["draft"] = kwargs
        return {"saved": True}

    # Battle scan order: the new text sits BEFORE the older stored bubble, and
    # the own sent message is not part of this scan at all — the legacy
    # positional window would have returned nothing.
    new_candidate = _candidate_from_raw(text=_2BV2_NEW_ZH, bubble_rect=_rect(340, 120, 930, 200))
    seen_candidate = _candidate_from_raw(
        text=_2BV2_SEEN_ZH, bubble_rect=_rect(340, 220, 930, 300)
    )
    service = Check1688ReplyService(
        browser_controller=_StaticBrowser(_2bv2_read_result([new_candidate, seen_candidate])),
        analyzer=_NoRewriteAnalyzer(),
        translation_service=translation,
        check_context_saver=fake_context_saver,
        negotiation_memory_saver=fake_memory_saver,
        suggested_reply_saver=fake_draft_saver,
        audit_writer=lambda payload: captured.update(audit=payload),
    )

    outcome = asyncio.run(service.check_reply(task_id=4, telegram_user_id=77))

    assert outcome.final_result == "reply_found"
    assert outcome.newest_incoming_hash == _message_hash(_2BV2_NEW_ZH)
    # The brief translation projection joins every stored supplier translation:
    # the fresh one plus the older stored row.
    assert _2BV2_NEW_RU in (outcome.translation_ru or "")
    assert "Можем отправить на ваш трансферный склад" in (outcome.translation_ru or "")
    assert translation.async_calls == 1
    assert captured["audit"]["new_reply_detection"] == "hash_set"
    assert captured["audit"]["unseen_supplier_candidates_count"] == 1
    assert captured["check_result"]["newest_incoming_text"] == _2BV2_NEW_ZH
    assert canonical_untranslated_supplier_texts(saved_memory["state"]) == ()


def test_check_reply_no_new_reply_reconcile_translates_once_then_stops(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    # Battle aftermath: the 17:36 reply was ingested UNTRANSLATED by an earlier
    # check, so its hash is already seen — the reconcile path must translate it.
    untranslated_state = _canonical_state(
        [
            _supplier_observation(raw_text=_2BV2_NEW_ZH, order=70000),
        ]
    )
    task = _2bv2_task(
        negotiation_memory_json=json.dumps(untranslated_state),
        last_check_result_json={"last_seen_supplier_message_hash": _message_hash(_2BV2_NEW_ZH)},
    )

    async def fake_get_task(*, task_id: int) -> Any:
        return task

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task", fake_get_task
    )
    translation = _CountingTranslation(async_answer=_2BV2_NEW_RU)
    captured: dict[str, Any] = {}
    saved_memory: dict[str, Any] = {}

    async def fake_memory_saver(*, task_id: int, memory: Any, updated_at: Any = None) -> Any:
        saved_memory["state"] = memory
        return memory

    async def fake_context_saver(
        *,
        task_id: int,
        supplier_messages: list[Any],
        check_result: dict[str, Any],
        checked_at: Any = None,
    ) -> bool:
        captured["check_result"] = check_result
        return True

    candidate = _candidate_from_raw(text=_2BV2_NEW_ZH, bubble_rect=_rect(340, 120, 930, 200))
    service = Check1688ReplyService(
        browser_controller=_StaticBrowser(_2bv2_read_result([candidate])),
        analyzer=_NoRewriteAnalyzer(),
        translation_service=translation,
        check_context_saver=fake_context_saver,
        negotiation_memory_saver=fake_memory_saver,
        suggested_reply_saver=lambda **kwargs: {"saved": True},
        audit_writer=lambda payload: captured.update(audit=payload),
    )

    outcome = asyncio.run(service.check_reply(task_id=4, telegram_user_id=77))

    assert outcome.final_result == "no_new_reply"
    assert translation.async_calls == 1
    assert captured["audit"]["reconcile_translation_status"] == "per_observation"
    assert captured["audit"]["canonical_untranslated_supplier_count"] == 0
    assert canonical_untranslated_supplier_texts(saved_memory["state"]) == ()

    # Second run over the healed state: the stored translation gate answers
    # without any provider call (duplicate suppression).
    task.negotiation_memory_json = json.dumps(saved_memory["state"].to_dict())
    outcome_again = asyncio.run(service.check_reply(task_id=4, telegram_user_id=77))
    assert outcome_again.final_result == "no_new_reply"
    assert translation.async_calls == 1


def test_reconcile_translation_bound_translates_newest_three_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    texts = [f"Сообщение поставщика номер {index}" for index in range(1, 6)]
    candidates = []
    for index, text in enumerate(texts):
        candidate = _candidate_from_raw(text=text, bubble_rect=_rect(340, 120 + index * 80, 930, 180 + index * 80))
        candidates.append(candidate)
    translation = _CountingTranslation(async_answer="перевод")
    service = Check1688ReplyService(
        translation_service=translation,
        audit_writer=lambda payload: None,
    )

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
            read_result=_2bv2_read_result(candidates),
            incoming_candidates=candidates,
            max_fresh_translation_attempts=3,
        )
    )

    assert translation.async_calls == 3
    assert failed is False
    assert status == "per_observation"
    bound = [
        observation
        for observation in observations
        if observation.actor == "supplier"
        and observation.source_kind != "browser_translation_fallback"
        and observation.translation_ru
    ]
    # Exactly the newest three texts carry a translation; the two oldest stay
    # visibly untranslated (brief marker), never provider-flooded.
    assert len(bound) == 3


def test_brief_marks_untranslated_rows_instead_of_dropping_silently() -> None:
    state = _canonical_state(
        [
            _supplier_observation(
                raw_text=SUPPLIER_ZH,
                order=0,
                translation_ru=SUPPLIER_ZH_TRANSLATION_RU,
                translation_status="accepted",
            ),
            _supplier_observation(raw_text=_2BV2_NEW_ZH, order=1),
            _supplier_observation(raw_text=PLACEHOLDER_RU, order=2),
        ]
    )
    brief = format_1688_deal_brief(
        SimpleNamespace(task_id=4, canonical_state=state, suggested_reply_zh=None)
    )

    assert "Ожидают перевода: 1 сообщение" in brief
    assert f"🇨🇳 {SUPPLIER_ZH}" in brief
    assert f"🇷🇺 {SUPPLIER_ZH_TRANSLATION_RU}" in brief
    # UI placeholders never count as untranslated supplier speech.
    assert PLACEHOLDER_RU not in brief


def test_brief_message_plural_forms() -> None:
    from app.bot.deal_brief import _messages_plural_ru

    assert _messages_plural_ru(1) == "1 сообщение"
    assert _messages_plural_ru(2) == "2 сообщения"
    assert _messages_plural_ru(5) == "5 сообщений"
    assert _messages_plural_ru(21) == "21 сообщение"


def test_domestic_shipping_cost_suppressed_after_transit_topic_sent() -> None:
    sent_followup = (
        "感谢您的回复。请问可以发货到我们指定的转运仓库吗？"
        "如果可以，发货到转运仓库的国内运费是多少？谢谢。"
    )
    result = _2b_ingest(
        [
            *_2b_battle_conversation(),
            _2b_conversation_observation(
                actor="buyer",
                origin="sent_buyer_question",
                text=sent_followup,
                order=10,
                at="2026-10-01T06:00:00+00:00",
            ),
        ]
    )
    plan = build_canonical_draft_guard_plan(
        result.state,
        already_sent_question_texts=[sent_followup],
    )

    assert "domestic_shipping_cost" not in plan.actionable_fields
    assert "transit_warehouse_logistics" not in plan.actionable_fields
    assert "请提供中国境内运费" not in plan.fallback_draft_zh


def test_domestic_shipping_cost_still_askable_without_transit_topic() -> None:
    # Control: the linkage only fires when the transit-warehouse topic actually
    # left the chat; an unanswered standalone domestic cost question stays.
    result = _2b_ingest(
        [
            _2b_conversation_observation(
                actor="buyer",
                origin="sent_buyer_question",
                text="请问国内运费是多少？",
                order=1,
                at="2026-10-01T05:00:00+00:00",
            ),
        ]
    )
    plan = build_canonical_draft_guard_plan(result.state, already_sent_question_texts=())

    assert "domestic_shipping_cost" in plan.actionable_fields
    assert "请提供中国境内运费" in plan.fallback_draft_zh


def test_owner_answer_zh_lines_join_with_sentence_separator() -> None:
    result = _2b_ingest(
        _2b_draft_conversation(_2b_owner_observation("количество=100, срок=2 недели"))
    )
    draft = build_canonical_draft_guard_plan(result.state).fallback_draft_zh

    assert "交货期：2周。数量：100" in draft
    assert "交货期：2周数量" not in draft


# --- Phase 2B-v3 additions (2026-10-01): status-keyed initial-send guard,
# creation-poisoned sent_message_zh dropped from the reply-path sent sources,
# persisted-pending topic-linkage recompose, and the Gemini empty-response
# shape log.  Bases: live VPS files at HEAD bf4f60f, sha256 in SHA256SUMS.pre.

from app.services.check_1688_reply_service import _persisted_pending_linked_topic_stale

INITIAL_CONTACT_URL = "https://detail.1688.com/offer/6.html"
P1_CREATION_DRAFT_ZH = (
    "您好！我们是哈萨克斯坦的采购商，请问可以直接发货到哈萨克斯坦吗？谢谢。"
)


def _initial_task_and_pending(
    *,
    status: str,
    memory_json: str | None,
) -> tuple[SimpleNamespace, dict[str, Any]]:
    # Task-6 battle shape: the first-message service wrote the planned draft
    # into sent_message_zh at CREATION; nothing was ever sent.
    task = SimpleNamespace(
        task_id=6,
        telegram_user_id=1,
        status=status,
        sent_message_zh=P1_CREATION_DRAFT_ZH,
        negotiation_memory_json=memory_json,
        product_url=INITIAL_CONTACT_URL,
        supplier_url=INITIAL_CONTACT_URL,
        supplier_chat_url=None,
        pending_draft_sent_at=None,
        offer_id="6",
    )
    pending = {
        "task_id": 6,
        "suggested_reply_text": P1_CREATION_DRAFT_ZH,
        "draft_revision": 1,
        "draft_kind": "initial_contact",
        "target_url": INITIAL_CONTACT_URL,
        "sent": False,
    }
    return task, pending


def test_initial_send_allowed_for_new_task_with_creation_sent_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    import app.services.send_1688_reply_service as send_module
    from app.db.models import User1688AuthStatus

    calls = {"send": 0, "mark": 0}

    class FakeInitialSender:
        async def send_initial_message(self, **kwargs: Any) -> Any:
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
                supplier_chat_url=None,
            )

    async def fake_auth_loader(telegram_user_id: int) -> Any:
        return SimpleNamespace(auth_status=User1688AuthStatus.CONNECTED.value)

    async def fake_mode_loader(**kwargs: Any) -> Any:
        return SimpleNamespace(mode="manual")

    async def fake_send_claim(**kwargs: Any) -> Any:
        return SimpleNamespace(claim_token="claim-6")

    async def fake_sent_marker(**kwargs: Any) -> Any:
        calls["mark"] += 1
        return {"sent": True, "sent_at": "2026-10-02T00:00:00+00:00"}

    async def run(memory_json: str | None) -> None:
        calls["send"] = 0
        calls["mark"] = 0

        async def load_pending(*, task_id: int, telegram_user_id: int):
            return _initial_task_and_pending(status="needs_review", memory_json=memory_json)

        service = send_module.Send1688ReplyService(
            pending_loader=load_pending,
            sender=FakeInitialSender(),
            auth_loader=fake_auth_loader,
            mode_loader=fake_mode_loader,
            send_claim=fake_send_claim,
            sent_marker=fake_sent_marker,
        )
        monkeypatch.setattr(
            send_module,
            "resolve_browser_profile_identity",
            lambda uid: SimpleNamespace(commercial=False, telegram_user_id=uid, user_data_dir="x"),
        )
        outcome = await service.send_latest_pending_reply(
            task_id=6,
            telegram_user_id=1,
            approval_token="token-6",
            approval_revision=1,
            approval_draft_hash=hashlib.sha256(
                P1_CREATION_DRAFT_ZH.encode("utf-8")
            ).hexdigest(),
        )

        assert outcome.final_result == "sent"
        assert outcome.sent is True
        assert calls["send"] == 1
        assert calls["mark"] == 1

    # Scenario 1: creation-poisoned metadata only (empty canonical memory).
    asyncio.run(run(memory_json=None))
    # Scenario 2: a canonical memory already carries a buyer observation equal
    # to the planned draft (metadata fallback ran pre-send) — the initial path
    # must stay status-keyed, never content-keyed, so this still proceeds.
    poisoned_observation = build_negotiation_observation(
        actor="buyer",
        origin="sent_buyer_question",
        raw_text=P1_CREATION_DRAFT_ZH,
        source_kind="task_sent_message",
        source_trust="task_metadata",
    )
    poisoned_memory_json = json.dumps(
        CanonicalNegotiationBrain()
        .ingest(task_id=6, previous_state=None, observations=[poisoned_observation])
        .state.to_dict()
    )
    asyncio.run(run(memory_json=poisoned_memory_json))


def test_initial_send_refused_when_task_status_sent() -> None:
    import app.services.send_1688_reply_service as send_module
    from app.bot.negotiation_1688 import format_send_1688_reply_result

    class ExplodingInitialSender:
        async def send_initial_message(self, **kwargs: Any) -> Any:
            raise AssertionError("initial send must not be called when task already sent")

        async def send_message(self, **kwargs: Any) -> Any:
            raise AssertionError("reply send must not be called for an initial pending")

    async def run() -> None:
        async def load_pending(*, task_id: int, telegram_user_id: int):
            return _initial_task_and_pending(status="sent", memory_json=None)

        service = send_module.Send1688ReplyService(
            pending_loader=load_pending,
            sender=ExplodingInitialSender(),
        )
        outcome = await service.send_latest_pending_reply(task_id=6, telegram_user_id=1)

        assert outcome.final_result == "draft_already_sent"
        assert outcome.error == "initial_message_already_sent"
        assert outcome.pending is not None
        assert outcome.pending["sent"] is False
        assert "sent_at" not in outcome.pending

        text = format_send_1688_reply_result(outcome)
        assert "Status: draft_already_sent" in text
        assert "No browser was opened. No message was sent." in text

    asyncio.run(run())


def test_pending_view_renders_initial_draft_despite_creation_sent_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.bot.negotiation_1688 as negotiation_module

    monkeypatch.setattr(
        negotiation_module,
        "validate_pending_1688_reply_suggestion",
        lambda **kwargs: {
            "suggested_reply_text": P1_CREATION_DRAFT_ZH,
            "draft_kind": "initial_contact",
        },
    )
    # Creation-poisoned metadata: the initial draft equals sent_message_zh, but
    # the /pending view must not call it already-sent (status-keyed send path).
    task = SimpleNamespace(
        task_id=6,
        sent_message_zh=P1_CREATION_DRAFT_ZH,
        negotiation_memory_json=None,
    )

    text = negotiation_module.format_pending_1688_reply_result(
        task_id=6,
        task=task,
        pending={"suggested_reply_text": P1_CREATION_DRAFT_ZH},
    )

    assert "draft_already_sent" not in text
    # The comparison skipped, validation passed, canonical state is absent:
    # the view says so instead of falsely blocking.
    assert "canonical_state_unavailable" in text


def test_persisted_pending_linked_topic_stale_predicate() -> None:
    sent_transit = [
        "感谢您。请问可以发货到我们指定的转运仓库吗？发货到转运仓库的国内运费是多少？谢谢。"
    ]
    # Battle 23:15: the persisted pre-linkage pending asks the linked target
    # (domestic shipping cost) in fresh words.
    assert _persisted_pending_linked_topic_stale("请提供中国境内运费。", sent_transit) is True
    # The persisted pending IS the linked source follow-up itself.
    assert (
        _persisted_pending_linked_topic_stale("发货到转运仓库的国内运费是多少？", sent_transit)
        is True
    )
    # Source topic never sent: the linkage is not live, no recompose.
    assert (
        _persisted_pending_linked_topic_stale("请提供中国境内运费。", ["您好，请问需要多少数量？"])
        is False
    )
    # Pending asks an unrelated topic while the transit topic was sent.
    assert _persisted_pending_linked_topic_stale("请提供准确单价。", sent_transit) is False
    # No sent texts at all: nothing can be stale by linkage.
    assert _persisted_pending_linked_topic_stale("请提供中国境内运费。", []) is False


def test_check_reply_persisted_pending_linked_topic_recomposes_without_stale_ask(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    stale_pending_zh = "您好。请提供中国境内运费。谢谢。"
    transit_sent_zh = "发货到转运仓库的国内运费是多少？"
    owner_instruction_zh = "您好，我想采购2件，请问单价多少？"
    scope = "task:4:central_conversation"

    # The saved observations must be byte-identical to what the check run
    # itself rebuilds (task metadata + the trusted supplier bubble), so the
    # re-ingest is a no-op and the run stays on the persisted-pending branch.
    transit_metadata_obs = build_negotiation_observation(
        actor="buyer",
        origin="sent_buyer_question",
        raw_text=transit_sent_zh,
        source_hash=_message_hash(transit_sent_zh),
        source_kind="task_sent_message",
        source_scope=scope,
        source_trust="task_metadata",
    )
    owner_requirement_obs = build_negotiation_observation(
        actor="buyer",
        origin="original_buyer_requirement",
        raw_text=owner_instruction_zh,
        source_kind="task_requirements",
        source_trust="task_metadata",
    )
    supplier_seen_obs = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text=_2BV2_SEEN_ZH,
        translation_ru="Можем отправить на ваш трансферный склад",
        translation_source="translation_service_deterministic",
        translation_status="accepted",
        observed_at=datetime(2026, 9, 30, 17, 46, tzinfo=timezone.utc),
        order=490000,
        source_hash=_message_hash(_2BV2_SEEN_ZH),
        source_kind="browser_chat_reader",
        source_scope=scope,
        source_trust="owner_validated_conversation_snapshot",
    )
    previous_state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=[transit_metadata_obs, owner_requirement_obs, supplier_seen_obs],
    ).state.to_dict()
    task = _2bv2_task(
        conditions=owner_instruction_zh,
        sent_message_zh=transit_sent_zh,
        negotiation_memory_json=json.dumps(previous_state),
        pending_suggested_reply_json=json.dumps(
            {
                "task_id": 4,
                "suggested_reply_text": stale_pending_zh,
                "draft_revision": 5,
                "draft_kind": "reply",
                "sent": False,
            }
        ),
    )

    async def fake_get_task(*, task_id: int) -> Any:
        return task

    async def fake_pending_loader(*, task_id: int, telegram_user_id: int):
        return task, json.loads(task.pending_suggested_reply_json)

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task", fake_get_task
    )
    monkeypatch.setattr(
        "app.services.check_1688_reply_service.validate_pending_1688_reply_suggestion",
        lambda **kwargs: kwargs["pending"],
    )
    captured: dict[str, Any] = {}

    async def fake_context_saver(
        *,
        task_id: int,
        supplier_messages: list[Any],
        check_result: dict[str, Any],
        checked_at: Any = None,
    ) -> bool:
        return True

    async def fake_memory_saver(*, task_id: int, memory: Any, updated_at: Any = None) -> Any:
        return memory

    async def fake_draft_saver(**kwargs: Any) -> dict[str, Any]:
        captured["draft"] = kwargs
        return {"saved": True}

    # A trusted supplier bubble already present in the seen state keeps the
    # run on the no_new_reply reconcile path with unchanged semantics.
    seen_candidate = _candidate_from_raw(
        text=_2BV2_SEEN_ZH, bubble_rect=_rect(340, 220, 930, 300)
    )
    service = Check1688ReplyService(
        browser_controller=_StaticBrowser(_2bv2_read_result([seen_candidate])),
        analyzer=_NoRewriteAnalyzer(),
        translation_service=_CountingTranslation(async_answer="Задумайтесь."),
        check_context_saver=fake_context_saver,
        negotiation_memory_saver=fake_memory_saver,
        suggested_reply_saver=fake_draft_saver,
        pending_suggested_reply_loader=fake_pending_loader,
        audit_writer=lambda payload: captured.update(audit=payload),
    )

    outcome = asyncio.run(service.check_reply(task_id=4, telegram_user_id=77))

    assert outcome.final_result == "no_new_reply"
    assert captured["audit"]["canonical_semantic_changed"] is False
    # The stale pending (saved 17:22, pre-linkage) asked the linked target in
    # fresh words; the recomposed draft must drop the re-ask instead of
    # re-offering it.
    assert captured["audit"]["canonical_draft_refresh"] is True
    recomposed = captured["draft"]["suggested_reply_text"]
    assert recomposed != stale_pending_zh
    assert "请提供中国境内运费" not in recomposed
    assert "请提供准确单价" in recomposed


def test_gemini_empty_response_logs_raw_shape(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app.services.supplier_chat.translation_service as translation_module

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": ""}]},
                    }
                ]
            }

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(translation_module.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key=None, gemini_api_key="test-key"),
    )

    with caplog.at_level(
        logging.WARNING, logger="app.services.supplier_chat.translation_service"
    ):
        result = asyncio.run(
            translation_module.TranslationService()._translate_with_gemini(
                "都是5元的基础运费的，偏远地区20起步另算的"
            )
        )

    assert not result
    empty_lines = [
        record
        for record in caplog.records
        if "supplier_translation_gemini_empty_response" in record.getMessage()
    ]
    assert len(empty_lines) == 1
    message = empty_lines[0].getMessage()
    assert "finish_reason=STOP" in message
    assert "candidate_count=1" in message
    assert "parts_count=1" in message
    # Shape only — the full response body must never be logged.
    assert '"text"' not in message
    assert '"parts"' not in message
