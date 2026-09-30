from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import app.services.supplier_chat.negotiation_service as negotiation_module
import app.services.supplier_chat.safe_action_guard as safe_action_guard_module
from app.browser.controller_1688 import BrowserSendResult
from app.services.supplier_chat.negotiation_service import SupplierNegotiationService

MANUAL_REQUIRED_REASON = "Could not detect 1688 chat input, please copy this message manually"


class FakeBrowser:
    def __init__(self) -> None:
        self.drafts: list[dict[str, str | None]] = []
        self.sends: list[dict[str, str | None]] = []

    async def fill_message_draft(self, *, telegram_user_id: int, supplier_url: str | None, message_text: str):
        self.drafts.append({"supplier_url": supplier_url, "message_text": message_text})
        return BrowserSendResult(True, dry_run=True)

    async def send_message(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
        message_text: str,
        allow_send: bool,
        dry_run: bool,
    ):
        self.sends.append({"supplier_url": supplier_url, "message_text": message_text})
        return BrowserSendResult(True, dry_run=False)


class ManualRequiredBrowser(FakeBrowser):
    async def fill_message_draft(self, *, telegram_user_id: int, supplier_url: str | None, message_text: str):
        self.drafts.append({"supplier_url": supplier_url, "message_text": message_text})
        return BrowserSendResult(
            False,
            error="manual_required",
            status="manual_required",
            message_for_supplier=message_text,
            reason=MANUAL_REQUIRED_REASON,
        )

    async def send_message(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None,
        message_text: str,
        allow_send: bool,
        dry_run: bool,
    ):
        self.sends.append({"supplier_url": supplier_url, "message_text": message_text})
        return BrowserSendResult(
            False,
            error="manual_required",
            status="manual_required",
            message_for_supplier=message_text,
            reason=MANUAL_REQUIRED_REASON,
        )


class NoopOwnerLogService:
    async def log_supplier_conversation(self, **kwargs):
        return None

    async def log_audit(self, **kwargs):
        return None


class RecordingGuard:
    def __init__(self) -> None:
        self.validate_send_calls: list[dict[str, object]] = []
        self.record_sent_calls: list[dict[str, object]] = []

    def validate_message_content(self, message_text: str):
        return safe_action_guard_module.SafeActionResult(True)

    def validate_send(self, **kwargs):
        self.validate_send_calls.append(kwargs)
        return safe_action_guard_module.SafeActionResult(True)

    def record_sent(self, **kwargs):
        self.record_sent_calls.append(kwargs)


def test_prepare_message_is_retired_without_browser_mutation(monkeypatch) -> None:
    async def run() -> None:
        browser = FakeBrowser()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        service = SupplierNegotiationService(browser_controller=browser)

        result = await service.prepare_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="MOQ price photos carton packaging",
        )

        assert result.draft_filled is False
        assert result.sent is False
        assert result.generated_reply == ""
        assert result.blocked_reason == "legacy_supplierchat_retired"
        assert browser.drafts == []
        assert browser.sends == []
        assert "canonical negotiation workflow" in result.next_step

    asyncio.run(run())


def test_first_contact_ignores_global_auto_send_and_uses_uc(monkeypatch, caplog) -> None:
    async def run() -> None:
        browser_calls: list[dict[str, object]] = []

        async def fake_send_1688_message_with_uc(**kwargs):
            browser_calls.append(kwargs)
            return SimpleNamespace(
                success=True,
                message_sent=True,
                needs_auth=False,
                error=None,
                supplier_chat_url="https://air.1688.com/chat",
                browser_left_open=False,
            )

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.sent is True
        assert result.supplier_chat_url == "https://air.1688.com/chat"
        assert browser_calls == [
            {
                "url": "https://detail.1688.com/offer/123.html",
                "user_id": 42,
                "message_text": "hello supplier",
                "allow_unverified_chat_send": True,
            }
        ]
        assert guard.validate_send_calls[0]["auto_send"] is False
        assert guard.validate_send_calls[0]["user_approved"] is True
        assert guard.validate_send_calls[0]["ignore_dry_run"] is True
        assert guard.record_sent_calls
        assert "AUTO_SEND_1688_MESSAGES=False" in caplog.text
        assert "AUTO_SEND_1688_FIRST_CONTACT=True" in caplog.text
        assert "VISIBLE_1688_AUTOMATION=True" in caplog.text
        assert "ALLOW_UNVERIFIED_1688_CHAT_SEND=True" in caplog.text
        assert "sender_path=uc_first_contact" in caplog.text

    asyncio.run(run())


