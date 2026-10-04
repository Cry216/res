from __future__ import annotations

import asyncio
import hashlib
import inspect
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import app.services.negotiation_summary_service as summary_module
from app.bot import negotiation_1688 as bot_module
from app.bot.negotiation_1688 import (
    _parse_summary_task_id,
    negotiation_summary_handler,
    summary_1688_handler,
)
from app.services.negotiation_summary_service import NegotiationSummaryService, STATUS_WAITING_SUPPLIER


def _task(**overrides: Any) -> SimpleNamespace:
    values = {
        "task_id": 45,
        "telegram_user_id": 42,
        "product_url": "https://detail.1688.com/offer/789.html",
        "supplier_url": "https://detail.1688.com/offer/789.html",
        "supplier_chat_url": "https://air.1688.com/chat?touid=SupplierX",
        "sent_message_zh": "ж‚ЁеҐЅпјЊиЇ·й—®100дёЄд»·ж јжЇе¤ље°‘пјџ",
        "sent_message_ru": "Ask price for 100 pcs",
        "conditions": "100 pcs, ask price, discount and packaging",
        "status": "sent",
        "last_supplier_messages_json": [
            {"text": "50пјЊ60пјЊ70"},
            {"text": "иЈ…50"},
            {"text": "32е…¬ж–¤"},
        ],
        "last_check_result_json": {
            "checked_at": "2026-05-31T04:00:00+00:00",
            "supplier_reply_summary_ru": "Supplier replied with numbers, packaging and weight.",
            "extracted_facts": {
                "price": None,
                "currency": None,
                "moq": None,
                "discount": None,
                "packaging": "иЈ…50",
                "weight": "32е…¬ж–¤",
                "shipping": None,
                "production_time": None,
            },
            "missing_info": [
                "exact price for 100 pcs",
                "meaning of 50/60/70",
                "MOQ",
            ],
            "recommended_next_step_ru": "Clarify the numbers and ask the exact price for 100 pcs.",
            "decision": "NEEDS_HUMAN_REVIEW",
            "chinese_draft_reply": "draft",
        },
        "last_check_at": datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _followup(**overrides: Any) -> SimpleNamespace:
    values = {
        "id": 1,
        "task_id": 45,
        "telegram_user_id": 42,
        "direction": "outgoing",
        "message_type": "follow_up",
        "message_zh": "ж‚ЁеҐЅпјЊиЇ·й—®50гЂЃ60гЂЃ70е€†е€«жЇд»Ђд№€ж„ЏжЂќпјџ",
        "message_ru": "Clarifies numbers.",
        "instruction": "clarify numbers",
        "status": "sent",
        "check_context_at": datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        "sent_at": datetime(2026, 5, 31, 4, 2, tzinfo=timezone.utc),
        "context_hash": None,
        "created_at": datetime(2026, 5, 31, 4, 2, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _canonical_memory(
    *,
    task_id: int,
    negotiation_status: str,
    recommendation: str,
    requirements: list[tuple[str, str]],
    facts: list[tuple[str, Any, str]] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "task_id": task_id,
        "revision": 7,
        "requirements": [
            {
                "requirement_id": f"requirement:sent_buyer_question:{key}",
                "semantic_key": key,
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": status,
                "evidence_ids": [f"buyer-{key}"],
            }
            for key, status in requirements
        ],
        "supplier_facts": [
            {
                "semantic_key": key,
                "normalized_value": value,
                "raw_value": "canonical-test-evidence",
                "status": status,
                "evidence_ids": [f"supplier-{key}"],
            }
            for key, value, status in (facts or [])
        ],
        "state_conflicts": list(conflicts or []),
        "risks": ["canonical risk"] if conflicts else [],
        "negotiation_status": negotiation_status,
        "recommendation": recommendation,
        "recommendation_reason": "canonical test projection",
    }


def _original_not_asked_with_deferred_memory(*, task_id: int) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "task_id": task_id,
        "revision": 8,
        "requirements": [
            {
                "requirement_id": "requirement:original_buyer_requirement:direct_kazakhstan_shipping",
                "semantic_key": "direct_kazakhstan_shipping",
                "origin": "original_buyer_requirement",
                "relevant": True,
                "asked_to_supplier": False,
                "status": "not_asked",
                "evidence_ids": ["buyer-direct-shipping"],
            },
            {
                "requirement_id": "requirement:sent_buyer_question:box_dimensions",
                "semantic_key": "box_dimensions",
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": "partially_answered",
                "evidence_ids": ["buyer-box-dimensions"],
            },
        ],
        "supplier_facts": [
            {
                "semantic_key": "box_dimensions",
                "normalized_value": {"state": "deferred", "note": "supplier_will_provide_after_packing"},
                "raw_value": "canonical-test-evidence",
                "status": "partially_answered",
                "evidence_ids": ["supplier-box-dimensions"],
            }
        ],
        "negotiation_status": "needs_clarification",
        "recommendation": "Canonical recommendation: ask direct Kazakhstan delivery and wait for dimensions.",
        "recommendation_reason": "canonical test projection",
    }


class FakeMessage:
    def __init__(self, text: str, user_id: int = 42) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username="test_user")
        self.chat = SimpleNamespace(id=user_id)
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


def test_negotiation_summary_fails_closed_without_canonical_state(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "canonical_state_unavailable"
        assert result.check_context_exists is True
        assert result.supplier_messages_count == 3
        text = result.telegram_text
        assert "Заявка #45" in text
        assert "подробный разбор ещё не готов" in text
        assert "Supplier replies:" not in text
        assert "Clarify the numbers" not in text
        assert "Браузер не открывался, ничего не отправлено." in text

    asyncio.run(run())


def test_summary_1688_projects_confirmed_canonical_facts_over_confusing_raw_supplier_text(monkeypatch) -> None:
    async def run() -> None:
        pending_text = "validated canonical draft"
        pending = {
            "task_id": 72,
            "suggested_reply_text": pending_text,
            "draft_revision": 3,
            "draft_hash": hashlib.sha256(pending_text.encode("utf-8")).hexdigest(),
            "draft_kind": "reply",
            "canonical_state_revision": 7,
            "sent": False,
        }
        task = _task(
            task_id=72,
            supplier_name="\u745e\u5b89\u7537\u978b\u5b9e\u529b\u5546\u5bb6",
            product_url="https://detail.1688.com/offer/857795412573.html",
            supplier_url="https://detail.1688.com/offer/857795412573.html",
            conditions="10 pcs requested; ask exact price and logistics",
            sent_message_ru="Need 10 pcs with exact price and logistics.",
            last_supplier_messages_json=[{"text": "\u6211\u4eec\u6ca1\u6709\u76f4\u63a5\u53d1\u56fd\u5916\u7684"}],
            last_check_result_json={"checked_at": "2026-06-21T05:00:00+00:00"},
            pending_suggested_reply_json=pending,
            pending_draft_revision=3,
            pending_draft_hash=pending["draft_hash"],
            pending_draft_sent_at=None,
            pending_send_claim_token=None,
            pending_send_claim_status=None,
            negotiation_memory_json=_canonical_memory(
                task_id=72,
                negotiation_status="requirements_confirmed",
                recommendation="Canonical recommendation: review the confirmed quote.",
                requirements=[("unit_price", "confirmed")],
                facts=[
                    ("unit_price", {"amount": 108, "currency": "CNY", "unit": "pair"}, "confirmed"),
                    ("direct_kazakhstan_shipping", True, "confirmed"),
                ],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        text = result.telegram_text
        assert result.status == "ready_for_user_decision"
        assert result.canonical_state_available is True
        assert result.canonical_negotiation_status == "requirements_confirmed"
        assert result.missing_fields.fields == []
        assert "Заявка #72" in text
        assert "ответ получен, нужно решение" in text
        assert "Поставщик: \u745e\u5b89\u7537\u978b\u5b9e\u529b\u5546\u5bb6" in text
        assert "Товар 1688: 857795412573" in text
        assert "Исходный запрос:" in text
        assert "- Цена: 108 CNY за пару." in text
        assert "- Прямая отправка в Казахстан: да." in text
        assert "Что выяснили:" in text
        assert "refused by supplier" not in text
        assert "Данных по всем вопросам достаточно" in text
        assert "Последний черновик ответа:" in text
        assert "Черновик сохранён и проверен. Посмотреть: /draft." in text
        assert pending_text not in text
        assert "Ещё не отправлен." in text
        assert text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_never_uses_legacy_semantic_helpers_in_canonical_path(monkeypatch) -> None:
    async def run() -> None:
        task = _task(
            task_id=72,
            last_check_result_json={"checked_at": "2026-06-21T05:00:00+00:00"},
            negotiation_memory_json=_canonical_memory(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for material.",
                requirements=[("material", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        def legacy_semantics_must_not_run(**_: Any) -> Any:
            raise AssertionError("canonical summary must not call legacy semantic helper")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)
        monkeypatch.setattr(summary_module, "_known_facts_from_saved_state", legacy_semantics_must_not_run)
        monkeypatch.setattr(summary_module, "_structured_missing_fields", legacy_semantics_must_not_run)
        monkeypatch.setattr(summary_module, "_structured_status", legacy_semantics_must_not_run)
        monkeypatch.setattr(summary_module, "_structured_recommended_next_step", legacy_semantics_must_not_run)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.canonical_state_available is True
        assert result.missing_fields.fields == ["material"]

    asyncio.run(run())


def test_summary_1688_projects_exact_canonical_unresolved_fields_with_sent_followup(monkeypatch) -> None:
    async def run() -> None:
        sent_followup = (
            "\u60a8\u597d\uff0c\u8bf7\u95ee\u8ba2\u8d2d33\u4e2a\u7684\u5177\u4f53"
            "\u5355\u4ef7\u662f\u591a\u5c11\uff1f\u53d1\u8d27\u5230\u54c8\u8428\u514b"
            "\u65af\u5766\u7684\u8fd0\u8d39\u662f\u591a\u5c11\uff1f\u53d1\u8d27"
            "\u65f6\u95f4\u5927\u6982\u591a\u4e45\uff1f\u8c22\u8c22\u3002"
        )
        pending = {
            "suggested_reply_text": sent_followup,
            "sent": True,
            "sent_at": "2026-06-23T05:15:00+00:00",
            "outgoing_message_text": sent_followup,
        }
        task = _task(
            task_id=79,
            conditions=(
                "33 pcs, exact unit price, shipping path, Kazakhstan/international shipping cost, "
                "dispatch time, package weight/dimensions"
            ),
            sent_message_zh=sent_followup,
            sent_message_ru="Need exact price and logistics for 33 pcs.",
            last_supplier_messages_json=[
                {"text": "\u60a8\u597d\uff0c\u8bf7\u95ee\u9700\u8981\u591a\u5c11\uff1f"},
            ],
            last_check_result_json={"checked_at": "2026-06-23T05:00:00+00:00"},
            pending_suggested_reply_json=pending,
            negotiation_memory_json=_canonical_memory(
                task_id=79,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for material.",
                requirements=[("material", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=79, telegram_user_id=42)

        text = result.telegram_text
        assert result.status == "needs_more_info"
        assert result.latest_pending_suggested_reply is None
        assert result.latest_sent_followup == pending
        assert "Последнее отправленное сообщение:" in text
        assert sent_followup in text
        assert "Отправлено после вашего подтверждения." in text
        assert "Latest suggested reply: none saved" not in text
        assert result.missing_fields.fields == ["material"]
        assert "- Материал — спросили у поставщика, ответа пока нет." in text
        assert "* Exact unit price" not in text
        assert "Дозапроси у поставщика: материал." in text
        assert text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_handles_no_pending_reply_gracefully(monkeypatch) -> None:
    async def run() -> None:
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price and logistics",
            last_supplier_messages_json=[{"text": "\u6211\u4eec\u6ca1\u6709\u76f4\u63a5\u53d1\u56fd\u5916\u7684"}],
            last_check_result_json={"checked_at": "2026-06-21T05:00:00+00:00"},
            pending_suggested_reply_json=None,
            negotiation_memory_json=_canonical_memory(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for unit price.",
                requirements=[("unit_price", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert "Черновики и отправленные сообщения:" in result.telegram_text
        assert "Пока ничего нет." in result.telegram_text
        assert result.telegram_text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_platform_wait_notice_keeps_waiting_for_supplier_status(monkeypatch) -> None:
    async def run() -> None:
        notice_text = (
            "\u5546\u5bb6\u957f\u65f6\u95f4\u6ca1\u6709\u56de\u590d\uff0c"
            "\u5e73\u53f0\u5df2\u901a\u77e5\u5546\u5bb6\uff0c"
            "\u8bf7\u8010\u5fc3\u7b49\u5f85"
        )
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
            last_supplier_messages_json=[],
            last_check_result_json={
                "checked_at": "2026-06-23T05:00:00+00:00",
                "final_result": "platform_wait_notice",
                "status": "platform_wait_notice",
                "platform_wait_notice_detected": True,
                "platform_wait_notice_text": notice_text,
                "platform_wait_notice_translation_ru": (
                    "\u041f\u0440\u043e\u0434\u0430\u0432\u0435\u0446 \u0435\u0449\u0451 "
                    "\u043d\u0435 \u043e\u0442\u0432\u0435\u0442\u0438\u043b \u043f\u043e "
                    "\u0441\u0443\u0442\u0438."
                ),
                "useful_supplier_details_received": False,
            },
            pending_suggested_reply_json=None,
            negotiation_memory_json=_canonical_memory(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: wait for supplier reply.",
                requirements=[("unit_price", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        text = result.telegram_text
        assert result.status == STATUS_WAITING_SUPPLIER
        assert result.supplier_messages_count == 0
        assert result.latest_pending_suggested_reply is None
        assert "ждём ответ поставщика" in text
        assert "Ждём ответа поставщика — новых данных пока нет." in text
        assert "/check 72" in text
        assert "Пока ничего нет." in text
        assert "Latest suggested reply: none saved" not in text
        assert notice_text not in text
        assert text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_projects_deferred_and_conflicted_canonical_requirements_without_raw_reclassification(monkeypatch) -> None:
    async def run() -> None:
        task = _task(
            task_id=72,
            last_supplier_messages_json=[{"text": "raw text asks for a different commercial term"}],
            last_check_result_json={"checked_at": "2026-06-23T05:00:00+00:00"},
            negotiation_memory_json=_canonical_memory(
                task_id=72,
                negotiation_status="needs_review",
                recommendation="Canonical recommendation: review the conflicting lead time.",
                requirements=[("box_dimensions", "partially_answered"), ("lead_time", "contradicted")],
                facts=[
                    (
                        "box_dimensions",
                        {"state": "deferred", "note": "supplier_will_provide_after_packing"},
                        "partially_answered",
                    ),
                ],
                conflicts=[
                    {
                        "semantic_key": "lead_time",
                        "existing_value": {"maximum_days": 3},
                        "incoming_value": {"maximum_days": 7},
                        "evidence_ids": ["supplier-lead-time"],
                    }
                ],
            ),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.status == "needs_manual_review"
        assert result.canonical_negotiation_status == "needs_review"
        assert result.missing_fields.fields == ["lead_time"]
        assert result.deferred_fields.fields == ["box_dimensions"]
        assert [item["semantic_key"] for item in result.canonical_conflicts] == ["lead_time"]
        assert result.recommended_next_step == "Canonical recommendation: review the conflicting lead time."
        assert "raw text asks" not in result.telegram_text

    asyncio.run(run())


def test_summary_1688_uses_guard_plan_for_original_not_asked_and_deferred_fields(monkeypatch) -> None:
    async def run() -> None:
        task = _task(
            task_id=72,
            last_supplier_messages_json=[],
            last_check_result_json={"checked_at": "2026-06-23T05:00:00+00:00"},
            negotiation_memory_json=_original_not_asked_with_deferred_memory(task_id=72),
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.missing_fields.fields == ["direct_kazakhstan_shipping"]
        assert result.deferred_fields.fields == ["box_dimensions"]
        assert result.status != STATUS_WAITING_SUPPLIER
        assert result.status == "needs_more_info"

    asyncio.run(run())


def test_summary_1688_waits_only_when_guard_plan_has_deferred_and_no_actionable_fields(monkeypatch) -> None:
    async def run() -> None:
        memory = _original_not_asked_with_deferred_memory(task_id=72)
        memory["requirements"] = [memory["requirements"][1]]
        task = _task(
            task_id=72,
            last_supplier_messages_json=[],
            last_check_result_json={"checked_at": "2026-06-23T05:00:00+00:00"},
            negotiation_memory_json=memory,
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.missing_fields.fields == []
        assert result.deferred_fields.fields == ["box_dimensions"]
        assert result.status == STATUS_WAITING_SUPPLIER

    asyncio.run(run())


def test_summary_1688_no_check_context_tells_user_to_run_check_1688_reply(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id, last_supplier_messages_json=None, last_check_result_json=None, last_check_at=None)

        async def fail_messages(**_: Any) -> list[Any]:
            raise AssertionError("summary_1688 without check context must not load messages")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fail_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.status == "no_check_context"
        assert result.canonical_state_available is False
        assert "Сначала выполните /check 72." in result.telegram_text
        assert "данных о переговорах нет" in result.telegram_text
        assert result.telegram_text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_returns_clear_error_when_task_does_not_exist(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> None:
            return None

        async def fail_messages(**_: Any) -> list[Any]:
            raise AssertionError("not-found summary must not load messages")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fail_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=999, telegram_user_id=42)

        assert result.status == "task_not_found"
        assert "Заявка #999 не найдена" in result.telegram_text
        assert "не найдена" in result.telegram_text
        assert "не найдена" in result.telegram_text
        assert result.telegram_text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_returns_clear_error_when_task_belongs_to_another_user(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id, telegram_user_id=7)

        async def fail_messages(**_: Any) -> list[Any]:
            raise AssertionError("forbidden summary must not load messages")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fail_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert result.status == "forbidden"
        assert "принадлежит другому пользователю." in result.telegram_text
        assert result.telegram_text.endswith("Браузер не открывался, ничего не отправлено.")

    asyncio.run(run())


def test_summary_1688_handler_calls_service_without_send_or_browser(monkeypatch) -> None:
    class FakeSummaryService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def build_1688_summary(self, **kwargs: Any) -> SimpleNamespace:
            self.calls.append(kwargs)
            return SimpleNamespace(telegram_text="summary_1688 text")

    async def run() -> None:
        fake_service = FakeSummaryService()
        monkeypatch.setattr(bot_module, "negotiation_summary_service", fake_service)
        message = FakeMessage("/summary_1688 72")

        await summary_1688_handler(message)

        assert fake_service.calls == [{"task_id": 72, "telegram_user_id": 42}]
        assert message.answers == [("summary_1688 text", {"disable_web_page_preview": True})]

    asyncio.run(run())


def test_negotiation_summary_rejects_another_telegram_user(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id, telegram_user_id=7)

        async def fail_messages(**_: Any) -> list[Any]:
            raise AssertionError("forbidden summary must not load messages")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fail_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "forbidden"
        assert "другому пользователю" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_missing_task_id_returns_usage() -> None:
    async def run() -> None:
        message = FakeMessage("/negotiation_summary")

        await negotiation_summary_handler(message)

        assert message.answers
        assert "Формат: /negotiation_summary <номер заявки>" in message.answers[0][0]

    assert _parse_summary_task_id("") == (None, "missing")
    asyncio.run(run())


def test_negotiation_summary_invalid_task_id_returns_friendly_error() -> None:
    async def run() -> None:
        message = FakeMessage("/negotiation_summary abc")

        await negotiation_summary_handler(message)

        assert message.answers
        assert "положительное число" in message.answers[0][0]

    assert _parse_summary_task_id("abc") == (None, "invalid")
    assert _parse_summary_task_id("-1") == (None, "invalid")
    asyncio.run(run())


def test_negotiation_summary_no_check_context_tells_user_to_run_check(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                last_supplier_messages_json=None,
                last_check_result_json=None,
                last_check_at=None,
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "no_check_context"
        assert "Сначала выполните /check 45." in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_exposes_only_validated_pending_presence(monkeypatch) -> None:
    async def run() -> None:
        pending_text = "请确认产品材质。"
        pending = {
            "task_id": 45,
            "suggested_reply_text": pending_text,
            "draft_revision": 3,
            "draft_hash": hashlib.sha256(pending_text.encode("utf-8")).hexdigest(),
            "draft_kind": "reply",
            "canonical_state_revision": 7,
            "sent": False,
        }

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                negotiation_memory_json=_canonical_memory(
                    task_id=task_id,
                    negotiation_status="needs_clarification",
                    recommendation="Canonical recommendation: ask only for material.",
                    requirements=[("material", "unresolved")],
                ),
                pending_suggested_reply_json=pending,
                pending_draft_revision=3,
                pending_draft_hash=pending["draft_hash"],
                pending_draft_sent_at=None,
                pending_send_claim_token=None,
                pending_send_claim_status=None,
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.latest_pending_suggested_reply == pending
        assert "Черновик сохранён и проверен. Посмотреть: /draft." in result.telegram_text
        assert "Готов черновик ответа поставщику — проверь и отправь: /reply 45." in result.telegram_text
        assert pending_text not in result.telegram_text
        assert "/negotiation_reply" not in result.telegram_text
        assert "--send" not in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_projects_canonical_sent_followup_metadata(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                negotiation_memory_json=_canonical_memory(
                    task_id=task_id,
                    negotiation_status="needs_clarification",
                    recommendation="Canonical recommendation: ask only for material.",
                    requirements=[("material", "unresolved")],
                ),
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return [_followup(message_zh="sent follow-up chinese text")]

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.followup_messages_count == 1
        assert "Последнее отправленное сообщение:" in result.telegram_text
        assert "sent follow-up chinese text" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_legacy_helpers_are_unreachable(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                last_check_result_json={
                    "checked_at": "2026-06-21T05:00:00+00:00",
                    "missing_info": ["material"],
                    "recommended_next_step_ru": "Ready to send the stale draft.",
                },
                negotiation_memory_json=_canonical_memory(
                    task_id=task_id,
                    negotiation_status="requirements_confirmed",
                    recommendation="Canonical recommendation: review the confirmed quote.",
                    requirements=[("material", "confirmed")],
                ),
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        def legacy_helper_must_not_run(*_: Any, **__: Any) -> Any:
            raise AssertionError("legacy summary helper must not run through the compatibility alias")

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)
        monkeypatch.setattr(summary_module, "_format_full_summary", legacy_helper_must_not_run)
        monkeypatch.setattr(summary_module, "_facts_from_context", legacy_helper_must_not_run)
        monkeypatch.setattr(summary_module, "_missing_info_from_context_or_facts", legacy_helper_must_not_run)
        monkeypatch.setattr(summary_module, "_recommendation_text", legacy_helper_must_not_run)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "ready_for_user_decision"
        assert result.missing_fields.fields == []
        assert "Ready to send the stale draft." not in result.telegram_text
        assert "Данных по всем вопросам достаточно" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_uses_canonical_actionable_and_deferred_fields(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                last_check_result_json={
                    "checked_at": "2026-06-21T05:00:00+00:00",
                    "missing_info": ["box_dimensions"],
                },
                negotiation_memory_json=_original_not_asked_with_deferred_memory(task_id=task_id),
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "needs_more_info"
        assert result.missing_fields.fields == ["direct_kazakhstan_shipping"]
        assert result.deferred_fields.fields == ["box_dimensions"]
        assert "Box_dimensions" not in result.telegram_text
        assert "поставщик предоставит данные после упаковки" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_canonical_needs_review_overrides_stale_ready_recommendation(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(
                task_id=task_id,
                last_check_result_json={
                    "checked_at": "2026-06-21T05:00:00+00:00",
                    "missing_info": [],
                    "recommended_next_step_ru": "Ready to send the stale draft.",
                },
                negotiation_memory_json=_canonical_memory(
                    task_id=task_id,
                    negotiation_status="needs_review",
                    recommendation="Canonical recommendation: review the conflict.",
                    requirements=[("lead_time", "unresolved")],
                    conflicts=[{"field": "lead_time", "reason": "contradictory supplier evidence"}],
                ),
            )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "needs_manual_review"
        assert result.canonical_negotiation_status == "needs_review"
        assert result.canonical_conflicts
        assert "Поставщик дал противоречивые данные по полю «срок производства/отправки»" in result.telegram_text
        assert "Ready to send the stale draft." not in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_preserves_canonical_task_not_found(monkeypatch) -> None:
    async def run() -> None:
        async def no_task(*, task_id: int) -> None:
            assert task_id == 45
            return None

        monkeypatch.setattr(summary_module, "get_negotiation_task", no_task)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "task_not_found"
        assert "не найдена" in result.telegram_text
        assert "Браузер не открывался, ничего не отправлено." in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_handler_uses_service_and_answers(monkeypatch) -> None:
    class FakeSummaryService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def build_summary(self, **kwargs: Any) -> SimpleNamespace:
            self.calls.append(kwargs)
            return SimpleNamespace(telegram_text="summary text")

    async def run() -> None:
        fake_service = FakeSummaryService()
        monkeypatch.setattr(bot_module, "negotiation_summary_service", fake_service)
        message = FakeMessage("/negotiation_summary 45")

        await negotiation_summary_handler(message)

        assert fake_service.calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert message.answers == [("summary text", {"disable_web_page_preview": True})]

    asyncio.run(run())


def test_negotiation_summary_does_not_import_or_call_browser_send_code() -> None:
    source = inspect.getsource(summary_module)
    handler_source = inspect.getsource(negotiation_summary_handler)
    summary_1688_source = inspect.getsource(summary_1688_handler)

    forbidden_terms = (
        "playwright",
        "Controller1688",
        "MessageComposer",
        "send_message_for_url",
        "send_latest_pending_reply",
        "open_supplier_chat",
        "read_chat_messages",
    )
    for term in forbidden_terms:
        assert term not in source
        assert term not in handler_source
        assert term not in summary_1688_source


def test_negotiation_summary_delegates_to_canonical_projection_exactly_once(monkeypatch) -> None:
    async def run() -> None:
        expected = SimpleNamespace(task_id=45, status="canonical-result")
        calls: list[dict[str, int]] = []

        async def build_canonical(**kwargs: int) -> SimpleNamespace:
            calls.append(kwargs)
            return expected

        service = NegotiationSummaryService()
        monkeypatch.setattr(service, "build_1688_summary", build_canonical)

        assert await service.build_summary(task_id=45, telegram_user_id=42) is expected
        assert calls == [{"task_id": 45, "telegram_user_id": 42}]

    asyncio.run(run())
