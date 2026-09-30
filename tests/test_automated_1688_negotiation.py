from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import app.browser.controller_1688 as controller_module
import app.services.negotiation_service as negotiation_module
from app.browser.controller_1688 import (
    BrowserChatPageResult,
    BrowserMessage,
    Controller1688,
    detect_1688_checkpoint,
    send_chat_message,
)
from app.db.models import NegotiationTaskStatus
from app.services.negotiation_service import NegotiationEvaluation, NegotiationService
from app.services.supplier_chat.safe_action_guard import SafeActionResult


class NoopAuditLog:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def log_audit(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


class FakeBrowser:
    def __init__(self, result: BrowserChatPageResult) -> None:
        self.result = result

    async def open_supplier_chat_page(self, *, telegram_user_id: int, supplier_url: str | None):
        return self.result


class TerminalAI:
    async def evaluate(self, *, conditions: str, chat_history: list[BrowserMessage]):
        return NegotiationEvaluation(NegotiationTaskStatus.PERFECT_MATCH, "Supplier agreed to all conditions.")

    async def negotiate(self, *, conditions: str, chat_history: list[BrowserMessage]) -> str:
        raise AssertionError("negotiator should not run after a terminal evaluator status")


class InProgressAI:
    async def evaluate(self, *, conditions: str, chat_history: list[BrowserMessage]):
        return NegotiationEvaluation(NegotiationTaskStatus.IN_PROGRESS, "Need one more buyer message.")

    async def negotiate(self, *, conditions: str, chat_history: list[BrowserMessage]) -> str:
        return "hello"


class DenyGuard:
    def validate_send(self, **kwargs: Any) -> SafeActionResult:
        return SafeActionResult(False, "AUTO_SEND_1688_MESSAGES disabled")

    def validate_message_content(self, message_text: str) -> SafeActionResult:
        return SafeActionResult(True)

    def record_sent(self, **kwargs: Any) -> None:
        raise AssertionError("blocked messages must not be recorded as sent")


class AllowGuard:
    def __init__(self) -> None:
        self.recorded = False

    def validate_send(self, **kwargs: Any) -> SafeActionResult:
        assert kwargs["ignore_dry_run"] is True
        assert kwargs["auto_send"] is True
        return SafeActionResult(True)

    def record_sent(self, **kwargs: Any) -> None:
        self.recorded = True


class ExplodingPage:
    def locator(self, selector: str) -> Any:
        raise AssertionError("page should not be touched when the safe action guard blocks")


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    @property
    def last(self) -> "FakeLocator":
        return self

    async def count(self) -> int:
        if self.selector == "body":
            return 1
        if self.page.kind == "product" and self.selector == "text=/^\\s*\u5ba2\u670d\\s*$/":
            return 1
        if self.page.kind == "product_customer_service" and self.selector == "button:has-text('\u5ba2\u670d')":
            return 1
        if self.page.kind == "product_translated_help" and self.selector == "text=/^\\s*\u041f\u043e\u043c\u043e\u0449\u044c\\s*$/":
            return 1
        if self.page.kind == "product_scanned_chat" and "data-codex-chat-entry-candidate" in self.selector:
            return 1
        if self.page.kind == "chat_placeholder" and ("\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430" in self.selector or self.selector == '[data-target-input="true"]'):
            return 1
        if self.page.kind.startswith("chat") and (self.selector == "textarea" or "send" in self.selector.lower() or self.selector == '[data-target-input="true"]'):
            return 1
        return 0

    async def is_visible(self, timeout: int = 1000) -> bool:
        return await self.count() > 0

    async def is_enabled(self) -> bool:
        return True

    async def click(self, timeout: int = 1000) -> None:
        self.page.clicks.append(self.selector)
        if self.page.kind in {"product", "product_customer_service", "product_translated_help", "product_scanned_chat"}:
            chat_page = FakePage("chat", url="https://air.1688.com/chat")
            chat_page.context = self.page.context
            self.page.context.pages.append(chat_page)
        if self.page.kind.startswith("chat") and "send" in self.selector.lower():
            if self.page.filled_text:
                self.page.body_text = f"{self.page.body_text}\n{self.page.filled_text}".strip()
            self.page.input_text = ""

    async def focus(self) -> None:
        pass

    async def fill(self, text: str, timeout: int = 1000) -> None:
        if self.page.kind == "chat_placeholder" and "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430" in self.selector:
            return
        self.page.filled_text = text
        self.page.input_text = text

    async def input_value(self, timeout: int = 1000) -> str:
        return self.page.input_text

    async def inner_text(self, timeout: int = 1000) -> str:
        if self.selector == "textarea" or "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430" in self.selector or self.selector == '[data-target-input="true"]':
            return self.page.input_text
        return self.page.body_text

    async def text_content(self, timeout: int = 1000) -> str:
        return self.page.input_text

    async def evaluate(self, expr: str, *args: Any) -> Any:
        if "tagName" in expr:
            if "textarea" in self.selector or (self.selector == '[data-target-input="true"]' and self.page.kind != "chat_placeholder"):
                return "textarea"
            return "div"
        elif "isContentEditable" in expr:
            return "contenteditable" in self.selector or "\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430" in self.selector or (self.selector == '[data-target-input="true"]' and self.page.kind == "chat_placeholder")
        elif "textContent" in expr:
            if len(args) > 0:
                self.page.filled_text = args[0]
                self.page.input_text = args[0]
            return self.page.input_text
        return self.page.input_text

    async def get_attribute(self, name: str) -> str | None:
        if name == "role" and "textbox" in self.selector:
            return "textbox"
        return None

    def nth(self, idx: int) -> "FakeLocator":
        return self


class FakeKeyboard:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    async def press(self, key: str) -> None:
        if key == "Backspace":
            self.page.input_text = ""

    async def insert_text(self, text: str) -> None:
        self.page.filled_text = text
        self.page.input_text = text


class FakeContext:
    def __init__(self, page: "FakePage") -> None:
        self.pages = [page]


class FakePage:
    def __init__(self, kind: str, *, url: str = "about:blank", body_text: str = "") -> None:
        self.kind = kind
        self.url = url
        self.body_text = body_text
        self.context = FakeContext(self)
        self.clicks: list[str] = []
        self.filled_text: str | None = None
        self.input_text: str = ""
        self.keyboard = FakeKeyboard(self)

    @property
    def main_frame(self) -> "FakePage":
        return self

    @property
    def frames(self) -> list["FakePage"]:
        return [self]

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.url = url

    async def wait_for_load_state(self, state: str, timeout: int = 1000) -> None:
        return None

    async def wait_for_timeout(self, timeout: int = 1000) -> None:
        return None

    async def screenshot(self, **kwargs: Any) -> bytes:
        return b""

    async def evaluate(self, expr: str, *args: Any) -> Any:
        if "keywordRe" in expr and "directHrefRe" in expr and self.kind == "product_scanned_chat":
            return [
                {
                    "marker": "candidate-1",
                    "selector": "div.contact-widget",
                    "tagName": "div",
                    "textContent": "联系卖家",
                    "innerText": "联系卖家",
                    "href": "",
                    "dataSpm": "d11_ww",
                    "className": "contact-widget",
                    "id": "",
                    "title": "",
                    "ariaLabel": "",
                    "role": "button",
                    "onclick_exists": True,
                    "bounding_box": {"x": 100, "y": 700, "width": 100, "height": 32},
                    "visible": True,
                    "enabled": True,
                    "score": 2500,
                    "reject_reason": "",
                }
            ]
        if "editableSelector" in expr and "promptRe" in expr:
            if self.kind == "chat_placeholder":
                return [
                    {
                        "selector": "div.editor",
                        "tagName": "div",
                        "type": "",
                        "contenteditable": "true",
                        "role": "textbox",
                        "className": "editor",
                        "placeholder": "Пожалуйста, введите сообщение",
                        "ariaLabel": "",
                        "innerTextLength": 0,
                        "textContentLength": 0,
                        "rect": {"x": 100, "y": 700, "width": 800, "height": 100, "top": 700},
                        "isVisible": True,
                        "isEnabled": True,
                        "isEditable": True,
                        "score": 3500,
                        "index": 0
                    }
                ]
            else:
                return [
                    {
                        "selector": "textarea",
                        "tagName": "textarea",
                        "type": "",
                        "contenteditable": "",
                        "role": "",
                        "className": "",
                        "placeholder": "请输入消息...",
                        "ariaLabel": "",
                        "innerTextLength": 0,
                        "textContentLength": 0,
                        "rect": {"x": 100, "y": 700, "width": 800, "height": 100, "top": 700},
                        "isVisible": True,
                        "isEnabled": True,
                        "isEditable": True,
                        "score": 3000,
                        "index": 0
                    }
                ]
        elif "removeAttribute('data-target-input')" in expr:
            return True
        return None


def test_negotiation_service_finishes_terminal_evaluator_status(monkeypatch) -> None:
    async def run() -> None:
        task = SimpleNamespace(
            task_id=7,
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            conditions="100pcs, free shipping",
        )
        updates: list[NegotiationTaskStatus] = []
        notifications: list[str] = []
        audit = NoopAuditLog()

        async def fake_get_negotiation_task(*, task_id: int):
            return task

        async def fake_update_negotiation_task_status(*, task_id: int, status: NegotiationTaskStatus, session=None):
            updates.append(status)

        async def fake_get_chat_history(page: Any, *, limit: int = 20):
            return [BrowserMessage(text="OK, 100pcs and free shipping are possible.", direction="supplier")]

        monkeypatch.setattr(negotiation_module, "get_negotiation_task", fake_get_negotiation_task)
        monkeypatch.setattr(negotiation_module, "update_negotiation_task_status", fake_update_negotiation_task_status)
        monkeypatch.setattr(negotiation_module, "get_chat_history", fake_get_chat_history)
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", audit)

        service = NegotiationService(
            browser_controller=FakeBrowser(BrowserChatPageResult(True, page=object())),
            ai_client=TerminalAI(),
            max_turns=1,
            reply_wait_seconds=0,
        )

        await service.run_task(task_id=7, notify=lambda text: _append_async(notifications, text))

        assert updates == [NegotiationTaskStatus.PERFECT_MATCH]
        assert "PERFECT_MATCH" in notifications[0]
        assert any(event["event_type"] == "1688_evaluator_completed" for event in audit.events)

    asyncio.run(run())


def test_negotiation_service_logs_checkpoint_and_keeps_task_for_review(monkeypatch) -> None:
    async def run() -> None:
        task = SimpleNamespace(
            task_id=8,
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            conditions="100pcs, free shipping",
        )
        updates: list[NegotiationTaskStatus] = []
        notifications: list[str] = []
        audit = NoopAuditLog()

        async def fake_get_negotiation_task(*, task_id: int):
            return task

        async def fake_update_negotiation_task_status(*, task_id: int, status: NegotiationTaskStatus, session=None):
            updates.append(status)

        monkeypatch.setattr(negotiation_module, "get_negotiation_task", fake_get_negotiation_task)
        monkeypatch.setattr(negotiation_module, "update_negotiation_task_status", fake_update_negotiation_task_status)
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", audit)

        service = NegotiationService(
            browser_controller=FakeBrowser(BrowserChatPageResult(False, page=object(), error="captcha_or_checkpoint")),
            ai_client=TerminalAI(),
            max_turns=1,
            reply_wait_seconds=0,
        )

        await service.run_task(task_id=8, notify=lambda text: _append_async(notifications, text))

        assert updates == [NegotiationTaskStatus.NEEDS_REVIEW]
        assert "checkpoint" in notifications[0].lower()
        assert any(event["event_type"] == "1688_checkpoint_reached" for event in audit.events)

    asyncio.run(run())


def test_negotiation_service_treats_profile_locked_as_review_not_failed(monkeypatch) -> None:
    async def run() -> None:
        task = SimpleNamespace(
            task_id=9,
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            conditions="100pcs, discount",
        )
        updates: list[NegotiationTaskStatus] = []
        notifications: list[str] = []
        audit = NoopAuditLog()

        async def fake_get_negotiation_task(*, task_id: int):
            return task

        async def fake_update_negotiation_task_status(*, task_id: int, status: NegotiationTaskStatus, session=None):
            updates.append(status)

        monkeypatch.setattr(negotiation_module, "get_negotiation_task", fake_get_negotiation_task)
        monkeypatch.setattr(negotiation_module, "update_negotiation_task_status", fake_update_negotiation_task_status)
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", audit)

        service = NegotiationService(
            browser_controller=FakeBrowser(BrowserChatPageResult(False, error="profile_locked")),
            ai_client=TerminalAI(),
            max_turns=1,
            reply_wait_seconds=0,
        )

        await service.run_task(task_id=9, notify=lambda text: _append_async(notifications, text))

        assert updates == [NegotiationTaskStatus.NEEDS_REVIEW]
        assert "profile is locked" in notifications[0].lower()
        assert any(event["event_type"] == "1688_negotiation_browser_profile_locked" for event in audit.events)

    asyncio.run(run())


def test_send_chat_message_does_not_touch_page_when_guard_blocks() -> None:
    async def run() -> None:
        result = await send_chat_message(
            ExplodingPage(),
            "hello",
            telegram_user_id=42,
            supplier_key="supplier",
            safe_guard=DenyGuard(),
        )

        assert result.success is False
        assert result.error == "safe_action_guard_blocked"
        assert result.safe_guard_result == "AUTO_SEND_1688_MESSAGES disabled"

    asyncio.run(run())


def test_negotiation_service_reports_safe_guard_reason_when_send_blocks(monkeypatch) -> None:
    async def run() -> None:
        task = SimpleNamespace(
            task_id=10,
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            conditions="send a simple test message",
        )
        updates: list[NegotiationTaskStatus] = []
        notifications: list[str] = []
        audit = NoopAuditLog()

        async def fake_get_negotiation_task(*, task_id: int):
            return task

        async def fake_update_negotiation_task_status(*, task_id: int, status: NegotiationTaskStatus, session=None):
            updates.append(status)

        async def fake_get_chat_history(page: Any, *, limit: int = 20):
            return []

        monkeypatch.setattr(negotiation_module, "get_negotiation_task", fake_get_negotiation_task)
        monkeypatch.setattr(negotiation_module, "update_negotiation_task_status", fake_update_negotiation_task_status)
        monkeypatch.setattr(negotiation_module, "get_chat_history", fake_get_chat_history)
        monkeypatch.setattr(negotiation_module, "local_owner_log_service", audit)

        service = NegotiationService(
            browser_controller=FakeBrowser(BrowserChatPageResult(True, page=ExplodingPage())),
            ai_client=InProgressAI(),
            safe_guard=DenyGuard(),
            max_turns=1,
            reply_wait_seconds=0,
        )

        await service.run_task(task_id=10, notify=lambda text: _append_async(notifications, text))

        assert updates == [NegotiationTaskStatus.NEEDS_REVIEW]
        assert "AUTO_SEND_1688_MESSAGES disabled" in notifications[0]
        assert "Reason: safe_action_guard_blocked" not in notifications[0]

    asyncio.run(run())


def test_open_supplier_chat_clicks_product_button_and_returns_new_chat_page() -> None:
    async def run() -> None:
        product_page = FakePage("product")

        chat_page = await Controller1688()._open_supplier_chat(
            product_page,
            "https://detail.1688.com/offer/123.html",
        )

        assert chat_page is product_page.context.pages[-1]
        assert chat_page.url == "https://air.1688.com/chat"
        assert product_page.clicks

    asyncio.run(run())


def test_open_supplier_chat_reuses_existing_matching_chat_tab() -> None:
    async def run() -> None:
        product_page = FakePage("product")
        existing_chat_page = FakePage(
            "chat",
            url="https://air.1688.com/app/chat.html?offerId=123&itemId=123",
        )
        existing_chat_page.context = product_page.context
        product_page.context.pages.append(existing_chat_page)

        chat_page = await Controller1688()._open_supplier_chat(
            product_page,
            "https://detail.1688.com/offer/123.html",
        )

        assert chat_page is existing_chat_page
        assert product_page.clicks == []

    asyncio.run(run())


def test_open_supplier_chat_clicks_customer_service_button_text() -> None:
    async def run() -> None:
        product_page = FakePage("product_customer_service")

        chat_page = await Controller1688()._open_supplier_chat(
            product_page,
            "https://detail.1688.com/offer/123.html",
        )

        assert chat_page is product_page.context.pages[-1]
        assert chat_page.url == "https://air.1688.com/chat"
        assert "button:has-text('\u5ba2\u670d')" in product_page.clicks

    asyncio.run(run())


def test_open_supplier_chat_clicks_translated_help_text() -> None:
    async def run() -> None:
        product_page = FakePage("product_translated_help")

        chat_page = await Controller1688()._open_supplier_chat(
            product_page,
            "https://detail.1688.com/offer/123.html",
        )

        assert chat_page is product_page.context.pages[-1]
        assert chat_page.url == "https://air.1688.com/chat"
        assert "text=/^\\s*\u041f\u043e\u043c\u043e\u0449\u044c\\s*$/" in product_page.clicks

    asyncio.run(run())


def test_open_supplier_chat_uses_scanned_candidate_when_fixed_selectors_fail() -> None:
    async def run() -> None:
        product_page = FakePage("product_scanned_chat")

        chat_page = await Controller1688()._open_supplier_chat(
            product_page,
            "https://detail.1688.com/offer/123.html",
        )

        assert chat_page is product_page.context.pages[-1]
        assert chat_page.url == "https://air.1688.com/chat"
        assert "[data-codex-chat-entry-candidate='candidate-1']" in product_page.clicks

    asyncio.run(run())


def test_product_page_login_discount_prompt_is_not_checkpoint() -> None:
    async def run() -> None:
        product_page = FakePage(
            "product_customer_service",
            url="https://detail.1688.com/offer/123.html",
            body_text="\u767b\u5f55\u67e5\u770b\u66f4\u591a\u4f18\u60e0\n\u5546\u54c1\n\u4ef7\u683c",
        )

        assert await detect_1688_checkpoint(product_page) is False

    asyncio.run(run())


def test_send_chat_message_can_ignore_dry_run_and_click_send() -> None:
    async def run() -> None:
        guard = AllowGuard()
        chat_page = FakePage("chat", url="https://im.1688.com/chat")

        result = await send_chat_message(
            chat_page,
            "hello",
            telegram_user_id=42,
            supplier_key="supplier",
            safe_guard=guard,
            ignore_dry_run=True,
        )

        assert result.success is True
        assert chat_page.filled_text == "hello"
        assert result.confirmation == "message_visible_in_history"
        assert guard.recorded is True
        assert any("send" in selector.lower() for selector in chat_page.clicks)

    asyncio.run(run())


def test_send_chat_message_types_into_placeholder_editor() -> None:
    async def run() -> None:
        guard = AllowGuard()
        chat_page = FakePage("chat_placeholder", url="https://im.1688.com/chat")

        result = await send_chat_message(
            chat_page,
            "\u6d4b\u8bd5\u4e00\u4e0b",
            telegram_user_id=42,
            supplier_key="supplier",
            safe_guard=guard,
            ignore_dry_run=True,
        )

        assert result.success is True
        assert chat_page.filled_text == "\u6d4b\u8bd5\u4e00\u4e0b"
        assert result.confirmation == "message_visible_in_history"
        assert guard.recorded is True

    asyncio.run(run())


def test_send_chat_message_fails_when_click_does_not_confirm_send() -> None:
    class StickyInputLocator(FakeLocator):
        async def click(self, timeout: int) -> None:
            self.page.clicks.append(self.selector)

    class StickyInputPage(FakePage):
        def locator(self, selector: str) -> StickyInputLocator:
            return StickyInputLocator(self, selector)

    async def run() -> None:
        guard = AllowGuard()
        chat_page = StickyInputPage("chat", url="https://im.1688.com/chat")

        result = await send_chat_message(
            chat_page,
            "hello",
            telegram_user_id=42,
            supplier_key="supplier",
            safe_guard=guard,
            ignore_dry_run=True,
        )

        assert result.success is False
        assert result.error == "manual_required"
        assert result.status == "manual_required"
        assert result.message_for_supplier == "hello"
        assert result.reason == (
            "Message was inserted into the 1688 chat, but automatic send was not verified. "
            "Please click Send manually."
        )
        assert guard.recorded is False

    asyncio.run(run())


def test_send_chat_message_reports_visible_but_unregistered_editor_state(monkeypatch) -> None:
    class ValidationErrorLocator(FakeLocator):
        async def click(self, timeout: int = 1000) -> None:
            self.page.clicks.append(self.selector)
            if self.page.kind.startswith("chat") and "send" in self.selector.lower():
                self.page.body_text = "Please enter text"

    class ValidationErrorPage(FakePage):
        def locator(self, selector: str) -> ValidationErrorLocator:
            return ValidationErrorLocator(self, selector)

    async def run() -> None:
        debug_dir = Path("pytest_temp")
        debug_dir.mkdir(exist_ok=True)
        debug_path = debug_dir / "editor_state_debug.json"
        debug_path.unlink(missing_ok=True)
        monkeypatch.setattr(controller_module, "EDITOR_STATE_DEBUG_PATH", debug_path)
        guard = AllowGuard()
        chat_page = ValidationErrorPage("chat", url="https://im.1688.com/chat")

        result = await send_chat_message(
            chat_page,
            "hello",
            telegram_user_id=42,
            supplier_key="supplier",
            safe_guard=guard,
            ignore_dry_run=True,
        )

        assert result.success is False
        assert result.error == "manual_required"
        assert result.confirmation == "send_button_click_not_confirmed:please_enter_text"
        assert result.reason == (
            "Message is visible in the 1688 chat box, but 1688 did not register it as real input. "
            "Please manually retype or paste the message."
        )
        assert result.message_for_supplier == "hello"
        assert guard.recorded is False
        assert debug_path.exists()
        assert '"validation_error": "please_enter_text"' in debug_path.read_text(encoding="utf-8")

    asyncio.run(run())


def test_controller_returns_manual_required_when_chat_open_times_out(monkeypatch) -> None:
    class FakeBrowserSessionManager:
        async def get_context(self, telegram_user_id: int) -> FakeContext:
            return FakeContext(FakePage("product"))

    class HangingOpenController(Controller1688):
        async def _open_supplier_chat(self, page: Any, supplier_url: str | None) -> Any:
            await asyncio.sleep(1)
            return page

    async def run() -> None:
        monkeypatch.setattr(controller_module, "browser_session_manager", FakeBrowserSessionManager())
        monkeypatch.setattr(controller_module, "SUPPLIER_CHAT_OPEN_TIMEOUT_SECONDS", 0.01)

        result = await HangingOpenController().send_message(
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            message_text="\u60a8\u597d\uff0c\u8bf7\u95eeMOQ\u662f\u591a\u5c11\uff1f",
            allow_send=False,
            dry_run=True,
        )

        assert result.status == "manual_required"
        assert result.message_for_supplier == "\u60a8\u597d\uff0c\u8bf7\u95eeMOQ\u662f\u591a\u5c11\uff1f"
        assert result.reason == "Could not detect 1688 chat input, please copy this message manually"

    asyncio.run(run())


def test_controller_returns_manual_required_when_input_detection_times_out(monkeypatch) -> None:
    class FakeBrowserSessionManager:
        async def get_context(self, telegram_user_id: int) -> FakeContext:
            return FakeContext(FakePage("chat", url="https://air.1688.com/chat"))

    class HangingInputController(Controller1688):
        async def _open_supplier_chat(self, page: Any, supplier_url: str | None) -> Any:
            return page

        async def _fill_message_input(self, page: Any, message_text: str) -> Any:
            await asyncio.sleep(1)
            return page.locator("textarea")

    async def no_checkpoint(page: Any) -> bool:
        return False

    async def run() -> None:
        monkeypatch.setattr(controller_module, "browser_session_manager", FakeBrowserSessionManager())
        monkeypatch.setattr(controller_module, "detect_1688_checkpoint", no_checkpoint)
        monkeypatch.setattr(controller_module, "SUPPLIER_CHAT_INPUT_TIMEOUT_SECONDS", 0.01)

        result = await HangingInputController().send_message(
            telegram_user_id=42,
            supplier_url="https://detail.1688.com/offer/123.html",
            message_text="\u60a8\u597d\uff0c\u8bf7\u95eeMOQ\u662f\u591a\u5c11\uff1f",
            allow_send=False,
            dry_run=True,
        )

        assert result.status == "manual_required"
        assert result.message_for_supplier == "\u60a8\u597d\uff0c\u8bf7\u95eeMOQ\u662f\u591a\u5c11\uff1f"
        assert result.reason == "Could not detect 1688 chat input, please copy this message manually"

    asyncio.run(run())


async def _append_async(values: list[str], value: str) -> None:
    values.append(value)
