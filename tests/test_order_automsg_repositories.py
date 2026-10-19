"""order-automsg migration + storage: additive tables, unique dedup, claims.

Covers the storage layer directly (real SQLAlchemy repository functions on
throwaway SQLite databases) and the explicit migration, mirroring
tests/test_burnin_hf4_watch_pending_queue.py:
- the migration creates auto_order_jobs + order_automsg_user_settings and is
  idempotent;
- UNIQUE (telegram_user_id, order_id) makes duplicate rows impossible;
- claim helpers are conditional UPDATEs: a restart cannot re-claim an already
  claimed template send (at-most-once).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.order_automsg_migration import (
    ORDER_AUTOMSG_SCHEMA_VERSION,
    apply_order_automsg_migration,
)
from app.db.order_automsg_models import AutoOrderJob, Base
from app.db.order_automsg_repositories import (
    claim_msg1,
    claim_msg2,
    confirm_msg1,
    count_sends_today,
    get_job,
    get_user_settings,
    insert_found_orders,
    list_enabled_users,
    list_recent_jobs,
    mark_vanished_jobs_skipped,
    revert_msg1_failed,
    revert_msg2_failed,
    set_user_enabled,
)


def _run(coro: Any) -> None:
    asyncio.run(coro)


def _engine(tmp_path: Path, name: str) -> Any:
    return create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{name}.db")


_ROW = {
    "order_id": "1234567890123456",
    "supplier_name": "若伦箱包工厂",
    "supplier_touid": "cnalichn若伦箱包工厂",
    "product_url": "https://detail.1688.com/offer/700100.html",
    "shop_url": "https://shop700100.1688.com/page/window?memberId=cnalichn若伦箱包工厂",
    "amount_text": "276.00",
    "currency": "CNY",
}


def _prepare_schema(engine: Any) -> None:
    async def prepare() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(prepare())


def test_order_automsg_migration_creates_tables_and_is_idempotent(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "migration")

        async def scenario() -> None:
            try:
                result = await apply_order_automsg_migration(engine)
                assert result.status == "applied"

                def _inspect(sync_connection: Any) -> tuple[set[str], set[str], set[str]]:
                    inspector = inspect(sync_connection)
                    names = set(inspector.get_table_names())
                    job_columns = {
                        str(column["name"])
                        for column in inspector.get_columns("auto_order_jobs")
                    }
                    index_names = {
                        str(index["name"])
                        for index in inspector.get_indexes("auto_order_jobs")
                    }
                    return names, job_columns, index_names

                async with engine.connect() as connection:
                    names, job_columns, index_names = await connection.run_sync(_inspect)
                assert {"auto_order_jobs", "order_automsg_user_settings"} <= names
                assert {
                    "id",
                    "telegram_user_id",
                    "order_id",
                    "supplier_name",
                    "supplier_name_cn",
                    "supplier_touid",
                    "chat_url",
                    "product_url",
                    "shop_url",
                    "amount_text",
                    "currency",
                    "status",
                    "msg1_sent_at",
                    "msg2_due_at",
                    "msg2_sent_at",
                    "attempts",
                    "last_error",
                    "task_id",
                    "created_at",
                    "updated_at",
                } <= job_columns
                assert "uq_auto_order_jobs_user_order" in index_names

                again = await apply_order_automsg_migration(engine)
                assert again.status == "already_applied"
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_order_automsg_migration_upgrades_missing_supplier_name_cn(tmp_path: Path) -> None:
    """A database created before the supplier_name_cn step upgrades in place."""

    def run() -> None:
        engine = _engine(tmp_path, "upgrade")

        async def scenario() -> None:
            try:
                first = await apply_order_automsg_migration(engine)
                assert first.status == "applied"

                # Simulate the pre-20261020 database: keep the base version
                # recorded, drop the new column and forget the step version.
                async with engine.begin() as connection:
                    await connection.exec_driver_sql(
                        "ALTER TABLE auto_order_jobs DROP COLUMN supplier_name_cn"
                    )
                    await connection.exec_driver_sql(
                        "DELETE FROM app_schema_migrations "
                        f"WHERE version = '{ORDER_AUTOMSG_SCHEMA_VERSION}'"
                    )

                upgraded = await apply_order_automsg_migration(engine)
                assert upgraded.status == "applied"

                def _columns(sync_connection: Any) -> set[str]:
                    inspector = inspect(sync_connection)
                    return {
                        str(column["name"])
                        for column in inspector.get_columns("auto_order_jobs")
                    }

                async with engine.connect() as connection:
                    columns = await connection.run_sync(_columns)
                assert "supplier_name_cn" in columns

                again = await apply_order_automsg_migration(engine)
                assert again.status == "already_applied"
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_insert_found_orders_dedups_and_handles_initial_backlog(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "storage")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def scenario() -> None:
            try:
                async with factory() as session:
                    first = await insert_found_orders(
                        telegram_user_id=101,
                        rows=[dict(_ROW), dict(_ROW, order_id="2234567890123456")],
                        backlog_enabled=True,
                        session=session,
                    )
                    assert first.total_found == 2
                    assert first.inserted_new == 2
                    assert first.is_initial_backlog is True

                    second = await insert_found_orders(
                        telegram_user_id=101,
                        rows=[dict(_ROW), dict(_ROW, order_id="2234567890123456")],
                        backlog_enabled=True,
                        session=session,
                    )
                    assert second.inserted_new == 0
                    assert second.duplicate_count == 2
                    assert second.is_initial_backlog is False

                    job = await get_job(
                        telegram_user_id=101, order_id=_ROW["order_id"], session=session
                    )
                    assert job is not None
                    assert job.status == "new"
                    assert job.supplier_name == "若伦箱包工厂"
                    assert job.currency == "CNY"
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_initial_backlog_disabled_inserts_as_skipped(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "backlog")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def scenario() -> None:
            try:
                async with factory() as session:
                    result = await insert_found_orders(
                        telegram_user_id=202,
                        rows=[dict(_ROW)],
                        backlog_enabled=False,
                        session=session,
                    )
                    assert result.is_initial_backlog is True
                    assert result.inserted_skipped == 1
                    assert result.inserted_new == 0
                    await session.commit()
                    job = await get_job(
                        telegram_user_id=202, order_id=_ROW["order_id"], session=session
                    )
                    assert job is not None
                    assert job.status == "skipped"

                # Later scans for the same user are not backlog anymore.
                async with factory() as session:
                    later = await insert_found_orders(
                        telegram_user_id=202,
                        rows=[dict(_ROW, order_id="3234567890123456")],
                        backlog_enabled=False,
                        session=session,
                    )
                    assert later.is_initial_backlog is False
                    assert later.inserted_new == 1
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_unique_user_order_pair_blocks_duplicates(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "unique")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def scenario() -> None:
            try:
                async with factory() as session:
                    await insert_found_orders(
                        telegram_user_id=303,
                        rows=[dict(_ROW)],
                        session=session,
                    )
                    session.add(
                        AutoOrderJob(
                            telegram_user_id=303,
                            order_id=_ROW["order_id"],
                        )
                    )
                    with pytest.raises(IntegrityError):
                        await session.commit()
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_claim_and_revert_lifecycle(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "claims")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        due_at = None

        async def scenario() -> None:
            nonlocal due_at
            try:
                async with factory() as session:
                    await insert_found_orders(
                        telegram_user_id=404,
                        rows=[dict(_ROW)],
                        session=session,
                    )
                    job = await get_job(
                        telegram_user_id=404, order_id=_ROW["order_id"], session=session
                    )
                    assert job is not None

                    assert await claim_msg1(job_id=job.id, session=session) is True
                    # Restart / duplicate scan cannot claim again.
                    assert await claim_msg1(job_id=job.id, session=session) is False
                    claimed = await get_job(
                        telegram_user_id=404, order_id=_ROW["order_id"], session=session
                    )
                    assert claimed is not None
                    assert claimed.status == "msg1_sent"
                    assert claimed.attempts == 1
                    assert claimed.msg1_sent_at is not None

                    from datetime import datetime, timezone

                    due_at = datetime.now(timezone.utc) + timedelta(minutes=60)
                    await confirm_msg1(
                        job_id=job.id,
                        chat_url="https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html",
                        task_id=77,
                        msg2_due_at=due_at,
                        session=session,
                    )
                    waiting = await get_job(
                        telegram_user_id=404, order_id=_ROW["order_id"], session=session
                    )
                    assert waiting is not None
                    assert waiting.status == "waiting_msg2"
                    assert waiting.task_id == 77
                    assert waiting.msg2_due_at is not None

                    # MSG2 claim flips to done exactly once.
                    assert await claim_msg2(job_id=job.id, session=session) is True
                    assert await claim_msg2(job_id=job.id, session=session) is False
                    done = await get_job(
                        telegram_user_id=404, order_id=_ROW["order_id"], session=session
                    )
                    assert done is not None
                    assert done.status == "done"
                    assert done.msg2_sent_at is not None
                    assert done.attempts == 2

                    # Send not confirmed -> revert to waiting while attempts < cap.
                    revert_status = await revert_msg2_failed(
                        job_id=job.id, error="bubble_not_confirmed", max_attempts=3, session=session
                    )
                    assert revert_status == "waiting_msg2"
                    reverted = await get_job(
                        telegram_user_id=404, order_id=_ROW["order_id"], session=session
                    )
                    assert reverted is not None
                    assert reverted.status == "waiting_msg2"
                    assert reverted.msg2_sent_at is None
                    assert reverted.last_error == "bubble_not_confirmed"

                    # MSG1 failure path: new -> msg1_sent -> failed after max attempts.
                    assert await claim_msg1(job_id=job.id, session=session) is False  # not 'new'

            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_msg1_revert_fails_after_max_attempts(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "msg1_revert")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def scenario() -> None:
            try:
                async with factory() as session:
                    await insert_found_orders(
                        telegram_user_id=505,
                        rows=[dict(_ROW)],
                        session=session,
                    )
                    job = await get_job(
                        telegram_user_id=505, order_id=_ROW["order_id"], session=session
                    )
                    assert job is not None

                    assert await claim_msg1(job_id=job.id, session=session) is True
                    status = await revert_msg1_failed(
                        job_id=job.id, error="send_failed", max_attempts=3, session=session
                    )
                    assert status == "new"

                    # attempts already 1; claim+fail two more times -> failed.
                    assert await claim_msg1(job_id=job.id, session=session) is True
                    status = await revert_msg1_failed(
                        job_id=job.id, error="send_failed", max_attempts=3, session=session
                    )
                    assert status == "new"

                    assert await claim_msg1(job_id=job.id, session=session) is True
                    status = await revert_msg1_failed(
                        job_id=job.id, error="send_failed", max_attempts=3, session=session
                    )
                    assert status == "failed"
                    failed = await get_job(
                        telegram_user_id=505, order_id=_ROW["order_id"], session=session
                    )
                    assert failed is not None
                    assert failed.status == "failed"
                    assert failed.attempts == 3
                    assert failed.last_error == "send_failed"
            finally:
                await engine.dispose()

        _run(scenario())

    run()


def test_mark_vanished_jobs_skipped_and_settings_roundtrip(tmp_path: Path) -> None:
    def run() -> None:
        engine = _engine(tmp_path, "vanish")
        _prepare_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def scenario() -> None:
            try:
                async with factory() as session:
                    await insert_found_orders(
                        telegram_user_id=606,
                        rows=[dict(_ROW), dict(_ROW, order_id="4234567890123456")],
                        session=session,
                    )
                    skipped = await mark_vanished_jobs_skipped(
                        telegram_user_id=606,
                        seen_order_ids=[_ROW["order_id"]],
                        session=session,
                    )
                    assert skipped == 1
                    vanished = await get_job(
                        telegram_user_id=606, order_id="4234567890123456", session=session
                    )
                    assert vanished is not None
                    assert vanished.status == "skipped"
                    alive = await get_job(
                        telegram_user_id=606, order_id=_ROW["order_id"], session=session
                    )
                    assert alive is not None
                    assert alive.status == "new"

                    await set_user_enabled(telegram_user_id=606, enabled=True, session=session)
                    settings_row = await get_user_settings(telegram_user_id=606, session=session)
                    assert settings_row is not None
                    assert settings_row.enabled is True
                    await set_user_enabled(telegram_user_id=606, enabled=False, session=session)
                    settings_row = await get_user_settings(telegram_user_id=606, session=session)
                    assert settings_row is not None
                    assert settings_row.enabled is False

                    await set_user_enabled(telegram_user_id=606, enabled=True, session=session)
                    users = await list_enabled_users(session=session)
                    assert users == [606]

                    recent = await list_recent_jobs(telegram_user_id=606, limit=5, session=session)
                    assert len(recent) == 2

                    sends = await count_sends_today(
                        telegram_user_id=606,
                        day_start_utc=datetime(2020, 1, 1, tzinfo=timezone.utc),
                        day_end_utc=datetime(2100, 1, 1, tzinfo=timezone.utc),
                        session=session,
                    )
                    assert sends == 0
            finally:
                await engine.dispose()

        _run(scenario())

    run()
