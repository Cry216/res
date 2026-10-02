from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any

import app.browser.controller_1688 as browser_module
import app.browser.hello_1688 as hello_browser_module
import app.services.negotiation_check_service as check_module
from app.browser.controller_1688 import (
    BrowserChatMessageCandidate,
    BrowserChatReadResult,
    CONTACT_INFO_BLOCKER_ERROR,
    CONTACT_INFO_BLOCKER_MANUAL_MESSAGE,
    CONTACT_INFO_SKIP_MARK_ATTR,
    CONTACT_INFO_SKIP_SCAN_JS,
    _ChatReadRetryResult,
    _ChatResumeResult,
    _chat_resume_target_from_urls,
    _chat_reader_candidate_rejection_reason,
    _detect_contact_info_blocker_from_snapshot,
    _ensure_1688_chat_conversation_selected,
    _handle_1688_contact_info_blocker,
    _latest_supplier_messages_after_own,
    _read_chat_message_candidates_from_pages,
    _select_contact_info_skip_candidate,
)
from app.bot.negotiation_1688 import format_negotiation_check_result, negotiation_check_handler
from app.domain.negotiation_memory import parse_negotiation_memory
from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.negotiation_check_service import NegotiationCheckService
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis, NegotiationReplyAnalyzer


class FakeBrowser:
    def __init__(self, read_result: BrowserChatReadResult | None = None) -> None:
        self.read_result = read_result
        self.read_calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []

    async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
        self.read_calls.append(kwargs)
        if self.read_result is None:
            raise AssertionError("read_chat_messages should not be called")
        return self.read_result

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        return True

    async def send_message(self, **kwargs: Any) -> None:
        raise AssertionError("negotiation_check must never send messages")


def _task(**overrides: Any) -> SimpleNamespace:
    values = {
        "task_id": 46,
        "telegram_user_id": 42,
        "product_url": "https://detail.1688.com/offer/123.html",
        "supplier_url": "https://detail.1688.com/offer/123.html",
        "supplier_chat_url": "https://air.1688.com/chat",
        "sent_message_zh": "您好，请问100个价格是多少？",
        "conditions": "100 pcs, ask price, discount and packaging",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _message(text: str, sender: str = "supplier") -> BrowserChatMessageCandidate:
    return BrowserChatMessageCandidate(text=text, sender_guess=sender)


def _read_result(messages: list[BrowserChatMessageCandidate], latest: list[BrowserChatMessageCandidate]) -> BrowserChatReadResult:
    return BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=latest,
        browser_started=True,
        chat_opened=True,
        pages_count=1,
        frames_count=1,
        own_messages_count=sum(1 for message in messages if message.sender_guess == "user"),
        supplier_messages_count=sum(1 for message in messages if message.sender_guess == "supplier"),
    )


class FakeContactInfoLocator:
    def __init__(self, page: "FakeContactInfoPage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "FakeContactInfoLocator":
        return self

    async def inner_text(self, timeout: int | None = None) -> str:
        if self.selector == "body":
            return self.page.visible_text
        return ""

    async def count(self) -> int:
        return 1 if self.page.text_for_marker(self._marker()) else 0

    async def click(self, timeout: int | None = None) -> None:
        text = self.page.text_for_marker(self._marker())
        self.page.clicked_texts.append(text)
        if self.page.skip_returns_to_chat and text in {"下次再说", "不再提醒", "稍后再说", "以后再说", "Not now", "Later"}:
            self.page.url = "https://air.1688.com/chat"

    def _marker(self) -> str:
        if f"{CONTACT_INFO_SKIP_MARK_ATTR}=\"" not in self.selector:
            return ""
        return self.selector.split('"', maxsplit=2)[1]


class FakeContactInfoPage:
    frames: list[Any] = []

    def __init__(
        self,
        *,
        url: str = "https://member.1688.com/member/modify_evolve.htm?infoCheck=contactinfo_invalid",
        visible_text: str = "补充联系信息 请补全以下信息，让商业伙伴能及时联系到您 姓名： 性别： 公司名称： 联系方式： 确认提交 下次再说",
        skip_candidates: list[dict[str, Any]] | None = None,
        skip_returns_to_chat: bool = True,
    ) -> None:
        self.url = url
        self.visible_text = visible_text
        self.skip_candidates = skip_candidates if skip_candidates is not None else [
            {"marker": "confirm", "text": "确认提交"},
            {"marker": "later", "text": "下次再说"},
        ]
        self.skip_returns_to_chat = skip_returns_to_chat
        self.clicked_texts: list[str] = []
        self.screenshots: list[str] = []
        self.context: Any | None = None

    def locator(self, selector: str) -> FakeContactInfoLocator:
        return FakeContactInfoLocator(self, selector)

    async def evaluate(self, script: str, arg: Any | None = None) -> Any:
        if script == CONTACT_INFO_SKIP_SCAN_JS:
            return self.skip_candidates
        return self.visible_text

    async def wait_for_load_state(self, state: str, timeout: int | None = None) -> None:
        return None

    async def wait_for_timeout(self, timeout_ms: int) -> None:
        return None

    async def screenshot(self, path: str, full_page: bool = True) -> None:
        self.screenshots.append(path)

    def text_for_marker(self, marker: str) -> str:
        for candidate in self.skip_candidates:
            if candidate.get("marker") == marker:
                return str(candidate.get("text") or "")
        return ""


class FakeBrowserContext:
    def __init__(self, page: FakeContactInfoPage) -> None:
        self.pages = [page]
        page.context = self


class FakeSessionManager:
    def __init__(self, context: FakeBrowserContext) -> None:
        self.context = context

    async def get_context(self, telegram_user_id: int) -> FakeBrowserContext:
        return self.context


def test_contact_info_blocker_detects_modify_evolve_url() -> None:
    detection = _detect_contact_info_blocker_from_snapshot(
        page_url="https://member.1688.com/member/modify_evolve.htm?foo=1&infoCheck=contactinfo_invalid",
        visible_text="",
    )

    assert detection.blocker_detected is True
    assert detection.blocker_type == CONTACT_INFO_BLOCKER_ERROR


def test_contact_info_blocker_detects_chinese_texts() -> None:
    detection = _detect_contact_info_blocker_from_snapshot(
        page_url="https://example.com/anything",
        visible_text="补充联系信息 请补全以下信息，让商业伙伴能及时联系到您 确认提交 下次再说",
    )

    assert detection.blocker_detected is True
    assert "补充联系信息" in detection.detected_texts
    assert "下次再说" in detection.detected_texts


def test_contact_info_skip_candidate_selects_later() -> None:
    selected = _select_contact_info_skip_candidate(
        [
            {"text": "确认提交"},
            {"text": "下次再说"},
        ]
    )

    assert selected == {"text": "下次再说"}


def test_contact_info_skip_candidate_never_selects_confirm_submit() -> None:
    selected = _select_contact_info_skip_candidate([{"text": "确认提交"}])

    assert selected is None


def test_contact_info_blocker_skip_clicks_later_not_confirm(monkeypatch) -> None:
    async def run() -> None:
        page = FakeContactInfoPage(skip_returns_to_chat=True)
        FakeBrowserContext(page)
        written_diagnostics: dict[str, Any] = {}
        monkeypatch.setattr(
            browser_module,
            "_write_chat_reader_json",
            lambda filename, payload: written_diagnostics.setdefault(filename, payload),
        )

        result = await _handle_1688_contact_info_blocker([page])

        assert result.detected is True
        assert result.clicked_skip is True
        assert result.returned_to_chat is True
        assert page.clicked_texts == ["下次再说"]
        assert "确认提交" not in page.clicked_texts
        assert written_diagnostics["blocker.json"]["clicked_skip"] is True

    asyncio.run(run())


def test_contact_info_read_open_returns_blocker_page_when_chat_open_raises(monkeypatch) -> None:
    async def run() -> None:
        page = FakeContactInfoPage()

        async def fake_open_supplier_chat(self, page_arg: Any, supplier_url: str | None):
            raise RuntimeError("chat page not opened")

        monkeypatch.setattr(browser_module.Controller1688, "_open_supplier_chat", fake_open_supplier_chat)

        opened = await browser_module.Controller1688()._open_supplier_chat_for_read(
            page,
            "https://air.1688.com/chat?touid=SupplierA",
        )

        assert opened is page

    asyncio.run(run())


def test_negotiation_check_manual_required_omits_stale_legacy_diagnostics() -> None:
    async def run() -> None:
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(
                task_id=45,
                final_result="manual_action_required",
                error=CONTACT_INFO_BLOCKER_ERROR,
            )
        )
        service = NegotiationCheckService(canonical_check=canonical)

        outcome = await service.check_task(task_id=45, telegram_user_id=42)
        telegram_text = format_negotiation_check_result(outcome)

        assert outcome.status == "manual_required"
        assert outcome.error == CONTACT_INFO_BLOCKER_ERROR
        assert outcome.check_context_saved is False
        assert canonical.calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert canonical.send_calls == []
        assert CONTACT_INFO_BLOCKER_MANUAL_MESSAGE not in telegram_text
        assert "Diagnostics saved:" not in telegram_text
        assert "Ничего не отправлено." in telegram_text

    asyncio.run(run())


