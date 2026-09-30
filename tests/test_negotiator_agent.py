from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import playwright.async_api

from src.browser.im_automation import (
    CHROMIUM_STEALTH_ARGS,
    IMAutomation,
    IMAutomationError,
    IMManualReviewRequired,
)
from src.domain.negotiation import DialogueMessage, NegotiationCriteria, NegotiationTurnEvaluation
from src.services.negotiator_agent import (
    CLOSING_MANAGER_CHECK_ZH,
    FIRST_GREETING_ZH,
    SupplierNegotiatorAgent,
)


class FakeChat:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.sent: list[str] = []

    async def send_message(self, text: str) -> None:
        self.sent.append(text)

    async def wait_for_supplier_reply(self, *, seen_texts: set[str], timeout_seconds: int):
        if not self.replies:
            return None
        return SimpleNamespace(text=self.replies.pop(0), direction="supplier")


class FakeBrowser:
    def __init__(self, chat: FakeChat) -> None:
        self.chat = chat

    def open_chat_session(self, *, telegram_id: int, product_url: str):
        return FakeChatContext(self.chat)


class FakeChatContext:
    def __init__(self, chat: FakeChat) -> None:
        self.chat = chat

    async def __aenter__(self) -> FakeChat:
        return self.chat

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None


class FakeLLM:
    def __init__(self, evaluations: list[NegotiationTurnEvaluation]) -> None:
        self.evaluations = evaluations
        self.evaluation_calls: list[dict[str, Any]] = []

    async def evaluate_negotiation_turn(
        self,
        *,
        supplier_reply: str,
        history: tuple[DialogueMessage, ...],
        criteria: NegotiationCriteria,
        **kwargs: Any,
    ) -> NegotiationTurnEvaluation:
        self.evaluation_calls.append(
            {"supplier_reply": supplier_reply, "history": history, "criteria": criteria}
        )
        return self.evaluations.pop(0)

    async def formulate_next_question(
        self,
        *,
        supplier_reply: str,
        history: tuple[DialogueMessage, ...],
        **kwargs: Any,
    ) -> str:
        return "请问还可以再确认一下吗？"

    async def summarize_dialogue(
        self,
        *,
        dialogue: tuple[DialogueMessage, ...],
        language: str,
    ) -> str:
        return "summary"


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        max_negotiation_turns=3,
        supplier_reply_timeout_seconds=1,
        summary_language="English",
        think_delay_min_seconds=0.0,
        think_delay_max_seconds=0.0,
    )


def test_agent_soft_stalls_and_marks_pending_human_review_on_failed_criteria() -> None:
    async def run() -> None:
        chat = FakeChat(["不能包邮，也没有优惠。"])
        llm = FakeLLM(
            [
                NegotiationTurnEvaluation(
                    next_message_cn="",
                    criteria_status={"free_shipping_agreed": False},
                    stop_negotiation=True,
                )
            ]
        )
        agent = SupplierNegotiatorAgent(browser=FakeBrowser(chat), llm=llm, config=_config())

        result = await agent.run(
            telegram_id=42,
            product_url="https://detail.1688.com/offer/123.html",
            criteria={
                "target_quantity": 100,
                "require_free_shipping": True,
                "require_discount": True,
            },
        )

        assert result.status == "PENDING_HUMAN_REVIEW"
        assert chat.sent == [FIRST_GREETING_ZH, CLOSING_MANAGER_CHECK_ZH]
        assert result.dialogue[-1].text == CLOSING_MANAGER_CHECK_ZH
        assert llm.evaluation_calls[0]["supplier_reply"] == "不能包邮，也没有优惠。"

    asyncio.run(run())


def test_agent_returns_success_when_required_terms_are_agreed() -> None:
    async def run() -> None:
        chat = FakeChat(["100件可以，包邮，也可以给优惠。"])
        llm = FakeLLM(
            [
                NegotiationTurnEvaluation(
                    next_message_cn="",
                    criteria_status={
                        "target_quantity_agreed": True,
                        "free_shipping_agreed": True,
                        "discount_agreed": True,
                    },
                    stop_negotiation=False,
                )
            ]
        )
        agent = SupplierNegotiatorAgent(browser=FakeBrowser(chat), llm=llm, config=_config())

        result = await agent.run(
            telegram_id=42,
            product_url="https://detail.1688.com/offer/123.html",
            criteria=NegotiationCriteria(
                target_quantity=100,
                require_free_shipping=True,
                require_discount=True,
            ),
        )

        assert result.status == "SUCCESS_AGREED"
        assert chat.sent == [FIRST_GREETING_ZH]

    asyncio.run(run())


