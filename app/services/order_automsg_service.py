"""Order automsg worker: scan unpaid 1688 orders, send the two client-approved
Chinese templates (MSG1 immediately, MSG2 after ORDER_MSG2_DELAY_MIN), and
stop there — the client handles the rest of the chat himself.  Attaching the
reply watcher (drafts, reply pushes) is opt-in via ORDER_AUTOMSG_WATCH_ENABLED
(default OFF, client spec 20.10: nothing but the two scripted messages).

MSG1 goes through the EXISTING saved-chat UC path (send_saved_1688_chat_message_with_uc)
using the chat URL extracted from the order list row (supplier cell hrefs, with
a bounded click fallback in the scanner); no composer is opened from the product
page and no new composer is written.

Safety posture:
- ORDER_AUTOMSG_ENABLED (default false) is the master switch;
- ORDER_AUTOMSG_DRY_RUN (default true) makes every cycle read-only: found
  orders are logged, no message is ever composed or sent, no status flips;
- template texts are the client's verbatim approval and must never be edited;
- every send is preceded by a conditional claim UPDATE, so a restart can never
  re-send a template (at-most-once per template per order).

Loop shape mirrors Watch1688ReplyService.run_forever: sleep-first ticks, one
browser session per user guarded by chrome_heavy_job_guard + the profile lock,
and a cycle that can never take the bot process down.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from app.core.config import ADMIN_TELEGRAM_IDS
from app.core.order_flags import (
    OrderAutomsgFlags,
    get_order_automsg_flags,
    parse_order_quiet_hours,
)
from app.db import order_automsg_repositories as order_automsg_repos
from app.db.models import NegotiationTaskStatus
from app.db.order_automsg_models import AutoOrderJobStatus
from app.db.repositories import create_negotiation_task
from app.browser.order_list_1688 import OrderListReadResult, UcOrderListScanner
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.heavy_job_guard import chrome_heavy_job_guard
from app.services.order_list_parser import chat_url_with_offer_id, parse_order_list_html
from app.services.security.sanitizer import sanitize_error
from app.services.supplier_display import supplier_display_name

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_LIST_FIXTURE_PATH = ROOT_DIR / "tests" / "fixtures" / "order_list_sample.html"
ORDER_LIST_ARCHIVE_DIR = ROOT_DIR / "data" / "diagnostics" / "order_list"
ORDER_LIST_ARCHIVE_KEEP_COUNT = 10

ADMIN_ALERT_THROTTLE_SECONDS = 6 * 60 * 60

MAX_SEND_ATTEMPTS_PER_ORDER = 3
DEFAULT_INTER_SEND_PAUSE_SECONDS: tuple[float, float] = (120.0, 240.0)

# Client-approved verbatim templates (do not edit, do not translate).
MSG1_TEXT = "您好，我已经下了订单。请问有库存吗？麻烦您帮我确认一下订单。谢谢！"
MSG2_TEXT = "可以给我一个友好的折扣和免运费吗？谢谢您的帮助"

# Display-only Russian renderings for NegotiationTask bookkeeping (the client
# sees these in task summaries; the supplier always receives the verbatim
# Chinese templates above).
MSG1_RU_TEXT = "Здравствуйте, я оформил заказ. Есть ли товар в наличии? Пожалуйста, подтвердите заказ. Спасибо!"
MSG2_RU_TEXT = "Можете дать дружелюбную скидку и бесплатную доставку? Спасибо за помощь!"


class OrderListScanner(Protocol):
    async def read_order_list(self, *, telegram_user_id: int) -> OrderListReadResult:
        ...


class AutomsgBot(Protocol):
    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        ...


@dataclass(frozen=True, slots=True)
class OrderSendOutcome:
    success: bool
    final_result: str = ""
    error: str | None = None
    supplier_chat_url: str | None = None
    outgoing_message_text: str | None = None
    needs_auth: bool = False
    browser_profile_busy: bool = False


class OrderTemplateSender(Protocol):
    async def send_saved_chat_message(
        self, *, chat_url: str, telegram_user_id: int, message_text: str
    ) -> OrderSendOutcome:
        ...


class ChatHeaderVerifier(Protocol):
    async def read_active_contact_name(
        self, *, chat_url: str, telegram_user_id: int
    ) -> str | None:
        ...


class UcChatHeaderVerifier:
    """Read-only chat header check for MSG2 (supplier-name match)."""

    async def read_active_contact_name(
        self, *, chat_url: str, telegram_user_id: int
    ) -> str | None:
        from app.browser.hello_1688 import read_1688_chat_messages_with_uc

        read_result = await read_1688_chat_messages_with_uc(
            chat_url=chat_url,
            user_id=telegram_user_id,
            limit=5,
        )
        if not bool(getattr(read_result, "success", False)):
            return None
        return getattr(read_result, "active_contact_text", None) or None


class UcOrderTemplateSender:
    """Real sender over the existing UC saved-chat path (hello_1688).

    Only invoked when the feature is explicitly enabled AND dry-run is off;
    the profile lock is re-acquired re-entrantly inside the same cycle task.
    The saved-chat send already verifies the own-bubble, so no new composer
    is written here.
    """

    async def send_saved_chat_message(
        self, *, chat_url: str, telegram_user_id: int, message_text: str
    ) -> OrderSendOutcome:
        from app.browser.hello_1688 import send_saved_1688_chat_message_with_uc

        result = await send_saved_1688_chat_message_with_uc(
            chat_url=chat_url,
            user_id=telegram_user_id,
            message_text=message_text,
        )
        return OrderSendOutcome(
            success=bool(result.success and result.message_sent),
            final_result=result.final_result,
            error=result.error,
            supplier_chat_url=result.supplier_chat_url,
            outgoing_message_text=result.outgoing_message_text
            or result.exact_outgoing_message_text,
            needs_auth=bool(result.needs_auth),
            browser_profile_busy=bool(result.browser_profile_busy),
        )


@dataclass(frozen=True, slots=True)
class OrderCycleResult:
    telegram_user_id: int
    scanned: bool = False
    found_count: int = 0
    inserted_new: int = 0
    is_initial_backlog: bool = False
    login_required: bool = False
    profile_busy: bool = False
    parse_failed: bool = False
    error: str | None = None
    msg1_dry_run_count: int = 0
    msg1_attempted: int = 0
    msg1_sent: int = 0
    msg1_failed: int = 0
    msg2_dry_run_count: int = 0
    msg2_attempted: int = 0
    msg2_sent: int = 0
    msg2_failed: int = 0
    skipped_count: int = 0
    daily_budget_left: int | None = None


def row_to_job_payload(row: Any) -> dict[str, Any]:
    """Map a ParsedOrderRow to the repository payload (columns of auto_order_jobs)."""

    return {
        "order_id": str(getattr(row, "order_id", "") or "").strip(),
        "supplier_name": getattr(row, "supplier_name", None),
        "supplier_touid": getattr(row, "supplier_touid", None),
        "chat_url": getattr(row, "chat_url", None),
        "product_url": getattr(row, "product_url", None),
        "shop_url": getattr(row, "shop_url", None),
        "amount_text": getattr(row, "amount_text", None),
        "currency": getattr(row, "currency", None),
    }


def _apply_resolved_chat_urls(rows: list[Any], resolved: dict[str, str]) -> list[Any]:
    """Fill rows missing a chat link from the scanner's click-fallback results."""

    if not resolved:
        return rows
    filled: list[Any] = []
    for row in rows:
        chat_url = str(getattr(row, "chat_url", "") or "").strip()
        if not chat_url:
            chat_url = str(resolved.get(str(getattr(row, "order_id", "") or ""), "") or "").strip()
            if chat_url:
                row = replace(row, chat_url=chat_url)
        filled.append(row)
    return filled