def test_contact_info_skip_success_continues_reader(monkeypatch) -> None:
    async def run() -> None:
        page = FakeContactInfoPage(skip_returns_to_chat=True)
        context = FakeBrowserContext(page)
        retry_called = False
        supplier_message = _message("价格是2.69元。")

        async def fake_open_supplier_chat(self, page_arg: Any, supplier_url: str | None):
            return page

        async def fake_checkpoint(page_arg: Any) -> bool:
            return False

        async def fake_resume(*args: Any, **kwargs: Any) -> _ChatResumeResult:
            return _ChatResumeResult(no_contact_selected=False, conversation_active=True)

        async def fake_retry(*args: Any, **kwargs: Any) -> _ChatReadRetryResult:
            nonlocal retry_called
            retry_called = True
            assert page.url == "https://air.1688.com/chat"
            return _ChatReadRetryResult(
                messages=[supplier_message],
                latest_supplier_messages=[supplier_message],
                pages=[page],
                attempts=[],
                final_status="supplier_messages_found",
                loading_or_reconnect_detected=False,
                central_messages_visible=True,
                pages_count=1,
                frames_count=1,
            )

        monkeypatch.setattr(browser_module, "browser_session_manager", FakeSessionManager(context))
        monkeypatch.setattr(browser_module.Controller1688, "_open_supplier_chat", fake_open_supplier_chat)
        monkeypatch.setattr(browser_module, "detect_1688_checkpoint", fake_checkpoint)
        monkeypatch.setattr(browser_module, "_ensure_1688_chat_conversation_selected", fake_resume)
        monkeypatch.setattr(browser_module, "_read_chat_messages_with_retry", fake_retry)
        monkeypatch.setattr(browser_module, "_write_negotiation_check_reader_diagnostics", lambda **kwargs: None)
        monkeypatch.setattr(browser_module, "_write_chat_reader_json", lambda filename, payload: None)

        async def fake_save_reader_diagnostics(**kwargs: Any) -> dict[str, int]:
            return {"text_nodes": 0, "message_dom_candidates": 0, "frames": 1}

        monkeypatch.setattr(browser_module, "_save_chat_reader_diagnostics", fake_save_reader_diagnostics)

        result = await browser_module.Controller1688().read_chat_messages(
            telegram_user_id=42,
            chat_url="https://air.1688.com/chat?touid=SupplierA",
            product_url="https://detail.1688.com/offer/123.html",
            last_sent_message_zh="您好，请问100个价格是多少？",
            read_timeout_seconds=0.1,
        )

        assert result.success is True
        assert retry_called is True
        assert page.clicked_texts == ["下次再说"]
        assert result.latest_supplier_messages == [supplier_message]
        assert result.supplier_messages_count == 1

    asyncio.run(run())


def test_contact_info_skip_failure_returns_manual_required(monkeypatch) -> None:
    async def run() -> None:
        page = FakeContactInfoPage(skip_returns_to_chat=False)
        context = FakeBrowserContext(page)

        async def fake_open_supplier_chat(self, page_arg: Any, supplier_url: str | None):
            return page

        async def fake_checkpoint(page_arg: Any) -> bool:
            return False

        async def fail_retry(*args: Any, **kwargs: Any) -> _ChatReadRetryResult:
            raise AssertionError("reader must not continue while contact-info blocker is active")

        monkeypatch.setattr(browser_module, "browser_session_manager", FakeSessionManager(context))
        monkeypatch.setattr(browser_module.Controller1688, "_open_supplier_chat", fake_open_supplier_chat)
        monkeypatch.setattr(browser_module, "detect_1688_checkpoint", fake_checkpoint)
        monkeypatch.setattr(browser_module, "_read_chat_messages_with_retry", fail_retry)
        monkeypatch.setattr(browser_module, "_write_negotiation_check_reader_diagnostics", lambda **kwargs: None)
        monkeypatch.setattr(browser_module, "_write_chat_reader_json", lambda filename, payload: None)

        async def fake_wait_for_chat(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(browser_module, "_wait_for_contact_info_return_to_chat", fake_wait_for_chat)

        async def fake_save_reader_diagnostics(**kwargs: Any) -> dict[str, int]:
            return {"text_nodes": 0, "message_dom_candidates": 0, "frames": 1}

        monkeypatch.setattr(browser_module, "_save_chat_reader_diagnostics", fake_save_reader_diagnostics)

        result = await browser_module.Controller1688().read_chat_messages(
            telegram_user_id=42,
            chat_url="https://air.1688.com/chat?touid=SupplierA",
            product_url="https://detail.1688.com/offer/123.html",
            last_sent_message_zh="您好，请问100个价格是多少？",
            read_timeout_seconds=0.1,
        )

        assert result.success is False
        assert result.manual_required is True
        assert result.error == CONTACT_INFO_BLOCKER_ERROR
        assert result.blocker_detected is True
        assert page.clicked_texts == ["下次再说"]

    asyncio.run(run())


def test_negotiation_check_projects_canonical_task_not_found() -> None:
    async def run() -> None:
        foreign_task = _task(
            telegram_user_id=7,
            product_url="https://detail.1688.com/offer/foreign-product.html",
            supplier_url="https://example.invalid/foreign-supplier",
            supplier_chat_url="https://air.1688.com/chat?foreign-secret",
        )
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(
                task_id=404,
                final_result="task_not_found",
                task=foreign_task,
                supplier_chat_url=foreign_task.supplier_chat_url,
            )
        )
        service = NegotiationCheckService(canonical_check=canonical)

        outcome = await service.check_task(task_id=404, telegram_user_id=42)
        telegram_text = format_negotiation_check_result(outcome)

        assert outcome.status == "not_found"
        assert outcome.task is None
        assert outcome.saved_chat_url is None
        assert outcome.canonical_outcome is None
        assert canonical.calls == [{"task_id": 404, "telegram_user_id": 42}]
        assert "foreign-product" not in telegram_text
        assert "foreign-supplier" not in telegram_text
        assert "foreign-secret" not in telegram_text

    asyncio.run(run())


