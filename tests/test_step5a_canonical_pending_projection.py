from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace

import app.bot.deal_brief as deal_brief_formatter_module
import app.services.negotiation_deal_brief_service as deal_brief_module
from app.bot.deal_brief import format_1688_deal_brief
from app.bot.negotiation_1688 import (
    format_check_1688_reply_result,
    format_pending_1688_reply_result,
)
from app.domain.negotiation_memory import parse_negotiation_memory
from app.db.repositories import validate_pending_1688_reply_suggestion
from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.negotiation_deal_brief_service import build_canonical_deal_brief_view
from app.services.watch_1688_reply_service import format_watch_1688_needs_manual_review_notification


PENDING_A = "请问这款的具体材质是什么？"
STATE_DRAFT_B = "请问产品材质和最小起订量是多少？"
LEGACY_DRAFT_C = "请确认外箱尺寸和每箱数量。"


def _canonical_state(
    *,
    task_id: int = 71,
    material_status: str = "unresolved",
    include_deferred_dimensions: bool = False,
    pending_draft_zh: str = STATE_DRAFT_B,
):
    requirements = [
        {
            "requirement_id": "requirement:sent_buyer_question:material",
            "semantic_key": "material",
            "origin": "sent_buyer_question",
            "relevant": True,
            "asked_to_supplier": True,
            "status": material_status,
            "evidence_ids": ["buyer-material"],
        }
    ]
    facts = []
    if material_status == "confirmed":
        facts.append(
            {
                "semantic_key": "material",
                "normalized_value": "PU",
                "raw_value": "PU",
                "status": "confirmed",
                "evidence_ids": ["supplier-material"],
            }
        )
    if include_deferred_dimensions:
        requirements.append(
            {
                "requirement_id": "requirement:sent_buyer_question:box_dimensions",
                "semantic_key": "box_dimensions",
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": "partially_answered",
                "evidence_ids": ["buyer-box-dimensions"],
            }
        )
        facts.append(
            {
                "semantic_key": "box_dimensions",
                "normalized_value": {
                    "state": "deferred",
                    "note": "supplier_will_provide_after_packing",
                },
                "raw_value": "装箱后提供尺寸",
                "status": "partially_answered",
                "evidence_ids": ["supplier-box-dimensions"],
            }
        )
    return parse_negotiation_memory(
        {
            "schema_version": 2,
            "task_id": task_id,
            "revision": 7,
            "requirements": requirements,
            "supplier_facts": facts,
            "risks": [],
            "negotiation_status": (
                "requirements_confirmed" if material_status == "confirmed" else "needs_clarification"
            ),
            "recommendation": "Canonical recommendation only.",
            "recommendation_reason": "canonical test",
            "pending_draft": {
                "russian": "legacy state preview",
                "chinese": pending_draft_zh,
                "addresses_requirement_ids": ["requirement:sent_buyer_question:material"],
                "based_on_state_revision": 7,
            },
        }
    )


def _pending(*, task_id: int = 71, text: str = PENDING_A, revision: int = 3) -> dict[str, object]:
    return {
        "task_id": task_id,
        "suggested_reply_text": text,
        "draft_revision": revision,
        "draft_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "draft_kind": "reply",
        "canonical_state_revision": 7,
        "supplier_message_hash": "supplier-hash",
        "context_hash": "supplier-hash",
        "sent": False,
    }