def _supplier_key(job: Any) -> str:
    """Identity used to decide whether the next send needs an inter-supplier pause."""

    for value in (
        str(getattr(job, "supplier_name", "") or "").strip(),
        str(getattr(job, "chat_url", "") or "").strip(),
        str(getattr(job, "product_url", "") or "").strip(),
        str(getattr(job, "shop_url", "") or "").strip(),
        str(getattr(job, "order_id", "") or "").strip(),
    ):
        if value:
            return value
    return str(getattr(job, "id", "") or "")


def _in_quiet_window(window: tuple[int, int], now: datetime | None = None) -> bool:
    start_hour, end_hour = window
    hour = (now or datetime.now()).hour
    return hour >= start_hour or hour < end_hour


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _normalized_name(value: str) -> str:
    collapsed = supplier_display_name(value)
    return re.sub(r"\s+", "", str(collapsed or "")).casefold()


def _names_match(expected: str, actual: str) -> bool:
    """Lenient containment match: chat headers often append site suffixes."""

    expected_key = _normalized_name(expected)
    actual_key = _normalized_name(actual)
    if not expected_key or not actual_key:
        return False
    return expected_key in actual_key or actual_key in expected_key


def _expected_name_candidates(job: Any) -> list[str]:
    """Supplier names the chat header may legitimately show for this job.

    Rows created by the pre-f4002c7 backlog build carry a Russian display
    name in supplier_name (it was translated at creation), while the chat
    header shows the Chinese shop name — comparing only supplier_name made
    every legacy job fail as supplier_name_mismatch before MSG2 (prod
    incident 19.10).  The check therefore accepts, in order: supplier_name_cn
    (authoritative CN name filled by the repair script), supplier_name (CN
    for rows created by the current parser), and the touid suffix
    (cnalichn<nick> -> nick).  Matching itself stays the lenient containment
    of _names_match.
    """

    candidates: list[str] = []
    for raw in (
        getattr(job, "supplier_name_cn", None),
        getattr(job, "supplier_name", None),
    ):
        value = str(raw or "").strip()
        if value and value not in candidates:
            candidates.append(value)
    touid = str(getattr(job, "supplier_touid", "") or "").strip()
    if touid:
        suffix = supplier_display_name(touid).strip()
        if suffix and suffix not in candidates:
            candidates.append(suffix)
    return candidates


