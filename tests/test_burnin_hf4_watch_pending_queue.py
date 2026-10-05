"""burnin-hf4: persisted quiet-hours pending-notification queue.

Covers the storage layer directly (real SQLAlchemy repository functions on
throwaway SQLite databases) and the explicit table migration:
- the migration creates the table + indexes on a legacy database and is
  idempotent;
- queue_1688_pending_notification persists events and suppresses duplicates
  for the same (user, task, hash);
- the list/delete round-trip keeps exactly-once delivery possible.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.burnin_hf4_migration import apply_burnin_hf4_migration
from app.db.models import Base
from app.db.repositories import (
    delete_1688_pending_notifications,
    list_1688_pending_notifications,
    queue_1688_pending_notification,
)


def _run(coro: Any) -> None:
    asyncio.run(coro)


def _engine(tmp_path: Path, name: str) -> Any:
    return create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{name}.db")


def test_burnin_hf4_migration_creates_table_on_legacy_db_and_is_idempotent(tmp_path: Path) -> None:
    async def run() -> None:
        engine = _engine(tmp_path, "migration")
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            await connection.exec_driver_sql(
                "CREATE TABLE negotiation_tasks (task_id INTEGER PRIMARY KEY)"
            )
        try:
            result = await apply_burnin_hf4_migration(engine)
            assert result.status == "applied"

            def _tables(sync_connection: Any) -> tuple[set[str], set[str]]:
                names = set(inspect(sync_connection).get_table_names())
                columns = {
                    str(column["name"])
                    for column in inspect(sync_connection).get_columns(
                        "watch_1688_pending_notifications"
                    )
                }
                return names, columns

            async with engine.connect() as connection:
                names, columns = await connection.run_sync(_tables)
            assert "watch_1688_pending_notifications" in names
            assert {
                "id",
                "telegram_user_id",
                "task_id",
                "notification_hash",
                "notification_text",
                "notification_metadata_json",
                "created_at",
            } <= columns

            again = await apply_burnin_hf4_migration(engine)
            assert again.status == "already_applied"
        finally:
            await engine.dispose()

    _run(run())


def test_pending_notification_queue_roundtrip(tmp_path: Path) -> None:
    async def run() -> None:
        engine = _engine(tmp_path, "queue")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                assert (
                    await queue_1688_pending_notification(
                        telegram_user_id=42,
                        task_id=45,
                        notification_hash="hash-1",
                        notification_text="Поставщик ответил по заявке #45.",
                        notification_metadata_json='{"has_draft_buttons": true}',
                        session=session,
                    )
                    is True
                )
                # Duplicate suppression: same (user, task, hash) never queues twice.
                assert (
                    await queue_1688_pending_notification(
                        telegram_user_id=42,
                        task_id=45,
                        notification_hash="hash-1",
                        notification_text="Поставщик ответил по заявке #45.",
                        session=session,
                    )
                    is False
                )
                # A different hash is a new event (e.g. a second night reply).
                assert (
                    await queue_1688_pending_notification(
                        telegram_user_id=42,
                        task_id=45,
                        notification_hash="hash-2",
                        notification_text="Поставщик ответил повторно.",
                        session=session,
                    )
                    is True
                )
                # Empty-hash events are always queued (dedup needs a hash).
                assert (
                    await queue_1688_pending_notification(
                        telegram_user_id=42,
                        task_id=45,
                        notification_hash=None,
                        notification_text="Событие без хеша.",
                        session=session,
                    )
                    is True
                )
                await session.commit()

            async with Session() as session:
                rows = await list_1688_pending_notifications(session=session)
                assert [row.notification_hash for row in rows] == ["hash-1", "hash-2", None]
                assert rows[0].notification_text == "Поставщик ответил по заявке #45."
                assert rows[0].notification_metadata_json == '{"has_draft_buttons": true}'
                other_user = await list_1688_pending_notifications(
                    telegram_user_id=999, session=session
                )
                assert other_user == []

            async with Session() as session:
                rows = await list_1688_pending_notifications(session=session)
                deleted = await delete_1688_pending_notifications(
                    ids=[rows[0].id, rows[1].id], session=session
                )
                assert deleted == 2
                remaining = await list_1688_pending_notifications(session=session)
                assert [row.notification_hash for row in remaining] == [None]
                assert await delete_1688_pending_notifications(ids=[], session=session) == 0
        finally:
            await engine.dispose()

    _run(run())