def test_first_contact_chat_opened_is_not_recorded_as_sent(monkeypatch, caplog) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            return SimpleNamespace(
                success=True,
                message_sent=False,
                needs_auth=False,
                error=None,
                supplier_chat_url="https://air.1688.com/chat",
                browser_left_open=True,
            )

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.sent is False
        assert result.draft_filled is False
        assert result.browser_error == "chat_opened"
        assert result.status == "chat_opened"
        assert result.supplier_chat_url == "https://air.1688.com/chat"
        assert result.message_for_supplier == "hello supplier"
        assert guard.record_sent_calls == []
        assert "failure_reason=chat_opened" in caplog.text

    asyncio.run(run())


def test_first_contact_blocks_unverified_send_when_local_override_is_disabled(monkeypatch, caplog) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            raise AssertionError("UC sender must not run when unverified chat send is disabled")

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=False,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.sent is False
        assert result.blocked_reason == "chat input/send selector is not verified"
        assert result.browser_error == "chat_input_send_selector_unverified"
        assert result.generated_reply == "hello supplier"
        assert guard.record_sent_calls == []
        assert "ALLOW_UNVERIFIED_1688_CHAT_SEND=False" in caplog.text
        assert "failure_reason=chat_input_send_selector_unverified" in caplog.text

    asyncio.run(run())


def test_first_contact_disabled_by_first_contact_flag(monkeypatch) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            raise AssertionError("UC sender must not run when first-contact auto-send is disabled")

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=True,
                auto_send_1688_first_contact=False,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=False,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.sent is False
        assert result.blocked_reason == "AUTO_SEND_1688_FIRST_CONTACT=false"
        assert result.generated_reply == "hello supplier"
        assert guard.validate_send_calls == []
        assert guard.record_sent_calls == []

    asyncio.run(run())


def test_first_contact_keeps_manual_login_review_copy_ready(monkeypatch, caplog) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            return SimpleNamespace(
                success=False,
                message_sent=False,
                needs_auth=True,
                error="captcha_or_login_detected",
                supplier_chat_url="https://login.1688.com/",
                browser_left_open=True,
            )

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.status == "manual_required"
        assert result.sent is False
        assert result.blocked_reason is None
        assert result.browser_error == "login_required"
        assert result.message_for_supplier == "hello supplier"
        assert result.supplier_chat_url == "https://login.1688.com/"
        assert result.manual_required_reason == negotiation_module.FIRST_CONTACT_AUTH_REQUIRED_MESSAGE
        assert "❌ 1688 requires authorization." in (result.next_step or "")
        assert "Please login manually, close Chrome, then repeat /negotiate_1688." in (result.next_step or "")
        assert guard.record_sent_calls == []
        assert "failure_reason=login_required" in caplog.text

    asyncio.run(run())


def test_first_contact_preserves_browser_version_mismatch(monkeypatch, caplog) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            return SimpleNamespace(
                success=False,
                message_sent=False,
                needs_auth=False,
                error="browser_version_mismatch",
                supplier_chat_url=None,
                browser_left_open=False,
            )

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.sent is False
        assert result.blocked_reason is None
        assert result.browser_error == "browser_version_mismatch"
        assert "failure_reason=browser_version_mismatch" in caplog.text
        assert guard.record_sent_calls == []

    asyncio.run(run())


def test_first_contact_preserves_send_button_not_found(monkeypatch, caplog) -> None:
    async def run() -> None:
        async def fake_send_1688_message_with_uc(**kwargs):
            return SimpleNamespace(
                success=False,
                message_sent=False,
                needs_auth=False,
                error="send_button_not_found",
                supplier_chat_url="https://air.1688.com/chat",
                browser_left_open=True,
            )

        guard = RecordingGuard()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=False,
                auto_send_1688_first_contact=True,
                visible_1688_automation=True,
                allow_unverified_1688_chat_send=True,
                dry_run_1688_chat=True,
            ),
        )
        service = SupplierNegotiationService(safe_guard=guard)
        caplog.set_level(logging.INFO, logger=negotiation_module.__name__)

        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask discount for 30 pcs",
            planned_message="hello supplier",
        )

        assert result.status == "manual_required"
        assert result.sent is False
        assert result.browser_error == "send_button_not_found"
        assert result.message_for_supplier == "hello supplier"
        assert result.supplier_chat_url == "https://air.1688.com/chat"
        assert guard.record_sent_calls == []
        assert "failure_reason=send_button_not_found" in caplog.text

    asyncio.run(run())