def test_negotiation_check_handler_does_not_log_unavailable_supplier_count() -> None:
    assert "supplier_messages_count" not in inspect.getsource(negotiation_check_handler)


def test_negotiation_check_canonical_unavailable_never_uses_legacy_fallback() -> None:
    async def run() -> None:
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(task_id=46, final_result="reply_found")
        )
        service = NegotiationCheckService(canonical_check=canonical)

        outcome = await service.check_task(task_id=46, telegram_user_id=42)

        assert outcome.status == "manual_required"
        assert outcome.error == "canonical_state_unavailable"
        assert outcome.analysis is None

    asyncio.run(run())


def test_negotiation_check_canonical_exception_fails_closed() -> None:
    class FailingCanonicalCheck:
        async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
            raise RuntimeError("unavailable")

    async def run() -> None:
        outcome = await NegotiationCheckService(
            canonical_check=FailingCanonicalCheck()
        ).check_task(task_id=46, telegram_user_id=42)

        assert outcome.status == "manual_required"
        assert outcome.error == "canonical_check_failed"
        assert outcome.analysis is None

    asyncio.run(run())


def test_negotiation_check_uses_one_canonical_read_and_never_sends() -> None:
    async def run() -> None:
        state = _canonical_state()
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(
                task_id=46,
                final_result="reply_found",
                canonical_state=state,
                suggested_reply_zh="您好，请确认产品材质。",
            )
        )
        service = NegotiationCheckService(canonical_check=canonical)

        outcome = await service.check_task(task_id=46, telegram_user_id=42)

        assert outcome.status == "ok"
        assert outcome.analysis is not None
        assert canonical.calls == [{"task_id": 46, "telegram_user_id": 42}]
        assert canonical.send_calls == []

    asyncio.run(run())


def test_negotiation_check_projects_only_canonical_facts_recommendation_and_draft(monkeypatch) -> None:
    async def wrong_analyze(*args: Any, **kwargs: Any) -> NegotiationReplyAnalysis:
        raise AssertionError("legacy analyzer must not be called")

    async def run() -> None:
        state = _canonical_state(recommendation="Только каноническая рекомендация.")
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(
                task_id=45,
                final_result="reply_found",
                original_text="108元我们可以接受，另外请问最小起订量。",
                canonical_state=state,
                suggested_reply_zh="您好，请确认产品材质。",
                check_context_saved=True,
            )
        )
        service = NegotiationCheckService(canonical_check=canonical)

        outcome = await service.check_task(task_id=45, telegram_user_id=42)

        assert outcome.status == "ok"
        assert outcome.check_context_saved is True
        assert outcome.analysis is not None
        assert outcome.analysis.extracted_facts == {"unit_price": {"amount": 108, "currency": "CNY"}}
        assert outcome.analysis.missing_info == ["material"]
        assert outcome.analysis.recommended_next_step_ru == "Только каноническая рекомендация."
        assert outcome.analysis.chinese_draft_reply == canonical.outcome.suggested_reply_zh
        assert outcome.analysis.draft_candidate_source == "canonical_check_projection"
        assert "minimum_order" not in outcome.analysis.extracted_facts
        assert canonical.send_calls == []

    monkeypatch.setattr(NegotiationReplyAnalyzer, "analyze", wrong_analyze)
    asyncio.run(run())


def test_negotiation_check_uses_canonical_guard_plan_for_not_asked_and_deferred_fields() -> None:
    async def run() -> None:
        state = _canonical_state(
            requirements=[
                {
                    "id": "requirement:original_buyer_requirement:direct_kazakhstan_shipping",
                    "semantic_key": "direct_kazakhstan_shipping",
                    "origin": "original_buyer_requirement",
                    "relevant": True,
                    "asked_to_supplier": False,
                    "status": "not_asked",
                },
                {
                    "id": "requirement:sent_buyer_question:box_dimensions",
                    "semantic_key": "box_dimensions",
                    "origin": "sent_buyer_question",
                    "relevant": True,
                    "asked_to_supplier": True,
                    "status": "partially_answered",
                },
            ],
            supplier_facts=[
                {
                    "semantic_key": "box_dimensions",
                    "normalized_value": {"state": "deferred"},
                    "raw_value": "装箱后给尺寸",
                    "status": "partially_answered",
                    "evidence_ids": ["supplier:deferred"],
                }
            ],
        )
        canonical = FakeCanonicalCheck(
            Check1688ReplyOutcome(
                task_id=45,
                final_result="reply_found",
                canonical_state=state,
                suggested_reply_zh="您好，请问是否可以直接发往哈萨克斯坦？",
            )
        )

        outcome = await NegotiationCheckService(canonical_check=canonical).check_task(
            task_id=45,
            telegram_user_id=42,
        )

        assert outcome.actionable_fields == ("direct_kazakhstan_shipping",)
        assert outcome.deferred_fields == ("box_dimensions",)
        assert outcome.analysis is not None
        assert outcome.analysis.missing_info == ["direct_kazakhstan_shipping"]
        assert "box_dimensions" not in outcome.analysis.missing_info

    asyncio.run(run())


