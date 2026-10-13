from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import get_watch_1688_reply_interval_seconds, settings
from app.db.repositories import (
    WATCH_1688_LIMIT_ALREADY_WATCHED,
    WATCH_1688_LIMIT_REACHED,
    Watch1688LimitReachedError,
    can_enable_1688_watch,
    clear_1688_reply_watch_error,
    delete_1688_pending_notifications,
    disable_1688_reply_watch,
    enable_1688_reply_watch,
    list_1688_pending_notifications,
    list_active_1688_reply_watches,
    mark_1688_reply_watch_checked,
    mark_1688_reply_watch_empty_check,
    mark_1688_reply_watch_error,
    mark_1688_reply_watch_notified,
    queue_1688_pending_notification,
    reset_1688_reply_watch_empty_count,
    set_1688_auto_pause,
)
from app.services.check_1688_reply_service import (
    Check1688ReplyOutcome,
    check_1688_reply_service,
)
from app.services.auto_1688_safety_service import auto_1688_safety_service
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.supplier_display import supplier_display_name
from app.services.heavy_job_guard import chrome_heavy_job_guard
from app.services.ux_message_text import (
    OLD_TRANSLATION_NOTE_RU,
    contains_chinese,
    details_line,
    human_error_pair,
)
from app.services.negotiation_summary_service import (
    STATUS_BLOCKED_BY_SUPPLIER,
    STATUS_NEEDS_MANUAL_REVIEW,
    STATUS_READY_FOR_USER_DECISION,
    STATUS_WAITING_SUPPLIER,
    NegotiationSummaryResult,
    missing_field_label_ru,
    negotiation_summary_service,
)
from app.services.security.sanitizer import sanitize_error
from app.services.send_1688_reply_service import (
    Send1688ReplyOutcome,
    send_1688_reply_service,
)
from app.services.send_1688_guard_service import (
    SEND_1688_AUTO_DISABLED_BEFORE_SEND,
    SEND_1688_STOPPED_BEFORE_SEND,
    SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
    SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
    SEND_1688_WATCH_DISABLED_BEFORE_SEND,
)

logger = logging.getLogger(__name__)

WATCH_ERROR_RESULTS = {
    "browser_profile_busy",
    "supplier_chat_url_missing",
    "supplier_chat_url_invalid",
    "chat_open_failed",
    "chat_not_loaded",
    "chat_not_ready",
    "login_required",
    "manual_action_required",
    "extraction_failed",
}


class WatchReplyChecker(Protocol):
    async def check_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        force_reanalyze: bool = False,
        visible_browser: bool | None = None,
        close_browser_after_check: bool = False,
    ) -> Check1688ReplyOutcome:
        ...

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        ...


class Auto1688SafetyEvaluator(Protocol):
    def evaluate_suggested_reply(self, suggested_reply: str | None, **context: Any) -> Any:
        ...


class Auto1688PendingReplySender(Protocol):
    async def send_latest_pending_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        close_browser_after_send: bool = False,
        is_auto_send: bool = False,
        from_watch_auto_path: bool = False,
    ) -> Send1688ReplyOutcome:
        ...


class Auto1688PauseRecorder(Protocol):
    async def __call__(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        reason: str,
        negotiation_status: str,
    ) -> Any:
        ...


class NegotiationSummaryBuilder(Protocol):
    async def build_1688_summary(self, *, task_id: int, telegram_user_id: int) -> NegotiationSummaryResult:
        ...


class WatchBot(Protocol):
    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        ...


@dataclass(frozen=True, slots=True)
class Watch1688CommandResult:
    task_id: int
    status: str
    watch: Any | None = None
    limit_decision: Any | None = None


@dataclass(frozen=True, slots=True)
class Watch1688RunResult:
    checked_count: int = 0
    notification_count: int = 0
    empty_notification_count: int = 0
    error_notification_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    transient_busy_count: int = 0
    auto_sent_count: int = 0
    needs_approval_count: int = 0
    queued_notification_count: int = 0


