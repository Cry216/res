from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.supplier_message_planner import SupplierMessagePlanner


KAZAKHSTAN_DELIVERY_REQUEST = (
    "Хочу узнать, доставляете ли вы этот товар в Казахстан. Если да, каким способом "
    "отправляете, сколько примерно занимает доставка и сколько она стоит. Также хочу "
    "узнать, в какой упаковке приходит товар и насколько хорошо он защищён от повреждений "
    "во время перевозки."
)


def test_many_related_questions_are_combined_into_single_message() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(
        instruction="спроси цену за 100 штук, скидку, фото, упаковку"
    )

    assert plan.send_allowed is True
    assert plan.message_strategy == "single_message"
    assert plan.split_count == 1
    assert len(plan.messages_to_send) == 1
    message = plan.messages_to_send[0]
    assert "100" in message
    assert "价格" in message
    assert "实拍" in message
    assert "包装" in message
    assert "\n1." not in message


def test_kazakhstan_delivery_and_transport_packaging_intents_are_preserved() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(instruction=KAZAKHSTAN_DELIVERY_REQUEST)

    assert plan.send_allowed is True
    assert plan.message_strategy == "single_message"
    assert len(plan.messages_to_send) == 1
    draft = plan.messages_to_send[0]
    assert "哈萨克斯坦" in draft
    assert "运输方式" in draft
    assert "多长时间" in draft
    assert "运费" in draft
    assert "什么包装" in draft
    assert "防护" in draft and "损坏" in draft
    for unrelated in ("每箱数量", "毛重", "包装尺寸", "起订量", "单价", "价格"):
        assert unrelated not in draft


def test_unrelated_material_and_color_request_stays_semantically_faithful() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(
        instruction="Пожалуйста, уточните материал товара и доступные цвета."
    )

    assert plan.send_allowed is True
    draft = plan.messages_to_send[0]
    assert "材质" in draft
    assert "颜色" in draft
    for unrelated in ("哈萨克斯坦", "运输方式", "运费", "包装", "毛重", "每箱数量", "起订量"):
        assert unrelated not in draft


def test_greeting_only_becomes_useful_supplier_question() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(instruction="просто напиши привет")

    assert plan.send_allowed is True
    assert plan.message_strategy == "single_message"
    assert plan.messages_to_send == ["您好，请问这个产品还可以订购吗？"]


def test_duplicate_product_blocks_first_contact() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(
        instruction="спроси цену за 100 штук",
        duplicate_risk=True,
    )

    assert plan.send_allowed is False
    assert plan.message_strategy == "block_duplicate"
    assert plan.duplicate_risk is True
    assert plan.messages_to_send == []


def test_very_long_instruction_is_compressed_and_never_split_into_spam() -> None:
    instruction = (
        "спроси цену, доставку, кастомный логотип, договор, сертификаты, "
        "гарантию, сроки производства, фото, видео, упаковку, коробку, вес, "
        "образец, скидку "
        + "подробно " * 120
    )

    plan = SupplierMessagePlanner().plan_first_contact(instruction=instruction, allow_two_step=True)

    assert plan.send_allowed is True
    assert plan.message_strategy in {"single_message", "two_step_message"}
    assert len(plan.messages_to_send) <= 2
    assert all("\n1." not in message for message in plan.messages_to_send)
    assert any("compressed" in warning.lower() for warning in plan.warnings)


def test_unclear_instruction_returns_draft_only_or_review() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(instruction="???")

    assert plan.send_allowed is False
    assert plan.message_strategy in {"draft_only", "needs_human_review"}
    assert plan.messages_to_send


def test_force_duplicate_allows_send_with_warning() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(
        instruction="спроси цену за 100 штук",
        duplicate_risk=True,
        force=True,
    )

    assert plan.send_allowed is True
    assert plan.message_strategy == "single_message"
    assert plan.duplicate_risk is True
    assert any("--force" in warning for warning in plan.warnings)


def test_planner_never_returns_more_than_two_messages() -> None:
    plan = SupplierMessagePlanner().plan_first_contact(
        instruction=(
            "price moq discount photos video packaging carton sample material size "
            "weight logo certificates warranty production shipping neutral"
        ),
        allow_two_step=True,
    )

    assert len(plan.messages_to_send) <= 2
    assert plan.split_count == len(plan.messages_to_send)