def test_negotiation_check_maps_only_canonical_statuses_without_reopening_requirements() -> None:
    async def run() -> None:
        conflict_state = _canonical_state(status="needs_review")
        conflict_outcome = await NegotiationCheckService(
            canonical_check=FakeCanonicalCheck(
                Check1688ReplyOutcome(
                    task_id=45,
                    final_result="reply_found",
                    canonical_state=conflict_state,
                    suggested_reply_zh="",
                )
            )
        ).check_task(task_id=45, telegram_user_id=42)
        assert conflict_outcome.analysis is not None
        assert conflict_outcome.analysis.decision == "NEEDS_HUMAN_REVIEW"

        confirmed_state = _canonical_state(
            status="requirements_confirmed",
            requirements=[
                {
                    "id": "requirement:sent_buyer_question:material",
                    "semantic_key": "material",
                    "origin": "sent_buyer_question",
                    "relevant": True,
                    "asked_to_supplier": True,
                    "status": "confirmed",
                }
            ],
        )
        confirmed_outcome = await NegotiationCheckService(
            canonical_check=FakeCanonicalCheck(
                Check1688ReplyOutcome(
                    task_id=45,
                    final_result="no_new_reply",
                    canonical_state=confirmed_state,
                    suggested_reply_zh="",
                )
            )
        ).check_task(task_id=45, telegram_user_id=42)
        assert confirmed_outcome.analysis is not None
        assert confirmed_outcome.analysis.decision == "REQUIREMENTS_CONFIRMED"
        assert confirmed_outcome.actionable_fields == ()

    asyncio.run(run())


def test_latest_supplier_selection_falls_back_when_supplier_before_own() -> None:
    last_sent = "您好，请问100个价格是多少？"
    messages = [
        BrowserChatMessageCandidate(
            text="在的亲",
            sender_guess="supplier",
            sender_reason="left_bubble",
            bounding_box={"x": 320, "y": 420, "width": 56, "height": 30},
            dom_order=1,
        ),
        BrowserChatMessageCandidate(
            text=last_sent,
            sender_guess="user",
            sender_reason="text_match:last_sent_message",
            bounding_box={"x": 760, "y": 520, "width": 260, "height": 42},
            dom_order=2,
        ),
    ]

    latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh=last_sent)

    assert latest
    assert latest[-1].text == "在的亲"
    assert latest[-1].sender_guess == "supplier"


def test_chat_reader_keeps_short_left_bubble_after_own_message() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        def __init__(self, raw_candidates: list[dict[str, Any]]) -> None:
            self.raw_candidates = raw_candidates

        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return self.raw_candidates

    async def run() -> None:
        last_sent = "您好，请问100个价格是多少？"
        page = FakeChatPage(
            [
                {
                    "text": last_sent,
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "message-item right",
                    "bounding_box": {"x": 780, "y": 420, "width": 220, "height": 36},
                    "ancestor_class_names": ["div message-list", "div message-item right"],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "在的亲",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 468, "width": 56, "height": 30},
                    "ancestor_class_names": ["div chat-history", "div message left"],
                    "raw_html": "<span class=\"bubble-text\">在的亲</span>",
                    "message_type": "message",
                    "dom_order": 2,
                },
            ]
        )

        messages = await _read_chat_message_candidates_from_pages(
            [page],
            last_sent_message_zh=last_sent,
            limit=10,
        )
        latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh=last_sent)

        assert messages[0].sender_guess == "user"
        assert messages[0].sender_reason == "text_match:last_sent_message"
        assert latest[-1].text == "在的亲"
        assert latest[-1].sender_guess == "supplier"
        assert latest[-1].sender_reason == "left_bubble"

    asyncio.run(run())


def test_chat_reader_rejects_sidebar_ui_supplier_false_positive() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        def __init__(self, raw_candidates: list[dict[str, Any]]) -> None:
            self.raw_candidates = raw_candidates

        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return self.raw_candidates

    async def run() -> None:
        page = FakeChatPage(
            [
                {
                    "text": "1688 AIBUY 唤起客户端 聊天设置 下载客户端",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "next-shell-content",
                    "bounding_box": {"x": 0, "y": 191, "width": 1905, "height": 748},
                    "ancestor_class_names": ["div next-shell-content", "section next-shell-main"],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "16880372620090",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "",
                    "bounding_box": {"x": 77, "y": 10, "width": 92, "height": 18},
                    "ancestor_class_names": ["div", "div ww_user", "div ww_user_panel", "div ww_conversation"],
                    "message_type": "message",
                    "dom_order": 2,
                },
                {
                    "text": "在的亲",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 468, "width": 56, "height": 30},
                    "ancestor_class_names": ["div message-list", "div message-item left", "span bubble-text"],
                    "raw_html": "<span class=\"bubble-text\">在的亲</span>",
                    "message_type": "message",
                    "dom_order": 3,
                },
            ]
        )

        messages = await _read_chat_message_candidates_from_pages(
            [page],
            last_sent_message_zh="您好，请问100个价格是多少？",
            limit=10,
        )
        latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh="您好，请问100个价格是多少？")

        assert [message.text for message in messages] == ["在的亲"]
        assert latest[-1].text == "在的亲"

    asyncio.run(run())


def test_chat_reader_keeps_numeric_packaging_weight_supplier_replies() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return [
                {
                    "text": "您好，请问100个价格是多少？",
                    "sender_guess": "user",
                    "sender_reason": "right_bubble",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 760, "y": 390, "width": 220, "height": 34},
                    "ancestor_class_names": ["div message-list", "div message-item right", "span bubble-text"],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "50, 60, 70",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 440, "width": 90, "height": 28},
                    "ancestor_class_names": ["div message-list", "div message-item left", "span bubble-text"],
                    "message_type": "message",
                    "dom_order": 2,
                },
                {
                    "text": "装50",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 480, "width": 48, "height": 28},
                    "ancestor_class_names": ["div message-list", "div message-item left", "span bubble-text"],
                    "message_type": "message",
                    "dom_order": 3,
                },
                {
                    "text": "32公斤",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 520, "width": 58, "height": 28},
                    "ancestor_class_names": ["div message-list", "div message-item left", "span bubble-text"],
                    "message_type": "message",
                    "dom_order": 4,
                },
            ]

    async def run() -> None:
        last_sent = "您好，请问100个价格是多少？"
        messages = await _read_chat_message_candidates_from_pages(
            [FakeChatPage()],
            last_sent_message_zh=last_sent,
            limit=10,
        )
        latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh=last_sent)

        assert [message.text for message in latest] == ["50, 60, 70", "装50", "32公斤"]
        assert all(message.sender_guess == "supplier" for message in latest)
        assert all(message.candidate_zone == "central_chat" for message in latest)

    asyncio.run(run())


