from __future__ import annotations
import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from src.automation.chat_input_detector import ChatInputDetector, ChatInputTarget
from src.automation.message_composer import MessageComposer, MessageComposeResult
from src.automation.chat_send_diagnostics import ChatSendDiagnosticsCollector
from src.automation.errors import ChatInputNotFoundError, MessageComposeError


def _detector_candidate(**overrides):
    candidate = {
        "candidateId": "candidate-1",
        "selector": "textarea",
        "tagName": "textarea",
        "type": "",
        "contenteditable": "",
        "role": "",
        "className": "chat-composer",
        "placeholder": "\u8bf7\u8f93\u5165\u6d88\u606f...",
        "ariaLabel": "",
        "innerText": "",
        "textContent": "",
        "value": "",
        "rect": {
            "x": 100,
            "y": 700,
            "width": 800,
            "height": 100,
            "top": 700,
            "bottom": 800,
            "left": 100,
            "right": 900,
        },
        "viewport": {"width": 1200, "height": 900},
        "isVisible": True,
        "isEnabled": True,
        "isEditable": True,
        "index": 0,
    }
    candidate.update(overrides)
    return candidate


def _mock_detector_evaluate(candidates):
    async def evaluate(expr, *args):
        if "return candidates" in expr:
            return candidates
        if "candidateMark" in expr:
            return True
        if "elementFromPoint" in expr:
            return True
        return 0

    return evaluate


class MockLocator:
    def __init__(
        self,
        count=1,
        is_visible=True,
        is_enabled=True,
        tag_name="textarea",
        value="",
        is_contenteditable=False,
        role=None
    ):
        self._count = count
        self._is_visible = is_visible
        self._is_enabled = is_enabled
        self._tag_name = tag_name
        self.value = value
        self._is_contenteditable = is_contenteditable
        self.role = role
        self.page = MagicMock()
        self.page.keyboard = AsyncMock()

    async def count(self):
        return self._count

    async def is_visible(self, timeout=None):
        return self._is_visible

    async def is_enabled(self):
        return self._is_enabled

    def nth(self, idx):
        return self

    async def focus(self):
        pass

    async def click(self, timeout=None):
        pass

    async def fill(self, val, timeout=None):
        self.value = val

    async def input_value(self):
        return self.value

    async def text_content(self):
        return self.value

    async def inner_text(self):
        return self.value

    async def evaluate(self, expr, *args):
        if "tagName" in expr:
            return self._tag_name
        elif "isContentEditable" in expr:
            return self._is_contenteditable
        elif "textContent" in expr:
            if len(args) > 0:
                self.value = args[0]
            return self.value
        return self.value

    async def get_attribute(self, attr):
        if attr == "role":
            return self.role
        return None


def test_chat_input_detector_main_page_success() -> None:
    async def run() -> None:
        mock_page = MagicMock()
        mock_page.main_frame = MagicMock()
        mock_page.frames = [mock_page.main_frame]
        mock_page.url = "https://im.1688.com/chat.html"
        
        # Mock gather candidates JS evaluation
        mock_page.evaluate = AsyncMock(side_effect=[
            [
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
            ],
            True  # mark target evaluate
        ])

        mock_page.evaluate = AsyncMock(side_effect=_mock_detector_evaluate([_detector_candidate()]))

        detector = ChatInputDetector(diagnostics_enabled=False)
        target = await detector.find_input(mock_page)

        assert target is not None
        assert target.selector == "textarea"
        assert target.input_type == "textarea"
        assert target.is_iframe is False
        assert target.frame_url is None

    asyncio.run(run())