def test_first_contact_failure_reason_preserves_send_step_timeouts() -> None:
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="automation_timeout", needs_auth=False)
        )
        == "automation_timeout"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="product_not_usable", needs_auth=False)
        )
        == "product_not_usable"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="input_insert_timeout", needs_auth=False)
        )
        == "input_insert_timeout"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="message_insert_failed", needs_auth=False)
        )
        == "message_insert_failed"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="send_verify_timeout", needs_auth=False)
        )
        == "send_verify_timeout"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="chat_not_ready", needs_auth=False)
        )
        == "chat_not_ready"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="send_click_ignored", needs_auth=False)
        )
        == "send_click_ignored"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="sent_text_mismatch", needs_auth=False)
        )
        == "sent_text_mismatch"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="send_not_verified", needs_auth=False)
        )
        == "send_not_verified"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="wrong_help_click", needs_auth=False)
        )
        == "wrong_help_click"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="chat_button_not_found", needs_auth=False)
        )
        == "chat_button_not_found"
    )
    assert (
        negotiation_module._first_contact_failure_reason(
            SimpleNamespace(error="manual_action_required", needs_auth=False)
        )
        == "manual_action_required"
    )


def test_send_message_is_retired_regardless_of_auto_send_settings(monkeypatch) -> None:
    async def run() -> None:
        browser = FakeBrowser()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(auto_send_1688_messages=False, dry_run_1688_chat=True),
        )
        service = SupplierNegotiationService(browser_controller=browser)

        result = await service.send_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="MOQ price photos",
        )

        assert result.sent is False
        assert result.generated_reply == ""
        assert result.blocked_reason == "legacy_supplierchat_retired"
        assert browser.sends == []

    asyncio.run(run())


def test_send_message_is_retired_without_generating_a_reply(monkeypatch) -> None:
    async def run() -> None:
        browser = FakeBrowser()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(
            negotiation_module,
            "settings",
            SimpleNamespace(auto_send_1688_messages=True, dry_run_1688_chat=False),
        )
        service = SupplierNegotiationService(browser_controller=browser)

        result = await service.send_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="please promise payment sent",
        )

        assert result.sent is False
        assert result.generated_reply == ""
        assert result.blocked_reason == "legacy_supplierchat_retired"
        assert browser.sends == []

    asyncio.run(run())


def test_prepare_message_does_not_enter_manual_browser_fallback(monkeypatch) -> None:
    async def run() -> None:
        browser = ManualRequiredBrowser()
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        service = SupplierNegotiationService(browser_controller=browser)

        result = await service.prepare_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="MOQ price photos",
        )

        assert result.status is None
        assert result.draft_filled is False
        assert result.generated_reply == ""
        assert result.message_for_supplier is None
        assert result.manual_required_reason is None
        assert browser.drafts == []

    asyncio.run(run())


def test_send_message_does_not_enter_manual_browser_fallback(monkeypatch) -> None:
    async def run() -> None:
        browser = ManualRequiredBrowser()
        enabled_settings = SimpleNamespace(auto_send_1688_messages=True, dry_run_1688_chat=False)
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", NoopOwnerLogService())
        monkeypatch.setattr(negotiation_module, "settings", enabled_settings)
        monkeypatch.setattr(safe_action_guard_module, "settings", enabled_settings)
        service = SupplierNegotiationService(browser_controller=browser)

        result = await service.send_message_for_url(
            telegram_id=42,
            username="seller",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="MOQ price photos",
        )

        assert result.status is None
        assert result.sent is False
        assert result.generated_reply == ""
        assert result.blocked_reason == "legacy_supplierchat_retired"
        assert result.message_for_supplier is None
        assert browser.sends == []

    asyncio.run(run())