def test_chat_reader_accepts_short_supplier_reply_candidates() -> None:
    valid_replies = [
        "50, 60, 70",
        "\u88c550",
        "32\u516c\u65a4",
        "\u5728\u7684",
        "\u5728\u7684\u4eb2",
        "\u53ef\u4ee5",
    ]

    for text in valid_replies:
        candidate = BrowserChatMessageCandidate(
            text=text,
            sender_guess="supplier",
            sender_reason="left_bubble",
            class_name="bubble-text",
            bounding_box={"x": 320, "y": 460, "width": 80, "height": 28},
            candidate_zone="central_chat",
            ancestor_class_names=["div message-list", "div message-item left", "span bubble-text"],
            message_type="message",
        )

        assert _chat_reader_candidate_rejection_reason(candidate) is None


def test_chat_reader_rejects_live_non_message_surfaces() -> None:
    cases = [
        ("\u0414\u043e\u0440\u043e\u0433\u043e\u0439, \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0442\u043e\u0436\u0435 \u0431\u0443\u0434\u044c \u043d\u0430 \u0432\u044b\u0441\u043e\u0442\u0435! ~", "message-item-line incoming", "message"),
        ("\u5f00\u542f\u667a\u80fd\u627e\u54c1\u8be2\u76d8", "message-item-line incoming", "message"),
        ("\u041d\u0435\u0442 \u0431\u043e\u043b\u044c\u0448\u0435 \u043d\u043e\u0432\u043e\u0441\u0442\u0435\u0439", "message-item-line incoming", "message"),
        ("\u041e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u0441\u044b\u043b\u043a\u0443", "message-item-line incoming", "message"),
        ("Nothing here", "message-list-empty-content", "message"),
        ("\u00a512.00", "message-item product-card", "product_card"),
    ]

    for text, class_name, message_type in cases:
        candidate = BrowserChatMessageCandidate(
            text=text,
            sender_guess="supplier",
            sender_reason="left_bubble",
            candidate_zone="central_chat",
            class_name=class_name,
            ancestor_class_names=[f"div {class_name}"],
            message_type=message_type,
        )

        assert _chat_reader_candidate_rejection_reason(candidate) is not None


def test_latest_supplier_selection_uses_real_central_bubble_not_live_ui_text() -> None:
    real_reply = "\u60a8\u597d\uff0c\u5305\u88c5\u5c3a\u5bf830\u00d720\u00d712cm\uff0c\u6bdb\u91cd0.8kg\uff0c\u6bcf\u7bb140\u53cc\uff0c\u4eca\u5929\u53d1\u8d27\u3002\u8fd0\u8d39\u6309\u5b9e\u9645\u4e0b\u5355\u65f6\u7cfb\u7edf\u8ba1\u7b97\u4e3a\u51c6\u54e6\u3002"
    central_panel_rect = {"x": 300, "left": 300, "right": 1100, "y": 100, "top": 100, "bottom": 850, "width": 800, "height": 750}
    central_reply = BrowserChatMessageCandidate(
        text=real_reply,
        sender_guess="supplier",
        sender_reason="left_bubble",
        candidate_zone="central_chat",
        class_name="message-item-line incoming",
        ancestor_class_names=["div ww_user_panel", "div message-list", "div message-item left"],
        bounding_box={"x": 360, "left": 360, "right": 920, "y": 500, "top": 500, "bottom": 560, "width": 560, "height": 60},
        central_panel_rect=central_panel_rect,
        is_displayed=True,
        inside_central_panel=True,
        selector="div.ww_user_panel > div.message-list > div.message-item-line",
        dom_order=2,
    )


class FakeCanonicalCheck:
    def __init__(self, outcome: Check1688ReplyOutcome) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, int]] = []
        self.send_calls: list[dict[str, Any]] = []

    async def check_reply(self, *, task_id: int, telegram_user_id: int) -> Check1688ReplyOutcome:
        self.calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id})
        return self.outcome

    async def send_message(self, **kwargs: Any) -> None:
        self.send_calls.append(kwargs)


def _canonical_state(
    *,
    status: str = "needs_clarification",
    requirements: list[dict[str, Any]] | None = None,
    supplier_facts: list[dict[str, Any]] | None = None,
    recommendation: str = "Каноническая рекомендация.",
    pending_zh: str = "您好，请确认产品材质。",
) -> Any:
    return parse_negotiation_memory(
        {
            "task_id": 45,
            "revision": 7,
            "negotiation_status": status,
            "recommendation": recommendation,
            "recommendation_reason": "Каноническое основание.",
            "requirements": requirements
            or [
                {
                    "id": "requirement:sent_buyer_question:material",
                    "semantic_key": "material",
                    "origin": "sent_buyer_question",
                    "relevant": True,
                    "asked_to_supplier": True,
                    "status": "unresolved",
                }
            ],
            "supplier_facts": supplier_facts
            or [
                {
                    "semantic_key": "unit_price",
                    "normalized_value": {"amount": 108, "currency": "CNY"},
                    "raw_value": "108元",
                    "status": "confirmed",
                    "evidence_ids": ["supplier:price"],
                }
            ],
            "pending_draft": {
                "russian": "Подтвердите материал.",
                "chinese": pending_zh,
                "addresses_requirement_ids": ["requirement:sent_buyer_question:material"],
                "based_on_state_revision": 7,
            },
        }
    )
    messages = [
        BrowserChatMessageCandidate(
            text=real_reply,
            sender_guess="supplier",
            sender_reason="left_bubble",
            candidate_zone="left_contact_list",
            class_name="contact-list preview",
            ancestor_class_names=["div ww_user_panel", "div conversation-list"],
            bounding_box={"x": 20, "left": 20, "right": 280, "y": 220, "top": 220, "bottom": 280, "width": 260, "height": 60},
            central_panel_rect=central_panel_rect,
            is_displayed=True,
            inside_central_panel=False,
            dom_order=1,
        ),
        central_reply,
        BrowserChatMessageCandidate(
            text="\u0414\u043e\u0440\u043e\u0433\u043e\u0439, \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0442\u043e\u0436\u0435 \u0431\u0443\u0434\u044c \u043d\u0430 \u0432\u044b\u0441\u043e\u0442\u0435! ~",
            sender_guess="supplier",
            sender_reason="left_bubble",
            candidate_zone="central_chat",
            class_name="message-list-empty-content",
            bounding_box={"x": 320, "y": 700},
            dom_order=2,
        ),
        BrowserChatMessageCandidate(
            text="buyer outgoing",
            sender_guess="user",
            sender_reason="right_bubble",
            candidate_zone="central_chat",
            class_name="message-item-line outgoing",
            bounding_box={"x": 760, "y": 800},
            dom_order=3,
        ),
    ]

    latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh=None)

    assert _chat_reader_candidate_rejection_reason(messages[0]) == "left_sidebar"
    assert _chat_reader_candidate_rejection_reason(central_reply) is None
    assert [message.text for message in latest] == [real_reply]


