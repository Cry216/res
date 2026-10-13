from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.bot.negotiation_1688 as bot_module
import app.services.watch_1688_reply_service as watch_module
from app.core.config import DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS, get_watch_1688_reply_interval_seconds
from app.db.models import Base, NegotiationTaskStatus
from app.db.repositories import (
    Watch1688LimitReachedError,
    can_enable_1688_watch,
    count_active_1688_watches_for_user,
    create_negotiation_task,
    disable_1688_reply_watch,
    enable_1688_reply_watch,
    get_max_active_1688_watch_per_user,
    get_negotiation_task,
    get_pending_1688_reply_suggestion,
    list_active_1688_reply_watches,
    mark_pending_1688_reply_sent,
    save_pending_1688_reply_suggestion,
    set_1688_auto_mode,
    set_1688_auto_pause,
)
from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.browser_profile_lock import is_1688_browser_profile_locked
from app.services.heavy_job_guard import ChromeHeavyJobGuard
from app.services.send_1688_reply_service import Send1688ReplyOutcome, Send1688ReplyService
from app.services.send_1688_guard_service import (
    SEND_1688_ALLOWED_BEFORE_SEND,
    SEND_1688_AUTO_DISABLED_BEFORE_SEND,
    SEND_1688_STOPPED_BEFORE_SEND,
    SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
    SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
    SEND_1688_WATCH_DISABLED_BEFORE_SEND,
    check_1688_send_allowed_before_send,
)
from app.services.auto_1688_safety_service import Auto1688SafetyService
from app.services.watch_1688_reply_service import (
    Watch1688CommandResult,
    Watch1688ReplyService,
)

BUYER_WATCH_LIMIT_MESSAGE = (
    "У тебя уже 3 активные заявки под слежением. "
    "Останови одну через /my или /stop <номер>, потом включи новую."
)


class FakeMessage:
    def __init__(self, text: str, user_id: int = 42) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username="watch_user")
        self.chat = SimpleNamespace(id=user_id)
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


@pytest.fixture(autouse=True)
def _watch_pushes_outside_quiet_hours(monkeypatch):
    """Deterministic suite: default every test to outside the quiet window.

    3a-1b quiet-hours tests re-patch _in_watch_quiet_hours explicitly.
    """
    monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)


class FakeCommandWatchService:
    interval_seconds = 30

    def __init__(self) -> None:
        self.enable_calls: list[dict[str, Any]] = []
        self.disable_calls: list[dict[str, int]] = []
        self.status_calls: list[int] = []
        self.status_watches: list[Any] = []

    async def enable_watch(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        notify_empty: int | None = None,
    ) -> Watch1688CommandResult:
        self.enable_calls.append(
            {
                "task_id": task_id,
                "telegram_user_id": telegram_user_id,
                "notify_empty": notify_empty,
            }
        )
        return Watch1688CommandResult(
            task_id=task_id,
            status="watch_enabled",
            watch=SimpleNamespace(task_id=task_id, notify_empty_every=notify_empty, consecutive_empty_checks=0),
        )

    async def disable_watch(self, *, task_id: int, telegram_user_id: int) -> Watch1688CommandResult:
        self.disable_calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id})
        return Watch1688CommandResult(task_id=task_id, status="watch_disabled")

    async def list_user_watches(self, *, telegram_user_id: int) -> list[Any]:
        self.status_calls.append(telegram_user_id)
        return self.status_watches


class LimitReachedCommandWatchService(FakeCommandWatchService):
    async def enable_watch(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        notify_empty: int | None = None,
    ) -> Watch1688CommandResult:
        self.enable_calls.append(
            {
                "task_id": task_id,
                "telegram_user_id": telegram_user_id,
                "notify_empty": notify_empty,
            }
        )
        return Watch1688CommandResult(
            task_id=task_id,
            status="watch_limit_reached",
            limit_decision=SimpleNamespace(active_count=3, max_allowed=3, status="watch_limit_reached"),
        )


class FakeCheckService:
    def __init__(
        self,
        outcomes: list[Check1688ReplyOutcome],
        *,
        events: list[str] | None = None,
    ) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []
        self.events = events

    async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
        self.calls.append(kwargs)
        if self.events is not None:
            self.events.append("check")
        if len(self.outcomes) > 1:
            return self.outcomes.pop(0)
        return self.outcomes[0]

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        if self.events is not None:
            self.events.append("cleanup")
        return True


class BlockingCheckService:
    def __init__(self, outcome: Check1688ReplyOutcome) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
        self.calls.append(kwargs)
        self.started.set()
        await self.release.wait()
        return self.outcome

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        return True


class FailingThenSuccessCheckService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []

    async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            raise RuntimeError("read-only check failed")
        return _no_new_reply()

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        return True


class DriverLifecycleCheckService:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []
        self.created_sessions: list[SimpleNamespace] = []
        self.closed_sessions: list[SimpleNamespace] = []
        self.reusable_session: SimpleNamespace | None = None
        self.active_session: SimpleNamespace | None = None
        self.kill_calls: list[str] = []

    async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
        self.calls.append(kwargs)
        close_after_check = bool(kwargs.get("close_browser_after_check", False))
        if close_after_check or self.reusable_session is None:
            session = SimpleNamespace(id=len(self.created_sessions) + 1, closed=False)
            self.created_sessions.append(session)
            if not close_after_check:
                self.reusable_session = session
        else:
            session = self.reusable_session
        assert session.closed is False
        self.active_session = session
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        if self.active_session is None:
            return False
        self.active_session.closed = True
        self.closed_sessions.append(self.active_session)
        if self.reusable_session is self.active_session:
            self.reusable_session = None
        self.active_session = None
        return True


class FakeAutoSafetyService:
    def __init__(self, *, safe: bool = True, reason: str = "safe clarification") -> None:
        self.safe = safe
        self.reason = reason
        self.calls: list[str | None] = []
        self.context_calls: list[dict[str, Any]] = []

    def evaluate_suggested_reply(self, suggested_reply: str | None, **context: Any) -> Any:
        self.calls.append(suggested_reply)
        self.context_calls.append(context)
        return SimpleNamespace(safe=self.safe, reason=self.reason)


class ExplodingAutoSafetyService:
    def evaluate_suggested_reply(self, suggested_reply: str | None, **context: Any) -> Any:
        raise AssertionError("auto safety must not run when auto mode is disabled")


class FakeAutoSendService:
    def __init__(self, outcome: Send1688ReplyOutcome, *, events: list[str] | None = None) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []
        self.events = events

    async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
        self.calls.append(kwargs)
        if self.events is not None:
            event = "send_verified" if self.outcome.sent is True and self.outcome.final_result == "sent" else "send_attempted"
            self.events.append(event)
        return self.outcome


class ExplodingAutoSendService:
    async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
        raise AssertionError("auto send must not be called")


class FakeNegotiationSummaryService:
    def __init__(self, *results: Any) -> None:
        self.results = list(results) or [_summary_result()]
        self.calls: list[dict[str, Any]] = []

    async def build_1688_summary(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


class FakePendingReplySender:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.result


class BlockingPendingReplySender:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.started.set()
        await self.release.wait()
        return self.result


class TimeoutPendingReplySender:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise TimeoutError("send timed out")


class FakeWatchStore:
    def __init__(self, watches: list[Any]) -> None:
        self.watches = watches
        self.mark_checked_calls: list[int] = []
        self.mark_empty_calls: list[int] = []
        self.mark_notified_calls: list[dict[str, Any]] = []
        self.reset_empty_calls: list[int] = []
        self.mark_error_calls: list[dict[str, Any]] = []
        self.clear_error_calls: list[int] = []

    async def list_watches(self, *, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
        if telegram_user_id is None:
            return list(self.watches)
        return [watch for watch in self.watches if watch.telegram_user_id == telegram_user_id]

    async def mark_checked(self, *, watch_id: int) -> None:
        self.mark_checked_calls.append(watch_id)

    async def mark_empty(self, *, watch_id: int) -> int:
        self.mark_empty_calls.append(watch_id)
        for watch in self.watches:
            if watch.id == watch_id:
                watch.consecutive_empty_checks = int(getattr(watch, "consecutive_empty_checks", 0) or 0) + 1
                watch.last_error_key = None
                return watch.consecutive_empty_checks
        return 0

    async def mark_notified(self, *, watch_id: int, supplier_message_hash: str) -> None:
        self.mark_notified_calls.append(
            {"watch_id": watch_id, "supplier_message_hash": supplier_message_hash}
        )
        for watch in self.watches:
            if watch.id == watch_id:
                watch.last_notified_supplier_message_hash = supplier_message_hash
                watch.consecutive_empty_checks = 0

    async def reset_empty(self, *, watch_id: int) -> None:
        self.reset_empty_calls.append(watch_id)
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
        self.clear_error_calls.append(watch_id)
        for watch in self.watches:
            if watch.id == watch_id:
                watch.last_error_key = None


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.messages.append({"chat_id": chat_id, "text": text, "kwargs": kwargs})


class FakePendingNotificationStore:
    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.next_id = 1
        self.deleted_ids: list[list[int]] = []

    async def queue_pending_notification(
        self,
        *,
        telegram_user_id: int,
        task_id: int,
        notification_hash: str | None,
        notification_text: str,
        notification_metadata_json: str | None = None,
    ) -> bool:
        hash_value = (notification_hash or "").strip()
        if hash_value and any(
            row.telegram_user_id == telegram_user_id
            and row.task_id == task_id
            and row.notification_hash == hash_value
            for row in self.rows
        ):
            return False
        self.rows.append(
            SimpleNamespace(
                id=self.next_id,
                telegram_user_id=telegram_user_id,
                task_id=task_id,
                notification_hash=hash_value or None,
                notification_text=notification_text,
                notification_metadata_json=notification_metadata_json,
            )
        )
        self.next_id += 1
        return True

    async def list_pending_notifications(
        self,
        *,
        telegram_user_id: int | None = None,
        limit: int = 1000,
    ) -> list[Any]:
        rows = self.rows
        if telegram_user_id is not None:
            rows = [row for row in rows if row.telegram_user_id == telegram_user_id]
        return list(rows)[:limit]

    async def delete_pending_notifications(self, *, ids: list[int]) -> int:
        self.deleted_ids.append(list(ids))
        self.rows[:] = [row for row in self.rows if row.id not in set(ids)]
        return len(ids)


def _watch(**overrides: Any) -> SimpleNamespace:
    values = {
        "id": 1,
        "task_id": 45,
        "telegram_user_id": 42,
        "last_notified_supplier_message_hash": None,
        "last_error_key": None,
        "notify_empty_every": None,
        "consecutive_empty_checks": 0,
        "last_checked_at": None,
        "task": SimpleNamespace(
            task_id=45,
            auto_1688_enabled=False,
            auto_1688_paused_reason=None,
            auto_1688_paused_at=None,
            last_negotiation_status=None,
            supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
            product_url="https://detail.1688.com/offer/789.html",
            supplier_url="https://detail.1688.com/offer/789.html",
        ),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _send_task(*, task_id: int = 45, telegram_user_id: int = 42) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        product_url="https://detail.1688.com/offer/789.html",
        supplier_url="https://detail.1688.com/offer/789.html",
        supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
    )


def _before_send_task(
    *,
    task_id: int = 45,
    telegram_user_id: int = 42,
    status: str = NegotiationTaskStatus.SENT.value,
    auto_1688_enabled: bool = True,
) -> SimpleNamespace:
    task = _send_task(task_id=task_id, telegram_user_id=telegram_user_id)
    task.status = status
    task.auto_1688_enabled = auto_1688_enabled
    return task


def _before_send_watch(
    *,
    task_id: int = 45,
    telegram_user_id: int = 42,
    enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(task_id=task_id, telegram_user_id=telegram_user_id, enabled=enabled)


async def _before_send_decision(
    *,
    task: Any | None = None,
    watch: Any | None = None,
    telegram_user_id: int = 42,
) -> Any:
    async def load_task(*, task_id: int) -> Any | None:
        assert task_id == 45
        return task

    async def load_watch(*, task_id: int, telegram_user_id: int) -> Any | None:
        assert task_id == 45
        assert telegram_user_id in {42, 99}
        return watch

    return await check_1688_send_allowed_before_send(
        task_id=45,
        telegram_user_id=telegram_user_id,
        task_loader=load_task,
        watch_loader=load_watch,
    )


def _pending_reply() -> dict[str, Any]:
    exact_hash = __import__("hashlib").sha256(b"approved saved draft").hexdigest()
    return {
        "task_id": 45,
        "suggested_reply_text": "approved saved draft",
        "draft_revision": 1,
        "draft_hash": exact_hash,
        "supplier_message_hash": "supplier-hash-1",
        "sent": False,
    }


def _send_success_result() -> SimpleNamespace:
    exact_hash = __import__("hashlib").sha256(b"approved saved draft").hexdigest()
    return SimpleNamespace(
        success=True,
        message_sent=True,
        supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
        inserted_text="approved saved draft",
        composer_text_after_insert="approved saved draft",
        send_clicked=True,
        send_verified_by="new_outgoing_contains_planned_message",
        exact_outgoing_message_text="approved saved draft",
        exact_outgoing_message_sha256=exact_hash,
        error=None,
    )


def _send_failure_result(error: str = "send_failed") -> SimpleNamespace:
    return SimpleNamespace(
        success=False,
        message_sent=False,
        error=error,
        final_result=error,
        send_verified_by="none",
        browser_profile_busy=error == "browser_profile_busy",
    )


def _manual_send_service(
    sender: Any,
    *,
    profile_lock_wait_seconds: float = 0,
) -> Send1688ReplyService:
    async def load_pending(*, task_id: int, telegram_user_id: int):
        return _send_task(task_id=task_id, telegram_user_id=telegram_user_id), _pending_reply()

    async def mark_sent(**kwargs: Any) -> dict[str, Any]:
        return {
            **_pending_reply(),
            "sent": True,
            "sent_at": kwargs["sent_at"].isoformat(),
            "outgoing_message_hash": kwargs["outgoing_message_hash"],
            "outgoing_message_text": kwargs["outgoing_message_text"],
        }

    async def auth_loader(_telegram_user_id: int) -> Any:
        return SimpleNamespace(
            auth_status="connected",
            production_uc_verified=True,
        )

    async def mode_loader(**kwargs: Any) -> Any:
        return SimpleNamespace(mode="manual")

    async def send_claim(**kwargs: Any) -> Any:
        return SimpleNamespace(claim_token="test-claim")

    async def claim_state(**kwargs: Any) -> bool:
        return True

    class ApprovedManualService(Send1688ReplyService):
        async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
            kwargs.setdefault("approval_token", "test-approval")
            kwargs.setdefault("approval_revision", 1)
            kwargs.setdefault("approval_draft_hash", _pending_reply()["draft_hash"])
            return await super().send_latest_pending_reply(**kwargs)

    return ApprovedManualService(
        pending_loader=load_pending,
        sender=sender,
        sent_marker=mark_sent,
        auth_loader=auth_loader,
        mode_loader=mode_loader,
        send_claim=send_claim,
        claim_releaser=claim_state,
        reconciliation_marker=claim_state,
        profile_lock_wait_seconds=profile_lock_wait_seconds,
    )


def _no_new_reply() -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(task_id=45, final_result="no_new_reply", offer_id="789", browser_started=True)


def _chat_not_loaded_current_contact_not_selected() -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=45,
        final_result="chat_not_loaded",
        supplier_name="SupplierX",
        offer_id="789",
        error="current_contact_not_selected",
        browser_started=True,
    )


def _reply_found(
    hash_value: str = "reply-hash-1",
    *,
    task_id: int = 45,
    suggested_reply: str = "please confirm shipping",
    suggested_reply_saved: bool = False,
    original_text: str = "price is 12",
) -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=task_id,
        final_result="reply_found",
        supplier_name="SupplierX",
        offer_id="789",
        original_text=original_text,
        translation_ru="Supplier says price is 12.",
        summary_ru="Supplier answered with price.",
        suggested_reply_zh=suggested_reply,
        newest_incoming_hash=hash_value,
        suggested_reply_saved=suggested_reply_saved,
        browser_started=True,
    )


def _summary_result(status: str = "needs_more_info", **overrides: Any) -> SimpleNamespace:
    canonical_status = {
        "ready_for_user_decision": "requirements_confirmed",
        "blocked_by_supplier": "needs_review",
        "needs_manual_review": "needs_review",
    }.get(status, "needs_clarification")
    values = {
        "task_id": 45,
        "status": status,
        "canonical_state_available": True,
        "canonical_negotiation_status": canonical_status,
        "canonical_conflicts": [],
        "known_facts": SimpleNamespace(
            requested_quantity="10 pcs",
            exact_unit_price=None,
            total_price=None,
            moq=None,
            direct_international_shipping_available=None,
            direct_international_shipping_refused=False,
            china_warehouse_forwarder_available=None,
            china_domestic_shipping_cost=None,
            kazakhstan_international_shipping_cost=None,
            shipping_method=None,
            shipping_time_dispatch_time=None,
            package_weight=None,
            package_dimensions=None,
            packaging_details=None,
            product_availability_stock=None,
            risk_notes=[],
        ),
        "missing_fields": SimpleNamespace(fields=["exact unit price"]),
        "recommended_next_step": "Ask supplier for the missing details.",
        "latest_pending_suggested_reply": {"suggested_reply_text": "please confirm shipping"},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _decision_summary(status: str) -> SimpleNamespace:
    return _summary_result(
        status,
        known_facts=SimpleNamespace(
            requested_quantity="10 pcs",
            exact_unit_price="12 RMB",
            total_price="120 RMB",
            moq="10 pcs",
            direct_international_shipping_available=False,
            direct_international_shipping_refused=status == "blocked_by_supplier",
            china_warehouse_forwarder_available=False if status == "blocked_by_supplier" else True,
            china_domestic_shipping_cost="8 RMB",
            kazakhstan_international_shipping_cost=None,
            shipping_method="China warehouse",
            shipping_time_dispatch_time="3 days",
            package_weight="2 kg",
            package_dimensions="30x20x10 cm",
            packaging_details="10 pcs per carton",
            product_availability_stock="in stock",
            risk_notes=["supplier may not support this shipping path"] if status == "blocked_by_supplier" else [],
        ),
        missing_fields=SimpleNamespace(fields=[] if status != "needs_manual_review" else ["manual decision"]),
        recommended_next_step="Review the saved price and logistics details before approving anything.",
        latest_pending_suggested_reply={"suggested_reply_text": "please confirm shipping"},
    )


def _browser_profile_busy() -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=45,
        final_result="browser_profile_busy",
        supplier_name="SupplierX",
        offer_id="789",
        error="profile_already_open",
    )


def _platform_wait_notice() -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=45,
        final_result="platform_wait_notice",
        supplier_name="SupplierX",
        offer_id="789",
        original_text="The platform says to wait for supplier response.",
        browser_started=True,
    )


