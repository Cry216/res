"""burnin-hf4 migration: watch_1688_pending_notifications.

Explicit, idempotent SQLite migration for the persisted quiet-hours
pending-notification queue (same discipline as milestone_1a: startup stays
read-only, schema changes run through this module).  Run before restarting
the services:

    python -m app.db.burnin_hf4_migration
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings


BURNIN_HF4_SCHEMA_VERSION = "20261005_01_burnin_hf4_watch_pending_notifications"
MIGRATION_TABLE = "app_schema_migrations"

REQUIRED_PENDING_NOTIFICATION_COLUMNS = frozenset(
    {
        "id",
        "telegram_user_id",
        "task_id",
        "notification_hash",
        "notification_text",
        "notification_metadata_json",
        "created_at",
    }
)

_SQLITE_PENDING_NOTIFICATION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS watch_1688_pending_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id BIGINT NOT NULL,
    task_id INTEGER NOT NULL,
    notification_hash VARCHAR(128),
    notification_text TEXT NOT NULL,
    notification_metadata_json TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_SQLITE_PENDING_NOTIFICATION_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_watch_1688_pending_notifications_telegram_user_id "
    "ON watch_1688_pending_notifications (telegram_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_watch_1688_pending_notifications_task_id "
    "ON watch_1688_pending_notifications (task_id)",
)


class BurninHf4MigrationError(RuntimeError):
    """Raised when the explicit burnin-hf4 migration cannot run safely."""


@dataclass(frozen=True, slots=True)
class BurninHf4MigrationResult:
    version: str
    status: str


def _column_names(connection: Any, table_name: str) -> set[str]:
    return {str(column["name"]) for column in inspect(connection).get_columns(table_name)}


def _schema_problem(connection: Any) -> str | None:
    table_names = set(inspect(connection).get_table_names())
    if "watch_1688_pending_notifications" not in table_names:
        return "missing_table=watch_1688_pending_notifications"
    missing_columns = REQUIRED_PENDING_NOTIFICATION_COLUMNS - _column_names(
        connection, "watch_1688_pending_notifications"
    )
    if missing_columns:
        return f"missing_columns=watch_1688_pending_notifications:{','.join(sorted(missing_columns))}"
    return None


def _apply_sqlite_migration(connection: Any) -> str:
    table_names = set(inspect(connection).get_table_names())
    missing_base_tables = {"users", "negotiation_tasks"} - table_names
    if missing_base_tables:
        raise BurninHf4MigrationError(
            f"missing_base_tables={','.join(sorted(missing_base_tables))}; no changes applied"
        )

    connection.exec_driver_sql(
        f"""
        CREATE TABLE IF NOT EXISTS {MIGRATION_TABLE} (
            version VARCHAR(100) PRIMARY KEY NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    existing_version = connection.execute(
        text(f"SELECT version FROM {MIGRATION_TABLE} WHERE version = :version"),
        {"version": BURNIN_HF4_SCHEMA_VERSION},
    ).scalar_one_or_none()
    if existing_version is not None:
        problem = _schema_problem(connection)
        if problem:
            raise BurninHf4MigrationError(f"recorded_migration_is_incomplete: {problem}")
        return "already_applied"

    connection.exec_driver_sql(_SQLITE_PENDING_NOTIFICATION_TABLE_SQL)
    for index_sql in _SQLITE_PENDING_NOTIFICATION_INDEX_SQL:
        connection.exec_driver_sql(index_sql)

    problem = _schema_problem(connection)
    if problem:
        raise BurninHf4MigrationError(f"migration_incomplete: {problem}")
    connection.execute(
        text(
            f"INSERT INTO {MIGRATION_TABLE} (version, applied_at) "
            "VALUES (:version, :applied_at)"
        ),
        {
            "version": BURNIN_HF4_SCHEMA_VERSION,
            "applied_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return "applied"


async def apply_burnin_hf4_migration(target_engine: AsyncEngine) -> BurninHf4MigrationResult:
    """Apply the migration explicitly; PostgreSQL is rejected before mutation."""

    dialect = str(target_engine.dialect.name or "unknown")
    if dialect != "sqlite":
        raise BurninHf4MigrationError(
            f"burnin_hf4_migration_unsupported_dialect={dialect}; no changes applied"
        )

    async with target_engine.connect() as connection:
        try:
            # SQLite has no advisory locks; BEGIN IMMEDIATE serializes migration writers.
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            status = await connection.run_sync(_apply_sqlite_migration)
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
    return BurninHf4MigrationResult(version=BURNIN_HF4_SCHEMA_VERSION, status=status)


async def _main() -> None:
    migration_engine = create_async_engine(settings.database_url, future=True)
    try:
        result = await apply_burnin_hf4_migration(migration_engine)
        print(f"migration_version={result.version}")
        print(f"migration_status={result.status}")
    finally:
        await migration_engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