def test_agent_stops_when_more_than_allowed_conditions_are_rejected() -> None:
    async def run() -> None:
        chat = FakeChat(["100件可以，但是不包邮，不优惠，也不能改付款条件。"])
        llm = FakeLLM(
            [
                NegotiationTurnEvaluation(
                    next_message_cn="",
                    criteria_status={
                        "target_quantity_agreed": True,
                        "free_shipping_agreed": False,
                        "discount_agreed": False,
                        "payment_terms_agreed": False,
                    },
                    stop_negotiation=False,
                )
            ]
        )
        agent = SupplierNegotiatorAgent(browser=FakeBrowser(chat), llm=llm, config=_config())

        result = await agent.run(
            telegram_id=42,
            product_url="https://detail.1688.com/offer/123.html",
            criteria=NegotiationCriteria(
                target_quantity=100,
                require_free_shipping=False,
                require_discount=False,
                max_allowed_failures=2,
            ),
        )

        assert result.status == "PENDING_HUMAN_REVIEW"
        assert chat.sent[-1] == CLOSING_MANAGER_CHECK_ZH

    asyncio.run(run())


class FakeKeyboard:
    async def press(self, key: str) -> None:
        return None

    async def insert_text(self, text: str) -> None:
        return None


class FakeLocator:
    def __init__(self) -> None:
        self.value = ""

    @property
    def last(self) -> "FakeLocator":
        return self

    async def count(self) -> int:
        return 1

    async def is_visible(self, timeout: int = 1000) -> bool:
        return True

    async def is_enabled(self) -> bool:
        return True

    async def click(self, timeout: int = 1000) -> None:
        return None

    async def focus(self) -> None:
        return None

    async def fill(self, text: str) -> None:
        self.value = text

    async def input_value(self) -> str:
        return self.value

    async def text_content(self) -> str:
        return self.value

    async def inner_text(self) -> str:
        return self.value

    async def evaluate(self, expr: str, *args: Any) -> Any:
        if "tagName" in expr:
            return "textarea"
        elif "isContentEditable" in expr:
            return False
        elif "textContent" in expr:
            if len(args) > 0:
                self.value = args[0]
            return self.value
        return self.value

    async def get_attribute(self, name: str) -> str | None:
        return None

    def nth(self, idx: int) -> FakeLocator:
        return self


class FakePage:
    def __init__(self) -> None:
        self.keyboard = FakeKeyboard()
        self.locators: dict[str, FakeLocator] = {}

    @property
    def url(self) -> str:
        return "https://im.1688.com/"

    @property
    def main_frame(self) -> FakePage:
        return self

    @property
    def frames(self) -> list[FakePage]:
        return [self]

    def locator(self, selector: str) -> FakeLocator:
        normalized = "textarea" if "data-target-input" in selector else selector
        if normalized not in self.locators:
            self.locators[normalized] = FakeLocator()
        return self.locators[normalized]

    async def screenshot(self, **kwargs: Any) -> bytes:
        return b""

    async def evaluate(self, expr: str, *args: Any) -> Any:
        if "editableSelector" in expr and "promptRe" in expr:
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


def test_im_automation_uses_robust_composition() -> None:
    async def run() -> None:
        page = FakePage()
        # Mock send button
        page.locators["button:has-text('发送')"] = FakeLocator()
        
        await IMAutomation().send_message(page, "hello")

        # Verify textarea has the filled message
        textarea_locator = page.locator("textarea")
        assert textarea_locator.value == "hello"

    asyncio.run(run())