def _check_call(
    *,
    task_id: int = 45,
    telegram_user_id: int = 42,
    close_browser_after_check: bool = False,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "telegram_user_id": telegram_user_id,
        "force_reanalyze": False,
        "visible_browser": True,
        "close_browser_after_check": close_browser_after_check,
    }


def _auto_send_call(
    *,
    task_id: int = 45,
    telegram_user_id: int = 42,
    close_browser_after_send: bool = False,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "telegram_user_id": telegram_user_id,
        "close_browser_after_send": close_browser_after_send,
        "is_auto_send": True,
        "from_watch_auto_path": True,
    }


async def _allow_before_send_guard(**kwargs: Any) -> Any:
    return SimpleNamespace(
        allowed=True,
        blocked=False,
        status=SEND_1688_ALLOWED_BEFORE_SEND,
        reason="send allowed before send",
    )


async def _create_watch_limit_task(session: Any, *, telegram_id: int, offer_id: int) -> Any:
    offer_id_text = str(offer_id)
    return await create_negotiation_task(
        telegram_id=telegram_id,
        product_url=f"https://detail.1688.com/offer/{offer_id_text}.html",
        supplier_url=f"https://detail.1688.com/offer/{offer_id_text}.html",
        conditions="ask price",
        sent_message_zh="hello",
        status=NegotiationTaskStatus.SENT,
        session=session,
    )


async def _watch_limit_session_maker(tmp_path: Any, name: str) -> tuple[Any, Any]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{name}.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, Session


def _service(
    check_service: Any,
    store: FakeWatchStore,
    *,
    auto_safety_service: Any | None = None,
    send_reply_service: Any | None = None,
    summary_service: Any | None = None,
    pause_auto_func: Any | None = None,
    disable_watch_func: Any | None = None,
    close_browser_after_check: bool = False,
    auto_send_ambiguous_followup: bool | None = None,
    pending_store: Any | None = None,
) -> Watch1688ReplyService:
    pending_store = pending_store or FakePendingNotificationStore()

    async def enable_missing(**kwargs: Any) -> None:
        return None

    async def disable_missing(**kwargs: Any) -> bool:
        return False

    return Watch1688ReplyService(
        check_service=check_service,
        interval_seconds=30,
        enable_watch_func=enable_missing,
        disable_watch_func=disable_watch_func or disable_missing,
        list_watches_func=store.list_watches,
        mark_checked_func=store.mark_checked,
        mark_empty_func=store.mark_empty,
        mark_notified_func=store.mark_notified,
        reset_empty_func=store.reset_empty,
        mark_error_func=store.mark_error,
        clear_error_func=store.clear_error,
        queue_pending_notification_func=pending_store.queue_pending_notification,
        list_pending_notifications_func=pending_store.list_pending_notifications,
        delete_pending_notifications_func=pending_store.delete_pending_notifications,
        auto_safety_service=auto_safety_service,
        send_reply_service=send_reply_service,
        summary_service=summary_service or FakeNegotiationSummaryService(),
        pause_auto_func=pause_auto_func,
        close_browser_after_check=close_browser_after_check,
        auto_send_ambiguous_followup=auto_send_ambiguous_followup,
    )


class FakeOwnerLog:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
        self.events.append(kwargs)


def test_start_shows_short_welcome_and_points_to_help(monkeypatch) -> None:
    async def run() -> None:
        import app.bot.handlers as handlers_module

        monkeypatch.setattr(handlers_module, "local_owner_log_service", FakeOwnerLog())

        message = FakeMessage("/start", user_id=42)
        await handlers_module.start_handler(message)

        text = message.answers[0][0]
        assert text == handlers_module.START_MESSAGE
        assert "Добро пожаловать!" in text
        assert "/help" in text

    asyncio.run(run())


def test_help_lists_main_1688_and_label_commands() -> None:
    async def run() -> None:
        import app.bot.handlers as handlers_module

        message = FakeMessage("/help", user_id=42)
        await handlers_module.help_handler(message)

        text = message.answers[0][0]
        assert text == handlers_module.HELP_MESSAGE
        assert "/new — создать новую 1688 задачу" in text
        assert "/check <id>" in text
        assert "/draft <id>" in text
        assert "/reply <id>" in text
        assert "/watch_1688_status" in text
        assert "/labels — инструкция по сортировке накладных" in text
        assert "/sort_labels 75x120" in text

    asyncio.run(run())


def test_new_without_args_shows_simple_buyer_help(monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setattr(bot_module, "local_owner_log_service", FakeOwnerLog())

        message = FakeMessage("/new", user_id=42)
        await bot_module.new_1688_request_handler(message)

        text = message.answers[0][0]
        assert "Отправь ссылку на товар 1688" in text
        assert "/new https://detail.1688.com/offer/123.html" in text
        assert "notify_empty" not in text
        assert "/negotiate_1688" not in text

    asyncio.run(run())


def test_new_with_link_routes_to_existing_flow_and_enables_buyer_defaults(monkeypatch) -> None:
    class FakeFirstMessageService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_first_message(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return SimpleNamespace(
                task_id=81,
                telegram_user_id=42,
                product_url=kwargs["product_url"],
                supplier_chat_url="https://air.1688.com/chat?offerId=123",
                sent_message_ru=kwargs["instruction"],
                sent_message_zh="请确认价格",
                status="sent",
                last_error=None,
                message_strategy="single_message",
                planner_warnings=[],
                duplicate_risk=False,
                duplicate_blocked=False,
                duration_seconds=1.2,
                user_data_dir="",
                profile_dir_lock_files=(),
                matching_profile_process_count=0,
                browser_profile_busy=False,
                browser_start_reason=None,
                primary_startup_error=None,
                fallback_startup_error=None,
                cleanup_attempted=False,
                cleanup_killed_process_count=0,
                cleanup_killed_process_ids=(),
            )

    async def run() -> None:
        service = FakeFirstMessageService()
        watch_service = FakeCommandWatchService()
        owner_log = FakeOwnerLog()
        auto_calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool) -> Any:
            auto_calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return SimpleNamespace(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "negotiation_first_message_service", service)
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", watch_service)
        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        if bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()

        message = FakeMessage(
            "/new https://detail.1688.com/offer/123.html Узнай цену за 20 шт, доставку и вес",
            user_id=42,
        )
        await bot_module.new_1688_request_handler(message)

        assert service.calls == [
            {
                "telegram_id": 42,
                "username": "watch_user",
                "product_url": "https://detail.1688.com/offer/123.html",
                "instruction": "Узнай цену за 20 шт, доставку и вес",
                "force": False,
            }
        ]
        assert watch_service.enable_calls == [{"task_id": 81, "telegram_user_id": 42, "notify_empty": None}]
        assert auto_calls == [{"task_id": 81, "telegram_user_id": 42, "enabled": True}]
        text = message.answers[0][0]
        assert "Заявка #81 создана." in text
        assert "Я написал поставщику" in text
        assert "Слежение: включено" in text
        assert "Автоответы: включены" in text
        assert "notify_empty" not in text
        assert "task_id" not in text.casefold()

    asyncio.run(run())


def test_new_with_link_auto_watch_respects_watch_limit(monkeypatch) -> None:
    class FakeFirstMessageService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_first_message(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return SimpleNamespace(
                task_id=81,
                telegram_user_id=42,
                product_url=kwargs["product_url"],
                supplier_chat_url="https://air.1688.com/chat?offerId=123",
                sent_message_ru=kwargs["instruction"],
                sent_message_zh="确认价格",
                status="sent",
                last_error=None,
                message_strategy="single_message",
                planner_warnings=[],
                duplicate_risk=False,
                duplicate_blocked=False,
                duration_seconds=1.2,
                user_data_dir="",
                profile_dir_lock_files=(),
                matching_profile_process_count=0,
                browser_profile_busy=False,
                browser_start_reason=None,
                primary_startup_error=None,
                fallback_startup_error=None,
                cleanup_attempted=False,
                cleanup_killed_process_count=0,
                cleanup_killed_process_ids=(),
            )

    async def run() -> None:
        service = FakeFirstMessageService()
        watch_service = LimitReachedCommandWatchService()
        owner_log = FakeOwnerLog()
        auto_calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool) -> Any:
            auto_calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return SimpleNamespace(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "negotiation_first_message_service", service)
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", watch_service)
        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        if bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()

        message = FakeMessage(
            "/new https://detail.1688.com/offer/123.html Узнай цену",
            user_id=42,
        )
        await bot_module.new_1688_request_handler(message)

        assert watch_service.enable_calls == [{"task_id": 81, "telegram_user_id": 42, "notify_empty": None}]
        assert auto_calls == [{"task_id": 81, "telegram_user_id": 42, "enabled": True}]
        text = message.answers[0][0]
        assert BUYER_WATCH_LIMIT_MESSAGE in text
        assert "Слежение: не включено" in text
        assert "MAX_ACTIVE_1688_WATCH_PER_USER" not in text
        assert "max_active" not in text.casefold()

    asyncio.run(run())


def test_watch_1688_handler_enables_watch_for_current_user(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch_1688 45", user_id=42)
        await bot_module.watch_1688_handler(message)

        assert fake_service.enable_calls == [{"task_id": 45, "telegram_user_id": 42, "notify_empty": None}]
        assert "слежение включено" in message.answers[0][0]
        assert "notify_empty" not in message.answers[0][0]
        assert "подтверждения не будет" in message.answers[0][0]

    asyncio.run(run())


def test_watch_1688_handler_respects_watch_limit(monkeypatch) -> None:
    async def run() -> None:
        fake_service = LimitReachedCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch_1688 45", user_id=42)
        await bot_module.watch_1688_handler(message)

        assert fake_service.enable_calls == [{"task_id": 45, "telegram_user_id": 42, "notify_empty": None}]
        text = message.answers[0][0]
        assert "лимит слежения" in text
        assert "активно 3 из 3" in text
        assert "MAX_ACTIVE_1688_WATCH_PER_USER" not in text

    asyncio.run(run())


def test_watch_1688_handler_rejects_notify_empty_param(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch_1688 45 notify_empty=3", user_id=42)
        await bot_module.watch_1688_handler(message)

        # 3a-1a: the notify_empty knob is retired — the command only takes a
        # task id, nothing is enabled, and the help shows the new format.
        assert fake_service.enable_calls == []
        assert "Формат: /watch_1688 <номер заявки>" in message.answers[0][0]

    asyncio.run(run())


def test_buyer_watch_alias_respects_watch_limit(monkeypatch) -> None:
    async def run() -> None:
        fake_service = LimitReachedCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch 45", user_id=42)
        await bot_module.buyer_watch_handler(message)

        assert fake_service.enable_calls == [{"task_id": 45, "telegram_user_id": 42, "notify_empty": None}]
        text = message.answers[0][0]
        assert text == BUYER_WATCH_LIMIT_MESSAGE
        assert "MAX_ACTIVE_1688_WATCH_PER_USER" not in text
        assert "max_active" not in text.casefold()
        assert "config" not in text.casefold()

    asyncio.run(run())


def test_buyer_watch_alias_enables_default_antispam_without_exposing_notify_empty(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch 45", user_id=42)
        await bot_module.buyer_watch_handler(message)

        assert fake_service.enable_calls == [{"task_id": 45, "telegram_user_id": 42, "notify_empty": None}]
        text = message.answers[0][0]
        assert "Слежение включено для заявки #45." in text
        assert "Пустыми проверками спамить не буду." in text
        assert "notify_empty" not in text
        assert "Check interval" not in text

    asyncio.run(run())


def test_watch_service_blocks_limit_reached_before_enable() -> None:
    async def run() -> None:
        can_calls: list[dict[str, Any]] = []

        async def fake_can_enable(*, telegram_user_id: int, task_id: int) -> Any:
            can_calls.append({"telegram_user_id": telegram_user_id, "task_id": task_id})
            return SimpleNamespace(
                allowed=False,
                active_count=3,
                max_allowed=3,
                status="watch_limit_reached",
            )

        async def exploding_enable(**kwargs: Any) -> Any:
            raise AssertionError("enable must not run after watch_limit_reached")

        service = Watch1688ReplyService(
            check_service=FakeCheckService([_no_new_reply()]),
            interval_seconds=30,
            can_enable_watch_func=fake_can_enable,
            enable_watch_func=exploding_enable,
        )

        result = await service.enable_watch(task_id=45, telegram_user_id=42, notify_empty=5)

        assert can_calls == [{"telegram_user_id": 42, "task_id": 45}]
        assert result.status == "watch_limit_reached"
        assert result.limit_decision.active_count == 3
        assert result.limit_decision.max_allowed == 3

    asyncio.run(run())


def test_watch_service_reenable_same_task_is_idempotent_at_limit() -> None:
    async def run() -> None:
        enable_calls: list[dict[str, Any]] = []

        async def fake_can_enable(*, telegram_user_id: int, task_id: int) -> Any:
            return SimpleNamespace(
                allowed=True,
                active_count=3,
                max_allowed=3,
                status="already_watched",
            )

        async def fake_enable(**kwargs: Any) -> Any:
            enable_calls.append(kwargs)
            return SimpleNamespace(task_id=kwargs["task_id"], notify_empty_every=kwargs["notify_empty_every"])

        service = Watch1688ReplyService(
            check_service=FakeCheckService([_no_new_reply()]),
            interval_seconds=30,
            can_enable_watch_func=fake_can_enable,
            enable_watch_func=fake_enable,
        )

        result = await service.enable_watch(task_id=45, telegram_user_id=42, notify_empty=5)

        assert enable_calls == [{"task_id": 45, "telegram_user_id": 42, "notify_empty_every": 5}]
        assert result.status == "already_watched"
        assert result.watch.task_id == 45

    asyncio.run(run())


def test_buyer_auto_alias_fails_closed_without_enabling_legacy_auto_mode(monkeypatch) -> None:
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool) -> Any:
            calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return SimpleNamespace(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)

        message = FakeMessage("/auto 45", user_id=42)
        await bot_module.buyer_auto_handler(message)

        assert calls == []
        text = message.answers[0][0]
        assert "/negotiation_mode" in text
        return
        assert "Автоответы включены для заявки #45." in text
        assert "безопасный уточняющий вопрос" in text
        assert "/negotiation_mode" in text

    asyncio.run(run())


def test_buyer_stop_alias_disables_watch_and_auto(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        auto_calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool) -> Any:
            auto_calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return SimpleNamespace(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)
        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)

        message = FakeMessage("/stop 45", user_id=42)
        await bot_module.buyer_stop_handler(message)

        assert fake_service.disable_calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert auto_calls == [{"task_id": 45, "telegram_user_id": 42, "enabled": False}]
        text = message.answers[0][0]
        assert "Остановил заявку #45." in text
        assert "отправлять автоответы" in text
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_stop_without_id_one_active_request_suggests_exact_command(monkeypatch) -> None:
    async def run() -> None:
        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return [SimpleNamespace(task_id=81)]

        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)

        message = FakeMessage("/stop", user_id=42)
        await bot_module.buyer_stop_handler(message)

        text = message.answers[0][0]
        assert text == "У тебя активна заявка #81. Чтобы остановить её, отправь /stop 81"
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_stop_without_id_multiple_active_requests_lists_choices(monkeypatch) -> None:
    async def run() -> None:
        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return [SimpleNamespace(task_id=81), SimpleNamespace(task_id=79)]

        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)

        message = FakeMessage("/stop", user_id=42)
        await bot_module.buyer_stop_handler(message)

        text = message.answers[0][0]
        assert "Какую заявку остановить?" in text
        assert "#81 — /stop 81" in text
        assert "#79 — /stop 79" in text
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_stop_without_id_no_active_requests_says_none(monkeypatch) -> None:
    async def run() -> None:
        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return []

        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)

        message = FakeMessage("/stop", user_id=42)
        await bot_module.buyer_stop_handler(message)

        text = message.answers[0][0]
        assert text == "Сейчас нет активных заявок под слежением."
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_my_shows_active_requests_first(monkeypatch) -> None:
    async def run() -> None:
        active_task = SimpleNamespace(
            task_id=81,
            status="sent",
            auto_1688_enabled=True,
            last_negotiation_status="waiting_supplier",
        )
        recent_task = SimpleNamespace(
            task_id=80,
            status="needs_review",
            auto_1688_enabled=False,
            last_negotiation_status=None,
        )

        async def fake_list_tasks(*, telegram_id: int, status_filter: str | None, limit: int) -> list[Any]:
            assert telegram_id == 42
            assert status_filter is None
            assert limit == 10
            return [recent_task, active_task]

        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return [SimpleNamespace(task_id=81, task=active_task)]

        async def fake_list_auto(*, telegram_user_id: int, limit: int) -> list[Any]:
            assert telegram_user_id == 42
            return [active_task]

        monkeypatch.setattr(bot_module, "list_negotiation_tasks_for_user", fake_list_tasks)
        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)
        monkeypatch.setattr(bot_module, "list_auto_1688_tasks_for_user", fake_list_auto)

        message = FakeMessage("/my", user_id=42)
        await bot_module.buyer_my_requests_handler(message)

        text = message.answers[0][0]
        assert "Ваши активные заявки:" in text
        assert "Недавние заявки:" in text
        assert text.index("#81 — ждём ответ поставщика") < text.index("#80 — нужно проверить вручную")
        assert "автоответы включены" in text
        assert "/stop 81" in text
        assert "task_id" not in text.casefold()
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_my_limits_visible_requests_and_says_older_hidden(monkeypatch) -> None:
    async def run() -> None:
        tasks = [
            SimpleNamespace(
                task_id=task_id,
                status="sent" if task_id % 2 else "needs_review",
                auto_1688_enabled=False,
                last_negotiation_status=None,
            )
            for task_id in range(90, 80, -1)
        ]

        async def fake_list_tasks(*, telegram_id: int, status_filter: str | None, limit: int) -> list[Any]:
            assert telegram_id == 42
            assert limit == 10
            return tasks

        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return []

        async def fake_list_auto(*, telegram_user_id: int, limit: int) -> list[Any]:
            assert telegram_user_id == 42
            return []

        monkeypatch.setattr(bot_module, "list_negotiation_tasks_for_user", fake_list_tasks)
        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)
        monkeypatch.setattr(bot_module, "list_auto_1688_tasks_for_user", fake_list_auto)

        message = FakeMessage("/my", user_id=42)
        await bot_module.buyer_my_requests_handler(message)

        text = message.answers[0][0]
        visible_request_lines = [line for line in text.splitlines() if line.startswith("#")]
        assert len(visible_request_lines) == 5
        assert "#90 —" in text
        assert "#86 —" in text
        assert "#85 —" not in text
        assert "Показано 5 из 10. Старые заявки скрыты, чтобы не засорять чат." in text
        assert "notify_empty" not in text

    asyncio.run(run())


