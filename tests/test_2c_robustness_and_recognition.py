"""Phase 2C: morning robustness + refusal recognition widening.

Battle shapes verified live 2026-10-03 08:00-13:20 +05 (tasks 6/7/9):
- reconnect overlay after overnight idle -> bounded settle poll-wait, then
  the read proceeds; bound exceeded -> bail as today;
- contact not selected -> one bounded re-click of the task's contact row,
  then re-read;
- check-failure pushes go out only on the second consecutive failure;
- task 7 battle shape: multi-question first contact creates BOTH unit_price
  and direct_kazakhstan_shipping tracks, and the bare refusal 发不了 closes
  direct_kazakhstan_shipping=False without adjacency (unique history question);
- task 4 battle shape: single adjacent question + 不能哦亲 still closes
  (regression guard);
- task 6 positive control: 可以发转运仓 -> china_forwarder_shipping=True via
  the marker path, untouched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.heavy_job_guard import ChromeHeavyJobGuard
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    _buyer_message_question_topics,
    _short_answer_polarity,
    _topic_history_short_answer_target,
    build_negotiation_observation,
)
import app.browser.hello_1688 as hello_module
from app.browser.hello_1688 import (
    READ_ONLY_CONTACT_RECLICK_REREAD_SECONDS,
    READ_ONLY_CONTACT_RECLICK_TIMEOUT_SECONDS,
    READ_ONLY_RECONNECT_SETTLE_POLL_SECONDS,
    READ_ONLY_RECONNECT_SETTLE_SECONDS,
    ChatReadinessResult,
    _read_only_contact_reclick,
    _read_saved_1688_chat_messages_with_retry,
)
from app.services.watch_1688_reply_service import (
    Watch1688ReplyService,
    _encode_watch_failure_state,
    _parse_watch_failure_state,
    format_watch_1688_status,
)


# ---------------------------------------------------------------------------
# shared fakes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _watch_pushes_outside_quiet_hours(monkeypatch):
    """Deterministic suite: default every test to outside the quiet window."""

    import app.services.watch_1688_reply_service as watch_module

    monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)


class _FakeTime:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeDriver:
    def __init__(self, script_results: list[dict[str, Any]]) -> None:
        self.script_results = list(script_results)
        self.scripts: list[tuple[Any, ...]] = []

    def execute_script(self, script: Any, *args: Any) -> dict[str, Any]:
        self.scripts.append((script, *args))
        if len(self.script_results) > 1:
            return self.script_results.pop(0)
        return self.script_results[0]


_RECONNECT_READINESS = ChatReadinessResult(
    False,
    reason="reconnect_visible",
    reconnect_visible=True,
    frame_path=(0,),
)

_EMPTY_ACTION_STATE = {
    "frame_valid": False,
    "root_count": 0,
    "action_count": 0,
    "action_found": False,
    "click_attempted": False,
    "click_ok": False,
    "click_execution_uncertain": False,
    "composer_found": False,
    "composer_text": "",
}


# ---------------------------------------------------------------------------
# reconnect settle poll-wait (patch 1)
# ---------------------------------------------------------------------------


def test_reconnect_settle_constants_are_bounded() -> None:
    assert READ_ONLY_RECONNECT_SETTLE_SECONDS == 20.0
    assert READ_ONLY_RECONNECT_SETTLE_POLL_SECONDS == 2.0
    assert READ_ONLY_CONTACT_RECLICK_TIMEOUT_SECONDS == 10.0
    assert READ_ONLY_CONTACT_RECLICK_REREAD_SECONDS == 10.0


def test_reconnect_settle_overlay_clears_then_read_proceeds(monkeypatch, caplog) -> None:
    fake_time = _FakeTime()
    monkeypatch.setattr(
        hello_module, "time", SimpleNamespace(monotonic=fake_time.monotonic, sleep=fake_time.sleep)
    )
    readiness_results = [
        _RECONNECT_READINESS,
        _RECONNECT_READINESS,
        ChatReadinessResult(True, reason="ready"),
    ]
    monkeypatch.setattr(
        hello_module,
        "_read_only_chat_conversation_readiness_state",
        lambda driver, *, requested_offer_id: readiness_results.pop(0),
    )
    scan_results: list[list[Any]] = [[], [], ["supplier-bubble"]]
    monkeypatch.setattr(
        hello_module,
        "_scan_saved_1688_chat_messages",
        lambda driver, *, last_sent_message_zh, limit: (
            scan_results.pop(0),
            ["supplier-bubble"],
            {"supplier": 1},
        )
        if scan_results
        else ([], [], {}),
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_reconnect_action_state",
        lambda driver, *, frame_path, click: dict(_EMPTY_ACTION_STATE),
    )

    with caplog.at_level("INFO"):
        messages, latest, counts, readiness = _read_saved_1688_chat_messages_with_retry(
            object(),
            requested_offer_id="789",
            last_sent_message_zh=None,
            limit=80,
            timeout_seconds=1.0,
            retry_interval_seconds=1.0,
            allow_read_only_reconnect_recovery=True,
            reconnect_settle_seconds=READ_ONLY_RECONNECT_SETTLE_SECONDS,
        )

    assert messages == ["supplier-bubble"]
    assert latest == ["supplier-bubble"]
    assert counts == {"supplier": 1}
    assert "hello_1688_read_only_reconnect_settle_started" in caplog.text


def test_reconnect_settle_bound_exceeded_bails_as_today(monkeypatch, caplog) -> None:
    fake_time = _FakeTime()
    monkeypatch.setattr(
        hello_module, "time", SimpleNamespace(monotonic=fake_time.monotonic, sleep=fake_time.sleep)
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_chat_conversation_readiness_state",
        lambda driver, *, requested_offer_id: _RECONNECT_READINESS,
    )
    monkeypatch.setattr(
        hello_module,
        "_scan_saved_1688_chat_messages",
        lambda driver, *, last_sent_message_zh, limit: ([], [], {}),
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_reconnect_action_state",
        lambda driver, *, frame_path, click: dict(_EMPTY_ACTION_STATE),
    )

    with caplog.at_level("INFO"):
        messages, latest, counts, readiness = _read_saved_1688_chat_messages_with_retry(
            object(),
            requested_offer_id="789",
            last_sent_message_zh=None,
            limit=80,
            timeout_seconds=1.0,
            retry_interval_seconds=1.0,
            allow_read_only_reconnect_recovery=True,
            reconnect_settle_seconds=5.0,
        )

    assert messages == []
    assert latest == []
    assert readiness.reconnect_visible is True
    # read timeout 1s + exactly one settle extension of 5s; settle polls run
    # at the 2s settle interval (1 + 2 + 2 + 1).
    assert fake_time.now == pytest.approx(106.0)
    assert fake_time.sleeps == [1.0, 2.0, 2.0, 1.0]
    assert caplog.text.count("hello_1688_read_only_reconnect_settle_started") == 1


def test_reconnect_settle_disabled_by_default(monkeypatch) -> None:
    # Callers that do not opt in (preflight) keep the old bail-fast behavior.
    fake_time = _FakeTime()
    monkeypatch.setattr(
        hello_module, "time", SimpleNamespace(monotonic=fake_time.monotonic, sleep=fake_time.sleep)
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_chat_conversation_readiness_state",
        lambda driver, *, requested_offer_id: _RECONNECT_READINESS,
    )
    monkeypatch.setattr(
        hello_module,
        "_scan_saved_1688_chat_messages",
        lambda driver, *, last_sent_message_zh, limit: ([], [], {}),
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_reconnect_action_state",
        lambda driver, *, frame_path, click: dict(_EMPTY_ACTION_STATE),
    )

    messages, latest, counts, readiness = _read_saved_1688_chat_messages_with_retry(
        object(),
        requested_offer_id="789",
        last_sent_message_zh=None,
        limit=80,
        timeout_seconds=1.0,
        retry_interval_seconds=1.0,
        allow_read_only_reconnect_recovery=True,
    )

    assert messages == []
    assert readiness.reconnect_visible is True
    assert fake_time.now == pytest.approx(101.0)


# ---------------------------------------------------------------------------
# contact re-click (patch 2)
# ---------------------------------------------------------------------------


def _patch_reclick_frames(monkeypatch) -> None:
    monkeypatch.setattr(hello_module, "_chat_readiness_frame_paths", lambda driver: [(0,)])
    monkeypatch.setattr(hello_module, "_switch_to_frame_path", lambda driver, frame_path: True)
    monkeypatch.setattr(hello_module, "_switch_to_default_content", lambda driver: True)


def test_contact_reclick_clicks_task_row_and_reports_selected(monkeypatch, caplog) -> None:
    fake_time = _FakeTime()
    monkeypatch.setattr(
        hello_module, "time", SimpleNamespace(monotonic=fake_time.monotonic, sleep=fake_time.sleep)
    )
    _patch_reclick_frames(monkeypatch)
    driver = _FakeDriver([{"rowFound": True, "clicked": True, "rowText": "SupplierX offer 789"}])
    readiness_results = [
        ChatReadinessResult(False, reason="no_contact_visible"),
        ChatReadinessResult(
            True,
            reason="ready",
            current_contact_selected=True,
        ),
    ]
    monkeypatch.setattr(
        hello_module,
        "_read_only_chat_conversation_readiness_state",
        lambda driver, *, requested_offer_id: readiness_results.pop(0),
    )

    with caplog.at_level("INFO"):
        readiness, selected = _read_only_contact_reclick(
            driver,
            requested_offer_id="789",
            visible_debug=False,
        )

    assert selected is True
    assert readiness.current_contact_selected is True
    assert driver.scripts, "the reclick script must run"
    assert "hello_1688_read_only_contact_reclick_clicked" in caplog.text
    assert "hello_1688_read_only_contact_reclick_selected" in caplog.text


def test_contact_reclick_no_matching_row_bails_without_click(monkeypatch, caplog) -> None:
    fake_time = _FakeTime()
    monkeypatch.setattr(
        hello_module, "time", SimpleNamespace(monotonic=fake_time.monotonic, sleep=fake_time.sleep)
    )
    _patch_reclick_frames(monkeypatch)
    driver = _FakeDriver([{"rowFound": False, "clicked": False, "rowText": ""}])
    readiness_results = [ChatReadinessResult(False, reason="no_contact_visible")]
    monkeypatch.setattr(
        hello_module,
        "_read_only_chat_conversation_readiness_state",
        lambda driver, *, requested_offer_id: readiness_results.pop(0),
    )

    with caplog.at_level("INFO"):
        readiness, selected = _read_only_contact_reclick(
            driver,
            requested_offer_id="789",
            visible_debug=False,
        )

    assert selected is False
    assert "hello_1688_read_only_contact_reclick_no_match" in caplog.text


# ---------------------------------------------------------------------------
# failure notification throttling (patch 3)
# ---------------------------------------------------------------------------


class _FakeWatchStore:
    def __init__(self, watches: list[Any]) -> None:
        self.watches = watches
        self.mark_checked_calls: list[int] = []
        self.mark_empty_calls: list[int] = []
        self.mark_error_calls: list[dict[str, Any]] = []

    async def list_watches(self, *, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
        return list(self.watches)

    async def mark_checked(self, *, watch_id: int) -> None:
        self.mark_checked_calls.append(watch_id)
        for watch in self.watches:
            if watch.id == watch_id:
                watch.last_error_key = None

    async def mark_empty(self, *, watch_id: int) -> int:
        self.mark_empty_calls.append(watch_id)
        for watch in self.watches:
            if watch.id == watch_id:
                watch.consecutive_empty_checks = int(getattr(watch, "consecutive_empty_checks", 0) or 0) + 1
                watch.last_error_key = None
                return watch.consecutive_empty_checks
        return 0

    async def mark_notified(self, *, watch_id: int, supplier_message_hash: str) -> None:
        return None

    async def reset_empty(self, *, watch_id: int) -> None:
        for watch in self.watches:
            if watch.id == watch_id:
                watch.consecutive_empty_checks = 0
                watch.last_error_key = None

    async def mark_error(self, *, watch_id: int, error_key: str) -> None:
        self.mark_error_calls.append({"watch_id": watch_id, "error_key": error_key})
        for watch in self.watches:
            if watch.id == watch_id:
                watch.last_error_key = error_key

    async def clear_error(self, *, watch_id: int) -> None:
        for watch in self.watches:
            if watch.id == watch_id:
                watch.last_error_key = None


class _FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.messages.append({"chat_id": chat_id, "text": text, "kwargs": kwargs})


def _failing_outcome(error: str = "reconnect_visible") -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=45,
        final_result="chat_not_loaded",
        supplier_name="SupplierX",
        offer_id="789",
        error=error,
        browser_started=True,
    )


def _throttle_service(store: _FakeWatchStore, outcomes: list[Check1688ReplyOutcome]):
    import app.services.watch_1688_reply_service as watch_module

    class _Checker:
        def __init__(self, outcomes: list[Check1688ReplyOutcome]) -> None:
            self.outcomes = list(outcomes)
            self.calls = 0

        async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
            self.calls += 1
            if len(self.outcomes) > 1:
                return self.outcomes.pop(0)
            return self.outcomes[0]

        async def close_browser(self, *, telegram_user_id: int) -> bool:
            return True

    async def enable_missing(**kwargs: Any) -> None:
        return None

    async def disable_missing(**kwargs: Any) -> bool:
        return False

    async def queue_pending_missing(**kwargs: Any) -> bool:
        return False

    async def list_pending_missing(**kwargs: Any) -> list[Any]:
        return []

    async def delete_pending_missing(**kwargs: Any) -> int:
        return 0

    service = Watch1688ReplyService(
        check_service=_Checker(outcomes),
        interval_seconds=30,
        enable_watch_func=enable_missing,
        disable_watch_func=disable_missing,
        list_watches_func=store.list_watches,
        mark_checked_func=store.mark_checked,
        mark_empty_func=store.mark_empty,
        mark_notified_func=store.mark_notified,
        reset_empty_func=store.reset_empty,
        mark_error_func=store.mark_error,
        clear_error_func=store.clear_error,
        auto_safety_service=None,
        send_reply_service=None,
        summary_service=SimpleNamespace(),
        pause_auto_func=None,
        close_browser_after_check=False,
        auto_send_ambiguous_followup=None,
        queue_pending_notification_func=queue_pending_missing,
        list_pending_notifications_func=list_pending_missing,
        delete_pending_notifications_func=delete_pending_missing,
    )
    return service


def _success_outcome() -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=45,
        final_result="no_new_reply",
        offer_id="789",
        browser_started=True,
    )


def test_first_check_failure_is_journal_only(monkeypatch) -> None:
    import app.services.watch_1688_reply_service as watch_module

    monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", ChromeHeavyJobGuard())
    store = _FakeWatchStore(
        [
            SimpleNamespace(
                id=1,
                task_id=45,
                telegram_user_id=42,
                last_notified_supplier_message_hash=None,
                last_error_key=None,
                notify_empty_every=None,
                consecutive_empty_checks=0,
                last_checked_at=None,
                task=SimpleNamespace(auto_1688_enabled=False),
            )
        ]
    )
    service = _throttle_service(store, [_failing_outcome()])
    bot = _FakeBot()

    result = asyncio.run(service.run_once(bot=bot))

    assert result.checked_count == 1
    assert result.error_notification_count == 0
    assert bot.messages == []
    assert store.mark_error_calls == [
        {"watch_id": 1, "error_key": "chat_not_loaded:reconnect_visible|f1"}
    ]


def test_second_consecutive_failure_pushes_then_stays_silent(monkeypatch) -> None:
    import app.services.watch_1688_reply_service as watch_module

    monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", ChromeHeavyJobGuard())
    watch = SimpleNamespace(
        id=1,
        task_id=45,
        telegram_user_id=42,
        last_notified_supplier_message_hash=None,
        last_error_key=None,
        notify_empty_every=None,
        consecutive_empty_checks=0,
        last_checked_at=None,
        task=SimpleNamespace(auto_1688_enabled=False),
    )
    store = _FakeWatchStore([watch])
    service = _throttle_service(
        store,
        [_failing_outcome(), _failing_outcome(), _failing_outcome()],
    )
    bot = _FakeBot()

    first = asyncio.run(service.run_once(bot=bot))

    assert first.error_notification_count == 0
    assert bot.messages == []

    second = asyncio.run(service.run_once(bot=bot))

    assert second.error_notification_count == 1
    assert len(bot.messages) == 1
    assert "не смог проверить чат поставщика" in bot.messages[0]["text"]
    assert "Техническая причина: reconnect_visible" in bot.messages[0]["text"]

    third = asyncio.run(service.run_once(bot=bot))

    assert third.error_notification_count == 0
    assert len(bot.messages) == 1
    # the episode keeps its pushed flag; the streak keeps counting
    assert watch.last_error_key == "chat_not_loaded:reconnect_visible|p3"


def test_successful_check_resets_the_failure_streak(monkeypatch) -> None:
    import app.services.watch_1688_reply_service as watch_module

    monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", ChromeHeavyJobGuard())
    watch = SimpleNamespace(
        id=1,
        task_id=45,
        telegram_user_id=42,
        last_notified_supplier_message_hash=None,
        last_error_key=None,
        notify_empty_every=None,
        consecutive_empty_checks=0,
        last_checked_at=None,
        task=SimpleNamespace(auto_1688_enabled=False),
    )
    store = _FakeWatchStore([watch])
    service = _throttle_service(
        store,
        [
            _failing_outcome(),
            _failing_outcome(),
            _success_outcome(),
            _failing_outcome(),
        ],
    )
    bot = _FakeBot()

    asyncio.run(service.run_once(bot=bot))
    asyncio.run(service.run_once(bot=bot))
    asyncio.run(service.run_once(bot=bot))
    fourth = asyncio.run(service.run_once(bot=bot))

    assert len(bot.messages) == 1
    assert fourth.error_notification_count == 0
    assert watch.last_error_key == "chat_not_loaded:reconnect_visible|f1"


def test_failure_state_codec_roundtrip_and_legacy_keys() -> None:
    assert _parse_watch_failure_state(None) == ("", 0, False)
    assert _parse_watch_failure_state("") == ("", 0, False)
    assert _parse_watch_failure_state("chat_not_ready:reconnect_visible") == (
        "chat_not_ready:reconnect_visible",
        0,
        False,
    )
    encoded = _encode_watch_failure_state("chat_not_ready:reconnect_visible", 1, pushed=False)
    assert encoded == "chat_not_ready:reconnect_visible|f1"
    assert _parse_watch_failure_state(encoded) == ("chat_not_ready:reconnect_visible", 1, False)
    pushed = _encode_watch_failure_state("chat_not_ready:reconnect_visible", 2, pushed=True)
    assert _parse_watch_failure_state(pushed) == ("chat_not_ready:reconnect_visible", 2, True)
    assert _parse_watch_failure_state("key|nonsense") == ("key|nonsense", 0, False)
    long_key = "x" * 300
    assert len(_encode_watch_failure_state(long_key, 12, pushed=True)) <= 255


def test_watch_status_display_strips_state_suffix() -> None:
    watch = SimpleNamespace(
        id=1,
        task_id=45,
        telegram_user_id=42,
        last_notified_supplier_message_hash=None,
        last_error_key="chat_not_ready:reconnect_visible|f1",
        notify_empty_every=None,
        consecutive_empty_checks=0,
        last_checked_at=None,
        task=SimpleNamespace(
            supplier_chat_url="https://air.1688.com/def_cbu_web_im/?offerId=789",
            product_url="https://detail.1688.com/offer/789.html",
            supplier_url="https://detail.1688.com/offer/789.html",
        ),
    )
    text = format_watch_1688_status([watch])
    assert "chat_not_ready:reconnect_visible" in text
    assert "|f1" not in text


# ---------------------------------------------------------------------------
# recognition widening: multi-question + topic-based closing (patches 4+5)
# ---------------------------------------------------------------------------


TASK7_BUYER_FIRST_CONTACT = (
    "您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？"
    "请问可以发货到哈萨克斯坦吗？谢谢。"
)
TASK4_BUYER_SINGLE_QUESTION = "请问可以直接发货到哈萨克斯坦吗？谢谢。"


def _obs(
    *,
    actor: str,
    origin: str,
    text: str,
    order: int | None = None,
    observed_at: str | None = None,
    snapshot: str | None = None,
    scope: str = "task:7:central_conversation",
    trusted: bool = True,
):
    return build_negotiation_observation(
        actor=actor,
        origin=origin,
        raw_text=text,
        observed_at=observed_at,
        order=order,
        source_kind="browser_chat_reader" if trusted else "task_sent_message",
        source_scope=scope if trusted else None,
        source_trust=(
            "owner_validated_conversation_snapshot" if trusted else "task_metadata"
        ),
        source_snapshot_id=snapshot,
    )


def test_short_answer_polarity_table() -> None:
    assert _short_answer_polarity("发不了") is False
    assert _short_answer_polarity("你好你好你好你好发不了") is False
    assert _short_answer_polarity("不能哦亲") is False
    assert _short_answer_polarity("可以的") is True
    assert _short_answer_polarity("你好，可以") is True
    assert _short_answer_polarity("你好") is None
    assert _short_answer_polarity("可以发转运仓") is None
    assert _short_answer_polarity("价格是多少") is None


def test_buyer_message_question_topics_table() -> None:
    assert _buyer_message_question_topics(TASK7_BUYER_FIRST_CONTACT) == (
        "direct_kazakhstan_shipping",
    )
    assert _buyer_message_question_topics(TASK4_BUYER_SINGLE_QUESTION) == (
        "direct_kazakhstan_shipping",
    )
    assert _buyer_message_question_topics("可以加固包装吗？") == ("protective_packaging",)
    assert _buyer_message_question_topics("请问价格是多少？") == ()
    assert _buyer_message_question_topics("可以直接发货到哈萨克斯坦还是转运仓？") == ()
    capped = "？".join(
        [
            "请问可以加固包装吗",
            "请问可以一双一盒吗",
            "请问可以定制吗",
            "请问可以发货到哈萨克斯坦吗",
        ]
    ) + "？"
    assert len(_buyer_message_question_topics(capped)) == 3


def test_task7_first_contact_creates_both_requirement_tracks() -> None:
    buyer = _obs(
        actor="buyer",
        origin="sent_buyer_question",
        text=TASK7_BUYER_FIRST_CONTACT,
        order=1,
        observed_at="2026-10-02T14:22:00Z",
        snapshot="snap-1",
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=7,
        previous_state=None,
        observations=[buyer],
    ).state

    requirements = {(item.origin, item.semantic_key): item for item in state.requirements}
    unit_price = requirements[("sent_buyer_question", "unit_price")]
    direct_kz = requirements[("sent_buyer_question", "direct_kazakhstan_shipping")]
    assert unit_price.relevant is True and unit_price.asked_to_supplier is True
    assert direct_kz.relevant is True and direct_kz.asked_to_supplier is True


@pytest.mark.parametrize(
    "answer_text",
    ("发不了", "你好你好你好你好发不了"),
    ids=("bare-refusal", "greeting-shell-refusal"),
)
def test_task7_bare_refusal_closes_direct_shipping_without_adjacency(answer_text: str) -> None:
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK7_BUYER_FIRST_CONTACT,
            order=1,
            observed_at="2026-10-02T14:22:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            order=2,
            observed_at="2026-10-02T14:23:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text=answer_text,
            order=3,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-2",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=7,
        previous_state=None,
        observations=observations,
    ).state

    facts = {item.semantic_key: item for item in state.supplier_facts}
    direct_kz = facts["direct_kazakhstan_shipping"]
    assert direct_kz.status == "confirmed"
    assert direct_kz.normalized_value is False
    assert direct_kz.evidence_ids == (observations[2].observation_id,)
    assert "unit_price" not in facts
    requirements = {(item.origin, item.semantic_key): item for item in state.requirements}
    assert requirements[("sent_buyer_question", "direct_kazakhstan_shipping")].status == "confirmed"
    assert requirements[("sent_buyer_question", "unit_price")].status == "unresolved"


def test_task4_single_adjacent_question_plus_cannot_still_closes() -> None:
    # Regression guard: the proven task-4 battle shape keeps working through
    # the adjacency path (single question + adjacent 不能哦亲).
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK4_BUYER_SINGLE_QUESTION,
            order=1,
            observed_at="2026-10-01T01:02:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="不能哦亲",
            order=2,
            observed_at="2026-10-01T01:03:00Z",
            snapshot="snap-1",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state

    facts = {item.semantic_key: item for item in state.supplier_facts}
    assert facts["direct_kazakhstan_shipping"].status == "confirmed"
    assert facts["direct_kazakhstan_shipping"].normalized_value is False
    assert facts["direct_kazakhstan_shipping"].evidence_ids == (observations[1].observation_id,)


def test_task6_positive_control_forwarder_marker_unaffected() -> None:
    # Positive control: the marker-based forwarder fact (可以发转运仓) keeps
    # working and the short-answer path does not interfere.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以发货到中国境内的转运仓吗？",
            order=1,
            observed_at="2026-10-01T20:10:00Z",
            snapshot="snap-1",
            scope="task:6:central_conversation",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="可以发转运仓",
            order=2,
            observed_at="2026-10-01T20:25:00Z",
            snapshot="snap-1",
            scope="task:6:central_conversation",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=6,
        previous_state=None,
        observations=observations,
    ).state

    facts = {item.semantic_key: item for item in state.supplier_facts}
    assert facts["china_forwarder_shipping"].status == "confirmed"
    assert facts["china_forwarder_shipping"].normalized_value is True
    assert "direct_kazakhstan_shipping" not in facts


def test_history_path_closes_topic_with_two_variant_question_texts() -> None:
    # 2C-v2 (task-7 battle): the bot legitimately re-asks a topic, so several
    # distinct trusted sent phrases for ONE topic stay closable; ambiguity
    # only comes from a second ASKED TOPIC
    # (test_history_path_fails_closed_on_second_asked_topic).
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK4_BUYER_SINGLE_QUESTION,
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问能否直接发货到哈萨克斯坦吗？",
            order=2,
            observed_at="2026-10-02T11:00:00Z",
            snapshot="snap-2",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=3,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-3",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[2],
        relevant_keys={"direct_kazakhstan_shipping"},
    )
    assert result == ("direct_kazakhstan_shipping", False)


def test_history_path_never_overrides_confirmed_opposite_value() -> None:
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK4_BUYER_SINGLE_QUESTION,
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="我们可以直接发货到哈萨克斯坦",
            order=2,
            observed_at="2026-10-02T10:05:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=3,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-2",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=observations,
    ).state

    facts = {item.semantic_key: item for item in state.supplier_facts}
    assert facts["direct_kazakhstan_shipping"].normalized_value is True
    assert facts["direct_kazakhstan_shipping"].status == "confirmed"


def test_history_path_requires_snapshot_provenance() -> None:
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK4_BUYER_SINGLE_QUESTION,
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot=None,
            trusted=False,
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=2,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-2",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[1],
        relevant_keys={"direct_kazakhstan_shipping"},
    )
    assert result is None


def test_history_path_ignores_wh_only_questions() -> None:
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问价格是多少？",
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=2,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-2",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[1],
        relevant_keys={"unit_price"},
    )
    assert result is None


def test_history_path_closes_unique_topic_across_snapshots() -> None:
    # The task-7 shape in its minimal form: the question lives in an older
    # snapshot, the bare refusal arrives hours later in a newer one.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text=TASK4_BUYER_SINGLE_QUESTION,
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-older",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=2,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-later",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[1],
        relevant_keys={"direct_kazakhstan_shipping"},
    )
    assert result == ("direct_kazakhstan_shipping", False)


def test_history_path_closes_topic_with_multiple_sent_phrases() -> None:
    # 2C-v2 task-7 battle shape: the bot re-asked the direct-KZ topic in the
    # composed follow-up (thank-you shell + question), so TWO distinct trusted
    # sent_buyer_question phrases ask the same topic; the bare refusal must
    # still close it.  At-least-one unique phrase, ambiguity still fails closed.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            order=1,
            observed_at="2026-10-02T14:22:05Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            order=2,
            observed_at="2026-10-02T14:38:55Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=3,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-2",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[2],
        relevant_keys={"direct_kazakhstan_shipping"},
    )
    assert result == ("direct_kazakhstan_shipping", False)


def test_history_path_fails_closed_on_second_asked_topic() -> None:
    # A bare yes/no is only bound when exactly ONE relevant topic is askable
    # from history; two asked topics stay ambiguous (guard unchanged).
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以加固包装吗？",
            order=2,
            observed_at="2026-10-02T11:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=3,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-2",
        ),
    ]
    assert (
        _topic_history_short_answer_target(
            observations,
            observations[2],
            relevant_keys={"direct_kazakhstan_shipping", "protective_packaging"},
        )
        is None
    )


def test_history_path_refuses_opposite_boolean_from_other_supplier_message() -> None:
    # Re-asks must not weaken the no-opposite-evidence guard: another supplier
    # message already confirmed direct shipping True, so the later bare
    # refusal never overrides the confirmed fact.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？谢谢。",
            order=2,
            observed_at="2026-10-02T11:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="我们可以直接发货到哈萨克斯坦。",
            order=3,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=4,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-2",
        ),
    ]
    assert (
        _topic_history_short_answer_target(
            observations,
            observations[3],
            relevant_keys={"direct_kazakhstan_shipping"},
        )
        is None
    )


def test_history_path_ignores_questions_newer_than_the_answer() -> None:
    # At-least-one semantics: a phrase asked AFTER the bare answer must not
    # block the closing on the older trusted phrase (and is not used itself).
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=2,
            observed_at="2026-10-02T11:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？谢谢。",
            order=3,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-2",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[1],
        relevant_keys={"direct_kazakhstan_shipping"},
    )
    assert result == ("direct_kazakhstan_shipping", False)


# --- 2C-v3: bare yes/no closes only yes/no-askable topics; a WH track
# --- (unit_price) never competes as a candidate even when it is relevant
# --- and asked alongside the yes/no topic (live task-7 shape).

def test_history_path_closes_bare_refusal_with_wh_track_open_and_no_snapshot_id() -> None:
    # The exact live task-7 shape: observations carry NO snapshot id (the
    # reader cannot build a logical identity for this chat DOM), the unit_price
    # track is relevant and asked, and the bare refusal 发不了 must close ONLY
    # the yes/no topic (direct_kazakhstan_shipping) — the WH track never
    # competes as a candidate.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            order=1,
            observed_at="2026-10-02T14:22:05Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            order=2,
            observed_at="2026-10-02T14:38:55Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            order=3,
            observed_at="2026-10-02T14:26:14Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=4,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-1",
        ),
    ]
    result = _topic_history_short_answer_target(
        observations,
        observations[3],
        relevant_keys={"direct_kazakhstan_shipping", "unit_price"},
    )
    assert result == ("direct_kazakhstan_shipping", False)


from app.browser.controller_1688 import BrowserChatReadResult  # noqa: E402

_2D_CHAT_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
    "index.html?touid=cnalichn%E8%8B%A5%E4%BC%A6%E7%AE%B1%E5%8C%85%E5%B7%A5%E5%8E%82"
    "&siteid=cnalichn&offerId=1042153061037"
)


def _2d_message(**overrides):
    from app.browser.controller_1688 import BrowserChatMessageCandidate

    values = dict(
        text="发不了",
        sender_guess="supplier",
        sender_reason="central_geometry_left_bubble",
        timestamp="2026-10-02 14:41:29",
        frame_url=_2D_CHAT_URL,
        page_url=_2D_CHAT_URL,
        selector="div.message-list > div.rc-scrollbars-view > div.message-item",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=4,
        candidate_source="central_row",
        raw_html='<div class="message-item"><pre class="edit">发不了</pre></div>',
        frame_role="conversation",
        owner_kind="conversational_message",
        owner_selector="div.ww_box > div.ww_message > div.message-list > div.rc-scrollbars-view",
        owner_class="message-item",
        owner_message_id=None,
    )
    values.update(overrides)
    return BrowserChatMessageCandidate(**values)


# --- 2D round-2: positions collapse same-signature repeats; the brain
# --- refreshes saved untrusted rows from a fresh authoritative read.

def test_positions_collapse_non_adjacent_same_signature_repeats() -> None:
    # The reader emits several generations of one physical bubble; the live
    # task-7 read produced phrase1, 你好, phrase2, 发不了, phrase1 AGAIN (same
    # bubble time) — the non-adjacent repeat of the identical signature must
    # collapse instead of failing the whole boundary closed.
    messages = [
        _2d_message(
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            timestamp="2026-10-02 14:22:05",
            dom_order=1,
        ),
        _2d_message(text="你好", timestamp="2026-10-02 14:26:14", dom_order=2),
        _2d_message(
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            timestamp="2026-10-02 14:38:55",
            dom_order=3,
        ),
        _2d_message(text="发不了", timestamp="2026-10-02 14:41:29", dom_order=4),
        _2d_message(
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            timestamp="2026-10-02 14:22:05",
            dom_order=9,
        ),
    ]
    read_result = BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=[messages[3]],
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
        pages_count=1,
    )
    from app.services.check_1688_reply_service import (  # noqa: E402
        _trusted_conversation_logical_positions,
    )

    positions = _trusted_conversation_logical_positions(
        read_result=read_result,
        source_scope="task:7:central_conversation",
        target_chat_url=_2D_CHAT_URL,
    )
    assert positions, "same-signature repeats must collapse, not fail closed"
    assert all(position.snapshot_id for position in positions.values())


def test_positions_treat_same_text_different_time_as_distinct_bubbles() -> None:
    # Same text at DIFFERENT bubble times = two genuinely distinct messages
    # (each keeps its own logical key, both trusted) — the chronology
    # fail-closed contract lives in the adjacency reader, not here.
    messages = [
        _2d_message(
            text="请问可以直接发货到哈萨克斯坦吗？",
            timestamp="2026-10-02 10:00:00",
            dom_order=1,
        ),
        _2d_message(text="你好", timestamp="2026-10-02 10:05:00", dom_order=2),
        _2d_message(
            text="请问可以直接发货到哈萨克斯坦吗？",
            timestamp="2026-10-02 11:00:00",
            dom_order=3,
        ),
        _2d_message(text="发不了", timestamp="2026-10-02 12:00:00", dom_order=4),
    ]
    read_result = BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=[messages[3]],
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
        pages_count=1,
    )
    from app.services.check_1688_reply_service import (  # noqa: E402
        _trusted_conversation_logical_positions,
    )

    positions = _trusted_conversation_logical_positions(
        read_result=read_result,
        source_scope="task:7:central_conversation",
        target_chat_url=_2D_CHAT_URL,
    )
    assert len(positions) == len(messages)
    assert all(position.snapshot_id for position in positions.values())


def test_brain_refresh_lifts_saved_untrusted_rows_to_trusted() -> None:
    # Trust refresh: an authoritative re-read of a known message lifts the
    # saved pre-2D generation (snapshot_id=None) to the fresh trust fields
    # instead of skipping it as a duplicate.
    previous_observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=None,
            observed_at="2026-10-02T10:00:00Z",
            snapshot=None,
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=None,
            observed_at="2026-10-02T11:00:00Z",
            snapshot=None,
        ),
    ]
    current_observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=None,
            observed_at="2026-10-02T12:00:00Z",
            snapshot="snap-fresh",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=None,
            observed_at="2026-10-02T12:05:00Z",
            snapshot="snap-fresh",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=7,
        previous_state=None,
        observations=previous_observations + current_observations,
    ).state
    active = [o for o in state.observations if o.validity == "active"]
    trusted = [o for o in active if o.source_snapshot_id]
    assert trusted, "refresh must lift saved rows to the fresh trust fields"
    refreshed_texts = {str(o.raw_text) for o in trusted}
    assert "请问可以直接发货到哈萨克斯坦吗？" in refreshed_texts
    assert "发不了" in refreshed_texts
    fact = next(
        item
        for item in state.supplier_facts
        if item.semantic_key == "direct_kazakhstan_shipping"
    )
    assert fact.normalized_value is False
    assert fact.status == "confirmed"


def test_brain_refresh_closes_direct_kz_from_pre_2d_untrusted_history() -> None:
    # The full task-7 chain: saved buyer questions and the bare refusal are
    # all pre-2D untrusted rows; a fresh authoritative read re-reads the SAME
    # messages and the history-based closing fires on the refreshed rows.
    previous_observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            order=None,
            observed_at="2026-10-02T14:22:05Z",
            snapshot=None,
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            order=None,
            observed_at="2026-10-02T14:26:14Z",
            snapshot=None,
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            order=None,
            observed_at="2026-10-02T14:38:55Z",
            snapshot=None,
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=None,
            observed_at="2026-10-02T19:41:00Z",
            snapshot=None,
        ),
    ]
    current_observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            order=None,
            observed_at="2026-10-02T14:22:05Z",
            snapshot="snap-fresh",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            order=None,
            observed_at="2026-10-02T14:26:14Z",
            snapshot="snap-fresh",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            order=None,
            observed_at="2026-10-02T14:38:55Z",
            snapshot="snap-fresh",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            order=None,
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-fresh",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=7,
        previous_state=None,
        observations=previous_observations + current_observations,
    ).state
    fact = next(
        item
        for item in state.supplier_facts
        if item.semantic_key == "direct_kazakhstan_shipping"
    )
    assert fact.normalized_value is False
    assert fact.status == "confirmed"
    assert all(
        item.semantic_key != "unit_price" for item in state.supplier_facts
    )
    assert all(
        item.semantic_key != "direct_kazakhstan_shipping"
        for item in state.supplier_facts
        if item.normalized_value is True
    )


def test_brain_reconcile_closes_direct_kz_wh_unit_price_stays_open() -> None:
    # Full-chain live shape: snapshot-less observations, both tracks relevant,
    # bare refusal closes direct_kz and leaves unit_price untouched.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            observed_at="2026-10-02T14:22:05Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            observed_at="2026-10-02T14:26:14Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            observed_at="2026-10-02T14:38:55Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-1",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=7, previous_state=None, observations=observations
    ).state
    fact = next(
        item
        for item in state.supplier_facts
        if item.semantic_key == "direct_kazakhstan_shipping"
    )
    assert fact.normalized_value is False
    assert fact.status == "confirmed"
    assert all(
        item.semantic_key != "unit_price" for item in state.supplier_facts
    )
    requirement = next(
        item
        for item in state.requirements
        if item.semantic_key == "direct_kazakhstan_shipping"
    )
    assert requirement.status == "confirmed"


def test_history_path_refuses_bare_number_answer() -> None:
    # A bare number answers a WH question, never a yes/no topic — wrong-type
    # answers must not close the yes/no topic from history.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="请问可以直接发货到哈萨克斯坦吗？",
            order=1,
            observed_at="2026-10-02T10:00:00Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="50",
            order=2,
            observed_at="2026-10-02T11:00:00Z",
            snapshot="snap-1",
        ),
    ]
    assert (
        _topic_history_short_answer_target(
            observations,
            observations[1],
            relevant_keys={"direct_kazakhstan_shipping"},
        )
        is None
    )


def test_brain_closes_direct_kz_from_bare_refusal_without_adjacency() -> None:
    # Full-chain task-7 battle shape: no usable adjacency (cross-run DOM order
    # is incomparable -> order-less observations), two trusted sent phrases
    # ask the same topic, the bare refusal closes it through the history path.
    observations = [
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            observed_at="2026-10-02T14:22:05Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="你好",
            observed_at="2026-10-02T14:26:14Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="buyer",
            origin="sent_buyer_question",
            text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
            observed_at="2026-10-02T14:38:55Z",
            snapshot="snap-1",
        ),
        _obs(
            actor="supplier",
            origin="supplier_reply",
            text="发不了",
            observed_at="2026-10-02T19:41:00Z",
            snapshot="snap-2",
        ),
    ]
    state = CanonicalNegotiationBrain().ingest(
        task_id=7, previous_state=None, observations=observations
    ).state
    fact = next(
        item
        for item in state.supplier_facts
        if item.semantic_key == "direct_kazakhstan_shipping"
    )
    assert fact.normalized_value is False
    assert fact.status == "confirmed"
