"""Repositories for the order automsg feature tables (additive module).

Works on auto_order_jobs / order_automsg_user_settings (see
app.db.order_automsg_models).  The claim helpers are conditional UPDATEs:
the status transition is applied only when the row is still in the expected
state, so a process restart can never re-send a template that was already
claimed (at-most-once per template).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.order_automsg_models import (
    AutoOrderJob,
    AutoOrderJobStatus,
    OrderAutomsgUserSettings,
)
from app.db.session import AsyncSessionLocal

logger = logging.getLogger(__name__)


ACTIONABLE_STATUSES = (
    AutoOrderJobStatus.NEW.value,
    AutoOrderJobStatus.MSG1_SENT.value,
    AutoOrderJobStatus.WAITING_MSG2.value,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class InsertFoundOrdersResult:
    total_found: int
    inserted_new: int
    inserted_skipped: int
    duplicate_count: int
    is_initial_backlog: bool


async def insert_found_orders(
    *,
    telegram_user_id: int,
    rows: Sequence[Mapping[str, Any]],
    backlog_enabled: bool = True,
    session: AsyncSession | None = None,
) -> InsertFoundOrdersResult:
    """Insert rows that were not seen before; return bookkeeping counts.

    The very first successful scan for a user is the "initial backlog": when
    backlog_enabled is False those orders are inserted as 'skipped' so they
    are never messaged, while everything found by later scans starts as 'new'.
    """

    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _insert_found_orders(
                local_session,
                telegram_user_id=telegram_user_id,
                rows=rows,
                backlog_enabled=backlog_enabled,
            )
            await local_session.commit()
            return result
    return await _insert_found_orders(
        session,
        telegram_user_id=telegram_user_id,
        rows=rows,
        backlog_enabled=backlog_enabled,
    )


async def _insert_found_orders(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    rows: Sequence[Mapping[str, Any]],
    backlog_enabled: bool,
) -> InsertFoundOrdersResult:
    existing_ids: set[str] = set(
        (
            await session.execute(
                select(AutoOrderJob.order_id).where(AutoOrderJob.telegram_user_id == telegram_user_id)
            )
        ).scalars()
    )
    is_initial_backlog = not existing_ids and bool(rows)
    inserted_new = 0
    inserted_skipped = 0
    duplicate_count = 0
    seen_this_scan: set[str] = set()
    for row in rows:
        order_id = str(row.get("order_id") or "").strip()
        if not order_id or order_id in existing_ids or order_id in seen_this_scan:
            duplicate_count += 1
            continue
        seen_this_scan.add(order_id)
        status = AutoOrderJobStatus.NEW.value
        if is_initial_backlog and not backlog_enabled:
            status = AutoOrderJobStatus.SKIPPED.value
        job = AutoOrderJob(
            telegram_user_id=telegram_user_id,
            order_id=order_id,
            supplier_name=_optional_text(row.get("supplier_name"), 255),
            supplier_touid=_optional_text(row.get("supplier_touid"), 128),
            chat_url=_optional_text(row.get("chat_url")),
            product_url=_optional_text(row.get("product_url")),
            shop_url=_optional_text(row.get("shop_url")),
            amount_text=_optional_text(row.get("amount_text"), 64),
            currency=_optional_text(row.get("currency"), 20),
            status=status,
        )
        session.add(job)
        if status == AutoOrderJobStatus.NEW.value:
            inserted_new += 1
        else:
            inserted_skipped += 1
    await session.flush()
    logger.info(
        "order_automsg_jobs_inserted telegram_user_id=%s total_found=%s inserted_new=%s "
        "inserted_skipped=%s duplicates=%s initial_backlog=%s",
        telegram_user_id,
        len(rows),
        inserted_new,
        inserted_skipped,
        duplicate_count,
        is_initial_backlog,
    )
    return InsertFoundOrdersResult(
        total_found=len(rows),
        inserted_new=inserted_new,
        inserted_skipped=inserted_skipped,
        duplicate_count=duplicate_count,
        is_initial_backlog=is_initial_backlog,
    )


def _optional_text(value: Any, limit: int | None = None) -> str | None:
    text_value = str(value or "").strip()
    if not text_value:
        return None
    if limit is not None and len(text_value) > limit:
        return text_value[:limit]
    return text_value


async def list_jobs(
    *,
    telegram_user_id: int | None = None,
    statuses: Sequence[str] | None = None,
    limit: int | None = None,
    session: AsyncSession | None = None,
) -> list[AutoOrderJob]:
    query = select(AutoOrderJob).order_by(AutoOrderJob.updated_at.desc(), AutoOrderJob.id.desc())
    if telegram_user_id is not None:
        query = query.where(AutoOrderJob.telegram_user_id == telegram_user_id)
    if statuses:
        query = query.where(AutoOrderJob.status.in_([str(status) for status in statuses]))
    if limit is not None:
        query = query.limit(max(1, int(limit)))
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return list((await local_session.execute(query)).scalars())
    return list((await session.execute(query)).scalars())


async def get_job(
    *,
    telegram_user_id: int,
    order_id: str,
    session: AsyncSession | None = None,
) -> AutoOrderJob | None:
    query = select(AutoOrderJob).where(
        AutoOrderJob.telegram_user_id == telegram_user_id,
        AutoOrderJob.order_id == str(order_id).strip(),
    )
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return (await local_session.execute(query)).scalar_one_or_none()
    return (await session.execute(query)).scalar_one_or_none()


async def count_sends_today(
    *,
    telegram_user_id: int,
    day_start_utc: datetime,
    day_end_utc: datetime,
    session: AsyncSession | None = None,
) -> int:
    """Count today's MSG1+MSG2 sends for the daily cap (python-side filter)."""

    jobs = await list_jobs(telegram_user_id=telegram_user_id, session=session)
    sends = 0
    for job in jobs:
        for sent_at in (job.msg1_sent_at, job.msg2_sent_at):
            if sent_at is None:
                continue
            value = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=timezone.utc)
            if day_start_utc <= value < day_end_utc:
                sends += 1
    return sends


