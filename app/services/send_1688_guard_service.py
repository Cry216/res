from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.db.models import NegotiationTaskStatus
from app.db.repositories import get_1688_reply_watch, get_negotiation_task

SEND_1688_ALLOWED_BEFORE_SEND = "allowed"
SEND_1688_STOPPED_BEFORE_SEND = "stopped_before_send"
SEND_1688_AUTO_DISABLED_BEFORE_SEND = "auto_disabled_before_send"
SEND_1688_WATCH_DISABLED_BEFORE_SEND = "watch_disabled_before_send"
SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND = "task_not_active_before_send"
SEND_1688_TASK_NOT_FOUND_BEFORE_SEND = "task_not_found_before_send"

TaskLoader = Callable[..., Awaitable[Any | None]]
WatchLoader = Callable[..., Awaitable[Any | None]]


@dataclass(frozen=True, slots=True)
class Send1688BeforeSendDecision:
    allowed: bool
    blocked: bool
    status: str
    reason: str
    task_status: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "allowed": self.allowed,
            "blocked": self.blocked,
            "status": self.status,
            "reason": self.reason,
        }
        if self.task_status is not None:
            payload["task_status"] = self.task_status
        return payload


async def check_1688_send_allowed_before_send(
    *,
    task_id: int,
    telegram_user_id: int,
    is_auto_send: bool = True,
    from_watch_auto_path: bool = True,
    task_loader: TaskLoader | None = None,
    watch_loader: WatchLoader | None = None,
) -> Send1688BeforeSendDecision:
    load_task = task_loader or get_negotiation_task
    load_watch = watch_loader or get_1688_reply_watch

    task = await load_task(task_id=task_id)
    if task is None or int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
        return _blocked(
            SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
            "task not found for telegram_user_id",
        )

    task_status = _task_status(task)
    watch = await load_watch(task_id=task_id, telegram_user_id=telegram_user_id)
    watch_enabled = bool(watch is not None and getattr(watch, "enabled", False))
    auto_enabled = bool(getattr(task, "auto_1688_enabled", False))
    task_is_active = _is_active_1688_reply_task_status(task_status)

    if _is_stopped_before_send(
        task_status=task_status,
        task_is_active=task_is_active,
        auto_enabled=auto_enabled,
        watch_enabled=watch_enabled,
        is_auto_send=is_auto_send,
        from_watch_auto_path=from_watch_auto_path,
    ):
        return _blocked(
            SEND_1688_STOPPED_BEFORE_SEND,
            "task was stopped before send",
            task_status=task_status,
        )

    if not task_is_active:
        return _blocked(
            SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
            "task is not active before send",
            task_status=task_status,
        )

    if is_auto_send and not auto_enabled:
        return _blocked(
            SEND_1688_AUTO_DISABLED_BEFORE_SEND,
            "auto mode is disabled before send",
            task_status=task_status,
        )

    if from_watch_auto_path and not watch_enabled:
        return _blocked(
            SEND_1688_WATCH_DISABLED_BEFORE_SEND,
            "watch is disabled before send",
            task_status=task_status,
        )

    return Send1688BeforeSendDecision(
        allowed=True,
        blocked=False,
        status=SEND_1688_ALLOWED_BEFORE_SEND,
        reason="send allowed before send",
        task_status=task_status,
    )


def _blocked(status: str, reason: str, *, task_status: str | None = None) -> Send1688BeforeSendDecision:
    return Send1688BeforeSendDecision(
        allowed=False,
        blocked=True,
        status=status,
        reason=reason,
        task_status=task_status,
    )


def _task_status(task: Any) -> str:
    return str(getattr(task, "status", "") or "").strip()


def _is_active_1688_reply_task_status(status: str) -> bool:
    normalized = status.casefold()
    return normalized in {
        NegotiationTaskStatus.SENT.value,
        NegotiationTaskStatus.PERFECT_MATCH.value.casefold(),
    }


def _is_explicit_stopped_status(status: str) -> bool:
    return status.casefold() in {"stopped", "stop", "cancelled", "canceled"}


def _is_stopped_before_send(
    *,
    task_status: str,
    task_is_active: bool,
    auto_enabled: bool,
    watch_enabled: bool,
    is_auto_send: bool,
    from_watch_auto_path: bool,
) -> bool:
    if _is_explicit_stopped_status(task_status):
        return True
    return task_is_active and is_auto_send and from_watch_auto_path and not auto_enabled and not watch_enabled