def test_fake_ui_greeting_remains_rejected() -> None:
    candidate = BrowserChatMessageCandidate(
        text="\u0414\u043e\u0440\u043e\u0433\u043e\u0439, \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0442\u043e\u0436\u0435 \u0431\u0443\u0434\u044c \u043d\u0430 \u0432\u044b\u0441\u043e\u0442\u0435! ~",
        sender_guess="supplier",
        candidate_zone="central_chat",
        class_name="message-list-empty-content",
        bounding_box={"x": 360, "left": 360, "right": 800, "y": 400, "top": 400, "bottom": 450, "width": 440, "height": 50},
        central_panel_rect={"x": 300, "left": 300, "right": 1100, "y": 100, "top": 100, "bottom": 850, "width": 800, "height": 750},
        is_displayed=True,
        inside_central_panel=True,
    )

    assert _chat_reader_candidate_rejection_reason(candidate) is not None


def test_candidate_diagnostics_include_geometry_and_visibility() -> None:
    candidate = BrowserChatMessageCandidate(
        text="\u53ef\u4ee5",
        sender_guess="supplier",
        timestamp="12:34",
        selector="div.message-list > div.message-item",
        class_name="message-item incoming",
        candidate_source="message_dom",
        bounding_box={"x": 360, "left": 360, "right": 500, "y": 400, "top": 400, "bottom": 440, "width": 140, "height": 40},
        central_panel_rect={"x": 300, "left": 300, "right": 1100, "y": 100, "top": 100, "bottom": 850, "width": 800, "height": 750},
        is_displayed=True,
        inside_central_panel=True,
    )

    payload = browser_module._chat_read_candidate_diagnostic_payload(candidate, reject_reason=None)

    assert payload["element_rect"] == candidate.bounding_box
    assert payload["central_panel_rect"] == candidate.central_panel_rect
    assert payload["is_displayed"] is True
    assert payload["inside_central_panel"] is True
    assert payload["accepted"] is True
    assert payload["rejection_reason"] is None


def test_read_only_no_contact_probe_uses_visible_elements_not_body_text() -> None:
    script = hello_browser_module._READ_ONLY_CHAT_CONVERSATION_STATE_SCRIPT

    assert "const noContactVisible = visibleMarkerPresent(noContactMarkers);" in script
    assert "const noContactVisible = containsAny(bodyText, noContactMarkers);" not in script


def test_chat_reader_text_node_fallback_keeps_short_central_supplier_reply() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        async def evaluate(self, script: str) -> list[dict[str, Any]]:
            if "document.createTreeWalker(document.body" not in script:
                return []
            return [
                {
                    "text": "50, 60, 70",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 440, "width": 90, "height": 28},
                    "ancestor_class_names": ["span bubble-text", "div message-item left", "div message-list"],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "\u88c550",
                    "tagName": "span",
                    "className": "bubble-text",
                    "bounding_box": {"x": 320, "y": 480, "width": 48, "height": 28},
                    "ancestor_class_names": ["span bubble-text", "div message-item left", "div message-list"],
                    "message_type": "message",
                    "dom_order": 2,
                },
            ]

    async def run() -> None:
        messages = await _read_chat_message_candidates_from_pages(
            [FakeChatPage()],
            last_sent_message_zh="\u60a8\u597d\uff0c\u8bf7\u95ee100\u4e2a\u4ef7\u683c\u662f\u591a\u5c11\uff1f",
            limit=10,
        )

        assert [message.text for message in messages] == ["50, 60, 70", "\u88c550"]
        assert all(message.sender_guess == "supplier" for message in messages)
        assert all(message.candidate_source == "text_node" for message in messages)

    asyncio.run(run())


def test_negotiation_check_service_does_not_import_message_composer() -> None:
    assert "MessageComposer" not in inspect.getsource(check_module)


def test_chat_reader_returns_no_supplier_when_only_ui_text_found() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return [
                {
                    "text": "1688 AIBUY 唤起客户端 聊天设置 下载客户端",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "next-shell-content",
                    "bounding_box": {"x": 0, "y": 191, "width": 1905, "height": 748},
                    "ancestor_class_names": ["div next-shell-content", "section next-shell-main"],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "Пожалуйста, введите сообщение и нажмите кнопку Enter или кнопку 'Отправить'",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "className": "placeholder",
                    "bounding_box": {"x": 292, "y": 578, "width": 520, "height": 36},
                    "ancestor_class_names": ["div placeholder", "div editBox", "div send-box", "div ww_input"],
                    "message_type": "message",
                    "dom_order": 2,
                },
            ]

    async def run() -> None:
        messages = await _read_chat_message_candidates_from_pages(
            [FakeChatPage()],
            last_sent_message_zh="您好，请问100个价格是多少？",
            limit=10,
        )
        latest = _latest_supplier_messages_after_own(messages, last_sent_message_zh="您好，请问100个价格是多少？")

        assert messages == []
        assert latest == []

    asyncio.run(run())


def test_chat_reader_accepts_message_bubble_content_mislabeled_as_composer() -> None:
    class FakeChatPage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        async def evaluate(self, _script: str) -> list[dict[str, Any]]:
            return [
                {
                    "text": "50пјЊ60пјЊ70",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "candidate_zone": "input_composer",
                    "className": "content",
                    "selector": "div.message-item-line:nth-of-type(14) div.content",
                    "bounding_box": {"x": 336, "y": 297, "width": 70, "height": 38},
                    "ancestor_class_names": [
                        "div.content",
                        "div.item",
                        "div.message-item",
                        "div.message-item-line",
                        "div.message-list",
                        "div ww_input",
                    ],
                    "message_type": "message",
                    "dom_order": 1,
                },
                {
                    "text": "иЈ…50",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "candidate_zone": "input_composer",
                    "className": "content",
                    "selector": "div.message-item-line:nth-of-type(15) div.content",
                    "bounding_box": {"x": 336, "y": 369, "width": 46, "height": 38},
                    "ancestor_class_names": [
                        "div.content",
                        "div.item",
                        "div.message-item",
                        "div.message-item-line",
                        "div.message-list",
                        "div send-box",
                    ],
                    "message_type": "message",
                    "dom_order": 2,
                },
                {
                    "text": "32е…¬ж–¤",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "candidate_zone": "input_composer",
                    "className": "content",
                    "selector": "div.message-item-line:nth-of-type(16) div.content",
                    "bounding_box": {"x": 336, "y": 441, "width": 60, "height": 38},
                    "ancestor_class_names": [
                        "div.content",
                        "div.item",
                        "div.message-item",
                        "div.message-item-line",
                        "div.message-list",
                        "div input-area",
                    ],
                    "message_type": "message",
                    "dom_order": 3,
                },
                {
                    "text": "РџРѕР¶Р°Р»СѓР№СЃС‚Р°, РІРІРµРґРёС‚Рµ СЃРѕРѕР±С‰РµРЅРёРµ",
                    "sender_guess": "supplier",
                    "sender_reason": "left_bubble",
                    "candidate_zone": "input_composer",
                    "className": "placeholder",
                    "bounding_box": {"x": 292, "y": 578, "width": 520, "height": 36},
                    "ancestor_class_names": ["div placeholder", "div editBox", "div send-box", "div ww_input"],
                    "message_type": "message",
                    "dom_order": 4,
                },
            ]

    async def run() -> None:
        messages = await _read_chat_message_candidates_from_pages(
            [FakeChatPage()],
            last_sent_message_zh="ж‚ЁеҐЅпјЊиЇ·й—®100дёЄд»·ж јжЇе¤ље°‘пјџ",
            limit=10,
        )

        assert [message.text for message in messages] == ["50пјЊ60пјЊ70", "иЈ…50", "32е…¬ж–¤"]
        assert all(message.sender_guess == "supplier" for message in messages)
        assert all(message.candidate_zone == "central_chat" for message in messages)

    asyncio.run(run())


