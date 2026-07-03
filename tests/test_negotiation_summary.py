from __future__ import annotations

import asyncio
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


class FakeMessage:
    def __init__(self, text: str, user_id: int = 42) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username="test_user")
        self.chat = SimpleNamespace(id=user_id)
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


def test_negotiation_summary_returns_task_summary_with_supplier_messages(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.status == "ok"
        assert result.check_context_exists is True
        assert result.supplier_messages_count == 3
        text = result.telegram_text
        assert "Task ID: 45" in text
        assert "Supplier replies:" in text
        assert "50пјЊ60пјЊ70" in text
        assert "иЈ…50" in text
        assert "32е…¬ж–¤" in text
        assert "* Price: unclear" in text
        assert "* Packaging: иЈ…50" in text
        assert "Clarify the numbers" in text
        assert "No browser opened. No message was sent." in text

    asyncio.run(run())


def test_summary_1688_shows_structured_status_refusal_recommendation_and_pending_reply(monkeypatch) -> None:
    async def run() -> None:
        pending = {
            "suggested_reply_text": (
                "\u53ef\u4ee5\u53d1\u5230\u4e2d\u56fd\u56fd\u5185\u4ed3\u5e93"
                "\u6216\u8d27\u4ee3\u5417\uff1f"
            ),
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
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        text = result.telegram_text
        assert result.status == "needs_more_info"
        assert "Task ID: 72" in text
        assert "Status: needs_more_info" in text
        assert "Supplier: \u745e\u5b89\u7537\u978b\u5b9e\u529b\u5546\u5bb6" in text
        assert "Offer ID: 857795412573" in text
        assert "Original request:" in text
        assert "* Quantity: 10 pcs requested" in text
        assert "* Direct international shipping: refused by supplier" in text
        assert '* Supplier said: "\u6211\u4eec\u6ca1\u6709\u76f4\u63a5\u53d1\u56fd\u5916\u7684"' in text
        assert "* Exact unit price for 10 pcs" in text
        assert "* Can ship to China warehouse/freight forwarder" in text
        assert "* China domestic shipping cost" in text
        assert "* Dispatch time" in text
        assert "* Package weight/dimensions" in text
        assert "* supplier does not ship directly abroad" in text
        assert (
            "Ask whether the supplier can ship to a China domestic warehouse/freight forwarder "
            "and request exact price, domestic shipping cost, dispatch time, package weight and dimensions."
        ) in text
        assert "Latest suggested draft:" in text
        assert "\u53ef\u4ee5\u53d1\u5230\u4e2d\u56fd\u56fd\u5185\u4ed3\u5e93" in text
        assert "Not sent yet." in text
        assert text.endswith("No browser was opened. No message was sent.")

    asyncio.run(run())


def test_summary_1688_shows_sent_manual_followup_instead_of_no_saved_draft(monkeypatch) -> None:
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
        assert "Last sent follow-up:" in text
        assert sent_followup in text
        assert "Sent after user approval." in text
        assert "Latest suggested reply: none saved" not in text
        assert "* Exact unit price for 33 pcs" in text
        assert "* Shipping path" in text
        assert "* Kazakhstan/international shipping cost" in text
        assert "* Dispatch time" in text
        assert "* Package weight/dimensions" in text
        assert text.endswith("No browser was opened. No message was sent.")

    asyncio.run(run())


def test_summary_1688_handles_no_pending_reply_gracefully(monkeypatch) -> None:
    async def run() -> None:
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price and logistics",
            last_supplier_messages_json=[{"text": "\u6211\u4eec\u6ca1\u6709\u76f4\u63a5\u53d1\u56fd\u5916\u7684"}],
            last_check_result_json={"checked_at": "2026-06-21T05:00:00+00:00"},
            pending_suggested_reply_json=None,
        )

        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)

        assert "Suggested draft/follow-up:" in result.telegram_text
        assert "No draft or sent follow-up saved." in result.telegram_text
        assert result.telegram_text.endswith("No browser was opened. No message was sent.")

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
        assert "Status: waiting_supplier" in text
        assert "Waiting for supplier. Platform notice received, no useful supplier details yet." in text
        assert "No draft or sent follow-up saved." in text
        assert "Latest suggested reply: none saved" not in text
        assert notice_text not in text
        assert text.endswith("No browser was opened. No message was sent.")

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
        assert "Run /check_1688_reply 72 first." in result.telegram_text
        assert result.telegram_text.endswith("No browser was opened. No message was sent.")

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
        assert "Task ID: 999" in result.telegram_text
        assert "Status: task_not_found" in result.telegram_text
        assert "Task not found." in result.telegram_text
        assert result.telegram_text.endswith("No browser was opened. No message was sent.")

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
        assert "This negotiation task belongs to another Telegram user." in result.telegram_text
        assert result.telegram_text.endswith("No browser was opened. No message was sent.")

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
        assert "another Telegram user" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_missing_task_id_returns_usage() -> None:
    async def run() -> None:
        message = FakeMessage("/negotiation_summary")

        await negotiation_summary_handler(message)

        assert message.answers
        assert "Format: /negotiation_summary <task_id>" in message.answers[0][0]

    assert _parse_summary_task_id("") == (None, "missing")
    asyncio.run(run())


def test_negotiation_summary_invalid_task_id_returns_friendly_error() -> None:
    async def run() -> None:
        message = FakeMessage("/negotiation_summary abc")

        await negotiation_summary_handler(message)

        assert message.answers
        assert "positive number" in message.answers[0][0]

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
        assert "No supplier reply context saved yet. Run /negotiation_check 45 first." in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_no_followup_sent_returns_draft_hint(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert "No follow-up sent yet." in result.telegram_text
        assert "/negotiation_reply 45 <instruction>" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_followup_sent_appears_in_summary(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return [_followup(message_zh="sent follow-up chinese text")]

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.followup_messages_count == 1
        assert "Follow-up sent:" in result.telegram_text
        assert "sent follow-up chinese text" in result.telegram_text

    asyncio.run(run())


def test_negotiation_summary_current_context_guard_status_appears(monkeypatch) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return [_followup()]

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

        assert result.current_context_followup_sent is True
        assert "Follow-up already sent for current supplier reply context." in result.telegram_text
        assert "Wait for supplier reply, then run:" in result.telegram_text
        assert "/negotiation_check 45" in result.telegram_text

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


def test_negotiation_summary_logs_required_fields(monkeypatch, capsys) -> None:
    async def run() -> None:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            return _task(task_id=task_id)

        async def fake_messages(**_: Any) -> list[Any]:
            return [_followup()]

        monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)

        await NegotiationSummaryService().build_summary(task_id=45, telegram_user_id=42)

    asyncio.run(run())
    captured = capsys.readouterr().out
    assert "[NEGOTIATION_SUMMARY] task_id=45" in captured
    assert "[NEGOTIATION_SUMMARY] task_loaded=true" in captured
    assert "[NEGOTIATION_SUMMARY] check_context_exists=true" in captured
    assert "[NEGOTIATION_SUMMARY] supplier_messages_count=3" in captured
    assert "[NEGOTIATION_SUMMARY] followup_messages_count=1" in captured
    assert "[NEGOTIATION_SUMMARY] browser_opened=false" in captured
    assert "[NEGOTIATION_SUMMARY] message_sent=false" in captured
