"""Phase 1.1-R hotfix regression: reader placeholder rejection, supplier
message dedup, and the brief translation invariant — ported to the LIVE VPS
module APIs (bases sha256 recorded 2026-10-01, see backups/reader_hotfix_vps_20261001).
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import app.browser.controller_1688 as controller
from app.bot.deal_brief import format_1688_deal_brief
from app.services.check_1688_reply_service import (
    _dedupe_supplier_messages_by_text,
    _message_hash,
    _newest_supplier_text_needs_translation,
    _normalized_supplier_text_key,
    _stored_supplier_translation_hashes,
    _supplier_messages_payload,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    build_negotiation_observation,
)
from app.services.negotiation_deal_brief_service import _saved_supplier_reply_texts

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