class Watch1688ReplyService:
    def __init__(
        self,
        *,
        check_service: WatchReplyChecker | None = None,
        interval_seconds: int | None = None,
        can_enable_watch_func=can_enable_1688_watch,
        enable_watch_func=enable_1688_reply_watch,
        disable_watch_func=disable_1688_reply_watch,
        list_watches_func=list_active_1688_reply_watches,
        mark_checked_func=mark_1688_reply_watch_checked,
        mark_empty_func=mark_1688_reply_watch_empty_check,
        mark_notified_func=mark_1688_reply_watch_notified,
        reset_empty_func=reset_1688_reply_watch_empty_count,
        mark_error_func=mark_1688_reply_watch_error,
        clear_error_func=clear_1688_reply_watch_error,
        auto_safety_service: Auto1688SafetyEvaluator | None = None,
        send_reply_service: Auto1688PendingReplySender | None = None,
        summary_service: NegotiationSummaryBuilder | None = None,
        pause_auto_func: Auto1688PauseRecorder | None = None,
        visible_browser: bool | None = None,
        close_browser_after_check: bool | None = None,
        auto_send_ambiguous_followup: bool | None = None,
        queue_pending_notification_func=None,
        list_pending_notifications_func=None,
        delete_pending_notifications_func=None,
    ) -> None:
        self._check_service = check_service or check_1688_reply_service
        self._auto_safety_service = auto_safety_service or auto_1688_safety_service
        self._send_reply_service = send_reply_service or send_1688_reply_service
        self._summary_service = summary_service or negotiation_summary_service
        self._pause_auto = pause_auto_func or set_1688_auto_pause
        self.interval_seconds = get_watch_1688_reply_interval_seconds(interval_seconds)
        self.visible_browser = settings.watch_1688_visible_browser if visible_browser is None else bool(visible_browser)
        self.close_browser_after_check = (
            settings.watch_1688_close_browser_after_check
            if close_browser_after_check is None
            else bool(close_browser_after_check)
        )
        self.auto_send_ambiguous_followup = _auto_send_ambiguous_followup_enabled(auto_send_ambiguous_followup)
        self._can_enable_watch = can_enable_watch_func
        self._enable_watch = enable_watch_func
        self._disable_watch = disable_watch_func
        self._list_watches = list_watches_func
        self._mark_checked = mark_checked_func
        self._mark_empty = mark_empty_func
        self._mark_notified = mark_notified_func
        self._reset_empty = reset_empty_func
        self._mark_error = mark_error_func
        self._clear_error = clear_error_func
        self._queue_pending_notification = queue_pending_notification_func or queue_1688_pending_notification
        self._list_pending_notifications = (
            list_pending_notifications_func or list_1688_pending_notifications
        )
        self._delete_pending_notifications = (
            delete_pending_notifications_func or delete_1688_pending_notifications
        )

    async def enable_watch(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        notify_empty: int | None = None,
    ) -> Watch1688CommandResult:
        limit_decision = await self._can_enable_watch(telegram_user_id=telegram_user_id, task_id=task_id)
        if not bool(getattr(limit_decision, "allowed", False)):
            return Watch1688CommandResult(
                task_id=task_id,
                status=getattr(limit_decision, "status", WATCH_1688_LIMIT_REACHED),
                limit_decision=limit_decision,
            )

        try:
            watch = await self._enable_watch(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                notify_empty_every=notify_empty,
            )
        except Watch1688LimitReachedError as exc:
            return Watch1688CommandResult(
                task_id=task_id,
                status=WATCH_1688_LIMIT_REACHED,
                limit_decision=exc.decision,
            )
        if watch is None:
            return Watch1688CommandResult(task_id=task_id, status="task_not_found")
        status = (
            "already_watched"
            if getattr(limit_decision, "status", None) == WATCH_1688_LIMIT_ALREADY_WATCHED
            else "watch_enabled"
        )
        return Watch1688CommandResult(task_id=task_id, status=status, watch=watch, limit_decision=limit_decision)

    async def disable_watch(self, *, task_id: int, telegram_user_id: int) -> Watch1688CommandResult:
        disabled = await self._disable_watch(task_id=task_id, telegram_user_id=telegram_user_id)
        if not disabled:
            return Watch1688CommandResult(task_id=task_id, status="not_watched")
        return Watch1688CommandResult(task_id=task_id, status="watch_disabled")

    async def list_user_watches(self, *, telegram_user_id: int) -> list[Any]:
        return await self._list_watches(telegram_user_id=telegram_user_id, limit=100)

    async def run_once(self, *, bot: WatchBot) -> Watch1688RunResult:
        watches = await self._list_watches(telegram_user_id=None, limit=1000)
        checked_count = 0
        notification_count = 0
        empty_notification_count = 0
        error_notification_count = 0
        failed_count = 0
        skipped_count = 0
        transient_busy_count = 0
        auto_sent_count = 0
        needs_approval_count = 0
        queued_notification_count = 0

        # burnin-hf4: the quiet-hours queue is persisted now.  The first tick
        # after the window delivers every queued night event as ONE digest
        # message per user (rows are deleted only after a successful send),
        # so the morning check's saved_check_context can no longer swallow
        # night replies.
        notification_count += await self._deliver_pending_notification_digests(
            bot=bot,
            watches=watches,
        )

        for watch in watches:
            watch_id = int(getattr(watch, "id", 0) or 0)
            task_id = int(getattr(watch, "task_id", 0) or 0)
            telegram_user_id = int(getattr(watch, "telegram_user_id", 0) or 0)
            chrome_lease = await chrome_heavy_job_guard.try_acquire(
                chrome_job_type="watch_1688_reply",
                task_id=task_id,
                user_id=telegram_user_id,
            )
            if chrome_lease is None:
                skipped_count += 1
                continue

            try:
                profile_lock = await acquire_1688_browser_profile_lock(
                    telegram_user_id=telegram_user_id,
                    wait_seconds=0,
                )
            except BaseException:
                chrome_lease.release()
                raise
            if not profile_lock.acquired:
                skipped_count += 1
                logger.info(
                    "watch_1688_reply_check_skipped_locked task_id=%s telegram_user_id=%s",
                    task_id,
                    telegram_user_id,
                )
                chrome_lease.release()
                continue

            try:
                try:
                    checked_count += 1
                    logger.info(
                        (
                            "watch_1688_reply_browser_lifecycle task_id=%s telegram_user_id=%s "
                            "watch_close_browser_after_check=%s watch_shared_driver_reuse_disabled=%s "
                            "watch_next_tick_will_reopen_browser=%s"
                        ),
                        task_id,
                        telegram_user_id,
                        _bool_text(self.close_browser_after_check),
                        _bool_text(self.close_browser_after_check),
                        _bool_text(self.close_browser_after_check),
                    )
                    outcome = await self._check_service.check_reply(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                        force_reanalyze=False,
                        visible_browser=self.visible_browser,
                        close_browser_after_check=self.close_browser_after_check,
                    )
                    logger.info(
                        (
                            "watch_1688_reply_browser_created task_id=%s telegram_user_id=%s "
                            "watch_browser_created_for_check=%s watch_shared_driver_reuse_disabled=%s"
                        ),
                        task_id,
                        telegram_user_id,
                        _bool_text(_watch_browser_created_for_check(outcome)),
                        _bool_text(self.close_browser_after_check),
                    )
                except Exception as exc:
                    failed_count += 1
                    logger.warning(
                        "watch_1688_reply_check_failed task_id=%s error=%s",
                        task_id,
                        sanitize_error(exc) or exc.__class__.__name__,
                    )
                    logger.info(
                        (
                            "watch_1688_reply_browser_created task_id=%s telegram_user_id=%s "
                            "watch_browser_created_for_check=false watch_shared_driver_reuse_disabled=%s"
                        ),
                        task_id,
                        telegram_user_id,
                        _bool_text(self.close_browser_after_check),
                    )
                    continue

                if outcome.final_result == "reply_found":
                    notification_hash = _notification_hash_for_outcome(outcome)
                    if notification_hash and notification_hash == getattr(
                        watch,
                        "last_notified_supplier_message_hash",
                        None,
                    ):
                        await self._reset_empty(watch_id=watch_id)
                        continue

                    notification_text, notification_status = await self._reply_found_notification(
                        outcome=outcome,
                        watch=watch,
                        telegram_user_id=telegram_user_id,
                    )
                    if _in_watch_quiet_hours():
                        # burnin-hf4: persist the event instead of relying on
                        # the untouched notification hash.  The same-tick check
                        # has already saved this reply into the task context,
                        # so the first morning tick would otherwise classify
                        # the chat as no_new_reply and the digest never fires.
                        await self._queue_pending_notification(
                            telegram_user_id=telegram_user_id,
                            task_id=task_id,
                            notification_hash=notification_hash,
                            notification_text=notification_text,
                            notification_metadata_json=json.dumps(
                                {
                                    "notification_status": notification_status,
                                    "has_draft_buttons": outcome.suggested_reply_saved is True,
                                },
                                ensure_ascii=False,
                            ),
                        )
                        logger.info(
                            "watch_1688_reply_notification_queued_quiet_hours task_id=%s telegram_user_id=%s notification_hash=%s",
                            task_id,
                            telegram_user_id,
                            notification_hash,
                        )
                        queued_notification_count += 1
                        await self._reset_empty(watch_id=watch_id)
                        continue
                    sent = await self._send_message(
                        bot=bot,
                        chat_id=telegram_user_id,
                        text=notification_text,
                        reply_markup=(
                            _draft_action_reply_markup(outcome.task_id)
                            if outcome.suggested_reply_saved is True
                            else None
                        ),
                    )
                    if sent:
                        notification_count += 1
                        if notification_status == "auto_sent":
                            auto_sent_count += 1
                        elif notification_status == "needs_approval":
                            needs_approval_count += 1
                        if notification_hash:
                            await self._mark_notified(
                                watch_id=watch_id,
                                supplier_message_hash=notification_hash,
                            )
                        else:
                            await self._reset_empty(watch_id=watch_id)
                    else:
                        failed_count += 1
                        await self._reset_empty(watch_id=watch_id)
                    continue

                if outcome.final_result == "no_new_reply":
                    empty_count = await self._mark_empty(watch_id=watch_id)
                    notify_empty = _notify_empty_for_watch(watch)
                    if notify_empty is not None and empty_count >= notify_empty:
                        sent = await self._send_message(
                            bot=bot,
                            chat_id=telegram_user_id,
                            text=format_watch_1688_empty_notification(
                                task_id=task_id,
                                notify_empty=notify_empty,
                            ),
                        )
                        if sent:
                            empty_notification_count += 1
                            await self._reset_empty(watch_id=watch_id)
                        else:
                            failed_count += 1
                    continue

                if outcome.final_result == "browser_profile_busy":
                    transient_busy_count += 1
                    error_key = _error_key_for_outcome(outcome)
                    logger.info(
                        "watch_1688_reply_browser_profile_busy_transient task_id=%s telegram_user_id=%s error_key=%s",
                        task_id,
                        telegram_user_id,
                        error_key,
                    )
                    await self._mark_error(watch_id=watch_id, error_key=error_key)
                    continue

                if outcome.final_result in WATCH_ERROR_RESULTS:
                    # 2C failure throttling: the first failure of an episode is
                    # journal-only; the push goes out on the second consecutive
                    # failure and stays silent for the rest of the episode.  A
                    # successful check clears last_error_key, which resets it.
                    error_key = _error_key_for_outcome(outcome)
                    stored_key, stored_streak, stored_pushed = _parse_watch_failure_state(
                        getattr(watch, "last_error_key", None)
                    )
                    streak = stored_streak + 1
                    if stored_pushed or streak < 2:
                        logger.info(
                            "watch_1688_reply_failure_journaled task_id=%s error_key=%s "
                            "streak=%s already_pushed=%s",
                            task_id,
                            error_key,
                            streak,
                            _bool_text(stored_pushed),
                        )
                        await self._mark_error(
                            watch_id=watch_id,
                            error_key=_encode_watch_failure_state(
                                error_key,
                                streak,
                                pushed=stored_pushed,
                            ),
                        )
                        continue

                    sent = await self._send_message(
                        bot=bot,
                        chat_id=telegram_user_id,
                        text=format_watch_1688_error_notification(outcome),
                    )
                    if sent:
                        error_notification_count += 1
                        await self._mark_error(
                            watch_id=watch_id,
                            error_key=_encode_watch_failure_state(
                                error_key,
                                streak,
                                pushed=True,
                            ),
                        )
                    else:
                        failed_count += 1
                        await self._mark_error(
                            watch_id=watch_id,
                            error_key=_encode_watch_failure_state(
                                error_key,
                                streak,
                                pushed=stored_pushed,
                            ),
                        )
                    continue

                await self._mark_checked(watch_id=watch_id)
            finally:
                try:
                    await self._cleanup_browser_after_check(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                    )
                finally:
                    try:
                        profile_lock.release()
                    finally:
                        chrome_lease.release()

        return Watch1688RunResult(
            checked_count=checked_count,
            notification_count=notification_count,
            empty_notification_count=empty_notification_count,
            error_notification_count=error_notification_count,
            failed_count=failed_count,
            skipped_count=skipped_count,
            transient_busy_count=transient_busy_count,
            auto_sent_count=auto_sent_count,
            needs_approval_count=needs_approval_count,
            queued_notification_count=queued_notification_count,
        )

    async def run_forever(self, *, bot: WatchBot) -> None:
        while True:
            try:
                # Delay the first check as well as later checks.  A process
                # restart must not turn one persisted watch into an immediate
                # Chrome-start retry loop.
                await asyncio.sleep(self.interval_seconds)
                await self.run_once(bot=bot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("watch_1688_reply_loop_failed error=%s", sanitize_error(exc) or exc.__class__.__name__)

    async def _send_message(
        self,
        *,
        bot: WatchBot,
        chat_id: int,
        text: str,
        reply_markup: Any | None = None,
    ) -> bool:
        # 3a-1b quiet hours: night ticks keep READING the supplier chat (the
        # notification-hash dedup acts as the queue — nothing is lost), but
        # Telegram pushes are deferred to the first tick after the window,
        # which delivers one morning digest per task.
        if _in_watch_quiet_hours():
            logger.info(
                "watch_1688_reply_push_deferred_quiet_hours chat_id=%s window=%02d:00-%02d:00",
                chat_id,
                WATCH_QUIET_HOURS_START_HOUR,
                WATCH_QUIET_HOURS_END_HOUR,
            )
            return False
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
            return True
        except Exception as exc:
            logger.warning("watch_1688_reply_telegram_send_failed chat_id=%s error=%s", chat_id, sanitize_error(exc))
            return False

    async def _deliver_pending_notification_digests(
        self,
        *,
        bot: WatchBot,
        watches: list[Any],
    ) -> int:
        # burnin-hf4: deliver every persisted quiet-hours event as ONE digest
        # message per user, then clear the delivered rows.  Exactly-once: a
        # failed send keeps the rows for the next tick; rows are deleted only
        # after send_message returned success.  Restarts can neither lose nor
        # silently duplicate queued events: the queue lives in the database.
        if _in_watch_quiet_hours():
            return 0
        pending = await self._list_pending_notifications()
        if not pending:
            return 0

        grouped: dict[int, list[Any]] = {}
        for event in pending:
            grouped.setdefault(int(getattr(event, "telegram_user_id", 0) or 0), []).append(event)

        watch_index = {
            (int(getattr(watch, "telegram_user_id", 0) or 0), int(getattr(watch, "task_id", 0) or 0)): int(
                getattr(watch, "id", 0) or 0
            )
            for watch in watches
        }

        delivered_events = 0
        for telegram_user_id, events in grouped.items():
            sent = await self._send_message(
                bot=bot,
                chat_id=telegram_user_id,
                text=format_watch_1688_pending_digest_notification(events),
                reply_markup=_digest_action_reply_markup(events),
            )
            if not sent:
                logger.warning(
                    "watch_1688_pending_digest_send_failed telegram_user_id=%s events=%s",
                    telegram_user_id,
                    len(events),
                )
                continue
            await self._delete_pending_notifications(
                ids=[
                    event_id
                    for event_id in (int(getattr(event, "id", 0) or 0) for event in events)
                    if event_id
                ]
            )
            delivered_events += len(events)
            logger.info(
                "watch_1688_pending_digest_delivered telegram_user_id=%s events=%s",
                telegram_user_id,
                len(events),
            )
            for event in events:
                event_hash = str(getattr(event, "notification_hash", "") or "")
                watch_id = watch_index.get(
                    (int(getattr(event, "telegram_user_id", 0) or 0), int(getattr(event, "task_id", 0) or 0))
                )
                if not event_hash or watch_id is None:
                    continue
                try:
                    await self._mark_notified(
                        watch_id=watch_id,
                        supplier_message_hash=event_hash,
                    )
                except Exception as exc:
                    logger.warning(
                        "watch_1688_pending_digest_mark_notified_failed watch_id=%s error=%s",
                        watch_id,
                        sanitize_error(exc) or exc.__class__.__name__,
                    )
        return delivered_events

    async def _cleanup_browser_after_check(self, *, task_id: int, telegram_user_id: int) -> None:
        if not self.close_browser_after_check:
            logger.info(
                (
                    "watch_1688_reply_browser_cleanup task_id=%s telegram_user_id=%s "
                    "watch_close_browser_after_check=false watch_browser_cleanup_attempted=false "
                    "watch_browser_cleanup_success=false watch_browser_cleanup_error= "
                    "watch_next_tick_will_reopen_browser=false"
                ),
                task_id,
                telegram_user_id,
            )
            return

        cleanup_success = False
        cleanup_error = ""
        try:
            cleanup_success = bool(await self._check_service.close_browser(telegram_user_id=telegram_user_id))
        except Exception as exc:
            cleanup_error = sanitize_error(exc) or exc.__class__.__name__

        logger.info(
            (
                "watch_1688_reply_browser_cleanup task_id=%s telegram_user_id=%s "
                "watch_close_browser_after_check=true watch_browser_cleanup_attempted=true "
                "watch_browser_cleanup_success=%s watch_browser_cleanup_error=%s "
                "watch_next_tick_will_reopen_browser=%s"
            ),
            task_id,
            telegram_user_id,
            _bool_text(cleanup_success),
            cleanup_error,
            _bool_text(cleanup_success),
        )

    async def _reply_found_notification(
        self,
        *,
        outcome: Check1688ReplyOutcome,
        watch: Any,
        telegram_user_id: int,
    ) -> tuple[str, str]:
        try:
            summary = await self._summary_service.build_1688_summary(
                task_id=outcome.task_id,
                telegram_user_id=telegram_user_id,
            )
        except Exception as exc:
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message=outcome.suggested_reply_zh or "",
                    reason=f"structured summary failed: {sanitize_error(exc) or exc.__class__.__name__}",
                ),
                "needs_approval",
            )

        if getattr(summary, "canonical_state_available", False) is not True:
            await self._pause_auto_1688(
                outcome=outcome,
                watch=watch,
                telegram_user_id=telegram_user_id,
                negotiation_status="canonical_state_unavailable",
            )
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message="",
                    reason="canonical negotiation state is unavailable or invalid",
                ),
                "needs_approval",
            )
        canonical_status = _clean_text(getattr(summary, "canonical_negotiation_status", None))
        if canonical_status not in {
            "needs_clarification",
            "needs_review",
            "requirements_confirmed",
        }:
            await self._pause_auto_1688(
                outcome=outcome,
                watch=watch,
                telegram_user_id=telegram_user_id,
                negotiation_status="canonical_status_invalid",
            )
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message="",
                    reason="canonical negotiation status is missing or invalid",
                ),
                "needs_approval",
            )
        summary_status = _clean_text(getattr(summary, "status", None))
        canonical_conflicts = getattr(summary, "canonical_conflicts", ()) or ()
        auto_enabled = _auto_1688_enabled_for_watch(watch=watch, outcome=outcome)
        pause_reason = _auto_1688_paused_reason_for_watch(watch=watch, outcome=outcome)
        aggressive_safe_send_candidate = (
            self.auto_send_ambiguous_followup
            and auto_enabled
            and not pause_reason
            and canonical_status in {
                "requirements_confirmed",
                "needs_review",
            }
        )
        if canonical_status == "requirements_confirmed":
            if not aggressive_safe_send_candidate:
                await self._pause_auto_1688(
                    outcome=outcome,
                    watch=watch,
                    telegram_user_id=telegram_user_id,
                    negotiation_status=canonical_status,
                )
                return format_watch_1688_ready_for_user_decision_notification(outcome, summary=summary), "needs_approval"
        if canonical_status == "needs_review" or canonical_conflicts:
            if not aggressive_safe_send_candidate:
                await self._pause_auto_1688(
                    outcome=outcome,
                    watch=watch,
                    telegram_user_id=telegram_user_id,
                    negotiation_status="needs_review" if canonical_status == "needs_review" else "canonical_conflict",
                )
                return format_watch_1688_needs_manual_review_notification(outcome, summary=summary), "needs_approval"
        if canonical_status == "needs_clarification" and summary_status == STATUS_WAITING_SUPPLIER:
            return format_watch_1688_waiting_supplier_notification(outcome, summary=summary), "draft"
        if canonical_status != "needs_clarification" and not aggressive_safe_send_candidate:
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message=outcome.suggested_reply_zh or "",
                    reason=f"canonical negotiation status is {canonical_status}",
                ),
                "needs_approval",
            )

        if not auto_enabled:
            return format_watch_1688_reply_notification(outcome), "draft"

        if pause_reason:
            return (
                format_watch_1688_auto_paused_notification(
                    outcome,
                    pause_reason=pause_reason,
                    negotiation_status=_last_negotiation_status_for_watch(watch=watch, outcome=outcome),
                ),
                "needs_approval",
            )

        suggested_reply = _authoritative_watch_draft_text(outcome.suggested_reply_zh)
        if not suggested_reply:
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message=suggested_reply,
                    reason="suggested reply is empty",
                ),
                "needs_approval",
            )

        if outcome.suggested_reply_saved is not True:
            return (
                format_watch_1688_needs_approval_notification(
                    outcome,
                    message=suggested_reply,
                    reason="pending suggested reply was not saved",
                ),
                "needs_approval",
            )

        return (
            format_watch_1688_needs_approval_notification(
                outcome,
                message=suggested_reply,
                reason="automatic sending is disabled until the safety classifier is implemented",
            ),
            "needs_approval",
        )

    async def _pause_auto_1688(
        self,
        *,
        outcome: Check1688ReplyOutcome,
        watch: Any,
        telegram_user_id: int,
        negotiation_status: str,
    ) -> None:
        if not _auto_1688_enabled_flag_for_watch(watch=watch, outcome=outcome):
            return

        reason = _pause_reason_for_negotiation_status(negotiation_status)
        try:
            task = await self._pause_auto(
                task_id=outcome.task_id,
                telegram_user_id=telegram_user_id,
                reason=reason,
                negotiation_status=negotiation_status,
            )
        except Exception as exc:
            logger.warning(
                "watch_1688_auto_pause_persist_failed task_id=%s status=%s error=%s",
                outcome.task_id,
                negotiation_status,
                sanitize_error(exc) or exc.__class__.__name__,
            )
            return

        task_for_watch = getattr(watch, "task", None) or getattr(outcome, "task", None)
        if task_for_watch is not None:
            task_for_watch.auto_1688_paused_reason = reason
            task_for_watch.last_negotiation_status = negotiation_status
            task_for_watch.auto_1688_paused_at = getattr(task, "auto_1688_paused_at", None)