def test_buyer_status_shows_watched_requests_in_buyer_language(monkeypatch) -> None:
    async def run() -> None:
        task = SimpleNamespace(
            task_id=81,
            status="sent",
            auto_1688_enabled=True,
            last_negotiation_status="waiting_supplier",
        )
        watch = _watch(
            task_id=81,
            task=task,
            last_checked_at=datetime(2026, 6, 25, 20, 52, tzinfo=timezone.utc),
        )

        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100) -> list[Any]:
            assert telegram_user_id == 42
            return [watch]

        async def fake_list_auto(*, telegram_user_id: int, limit: int) -> list[Any]:
            assert telegram_user_id == 42
            return [task]

        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)
        monkeypatch.setattr(bot_module, "list_auto_1688_tasks_for_user", fake_list_auto)

        message = FakeMessage("/status", user_id=42)
        await bot_module.buyer_status_handler(message)

        text = message.answers[0][0]
        assert "Сейчас я слежу за:" in text
        # 20:52 UTC renders as 01:52 in the server-local (Asia/Almaty) clock
        assert "#81 — ждём ответ поставщика, автоответы включены, последняя проверка: 01:52" in text
        assert "Действия: /my, /stop 81, /auto 81" in text
        assert "Пустыми проверками не спамлю." in text
        assert "notify_empty" not in text
        assert "watch interval" not in text.casefold()

    asyncio.run(run())


def test_unwatch_1688_handler_disables_watch_for_current_user(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/unwatch_1688 45", user_id=42)
        await bot_module.unwatch_1688_handler(message)

        assert fake_service.disable_calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert "слежение выключено" in message.answers[0][0]

    asyncio.run(run())


def test_unwatch_1688_does_not_clear_auto_pause_state(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/unwatch_pause.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789",
                conditions="ask shipping",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await set_1688_auto_mode(task_id=task.task_id, telegram_user_id=42, enabled=True, session=session)
            await set_1688_auto_pause(
                task_id=task.task_id,
                telegram_user_id=42,
                reason="summary.status=blocked_by_supplier",
                negotiation_status="blocked_by_supplier",
                session=session,
            )
            watch = await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            disabled = await disable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            stored_task = await get_negotiation_task(task_id=task.task_id, session=session)
            await session.commit()

        assert watch is not None
        assert disabled is True
        assert stored_task is not None
        assert stored_task.auto_1688_enabled is False
        assert stored_task.auto_1688_paused_reason == "summary.status=blocked_by_supplier"
        assert stored_task.last_negotiation_status == "blocked_by_supplier"
        assert stored_task.auto_1688_paused_at is not None
        await engine.dispose()

    asyncio.run(run())


def test_watch_1688_status_shows_current_user_watched_tasks(monkeypatch) -> None:
    async def run() -> None:
        fake_service = FakeCommandWatchService()
        fake_service.status_watches = [_watch(notify_empty_every=3, consecutive_empty_checks=2)]
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", fake_service)

        message = FakeMessage("/watch_1688_status", user_id=42)
        await bot_module.watch_1688_status_handler(message)

        assert fake_service.status_calls == [42]
        assert "Заявки под слежением:" in message.answers[0][0]
        assert "Заявка #45" in message.answers[0][0]
        assert "Товар 1688: 789" in message.answers[0][0]
        # 3a-1a: persisted notify_empty_every=3 renders as off — the knob is
        # inert, no watch ever pings on empty checks anymore.
        assert "notify_empty" not in message.answers[0][0]
        assert "notify_empty=3" not in message.answers[0][0]
        assert "Пустых проверок подряд: 2" in message.answers[0][0]

    asyncio.run(run())


def test_watch_repository_persists_enable_disable_and_rejects_other_user(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/watch.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                supplier_url="https://detail.1688.com/offer/123.html",
                conditions="ask price",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            other_user_watch = await enable_1688_reply_watch(
                task_id=task.task_id,
                telegram_user_id=99,
                session=session,
            )
            own_watch = await enable_1688_reply_watch(
                task_id=task.task_id,
                telegram_user_id=42,
                notify_empty_every=3,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            own_watches = await list_active_1688_reply_watches(telegram_user_id=42, session=session)
            other_watches = await list_active_1688_reply_watches(telegram_user_id=99, session=session)
            disabled = await disable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            await session.commit()

        async with Session() as session:
            after_disable = await list_active_1688_reply_watches(telegram_user_id=42, session=session)

        assert other_user_watch is None
        assert own_watch is not None
        assert len(own_watches) == 1
        assert own_watches[0].task_id == task.task_id
        assert own_watches[0].notify_empty_every == 3
        assert own_watches[0].consecutive_empty_checks == 0
        assert other_watches == []
        assert disabled is True
        assert after_disable == []
        await engine.dispose()

    asyncio.run(run())


def test_before_send_guard_allows_active_auto_enabled_watched_task() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(auto_1688_enabled=True),
            watch=_before_send_watch(enabled=True),
        )

        assert decision.allowed is True
        assert decision.blocked is False
        assert decision.status == SEND_1688_ALLOWED_BEFORE_SEND
        assert decision.reason == "send allowed before send"

    asyncio.run(run())


def test_before_send_guard_blocks_stopped_task_before_send() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(auto_1688_enabled=False),
            watch=_before_send_watch(enabled=False),
        )

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_STOPPED_BEFORE_SEND
        assert decision.reason == "task was stopped before send"

    asyncio.run(run())


def test_before_send_guard_blocks_auto_disabled_before_auto_send() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(auto_1688_enabled=False),
            watch=_before_send_watch(enabled=True),
        )

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_AUTO_DISABLED_BEFORE_SEND

    asyncio.run(run())


def test_before_send_guard_blocks_watch_disabled_for_watch_auto_path() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(auto_1688_enabled=True),
            watch=_before_send_watch(enabled=False),
        )

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_WATCH_DISABLED_BEFORE_SEND

    asyncio.run(run())


def test_before_send_guard_blocks_wrong_telegram_user_id() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(telegram_user_id=99, auto_1688_enabled=True),
            watch=_before_send_watch(enabled=True),
            telegram_user_id=42,
        )

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_TASK_NOT_FOUND_BEFORE_SEND

    asyncio.run(run())


def test_before_send_guard_blocks_missing_task() -> None:
    async def run() -> None:
        decision = await _before_send_decision(task=None, watch=_before_send_watch(enabled=True))

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_TASK_NOT_FOUND_BEFORE_SEND

    asyncio.run(run())


def test_before_send_guard_blocks_not_active_task() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(status=NegotiationTaskStatus.FAILED.value, auto_1688_enabled=True),
            watch=_before_send_watch(enabled=True),
        )

        assert decision.allowed is False
        assert decision.blocked is True
        assert decision.status == SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND

    asyncio.run(run())


def test_before_send_guard_decision_object_includes_status_and_reason() -> None:
    async def run() -> None:
        decision = await _before_send_decision(
            task=_before_send_task(status=NegotiationTaskStatus.FAILED.value, auto_1688_enabled=True),
            watch=_before_send_watch(enabled=True),
        )

        assert decision.to_dict() == {
            "allowed": False,
            "blocked": True,
            "status": SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
            "reason": "task is not active before send",
            "task_status": NegotiationTaskStatus.FAILED.value,
        }

    asyncio.run(run())


@pytest.mark.parametrize(
    ("auto_1688_enabled", "watch_enabled", "expected_status"),
    [
        (False, False, SEND_1688_STOPPED_BEFORE_SEND),
        (False, True, SEND_1688_AUTO_DISABLED_BEFORE_SEND),
        (True, False, SEND_1688_WATCH_DISABLED_BEFORE_SEND),
    ],
)
def _retired_test_send_service_auto_guard_blocks_before_browser_send_and_sent_marker(
    auto_1688_enabled: bool,
    watch_enabled: bool,
    expected_status: str,
) -> None:
    async def run() -> None:
        task = _before_send_task(auto_1688_enabled=auto_1688_enabled)
        watch = _before_send_watch(enabled=watch_enabled)
        sender = FakePendingReplySender(_send_success_result())
        sent_marker_calls: list[dict[str, Any]] = []
        guard_calls: list[dict[str, Any]] = []

        async def load_pending(*, task_id: int, telegram_user_id: int):
            return task, _pending_reply()

        async def mark_sent(**kwargs: Any) -> dict[str, Any]:
            sent_marker_calls.append(kwargs)
            return {"sent": True, **kwargs}

        async def before_send_guard(**kwargs: Any) -> Any:
            guard_calls.append(kwargs)

            async def load_task(*, task_id: int) -> Any:
                assert task_id == 45
                return task

            async def load_watch(*, task_id: int, telegram_user_id: int) -> Any:
                assert task_id == 45
                assert telegram_user_id == 42
                return watch

            return await check_1688_send_allowed_before_send(
                **kwargs,
                task_loader=load_task,
                watch_loader=load_watch,
            )

        service = Send1688ReplyService(
            pending_loader=load_pending,
            sender=sender,
            sent_marker=mark_sent,
            before_send_guard=before_send_guard,
            profile_lock_wait_seconds=0,
        )

        outcome = await service.send_latest_pending_reply(
            task_id=45,
            telegram_user_id=42,
            is_auto_send=True,
            from_watch_auto_path=True,
        )

        assert outcome.final_result == expected_status
        assert outcome.sent is False
        assert outcome.send_clicked is False
        assert sender.calls == []
        assert sent_marker_calls == []
        assert guard_calls == [
            {
                "task_id": 45,
                "telegram_user_id": 42,
                "is_auto_send": True,
                "from_watch_auto_path": True,
            }
        ]

    asyncio.run(run())


def _retired_test_send_service_auto_guard_allowed_continues_browser_send_and_marks_pending() -> None:
    async def run() -> None:
        task = _before_send_task(auto_1688_enabled=True)
        watch = _before_send_watch(enabled=True)
        sender = FakePendingReplySender(_send_success_result())
        sent_marker_calls: list[dict[str, Any]] = []

        async def load_pending(*, task_id: int, telegram_user_id: int):
            return task, _pending_reply()

        async def mark_sent(**kwargs: Any) -> dict[str, Any]:
            sent_marker_calls.append(kwargs)
            return {
                **_pending_reply(),
                "sent": True,
                "sent_at": kwargs["sent_at"].isoformat(),
                "outgoing_message_hash": kwargs["outgoing_message_hash"],
                "outgoing_message_text": kwargs["outgoing_message_text"],
            }

        async def before_send_guard(**kwargs: Any) -> Any:
            async def load_task(*, task_id: int) -> Any:
                assert task_id == 45
                return task

            async def load_watch(*, task_id: int, telegram_user_id: int) -> Any:
                assert task_id == 45
                assert telegram_user_id == 42
                return watch

            return await check_1688_send_allowed_before_send(
                **kwargs,
                task_loader=load_task,
                watch_loader=load_watch,
            )

        service = Send1688ReplyService(
            pending_loader=load_pending,
            sender=sender,
            sent_marker=mark_sent,
            before_send_guard=before_send_guard,
            profile_lock_wait_seconds=0,
        )

        outcome = await service.send_latest_pending_reply(
            task_id=45,
            telegram_user_id=42,
            is_auto_send=True,
            from_watch_auto_path=True,
        )

        assert outcome.final_result == "sent"
        assert outcome.sent is True
        assert sender.calls == [
            {
                "telegram_user_id": 42,
                "chat_url": task.supplier_chat_url,
                "message_text": "approved saved draft",
                "requested_offer_id": "789",
                "pending_reply_hash": outcome.pending_reply_hash,
                "close_browser_after_send": False,
            }
        ]
        assert len(sent_marker_calls) == 1

    asyncio.run(run())


def test_guard_blocked_send_result_formats_safe_user_message() -> None:
    outcome = Send1688ReplyOutcome(
        task_id=45,
        final_result=SEND_1688_STOPPED_BEFORE_SEND,
        error="task was stopped before send",
    )

    text = bot_module.format_send_1688_reply_result(outcome)

    assert "⏸ Отправка отменена — заявка уже остановлена или автоответы выключены." in text
    assert "заявка #45" in text
    assert "Ничего не отправлено." in text
    assert "причина: stopped_before_send" in text


def test_max_active_1688_watch_per_user_defaults_to_3(monkeypatch) -> None:
    monkeypatch.delenv("MAX_ACTIVE_1688_WATCH_PER_USER", raising=False)

    assert get_max_active_1688_watch_per_user() == 3


def test_max_active_1688_watch_per_user_env_override(monkeypatch) -> None:
    monkeypatch.setenv("MAX_ACTIVE_1688_WATCH_PER_USER", "2")

    assert get_max_active_1688_watch_per_user() == 2


def test_watch_1688_reply_interval_uses_env_override(monkeypatch) -> None:
    monkeypatch.setenv("WATCH_1688_REPLY_INTERVAL_SECONDS", "60")

    assert get_watch_1688_reply_interval_seconds() == 60
    assert Watch1688ReplyService(check_service=FakeCheckService([_no_new_reply()])).interval_seconds == 60


def test_watch_1688_reply_interval_defaults_when_env_missing(monkeypatch) -> None:
    monkeypatch.delenv("WATCH_1688_REPLY_INTERVAL_SECONDS", raising=False)

    assert get_watch_1688_reply_interval_seconds() == DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS


def test_watch_1688_reply_interval_defaults_when_env_invalid(monkeypatch) -> None:
    monkeypatch.setenv("WATCH_1688_REPLY_INTERVAL_SECONDS", "not-a-number")

    assert get_watch_1688_reply_interval_seconds() == DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS


def test_production_background_watcher_forces_bounded_browser_lifecycle() -> None:
    assert watch_module.watch_1688_reply_service.close_browser_after_check is True


def test_background_watcher_process_restart_waits_before_first_tick(monkeypatch) -> None:
    async def run() -> None:
        service = _service(FakeCheckService([_no_new_reply()]), FakeWatchStore([_watch()]))
        run_once_calls = 0
        sleep_calls: list[int] = []

        async def fake_run_once(*, bot: Any) -> None:
            nonlocal run_once_calls
            run_once_calls += 1

        async def stop_during_initial_delay(seconds: int) -> None:
            sleep_calls.append(seconds)
            raise asyncio.CancelledError

        monkeypatch.setattr(service, "run_once", fake_run_once)
        monkeypatch.setattr(watch_module.asyncio, "sleep", stop_during_initial_delay)

        for _ in range(2):
            with pytest.raises(asyncio.CancelledError):
                await service.run_forever(bot=FakeBot())

        assert run_once_calls == 0
        assert sleep_calls == [30, 30]

    asyncio.run(run())