def _task(*, state, pending: dict[str, object], **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "task_id": 71,
        "telegram_user_id": 42,
        "pending_draft_revision": pending["draft_revision"],
        "pending_draft_hash": pending["draft_hash"],
        "pending_draft_sent_at": None,
        "pending_send_claim_token": None,
        "pending_send_claim_status": None,
        "pending_suggested_reply_json": pending,
        "negotiation_memory_json": state.to_dict(),
        "last_supplier_messages_json": [{"text": "MOQ 100, packaging available"}],
        "last_check_result_json": {"chinese_draft_reply": LEGACY_DRAFT_C, "missing_fields": ["moq"]},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_pending_uses_exact_authoritative_text_and_never_legacy_planner(monkeypatch) -> None:
    state = _canonical_state()
    pending = _pending()
    task = _task(state=state, pending=pending)

    def explode(*_: object, **__: object) -> None:
        raise AssertionError("canonical pending UI must not call legacy negotiation-memory planning")

    monkeypatch.setattr(deal_brief_module, "extract_negotiation_memory", explode)
    monkeypatch.setattr(deal_brief_module, "plan_missing_negotiation_fields", explode)
    monkeypatch.setattr(deal_brief_module, "build_safe_missing_fields_draft", explode)

    text = format_pending_1688_reply_result(task_id=71, task=task, pending=pending)

    assert PENDING_A in text
    assert STATE_DRAFT_B not in text
    assert LEGACY_DRAFT_C not in text
    assert "MOQ" not in text
    assert "Уточнить только" not in text
    assert "/send_1688_reply 71" in text


def test_canonical_projection_uses_guard_plan_for_confirmed_and_deferred_fields() -> None:
    deferred_state = _canonical_state(include_deferred_dimensions=True)
    deferred_view = build_canonical_deal_brief_view(state=deferred_state)

    assert deferred_view.missing_fields == ("material",)
    assert deferred_view.deferred_fields == ("box_dimensions",)
    assert deferred_view.suggested_reply_zh is None
    assert "外箱尺寸" not in format_1688_deal_brief(deferred_view)

    confirmed_view = build_canonical_deal_brief_view(
        state=_canonical_state(material_status="confirmed")
    )
    assert confirmed_view.missing_fields == ()
    assert confirmed_view.negotiation_status == "requirements_confirmed"


def test_deal_brief_deferred_section_uses_only_canonical_guard_plan(monkeypatch) -> None:
    payload = _canonical_state(include_deferred_dimensions=True).to_dict()
    payload["supplier_facts"].append(
        {
            "semantic_key": "carton_weight",
            "normalized_value": {
                "state": "deferred",
                "note": "deferred_looking_but_not_in_guard_plan",
            },
            "raw_value": "装箱后提供重量",
            "status": "partially_answered",
            "evidence_ids": ["supplier-carton-weight"],
        }
    )
    state = parse_negotiation_memory(payload)
    original_guard_plan = deal_brief_formatter_module.build_canonical_draft_guard_plan
    guard_plan = original_guard_plan(state)
    monkeypatch.setattr(
        deal_brief_formatter_module,
        "build_canonical_draft_guard_plan",
        lambda _: replace(guard_plan, deferred_fields=("box_dimensions",)),
    )

    text = format_1688_deal_brief(
        SimpleNamespace(task_id=71, canonical_state=state, suggested_reply_zh=None)
    )
    deferred_section = text.split("Обещано после упаковки:\n", 1)[1].split("\n\n", 1)[0]

    assert "Размеры коробки / упаковки" in deferred_section
    assert "Вес брутто" not in deferred_section


def test_canonical_deal_brief_never_uses_stale_draft_explanation_as_translation() -> None:
    state = _canonical_state()
    authoritative_chinese = "请问这个商品1件也可以下单吗？"
    stale_explanation = "Бот просит уточнить точную цену."

    for legacy_explanation in (
        stale_explanation,
        {"malformed": "legacy"},
        None,
    ):
        text = format_1688_deal_brief(
            SimpleNamespace(
                task_id=71,
                canonical_state=state,
                suggested_reply_zh=authoritative_chinese,
                draft_preview_ru="Старый точный перевод.",
                draft_preview_status="semantic_only",
                draft_explanation_ru=legacy_explanation,
            )
        )

        assert authoritative_chinese in text
        assert stale_explanation not in text
        assert "Старый точный перевод." not in text
        assert "возможность заказа одной единицы" in text
        assert "Смысл следующего сообщения:" in text
        assert "Точный перевод следующего сообщения:" not in text
        assert "Русский предварительный перевод недоступен." not in text

    unchanged_chinese = "请提供准确单价。"
    unchanged = format_1688_deal_brief(
        SimpleNamespace(
            task_id=71,
            canonical_state=state,
            suggested_reply_zh=unchanged_chinese,
            draft_preview_ru=None,
            draft_explanation_ru=stale_explanation,
        )
    )
    assert unchanged_chinese in unchanged
    assert stale_explanation not in unchanged
    assert "точную цену" in unchanged


def test_pending_invalid_integrity_or_canonical_state_fails_closed() -> None:
    state = _canonical_state()
    pending = _pending()
    task = _task(state=state, pending=pending)

    for overrides in (
        {"draft_hash": "tampered"},
        {"draft_revision": 0},
        {"sent": True},
    ):
        invalid = dict(pending)
        invalid.update(overrides)
        text = format_pending_1688_reply_result(task_id=71, task=task, pending=invalid)
        assert "Status: no_valid_pending_reply" in text
        assert PENDING_A not in text
        assert "/send_1688_reply" not in text

    claimed_task = _task(state=state, pending=pending, pending_send_claim_token="claim")
    claimed_text = format_pending_1688_reply_result(task_id=71, task=claimed_task, pending=pending)
    assert "Status: no_valid_pending_reply" in claimed_text
    assert "/send_1688_reply" not in claimed_text

    assert (
        validate_pending_1688_reply_suggestion(
            task=task,
            pending=pending,
            task_id=71,
            telegram_user_id=999,
        )
        is None
    )

    unavailable_task = _task(
        state=state,
        pending=pending,
        negotiation_memory_json={"schema_version": 1},
    )
    unavailable_text = format_pending_1688_reply_result(
        task_id=71,
        task=unavailable_task,
        pending=pending,
    )
    assert "Status: no_valid_pending_reply" in unavailable_text
    assert PENDING_A not in unavailable_text
    assert "/send_1688_reply" not in unavailable_text


def test_formatter_never_falls_back_to_state_pending_draft() -> None:
    state = _canonical_state()
    no_pending = format_1688_deal_brief(
        SimpleNamespace(task_id=71, canonical_state=state, suggested_reply_zh=None)
    )

    assert STATE_DRAFT_B not in no_pending
    assert "Следующее сообщение на китайском" not in no_pending
    assert "/send_1688_reply 71" not in no_pending


def test_watch_manual_review_prefers_current_canonical_outcome_and_fails_closed_without_one() -> None:
    summary = SimpleNamespace(
        latest_pending_suggested_reply={"suggested_reply_text": LEGACY_DRAFT_C}
    )
    current = Check1688ReplyOutcome(
        task_id=71,
        final_result="reply_found",
        suggested_reply_zh=PENDING_A,
    )
    text = format_watch_1688_needs_manual_review_notification(current, summary=summary)
    assert PENDING_A in text
    assert LEGACY_DRAFT_C not in text
    assert "/send_1688_reply 71" in text

    unavailable = Check1688ReplyOutcome(task_id=71, final_result="reply_found")
    unavailable_text = format_watch_1688_needs_manual_review_notification(
        unavailable,
        summary=SimpleNamespace(latest_pending_suggested_reply=None),
    )
    assert "Suggested reply: not available" in unavailable_text
    assert "/send_1688_reply 71" not in unavailable_text


def test_no_new_without_canonical_state_does_not_rebuild_legacy_commercial_truth() -> None:
    outcome = Check1688ReplyOutcome(
        task_id=71,
        final_result="no_new_reply",
        original_text="raw legacy supplier message",
        task=SimpleNamespace(last_check_result_json={"chinese_draft_reply": LEGACY_DRAFT_C}),
    )

    text = format_check_1688_reply_result(outcome)

    assert "Status: canonical_state_unavailable" in text
    assert LEGACY_DRAFT_C not in text
    assert "/send_1688_reply" not in text