class FakeSender:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send_message_for_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        request_text: str,
        planned_message: str | None = None,
    ) -> SimpleNamespace:
        self.calls.append(
            {
                "telegram_id": telegram_id,
                "username": username,
                "supplier_url": supplier_url,
                "request_text": request_text,
                "planned_message": planned_message,
            }
        )
        return SimpleNamespace(
            supplier_url=supplier_url,
            request_text=request_text,
            generated_reply=planned_message or "",
            supplier_chat_url=None,
            sent=True,
            status=None,
            blocked_reason=None,
            browser_error=None,
            manual_required_reason=None,
        )


class FakeFirstContactSender:
    def __init__(self) -> None:
        self.first_contact_calls: list[dict[str, Any]] = []
        self.generic_calls: list[dict[str, Any]] = []

    async def send_first_contact_message_for_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        request_text: str,
        planned_message: str,
    ) -> SimpleNamespace:
        self.first_contact_calls.append(
            {
                "telegram_id": telegram_id,
                "username": username,
                "supplier_url": supplier_url,
                "request_text": request_text,
                "planned_message": planned_message,
            }
        )
        return SimpleNamespace(
            supplier_url=supplier_url,
            request_text=request_text,
            generated_reply=planned_message,
            supplier_chat_url="https://air.1688.com/chat",
            sent=True,
            status=None,
            blocked_reason=None,
            browser_error=None,
            manual_required_reason=None,
        )


async def _fake_saved_pending_draft(**kwargs: Any) -> dict[str, Any]:
    return {"draft_revision": 1}

    async def send_message_for_url(self, **kwargs: Any) -> SimpleNamespace:
        self.generic_calls.append(kwargs)
        raise AssertionError("first contact must use UC first-contact sender")


def test_first_message_service_creates_one_approval_required_draft(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    async def run() -> None:
        created: list[dict[str, Any]] = []
        updates: list[dict[str, Any]] = []
        pending_drafts: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any):
            return None

        async def fake_create_task(**kwargs: Any):
            created.append(kwargs)
            return SimpleNamespace(task_id=321)

        async def fake_update_task(**kwargs: Any):
            updates.append(kwargs)

        async def fake_save_pending(**kwargs: Any):
            pending_drafts.append(kwargs)
            return {"draft_revision": 1}

        sender = FakeSender()
        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(first_message_module, "save_pending_1688_reply_suggestion", fake_save_pending)

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html?spm=test",
            instruction="спроси цену за 100 штук, фото, упаковку",
        )

        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert outcome.message_strategy == "single_message"
        assert sender.calls == []
        assert len(pending_drafts) == 1
        planned_message = pending_drafts[0]["suggested_reply_text"]
        assert planned_message == outcome.sent_message_zh
        assert "100" in planned_message
        assert "\n1." not in planned_message
        assert created[0]["product_url"] == "https://detail.1688.com/offer/123.html"
        assert updates[-1]["status"] == NegotiationTaskStatus.NEEDS_REVIEW

    asyncio.run(run())


def test_first_message_service_persists_faithful_kazakhstan_draft_without_sending(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    async def run() -> None:
        created: list[dict[str, Any]] = []
        pending_drafts: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any):
            return None

        async def fake_create_task(**kwargs: Any):
            created.append(kwargs)
            return SimpleNamespace(task_id=654)

        async def fake_update_task(**kwargs: Any):
            return None

        async def fake_save_pending(**kwargs: Any):
            pending_drafts.append(kwargs)
            return {"draft_revision": 1}

        sender = FakeSender()
        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(first_message_module, "save_pending_1688_reply_suggestion", fake_save_pending)

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="buyer",
            product_url="https://detail.1688.com/offer/123.html",
            instruction=KAZAKHSTAN_DELIVERY_REQUEST,
        )

        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert sender.calls == []
        assert created[0]["conditions"] == KAZAKHSTAN_DELIVERY_REQUEST
        assert len(pending_drafts) == 1
        draft = pending_drafts[0]["suggested_reply_text"]
        assert draft == outcome.sent_message_zh
        for required in ("哈萨克斯坦", "运输方式", "多长时间", "运费", "什么包装", "防护", "损坏"):
            assert required in draft
        for unrelated in ("每箱数量", "毛重", "包装尺寸", "起订量", "单价", "价格"):
            assert unrelated not in draft

    asyncio.run(run())


def test_first_message_service_does_not_use_legacy_first_contact_sender(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    async def run() -> None:
        async def fake_find_duplicate(**kwargs: Any):
            return None

        async def fake_create_task(**kwargs: Any):
            return SimpleNamespace(task_id=421)

        async def fake_update_task(**kwargs: Any):
            return None

        async def fake_save_pending(**kwargs: Any):
            return {"draft_revision": 1}

        sender = FakeFirstContactSender()
        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(first_message_module, "save_pending_1688_reply_suggestion", fake_save_pending)

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="ask discount for 30 pcs and shipping",
        )

        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert sender.first_contact_calls == []
        assert sender.generic_calls == []

    asyncio.run(run())