def test_chat_resume_treats_visible_central_messages_as_active_even_without_contact(monkeypatch) -> None:
    class FakeResumePage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        def __init__(self) -> None:
            self.screenshots: list[str] = []
            self.contact_scan_calls = 0

        async def evaluate(self, script: str) -> Any:
            if "data-codex-chat-resume-contact" in script:
                self.contact_scan_calls += 1
                raise AssertionError("central messages should avoid contact-list selection")
            return {
                "no_contact_selected": True,
                "conversation_active": False,
                "conversation_active_reason": "central_visible_messages",
                "central_messages_visible": True,
                "central_message_candidates_count": 3,
                "central_message_candidates": [
                    {"text": "50, 60, 70", "x": 320, "y": 440, "width": 90, "height": 28},
                    {"text": "装50", "x": 320, "y": 480, "width": 48, "height": 28},
                    {"text": "32公斤", "x": 320, "y": 520, "width": 58, "height": 28},
                ],
                "header_text": "诺望箱包加工厂",
                "message_list_text_sample": "50, 60, 70 装50 32公斤",
                "composer_text_sample": "0 / 500",
                "body_text_sample": "请选择联系人 50, 60, 70 装50 32公斤",
            }

        def locator(self, _selector: str) -> Any:
            raise AssertionError("visible central messages must not click contacts")

        async def screenshot(self, path: str, full_page: bool = True) -> None:
            self.screenshots.append(path)

    async def run() -> None:
        written_diagnostics: dict[str, Any] = {}
        monkeypatch.setattr(
            browser_module,
            "_write_chat_reader_json",
            lambda filename, payload: written_diagnostics.setdefault(filename, payload),
        )
        page = FakeResumePage()

        result = await _ensure_1688_chat_conversation_selected(
            [page],
            chat_url="https://air.1688.com/chat?touid=cnalichn诺望箱包加工厂",
            product_url="https://detail.1688.com/offer/12345.html",
            last_sent_message_zh="您好，请问100个价格是多少？",
        )

        assert result.manual_required is False
        assert result.no_contact_selected is False
        assert result.contact_clicked is False
        assert result.conversation_active is True
        assert page.contact_scan_calls == 0
        assert any(path.endswith("screenshot_after_resume.png") for path in page.screenshots)
        assert written_diagnostics["resume_state.json"]["central_messages_visible_before"] is True

    asyncio.run(run())


def test_chat_resume_extracts_target_from_saved_chat_url() -> None:
    target = _chat_resume_target_from_urls(
        chat_url=(
            "https://air.1688.com/chat?"
            "touid=cnalichnSupplierA&offerId=12345&"
            "sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%2C%22offerId%22%3A%2212345%22%7D"
        ),
        product_url="https://detail.1688.com/offer/12345.html",
    )

    assert target.touid == "cnalichnSupplierA"
    assert target.target_login_id == "SupplierA"
    assert target.offer_id == "12345"


def test_chat_resume_selects_contact_when_no_conversation_is_active(monkeypatch) -> None:
    class FakeResumeLocator:
        def __init__(self, page: "FakeResumePage") -> None:
            self.page = page

        @property
        def first(self) -> "FakeResumeLocator":
            return self

        async def count(self) -> int:
            return 1

        async def click(self, timeout: int | None = None) -> None:
            self.page.clicked = True
            self.page.no_contact_selected = False
            self.page.conversation_active = True

    class FakeResumePage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        def __init__(self) -> None:
            self.clicked = False
            self.no_contact_selected = True
            self.conversation_active = False
            self.screenshots: list[str] = []

        async def evaluate(self, script: str) -> Any:
            if "data-codex-chat-resume-contact" in script:
                return [
                    {
                        "marker": "candidate-0",
                        "text": "SupplierA \u5728\u7684\u4eb2",
                        "className": "conversation-item",
                        "selector": "div.conversation-item",
                        "bounding_box": {"x": 18, "y": 120, "right": 280, "width": 262, "height": 64},
                        "ancestor_class_names": ["div conversation-list", "div conversation-item"],
                        "raw_html": "<div class='conversation-item'>SupplierA \u5728\u7684\u4eb2</div>",
                    }
                ]
            return {
                "no_contact_selected": self.no_contact_selected,
                "conversation_active": self.conversation_active,
                "header_text": "" if self.no_contact_selected else "SupplierA",
                "message_list_text_sample": "",
                "composer_text_sample": "0 / 500",
                "body_text_sample": "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442 0 / 500",
            }

        def locator(self, _selector: str) -> FakeResumeLocator:
            return FakeResumeLocator(self)

        async def screenshot(self, path: str, full_page: bool = True) -> None:
            self.screenshots.append(path)

        async def wait_for_timeout(self, _timeout_ms: int) -> None:
            return None

    async def run() -> None:
        written_diagnostics: dict[str, Any] = {}
        monkeypatch.setattr(
            browser_module,
            "_write_chat_reader_json",
            lambda filename, payload: written_diagnostics.setdefault(filename, payload),
        )
        page = FakeResumePage()

        result = await _ensure_1688_chat_conversation_selected(
            [page],
            chat_url="https://air.1688.com/chat?sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%7D",
            product_url="https://detail.1688.com/offer/12345.html",
            last_sent_message_zh="",
        )

        assert result.no_contact_selected is True
        assert result.contact_clicked is True
        assert result.conversation_active is True
        assert result.manual_required is False
        assert result.selected_contact_text == "SupplierA \u5728\u7684\u4eb2"
        assert page.clicked is True
        assert any(path.endswith("screenshot_before_contact_select.png") for path in page.screenshots)
        assert any(path.endswith("screenshot_after_contact_select.png") for path in page.screenshots)
        assert "resume_state.json" in written_diagnostics
        assert "contact_candidates.json" in written_diagnostics

    asyncio.run(run())