def _watch_identity_line(outcome: Check1688ReplyOutcome) -> str:
    """Строка деталей сделки по эталону: 🏪 поставщик · 📦 товар <id>."""

    supplier = (
        supplier_display_name(outcome.supplier_name)
        or supplier_display_name(_supplier_name_for_task(outcome.task))
    )
    offer_id = outcome.offer_id or _offer_id_for_task(outcome.task) or ""
    parts: list[str] = []
    if supplier:
        parts.append(f"🏪 {supplier}")
    if offer_id:
        parts.append(f"📦 товар {offer_id}")
    return " · ".join(parts)


def format_watch_1688_reply_notification(outcome: Check1688ReplyOutcome) -> str:
    """Client-facing (Russian) notification: supplier replied, draft ready.

    UX-стандарт (docs/UX_STANDARD.md), эталон «Ответ поставщика (watch)»:
    статус → кто/что → контент с переводом → кратко → черновик с переводом →
    что делать.  Пустых секций нет; операторская диагностика остаётся в
    журнале; кнопки добавляет run loop, когда черновик сохранён.
    """
    draft_zh = _authoritative_watch_draft_text(outcome.suggested_reply_zh)
    draft_ru = _watch_draft_russian(outcome, draft_zh)
    original = _clean_text(outcome.original_text)
    translation = _clean_text(outcome.translation_ru)
    summary = _clean_text(outcome.summary_ru)

    sections = [f"🔔 Поставщик ответил — заявка #{outcome.task_id}"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    if original:
        sections.append("💬 Его сообщение (кит.):\n" + original)
        if translation:
            sections.append("🌐 Перевод:\n" + translation)
        elif contains_chinese(original):
            sections.append(OLD_TRANSLATION_NOTE_RU)
    if summary:
        sections.append("🧠 Кратко: " + summary)
    if draft_zh:
        sections.append("✍️ Черновик ответа (кит.):\n" + draft_zh)
        if draft_ru:
            sections.append("🌐 Перевод черновика:\n" + draft_ru)
        elif contains_chinese(draft_zh):
            sections.append(OLD_TRANSLATION_NOTE_RU)
        sections.append(
            "⏸ Пока ничего не отправлено.\n"
            f"▶️ Отправить: /send_1688_reply {outcome.task_id}"
        )
    else:
        sections.append("✍️ Черновика пока нет — соберу после проверки данных заявки.")
        sections.append("⏸ Пока ничего не отправлено.")
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_auto_sent_notification(
    outcome: Check1688ReplyOutcome,
    *,
    message: str,
    reason: str | None = None,
    sent_translation_ru: str = "",
) -> str:
    del reason
    supplier_message = _clean_text(outcome.original_text)
    sent_text = _clean_text(message)
    sent_ru = str(sent_translation_ru or "").strip()

    sections = [f"✅ Отправлено поставщику — заявка #{outcome.task_id} (авторежим)"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    if supplier_message:
        sections.append("💬 Его сообщение (кит.):\n" + supplier_message)
        translation = _clean_text(outcome.translation_ru)
        if translation:
            sections.append("🌐 Перевод:\n" + translation)
        elif contains_chinese(supplier_message):
            sections.append(OLD_TRANSLATION_NOTE_RU)
    if sent_text:
        sections.append("💬 Отправленное сообщение (кит.):\n" + sent_text)
        if sent_ru:
            sections.append("🌐 Перевод:\n" + sent_ru)
        elif contains_chinese(sent_text):
            sections.append(OLD_TRANSLATION_NOTE_RU)
    sections.append(
        "Это безопасный уточняющий вопрос: покупки, оплаты и подтверждения заказов не выполняются."
    )
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_needs_approval_notification(
    outcome: Check1688ReplyOutcome,
    *,
    message: str,
    reason: str,
) -> str:
    """Client-facing (Russian) notification: draft saved, awaiting approval.

    `reason` is kept for call-site stability (operator diagnostics stay in
    the journal), but is no longer rendered into the client text.
    """
    draft_zh = _authoritative_watch_draft_text(message)
    draft_ru = _watch_draft_russian(outcome, draft_zh)
    supplier_message = _clean_text(outcome.original_text)
    translation = _clean_text(outcome.translation_ru)

    sections = [f"🔔 Поставщик ответил — заявка #{outcome.task_id}"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    if supplier_message:
        sections.append("💬 Его сообщение (кит.):\n" + supplier_message)
        if translation:
            sections.append("🌐 Перевод:\n" + translation)
        elif contains_chinese(supplier_message):
            sections.append(OLD_TRANSLATION_NOTE_RU)
    if draft_zh:
        sections.append("✍️ Черновик ответа (кит.):\n" + draft_zh)
        if draft_ru:
            sections.append("🌐 Перевод черновика:\n" + draft_ru)
        elif contains_chinese(draft_zh):
            sections.append(OLD_TRANSLATION_NOTE_RU)
        sections.append("⏸ Пока ничего не отправлено — черновик ждёт подтверждения кнопкой ниже.")
    else:
        sections.append("✍️ Черновика пока нет — соберу при следующей проверке.")
        sections.append("⏸ Пока ничего не отправлено.")
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_auto_paused_notification(
    outcome: Check1688ReplyOutcome,
    *,
    pause_reason: str,
    negotiation_status: str | None = None,
) -> str:
    del negotiation_status
    sections = [f"⏸ Автоотправка на паузе — нужно твоё решение. Заявка #{outcome.task_id}"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    sections.append(
        f"Ничего не отправлено. Запусти проверку: /check {outcome.task_id} — "
        "пришлю свежий разбор и черновик."
    )
    sections.append(details_line(outcome.task_id, _one_line(pause_reason)))
    return "\n\n".join(sections)


def format_watch_1688_ready_for_user_decision_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    sections = [
        f"🔔 Поставщик ответил — заявка #{outcome.task_id}. Переговоры дошли до решения."
    ]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    detail = _summary_detail_text(summary, fallback=outcome.summary_ru)
    if detail:
        sections.append(detail)
    sections.append("Рекомендация: " + _summary_recommendation_text(summary))
    sections.append("⏸ Автоотправка на паузе, ничего не отправлено — решение за тобой.")
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_blocked_by_supplier_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    sections = [
        f"⚠️ Поставщик отказал — этот вариант поставки не подошёл. Заявка #{outcome.task_id}"
    ]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    sections.append("Причина: " + _blocked_supplier_reason(summary))
    detail = _summary_detail_text(summary, fallback=outcome.summary_ru)
    if detail:
        sections.append(detail)
    sections.append(
        "⏸ Автоотправка на паузе, ничего не отправлено. "
        "Можно поискать другого поставщика или продолжить вручную."
    )
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_needs_manual_review_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    draft_zh = _authoritative_watch_draft_text(outcome.suggested_reply_zh)
    if not draft_zh:
        draft_zh = _summary_pending_reply_text(summary)
    draft_ru = _watch_draft_russian(outcome, draft_zh) if draft_zh else ""
    supplier_message = _clean_text(outcome.original_text)
    translation = _clean_text(outcome.translation_ru)

    sections = [f"⚠️ Переговоры требуют твоего участия — заявка #{outcome.task_id}"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    if supplier_message:
        sections.append("💬 Его сообщение (кит.):\n" + supplier_message)
        if translation:
            sections.append("🌐 Перевод:\n" + translation)
        elif contains_chinese(supplier_message):
            sections.append(OLD_TRANSLATION_NOTE_RU)
    if draft_zh:
        sections.append("✍️ Черновик ответа (кит.):\n" + draft_zh)
        if draft_ru:
            sections.append("🌐 Перевод черновика:\n" + draft_ru)
        elif contains_chinese(draft_zh):
            sections.append(OLD_TRANSLATION_NOTE_RU)
        sections.append(
            "⏸ Ничего не отправлено. Проверь черновик и отправь его кнопкой "
            f"«Отправить» или командой /reply {outcome.task_id}."
        )
    else:
        sections.append("⏸ Ничего не отправлено: надёжного черновика пока нет.")
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_waiting_supplier_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    sections = [f"⏸ Жду ответа поставщика — заявка #{outcome.task_id}"]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    detail = _summary_detail_text(summary, fallback=outcome.summary_ru)
    if detail:
        sections.append(detail)
    sections.append("Поставщику ничего не отправлял.")
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_error_notification(outcome: Check1688ReplyOutcome) -> str:
    reason = str(outcome.error or outcome.final_result or "unknown").strip()
    sections = ["⚠️ Не получилось: не смог проверить чат поставщика в этот раз."]
    identity = _watch_identity_line(outcome)
    if identity:
        sections.append(identity)
    sections.append("🔄 Ничего не отправлено — попробую снова при следующей проверке.")
    sections.append(details_line(outcome.task_id, reason))
    return "\n\n".join(section for section in sections if section)


def format_watch_1688_empty_notification(*, task_id: int, notify_empty: int) -> str:
    return (
        f"⏸ Поставщик ещё не ответил — заявка #{task_id}.\n\n"
        f"Проверил {notify_empty} раз. Пока ничего не отправлено."
    )


def format_watch_1688_command_result(result: Watch1688CommandResult) -> str:
    if result.status == "watch_enabled":
        return (
            f"Заявка #{result.task_id}: слежение включено.\n"
            "Буду проверять ответ поставщика и напишу, когда будет что показать. "
            "Отправки без твоего подтверждения не будет."
        )

    if result.status == "already_watched":
        return f"Заявка #{result.task_id}: слежение уже включено."

    if result.status == WATCH_1688_LIMIT_REACHED:
        decision = result.limit_decision
        active_count = int(getattr(decision, "active_count", 0) or 0)
        max_allowed = int(getattr(decision, "max_allowed", 0) or 0)
        return (
            f"Достигнут лимит слежения: активно {active_count} из {max_allowed}.\n"
            "Остановите одну из заявок (/stop <номер>) и попробуйте снова. Слежение не включено."
        )

    if result.status == "watch_disabled":
        return f"Заявка #{result.task_id}: слежение выключено."

    if result.status == "not_watched":
        return f"Заявка #{result.task_id}: эта заявка не под слежкой."

    return f"Заявка #{result.task_id} не найдена."


def format_watch_1688_status(watches: list[Any]) -> str:
    if not watches:
        return "Сейчас я не слежу ни за одной заявкой."

    lines = ["Заявки под слежением:"]
    for watch in watches:
        task = getattr(watch, "task", None)
        task_id = int(getattr(watch, "task_id", 0) or 0)
        supplier = _supplier_name_for_task(task) or "неизвестно"
        offer_id = _offer_id_for_task(task) or "неизвестно"
        last_checked = getattr(watch, "last_checked_at", None)
        last_error = getattr(watch, "last_error_key", None)
        empty_count = _empty_count_for_watch(watch)
        last_checked_text = (
            local_display_datetime(last_checked).strftime("%Y-%m-%d %H:%M")
            if last_checked
            else "ещё не проверял"
        )
        lines.extend(
            [
                "",
                f"Заявка #{task_id}",
                f"Поставщик: {supplier}",
                f"Товар 1688: {offer_id}",
                f"Пустых проверок подряд: {empty_count}",
                f"Последняя проверка: {last_checked_text}",
            ]
        )
        if last_error:
            error_text, _, _ = _parse_watch_failure_state(last_error)
            mapped = human_error_pair(error_text or last_error)
            reason_text = mapped[0] if mapped else (error_text or last_error)
            lines.append(f"⚠️ Требует внимания: {reason_text}")
    return "\n".join(lines)


def _notification_hash_for_outcome(outcome: Check1688ReplyOutcome) -> str | None:
    if outcome.newest_incoming_hash:
        return outcome.newest_incoming_hash
    text = (outcome.original_text or "").strip()
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bool_text(value: bool) -> str:
    return "true" if value else "false"


def _auto_send_ambiguous_followup_enabled(override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    value = getenv("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP")
    if value is not None:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(getattr(settings, "auto_1688_send_ambiguous_followup", False))


def _watch_browser_created_for_check(outcome: Check1688ReplyOutcome) -> bool:
    return bool(getattr(outcome, "browser_started", False))


def _auto_1688_enabled_for_watch(*, watch: Any, outcome: Check1688ReplyOutcome) -> bool:
    return _auto_1688_enabled_flag_for_watch(watch=watch, outcome=outcome)


def _auto_1688_enabled_flag_for_watch(*, watch: Any, outcome: Check1688ReplyOutcome) -> bool:
    task = getattr(watch, "task", None) or outcome.task
    return bool(getattr(task, "auto_1688_enabled", False))


def _auto_1688_paused_reason_for_watch(*, watch: Any, outcome: Check1688ReplyOutcome) -> str:
    task = getattr(watch, "task", None) or outcome.task
    return _clean_text(getattr(task, "auto_1688_paused_reason", None))


def _last_negotiation_status_for_watch(*, watch: Any, outcome: Check1688ReplyOutcome) -> str:
    task = getattr(watch, "task", None) or outcome.task
    return _clean_text(getattr(task, "last_negotiation_status", None))


def _pause_reason_for_negotiation_status(status: str) -> str:
    return f"summary.status={_clean_text(status) or 'unknown'}"


def _latest_outgoing_message_for_auto(*, watch: Any, outcome: Check1688ReplyOutcome) -> str:
    task = getattr(watch, "task", None) or outcome.task
    check_context = _dict_value(getattr(task, "last_check_result_json", None))
    for key in ("last_outgoing_message_text", "outgoing_message_text", "waiting_for_supplier_reply_after_outgoing_text"):
        value = _clean_text(check_context.get(key))
        if value:
            return value

    pending = _dict_value(getattr(task, "pending_suggested_reply_json", None))
    value = _clean_text(pending.get("outgoing_message_text"))
    if value:
        return value

    return _clean_text(getattr(task, "sent_message_zh", None))


def _supplier_messages_for_auto(*, watch: Any, outcome: Check1688ReplyOutcome) -> list[dict[str, Any]]:
    task = getattr(watch, "task", None) or outcome.task
    pending = _dict_value(getattr(task, "pending_suggested_reply_json", None))
    pending_messages = pending.get("supplier_messages")
    if isinstance(pending_messages, list):
        return [dict(item) for item in pending_messages if isinstance(item, dict)]

    task_messages = getattr(task, "last_supplier_messages_json", None)
    if isinstance(task_messages, list):
        return [dict(item) for item in task_messages if isinstance(item, dict)]
    return []


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _auto_sent_reason_text(reason: str | None) -> str:
    text = _clean_text(reason)
    if text.startswith("Safe clarification question."):
        return text
    return "Safe clarification question. No purchase/payment/order confirmation."


def _auto_send_failed_reason(outcome: Send1688ReplyOutcome) -> str:
    if outcome.final_result in {
        SEND_1688_STOPPED_BEFORE_SEND,
        SEND_1688_AUTO_DISABLED_BEFORE_SEND,
        SEND_1688_WATCH_DISABLED_BEFORE_SEND,
        SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
        SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
    }:
        return "Автоотправка отменена: заявка уже остановлена или автоответы выключены."
    return _clean_text(outcome.final_result) or _clean_text(outcome.error) or "send_failed"


def _summary_detail_text(summary: Any, *, fallback: str | None = None) -> str:
    known = getattr(summary, "known_facts", None)
    missing = _summary_missing_fields(summary)
    lines: list[str] = []
    if known is not None:
        _append_fact_line(lines, "Запрошенное количество", getattr(known, "requested_quantity", None))
        _append_fact_line(lines, "Точная цена за единицу", getattr(known, "exact_unit_price", None))
        _append_fact_line(lines, "Общая стоимость", getattr(known, "total_price", None))
        _append_fact_line(lines, "Минимальный заказ", getattr(known, "moq", None))
        _append_shipping_lines(lines, known)
        _append_fact_line(lines, "Способ доставки", getattr(known, "shipping_method", None))
        _append_fact_line(lines, "Срок отправки", getattr(known, "shipping_time_dispatch_time", None))
        _append_fact_line(lines, "Вес посылки", getattr(known, "package_weight", None))
        _append_fact_line(lines, "Габариты посылки", getattr(known, "package_dimensions", None))
        _append_fact_line(lines, "Упаковка", getattr(known, "packaging_details", None))
        _append_fact_line(lines, "Наличие товара", getattr(known, "product_availability_stock", None))
        risk_notes = _string_list(getattr(known, "risk_notes", None))
        if risk_notes:
            lines.append(f"* Риски: {'; '.join(risk_notes[:4])}")
    if missing:
        missing_labels = ", ".join(missing_field_label_ru(field) for field in missing[:6])
        lines.append(f"* Не хватает данных: {missing_labels}")
    if not lines:
        fallback_text = _clean_text(fallback)
        if fallback_text:
            lines.append(f"* {fallback_text}")
    # UX-стандарт: пустых секций нет — без данных возвращаем пустую строку.
    return "\n".join(lines)


def _append_fact_line(lines: list[str], label: str, value: Any) -> None:
    text = _short_text(value, limit=240)
    if text:
        lines.append(f"* {label}: {text}")


def _append_shipping_lines(lines: list[str], known: Any) -> None:
    direct_refused = bool(getattr(known, "direct_international_shipping_refused", False))
    direct_available = getattr(known, "direct_international_shipping_available", None)
    if direct_refused:
        lines.append("* Прямая международная доставка: поставщик отказал")
    elif direct_available is True:
        lines.append("* Прямая международная доставка: доступна")
    elif direct_available is False:
        lines.append("* Прямая международная доставка: недоступна")

    forwarder_available = getattr(known, "china_warehouse_forwarder_available", None)
    if forwarder_available is True:
        lines.append("* Отправка через склад/карго в Китае: доступна")
    elif forwarder_available is False:
        lines.append("* Отправка через склад/карго в Китае: поставщик отказал")

    _append_fact_line(lines, "Доставка по Китаю", getattr(known, "china_domestic_shipping_cost", None))
    _append_fact_line(
        lines,
        "Доставка до Казахстана",
        getattr(known, "kazakhstan_international_shipping_cost", None),
    )


def _summary_missing_fields(summary: Any) -> list[str]:
    missing = getattr(summary, "missing_fields", None)
    return _string_list(getattr(missing, "fields", missing))


def _summary_pending_reply_text(summary: Any) -> str:
    pending = getattr(summary, "latest_pending_suggested_reply", None)
    if isinstance(pending, dict):
        text = pending.get("suggested_reply_text")
        return text if isinstance(text, str) and text else ""
    return ""


def _authoritative_watch_draft_text(value: object) -> str:
    return value if isinstance(value, str) and value else ""


def _draft_normalized_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", normalized)


def _pending_draft_mapping(outcome: Check1688ReplyOutcome) -> dict[str, Any]:
    """Canonical pending_draft as a mapping, from object or dict state."""

    state = getattr(outcome, "canonical_state", None)
    if state is None:
        return {}
    if hasattr(state, "to_dict") and callable(state.to_dict):
        state = state.to_dict()
    if isinstance(state, Mapping):
        pending = state.get("pending_draft")
    else:
        pending = getattr(state, "pending_draft", None)
        if pending is not None and hasattr(pending, "to_dict") and callable(pending.to_dict):
            pending = pending.to_dict()
    if isinstance(pending, Mapping):
        return dict(pending)
    if pending is None:
        return {}
    return {
        "russian": getattr(pending, "russian", None),
        "chinese": getattr(pending, "chinese", None),
    }


def _watch_draft_russian(outcome: Check1688ReplyOutcome, draft_zh: str) -> str:
    """Сохранённый русский перевод черновика (UX-стандарт).

    Приоритет: перевод, сделанный при создании черновика и сохранённый в
    negotiation_messages.message_ru (приходит в outcome.draft_message_ru);
    затем — bound pending_draft.russian из канонического состояния.
    """

    stored = str(getattr(outcome, "draft_message_ru", "") or "").strip()
    if stored:
        return stored
    return _bound_draft_russian(outcome, draft_zh)


def _bound_draft_russian(outcome: Check1688ReplyOutcome, draft_zh: str) -> str:
    """Русский текст из канонического pending_draft, привязанный к этим байтам.

    The canonical pending_draft composes russian together with the chinese
    template, so its russian translates the draft by construction.  The
    normalized-key binding refuses a stale russian after the buyer edited the
    draft text ([Изменить] flow): no translation is safer than a wrong one.
    """

    draft_zh = draft_zh or ""
    if not draft_zh:
        return ""
    pending = _pending_draft_mapping(outcome)
    if not pending:
        return ""
    russian = _clean_text(pending.get("russian"))
    chinese = _clean_text(pending.get("chinese"))
    if not russian or not chinese:
        return ""
    if _draft_normalized_key(chinese) != _draft_normalized_key(draft_zh):
        return ""
    return russian


def _draft_russian_parenthetical(outcome: Check1688ReplyOutcome, draft_zh: str) -> str:
    """Совместимый обёртка: «(перевод: «…»)» поверх _bound_draft_russian."""

    russian = _bound_draft_russian(outcome, draft_zh)
    return f"\n(перевод: «{russian}»)" if russian else ""


def _summary_recommendation_text(summary: Any) -> str:
    return (
        _short_text(getattr(summary, "recommended_next_step", None), limit=700)
        or "Проверьте вручную, прежде что-либо отправлять."
    )


def _blocked_supplier_reason(summary: Any) -> str:
    known = getattr(summary, "known_facts", None)
    if known is not None:
        direct_refused = bool(getattr(known, "direct_international_shipping_refused", False))
        forwarder_available = getattr(known, "china_warehouse_forwarder_available", None)
        if direct_refused and forwarder_available is False:
            return "Поставщик отказал и в прямую международную доставку, и в отправку через склад/карго в Китае."
        if direct_refused and forwarder_available is not True:
            return "Поставщик отказал в прямой международной доставке, и другой рабочий путь доставки пока не подтверждён."
        risk_notes = _string_list(getattr(known, "risk_notes", None))
        if risk_notes:
            return _short_text(risk_notes[0], limit=300) or "Поставщик может не подойти для этой заявки."
    return _summary_recommendation_text(summary) or "Поставщик может не подойти для этой заявки."


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = []
    rendered: list[str] = []
    for item in values:
        text = _short_text(item, limit=300)
        if text:
            rendered.append(text)
    return rendered


def _short_text(value: Any, *, limit: int) -> str:
    text = " ".join(_clean_text(value).split())
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _supplier_name_for_outcome(outcome: Check1688ReplyOutcome) -> str:
    return (
        supplier_display_name(outcome.supplier_name)
        or supplier_display_name(_supplier_name_for_task(outcome.task))
        or "unknown"
    )


def _offer_id_for_outcome(outcome: Check1688ReplyOutcome) -> str:
    return outcome.offer_id or _offer_id_for_task(outcome.task) or "unknown"


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _one_line(value: Any) -> str:
    return " ".join(_clean_text(value).split()) or "автоотправка остановлена защитной проверкой"


def _error_key_for_outcome(outcome: Check1688ReplyOutcome) -> str:
    reason = (outcome.error or outcome.final_result or "unknown").strip()
    return f"{outcome.final_result}:{reason}"[:255]


def _parse_watch_failure_state(stored: Any) -> tuple[str, int, bool]:
    """Decode last_error_key payloads written by _encode_watch_failure_state.

    Legacy/plain keys decode as streak 0, not pushed — the next failure then
    starts a fresh episode at streak 1 (journal-only), so the throttle turns
    on gracefully after deploy.
    """

    raw = str(stored or "")
    separator = raw.rfind("|")
    if separator <= 0 or len(raw) - separator < 3:
        return raw, 0, False
    flag = raw[separator + 1]
    digits = raw[separator + 2 :]
    if flag not in {"f", "p"} or not digits.isdigit():
        return raw, 0, False
    return raw[:separator], int(digits), flag == "p"


def _encode_watch_failure_state(error_key: str, streak: int, *, pushed: bool) -> str:
    key = error_key[: 255 - 12]
    return f"{key}|{'p' if pushed else 'f'}{max(1, int(streak))}"


# 3a-1b: client-facing quiet hours.  Watch ticks keep RUNNING inside the
# window (chat reading continues, nothing is lost), but Telegram pushes are
# deferred to the first tick after the window ends.  v1 = fixed server-time
# window as a global constant (server runs in the client's timezone).
WATCH_QUIET_HOURS_START_HOUR = 22
WATCH_QUIET_HOURS_END_HOUR = 8


def _in_watch_quiet_hours_at(hour: int) -> bool:
    return hour >= WATCH_QUIET_HOURS_START_HOUR or hour < WATCH_QUIET_HOURS_END_HOUR


def _in_watch_quiet_hours(now: datetime | None = None) -> bool:
    return _in_watch_quiet_hours_at((now or datetime.now()).hour)


def local_display_datetime(value: object | None) -> object | None:
    # burn-in-hf1: client/operator-facing times render in the server-local
    # clock (Asia/Almaty on deployments) - the same clock the quiet-hours
    # window above uses. DB columns hold UTC and SQLite hands back naive
    # datetimes, so a naive value is UTC here, never local. Display-only:
    # stored values stay untouched.
    if not hasattr(value, "tzinfo"):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone()


# burnin-hf4: persisted quiet-hours digest.  Night reply events are stored
# in watch_1688_pending_notifications; the first tick after the window
# bundles ALL of them into ONE Telegram message per user and clears the
# delivered rows.  Duplicate info beats lost info: an event the user already
# consumed via a manual /check still shows up in the morning digest.
WATCH_1688_DIGEST_SEPARATOR = "———"
WATCH_1688_DIGEST_MAX_TEXT_LENGTH = 3900


def format_watch_1688_pending_digest_notification(events: list[Any]) -> str:
    blocks = [_clean_text(getattr(event, "notification_text", "")) for event in events]
    blocks = [block for block in blocks if block] or ["(ночное событие без текста)"]
    if len(blocks) == 1:
        header = "Доброе утро! За ночь накопился новый ответ поставщика:"
    else:
        header = f"Доброе утро! Новых ответов поставщиков за ночь: {len(blocks)}."
    block_budget = max(
        400,
        (WATCH_1688_DIGEST_MAX_TEXT_LENGTH - len(header)) // len(blocks)
        - len(WATCH_1688_DIGEST_SEPARATOR)
        - 4,
    )
    blocks = [_clamp_digest_block_text(block, block_budget) for block in blocks]
    return header + "\n\n" + f"\n\n{WATCH_1688_DIGEST_SEPARATOR}\n\n".join(blocks)


def _clamp_digest_block_text(block: str, budget: int) -> str:
    if len(block) <= budget:
        return block
    return block[: max(1, budget - 1)].rstrip() + "…"


def _digest_action_reply_markup(events: list[Any]) -> InlineKeyboardMarkup | None:
    # One keyboard for the whole digest: a row of draft buttons per queued
    # event that saved a draft.  Callback payloads stay task-scoped and the
    # send path re-validates the pending draft server-side on every press.
    draft_events = [
        event
        for event in events
        if _pending_notification_metadata(event).get("has_draft_buttons") is True
    ]
    if not draft_events:
        return None
    labeled = len(draft_events) > 1
    inline_keyboard = []
    for event in draft_events:
        task_id = int(getattr(event, "task_id", 0) or 0)
        suffix = f" #{task_id}" if labeled else ""
        inline_keyboard.append(
            [
                InlineKeyboardButton(text=f"Отправить{suffix}", callback_data=f"watch_send:{task_id}"),
                InlineKeyboardButton(text=f"Изменить{suffix}", callback_data=f"watch_edit:{task_id}"),
                InlineKeyboardButton(text=f"Стоп{suffix}", callback_data=f"watch_stop:{task_id}"),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=inline_keyboard)


def _pending_notification_metadata(event: Any) -> dict[str, Any]:
    raw = getattr(event, "notification_metadata_json", None)
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _draft_action_reply_markup(task_id: int) -> InlineKeyboardMarkup:
    # Buttons on a saved-draft notification.  The send path re-validates the
    # pending draft server-side on every press, so a stale keyboard can never
    # send an outdated or already-sent text.
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Отправить", callback_data=f"watch_send:{task_id}"),
                InlineKeyboardButton(text="Изменить", callback_data=f"watch_edit:{task_id}"),
                InlineKeyboardButton(text="Стоп", callback_data=f"watch_stop:{task_id}"),
            ]
        ]
    )


def _notify_empty_for_watch(watch: Any | None) -> int | None:
    # 3a-1a: event-only notifications for EVERY watch (product decision
    # 2026-10-02: "всех на умный режим").  Periodic still_waiting pings are
    # retired, so persisted notify_empty_every values — including rows enabled
    # before this change — are inert; the no_new_reply branch in run_once
    # keeps its shape and simply never fires.
    return None


def _empty_count_for_watch(watch: Any | None) -> int:
    try:
        return max(0, int(getattr(watch, "consecutive_empty_checks", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _offer_id_for_task(task: Any | None) -> str | None:
    if task is None:
        return None
    for attr in ("supplier_chat_url", "product_url", "supplier_url"):
        offer_id = _offer_id_from_url(getattr(task, attr, None))
        if offer_id:
            return offer_id
    return None


def _offer_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(str(raw_url))
    path = parsed.path or ""
    marker = "/offer/"
    if marker in path:
        value = path.split(marker, 1)[1].split("/", 1)[0].split(".", 1)[0]
        if value.isdigit():
            return value
    params = parse_qs(parsed.query)
    for key in ("offerId", "offer_id", "itemId", "item_id"):
        value = params.get(key, [None])[0]
        if value and str(value).isdigit():
            return str(value)
    return None


def _supplier_name_for_task(task: Any | None) -> str | None:
    if task is None:
        return None
    for attr in ("supplier_name", "supplier_id"):
        value = getattr(task, attr, None)
        if value:
            return supplier_display_name(str(value))

    parsed = urlparse(str(getattr(task, "supplier_chat_url", None) or ""))
    params = parse_qs(parsed.query)
    for key in ("targetLoginId", "touid", "loginId"):
        value = params.get(key, [None])[0]
        if value:
            return supplier_display_name(unquote(str(value)))
    return None


watch_1688_reply_service = Watch1688ReplyService(close_browser_after_check=True)
