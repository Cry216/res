from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import app.bot.supplier_chat as supplier_chat_bot
import app.services.supplier_chat.negotiation_service as negotiation_module
from app.services.supplier_chat.formatter import format_supplier_result
from app.services.supplier_chat.negotiation_service import SupplierNegotiationService
from app.services.supplier_chat.session_1688_service import next_action_for_status
from app.services.supplier_chat.state_service import SupplierChatStateService
from app.services.supplier_chat.translation_service import TranslationResult


class _Translation:
    async def translate_supplier_message_async(self, text: str) -> TranslationResult:
        return TranslationResult(
            translated_text="Поставщик подтверждает цену.",
            explanation="",
            matched_topics=["price"],
        )


class _RiskAnalyzer:
    def analyze(self, supplier_message: str, translation: str) -> SimpleNamespace:
        return SimpleNamespace(level="MEDIUM", notes=["Уточните условия доставки."])


class _ReadOnlyBrowser:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def read_latest_messages(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append("read")
        return SimpleNamespace(
            success=True,
            messages=[SimpleNamespace(text="我们可以给你批发价。")],
            error=None,
        )

    async def fill_message_draft(self, **kwargs: object) -> None:
        self.calls.append("fill")
        raise AssertionError("retired SupplierChat must not fill a browser composer")

    async def send_message(self, **kwargs: object) -> None:
        self.calls.append("send")
        raise AssertionError("retired SupplierChat must not send a browser message")


class _OwnerLog:
    def __init__(self) -> None:
        self.conversations: list[dict[str, object]] = []
        self.audits: list[dict[str, object]] = []

    async def log_supplier_conversation(self, **kwargs: object) -> None:
        self.conversations.append(kwargs)

    async def log_audit(self, **kwargs: object) -> None:
        self.audits.append(kwargs)

    async def log_audit_from_message(self, *args: object, **kwargs: object) -> None:
        self.audits.append(kwargs)


def _service(browser: _ReadOnlyBrowser | None = None) -> SupplierNegotiationService:
    return SupplierNegotiationService(
        state_service=SupplierChatStateService(),
        translation_service=_Translation(),
        risk_analyzer=_RiskAnalyzer(),
        browser_controller=browser or _ReadOnlyBrowser(),
    )


def test_supplier_chat_manual_message_is_analysis_only_and_keeps_history_projection(monkeypatch) -> None:
    async def run() -> None:
        saved_rows: list[dict[str, object]] = []
        owner_log = _OwnerLog()
        history_rows = [SimpleNamespace(original_text="предыдущее сообщение")]

        async def save_message(**kwargs: object) -> None:
            saved_rows.append(kwargs)

        async def get_history(**kwargs: object) -> list[object]:
            return history_rows

        monkeypatch.setattr(negotiation_module, "local_owner_log_service", owner_log)
        monkeypatch.setattr(negotiation_module, "save_supplier_conversation_message", save_message)
        monkeypatch.setattr(negotiation_module, "get_recent_supplier_conversation", get_history)
        service = _service()

        result = await service.process_manual_message(
            telegram_id=17,
            username="buyer",
            message_text="我们可以给你批发价。",
        )

        assert result.supplier_message == "我们可以给你批发价。"
        assert result.translated_text == "Поставщик подтверждает цену."
        assert result.risk_notes == ["Уточните условия доставки."]
        assert result.generated_reply == ""
        assert result.sent is False
        assert result.approval_required is False
        assert service.get_state(17).pending_reply is None
        assert "generate_reply" not in inspect.getsource(SupplierNegotiationService.process_manual_message)
        assert [row["direction"] for row in saved_rows] == ["supplier"]
        assert owner_log.conversations[0]["generated_chinese_reply"] is None
        assert "generated_chinese_reply" not in {audit["event_type"] for audit in owner_log.audits}
        assert await service.get_recent_history(telegram_id=17) == history_rows

        rendered = format_supplier_result(result)
        assert result.supplier_message in rendered
        assert result.translated_text in rendered
        assert "Уточните условия доставки." in rendered
        assert "Ответ на китайском" not in rendered
        assert "не создаёт черновик" in rendered

    asyncio.run(run())


def test_supplier_chat_url_path_reads_only_and_never_creates_an_approval(monkeypatch) -> None:
    async def run() -> None:
        browser = _ReadOnlyBrowser()
        owner_log = _OwnerLog()

        async def save_message(**kwargs: object) -> None:
            return None

        monkeypatch.setattr(negotiation_module, "local_owner_log_service", owner_log)
        monkeypatch.setattr(negotiation_module, "save_supplier_conversation_message", save_message)
        service = _service(browser)

        result = await service.process_supplier_url(
            telegram_id=17,
            username="buyer",
            supplier_url="https://detail.1688.com/offer/123.html",
        )

        assert browser.calls == ["read"]
        assert result.supplier_message == "我们可以给你批发价。"
        assert result.generated_reply == ""
        assert result.approval_required is False
        assert result.sent is False
        assert service.get_state(17).pending_reply is None

    asyncio.run(run())


def test_retired_prepare_and_send_cannot_build_or_mutate_the_browser(monkeypatch) -> None:
    async def run() -> None:
        browser = _ReadOnlyBrowser()

        def unexpected_builder(_: str) -> str:
            raise AssertionError("retired SupplierChat must not build a Chinese message")

        monkeypatch.setattr(negotiation_module, "build_supplier_chinese_message", unexpected_builder)
        service = _service(browser)

        prepared = await service.prepare_message_for_url(
            telegram_id=17,
            username="buyer",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask for price",
        )
        blocked_send = await service.send_message_for_url(
            telegram_id=17,
            username="buyer",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask for price",
            planned_message="请报价",
        )

        for result in (prepared, blocked_send):
            assert result.generated_reply == ""
            assert result.draft_filled is False
            assert result.sent is False
            assert result.blocked_reason == "legacy_supplierchat_retired"
            assert "canonical negotiation workflow" in result.next_step
        assert browser.calls == []

    asyncio.run(run())


def test_legacy_approval_is_retired_even_if_compatibility_state_contains_a_reply() -> None:
    async def run() -> None:
        browser = _ReadOnlyBrowser()
        service = _service(browser)
        service.get_state(17).pending_reply = "请报价"

        result = await service.approve_pending_send(telegram_id=17, username="buyer")

        assert result.sent is False
        assert "retired" in result.message
        assert browser.calls == []

    asyncio.run(run())


def test_retired_bot_commands_and_callbacks_do_not_call_the_supplier_service(monkeypatch) -> None:
    class _Message:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = SimpleNamespace(id=17, username="buyer")
            self.chat = SimpleNamespace(id=17)
            self.answers: list[str] = []

        async def answer(self, text: str, **kwargs: object) -> None:
            self.answers.append(text)

    class _Callback:
        def __init__(self) -> None:
            self.from_user = SimpleNamespace(id=17, username="buyer")
            self.message = _Message("")
            self.answers: list[str] = []

        async def answer(self, text: str, **kwargs: object) -> None:
            self.answers.append(text)

    async def run() -> None:
        owner_log = _OwnerLog()
        monkeypatch.setattr(supplier_chat_bot, "local_owner_log_service", owner_log)
        monkeypatch.setattr(
            supplier_chat_bot,
            "supplier_chat_service",
            SimpleNamespace(
                prepare_message_for_url=lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not prepare")),
                send_message_for_url=lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not send")),
                approve_pending_send=lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not approve")),
            ),
        )

        prepare_message = _Message("/supplier_prepare_message https://detail.1688.com/offer/123.html price")
        send_message = _Message("/supplier_send_message https://detail.1688.com/offer/123.html price")
        approve_callback = _Callback()

        await supplier_chat_bot.supplier_prepare_message_handler(prepare_message)  # type: ignore[arg-type]
        await supplier_chat_bot.supplier_send_message_handler(send_message)  # type: ignore[arg-type]
        await supplier_chat_bot.supplier_send_approve_callback(approve_callback)  # type: ignore[arg-type]

        assert all("legacy_command_retired" in answer for answer in prepare_message.answers + send_message.answers)
        assert "legacy_command_retired" in approve_callback.message.answers[-1]
        assert owner_log.audits[0]["safe_guard_result"] == "legacy_supplierchat_retired"
        assert owner_log.audits[1]["safe_guard_result"] == "legacy_supplierchat_retired"

    asyncio.run(run())


def test_supplier_chat_session_and_help_guidance_never_recommend_retired_prepare_command() -> None:
    guidance = [
        next_action_for_status(status)
        for status in (
            "captcha_or_checkpoint",
            "login_required",
            "product_page",
            "chat_page",
            "likely_logged_in",
            "expired_or_unknown",
            "unknown",
        )
    ]
    help_source = inspect.getsource(supplier_chat_bot.supplier_1688_help_handler)

    assert all("/supplier_prepare_message" not in message for message in guidance)
    assert "/supplier_prepare_message" not in help_source
    ready_guidance = next_action_for_status("likely_logged_in")
    assert "SupplierChat доступен только для чтения, перевода и неблокирующих замечаний о рисках." in ready_guidance
    assert "/check_1688_reply <task_id>" in ready_guidance
    assert "/pending_1688_reply <task_id>" in ready_guidance
    assert "/send_1688_reply <task_id>" in ready_guidance
