from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

# Battle URLs (2026-09-30 / 2026-10-02):
# task 3 — a category ranking URL was accepted at creation and the task could
# never send; tasks 4/6/7 — real product URLs whose raw user input carried
# query params and must keep passing.
_BATTLE_RANKING_URL = (
    "https://air.1688.com/kapp/1688-global/sales/ranking"
    "?rankingName=New_Arrivals&countryCode=CN&platform=cbu"
    "&cateId=1048256&cateLevel=2&spm=1688global.home%2F2026.ctrl_13.0"
)


def test_product_url_gate_accepts_real_product_urls() -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    # Canonical detail URL (stored shape of tasks 4/6/7):
    assert (
        negotiation_module._validate_negotiate_1688_product_url(
            "https://detail.1688.com/offer/1042153061037.html"
        )
        is not None
    )
    # Raw product URL with tracking query params (task 4/6/7 input shape):
    assert (
        negotiation_module._validate_negotiate_1688_product_url(
            "https://detail.1688.com/offer/1050894560182.html"
            "?spm=a26352.13672862.offerlist.0"
        )
        is not None
    )
    # Global-origin product URL with offerId + spm query params:
    assert (
        negotiation_module._validate_negotiate_1688_product_url(
            "https://detail.1688.com/offer/1073458021954.html"
            "?offerId=1073458021954&spm=1688global.home"
        )
        is not None
    )


def test_product_url_gate_rejects_category_and_showcase_urls() -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    # The exact task-3 battle URL:
    assert negotiation_module._validate_negotiate_1688_product_url(_BATTLE_RANKING_URL) is None
    # Showcase-style paths on non-detail hosts:
    assert (
        negotiation_module._validate_negotiate_1688_product_url(
            "https://air.1688.com/kapp/1688-global/sales/ranking.htm?cateId=1048256"
        )
        is None
    )
    # Not a URL at all:
    assert negotiation_module._validate_negotiate_1688_product_url("") is None
    assert negotiation_module._validate_negotiate_1688_product_url("не ссылка") is None


def test_ranking_url_reply_is_rejected_and_no_task_is_created(monkeypatch) -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    send_calls: list[dict[str, object]] = []
    audit_events: list[str] = []
    answers: list[str] = []

    class _FailingFirstMessageService:
        async def send_first_message(self, **kwargs: object) -> object:
            send_calls.append(kwargs)
            raise AssertionError("send_first_message must not run for a non-product URL")

    class _FakeOwnerLogService:
        async def log_audit_from_message(self, *args: object, **kwargs: object) -> None:
            audit_events.append(str(kwargs.get("event_type")))

    class _FakeFromUser:
        id = 42
        username = "owner"

    class _FakeMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = _FakeFromUser()

        async def answer(self, text: str, *args: object, **kwargs: object) -> None:
            answers.append(text)

    monkeypatch.setattr(
        negotiation_module,
        "negotiation_first_message_service",
        _FailingFirstMessageService(),
    )
    monkeypatch.setattr(
        negotiation_module,
        "local_owner_log_service",
        _FakeOwnerLogService(),
    )

    asyncio.run(
        negotiation_module.negotiate_1688_handler(
            _FakeMessage(f"/negotiate_1688 {_BATTLE_RANKING_URL} нужен новый дизайн, 200 штук")
        )
    )

    # No task creation path was reached, the human rejection was answered,
    # and the refusal was audited.
    assert send_calls == []
    assert len(answers) == 1
    assert "detail.1688.com/offer/" in answers[0]
    assert "не подходят" in answers[0]
    assert audit_events == ["1688_negotiation_invalid_product_url"]
    assert negotiation_module._NEGOTIATE_1688_BROWSER_LOCK.locked() is False


