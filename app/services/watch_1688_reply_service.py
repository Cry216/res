from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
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
    disable_1688_reply_watch,
    enable_1688_reply_watch,
    list_active_1688_reply_watches,
    mark_1688_reply_watch_checked,
    mark_1688_reply_watch_empty_check,
    mark_1688_reply_watch_error,
    mark_1688_reply_watch_notified,
    reset_1688_reply_watch_empty_count,
    set_1688_auto_pause,
)
from app.services.check_1688_reply_service import (
    Check1688ReplyOutcome,
    check_1688_reply_service,
)
from app.services.auto_1688_safety_service import auto_1688_safety_service
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.heavy_job_guard import chrome_heavy_job_guard
from app.services.negotiation_summary_service import (
    STATUS_BLOCKED_BY_SUPPLIER,
    STATUS_NEEDS_MANUAL_REVIEW,
    STATUS_READY_FOR_USER_DECISION,
    STATUS_WAITING_SUPPLIER,
    NegotiationSummaryResult,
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
                    error_key = _error_key_for_outcome(outcome)
                    if error_key == getattr(watch, "last_error_key", None):
                        await self._mark_checked(watch_id=watch_id)
                        continue

                    sent = await self._send_message(
                        bot=bot,
                        chat_id=telegram_user_id,
                        text=format_watch_1688_error_notification(outcome),
                    )
                    if sent:
                        error_notification_count += 1
                        await self._mark_error(watch_id=watch_id, error_key=error_key)
                    else:
                        failed_count += 1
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


def format_watch_1688_reply_notification(outcome: Check1688ReplyOutcome) -> str:
    """Client-facing (Russian) notification: supplier replied, draft ready.

    The `reason` operator diagnostics stay in the journal; the client sees
    plain language only.  Buttons are attached by the run loop when a
    draft is saved.
    """
    supplier = outcome.supplier_name or "неизвестный поставщик"
    offer_id = outcome.offer_id or "unknown"
    translation = outcome.translation_ru or "Перевод недоступен — попробую ещё раз при следующей проверке."
    summary = outcome.summary_ru or "Краткое содержание недоступно."
    suggested_reply = _authoritative_watch_draft_text(outcome.suggested_reply_zh)
    draft_section = (
        "Черновик вашего ответа:\n"
        f"{suggested_reply}\n\n"
        if suggested_reply
        else "Готового черновика пока нет — бот подготовит его после проверки данных заявки.\n\n"
    )
    return (
        f"Поставщик ответил по заявке #{outcome.task_id} ({supplier}, товар {offer_id}).\n\n"
        "Ответ поставщика:\n"
        f"{outcome.original_text or ''}\n\n"
        "Перевод:\n"
        f"{translation}\n\n"
        "Кратко:\n"
        f"{summary}\n\n"
        f"{draft_section}"
        "Пока ничего не отправлено."
    )


def format_watch_1688_auto_sent_notification(
    outcome: Check1688ReplyOutcome,
    *,
    message: str,
    reason: str | None = None,
) -> str:
    reason_text = _auto_sent_reason_text(reason)
    return (
        f"Task ID: {outcome.task_id}\n"
        "Status: auto_sent\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        f"Supplier reply: {_clean_text(outcome.original_text)}\n\n"
        f"Auto-sent message: {_clean_text(message)}\n\n"
        "Reason:\n"
        f"{reason_text}\n\n"
        "Message was sent automatically because auto mode is enabled."
    )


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
    suggested_reply = _authoritative_watch_draft_text(message)
    supplier = _supplier_name_for_outcome(outcome)
    if suggested_reply:
        return (
            f"Поставщик ответил по заявке #{outcome.task_id} ({supplier}).\n\n"
            "Ответ поставщика:\n"
            f"{_clean_text(outcome.original_text)}\n\n"
            "Черновик вашего ответа:\n"
            f"{suggested_reply}\n\n"
            "Ничего не отправлено — черновик ждёт подтверждения кнопкой ниже."
        )
    return (
        f"Поставщик ответил по заявке #{outcome.task_id} ({supplier}).\n\n"
        "Ответ поставщика:\n"
        f"{_clean_text(outcome.original_text)}\n\n"
        "Готового черновика нет — бот подготовит его при следующей проверке.\n"
        "Ничего не отправлено."
    )


def format_watch_1688_auto_paused_notification(
    outcome: Check1688ReplyOutcome,
    *,
    pause_reason: str,
    negotiation_status: str | None = None,
) -> str:
    status_line = _clean_text(negotiation_status) or "unknown"
    return (
        f"Task ID: {outcome.task_id}\n"
        "Status: auto_paused\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        f"Pause reason: {_one_line(pause_reason)}\n"
        f"Last negotiation status: {status_line}\n\n"
        "No message was sent. Run a fresh /check_1688_reply before approving a current draft."
    )


def format_watch_1688_ready_for_user_decision_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    return (
        f"Task ID: {outcome.task_id}\n"
        f"Status: {STATUS_READY_FOR_USER_DECISION}\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        "Negotiation summary:\n"
        f"{_summary_detail_text(summary, fallback=outcome.summary_ru)}\n\n"
        f"Recommendation: {_summary_recommendation_text(summary)}\n\n"
        "Auto mode paused. No message was sent."
    )


def format_watch_1688_blocked_by_supplier_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    return (
        f"Task ID: {outcome.task_id}\n"
        f"Status: {STATUS_BLOCKED_BY_SUPPLIER}\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        f"Reason: {_blocked_supplier_reason(summary)}\n\n"
        "Negotiation summary:\n"
        f"{_summary_detail_text(summary, fallback=outcome.summary_ru)}\n\n"
        "Recommendation:\n"
        "Find another supplier or review manually.\n\n"
        "Auto mode paused. No message was sent."
    )


def format_watch_1688_needs_manual_review_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    suggested_reply = _authoritative_watch_draft_text(outcome.suggested_reply_zh)
    if not suggested_reply:
        suggested_reply = _summary_pending_reply_text(summary)
    approval = (
        f"No message was sent. Use /send_1688_reply {outcome.task_id} to approve manually."
        if suggested_reply
        else "No message was sent. No integrity-valid draft is available to approve."
    )
    return (
        f"Task ID: {outcome.task_id}\n"
        f"Status: {STATUS_NEEDS_MANUAL_REVIEW}\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        f"Supplier reply: {_clean_text(outcome.original_text)}\n\n"
        f"Suggested reply: {suggested_reply or 'not available'}\n\n"
        "Reason:\n"
        "Negotiation requires manual review.\n\n"
        f"{approval}"
    )


def format_watch_1688_waiting_supplier_notification(
    outcome: Check1688ReplyOutcome,
    *,
    summary: Any,
) -> str:
    return (
        f"Task ID: {outcome.task_id}\n"
        f"Status: {STATUS_WAITING_SUPPLIER}\n"
        f"Supplier: {_supplier_name_for_outcome(outcome)}\n"
        f"Offer ID: {_offer_id_for_outcome(outcome)}\n\n"
        f"Negotiation summary: {_summary_detail_text(summary, fallback=outcome.summary_ru)}\n\n"
        "No message was sent to the supplier."
    )


def format_watch_1688_error_notification(outcome: Check1688ReplyOutcome) -> str:
    supplier_line = f"Supplier: {outcome.supplier_name}\n" if outcome.supplier_name else ""
    offer_line = f"Offer ID: {outcome.offer_id}\n" if outcome.offer_id else ""
    return (
        f"Task ID: {outcome.task_id}\n"
        f"Status: {outcome.final_result}\n"
        f"{supplier_line}"
        f"{offer_line}\n"
        "Watch mode could not check this supplier chat right now.\n"
        f"Reason: {outcome.error or outcome.final_result}\n\n"
        "No message was sent to the supplier."
    )


def format_watch_1688_empty_notification(*, task_id: int, notify_empty: int) -> str:
    return (
        f"Task ID: {task_id}\n"
        "Status: still_waiting\n"
        f"Checked {notify_empty} times. No new supplier reply yet.\n\n"
        "No message was sent to the supplier."
    )


def format_watch_1688_command_result(result: Watch1688CommandResult) -> str:
    if result.status == "watch_enabled":
        notify_empty = _notify_empty_for_watch(result.watch)
        return (
            f"Task ID: {result.task_id}\n"
            "Status: watch_enabled\n"
            f"notify_empty={notify_empty if notify_empty is not None else 'off'}\n\n"
            "Watch mode is read-only unless /auto_1688_on is enabled for this task."
        )

    if result.status == "already_watched":
        notify_empty = _notify_empty_for_watch(result.watch)
        return (
            f"Task ID: {result.task_id}\n"
            "Status: already_watched\n"
            f"notify_empty={notify_empty if notify_empty is not None else 'off'}\n\n"
            "Watch was already enabled for this task."
        )

    if result.status == WATCH_1688_LIMIT_REACHED:
        decision = result.limit_decision
        active_count = int(getattr(decision, "active_count", 0) or 0)
        max_allowed = int(getattr(decision, "max_allowed", 0) or 0)
        return (
            f"Task ID: {result.task_id}\n"
            "Status: watch_limit_reached\n"
            f"Active watches: {active_count}/{max_allowed}\n\n"
            "No watch was enabled."
        )

    if result.status == "watch_disabled":
        return f"Task ID: {result.task_id}\nStatus: watch_disabled"

    if result.status == "not_watched":
        return f"Task ID: {result.task_id}\nStatus: not_watched"

    return f"Task ID: {result.task_id}\nStatus: task_not_found"


def format_watch_1688_status(watches: list[Any]) -> str:
    if not watches:
        return "No 1688 reply watches enabled."

    lines = ["Watched 1688 tasks:"]
    for watch in watches:
        task = getattr(watch, "task", None)
        task_id = int(getattr(watch, "task_id", 0) or 0)
        supplier = _supplier_name_for_task(task) or "unknown"
        offer_id = _offer_id_for_task(task) or "unknown"
        last_checked = getattr(watch, "last_checked_at", None)
        last_error = getattr(watch, "last_error_key", None)
        notify_empty = _notify_empty_for_watch(watch)
        empty_count = _empty_count_for_watch(watch)
        lines.extend(
            [
                "",
                f"Task ID: {task_id}",
                f"Supplier: {supplier}",
                f"Offer ID: {offer_id}",
                f"notify_empty={notify_empty if notify_empty is not None else 'off'}",
                f"consecutive_empty_checks={empty_count}",
                f"Last checked: {last_checked.isoformat() if last_checked else 'never'}",
            ]
        )
        if last_error:
            lines.append(f"Last watch status: {last_error}")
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
        _append_fact_line(lines, "Requested quantity", getattr(known, "requested_quantity", None))
        _append_fact_line(lines, "Exact unit price", getattr(known, "exact_unit_price", None))
        _append_fact_line(lines, "Total price", getattr(known, "total_price", None))
        _append_fact_line(lines, "MOQ", getattr(known, "moq", None))
        _append_shipping_lines(lines, known)
        _append_fact_line(lines, "Shipping method", getattr(known, "shipping_method", None))
        _append_fact_line(lines, "Dispatch time", getattr(known, "shipping_time_dispatch_time", None))
        _append_fact_line(lines, "Package weight", getattr(known, "package_weight", None))
        _append_fact_line(lines, "Package dimensions", getattr(known, "package_dimensions", None))
        _append_fact_line(lines, "Packaging details", getattr(known, "packaging_details", None))
        _append_fact_line(lines, "Product availability", getattr(known, "product_availability_stock", None))
        risk_notes = _string_list(getattr(known, "risk_notes", None))
        if risk_notes:
            lines.append(f"* Risks: {'; '.join(risk_notes[:4])}")
    if missing:
        lines.append(f"* Missing: {', '.join(missing[:6])}")
    if not lines:
        fallback_text = _clean_text(fallback)
        if fallback_text:
            lines.append(f"* {fallback_text}")
    return "\n".join(lines) if lines else "* No structured facts saved yet."


def _append_fact_line(lines: list[str], label: str, value: Any) -> None:
    text = _short_text(value, limit=240)
    if text:
        lines.append(f"* {label}: {text}")


def _append_shipping_lines(lines: list[str], known: Any) -> None:
    direct_refused = bool(getattr(known, "direct_international_shipping_refused", False))
    direct_available = getattr(known, "direct_international_shipping_available", None)
    if direct_refused:
        lines.append("* Direct international shipping: refused")
    elif direct_available is True:
        lines.append("* Direct international shipping: available")
    elif direct_available is False:
        lines.append("* Direct international shipping: not available")

    forwarder_available = getattr(known, "china_warehouse_forwarder_available", None)
    if forwarder_available is True:
        lines.append("* China warehouse/freight forwarder: available")
    elif forwarder_available is False:
        lines.append("* China warehouse/freight forwarder: refused")

    _append_fact_line(lines, "China domestic shipping cost", getattr(known, "china_domestic_shipping_cost", None))
    _append_fact_line(
        lines,
        "Kazakhstan international shipping cost",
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


def _summary_recommendation_text(summary: Any) -> str:
    return _short_text(getattr(summary, "recommended_next_step", None), limit=700) or "Review manually before sending anything."


def _blocked_supplier_reason(summary: Any) -> str:
    known = getattr(summary, "known_facts", None)
    if known is not None:
        direct_refused = bool(getattr(known, "direct_international_shipping_refused", False))
        forwarder_available = getattr(known, "china_warehouse_forwarder_available", None)
        if direct_refused and forwarder_available is False:
            return "Supplier refused direct international shipping and China warehouse/freight-forwarder shipping."
        if direct_refused and forwarder_available is not True:
            return "Supplier refused direct international shipping and no usable alternate shipping path is confirmed."
        risk_notes = _string_list(getattr(known, "risk_notes", None))
        if risk_notes:
            return _short_text(risk_notes[0], limit=300) or "Supplier may not be suitable for this task."
    return _summary_recommendation_text(summary) or "Supplier may not be suitable for this task."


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
    return outcome.supplier_name or _supplier_name_for_task(outcome.task) or "unknown"


def _offer_id_for_outcome(outcome: Check1688ReplyOutcome) -> str:
    return outcome.offer_id or _offer_id_for_task(outcome.task) or "unknown"


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _one_line(value: Any) -> str:
    return " ".join(_clean_text(value).split()) or "safety gate blocked auto-send"


def _error_key_for_outcome(outcome: Check1688ReplyOutcome) -> str:
    reason = (outcome.error or outcome.final_result or "unknown").strip()
    return f"{outcome.final_result}:{reason}"[:255]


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
            return str(value)

    parsed = urlparse(str(getattr(task, "supplier_chat_url", None) or ""))
    params = parse_qs(parsed.query)
    for key in ("targetLoginId", "touid", "loginId"):
        value = params.get(key, [None])[0]
        if value:
            return unquote(str(value))
    return None


watch_1688_reply_service = Watch1688ReplyService(close_browser_after_check=True)