def test_background_watcher_failed_browser_start_waits_and_next_tick_runs(monkeypatch, caplog) -> None:
    async def run() -> None:
        caplog.set_level(logging.WARNING, logger="app.services.watch_1688_reply_service")
        service = _service(FakeCheckService([_no_new_reply()]), FakeWatchStore([_watch()]))
        run_once_calls = 0
        sleep_calls: list[int] = []

        async def fail_then_succeed(*, bot: Any) -> None:
            nonlocal run_once_calls
            run_once_calls += 1
            if run_once_calls == 1:
                raise RuntimeError("browser_start_failed")
            if run_once_calls > 2:
                raise AssertionError("watch tick ran without another interval")

        async def bounded_sleep(seconds: int) -> None:
            sleep_calls.append(seconds)
            if len(sleep_calls) == 3:
                raise asyncio.CancelledError

        monkeypatch.setattr(service, "run_once", fail_then_succeed)
        monkeypatch.setattr(watch_module.asyncio, "sleep", bounded_sleep)

        with pytest.raises(asyncio.CancelledError):
            await service.run_forever(bot=FakeBot())

        assert run_once_calls == 2
        assert sleep_calls == [30, 30, 30]
        assert "watch_1688_reply_loop_failed error=browser_start_failed" in caplog.text

    asyncio.run(run())


def test_count_active_1688_watches_returns_zero_for_user_without_active_watches(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_zero")
        async with Session() as session:
            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)

        assert count == 0
        await engine.dispose()

    asyncio.run(run())


def test_count_active_1688_watches_ignores_disabled_watches(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_disabled")
        async with Session() as session:
            task = await _create_watch_limit_task(session, telegram_id=42, offer_id=101)
            await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            await disable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert count == 0
        await engine.dispose()

    asyncio.run(run())


def test_count_active_1688_watches_ignores_other_users_watches(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_other_user")
        async with Session() as session:
            task = await _create_watch_limit_task(session, telegram_id=99, offer_id=102)
            await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=99, session=session)
            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert count == 0
        await engine.dispose()

    asyncio.run(run())


def test_can_enable_1688_watch_allows_below_limit(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_below")
        async with Session() as session:
            task = await _create_watch_limit_task(session, telegram_id=42, offer_id=103)
            next_task = await _create_watch_limit_task(session, telegram_id=42, offer_id=104)
            await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            decision = await can_enable_1688_watch(
                telegram_user_id=42,
                task_id=next_task.task_id,
                max_allowed=3,
                session=session,
            )
            await session.commit()

        assert decision.allowed is True
        assert decision.active_count == 1
        assert decision.max_allowed == 3
        assert decision.status == "allowed"
        await engine.dispose()

    asyncio.run(run())


def test_can_enable_1688_watch_allows_two_of_three(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_two_of_three")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (105, 106, 107)
            ]
            for task in tasks[:2]:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            decision = await can_enable_1688_watch(
                telegram_user_id=42,
                task_id=tasks[2].task_id,
                max_allowed=3,
                session=session,
            )
            await session.commit()

        assert decision.allowed is True
        assert decision.active_count == 2
        assert decision.max_allowed == 3
        assert decision.status == "allowed"
        await engine.dispose()

    asyncio.run(run())


def test_can_enable_1688_watch_blocks_three_of_three(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_three_of_three")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (108, 109, 110, 111)
            ]
            for task in tasks[:3]:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            decision = await can_enable_1688_watch(
                telegram_user_id=42,
                task_id=tasks[3].task_id,
                max_allowed=3,
                session=session,
            )
            await session.commit()

        assert decision.allowed is False
        assert decision.active_count == 3
        assert decision.max_allowed == 3
        assert decision.status == "watch_limit_reached"
        await engine.dispose()

    asyncio.run(run())


def test_can_enable_1688_watch_allows_idempotent_reenable_current_task_at_limit(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_idempotent")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (112, 113, 114)
            ]
            for task in tasks:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            decision = await can_enable_1688_watch(
                telegram_user_id=42,
                task_id=tasks[0].task_id,
                max_allowed=3,
                session=session,
            )
            await session.commit()

        assert decision.allowed is True
        assert decision.active_count == 3
        assert decision.max_allowed == 3
        assert decision.status == "already_watched"
        await engine.dispose()

    asyncio.run(run())


def test_enable_1688_reply_watch_blocks_fourth_active_watch(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_enable_fourth")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (115, 116, 117, 118)
            ]
            for task in tasks[:3]:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)

            with pytest.raises(Watch1688LimitReachedError) as exc_info:
                await enable_1688_reply_watch(task_id=tasks[3].task_id, telegram_user_id=42, session=session)

            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert exc_info.value.decision.status == "watch_limit_reached"
        assert exc_info.value.decision.active_count == 3
        assert exc_info.value.decision.max_allowed == 3
        assert count == 3
        await engine.dispose()

    asyncio.run(run())


def test_enable_1688_reply_watch_allows_new_watch_after_disabled_watch(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_after_disable")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (119, 120, 121, 122)
            ]
            for task in tasks[:3]:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)
            await disable_1688_reply_watch(task_id=tasks[0].task_id, telegram_user_id=42, session=session)

            watch = await enable_1688_reply_watch(task_id=tasks[3].task_id, telegram_user_id=42, session=session)
            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert watch is not None
        assert watch.task_id == tasks[3].task_id
        assert count == 3
        await engine.dispose()

    asyncio.run(run())


def test_enable_1688_reply_watch_limits_are_independent_per_user(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_per_user")
        async with Session() as session:
            user_a_tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (123, 124, 125)
            ]
            user_b_task = await _create_watch_limit_task(session, telegram_id=99, offer_id=126)
            for task in user_a_tasks:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)

            user_b_watch = await enable_1688_reply_watch(
                task_id=user_b_task.task_id,
                telegram_user_id=99,
                session=session,
            )
            user_a_count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            user_b_count = await count_active_1688_watches_for_user(telegram_user_id=99, session=session)
            await session.commit()

        assert user_b_watch is not None
        assert user_a_count == 3
        assert user_b_count == 1
        await engine.dispose()

    asyncio.run(run())


def test_enable_1688_reply_watch_reenable_same_task_is_not_blocked_at_limit(tmp_path) -> None:
    async def run() -> None:
        engine, Session = await _watch_limit_session_maker(tmp_path, "watch_limit_enable_idempotent")
        async with Session() as session:
            tasks = [
                await _create_watch_limit_task(session, telegram_id=42, offer_id=offer_id)
                for offer_id in (127, 128, 129)
            ]
            for task in tasks:
                await enable_1688_reply_watch(task_id=task.task_id, telegram_user_id=42, session=session)

            watch = await enable_1688_reply_watch(
                task_id=tasks[0].task_id,
                telegram_user_id=42,
                notify_empty_every=2,
                session=session,
            )
            count = await count_active_1688_watches_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert watch is not None
        assert watch.task_id == tasks[0].task_id
        assert watch.notify_empty_every == 2
        assert count == 3
        await engine.dispose()

    asyncio.run(run())


def test_background_watcher_calls_check_service_for_watched_tasks(monkeypatch, caplog) -> None:
    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.heavy_job_guard")
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        service = _service(checker, store)

        result = await service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert checker.calls == [_check_call()]
        assert "heavy_job_chrome_acquired chrome_job_type=watch_1688_reply task_id=45 user_id=42" in caplog.text
        assert "heavy_job_chrome_released chrome_job_type=watch_1688_reply task_id=45 user_id=42" in caplog.text

    asyncio.run(run())


def test_background_watcher_never_sends_still_waiting_even_with_persisted_notify_empty() -> None:
    async def run() -> None:
        # 3a-1a regression: a watch row enabled before the still_waiting
        # retirement (notify_empty_every=5, counter already past the old
        # threshold) must stay silent on empty checks — the battle spam
        # (tasks 1/2, ~12 pings overnight) must never come back.
        store = FakeWatchStore([_watch(notify_empty_every=5, consecutive_empty_checks=10)])
        checker = FakeCheckService([_no_new_reply()])
        service = _service(checker, store)
        bot = FakeBot()

        result = await service.run_once(bot=bot)

        assert result.checked_count == 1
        assert result.empty_notification_count == 0
        assert bot.messages == []
        assert store.mark_empty_calls == [1]

    asyncio.run(run())


def test_background_watcher_stop_prevents_later_watch_ticks() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])

        async def disable_watch(*, task_id: int, telegram_user_id: int) -> bool:
            assert task_id == 45
            assert telegram_user_id == 42
            store.watches.clear()
            return True

        service = _service(
            checker,
            store,
            disable_watch_func=disable_watch,
            close_browser_after_check=True,
        )

        first = await service.run_once(bot=FakeBot())
        stopped = await service.disable_watch(task_id=45, telegram_user_id=42)
        second = await service.run_once(bot=FakeBot())

        assert first.checked_count == 1
        assert stopped.status == "watch_disabled"
        assert second.checked_count == 0
        assert checker.calls == [_check_call(close_browser_after_check=True)]
        assert checker.close_calls == [42]

    asyncio.run(run())


def test_background_watcher_releases_heavy_job_after_check_failure(monkeypatch) -> None:
    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)
        service = _service(
            FailingThenSuccessCheckService(),
            FakeWatchStore([_watch()]),
            close_browser_after_check=True,
        )

        result = await service.run_once(bot=FakeBot())
        probe = await guard.try_acquire(chrome_job_type="probe_after_failure", task_id=99, user_id=7)

        assert result.failed_count == 1
        assert probe is not None
        probe.release()

    asyncio.run(run())


def test_background_watcher_releases_heavy_job_when_profile_lock_acquire_fails(monkeypatch) -> None:
    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)

        async def fail_profile_lock(**kwargs: Any) -> None:
            raise RuntimeError("profile_lock_failed")

        monkeypatch.setattr(watch_module, "acquire_1688_browser_profile_lock", fail_profile_lock)
        service = _service(FakeCheckService([_no_new_reply()]), FakeWatchStore([_watch()]))

        with pytest.raises(RuntimeError, match="profile_lock_failed"):
            await service.run_once(bot=FakeBot())

        probe = await guard.try_acquire(chrome_job_type="probe_after_lock_failure", task_id=99, user_id=7)
        assert probe is not None
        probe.release()

    asyncio.run(run())


def test_background_watcher_releases_heavy_job_when_cleanup_fails(monkeypatch) -> None:
    class CleanupFailingCheckService(FakeCheckService):
        async def close_browser(self, *, telegram_user_id: int) -> bool:
            self.close_calls.append(telegram_user_id)
            raise RuntimeError("cleanup_failed")

    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)
        checker = CleanupFailingCheckService([_no_new_reply()])
        service = _service(checker, FakeWatchStore([_watch()]), close_browser_after_check=True)

        result = await service.run_once(bot=FakeBot())
        probe = await guard.try_acquire(chrome_job_type="probe_after_cleanup_failure", task_id=99, user_id=7)

        assert result.checked_count == 1
        assert checker.close_calls == [42]
        assert probe is not None
        probe.release()

    asyncio.run(run())


def test_background_watcher_cancellation_cleans_owned_session_and_releases_heavy_job(monkeypatch) -> None:
    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)
        checker = DriverLifecycleCheckService([asyncio.CancelledError()])
        service = _service(checker, FakeWatchStore([_watch()]), close_browser_after_check=True)

        with pytest.raises(asyncio.CancelledError):
            await service.run_once(bot=FakeBot())

        probe = await guard.try_acquire(chrome_job_type="probe_after_cancellation", task_id=99, user_id=7)
        assert checker.active_session is None
        assert checker.reusable_session is None
        assert checker.created_sessions[0].closed is True
        assert probe is not None
        probe.release()

    asyncio.run(run())


def test_background_watcher_overlapping_tick_skips_same_user_profile_silently() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = BlockingCheckService(_no_new_reply())
        bot = FakeBot()
        service = _service(checker, store)

        first_task = asyncio.create_task(service.run_once(bot=bot))
        await asyncio.wait_for(checker.started.wait(), timeout=1)

        second = await service.run_once(bot=bot)

        assert second.checked_count == 0
        assert second.skipped_count == 1
        assert second.notification_count == 0
        assert second.error_notification_count == 0
        assert bot.messages == []
        assert store.watches[0].consecutive_empty_checks == 0
        assert checker.calls == [_check_call()]

        checker.release.set()
        first = await first_task

        assert first.checked_count == 1
        assert first.skipped_count == 0
        assert store.mark_empty_calls == [1]
        assert store.watches[0].consecutive_empty_checks == 1

    asyncio.run(run())


def test_background_watcher_skips_when_chrome_guard_is_busy_without_notification(monkeypatch, caplog) -> None:
    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.heavy_job_guard")
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(watch_module, "chrome_heavy_job_guard", guard)
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        bot = FakeBot()
        service = _service(checker, store)
        held_lease = await guard.try_acquire(
            chrome_job_type="test_existing_1688_job",
            task_id=99,
            user_id=7,
        )
        assert held_lease is not None

        try:
            result = await service.run_once(bot=bot)

            assert result.checked_count == 0
            assert result.skipped_count == 1
            assert result.notification_count == 0
            assert result.empty_notification_count == 0
            assert result.error_notification_count == 0
            assert checker.calls == []
            assert checker.close_calls == []
            assert bot.messages == []
            assert store.mark_empty_calls == []
            assert store.mark_error_calls == []
            assert (
                "heavy_job_chrome_busy chrome_job_type=watch_1688_reply task_id=45 user_id=42"
                in caplog.text
            )
        finally:
            held_lease.release()

    asyncio.run(run())


def test_watch_profile_lock_blocks_manual_send_without_starting_browser() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = BlockingCheckService(_no_new_reply())
        bot = FakeBot()
        watch_service = _service(checker, store)

        watch_task = asyncio.create_task(watch_service.run_once(bot=bot))
        await asyncio.wait_for(checker.started.wait(), timeout=1)

        sender = FakePendingReplySender(_send_success_result())
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)
        outcome = await manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)
        text = bot_module.format_send_1688_reply_result(outcome)

        assert outcome.final_result == "browser_profile_busy"
        assert outcome.error == "profile_lock_busy"
        assert outcome.browser_profile_busy is True
        assert sender.calls == []
        assert "Бот сейчас проверяет этого поставщика." in text
        assert "Подожди минуту и повтори." in text

        checker.release.set()
        await watch_task

    asyncio.run(run())


def test_manual_send_profile_lock_makes_watch_tick_skip_same_profile() -> None:
    async def run() -> None:
        sender = BlockingPendingReplySender(_send_success_result())
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)
        manual_task = asyncio.create_task(
            manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)
        )
        await asyncio.wait_for(sender.started.wait(), timeout=1)

        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        watch_service = _service(checker, store)

        result = await watch_service.run_once(bot=FakeBot())

        assert result.checked_count == 0
        assert result.skipped_count == 1
        assert checker.calls == []
        assert store.mark_empty_calls == []

        sender.release.set()
        outcome = await manual_task
        assert outcome.final_result == "sent"

    asyncio.run(run())


def test_profile_lock_allows_different_users_to_run_independently() -> None:
    async def run() -> None:
        sender = BlockingPendingReplySender(_send_success_result())
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)
        manual_task = asyncio.create_task(
            manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)
        )
        await asyncio.wait_for(sender.started.wait(), timeout=1)

        store = FakeWatchStore([_watch(telegram_user_id=43)])
        checker = FakeCheckService([_no_new_reply()])
        watch_service = _service(checker, store)

        result = await watch_service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert result.skipped_count == 0
        assert checker.calls == [_check_call(telegram_user_id=43)]

        sender.release.set()
        outcome = await manual_task
        assert outcome.final_result == "sent"

    asyncio.run(run())


def test_profile_lock_released_after_successful_watch() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        watch_service = _service(checker, store)

        result = await watch_service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert is_1688_browser_profile_locked(telegram_user_id=42) is False

        sender = FakePendingReplySender(_send_success_result())
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)
        outcome = await manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "sent"
        assert len(sender.calls) == 1

    asyncio.run(run())


def test_profile_lock_released_after_send_failure() -> None:
    async def run() -> None:
        sender = FakePendingReplySender(_send_failure_result("send_failed"))
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)

        outcome = await manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "send_failed"
        assert is_1688_browser_profile_locked(telegram_user_id=42) is False

        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        watch_service = _service(checker, store)
        result = await watch_service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert checker.calls == [_check_call()]

    asyncio.run(run())


def test_profile_lock_released_after_send_timeout_exception() -> None:
    async def run() -> None:
        sender = TimeoutPendingReplySender()
        manual_service = _manual_send_service(sender, profile_lock_wait_seconds=0)

        with pytest.raises(TimeoutError):
            await manual_service.send_latest_pending_reply(task_id=45, telegram_user_id=42)

        assert is_1688_browser_profile_locked(telegram_user_id=42) is False

        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        watch_service = _service(checker, store)
        result = await watch_service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert checker.calls == [_check_call()]

    asyncio.run(run())


def test_background_watcher_no_new_reply_sends_no_telegram_notification() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        bot = FakeBot()
        service = _service(checker, store)

        result = await service.run_once(bot=bot)

        assert result.notification_count == 0
        assert bot.messages == []
        assert store.mark_empty_calls == [1]
        assert store.watches[0].consecutive_empty_checks == 1

    asyncio.run(run())