class OrderAutomsgService:
    def __init__(
        self,
        *,
        scanner: OrderListScanner | None = None,
        sender: OrderTemplateSender | None = None,
        header_verifier: ChatHeaderVerifier | None = None,
        insert_found_orders_func=None,
        list_enabled_users_func=None,
        get_user_settings_func=None,
        list_jobs_func=None,
        claim_msg1_func=None,
        confirm_msg1_func=None,
        revert_msg1_failed_func=None,
        claim_msg2_func=None,
        revert_msg2_failed_func=None,
        count_sends_today_func=None,
        mark_vanished_func=None,
        create_negotiation_task_func=None,
        enable_watch_func=None,
        inter_send_pause_seconds: tuple[float, float] = DEFAULT_INTER_SEND_PAUSE_SECONDS,
        random_func=None,
        fixture_path: Path | None = None,
        archive_dir: Path | None = None,
    ) -> None:
        from app.services.watch_1688_reply_service import watch_1688_reply_service

        self._scanner = scanner or UcOrderListScanner()
        self._sender = sender or UcOrderTemplateSender()
        self._header_verifier = header_verifier or UcChatHeaderVerifier()
        self._insert_found_orders = insert_found_orders_func or order_automsg_repos.insert_found_orders
        self._list_enabled_users = list_enabled_users_func or order_automsg_repos.list_enabled_users
        self._get_user_settings = get_user_settings_func or order_automsg_repos.get_user_settings
        self._list_jobs = list_jobs_func or order_automsg_repos.list_jobs
        self._claim_msg1 = claim_msg1_func or order_automsg_repos.claim_msg1
        self._confirm_msg1 = confirm_msg1_func or order_automsg_repos.confirm_msg1
        self._revert_msg1_failed = revert_msg1_failed_func or order_automsg_repos.revert_msg1_failed
        self._claim_msg2 = claim_msg2_func or order_automsg_repos.claim_msg2
        self._revert_msg2_failed = revert_msg2_failed_func or order_automsg_repos.revert_msg2_failed
        self._count_sends_today = count_sends_today_func or order_automsg_repos.count_sends_today
        self._mark_vanished = mark_vanished_func or order_automsg_repos.mark_vanished_jobs_skipped
        self._create_negotiation_task = create_negotiation_task_func or create_negotiation_task
        self._enable_watch = enable_watch_func or watch_1688_reply_service.enable_watch
        self._fixture_path = fixture_path or ORDER_LIST_FIXTURE_PATH
        self._archive_dir = archive_dir or ORDER_LIST_ARCHIVE_DIR
        self._admin_alert_sent_at: dict[str, float] = {}
        self._inter_send_pause_seconds = (
            max(0.0, float(inter_send_pause_seconds[0])),
            max(0.0, float(inter_send_pause_seconds[1])),
        )
        self._random_func = random_func

    @property
    def interval_seconds(self) -> int:
        return get_order_automsg_flags().scan_interval_min * 60

    async def run_forever(self, *, bot: AutomsgBot | None) -> None:
        while True:
            try:
                # Sleep first, like the reply watcher: a restart must not turn
                # the persisted backlog into an immediate browser burst.
                flags = get_order_automsg_flags()
                await asyncio.sleep(flags.scan_interval_min * 60)
                if not flags.enabled:
                    continue
                await self.run_once(bot=bot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "order_automsg_loop_failed error=%s",
                    sanitize_error(exc) or exc.__class__.__name__,
                )

    async def run_once(self, *, bot: AutomsgBot | None = None) -> dict[int, OrderCycleResult]:
        flags = get_order_automsg_flags()
        if not flags.enabled:
            logger.info("order_automsg_skipped_disabled")
            return {}
        results: dict[int, OrderCycleResult] = {}
        for telegram_user_id in await self._list_enabled_users():
            results[telegram_user_id] = await self.run_cycle_for_user(
                telegram_user_id=telegram_user_id,
                bot=bot,
            )
        return results

    async def run_cycle_for_user(
        self,
        *,
        telegram_user_id: int,
        bot: AutomsgBot | None = None,
        scanner: OrderListScanner | None = None,
    ) -> OrderCycleResult:
        flags = get_order_automsg_flags()
        settings_row = await self._get_user_settings(telegram_user_id=telegram_user_id)
        if settings_row is None or not bool(getattr(settings_row, "enabled", False)):
            logger.info(
                "order_automsg_skipped_user_disabled telegram_user_id=%s",
                telegram_user_id,
            )
            return OrderCycleResult(telegram_user_id=telegram_user_id)

        lease = await chrome_heavy_job_guard.try_acquire(
            chrome_job_type="order_automsg",
            user_id=telegram_user_id,
        )
        if lease is None:
            logger.info(
                "order_automsg_chrome_busy telegram_user_id=%s",
                telegram_user_id,
            )
            return OrderCycleResult(telegram_user_id=telegram_user_id, profile_busy=True)

        try:
            profile_lock = await acquire_1688_browser_profile_lock(
                telegram_user_id=telegram_user_id,
                wait_seconds=0,
            )
            if not profile_lock.acquired:
                logger.info(
                    "order_automsg_profile_busy telegram_user_id=%s",
                    telegram_user_id,
                )
                return OrderCycleResult(telegram_user_id=telegram_user_id, profile_busy=True)
            try:
                return await self._run_cycle_locked(
                    telegram_user_id=telegram_user_id,
                    bot=bot,
                    flags=flags,
                    scanner=scanner or self._scanner,
                )
            finally:
                profile_lock.release()
        finally:
            lease.release()

    async def _run_cycle_locked(
        self,
        *,
        telegram_user_id: int,
        bot: AutomsgBot | None,
        flags: OrderAutomsgFlags,
        scanner: OrderListScanner,
    ) -> OrderCycleResult:
        started_monotonic = time.monotonic()
        read = await scanner.read_order_list(telegram_user_id=telegram_user_id)
        elapsed = round(time.monotonic() - started_monotonic, 3)

        if read.login_required:
            logger.warning(
                "order_automsg_login_required telegram_user_id=%s final_result=%s",
                telegram_user_id,
                read.final_result,
            )
            await self._alert_admin(
                bot=bot,
                key=f"login_required:{telegram_user_id}",
                text=(
                    "Order automsg: клиент %s не подключён к 1688 (login_required). "
                    "Скан заказов пропущен, сообщения не отправлялись."
                    % telegram_user_id
                ),
            )
            return OrderCycleResult(
                telegram_user_id=telegram_user_id,
                login_required=True,
                error="login_required",
            )

        if not read.success:
            logger.warning(
                "order_automsg_scan_failed telegram_user_id=%s final_result=%s error=%s screenshot=%s",
                telegram_user_id,
                read.final_result,
                read.error,
                read.screenshot_saved_path,
            )
            await self._alert_admin(
                bot=bot,
                key=f"scan_failed:{telegram_user_id}",
                text=(
                    "Order automsg: не удалось открыть список заказов для клиента %s "
                    "(%s). Скриншот: %s. Сообщения не отправлялись."
                    % (telegram_user_id, read.error, read.screenshot_saved_path or "-")
                ),
            )
            return OrderCycleResult(
                telegram_user_id=telegram_user_id,
                error=read.error or read.final_result,
            )

        html = read.html
        await asyncio.to_thread(self._store_html, html, flags.dry_run)

        rows = parse_order_list_html(html)
        rows = _apply_resolved_chat_urls(
            rows,
            dict(getattr(read, "resolved_chat_urls", None) or {}),
        )
        if not rows:
            logger.warning(
                "order_automsg_parser_empty telegram_user_id=%s html_chars=%s",
                telegram_user_id,
                len(html),
            )
            await self._alert_admin(
                bot=bot,
                key=f"parser_empty:{telegram_user_id}",
                text=(
                    "Order automsg: страница заказов открылась, но парсер не нашёл ни одного "
                    "заказа (клиент %s). HTML сохранён для разбора; сообщения не отправлялись."
                    % telegram_user_id
                ),
            )
            return OrderCycleResult(
                telegram_user_id=telegram_user_id,
                parse_failed=True,
                error="parser_found_no_orders",
            )

        insert = await self._insert_found_orders(
            telegram_user_id=telegram_user_id,
            rows=[row_to_job_payload(row) for row in rows],
            backlog_enabled=flags.initial_backlog_enabled,
        )
        logger.info(
            "order_automsg_scan_found telegram_user_id=%s found=%s new=%s backlog=%s "
            "dry_run=%s elapsed_seconds=%s",
            telegram_user_id,
            insert.total_found,
            insert.inserted_new,
            insert.is_initial_backlog,
            flags.dry_run,
            elapsed,
        )
        result = OrderCycleResult(
            telegram_user_id=telegram_user_id,
            scanned=True,
            found_count=insert.total_found,
            inserted_new=insert.inserted_new,
            is_initial_backlog=insert.is_initial_backlog,
        )
        pause_state: dict[str, str | None] = {"last_supplier_key": None}

        if flags.dry_run:
            dry_run_candidates = await self._msg1_candidates(
                telegram_user_id=telegram_user_id,
                flags=flags,
            )
            due_jobs = await self._msg2_due_candidates(
                telegram_user_id=telegram_user_id,
                flags=flags,
            )
            result = replace(
                result,
                msg1_dry_run_count=len(dry_run_candidates),
                msg2_dry_run_count=len(due_jobs),
            )
            logger.info(
                "order_automsg_dry_run_found_orders telegram_user_id=%s found=%s would_msg1=%s would_msg2=%s",
                telegram_user_id,
                insert.total_found,
                len(dry_run_candidates),
                len(due_jobs),
            )
            for job in dry_run_candidates:
                logger.info(
                    "order_automsg_dry_run_msg1 telegram_user_id=%s job_id=%s order_id=%s "
                    "supplier=%s chat_url=%s",
                    telegram_user_id,
                    job.id,
                    job.order_id,
                    job.supplier_name or "-",
                    job.chat_url or "-",
                )
            for job in due_jobs:
                logger.info(
                    "order_automsg_dry_run_msg2 telegram_user_id=%s job_id=%s order_id=%s chat_url=%s",
                    telegram_user_id,
                    job.id,
                    job.order_id,
                    job.chat_url or "-",
                )
            return result

        # Orders that left the unpaid list are paid/closed -> skipped.  Only
        # after a successful scan that saw at least one order (a false-empty
        # page must never mass-skip actionable jobs).
        seen_order_ids = [
            str(getattr(row, "order_id", "") or "").strip()
            for row in rows
            if str(getattr(row, "order_id", "") or "").strip()
        ]
        if seen_order_ids:
            skipped = await self._mark_vanished(
                telegram_user_id=telegram_user_id,
                seen_order_ids=seen_order_ids,
            )
            if skipped:
                result = replace(result, skipped_count=skipped)
                logger.info(
                    "order_automsg_vanished_skipped telegram_user_id=%s skipped=%s",
                    telegram_user_id,
                    skipped,
                )

        result = await self._dispatch_msg1(
            telegram_user_id=telegram_user_id,
            flags=flags,
            result=result,
            bot=bot,
            pause_state=pause_state,
        )
        logger.info(
            "order_automsg_msg1_dispatched telegram_user_id=%s attempted=%s sent=%s failed=%s",
            telegram_user_id,
            result.msg1_attempted,
            result.msg1_sent,
            result.msg1_failed,
        )
        result = await self._dispatch_msg2(
            telegram_user_id=telegram_user_id,
            flags=flags,
            result=result,
            bot=bot,
            pause_state=pause_state,
        )
        logger.info(
            "order_automsg_msg2_dispatched telegram_user_id=%s attempted=%s sent=%s failed=%s",
            telegram_user_id,
            result.msg2_attempted,
            result.msg2_sent,
            result.msg2_failed,
        )
        return result

    async def _msg2_due_candidates(
        self,
        *,
        telegram_user_id: int,
        flags: OrderAutomsgFlags,
    ) -> list[Any]:
        jobs = list(
            await self._list_jobs(
                telegram_user_id=telegram_user_id,
                statuses=(AutoOrderJobStatus.WAITING_MSG2.value,),
                limit=None,
            )
        )
        now = datetime.now(timezone.utc)
        due = [
            job
            for job in jobs
            if _as_utc(getattr(job, "msg2_due_at", None)) is not None
            and _as_utc(getattr(job, "msg2_due_at", None)) <= now
        ]
        return due[: flags.max_per_cycle]

    async def _msg1_candidates(
        self,
        *,
        telegram_user_id: int,
        flags: OrderAutomsgFlags,
    ) -> list[Any]:
        return list(
            await self._list_jobs(
                telegram_user_id=telegram_user_id,
                statuses=(AutoOrderJobStatus.NEW.value,),
                limit=flags.max_per_cycle,
            )
        )

    async def _dispatch_msg1(
        self,
        *,
        telegram_user_id: int,
        flags: OrderAutomsgFlags,
        result: OrderCycleResult,
        bot: AutomsgBot | None,
        pause_state: dict[str, str | None],
    ) -> OrderCycleResult:
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        sent_today = await self._count_sends_today(
            telegram_user_id=telegram_user_id,
            day_start_utc=day_start,
            day_end_utc=day_start + timedelta(days=1),
        )
        budget = flags.daily_cap - sent_today
        result = replace(result, daily_budget_left=max(0, budget))
        if budget <= 0:
            logger.info(
                "order_automsg_daily_cap_reached telegram_user_id=%s sent_today=%s cap=%s",
                telegram_user_id,
                sent_today,
                flags.daily_cap,
            )
            return result

        candidates = await self._msg1_candidates(
            telegram_user_id=telegram_user_id,
            flags=replace(flags, max_per_cycle=min(flags.max_per_cycle, budget)),
        )
        for job in candidates:
            chat_url = str(getattr(job, "chat_url", "") or "").strip()
            if not chat_url:
                # Without the row's chat link the saved-chat send path cannot
                # be used; never fall back to composing from the product page.
                await self._claim_then_fail(job=job, error="no_chat_url")
                result = replace(result, msg1_attempted=result.msg1_attempted + 1,
                                 msg1_failed=result.msg1_failed + 1)
                continue

            await self._pause_before_send(pause_state, job, "msg1")

            claimed = await self._claim_msg1(job_id=int(job.id))
            if not claimed:
                # Lost the race (another cycle already claimed this order).
                continue
            result = replace(result, msg1_attempted=result.msg1_attempted + 1)
            outcome = await self._sender.send_saved_chat_message(
                chat_url=chat_url,
                telegram_user_id=telegram_user_id,
                message_text=MSG1_TEXT,
            )
            if outcome.success:
                # Client spec 20.10: the bot's whole job is the two scripted
                # messages; negotiation tasks + the reply watcher (drafts,
                # reply pushes) are opt-in via ORDER_AUTOMSG_WATCH_ENABLED,
                # default OFF — after MSG2 the client handles the chat himself.
                task_id = None
                if flags.watch_enabled:
                    task_id = await self._create_task_for_order(
                        telegram_user_id=telegram_user_id,
                        job=job,
                        target_url=str(job.product_url or job.shop_url or "").strip(),
                        chat_url=outcome.supplier_chat_url or chat_url,
                    )
                msg2_due_at = datetime.now(timezone.utc) + timedelta(minutes=flags.msg2_delay_min)
                await self._confirm_msg1(
                    job_id=int(job.id),
                    chat_url=outcome.supplier_chat_url or chat_url,
                    task_id=task_id,
                    msg2_due_at=msg2_due_at,
                )
                logger.info(
                    "order_automsg_msg1_sent telegram_user_id=%s order_id=%s chat_url=%s task_id=%s",
                    telegram_user_id,
                    job.order_id,
                    outcome.supplier_chat_url or "-",
                    task_id,
                )
                result = replace(result, msg1_sent=result.msg1_sent + 1)
                if task_id is not None:
                    try:
                        await self._enable_watch(
                            task_id=task_id,
                            telegram_user_id=telegram_user_id,
                        )
                    except Exception as exc:
                        logger.warning(
                            "order_automsg_watch_enable_failed task_id=%s error=%s",
                            task_id,
                            sanitize_error(exc) or exc.__class__.__name__,
                        )
                await self._notify_client(
                    bot,
                    telegram_user_id,
                    "Нашёл заказ #{order} ({supplier}), написал поставщику (1/2).".format(
                        order=job.order_id,
                        supplier=job.supplier_name or "поставщик",
                    ),
                )
            else:
                error = outcome.error or outcome.final_result or "send_not_confirmed"
                status = await self._revert_msg1_failed(
                    job_id=int(job.id),
                    error=error,
                    max_attempts=MAX_SEND_ATTEMPTS_PER_ORDER,
                )
                logger.warning(
                    "order_automsg_msg1_failed telegram_user_id=%s order_id=%s status=%s error=%s",
                    telegram_user_id,
                    job.order_id,
                    status,
                    error,
                )
                result = replace(result, msg1_failed=result.msg1_failed + 1)
        return replace(
            result,
            daily_budget_left=max(0, budget - result.msg1_sent),
        )

    async def _dispatch_msg2(
        self,
        *,
        telegram_user_id: int,
        flags: OrderAutomsgFlags,
        result: OrderCycleResult,
        bot: AutomsgBot | None,
        pause_state: dict[str, str | None],
    ) -> OrderCycleResult:
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        sent_today = await self._count_sends_today(
            telegram_user_id=telegram_user_id,
            day_start_utc=day_start,
            day_end_utc=day_start + timedelta(days=1),
        )
        budget = flags.daily_cap - sent_today
        if budget <= 0:
            logger.info(
                "order_automsg_daily_cap_reached_msg2 telegram_user_id=%s sent_today=%s cap=%s",
                telegram_user_id,
                sent_today,
                flags.daily_cap,
            )
            return replace(result, daily_budget_left=0)

        due_jobs = await self._msg2_due_candidates(
            telegram_user_id=telegram_user_id,
            flags=replace(flags, max_per_cycle=min(flags.max_per_cycle, budget)),
        )
        for job in due_jobs:
            chat_url = str(job.chat_url or "").strip()
            if not chat_url:
                claimed = await self._claim_msg2(job_id=int(job.id))
                if claimed:
                    await self._revert_msg2_failed(
                        job_id=int(job.id),
                        error="chat_url_missing",
                        max_attempts=1,
                    )
                result = replace(
                    result,
                    msg2_attempted=result.msg2_attempted + 1,
                    msg2_failed=result.msg2_failed + 1,
                )
                continue

            await self._pause_before_send(pause_state, job, "msg2")

            claimed = await self._claim_msg2(job_id=int(job.id))
            if not claimed:
                continue
            result = replace(result, msg2_attempted=result.msg2_attempted + 1)

            actual_name: str | None = None
            try:
                actual_name = await self._header_verifier.read_active_contact_name(
                    chat_url=chat_url,
                    telegram_user_id=telegram_user_id,
                )
            except Exception as exc:
                logger.warning(
                    "order_automsg_header_read_failed order_id=%s error=%s",
                    job.order_id,
                    sanitize_error(exc) or exc.__class__.__name__,
                )
            expected_name = str(job.supplier_name or "").strip()
            expected_candidates = _expected_name_candidates(job)
            if (
                actual_name is not None
                and expected_candidates
                and not any(
                    _names_match(candidate, actual_name)
                    for candidate in expected_candidates
                )
            ):
                # The chat header does not match the order's supplier — treat
                # this as a safety stop, never re-send from this job.
                await self._revert_msg2_failed(
                    job_id=int(job.id),
                    error="supplier_name_mismatch",
                    max_attempts=1,
                )
                logger.warning(
                    "order_automsg_supplier_mismatch order_id=%s expected=%s actual=%s",
                    job.order_id,
                    expected_name,
                    actual_name,
                )
                await self._alert_admin(
                    bot=bot,
                    key=f"supplier_mismatch:{telegram_user_id}",
                    text=(
                        "Order automsg: чат не совпал с заказом #%s у клиента %s "
                        "(ожидали %s, в шапке %s). MSG2 не отправлялся, задача помечена failed."
                        % (job.order_id, telegram_user_id, expected_name, actual_name)
                    ),
                )
                result = replace(result, msg2_failed=result.msg2_failed + 1)
                continue

            outcome = await self._sender.send_saved_chat_message(
                chat_url=chat_url,
                telegram_user_id=telegram_user_id,
                message_text=MSG2_TEXT,
            )
            if outcome.success:
                logger.info(
                    "order_automsg_msg2_sent telegram_user_id=%s order_id=%s",
                    telegram_user_id,
                    job.order_id,
                )
                result = replace(result, msg2_sent=result.msg2_sent + 1)
                await self._notify_client(
                    bot,
                    telegram_user_id,
                    "Заказ #{order}: отправил второе сообщение поставщику (2/2).".format(
                        order=job.order_id,
                    ),
                )
            else:
                error = outcome.error or outcome.final_result or "send_not_confirmed"
                status = await self._revert_msg2_failed(
                    job_id=int(job.id),
                    error=error,
                    max_attempts=MAX_SEND_ATTEMPTS_PER_ORDER,
                )
                logger.warning(
                    "order_automsg_msg2_failed telegram_user_id=%s order_id=%s status=%s error=%s",
                    telegram_user_id,
                    job.order_id,
                    status,
                    error,
                )
                result = replace(result, msg2_failed=result.msg2_failed + 1)
        return replace(
            result,
            daily_budget_left=max(0, flags.daily_cap - sent_today - result.msg2_sent),
        )

    async def _pause_before_send(
        self,
        pause_state: dict[str, str | None],
        job: Any,
        phase: str,
    ) -> None:
        """2-4 min random pause between sends to DIFFERENT suppliers."""

        lo, hi = self._inter_send_pause_seconds
        supplier_key = _supplier_key(job)
        previous = pause_state.get("last_supplier_key")
        pause_state["last_supplier_key"] = supplier_key
        if hi <= 0 or previous is None or previous == supplier_key:
            return
        if self._random_func is not None:
            delay = float(self._random_func.uniform(lo, hi))
        else:
            delay = random.uniform(lo, hi)
        logger.info(
            "order_automsg_inter_supplier_pause phase=%s seconds=%.1f",
            phase,
            delay,
        )
        await asyncio.sleep(delay)

    async def _create_task_for_order(
        self,
        *,
        telegram_user_id: int,
        job: Any,
        target_url: str,
        chat_url: str | None,
    ) -> int | None:
        """Regular NegotiationTask so the reply watcher owns the conversation."""

        # The reply watcher verifies the opened chat by the offer id of the
        # task's product_url (wrong_offer_id otherwise), so the saved chat URL
        # must already pin that offer id — same normalization as the parser.
        chat_url = chat_url_with_offer_id(
            chat_url, str(getattr(job, "product_url", None) or "").strip()
        )
        supplier_url = str(target_url or "").strip() or str(chat_url or "").strip()
        try:
            task = await self._create_negotiation_task(
                telegram_id=telegram_user_id,
                supplier_url=supplier_url,
                product_url=str(job.product_url or supplier_url),
                supplier_chat_url=chat_url,
                conditions=MSG1_TEXT,
                sent_message_ru=MSG1_RU_TEXT,
                sent_message_zh=MSG1_TEXT,
                status=NegotiationTaskStatus.SENT,
            )
            return int(task.task_id) if task is not None else None
        except Exception as exc:
            logger.warning(
                "order_automsg_task_create_failed order_id=%s error=%s",
                job.order_id,
                sanitize_error(exc) or exc.__class__.__name__,
            )
            return None

    async def _notify_client(
        self,
        bot: AutomsgBot | None,
        telegram_user_id: int,
        text: str,
    ) -> None:
        if bot is None:
            return
        window = parse_order_quiet_hours(get_order_automsg_flags().quiet_hours)
        if window is not None and _in_quiet_window(window):
            logger.info(
                "order_automsg_push_deferred_quiet_hours chat_id=%s window=%02d:00-%02d:00",
                telegram_user_id,
                window[0],
                window[1],
            )
            return
        try:
            await bot.send_message(chat_id=telegram_user_id, text=text, disable_web_page_preview=True)
        except Exception as exc:
            logger.warning(
                "order_automsg_client_notify_failed chat_id=%s error=%s",
                telegram_user_id,
                sanitize_error(exc),
            )

    async def _claim_then_fail(self, *, job: Any, error: str) -> None:
        """Record a permanently unsendable order (no target URL) without retry churn."""

        claimed = await self._claim_msg1(job_id=int(job.id))
        if not claimed:
            return
        await self._revert_msg1_failed(
            job_id=int(job.id),
            error=error,
            max_attempts=1,  # attempts==1 after claim -> immediately 'failed'
        )

    def _store_html(self, html: str, dry_run: bool) -> None:
        """Archive every successful scan; in dry-run also seed the parser fixture."""

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        try:
            self._archive_dir.mkdir(parents=True, exist_ok=True)
            archive_path = self._archive_dir / f"order_list_{timestamp}.html"
            archive_path.write_text(html, encoding="utf-8")
            _prune_archive(self._archive_dir, ORDER_LIST_ARCHIVE_KEEP_COUNT)
        except Exception:
            logger.debug("order_automsg_archive_write_failed", exc_info=True)

        if not dry_run:
            return
        fixture_path = Path(self._fixture_path)
        if fixture_path.exists():
            return
        try:
            fixture_path.parent.mkdir(parents=True, exist_ok=True)
            fixture_path.write_text(html, encoding="utf-8")
            logger.info("order_automsg_fixture_saved path=%s", fixture_path)
        except Exception:
            logger.debug("order_automsg_fixture_write_failed", exc_info=True)

    async def _alert_admin(self, *, bot: AutomsgBot | None, key: str, text: str) -> None:
        now_monotonic = time.monotonic()
        last = self._admin_alert_sent_at.get(key, 0.0)
        if now_monotonic - last < ADMIN_ALERT_THROTTLE_SECONDS:
            return
        self._admin_alert_sent_at[key] = now_monotonic
        if bot is None:
            logger.info("order_automsg_admin_alert_suppressed_no_bot key=%s", key)
            return
        for admin_id in ADMIN_TELEGRAM_IDS:
            try:
                await bot.send_message(chat_id=admin_id, text=text, disable_web_page_preview=True)
            except Exception as exc:
                logger.warning(
                    "order_automsg_admin_alert_failed admin_id=%s error=%s",
                    admin_id,
                    sanitize_error(exc),
                )


def _prune_archive(archive_dir: Path, keep_count: int) -> None:
    files = sorted(
        (path for path in archive_dir.glob("order_list_*.html") if path.is_file()),
        key=lambda path: path.name,
        reverse=True,
    )
    for stale_path in files[max(0, keep_count):]:
        try:
            stale_path.unlink()
        except OSError:
            logger.debug("order_automsg_archive_prune_failed path=%s", stale_path)


order_automsg_service = OrderAutomsgService()