def test_chat_input_detector_iframe_success() -> None:
    async def run() -> None:
        mock_page = MagicMock()
        mock_page.main_frame = MagicMock()
        
        mock_iframe = MagicMock()
        mock_iframe.url = "https://im.1688.com/iframe_chat.html"
        mock_iframe.evaluate = AsyncMock(side_effect=[
            [
                {
                    "selector": "div.ql-editor",
                    "tagName": "div",
                    "type": "",
                    "contenteditable": "true",
                    "role": "textbox",
                    "className": "ql-editor",
                    "placeholder": "",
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
            ],
            True  # mark target evaluate
        ])
        
        mock_page.frames = [mock_page.main_frame, mock_iframe]
        mock_page.evaluate = AsyncMock(side_effect=_mock_detector_evaluate([]))
        mock_iframe.evaluate = AsyncMock(
            side_effect=_mock_detector_evaluate(
                [
                    _detector_candidate(
                        candidateId="iframe-1",
                        selector="div.ql-editor",
                        tagName="div",
                        contenteditable="true",
                        role="textbox",
                        className="ql-editor",
                        placeholder="",
                    )
                ]
            )
        )

        detector = ChatInputDetector(diagnostics_enabled=False)
        target = await detector.find_input(mock_page)

        assert target is not None
        assert target.selector == "div.ql-editor"
        assert target.input_type == "contenteditable"
        assert target.is_iframe is True
        assert target.frame_url == "https://im.1688.com/iframe_chat.html"

    asyncio.run(run())


def test_chat_input_detector_not_found() -> None:
    async def run() -> None:
        mock_page = MagicMock()
        mock_page.main_frame = MagicMock()
        mock_page.frames = [mock_page.main_frame]
        mock_page.url = "https://im.1688.com/chat.html"
        mock_page.evaluate = AsyncMock(return_value=[])

        detector = ChatInputDetector(diagnostics_enabled=False)
        with pytest.raises(ChatInputNotFoundError):
            await detector.find_input(mock_page)

    asyncio.run(run())


def test_message_composer_compose_textarea_success() -> None:
    async def run() -> None:
        locator = MockLocator(tag_name="textarea", value="")
        mock_page = MagicMock()
        target = ChatInputTarget(
            frame_or_page=mock_page,
            locator=locator,
            selector="textarea",
            input_type="textarea",
            is_iframe=False
        )

        composer = MessageComposer()
        result = await composer.compose(target, "你好")

        assert result.verified is True
        assert result.expected_text == "你好"
        assert result.actual_text == "你好"
        assert result.input_type == "textarea"

    asyncio.run(run())


def test_message_composer_compose_contenteditable_success() -> None:
    async def run() -> None:
        locator = MockLocator(tag_name="div", is_contenteditable=True)
        mock_page = MagicMock()
        target = ChatInputTarget(
            frame_or_page=mock_page,
            locator=locator,
            selector="div[contenteditable=\"true\"]",
            input_type="contenteditable",
            is_iframe=False
        )

        composer = MessageComposer()
        result = await composer.compose(target, "你好 1688  ")

        assert result.verified is True
        assert "你好 1688" in result.actual_text

    asyncio.run(run())


def test_message_composer_verification_failure() -> None:
    async def run() -> None:
        locator = MockLocator(tag_name="textarea", value="something_else")
        # Stub the fill method to not update the mock value
        locator.fill = AsyncMock()
        
        mock_page = MagicMock()
        target = ChatInputTarget(
            frame_or_page=mock_page,
            locator=locator,
            selector="textarea",
            input_type="textarea",
            is_iframe=False
        )

        composer = MessageComposer()
        with pytest.raises(MessageComposeError):
            await composer.compose(target, "expected_message")

    asyncio.run(run())


def test_message_composer_continues_after_visual_only_insert() -> None:
    class RealishKeyboard:
        def __init__(self, page):
            self.page = page
            self.typed = False

        async def press(self, key):
            if key == "Backspace":
                self.page.input_text = ""

        async def insert_text(self, text):
            self.page.input_text = text
            self.page.registered = False

        async def type(self, text, delay=0):
            self.typed = True
            self.page.input_text = text
            self.page.registered = True

    class RealishLocator:
        def __init__(self, page, selector):
            self.page = page
            self.selector = selector

        @property
        def last(self):
            return self

        async def count(self):
            return 1

        async def click(self, timeout=None):
            pass

        async def focus(self):
            pass

        async def scroll_into_view_if_needed(self, timeout=None):
            pass

        async def input_value(self):
            raise RuntimeError("not an input")

        async def inner_text(self):
            return self.page.input_text

        async def text_content(self):
            return self.page.input_text

        async def evaluate(self, expr, *args):
            if "data-codex-real-chat-editable" in expr or "wrapperSelector" in expr:
                return {
                    "found": True,
                    "real_editable_selector": "div.real-editor[contenteditable=true]",
                    "real_editable_tag": "div",
                    "real_editable_contenteditable": "true",
                    "input_type": "contenteditable",
                }
            if "document.activeElement" in expr:
                return "div.real-editor tag=div contenteditable=true role=textbox"
            if "deleteContentBackward" in expr:
                self.page.input_text = ""
                self.page.registered = False
                return True
            if "visible_value_contains_message" in expr:
                return {
                    "hidden_value_contains_message": self.page.registered,
                    "model_value_contains_message": self.page.registered,
                }
            if "payload && payload.text" in expr:
                self.page.input_text = args[0]["text"]
                return True
            if "tagName" in expr or "innerText" in expr or "textContent" in expr:
                return self.page.input_text
            return ""

    class RealishPage:
        def __init__(self):
            self.input_text = ""
            self.registered = False
            self.keyboard = RealishKeyboard(self)

        def locator(self, selector):
            return RealishLocator(self, selector)

        async def evaluate(self, expr, *args):
            if "warningRe" in expr:
                return ""
            if "sendRe" in expr:
                return {
                    "found": True,
                    "enabled": self.registered,
                    "className": "send" if self.registered else "send disabled",
                    "text": "发送",
                }
            return None

    async def run() -> None:
        page = RealishPage()
        target = ChatInputTarget(
            frame_or_page=page,
            locator=RealishLocator(page, "div.wrapper"),
            selector="div.wrapper",
            input_type="contenteditable",
            is_iframe=False,
        )

        result = await MessageComposer().compose(target, "你好")

        assert result.visual_inserted is True
        assert result.editor_state_registered is True
        assert result.actual_text == "你好"
        assert page.keyboard.typed is True

    asyncio.run(run())


def test_chat_send_diagnostics_collection() -> None:
    async def run() -> None:
        mock_page = MagicMock()
        mock_page.url = "https://im.1688.com/chat"
        mock_page.title = AsyncMock(return_value="1688 IM")
        
        mock_iframe = MagicMock()
        mock_iframe.url = "https://im.1688.com/frame1"
        mock_page.frames = [mock_page.main_frame, mock_iframe]
        
        mock_page.screenshot = AsyncMock()

        diagnostics = await ChatSendDiagnosticsCollector.collect(
            page=mock_page,
            candidates_tried=["textarea", "input"],
            error=Exception("Composition failed"),
            screenshot_dir="pytest_temp"
        )

        assert diagnostics.current_url == "https://im.1688.com/chat"
        assert diagnostics.page_title == "1688 IM"
        assert "https://im.1688.com/frame1" in diagnostics.iframe_urls
        assert diagnostics.candidates_tried == ["textarea", "input"]
        assert "Composition failed" in diagnostics.error_message
        assert diagnostics.screenshot_path is not None

    asyncio.run(run())