async def claim_msg1(*, job_id: int, now: datetime | None = None, session: AsyncSession | None = None) -> bool:
    """new -> msg1_sent; conditional UPDATE keeps at-most-once semantics."""

    statement = (
        update(AutoOrderJob)
        .where(AutoOrderJob.id == job_id, AutoOrderJob.status == AutoOrderJobStatus.NEW.value)
        .values(
            status=AutoOrderJobStatus.MSG1_SENT.value,
            msg1_sent_at=now or _utcnow(),
            attempts=AutoOrderJob.attempts + 1,
            last_error=None,
        )
    )
    return await _execute_claim(statement, session=session)


async def confirm_msg1(
    *,
    job_id: int,
    chat_url: str | None,
    task_id: int | None,
    msg2_due_at: datetime,
    session: AsyncSession | None = None,
) -> None:
    """msg1_sent -> waiting_msg2 after the own bubble was confirmed."""

    statement = (
        update(AutoOrderJob)
        .where(AutoOrderJob.id == job_id, AutoOrderJob.status == AutoOrderJobStatus.MSG1_SENT.value)
        .values(
            status=AutoOrderJobStatus.WAITING_MSG2.value,
            chat_url=_optional_text(chat_url),
            task_id=task_id,
            msg2_due_at=msg2_due_at,
        )
    )
    await _execute_claim(statement, session=session, commit=session is None)


async def revert_msg1_failed(
    *,
    job_id: int,
    error: str,
    max_attempts: int,
    session: AsyncSession | None = None,
) -> str:
    """Send not confirmed: retry later while attempts < max_attempts, else failed."""

    return await _revert_failed(
        job_id=job_id,
        error=error,
        max_attempts=max_attempts,
        expected_status=AutoOrderJobStatus.MSG1_SENT.value,
        retry_status=AutoOrderJobStatus.NEW.value,
        clear_msg2_sent_at=False,
        session=session,
    )


async def claim_msg2(*, job_id: int, now: datetime | None = None, session: AsyncSession | None = None) -> bool:
    """waiting_msg2 -> done; conditional UPDATE keeps at-most-once semantics."""

    statement = (
        update(AutoOrderJob)
        .where(AutoOrderJob.id == job_id, AutoOrderJob.status == AutoOrderJobStatus.WAITING_MSG2.value)
        .values(
            status=AutoOrderJobStatus.DONE.value,
            msg2_sent_at=now or _utcnow(),
            attempts=AutoOrderJob.attempts + 1,
            last_error=None,
        )
    )
    return await _execute_claim(statement, session=session)


async def revert_msg2_failed(
    *,
    job_id: int,
    error: str,
    max_attempts: int,
    session: AsyncSession | None = None,
) -> str:
    return await _revert_failed(
        job_id=job_id,
        error=error,
        max_attempts=max_attempts,
        expected_status=AutoOrderJobStatus.DONE.value,
        retry_status=AutoOrderJobStatus.WAITING_MSG2.value,
        clear_msg2_sent_at=True,
        session=session,
    )