def test_background_watcher_no_contact_selected_transient_does_not_send_no_new_reply_text() -> None:
    async def run() -> None:
        # 2C failure throttling: the first failure of an episode is
        # journal-only; the push goes out on the second consecutive failure
        # and stays silent for the rest of the episode until a successful
        # check resets the streak.
        store = FakeWatchStore([_watch(notify_empty_every=1)])
        checker = FakeCheckService(
            [
                _chat_not_loaded_current_contact_not_selected(),
                _chat_not_loaded_current_contact_not_selected(),
            ]
        )
        bot = FakeBot()
        service = _service(checker, store)

        first = await service.run_once(bot=bot)

        assert first.empty_notification_count == 0
        assert first.error_notification_count == 0
        assert bot.messages == []
        assert store.mark_empty_calls == []
        assert store.mark_error_calls == [
            {"watch_id": 1, "error_key": "chat_not_loaded:current_contact_not_selected|f1"}
        ]
        assert store.watches[0].consecutive_empty_checks == 0

        second = await service.run_once(bot=bot)

        assert second.empty_notification_count == 0
        assert second.error_notification_count == 1
        assert store.mark_error_calls[-1] == {
            "watch_id": 1,
            "error_key": "chat_not_loaded:current_contact_not_selected|p2",
        }
        assert store.watches[0].consecutive_empty_checks == 0
        assert len(bot.messages) == 1
        text = bot.messages[0]["text"]
        assert "Не получилось: не смог проверить чат поставщика в этот раз." in text
        assert "причина: current_contact_not_selected" in text
        assert "No new supplier reply yet" not in text
        assert "Ничего не отправлено — попробую снова при следующей проверке." in text

    asyncio.run(run())


def test_background_watcher_close_after_check_no_new_reply_attempts_cleanup(caplog) -> None:
    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.watch_1688_reply_service")
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        bot = FakeBot()
        service = _service(checker, store, close_browser_after_check=True)

        result = await service.run_once(bot=bot)

        assert result.notification_count == 0
        assert bot.messages == []
        assert checker.calls == [_check_call(close_browser_after_check=True)]
        assert checker.close_calls == [42]
        assert store.mark_empty_calls == [1]
        assert store.watches[0].consecutive_empty_checks == 1
        assert "watch_close_browser_after_check=true" in caplog.text
        assert "watch_browser_cleanup_attempted=true" in caplog.text
        assert "watch_browser_cleanup_success=true" in caplog.text
        assert "watch_next_tick_will_reopen_browser=true" in caplog.text
        assert "watch_browser_created_for_check=true" in caplog.text
        assert "watch_shared_driver_reuse_disabled=true" in caplog.text

    asyncio.run(run())


def test_background_watcher_close_after_check_two_ticks_open_fresh_driver_sessions() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = DriverLifecycleCheckService([_no_new_reply(), _no_new_reply()])
        service = _service(checker, store, close_browser_after_check=True)

        first = await service.run_once(bot=FakeBot())
        second = await service.run_once(bot=FakeBot())

        assert first.checked_count == 1
        assert second.checked_count == 1
        assert checker.calls == [
            _check_call(close_browser_after_check=True),
            _check_call(close_browser_after_check=True),
        ]
        assert [session.id for session in checker.created_sessions] == [1, 2]
        assert checker.created_sessions[0] is not checker.created_sessions[1]
        assert checker.created_sessions[0].closed is True
        assert checker.created_sessions[1].closed is True
        assert checker.closed_sessions == checker.created_sessions
        assert checker.close_calls == [42, 42]
        assert checker.reusable_session is None
        assert checker.active_session is None
        assert checker.kill_calls == []

    asyncio.run(run())


def test_background_watcher_failed_owned_session_is_cleared_and_next_tick_reopens() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = DriverLifecycleCheckService([RuntimeError("browser_start_failed"), _no_new_reply()])
        service = _service(checker, store, close_browser_after_check=True)

        failed = await service.run_once(bot=FakeBot())

        assert failed.failed_count == 1
        assert checker.active_session is None
        assert checker.reusable_session is None
        assert [session.id for session in checker.created_sessions] == [1]
        assert checker.created_sessions[0].closed is True

        recovered = await service.run_once(bot=FakeBot())

        assert recovered.checked_count == 1
        assert recovered.failed_count == 0
        assert [session.id for session in checker.created_sessions] == [1, 2]
        assert checker.created_sessions[1] is not checker.created_sessions[0]
        assert checker.created_sessions[1].closed is True
        assert checker.closed_sessions == checker.created_sessions
        assert checker.active_session is None
        assert checker.reusable_session is None

    asyncio.run(run())


def test_background_watcher_platform_wait_notice_cleanup_without_supplier_message() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService([_platform_wait_notice()])
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            close_browser_after_check=True,
            auto_send_ambiguous_followup=True,
        )

        result = await service.run_once(bot=bot)

        assert result.checked_count == 1
        assert result.notification_count == 0
        assert result.auto_sent_count == 0
        assert bot.messages == []
        assert checker.calls == [_check_call(close_browser_after_check=True)]
        assert checker.close_calls == [42]
        assert store.mark_checked_calls == [1]

    asyncio.run(run())


def _retired_test_background_watcher_auto_send_happens_before_close_after_check_cleanup() -> None:
    async def run() -> None:
        events: list[str] = []
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)], events=events)
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message="please confirm shipping",
                pending_reply_text="please confirm shipping",
                outgoing_message_text="please confirm shipping",
                outgoing_message_hash="outgoing-hash-1",
            ),
            events=events,
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=FakeAutoSafetyService(safe=True),
            send_reply_service=sender,
            close_browser_after_check=True,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert checker.calls == [_check_call(close_browser_after_check=True)]
        assert sender.calls == [_auto_send_call(close_browser_after_send=True)]
        assert checker.close_calls == [42]
        assert events == ["check", "send_verified", "cleanup"]

    asyncio.run(run())


def _retired_test_background_watcher_guard_blocks_in_flight_stop_before_browser_send() -> None:
    async def run() -> None:
        task = _before_send_task(auto_1688_enabled=True)
        watch = _watch(task=task, enabled=True)
        sender = FakePendingReplySender(_send_success_result())
        sent_marker_calls: list[dict[str, Any]] = []
        guard_calls: list[dict[str, Any]] = []

        async def load_pending(*, task_id: int, telegram_user_id: int):
            return task, _pending_reply()

        async def mark_sent(**kwargs: Any) -> dict[str, Any]:
            sent_marker_calls.append(kwargs)
            return {"sent": True, **kwargs}

        async def before_send_guard(**kwargs: Any) -> Any:
            guard_calls.append(kwargs)

            async def load_task(*, task_id: int) -> Any:
                assert task_id == 45
                return task

            async def load_watch(*, task_id: int, telegram_user_id: int) -> Any:
                assert task_id == 45
                assert telegram_user_id == 42
                return watch

            return await check_1688_send_allowed_before_send(
                **kwargs,
                task_loader=load_task,
                watch_loader=load_watch,
            )

        class StopBeforeSendSafetyService:
            def evaluate_suggested_reply(self, suggested_reply: str | None, **context: Any) -> Any:
                task.auto_1688_enabled = False
                watch.enabled = False
                return SimpleNamespace(safe=True, reason="safe clarification")

        send_service = Send1688ReplyService(
            pending_loader=load_pending,
            sender=sender,
            sent_marker=mark_sent,
            before_send_guard=before_send_guard,
            profile_lock_wait_seconds=0,
        )
        bot = FakeBot()
        service = _service(
            FakeCheckService([_reply_found(suggested_reply_saved=True)]),
            FakeWatchStore([watch]),
            auto_safety_service=StopBeforeSendSafetyService(),
            send_reply_service=send_service,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert sender.calls == []
        assert sent_marker_calls == []
        assert guard_calls == [
            {
                "task_id": 45,
                "telegram_user_id": 42,
                "is_auto_send": True,
                "from_watch_auto_path": True,
            }
        ]
        text = bot.messages[0]["text"]
        assert "Ничего не отправлено" in text
        assert "Status: auto_sent" not in text
        assert "заявка уже остановлена или автоответы выключены." in text

    asyncio.run(run())


def _retired_test_background_watcher_auto_send_reuses_held_profile_lock() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [_reply_found("state-unavailable", suggested_reply="STALE_DRAFT_SHOULD_NOT_APPEAR", suggested_reply_saved=True)]
        )
        sender = FakePendingReplySender(_send_success_result())
        send_service = _manual_send_service(sender, profile_lock_wait_seconds=0)
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=FakeAutoSafetyService(safe=True),
            send_reply_service=send_service,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert sender.calls == [
            {
                "telegram_user_id": 42,
                "chat_url": "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                "message_text": "approved saved draft",
                "requested_offer_id": "789",
                "pending_reply_hash": sender.calls[0]["pending_reply_hash"],
                "close_browser_after_send": False,
            }
        ]
        assert is_1688_browser_profile_locked(telegram_user_id=42) is False

    asyncio.run(run())


def test_background_watcher_check_error_still_attempts_close_after_check_cleanup() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FailingThenSuccessCheckService()
        bot = FakeBot()
        service = _service(checker, store, close_browser_after_check=True)

        result = await service.run_once(bot=bot)

        assert result.failed_count == 1
        assert result.checked_count == 1
        assert result.skipped_count == 0
        assert bot.messages == []
        assert checker.calls == [_check_call(close_browser_after_check=True)]
        assert checker.close_calls == [42]
        assert store.mark_empty_calls == []
        assert is_1688_browser_profile_locked(telegram_user_id=42) is False

        second = await service.run_once(bot=bot)

        assert second.checked_count == 1
        assert second.skipped_count == 0
        assert checker.calls == [
            _check_call(close_browser_after_check=True),
            _check_call(close_browser_after_check=True),
        ]
        assert checker.close_calls == [42, 42]
        assert store.mark_empty_calls == [1]

    asyncio.run(run())


def test_background_watcher_close_after_check_false_keeps_existing_lifecycle(caplog) -> None:
    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.watch_1688_reply_service")
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply()])
        service = _service(checker, store)

        result = await service.run_once(bot=FakeBot())

        assert result.checked_count == 1
        assert checker.calls == [_check_call()]
        assert checker.close_calls == []
        assert store.mark_empty_calls == [1]
        assert "watch_close_browser_after_check=false" in caplog.text
        assert "watch_browser_cleanup_attempted=false" in caplog.text
        assert "watch_next_tick_will_reopen_browser=false" in caplog.text

    asyncio.run(run())


def test_background_watcher_close_after_check_false_keeps_reusable_session_between_ticks() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = DriverLifecycleCheckService([_no_new_reply(), _no_new_reply()])
        service = _service(checker, store, close_browser_after_check=False)

        first = await service.run_once(bot=FakeBot())
        second = await service.run_once(bot=FakeBot())

        assert first.checked_count == 1
        assert second.checked_count == 1
        assert checker.calls == [_check_call(), _check_call()]
        assert [session.id for session in checker.created_sessions] == [1]
        assert checker.created_sessions[0].closed is False
        assert checker.reusable_session is checker.created_sessions[0]
        assert checker.close_calls == []
        assert checker.closed_sessions == []

    asyncio.run(run())


def test_background_watcher_close_after_check_does_not_delete_profile_directory(tmp_path) -> None:
    class ProfilePreservingCheckService(FakeCheckService):
        async def close_browser(self, *, telegram_user_id: int) -> bool:
            assert profile_dir.exists()
            assert cookie_file.exists()
            return await super().close_browser(telegram_user_id=telegram_user_id)

    profile_dir = tmp_path / "browser_profiles" / "client_42"
    profile_dir.mkdir(parents=True)
    cookie_file = profile_dir / "Cookies"
    cookie_file.write_text("session-cookie", encoding="utf-8")

    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = ProfilePreservingCheckService([_no_new_reply()])
        service = _service(checker, store, close_browser_after_check=True)

        await service.run_once(bot=FakeBot())

        assert checker.close_calls == [42]
        assert profile_dir.exists()
        assert cookie_file.read_text(encoding="utf-8") == "session-cookie"

    asyncio.run(run())


def test_background_watcher_notify_empty_never_sends_heartbeat() -> None:
    async def run() -> None:
        # 3a-1a: even with a persisted notify_empty_every=3, empty checks stay
        # silent — the still_waiting heartbeat is retired for every watch.
        store = FakeWatchStore([_watch(notify_empty_every=3)])
        checker = FakeCheckService([_no_new_reply(), _no_new_reply(), _no_new_reply()])
        bot = FakeBot()
        service = _service(checker, store)

        first = await service.run_once(bot=bot)
        second = await service.run_once(bot=bot)
        third = await service.run_once(bot=bot)

        assert first.empty_notification_count == 0
        assert second.empty_notification_count == 0
        assert third.empty_notification_count == 0
        assert bot.messages == []
        assert store.mark_empty_calls == [1, 1, 1]
        assert store.reset_empty_calls == []
        assert store.watches[0].consecutive_empty_checks == 3

    asyncio.run(run())


def test_background_watcher_buyer_default_never_sends_heartbeat() -> None:
    async def run() -> None:
        # 3a-1a: the buyer default row (notify_empty_every=5) never pings —
        # the 5th empty check stays silent like every other one.
        store = FakeWatchStore([_watch(notify_empty_every=5)])
        checker = FakeCheckService([_no_new_reply() for _ in range(5)])
        bot = FakeBot()
        service = _service(checker, store)

        results = [await service.run_once(bot=bot) for _ in range(5)]

        assert [result.empty_notification_count for result in results] == [0, 0, 0, 0, 0]
        assert bot.messages == []
        assert store.mark_empty_calls == [1, 1, 1, 1, 1]
        assert store.reset_empty_calls == []
        assert store.watches[0].consecutive_empty_checks == 5

    asyncio.run(run())


def test_background_watcher_releases_lock_after_successful_check() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_no_new_reply(), _no_new_reply()])
        service = _service(checker, store)

        first = await service.run_once(bot=FakeBot())
        second = await service.run_once(bot=FakeBot())

        assert first.checked_count == 1
        assert first.skipped_count == 0
        assert second.checked_count == 1
        assert second.skipped_count == 0
        assert checker.calls == [_check_call(), _check_call()]

    asyncio.run(run())


def test_background_watcher_releases_lock_after_check_exception() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FailingThenSuccessCheckService()
        service = _service(checker, store)
        bot = FakeBot()

        first = await service.run_once(bot=bot)
        second = await service.run_once(bot=bot)

        assert first.failed_count == 1
        assert first.skipped_count == 0
        assert second.checked_count == 1
        assert second.skipped_count == 0
        assert bot.messages == []
        assert checker.calls == [_check_call(), _check_call()]
        assert store.mark_empty_calls == [1]

    asyncio.run(run())


def test_background_watcher_reply_found_sends_one_telegram_notification() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(notify_empty_every=3, consecutive_empty_checks=2)])
        checker = FakeCheckService([_reply_found()])
        bot = FakeBot()
        service = _service(checker, store)

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert len(bot.messages) == 1
        text = bot.messages[0]["text"]
        assert "🔔 Поставщик ответил — заявка #45" in text
        assert "🏪 SupplierX · 📦 товар 789" in text
        assert "💬 Его сообщение (кит.):" in text
        assert "🌐 Перевод:" in text
        assert "🧠 Кратко:" in text
        assert "✍️ Черновик ответа (кит.):" in text
        assert "Пока ничего не отправлено." in text
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]
        assert store.watches[0].consecutive_empty_checks == 0

    asyncio.run(run())


def test_background_watcher_reply_found_can_save_suggested_reply_without_supplier_send() -> None:
    class SavingCheckService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.saved_suggestions: list[dict[str, Any]] = []

        async def check_reply(self, **kwargs: Any) -> Check1688ReplyOutcome:
            self.calls.append(kwargs)
            outcome = _reply_found("reply-hash-save")
            self.saved_suggestions.append(
                {
                    "task_id": outcome.task_id,
                    "suggested_reply_text": outcome.suggested_reply_zh,
                    "supplier_message_hash": outcome.newest_incoming_hash,
                    "sent": False,
                }
            )
            return outcome

    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = SavingCheckService()
        bot = FakeBot()
        service = _service(checker, store)

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert checker.calls == [_check_call()]
        assert checker.saved_suggestions == [
            {
                "task_id": 45,
                "suggested_reply_text": "please confirm shipping",
                "supplier_message_hash": "reply-hash-save",
                "sent": False,
            }
        ]
        assert len(bot.messages) == 1
        assert "✍️ Черновик ответа (кит.):" in bot.messages[0]["text"]
        assert "Пока ничего не отправлено" in bot.messages[0]["text"]

    asyncio.run(run())


def test_background_watcher_same_reply_is_not_notified_twice() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_reply_found(), _reply_found()])
        bot = FakeBot()
        service = _service(checker, store)

        first = await service.run_once(bot=bot)
        second = await service.run_once(bot=bot)

        assert first.notification_count == 1
        assert second.notification_count == 0
        assert len(bot.messages) == 1
        assert checker.calls == [
            _check_call(),
            _check_call(),
        ]

    asyncio.run(run())


def test_background_watcher_never_uses_force_mode() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(id=1), _watch(id=2, task_id=46)])
        checker = FakeCheckService([_no_new_reply(), _no_new_reply()])
        service = _service(checker, store)

        await service.run_once(bot=FakeBot())

        assert [call["force_reanalyze"] for call in checker.calls] == [False, False]

    asyncio.run(run())