def test_product_url_still_reaches_first_message_service(monkeypatch) -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    send_calls: list[dict[str, object]] = []
    answers: list[str] = []

    class _RecordingFirstMessageService:
        async def send_first_message(self, **kwargs: object) -> object:
            send_calls.append(kwargs)
            return SimpleNamespace(
                status="needs_review",
                last_error="approval_required",
                task_id=999,
                supplier_chat_url=None,
                message_strategy="single_message",
                duplicate_risk="low",
                duplicate_blocked=False,
                matching_profile_process_count=0,
                browser_profile_busy=False,
                sent_message_zh="您好，请问这个产品还可以订购吗？",
            )

    class _FakeOwnerLogService:
        async def log_audit_from_message(self, *args: object, **kwargs: object) -> None:
            return None

    class _FakeFromUser:
        id = 42
        username = "owner"

    class _FakeMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = _FakeFromUser()

        async def answer(self, text: str, *args: object, **kwargs: object) -> None:
            answers.append(text)

    monkeypatch.setattr(
        negotiation_module,
        "negotiation_first_message_service",
        _RecordingFirstMessageService(),
    )
    monkeypatch.setattr(
        negotiation_module,
        "local_owner_log_service",
        _FakeOwnerLogService(),
    )

    asyncio.run(
        negotiation_module.negotiate_1688_handler(
            _FakeMessage(
                "/negotiate_1688 "
                "https://detail.1688.com/offer/1050894560182.html"
                "?spm=a26352.13672862.offerlist.0"
                " спроси цену за 200 штук"
            )
        )
    )

    # The gate let a real product URL through to the service untouched:
    assert len(send_calls) == 1
    assert send_calls[0]["product_url"] == (
        "https://detail.1688.com/offer/1050894560182.html"
        "?spm=a26352.13672862.offerlist.0"
    )
    assert any("Task ID: 999" in answer for answer in answers)


def test_new_with_ranking_url_is_rejected_and_no_task_is_created(monkeypatch) -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    send_calls: list[dict[str, object]] = []
    audit_events: list[str] = []
    answers: list[str] = []

    class _FailingFirstMessageService:
        async def send_first_message(self, **kwargs: object) -> object:
            send_calls.append(kwargs)
            raise AssertionError("send_first_message must not run for a non-product URL")

    class _FakeOwnerLogService:
        async def log_audit_from_message(self, *args: object, **kwargs: object) -> None:
            audit_events.append(str(kwargs.get("event_type")))

    class _FakeFromUser:
        id = 42
        username = "owner"

    class _FakeMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = _FakeFromUser()

        async def answer(self, text: str, *args: object, **kwargs: object) -> None:
            answers.append(text)

    monkeypatch.setattr(
        negotiation_module,
        "negotiation_first_message_service",
        _FailingFirstMessageService(),
    )
    monkeypatch.setattr(
        negotiation_module,
        "local_owner_log_service",
        _FakeOwnerLogService(),
    )

    asyncio.run(
        negotiation_module.new_1688_request_handler(
            _FakeMessage(f"/new {_BATTLE_RANKING_URL} нужен новый дизайн, 200 штук")
        )
    )

    # Same contract as /negotiate_1688: no task creation path reached, the
    # human rejection answered, the refusal audited under the /new event.
    assert send_calls == []
    assert len(answers) == 1
    assert "detail.1688.com/offer/" in answers[0]
    assert "не подходят" in answers[0]
    assert audit_events == ["1688_buyer_new_invalid_product_url"]
    assert negotiation_module._NEGOTIATE_1688_BROWSER_LOCK.locked() is False


def test_new_with_product_url_still_reaches_first_message_service(monkeypatch) -> None:
    negotiation_module = pytest.importorskip("app.bot.negotiation_1688")

    send_calls: list[dict[str, object]] = []
    answers: list[str] = []

    class _RecordingFirstMessageService:
        async def send_first_message(self, **kwargs: object) -> object:
            send_calls.append(kwargs)
            return SimpleNamespace(
                status="needs_review",
                last_error="approval_required",
                task_id=999,
                supplier_chat_url=None,
                message_strategy="single_message",
                duplicate_risk="low",
                duplicate_blocked=False,
                matching_profile_process_count=0,
                browser_profile_busy=False,
                sent_message_zh="您好，请问这个产品还可以订购吗？",
            )

    class _FakeOwnerLogService:
        async def log_audit_from_message(self, *args: object, **kwargs: object) -> None:
            return None

    class _FakeFromUser:
        id = 42
        username = "owner"

    class _FakeMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = _FakeFromUser()

        async def answer(self, text: str, *args: object, **kwargs: object) -> None:
            answers.append(text)

    monkeypatch.setattr(
        negotiation_module,
        "negotiation_first_message_service",
        _RecordingFirstMessageService(),
    )
    monkeypatch.setattr(
        negotiation_module,
        "local_owner_log_service",
        _FakeOwnerLogService(),
    )

    asyncio.run(
        negotiation_module.new_1688_request_handler(
            _FakeMessage(
                "/new "
                "https://detail.1688.com/offer/1050894560182.html"
                "?spm=a26352.13672862.offerlist.0"
                " спроси цену за 200 штук"
            )
        )
    )

    # The gate let a real product URL through to the service untouched:
    assert len(send_calls) == 1
    assert send_calls[0]["product_url"] == (
        "https://detail.1688.com/offer/1050894560182.html"
        "?spm=a26352.13672862.offerlist.0"
    )
    assert any("Заявка #999" in answer for answer in answers)