async def mark_vanished_jobs_skipped(
    *,
    telegram_user_id: int,
    seen_order_ids: Sequence[str],
    session: AsyncSession | None = None,
) -> int:
    """Orders that left the unpaid list are paid (or cancelled) -> skipped.

    The caller must only invoke this after a SUCCESSFUL scan that saw at least
    one order; a false-empty page (login wall, partial render) must never mass-
    skip actionable jobs.
    """

    seen = [str(order_id).strip() for order_id in seen_order_ids if str(order_id).strip()]
    jobs = await list_jobs(telegram_user_id=telegram_user_id, statuses=list(ACTIONABLE_STATUSES), session=session)
    vanished_ids = [job.id for job in jobs if job.order_id not in set(seen)]
    if not vanished_ids:
        return 0
    statement = (
        update(AutoOrderJob)
        .where(AutoOrderJob.id.in_(vanished_ids))
        .values(status=AutoOrderJobStatus.SKIPPED.value)
    )
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await local_session.execute(statement)
            await local_session.commit()
            return int(result.rowcount or 0)
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def get_user_settings(
    *,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> OrderAutomsgUserSettings | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await local_session.get(OrderAutomsgUserSettings, telegram_user_id)
    return await session.get(OrderAutomsgUserSettings, telegram_user_id)


async def set_user_enabled(
    *,
    telegram_user_id: int,
    enabled: bool,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _set_user_enabled(local_session, telegram_user_id=telegram_user_id, enabled=enabled)
            await local_session.commit()
        return
    await _set_user_enabled(session, telegram_user_id=telegram_user_id, enabled=enabled)


async def _set_user_enabled(session: AsyncSession, *, telegram_user_id: int, enabled: bool) -> None:
    settings_row = await session.get(OrderAutomsgUserSettings, telegram_user_id)
    if settings_row is None:
        session.add(OrderAutomsgUserSettings(telegram_user_id=telegram_user_id, enabled=enabled))
    else:
        settings_row.enabled = enabled
    await session.flush()


async def list_enabled_users(*, session: AsyncSession | None = None) -> list[int]:
    query = select(OrderAutomsgUserSettings.telegram_user_id).where(
        OrderAutomsgUserSettings.enabled.is_(True)
    )
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return [int(value) for value in (await local_session.execute(query)).scalars()]
    return [int(value) for value in (await session.execute(query)).scalars()]


async def list_recent_jobs(
    *,
    telegram_user_id: int,
    limit: int = 5,
    session: AsyncSession | None = None,
) -> list[AutoOrderJob]:
    return await list_jobs(telegram_user_id=telegram_user_id, limit=limit, session=session)


async def _execute_claim(
    statement: Any,
    *,
    session: AsyncSession | None,
    commit: bool = True,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await local_session.execute(statement)
            await local_session.commit()
            return bool(result.rowcount)
    result = await session.execute(statement)
    if commit:
        await session.commit()
    return bool(result.rowcount)


async def _revert_failed(
    *,
    job_id: int,
    error: str,
    max_attempts: int,
    expected_status: str,
    retry_status: str,
    clear_msg2_sent_at: bool,
    session: AsyncSession | None,
) -> str:
    def _values(status: str) -> dict[str, Any]:
        values: dict[str, Any] = {"status": status, "last_error": error}
        if clear_msg2_sent_at and status == retry_status:
            values["msg2_sent_at"] = None
        return values

    if session is None:
        async with AsyncSessionLocal() as local_session:
            job = await local_session.get(AutoOrderJob, job_id)
            if job is None or job.status != expected_status:
                return str(job.status) if job is not None else expected_status
            target_status = retry_status if job.attempts < max_attempts else AutoOrderJobStatus.FAILED.value
            await local_session.execute(
                update(AutoOrderJob)
                .where(AutoOrderJob.id == job_id, AutoOrderJob.status == expected_status)
                .values(**_values(target_status))
            )
            await local_session.commit()
            return target_status

    job = await session.get(AutoOrderJob, job_id)
    if job is None or job.status != expected_status:
        return str(job.status) if job is not None else expected_status
    target_status = retry_status if job.attempts < max_attempts else AutoOrderJobStatus.FAILED.value
    await session.execute(
        update(AutoOrderJob)
        .where(AutoOrderJob.id == job_id, AutoOrderJob.status == expected_status)
        .values(**_values(target_status))
    )
    await session.commit()
    return target_status