def test_chat_resume_does_not_click_low_confidence_contact(monkeypatch) -> None:
    class FakeResumePage:
        url = "https://air.1688.com/chat"
        frames: list[Any] = []

        def __init__(self) -> None:
            self.clicked = False
            self.waits = 0

        async def evaluate(self, script: str) -> Any:
            if "data-codex-chat-resume-contact" in script:
                return [
                    {
                        "marker": "candidate-0",
                        "text": "Unrelated shop preview",
                        "className": "conversation-item",
                        "selector": "div.conversation-item",
                        "bounding_box": {"x": 20, "y": 120, "right": 280, "width": 260, "height": 64},
                        "ancestor_class_names": ["div conversation-list", "div conversation-item"],
                        "raw_html": "<div class='conversation-item'>Unrelated shop preview</div>",
                    },
                    {
                        "marker": "candidate-1",
                        "text": "\u5728\u7684\u4eb2",
                        "className": "toolbar-button",
                        "selector": "button.toolbar-button",
                        "bounding_box": {"x": 24, "y": 40, "right": 120, "width": 96, "height": 32},
                        "ancestor_class_names": ["div toolbar", "button toolbar-button"],
                        "raw_html": "<button class='toolbar-button'>\u5728\u7684\u4eb2</button>",
                    }
                ]
            return {
                "no_contact_selected": True,
                "conversation_active": False,
                "header_text": "",
                "message_list_text_sample": "",
                "composer_text_sample": "0 / 500",
                "body_text_sample": "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442 0 / 500",
            }

        def locator(self, _selector: str) -> Any:
            raise AssertionError("low-confidence contacts must not be clicked")

        async def screenshot(self, path: str, full_page: bool = True) -> None:
            return None

        async def wait_for_timeout(self, _timeout_ms: int) -> None:
            self.waits += 1

    async def run() -> None:
        written_diagnostics: dict[str, Any] = {}
        monkeypatch.setattr(
            browser_module,
            "_write_chat_reader_json",
            lambda filename, payload: written_diagnostics.setdefault(filename, payload),
        )
        page = FakeResumePage()

        result = await _ensure_1688_chat_conversation_selected(
            [page],
            chat_url="https://air.1688.com/chat?touid=cnalichnSupplierA",
            product_url="https://detail.1688.com/offer/12345.html",
            last_sent_message_zh="",
        )

        assert result.manual_required is True
        assert result.contact_clicked is False
        assert result.conversation_active is False
        assert page.clicked is False
        assert page.waits == 3
        assert "resume_state.json" in written_diagnostics
        assert "contact_candidates.json" in written_diagnostics

    asyncio.run(run())


def test_analyzer_price_without_discount_is_not_bad_deal() -> None:
    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=_task(),
            last_sent_message_zh="您好，请问100个价格是多少？",
            chat_messages=[_message("价格是2.69元。")],
            user_original_instruction="100 pcs, ask for discount",
        )

        assert analysis.extracted_facts["price"] == "2.69"
        assert analysis.decision in {"ASK_FOR_DISCOUNT", "CONTINUE_NEGOTIATION"}
        assert analysis.decision != "BAD_DEAL"

    asyncio.run(run())


def test_analyzer_summarizes_numeric_packaging_weight_reply() -> None:
    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=_task(task_id=45, conditions="100 pcs, ask price, packaging and weight"),
            last_sent_message_zh="您好，请问100个价格是多少？",
            chat_messages=[
                _message("50, 60, 70"),
                _message("装50"),
                _message("32公斤"),
            ],
            user_original_instruction="100 pcs, ask price, packaging and weight",
        )

        assert analysis.decision == "NEEDS_HUMAN_REVIEW"
        assert analysis.extracted_facts["price"] is None
        assert analysis.extracted_facts["moq"] is None
        assert analysis.extracted_facts["packaging"] == "装50"
        assert analysis.extracted_facts["weight"] == "32公斤"
        assert "50, 60, 70" in analysis.supplier_reply_summary_ru
        assert "Уточнить, что означают 50, 60, 70" in analysis.recommended_next_step_ru
        assert "50、60、70" in analysis.chinese_draft_reply
        assert "100个" in analysis.chinese_draft_reply

    asyncio.run(run())


def test_analyzer_keeps_deterministic_numeric_packaging_reply_when_llm_softens_it() -> None:
    class SofteningLLM:
        async def analyze_reply_json(self, **_: Any) -> dict[str, Any]:
            return {
                "supplier_reply_summary_ru": "Поставщик сообщил упаковку и вес.",
                "extracted_facts": {
                    "price": None,
                    "currency": None,
                    "moq": None,
                    "discount": None,
                    "packaging": "包装50",
                    "weight": "32kg",
                    "photos": None,
                    "shipping": None,
                    "production_time": None,
                },
                "missing_info": ["price"],
                "risk_notes": [],
                "deal_score": 40,
                "confidence": 1,
                "decision": "CONTINUE_NEGOTIATION",
                "reasoning_summary": "LLM omitted the ambiguous numbers.",
                "recommended_next_step_ru": "Запросить цену.",
                "chinese_draft_reply": "您好，请问100个的价格是多少？",
            }

    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(llm_client=SofteningLLM(), use_llm=True)

        analysis = await analyzer.analyze(
            task=_task(task_id=45, conditions="100 pcs, ask price, packaging and weight"),
            last_sent_message_zh="ж‚ЁеҐЅпјЊиЇ·й—®100дёЄд»·ж јжЇе¤ље°‘пјџ",
            chat_messages=[
                _message("50, 60, 70"),
                _message("包装50"),
                _message("32kg"),
            ],
            user_original_instruction="100 pcs, ask price, packaging and weight",
        )

        assert analysis.decision == "NEEDS_HUMAN_REVIEW"
        assert "50, 60, 70" in analysis.supplier_reply_summary_ru
        assert "50、60、70" in analysis.chinese_draft_reply

    asyncio.run(run())


def test_analyzer_supplier_clarification_continues_negotiation() -> None:
    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=_task(),
            last_sent_message_zh="您好，请问价格是多少？",
            chat_messages=[_message("请问您需要多少个？")],
            user_original_instruction="100 pcs",
        )

        assert analysis.decision == "CONTINUE_NEGOTIATION"
        assert "100" in analysis.chinese_draft_reply

    asyncio.run(run())


def test_analyzer_unclear_reply_needs_human_review() -> None:
    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=_task(),
            last_sent_message_zh="您好，请问价格是多少？",
            chat_messages=[_message("好的")],
            user_original_instruction="100 pcs",
        )

        assert analysis.decision == "NEEDS_HUMAN_REVIEW"

    asyncio.run(run())


def test_analyzer_returns_one_concise_chinese_draft() -> None:
    async def run() -> None:
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=_task(),
            last_sent_message_zh="您好，请问100个价格是多少？",
            chat_messages=[_message("价格是2.69元。")],
            user_original_instruction="100 pcs, ask discount and packaging",
        )

        assert analysis.chinese_draft_reply
        assert "\n" not in analysis.chinese_draft_reply
        assert len(analysis.chinese_draft_reply) <= 260
        assert "优惠" in analysis.chinese_draft_reply

    asyncio.run(run())