def test_background_watcher_browser_profile_busy_is_transient_without_first_notification() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(notify_empty_every=3, consecutive_empty_checks=2)])
        checker = FakeCheckService([_browser_profile_busy()])
        bot = FakeBot()
        service = _service(checker, store)

        result = await service.run_once(bot=bot)

        assert result.transient_busy_count == 1
        assert result.error_notification_count == 0
        assert result.failed_count == 0
        assert bot.messages == []
        assert store.mark_error_calls == [
            {"watch_id": 1, "error_key": "browser_profile_busy:profile_already_open"}
        ]
        assert store.watches[0].consecutive_empty_checks == 2

    asyncio.run(run())


def test_background_watcher_repeated_browser_profile_busy_is_recorded_without_spam() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(notify_empty_every=3, consecutive_empty_checks=2)])
        checker = FakeCheckService([_browser_profile_busy(), _browser_profile_busy()])
        bot = FakeBot()
        service = _service(checker, store)

        first = await service.run_once(bot=bot)
        second = await service.run_once(bot=bot)

        assert first.transient_busy_count == 1
        assert second.transient_busy_count == 1
        assert first.error_notification_count == 0
        assert second.error_notification_count == 0
        assert bot.messages == []
        assert store.mark_error_calls == [
            {"watch_id": 1, "error_key": "browser_profile_busy:profile_already_open"},
            {"watch_id": 1, "error_key": "browser_profile_busy:profile_already_open"},
        ]
        assert store.watches[0].consecutive_empty_checks == 2

    asyncio.run(run())


def test_background_watcher_auto_disabled_reply_found_keeps_existing_draft_behavior() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)])
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 0
        assert checker.calls == [_check_call()]
        assert len(bot.messages) == 1
        assert "✍️ Черновик ответа (кит.):" in bot.messages[0]["text"]
        assert "Пока ничего не отправлено" in bot.messages[0]["text"]
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]

    asyncio.run(run())


def test_background_watcher_fails_closed_when_canonical_state_is_unavailable() -> None:
    async def run() -> None:
        pause_calls: list[dict[str, Any]] = []

        async def pause_auto(**kwargs: Any) -> Any:
            pause_calls.append(kwargs)
            return SimpleNamespace(auto_1688_paused_at=None)

        task = SimpleNamespace(auto_1688_enabled=True)
        store = FakeWatchStore([_watch(task=task)])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)])
        summary = FakeNegotiationSummaryService(
            _summary_result(canonical_state_available=False, canonical_negotiation_status=None)
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=summary,
            pause_auto_func=pause_auto,
        )

        result = await service.run_once(bot=bot)

        assert result.needs_approval_count == 1
        assert pause_calls[0]["negotiation_status"] == "canonical_state_unavailable"
        text = bot.messages[0]["text"]
        assert "canonical negotiation state" not in text
        assert "Пока ничего не отправлено" in text
        assert "STALE_DRAFT_SHOULD_NOT_APPEAR" not in text
        assert "/reply" not in text

    asyncio.run(run())


def test_background_watcher_pauses_auto_when_canonical_status_is_invalid() -> None:
    async def run() -> None:
        pause_calls: list[dict[str, Any]] = []

        async def pause_auto(**kwargs: Any) -> Any:
            pause_calls.append(kwargs)
            return SimpleNamespace(auto_1688_paused_at=None)

        task = SimpleNamespace(auto_1688_enabled=True)
        store = FakeWatchStore([_watch(task=task)])
        summary = FakeNegotiationSummaryService(
            _summary_result(canonical_negotiation_status="unknown_canonical_status")
        )
        bot = FakeBot()
        service = _service(
            FakeCheckService(
                [_reply_found("invalid-canonical-status", suggested_reply="STALE_DRAFT_SHOULD_NOT_APPEAR", suggested_reply_saved=True)]
            ),
            store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=summary,
            pause_auto_func=pause_auto,
        )

        result = await service.run_once(bot=bot)

        assert result.needs_approval_count == 1
        assert pause_calls[0]["negotiation_status"] == "canonical_status_invalid"
        text = bot.messages[0]["text"]
        assert "canonical negotiation status" not in text
        assert "Пока ничего не отправлено" in text
        assert "STALE_DRAFT_SHOULD_NOT_APPEAR" not in text
        assert "/reply" not in text

    asyncio.run(run())


def test_background_watcher_uses_canonical_conflict_and_deferred_operational_outputs() -> None:
    async def run() -> None:
        pause_calls: list[dict[str, Any]] = []

        async def pause_auto(**kwargs: Any) -> Any:
            pause_calls.append(kwargs)
            return SimpleNamespace(auto_1688_paused_at=None)

        conflict_task = SimpleNamespace(auto_1688_enabled=True)
        conflict_store = FakeWatchStore([_watch(task=conflict_task)])
        conflict_summary = FakeNegotiationSummaryService(
            _summary_result(
                "needs_more_info",
                canonical_negotiation_status="needs_clarification",
                canonical_conflicts=[{"semantic_key": "lead_time"}],
            )
        )
        conflict_bot = FakeBot()
        conflict_service = _service(
            FakeCheckService([_reply_found("canonical-conflict", suggested_reply_saved=True)]),
            conflict_store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=conflict_summary,
            pause_auto_func=pause_auto,
        )

        conflict_result = await conflict_service.run_once(bot=conflict_bot)

        assert conflict_result.needs_approval_count == 1
        assert pause_calls[0]["negotiation_status"] == "canonical_conflict"
        assert "требуют твоего участия" in conflict_bot.messages[0]["text"]

        deferred_store = FakeWatchStore([_watch()])
        deferred_summary = FakeNegotiationSummaryService(
            _summary_result(
                "waiting_supplier",
                canonical_negotiation_status="needs_clarification",
                missing_fields=SimpleNamespace(fields=[]),
                deferred_fields=SimpleNamespace(fields=["box_dimensions"]),
            )
        )
        deferred_bot = FakeBot()
        deferred_service = _service(
            FakeCheckService([_reply_found("canonical-deferred", suggested_reply_saved=True)]),
            deferred_store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=deferred_summary,
        )

        deferred_result = await deferred_service.run_once(bot=deferred_bot)

        assert deferred_result.needs_approval_count == 0
        assert "Жду ответа поставщика" in deferred_bot.messages[0]["text"]
        assert "Поставщику ничего не отправлял." in deferred_bot.messages[0]["text"]

        actionable_store = FakeWatchStore([_watch()])
        actionable_summary = FakeNegotiationSummaryService(
            _summary_result(
                "needs_more_info",
                canonical_negotiation_status="needs_clarification",
                missing_fields=SimpleNamespace(fields=["direct_kazakhstan_shipping"]),
                deferred_fields=SimpleNamespace(fields=["box_dimensions"]),
            )
        )
        actionable_bot = FakeBot()
        actionable_service = _service(
            FakeCheckService([_reply_found("canonical-actionable", suggested_reply_saved=True)]),
            actionable_store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=actionable_summary,
        )

        actionable_result = await actionable_service.run_once(bot=actionable_bot)

        assert actionable_result.needs_approval_count == 0
        assert "Status: waiting_supplier" not in actionable_bot.messages[0]["text"]
        assert "Пока ничего не отправлено." in actionable_bot.messages[0]["text"]

    asyncio.run(run())


def test_background_watcher_needs_review_with_aggressive_flag_still_does_not_send_or_pause() -> None:
    async def run() -> None:
        pause_calls: list[dict[str, Any]] = []

        async def pause_auto(**kwargs: Any) -> Any:
            pause_calls.append(kwargs)
            return SimpleNamespace(auto_1688_paused_at=None)

        task = SimpleNamespace(auto_1688_enabled=True)
        store = FakeWatchStore([_watch(task=task)])
        summary = FakeNegotiationSummaryService(
            _summary_result("needs_manual_review", canonical_negotiation_status="needs_review")
        )
        bot = FakeBot()
        service = _service(
            FakeCheckService([_reply_found("needs-review-aggressive", suggested_reply_saved=True)]),
            store,
            auto_safety_service=ExplodingAutoSafetyService(),
            send_reply_service=ExplodingAutoSendService(),
            summary_service=summary,
            pause_auto_func=pause_auto,
            auto_send_ambiguous_followup=True,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert pause_calls == []
        assert "Пока ничего не отправлено — черновик ждёт подтверждения кнопкой ниже." in bot.messages[0]["text"]

    asyncio.run(run())


def _retired_test_background_watcher_auto_enabled_needs_more_info_keeps_safe_auto_send_behavior() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)])
        safety = FakeAutoSafetyService(safe=True)
        summary = FakeNegotiationSummaryService(_summary_result("needs_more_info"))
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message="please confirm shipping",
                pending_reply_text="please confirm shipping",
                outgoing_message_text="please confirm shipping",
                outgoing_message_hash="outgoing-hash-1",
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=safety,
            send_reply_service=sender,
            summary_service=summary,
        )

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert checker.calls == [_check_call()]
        assert summary.calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert safety.calls == ["please confirm shipping"]
        assert sender.calls == [_auto_send_call()]
        assert len(bot.messages) == 1
        assert bot.messages[0]["text"] == (
            "Task ID: 45\n"
            "Status: auto_sent\n"
            "Supplier: SupplierX\n"
            "Offer ID: 789\n\n"
            "Supplier reply: price is 12\n\n"
            "Auto-sent message: please confirm shipping\n\n"
            "Reason:\n"
            "Safe clarification question. No purchase/payment/order confirmation.\n\n"
            "Message was sent automatically because auto mode is enabled."
        )
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "expected_lines"),
    [
        (
            "ready_for_user_decision",
            [
                "Status: ready_for_user_decision",
                "Negotiation summary:",
                "* Exact unit price: 12 RMB",
                "* China warehouse/freight forwarder: available",
                "Recommendation: Review the saved price and logistics details before approving anything.",
                "Auto mode paused. No message was sent.",
            ],
        ),
        (
            "blocked_by_supplier",
            [
                "Status: blocked_by_supplier",
                "Reason: Supplier refused direct international shipping and China warehouse/freight-forwarder shipping.",
                "Negotiation summary:",
                "* Direct international shipping: refused",
                "Recommendation:\nFind another supplier or review manually.",
                "Auto mode paused. No message was sent.",
            ],
        ),
        (
            "needs_manual_review",
            [
                "Status: needs_manual_review",
                "Supplier reply: price is 12",
                "Suggested reply: please confirm shipping",
                "Reason:\nNegotiation requires manual review.",
                "No message was sent. Use /send_1688_reply ",
                " to approve manually.",
            ],
        ),
    ],
)
def _retired_test_background_watcher_summary_stop_status_blocks_auto_send_and_keeps_pending_unsent(
    tmp_path,
    status: str,
    expected_lines: list[str],
) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{status}.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            task.auto_1688_enabled = True
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="please confirm shipping",
                supplier_message_hash=f"reply-hash-{status}",
                supplier_reply_text="price is 12",
                supplier_messages=[{"text": "price is 12", "message_hash": f"reply-hash-{status}"}],
                session=session,
            )

            async def pause_auto(**kwargs: Any):
                return await set_1688_auto_pause(**kwargs, session=session)

            store = FakeWatchStore([_watch(id=1, task_id=task.task_id, task=task)])
            checker = FakeCheckService(
                [
                    _reply_found(
                        f"reply-hash-{status}",
                        task_id=task.task_id,
                        suggested_reply="please confirm shipping",
                        suggested_reply_saved=True,
                    )
                ]
            )
            summary = FakeNegotiationSummaryService(_decision_summary(status))
            bot = FakeBot()
            service = _service(
                checker,
                store,
                auto_safety_service=ExplodingAutoSafetyService(),
                send_reply_service=ExplodingAutoSendService(),
                summary_service=summary,
                pause_auto_func=pause_auto,
            )

            result = await service.run_once(bot=bot)
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            stored_task = await get_negotiation_task(task_id=task.task_id, session=session)
            await session.commit()

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert summary.calls == [{"task_id": task.task_id, "telegram_user_id": 42}]
        assert pending is not None
        assert pending["sent"] is False
        assert "outgoing_message_hash" not in pending
        assert len(bot.messages) == 1
        text = bot.messages[0]["text"]
        for expected in expected_lines:
            assert expected in text
        assert stored_task is not None
        assert stored_task.auto_1688_paused_reason == f"summary.status={status}"
        assert stored_task.auto_1688_paused_at is not None
        assert stored_task.last_negotiation_status == status
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": f"reply-hash-{status}"}]
        await engine.dispose()

    asyncio.run(run())


def test_background_watcher_paused_auto_task_does_not_call_send_service() -> None:
    async def run() -> None:
        task = SimpleNamespace(
            auto_1688_enabled=True,
            auto_1688_paused_reason="summary.status=ready_for_user_decision",
            last_negotiation_status="ready_for_user_decision",
        )
        store = FakeWatchStore([_watch(task=task)])
        checker = FakeCheckService([_reply_found("reply-hash-paused", suggested_reply_saved=True)])
        safety = FakeAutoSafetyService(safe=True)
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message="should not send",
            )
        )
        summary = FakeNegotiationSummaryService(_summary_result("needs_more_info"))
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=safety,
            send_reply_service=sender,
            summary_service=summary,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert safety.calls == []
        assert sender.calls == []
        assert len(bot.messages) == 1
        assert bot.messages[0]["text"] == (
            "⏸ Автоотправка на паузе — нужно твоё решение. Заявка #45\n\n"
            "🏪 SupplierX · 📦 товар 789\n\n"
            "Ничего не отправлено. Запусти проверку: /check 45 — пришлю свежий разбор и черновик.\n\n"
            "Детали: заявка #45 · причина: summary.status=ready_for_user_decision"
        )
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-paused"}]

    asyncio.run(run())


def _retired_test_background_watcher_auto_send_uses_send_service_and_marks_pending_sent(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/auto_send.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            task.auto_1688_enabled = True
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="please confirm shipping cost?",
                supplier_message_hash="reply-hash-mark",
                supplier_reply_text="price is 12",
                supplier_messages=[{"text": "price is 12", "message_hash": "reply-hash-mark"}],
                session=session,
            )

            sender = FakePendingReplySender(
                SimpleNamespace(
                    success=True,
                    message_sent=True,
                    supplier_chat_url=task.supplier_chat_url,
                    inserted_text="please confirm shipping cost?",
                    composer_text_after_insert="please confirm shipping cost?",
                    send_clicked=True,
                    send_verified_by="new_outgoing_contains_planned_message",
                    outgoing_message_text="please confirm shipping cost?",
                    outgoing_message_hash="outgoing-hash-auto",
                    error=None,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def mark_sent(**kwargs: Any):
                return await mark_pending_1688_reply_sent(**kwargs, session=session)

            send_service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=sender,
                sent_marker=mark_sent,
                before_send_guard=_allow_before_send_guard,
            )
            store = FakeWatchStore([_watch(id=1, task_id=task.task_id, task=task)])
            checker = FakeCheckService(
                [
                    _reply_found(
                        "reply-hash-mark",
                        task_id=task.task_id,
                        suggested_reply="please confirm shipping cost?",
                        suggested_reply_saved=True,
                    )
                ]
            )
            bot = FakeBot()
            service = _service(
                checker,
                store,
                auto_safety_service=FakeAutoSafetyService(safe=True),
                send_reply_service=send_service,
            )

            result = await service.run_once(bot=bot)
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert result.auto_sent_count == 1
        assert pending is not None
        assert pending["sent"] is True
        assert pending["outgoing_message_hash"] == "outgoing-hash-auto"
        assert pending["outgoing_message_text"] == "please confirm shipping cost?"
        assert task.sent_message_zh == "please confirm shipping cost?"
        assert task.last_check_result_json["last_seen_supplier_message_hash"] == "reply-hash-mark"
        assert task.last_check_result_json["waiting_for_supplier_reply_after_outgoing_hash"] == "outgoing-hash-auto"
        assert sender.calls[0]["message_text"] == "please confirm shipping cost?"
        assert sender.calls[0]["requested_offer_id"] == "789"
        await engine.dispose()

    asyncio.run(run())


def _retired_test_background_watcher_same_supplier_context_is_not_auto_sent_twice() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(suggested_reply_saved=True),
                _reply_found(suggested_reply_saved=True),
            ]
        )
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message="please confirm shipping",
                pending_reply_text="please confirm shipping",
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=FakeAutoSafetyService(safe=True),
            send_reply_service=sender,
        )

        first = await service.run_once(bot=bot)
        second = await service.run_once(bot=bot)

        assert first.auto_sent_count == 1
        assert second.auto_sent_count == 0
        assert sender.calls == [_auto_send_call()]
        assert len(bot.messages) == 1
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]

    asyncio.run(run())


def _retired_test_background_watcher_auto_enabled_unsafe_suggested_reply_needs_approval_without_send() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)])
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=FakeAutoSafetyService(safe=False, reason="reply confirms an order"),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert bot.messages[0]["text"] == (
            "Task ID: 45\n"
            "Status: needs_approval\n"
            "Supplier: SupplierX\n"
            "Offer ID: 789\n\n"
            "Supplier reply: price is 12\n\n"
            "Suggested reply: please confirm shipping\n\n"
            "Reason: reply confirms an order\n\n"
            "No message was sent. Use /send_1688_reply 45 to approve manually."
        )
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]

    asyncio.run(run())