def test_open_active_chat_delegates_to_browser_manual_takeover() -> None:
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        class ManualBrowser:
            async def open_active_chat(self, *, telegram_id: int, product_url: str) -> None:
                calls.append({"telegram_id": telegram_id, "product_url": product_url})

        agent = SupplierNegotiatorAgent(browser=ManualBrowser(), llm=FakeLLM([]), config=_config())

        await agent.open_active_chat(
            telegram_id=42,
            product_url="https://detail.1688.com/offer/123.html",
        )

        assert calls == [
            {"telegram_id": 42, "product_url": "https://detail.1688.com/offer/123.html"}
        ]

    asyncio.run(run())


def test_manual_takeover_launch_forces_headed_persistent_context(tmp_path) -> None:
    async def run() -> None:
        class FakeChromium:
            def __init__(self) -> None:
                self.kwargs: dict[str, Any] | None = None

            async def launch_persistent_context(self, **kwargs: Any) -> object:
                self.kwargs = kwargs
                return object()

        class FakePlaywright:
            def __init__(self) -> None:
                self.chromium = FakeChromium()

        fake_playwright = FakePlaywright()
        automation = IMAutomation(SimpleNamespace(browser_headless=True))

        await automation._launch_context(fake_playwright, tmp_path, headless=False)

        assert fake_playwright.chromium.kwargs is not None
        assert fake_playwright.chromium.kwargs["headless"] is False
        assert fake_playwright.chromium.kwargs["user_data_dir"] == str(tmp_path)
        assert "--disable-blink-features=AutomationControlled" in fake_playwright.chromium.kwargs["args"]
        assert "--use-fake-ui-for-media-stream" in fake_playwright.chromium.kwargs["args"]
        assert "--disable-infobars" in fake_playwright.chromium.kwargs["args"]

    asyncio.run(run())


def test_chromium_stealth_args_include_required_1688_flags() -> None:
    assert "--disable-blink-features=AutomationControlled" in CHROMIUM_STEALTH_ARGS
    assert "--use-fake-ui-for-media-stream" in CHROMIUM_STEALTH_ARGS
    assert "--disable-infobars" in CHROMIUM_STEALTH_ARGS


def test_open_chat_session_closes_context_and_requests_manual_review(monkeypatch, tmp_path) -> None:
    async def run() -> None:
        class FakePage:
            url = "about:blank"

            async def add_init_script(self, _: str) -> None:
                return None

            async def evaluate(self, _: str) -> None:
                return None

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [FakePage()]
                self.close_calls = 0

            def set_default_timeout(self, _: int) -> None:
                return None

            def set_default_navigation_timeout(self, _: int) -> None:
                return None

            async def add_init_script(self, _: str) -> None:
                return None

            def on(self, _: str, __: Any) -> None:
                return None

            async def close(self) -> None:
                self.close_calls += 1

        class FakeChromium:
            def __init__(self, context: FakeContext) -> None:
                self.context = context

            async def launch_persistent_context(self, **_: Any) -> FakeContext:
                return self.context

        class FakePlaywright:
            def __init__(self, context: FakeContext) -> None:
                self.chromium = FakeChromium(context)
                self.stop_calls = 0

            async def stop(self) -> None:
                self.stop_calls += 1

        class FakeAsyncPlaywright:
            def __init__(self, playwright: FakePlaywright) -> None:
                self.playwright = playwright

            async def start(self) -> FakePlaywright:
                return self.playwright

        class FailingAutomation(IMAutomation):
            async def _navigate_to_chat(self, *args: Any, **kwargs: Any) -> None:
                raise IMAutomationError("chat_input_not_found")

        context = FakeContext()
        fake_playwright = FakePlaywright(context)
        monkeypatch.setattr(
            playwright.async_api,
            "async_playwright",
            lambda: FakeAsyncPlaywright(fake_playwright),
        )
        automation = FailingAutomation(
            SimpleNamespace(browser_headless=True, user_profile_root=tmp_path),
        )

        try:
            async with automation.open_chat_session(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
            ):
                raise AssertionError("chat session should not open")
        except IMManualReviewRequired as exc:
            assert exc.status == "PENDING_MANUAL_REVIEW"
            assert exc.reason == "chat_input_not_found"

        assert context.close_calls == 1
        assert fake_playwright.stop_calls == 1

    asyncio.run(run())