def test_first_message_service_does_not_open_chat_before_approval(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    class ChatOpenedSender:
        async def send_first_contact_message_for_url(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                supplier_url=kwargs["supplier_url"],
                request_text=kwargs["request_text"],
                generated_reply=kwargs["planned_message"],
                supplier_chat_url="https://air.1688.com/chat",
                sent=False,
                status="chat_opened",
                blocked_reason=None,
                browser_error="chat_opened",
                manual_required_reason=None,
            )

    async def run() -> None:
        updates: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any):
            return None

        async def fake_create_task(**kwargs: Any):
            return SimpleNamespace(task_id=422)

        async def fake_update_task(**kwargs: Any):
            updates.append(kwargs)

        async def fake_save_pending(**kwargs: Any):
            return {"draft_revision": 1}

        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(first_message_module, "save_pending_1688_reply_suggestion", fake_save_pending)

        outcome = await NegotiationFirstMessageService(sender=ChatOpenedSender()).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="ask discount for 30 pcs and shipping",
        )

        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert outcome.supplier_chat_url is None
        assert updates[-1]["status"] == NegotiationTaskStatus.NEEDS_REVIEW
        assert updates[-1]["last_error"] == "approval_required"

    asyncio.run(run())


def test_first_message_service_does_not_reach_login_before_approval(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    class LoginRequiredSender:
        async def send_first_contact_message_for_url(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                supplier_url=kwargs["supplier_url"],
                request_text=kwargs["request_text"],
                generated_reply=kwargs["planned_message"],
                supplier_chat_url="https://login.1688.com/",
                sent=False,
                status="manual_required",
                blocked_reason=None,
                browser_error="login_required",
                manual_required_reason=(
                    "❌ 1688 requires authorization.\n"
                    "Chrome was opened.\n"
                    "Please login manually, close Chrome, then repeat /negotiate_1688."
                ),
            )

    async def run() -> None:
        updates: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any):
            return None

        async def fake_create_task(**kwargs: Any):
            return SimpleNamespace(task_id=422)

        async def fake_update_task(**kwargs: Any):
            updates.append(kwargs)

        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(
            first_message_module,
            "save_pending_1688_reply_suggestion",
            _fake_saved_pending_draft,
        )

        outcome = await NegotiationFirstMessageService(sender=LoginRequiredSender()).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="ask discount for 30 pcs and shipping",
        )

        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert updates[-1]["last_error"] == "approval_required"

    asyncio.run(run())


def test_first_message_service_duplicate_does_not_create_task_or_open_sender(monkeypatch, caplog) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    async def run() -> None:
        async def fake_find_duplicate(**kwargs: Any):
            return SimpleNamespace(
                task_id=99,
                status=NegotiationTaskStatus.SENT.value,
                supplier_chat_url="https://air.1688.com/chat",
                sent_message_ru="спроси цену за 100 штук",
                sent_message_zh="您好，请问如果订购100个，价格是多少？谢谢。",
            )

        async def fake_create_task(**kwargs: Any):
            raise AssertionError("duplicate block must not create a new task")

        async def fake_update_task(**kwargs: Any):
            raise AssertionError("duplicate block must not update task status")

        sender = FakeSender()
        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        caplog.set_level(logging.INFO, logger=first_message_module.__name__)

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="спроси цену за 100 штук",
        )

        assert outcome.task_id == 99
        assert outcome.status == NegotiationTaskStatus.SENT.value
        assert outcome.message_strategy == "block_duplicate"
        assert outcome.last_error is None
        assert outcome.duplicate_blocked is True
        assert sender.calls == []
        assert "[NEGOTIATION_GUARD] duplicate_blocked=true" in caplog.text
        assert "[NEGOTIATION_GUARD] existing_task_id=99" in caplog.text
        assert "[NEGOTIATION_GUARD] new_task_created=false" in caplog.text

    asyncio.run(run())