def _retired_test_background_watcher_auto_blocks_repeated_previous_outgoing_message() -> None:
    async def run() -> None:
        previous = "Could you confirm the unit price and shipping cost?"
        task = SimpleNamespace(
            auto_1688_enabled=True,
            sent_message_zh=previous,
            last_check_result_json={"last_outgoing_message_text": previous},
            pending_suggested_reply_json={},
            last_supplier_messages_json=[],
        )
        store = FakeWatchStore([_watch(task=task)])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=previous,
                    suggested_reply_saved=True,
                )
            ]
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        text = bot.messages[0]["text"]
        assert "Status: needs_approval" in text
        assert "Reason: suggested reply repeats previous outgoing message" in text
        assert store.mark_notified_calls == [{"watch_id": 1, "supplier_message_hash": "reply-hash-1"}]

    asyncio.run(run())


def _retired_test_background_watcher_auto_blocks_rejected_direct_kazakhstan_shipping_path() -> None:
    async def run() -> None:
        task = SimpleNamespace(
            auto_1688_enabled=True,
            sent_message_zh="Could you confirm shipping cost to Kazakhstan?",
            last_check_result_json={},
            pending_suggested_reply_json={},
            last_supplier_messages_json=[],
        )
        suggested_reply = "Could you confirm direct shipping cost to Kazakhstan?"
        store = FakeWatchStore([_watch(task=task)])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="We do not ship directly abroad.",
                )
            ]
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        text = bot.messages[0]["text"]
        assert "Status: needs_approval" in text
        assert f"Suggested reply: {suggested_reply}" in text
        assert "Reason: Suggested reply repeats rejected direct international shipping path." in text
        assert "No message was sent. Use /send_1688_reply 45 to approve manually." in text

    asyncio.run(run())


def _retired_test_background_watcher_auto_allows_warehouse_forwarder_after_overseas_refusal() -> None:
    async def run() -> None:
        task = SimpleNamespace(
            auto_1688_enabled=True,
            sent_message_zh="Could you confirm shipping cost to Kazakhstan?",
            last_check_result_json={},
            pending_suggested_reply_json={},
            last_supplier_messages_json=[],
        )
        suggested_reply = (
            "Could you confirm domestic delivery cost to our China warehouse "
            "or freight forwarder?"
        )
        store = FakeWatchStore([_watch(task=task)])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="We do not ship directly abroad.",
                )
            ]
        )
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message=suggested_reply,
                pending_reply_text=suggested_reply,
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=sender,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert sender.calls == [_auto_send_call()]
        assert bot.messages[0]["text"] == (
            "Task ID: 45\n"
            "Status: auto_sent\n"
            "Supplier: SupplierX\n"
            "Offer ID: 789\n\n"
            "Supplier reply: We do not ship directly abroad.\n\n"
            f"Auto-sent message: {suggested_reply}\n\n"
            "Reason:\n"
            "Safe clarification question. It asks about China domestic warehouse/freight-forwarder instead of rejected direct overseas shipping.\n\n"
            "Message was sent automatically because auto mode is enabled."
        )

    asyncio.run(run())


def _retired_test_background_watcher_auto_blocks_generic_low_quality_suggested_reply() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply="Please advise?",
                    suggested_reply_saved=True,
                    original_text="price is 12",
                )
            ]
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert "Reason: suggested reply is generic and not useful" in bot.messages[0]["text"]

    asyncio.run(run())


def _retired_test_background_watcher_real_safety_allows_normal_safe_clarification_question() -> None:
    async def run() -> None:
        suggested_reply = "Could you confirm the unit price and shipping cost?"
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [_reply_found(suggested_reply=suggested_reply, suggested_reply_saved=True)]
        )
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message=suggested_reply,
                pending_reply_text=suggested_reply,
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=sender,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert sender.calls == [_auto_send_call()]
        assert "Status: auto_sent" in bot.messages[0]["text"]

    asyncio.run(run())


def _retired_test_background_watcher_ambiguous_followup_env_false_keeps_needs_approval(monkeypatch) -> None:
    monkeypatch.setenv("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP", "false")

    async def run() -> None:
        suggested_reply = "Could you confirm whether this item is in stock?"
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="Not sure.",
                )
            ]
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert "Status: needs_approval" in bot.messages[0]["text"]
        assert f"Suggested reply: {suggested_reply}" in bot.messages[0]["text"]
        assert (
            "Reason: supplier reply is negative/refusal/unhelpful and the next step is ambiguous"
            in bot.messages[0]["text"]
        )

    asyncio.run(run())


def _retired_test_background_watcher_ambiguous_followup_env_true_sends_safe_question(monkeypatch) -> None:
    monkeypatch.setenv("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP", "true")

    async def run() -> None:
        suggested_reply = "Could you confirm whether this item is in stock?"
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="Not sure.",
                )
            ]
        )
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message=suggested_reply,
                pending_reply_text=suggested_reply,
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=sender,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert sender.calls == [_auto_send_call()]
        assert "Status: auto_sent" in bot.messages[0]["text"]
        assert f"Auto-sent message: {suggested_reply}" in bot.messages[0]["text"]
        assert "Safe clarification question." in bot.messages[0]["text"]
        assert "No purchase/payment/order confirmation." in bot.messages[0]["text"]

    asyncio.run(run())


def _retired_test_background_watcher_aggressive_safe_reply_sends_even_after_decision_summary(monkeypatch) -> None:
    monkeypatch.setenv("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP", "true")

    async def run() -> None:
        suggested_reply = (
            "ж‚ЁеҐЅпјЊиЇ·й—®и®ўиґ­20дёЄзљ„е…·дЅ“еЌ•д»·жЇе¤ље°‘пјџ"
            "еЏ‘иґ§е€°е“€иђЁе…‹ж–Їеќ¦зљ„иїђиґ№жЇе¤ље°‘пјџ"
            "еЏ‘иґ§ж—¶й—ґе¤§ж¦‚е¤љд№…пјџеЊ…иЈ…е°єеЇёе’ЊжЇЏз®±ж•°й‡Џ"
            "жЇе¤ље°‘пјџжЇ›й‡ЌжЇе¤ље°‘пјџи°ўи°ўгЂ‚"
        )
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="Not sure.",
                )
            ]
        )
        summary = FakeNegotiationSummaryService(_decision_summary("ready_for_user_decision"))
        sender = FakeAutoSendService(
            Send1688ReplyOutcome(
                task_id=45,
                final_result="sent",
                sent=True,
                message=suggested_reply,
                pending_reply_text=suggested_reply,
            )
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=sender,
            summary_service=summary,
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 1
        assert result.needs_approval_count == 0
        assert sender.calls == [_auto_send_call()]
        assert "Status: auto_sent" in bot.messages[0]["text"]
        assert f"Auto-sent message: {suggested_reply}" in bot.messages[0]["text"]
        assert "No purchase/payment/order confirmation." in bot.messages[0]["text"]

    asyncio.run(run())


def _retired_test_background_watcher_ambiguous_followup_env_true_blocks_unsafe_suggestion(monkeypatch) -> None:
    monkeypatch.setenv("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP", "true")

    async def run() -> None:
        suggested_reply = "Could you confirm shipping cost? \u53ef\u4ee5\u4e0b\u5355\uff0c\u9a6c\u4e0a\u4ed8\u6b3e"
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [
                _reply_found(
                    suggested_reply=suggested_reply,
                    suggested_reply_saved=True,
                    original_text="Not sure.",
                )
            ]
        )
        bot = FakeBot()
        service = _service(
            checker,
            store,
            auto_safety_service=Auto1688SafetyService(),
            send_reply_service=ExplodingAutoSendService(),
        )

        result = await service.run_once(bot=bot)

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        text = bot.messages[0]["text"]
        assert "Status: needs_approval" in text
        assert f"Suggested reply: {suggested_reply}" in text
        assert "Reason: reply mentions payment" in text

    asyncio.run(run())


def _retired_test_blocked_auto_policy_keeps_pending_unsent_and_manual_send_available(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/blocked_auto_manual.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="Could you confirm shipping cost to Kazakhstan?",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            task.auto_1688_enabled = True
            suggested_reply = "Could you confirm direct shipping cost to Kazakhstan?"
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text=suggested_reply,
                supplier_message_hash="reply-hash-blocked",
                supplier_reply_text="We do not ship directly abroad.",
                supplier_messages=[
                    {"text": "We do not ship directly abroad.", "message_hash": "reply-hash-blocked"}
                ],
                session=session,
            )
            store = FakeWatchStore([_watch(id=1, task_id=task.task_id, task=task)])
            checker = FakeCheckService(
                [
                    _reply_found(
                        "reply-hash-blocked",
                        task_id=task.task_id,
                        suggested_reply=suggested_reply,
                        suggested_reply_saved=True,
                        original_text="We do not ship directly abroad.",
                    )
                ]
            )
            bot = FakeBot()
            auto_service = _service(
                checker,
                store,
                auto_safety_service=Auto1688SafetyService(),
                send_reply_service=ExplodingAutoSendService(),
            )

            auto_result = await auto_service.run_once(bot=bot)
            _, blocked_pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )

            manual_sender = FakePendingReplySender(
                SimpleNamespace(
                    success=True,
                    message_sent=True,
                    supplier_chat_url=task.supplier_chat_url,
                    inserted_text=suggested_reply,
                    composer_text_after_insert=suggested_reply,
                    send_clicked=True,
                    send_verified_by="new_outgoing_contains_planned_message",
                    outgoing_message_text=suggested_reply,
                    outgoing_message_hash="manual-outgoing-hash",
                    error=None,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def mark_sent(**kwargs: Any):
                return await mark_pending_1688_reply_sent(**kwargs, session=session)

            manual_service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=manual_sender,
                sent_marker=mark_sent,
            )
            manual_outcome = await manual_service.send_latest_pending_reply(
                task_id=task.task_id,
                telegram_user_id=42,
            )
            _, manual_pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert auto_result.auto_sent_count == 0
        assert auto_result.needs_approval_count == 1
        assert blocked_pending is not None
        assert blocked_pending["sent"] is False
        assert "outgoing_message_hash" not in blocked_pending
        assert "Reason: Suggested reply repeats rejected direct international shipping path." in bot.messages[0]["text"]
        assert manual_outcome.final_result == "sent"
        assert manual_outcome.sent is True
        assert manual_pending is not None
        assert manual_pending["sent"] is True
        assert manual_sender.calls[0]["message_text"] == suggested_reply
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("suggested_reply", "expected_reason"),
    [
        ("Could you confirm payment and shipping cost?", "reply mentions payment"),
        ("Please confirm the order and shipping time?", "reply confirms an order"),
        ("Could you confirm shipping cost to this address?", "reply contains address or personal data"),
    ],
)
def _retired_test_background_watcher_auto_mode_blocks_payment_order_address_intent(
    suggested_reply: str,
    expected_reason: str,
) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(task=SimpleNamespace(auto_1688_enabled=True))])
        checker = FakeCheckService(
            [_reply_found(suggested_reply=suggested_reply, suggested_reply_saved=True)]
        )
        bot = FakeBot()
        service = _service(checker, store, send_reply_service=ExplodingAutoSendService())

        result = await service.run_once(bot=bot)

        assert result.needs_approval_count == 1
        assert result.auto_sent_count == 0
        text = bot.messages[0]["text"]
        assert "Status: needs_approval" in text
        assert f"Suggested reply: {suggested_reply}" in text
        assert f"Reason: {expected_reason}" in text

    asyncio.run(run())


@pytest.mark.parametrize(
    ("browser_error", "expected_result"),
    [
        ("browser_profile_busy", "browser_profile_busy"),
        ("login_required", "login_required"),
        ("chat_open_failed", "chat_open_failed"),
        ("input_not_found", "input_not_found"),
        ("chat_not_ready", "chat_not_loaded_retry_later"),
        ("send_failed", "send_failed"),
        ("send_verify_timeout", "verification_failed"),
    ],
)
def _retired_test_background_watcher_auto_send_browser_errors_do_not_mark_pending_sent(
    tmp_path,
    browser_error: str,
    expected_result: str,
) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{expected_result}.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            task.auto_1688_enabled = True
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="please confirm shipping cost?",
                supplier_message_hash="reply-hash-error",
                supplier_reply_text="price is 12",
                supplier_messages=[{"text": "price is 12", "message_hash": "reply-hash-error"}],
                session=session,
            )

            sender = FakePendingReplySender(
                SimpleNamespace(
                    success=False,
                    message_sent=False,
                    error=browser_error,
                    final_result=browser_error,
                    needs_auth=browser_error == "login_required",
                    browser_profile_busy=browser_error == "browser_profile_busy",
                    inserted_text="please confirm shipping cost?" if browser_error in {"send_failed", "send_verify_timeout"} else "",
                    composer_text_after_insert=(
                        "please confirm shipping cost?" if browser_error in {"send_failed", "send_verify_timeout"} else ""
                    ),
                    send_clicked=browser_error == "send_verify_timeout",
                    send_verified_by="none",
                    supplier_chat_url=task.supplier_chat_url,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def mark_sent(**kwargs: Any):
                return await mark_pending_1688_reply_sent(**kwargs, session=session)

            send_service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=sender,
                sent_marker=mark_sent,
                before_send_guard=_allow_before_send_guard,
            )
            store = FakeWatchStore([_watch(id=1, task_id=task.task_id, task=task)])
            checker = FakeCheckService(
                [
                    _reply_found(
                        "reply-hash-error",
                        task_id=task.task_id,
                        suggested_reply="please confirm shipping cost?",
                        suggested_reply_saved=True,
                    )
                ]
            )
            bot = FakeBot()
            service = _service(
                checker,
                store,
                auto_safety_service=FakeAutoSafetyService(safe=True),
                send_reply_service=send_service,
            )

            result = await service.run_once(bot=bot)
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert result.auto_sent_count == 0
        assert result.needs_approval_count == 1
        assert pending is not None
        assert pending["sent"] is False
        assert "outgoing_message_hash" not in pending
        assert sender.calls[0]["message_text"] == "please confirm shipping cost?"
        text = bot.messages[0]["text"]
        assert "Status: needs_approval" in text
        assert f"Reason: {expected_result}" in text
        await engine.dispose()

    asyncio.run(run())


# --- 3a-1b: quiet hours, draft action buttons, watch callbacks ---------------


def test_watch_quiet_hours_window_boundaries() -> None:
    # The autouse fixture patches _in_watch_quiet_hours (clock wrapper), so
    # this test asserts the pure hour logic directly.
    assert watch_module._in_watch_quiet_hours_at(21) is False
    assert watch_module._in_watch_quiet_hours_at(22) is True
    assert watch_module._in_watch_quiet_hours_at(3) is True
    assert watch_module._in_watch_quiet_hours_at(7) is True
    assert watch_module._in_watch_quiet_hours_at(8) is False


def test_background_watcher_defers_reply_push_during_quiet_hours_and_sends_after_window(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        pending_store = FakePendingNotificationStore()
        checker = FakeCheckService([_reply_found(), _reply_found(hash_value="reply-hash-2")])
        service = _service(checker, store, pending_store=pending_store)
        bot = FakeBot()

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: True)
        night_result = await service.run_once(bot=bot)

        # The event is persisted in the pending queue: nothing is sent and
        # nothing is marked notified during the night.
        assert night_result.notification_count == 0
        assert night_result.queued_notification_count == 1
        assert bot.messages == []
        assert store.mark_notified_calls == []
        assert len(pending_store.rows) == 1

        # Process restart mid-night: a fresh service instance over the same
        # persisted stores delivers the queued event as the morning digest,
        # then the same tick's fresh check pushes the new reply-hash-2 reply.
        morning_checker = FakeCheckService([_reply_found(hash_value="reply-hash-2")])
        morning_service = _service(morning_checker, store, pending_store=pending_store)
        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)
        morning_result = await morning_service.run_once(bot=bot)

        assert morning_result.notification_count == 2
        assert len(bot.messages) == 2
        assert "Доброе утро" in bot.messages[0]["text"]
        assert "Пока ничего не отправлено." in bot.messages[0]["text"]
        assert "Пока ничего не отправлено." in bot.messages[1]["text"]
        assert pending_store.rows == []
        assert pending_store.deleted_ids == [[1]]
        assert store.mark_notified_calls == [
            {"watch_id": 1, "supplier_message_hash": "reply-hash-1"},
            {"watch_id": 1, "supplier_message_hash": "reply-hash-2"},
        ]

    asyncio.run(run())


def test_background_watcher_attaches_draft_action_buttons_when_reply_saved() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=True)])
        service = _service(checker, store)
        bot = FakeBot()

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        markup = bot.messages[0]["kwargs"]["reply_markup"]
        assert [button.text for button in markup.inline_keyboard[0]] == [
            "Отправить",
            "Изменить",
            "Стоп",
        ]
        assert [button.callback_data for button in markup.inline_keyboard[0]] == [
            "watch_send:45",
            "watch_edit:45",
            "watch_stop:45",
        ]

    asyncio.run(run())


def test_background_watcher_no_buttons_when_draft_not_saved() -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        checker = FakeCheckService([_reply_found(suggested_reply_saved=False)])
        service = _service(checker, store)
        bot = FakeBot()

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert bot.messages[0]["kwargs"]["reply_markup"] is None

    asyncio.run(run())


class _CallbackMessage:
    def __init__(self, user_id: int = 42) -> None:
        self.chat = SimpleNamespace(id=user_id)
        self.edited_markups: list[dict[str, Any]] = []
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def edit_reply_markup(self, **kwargs: Any) -> None:
        self.edited_markups.append(kwargs)

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


class FakeCallback:
    def __init__(
        self,
        data: str,
        message: _CallbackMessage | None = None,
        user_id: int = 42,
        username: str | None = "watch_user",
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, username=username)
        self.message = message
        self.answers: list[dict[str, Any]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append({"text": text, "show_alert": show_alert})


class FakeReplyMessage:
    def __init__(self, text: str, reply_to_text: str, user_id: int = 42) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username="watch_user")
        self.chat = SimpleNamespace(id=user_id)
        self.reply_to_message = SimpleNamespace(text=reply_to_text)
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


class _RecordingOwnerLog:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []

    async def log_audit(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)

    async def log_audit_from_message(self, *args: Any, **kwargs: Any) -> None:
        self.audits.append(kwargs)


def test_watch_send_button_sends_approved_reply(monkeypatch) -> None:
    async def run() -> None:
        lease_releases: list[int] = []

        class _Lease:
            def release(self) -> None:
                lease_releases.append(1)

        class _Guard:
            async def try_acquire(self, **kwargs: Any) -> object:
                return _Lease()

        async def fake_issue(**kwargs: Any) -> Any:
            return SimpleNamespace(approval_token="token-1", draft_revision=2, draft_hash="hash-2")

        send_calls: list[dict[str, Any]] = []

        class _SendService:
            async def send_latest_pending_reply(self, **kwargs: Any) -> Any:
                send_calls.append(kwargs)
                return SimpleNamespace(
                    task_id=45,
                    sent=True,
                    final_result="sent",
                    error=None,
                    send_clicked=True,
                    send_verified_by="dom_click",
                    browser_profile_busy=False,
                    task=SimpleNamespace(),
                )

        owner_log = _RecordingOwnerLog()
        if bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", _Guard())
        monkeypatch.setattr(bot_module, "issue_pending_1688_send_approval", fake_issue)
        monkeypatch.setattr(bot_module, "send_1688_reply_service", _SendService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        message = _CallbackMessage()
        callback = FakeCallback("watch_send:45", message=message)
        await bot_module.watch_send_callback(callback)

        assert callback.answers == [{"text": "Отправляю поставщику…", "show_alert": False}]
        assert send_calls == [
            {
                "task_id": 45,
                "telegram_user_id": 42,
                "approval_token": "token-1",
                "approval_revision": 2,
                "approval_draft_hash": "hash-2",
            }
        ]
        assert lease_releases == [1]
        assert message.edited_markups == [{"reply_markup": None}]
        assert "✅ Отправил поставщику по заявке #45." in message.answers[0][0]
        assert owner_log.audits[0]["event_type"] == "1688_pending_reply_send_completed"
        assert owner_log.audits[0]["mode"] == "inline_button"
        assert owner_log.audits[0]["safe_guard_result"] == "human_approved_send"

    asyncio.run(run())


def test_watch_send_button_busy_chrome_reports_without_send(monkeypatch) -> None:
    async def run() -> None:
        class _BusyGuard:
            async def try_acquire(self, **kwargs: Any) -> None:
                return None

        class _ExplodingSendService:
            async def send_latest_pending_reply(self, **kwargs: Any) -> None:
                raise AssertionError("send must not run when the chrome lease is unavailable")

        owner_log = _RecordingOwnerLog()
        if bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", _BusyGuard())
        monkeypatch.setattr(bot_module, "send_1688_reply_service", _ExplodingSendService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        message = _CallbackMessage()
        callback = FakeCallback("watch_send:45", message=message)
        await bot_module.watch_send_callback(callback)

        assert "Сейчас уже выполняется другая операция 1688" in message.answers[0][0]
        assert message.edited_markups == [{"reply_markup": None}]
        assert owner_log.audits[0]["safe_guard_result"] == "not_sent"

    asyncio.run(run())


def test_watch_send_button_busy_browser_reports_without_send(monkeypatch) -> None:
    async def run() -> None:
        owner_log = _RecordingOwnerLog()
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        if not bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            await bot_module._NEGOTIATE_1688_BROWSER_LOCK.acquire()
        try:
            message = _CallbackMessage()
            callback = FakeCallback("watch_send:45", message=message)
            await bot_module.watch_send_callback(callback)
        finally:
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()

        assert "другая операция с браузером 1688" in message.answers[0][0]

    asyncio.run(run())


def test_watch_edit_button_asks_for_text_and_reply_saves_new_draft(monkeypatch) -> None:
    async def run() -> None:
        valid_calls: list[dict[str, Any]] = []

        async def fake_valid(**kwargs: Any) -> Any:
            valid_calls.append(kwargs)
            return SimpleNamespace(), {
                "supplier_message_hash": "hash-1",
                "supplier_reply_text": "price is 12",
                "supplier_messages": [{"text": "price is 12"}],
                "draft_kind": "reply",
                "target_url": None,
                "source_provenance": {"canonical_state_revision": 3},
                "canonical_state_revision": 3,
            }

        save_calls: list[dict[str, Any]] = []

        async def fake_save(**kwargs: Any) -> Any:
            save_calls.append(kwargs)
            return {"draft_revision": 3, "draft_hash": "hash-3"}

        owner_log = _RecordingOwnerLog()
        monkeypatch.setattr(bot_module, "get_valid_pending_1688_reply_suggestion", fake_valid)
        monkeypatch.setattr(bot_module, "save_pending_1688_reply_suggestion", fake_save)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        message = _CallbackMessage()
        callback = FakeCallback("watch_edit:45", message=message)
        await bot_module.watch_edit_callback(callback)

        assert valid_calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert callback.answers == [{"text": None, "show_alert": False}]
        ask_text, ask_kwargs = message.answers[0]
        assert "Напишите ваш ответ поставщику одним сообщением (заявка #45)." in ask_text
        assert isinstance(ask_kwargs["reply_markup"], bot_module.ForceReply)

        new_text = "Здравствуйте! Сколько стоит доставка в Казахстан?"
        reply = FakeReplyMessage(text=new_text, reply_to_text=ask_text)
        await bot_module.watch_edit_text_handler(reply)

        assert save_calls == [
            {
                "task_id": 45,
                "telegram_user_id": 42,
                "suggested_reply_text": new_text,
                "supplier_message_hash": "hash-1",
                "supplier_reply_text": "price is 12",
                "supplier_messages": [{"text": "price is 12"}],
                "draft_kind": "reply",
                "target_url": None,
                "source_provenance": {"canonical_state_revision": 3},
                "canonical_state_revision": 3,
            }
        ]
        confirm_text, confirm_kwargs = reply.answers[0]
        assert "черновик обновлён" in confirm_text
        buttons = [button.callback_data for button in confirm_kwargs["reply_markup"].inline_keyboard[0]]
        assert buttons == ["watch_send:45", "watch_edit:45", "watch_stop:45"]
        assert owner_log.audits[0]["event_type"] == "1688_watch_reply_edited"
        assert owner_log.audits[0]["metadata"]["draft_revision"] == 3

    asyncio.run(run())


def test_watch_edit_reply_stale_draft_is_refused(monkeypatch) -> None:
    async def run() -> None:
        async def fake_valid(**kwargs: Any) -> Any:
            return SimpleNamespace(), None

        async def exploding_save(**kwargs: Any) -> None:
            raise AssertionError("save must not run for a stale draft")

        monkeypatch.setattr(bot_module, "get_valid_pending_1688_reply_suggestion", fake_valid)
        monkeypatch.setattr(bot_module, "save_pending_1688_reply_suggestion", exploding_save)

        ask_text = f"{bot_module._WATCH_EDIT_ASK_PREFIX}45). Он заменит черновик."
        reply = FakeReplyMessage(text="мой текст", reply_to_text=ask_text)
        await bot_module.watch_edit_text_handler(reply)

        assert "уже устарел" in reply.answers[0][0]

    asyncio.run(run())


def test_watch_stop_button_disables_watch(monkeypatch) -> None:
    async def run() -> None:
        disable_calls: list[dict[str, Any]] = []

        class _WatchService:
            async def disable_watch(self, **kwargs: Any) -> Any:
                disable_calls.append(kwargs)
                return SimpleNamespace(status="watch_disabled")

        owner_log = _RecordingOwnerLog()
        monkeypatch.setattr(bot_module, "watch_1688_reply_service", _WatchService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        message = _CallbackMessage()
        callback = FakeCallback("watch_stop:45", message=message)
        await bot_module.watch_stop_callback(callback)

        assert disable_calls == [{"task_id": 45, "telegram_user_id": 42}]
        assert "Остановил слежку по заявке #45" in message.answers[0][0]
        assert message.edited_markups == [{"reply_markup": None}]
        assert owner_log.audits[0]["event_type"] == "1688_watch_stopped"
        assert owner_log.audits[0]["mode"] == "inline_button"

    asyncio.run(run())


# --- 2C-v2: the ZH draft carries its own RU translation in parentheses ------

_ZH_DRAFT = "感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。"
_RU_DRAFT = (
    "Спасибо за ответ. Возможна ли прямая доставка в Казахстан? "
    "Уточните, пожалуйста, точную цену."
)


def _outcome_with_pending_draft(**overrides: Any) -> Check1688ReplyOutcome:
    values: dict[str, Any] = dict(
        task_id=45,
        final_result="reply_found",
        supplier_name="SupplierX",
        offer_id="789",
        original_text="发不了",
        translation_ru="Не смогу.",
        summary_ru="Поставщик отказал.",
        suggested_reply_zh=_ZH_DRAFT,
        newest_incoming_hash="reply-hash-1",
        suggested_reply_saved=True,
        browser_started=True,
        canonical_state={
            "schema_version": 2,
            "task_id": 45,
            "pending_draft": {
                "chinese": _ZH_DRAFT,
                "russian": _RU_DRAFT,
                "addresses_requirement_ids": [
                    "requirement:sent_buyer_question:direct_kazakhstan_shipping"
                ],
                "based_on_state_revision": 1,
            },
        },
    )
    values.update(overrides)
    return Check1688ReplyOutcome(**values)


def test_reply_notification_appends_draft_russian_translation() -> None:
    from app.services.watch_1688_reply_service import (
        format_watch_1688_reply_notification,
    )

    text = format_watch_1688_reply_notification(_outcome_with_pending_draft())

    assert "✍️ Черновик ответа (кит.):" in text
    assert f"✍️ Черновик ответа (кит.):\n{_ZH_DRAFT}\n\n🌐 Перевод черновика:\n{_RU_DRAFT}" in text


def test_needs_approval_notification_appends_draft_russian_translation() -> None:
    from app.services.watch_1688_reply_service import (
        format_watch_1688_needs_approval_notification,
    )

    text = format_watch_1688_needs_approval_notification(
        _outcome_with_pending_draft(),
        message=_ZH_DRAFT,
        reason="automatic sending is disabled",
    )

    assert f"✍️ Черновик ответа (кит.):\n{_ZH_DRAFT}\n\n🌐 Перевод черновика:\n{_RU_DRAFT}" in text


def test_notifications_skip_translation_after_draft_edit() -> None:
    # [Изменить] replaced the draft text; the stored russian no longer
    # translates the new bytes — no parenthetical is safer than a wrong one.
    from app.services.watch_1688_reply_service import (
        format_watch_1688_needs_approval_notification,
    )

    edited = "好的，请问运费多少钱？"
    text = format_watch_1688_needs_approval_notification(
        _outcome_with_pending_draft(),
        message=edited,
        reason="automatic sending is disabled",
    )

    assert "(перевод:" not in text
    assert edited in text


def test_notifications_skip_translation_without_pending_draft() -> None:
    from app.services.watch_1688_reply_service import (
        format_watch_1688_reply_notification,
    )

    outcome = _outcome_with_pending_draft()
    object.__setattr__(outcome, "canonical_state", None)
    text = format_watch_1688_reply_notification(outcome)

    assert "(перевод:" not in text
    assert _ZH_DRAFT in text


# --- burnin-hf4: persisted pending-notification queue -----------------------


def _no_new_reply(task_id: int = 45) -> Check1688ReplyOutcome:
    return Check1688ReplyOutcome(
        task_id=task_id,
        final_result="no_new_reply",
        supplier_name="SupplierX",
        offer_id="789",
        browser_started=True,
    )


class _FailingBot:
    def __init__(self) -> None:
        self.calls = 0

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.calls += 1
        raise RuntimeError("telegram down")


def test_night_reply_survives_process_restart_and_digest_arrives_exactly_once(monkeypatch) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        pending_store = FakePendingNotificationStore()
        bot = FakeBot()

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: True)
        night_result = await _service(
            FakeCheckService([_reply_found()]), store, pending_store=pending_store
        ).run_once(bot=bot)
        assert night_result.queued_notification_count == 1
        assert bot.messages == []

        # Restart mid-night: fresh service instances, same persisted stores.
        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)
        morning_service = _service(FakeCheckService([_no_new_reply()]), store, pending_store=pending_store)
        first = await morning_service.run_once(bot=bot)

        assert first.notification_count == 1
        assert len(bot.messages) == 1
        assert "Доброе утро" in bot.messages[0]["text"]
        assert "Пока ничего не отправлено." in bot.messages[0]["text"]
        assert pending_store.rows == []
        assert pending_store.deleted_ids == [[1]]
        assert store.mark_notified_calls == [
            {"watch_id": 1, "supplier_message_hash": "reply-hash-1"}
        ]

        # Exactly once: the next tick delivers nothing more.
        second = await morning_service.run_once(bot=bot)
        assert second.notification_count == 0
        assert len(bot.messages) == 1

    asyncio.run(run())


def test_two_night_replies_deliver_one_bundled_digest_with_button_rows(monkeypatch) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch(), _watch(id=2, task_id=46)])
        pending_store = FakePendingNotificationStore()
        bot = FakeBot()

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: True)
        night_result = await _service(
            FakeCheckService(
                [
                    _reply_found(hash_value="hash-45", suggested_reply_saved=True),
                    _reply_found(hash_value="hash-46", task_id=46, suggested_reply_saved=True),
                ]
            ),
            store,
            pending_store=pending_store,
        ).run_once(bot=bot)
        assert night_result.queued_notification_count == 2
        assert bot.messages == []

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)
        morning_result = await _service(
            FakeCheckService(
                [
                    _reply_found(hash_value="hash-45", suggested_reply_saved=True),
                    _reply_found(hash_value="hash-46", task_id=46, suggested_reply_saved=True),
                ]
            ),
            store,
            pending_store=pending_store,
        ).run_once(bot=bot)

        # ONE bundled digest; the same-hash re-detections in the checks are
        # suppressed by the notification-hash dedup after the digest marks
        # both watches notified.
        assert morning_result.notification_count == 2
        assert len(bot.messages) == 1
        text = bot.messages[0]["text"]
        assert "Доброе утро! Новых ответов поставщиков за ночь: 2." in text
        assert "заявка #45" in text and "заявка #46" in text

        markup = bot.messages[0]["kwargs"]["reply_markup"]
        rows = markup.inline_keyboard
        assert [button.text for button in rows[0]] == ["Отправить #45", "Изменить #45", "Стоп #45"]
        assert [button.callback_data for button in rows[0]] == [
            "watch_send:45",
            "watch_edit:45",
            "watch_stop:45",
        ]
        assert [button.text for button in rows[1]] == ["Отправить #46", "Изменить #46", "Стоп #46"]

        assert pending_store.rows == []
        assert sorted(item["supplier_message_hash"] for item in store.mark_notified_calls) == [
            "hash-45",
            "hash-46",
        ]

    asyncio.run(run())


def test_daytime_reply_pushes_immediately_without_queue_row(monkeypatch) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        pending_store = FakePendingNotificationStore()
        service = _service(FakeCheckService([_reply_found()]), store, pending_store=pending_store)
        bot = FakeBot()

        result = await service.run_once(bot=bot)

        assert result.notification_count == 1
        assert result.queued_notification_count == 0
        assert len(bot.messages) == 1
        assert pending_store.rows == []
        assert pending_store.deleted_ids == []
        assert store.mark_notified_calls == [
            {"watch_id": 1, "supplier_message_hash": "reply-hash-1"}
        ]

    asyncio.run(run())


def test_digest_send_failure_keeps_pending_rows_for_retry(monkeypatch) -> None:
    async def run() -> None:
        store = FakeWatchStore([_watch()])
        pending_store = FakePendingNotificationStore()

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: True)
        await _service(
            FakeCheckService([_reply_found()]), store, pending_store=pending_store
        ).run_once(bot=FakeBot())
        assert len(pending_store.rows) == 1

        monkeypatch.setattr(watch_module, "_in_watch_quiet_hours", lambda now=None: False)
        morning_service = _service(FakeCheckService([_no_new_reply()]), store, pending_store=pending_store)

        first = await morning_service.run_once(bot=_FailingBot())
        assert first.notification_count == 0
        assert pending_store.deleted_ids == []
        assert len(pending_store.rows) == 1

        retry_bot = FakeBot()
        second = await morning_service.run_once(bot=retry_bot)
        assert second.notification_count == 1
        assert len(retry_bot.messages) == 1
        assert pending_store.rows == []

    asyncio.run(run())