def test_first_message_service_force_duplicate_creates_new_approval_draft(monkeypatch) -> None:
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")
    models = pytest.importorskip("app.db.models")
    NegotiationFirstMessageService = first_message_module.NegotiationFirstMessageService
    NegotiationTaskStatus = models.NegotiationTaskStatus

    async def run() -> None:
        created: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any):
            return SimpleNamespace(
                task_id=99,
                status=NegotiationTaskStatus.SENT.value,
                sent_message_zh="您好，请问价格是多少？谢谢。",
            )

        async def fake_create_task(**kwargs: Any):
            created.append(kwargs)
            return SimpleNamespace(task_id=323)

        async def fake_update_task(**kwargs: Any):
            return None

        sender = FakeSender()
        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)
        monkeypatch.setattr(
            first_message_module,
            "save_pending_1688_reply_suggestion",
            _fake_saved_pending_draft,
        )

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="seller",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="спроси цену за 100 штук",
            force=True,
        )

        assert outcome.task_id == 323
        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        assert outcome.duplicate_blocked is False
        assert outcome.duplicate_risk is True
        assert created
        assert sender.calls == []

    asyncio.run(run())


def test_telegram_duplicate_response_is_user_friendly() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=43,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="спроси цену за 100 штук",
        sent_message_zh="您好，请问价格是多少？谢谢。",
        status="sent",
        last_error=None,
        message_strategy="block_duplicate",
        duplicate_risk=True,
        duplicate_blocked=True,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Duplicate blocked" in text
    assert "Existing Task ID: 43" in text
    assert "Status: sent" in text
    assert "/negotiation_status 43" in text
    assert "--force" in text
    assert "Planner strategy" not in text
    assert "planner_block_duplicate" not in text
    assert "Last error" not in text
    assert "Planned message" not in text


def test_telegram_first_contact_login_required_response_is_clear() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=44,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://login.1688.com/",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="您好，请问价格是多少？谢谢。",
        status="needs_review",
        last_error="login_required",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Task ID: 44" in text
    assert "Status: needs_review" in text
    assert "Result: login_required" in text
    assert "❌ 1688 requires authorization." in text
    assert "Chrome was opened." in text
    assert "Please login manually, close Chrome, then repeat /negotiate_1688." in text
    assert "Manual review is needed" not in text
    assert "Last error" not in text


def test_telegram_first_contact_input_not_found_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=45,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="input_not_found",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: input_not_found" in text
    assert "Last error: input_not_found" in text


def test_telegram_first_contact_send_button_not_found_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=47,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="send_button_not_found",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: send_button_not_found" in text
    assert "Last error: send_button_not_found" in text


def test_telegram_first_contact_send_click_ignored_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=49,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="send_click_ignored",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: send_click_ignored" in text
    assert "Last error: send_click_ignored" in text


def test_telegram_first_contact_sent_response_mentions_sent() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=46,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="sent",
        last_error=None,
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
        duration_seconds=7.4,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: sent" in text
    assert "Result: sent" in text
    assert "Duration: 7.4s" in text


def test_telegram_first_contact_chat_opened_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=48,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="chat_opened",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: chat_opened" in text
    assert "No message was typed or sent." in text
    assert "Result: sent" not in text


def test_telegram_first_contact_timeout_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=50,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="https://detail.1688.com/offer/123.html",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="automation_timeout",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
        duration_seconds=30.1,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: automation_timeout" in text
    assert "Duration: 30.1s" in text
    assert "Meaning: first contact automation exceeded the allowed time budget." in text


def test_telegram_first_contact_product_not_usable_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=51,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url="about:blank",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="product_not_usable",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: product_not_usable" in text
    assert "Manual review is needed." in text


def test_telegram_first_contact_wrong_product_tab_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=52,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/625516168777.html",
        supplier_chat_url="https://detail.1688.com/offer/857795412573.html",
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="wrong_product_tab",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: wrong_product_tab" in text
    assert "Meaning: browser switched to a tab for a different offerId." in text


def test_telegram_first_contact_window_closed_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=49,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url=None,
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="needs_review",
        last_error="window_closed",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: needs_review" in text
    assert "Result: window_closed" in text
    assert "No message was typed or sent." in text


def test_telegram_first_contact_browser_version_mismatch_response_is_explicit() -> None:
    bot_module = pytest.importorskip("app.bot.negotiation_1688")
    first_message_module = pytest.importorskip("app.services.negotiation_1688_first_message_service")

    outcome = first_message_module.NegotiationFirstMessageOutcome(
        task_id=47,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/123.html",
        supplier_chat_url=None,
        sent_message_ru="ask discount for 30 pcs",
        sent_message_zh="hello supplier",
        status="failed",
        last_error="browser_version_mismatch",
        message_strategy="single_message",
        duplicate_risk=False,
        duplicate_blocked=False,
    )

    text = bot_module.format_negotiation_first_message_result(outcome)

    assert "Status: failed" in text
    assert "Result: browser_version_mismatch" in text
    assert "Meaning: ChromeDriver version does not match installed Chrome." in text
    assert "UC_CHROME_VERSION_MAIN" in text
