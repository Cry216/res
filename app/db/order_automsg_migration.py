"""order-automsg migration: auto_order_jobs + order_automsg_user_settings.

Explicit, idempotent SQLite migration for the unpaid-order automsg feature
(same discipline as milestone_1a / burnin_hf4: startup stays read-only, schema
changes run through this module).  Additive only: creates two new tables plus
their indexes, then adds new nullable columns (ALTER TABLE ... ADD COLUMN) —
no rename, no drop, no type change.  Run before restarting the bot:

    python -m app.db.order_automsg_migration
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings


ORDER_AUTOMSG_BASE_SCHEMA_VERSION = "20261017_01_order_automsg_tables"
# Current schema version: the base tables plus every recorded additive step.
ORDER_AUTOMSG_SCHEMA_VERSION = "20261020_01_order_automsg_supplier_name_cn"
MIGRATION_TABLE = "app_schema_migrations"

REQUIRED_AUTO_ORDER_JOB_COLUMNS = frozenset(
    {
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
    }
)

REQUIRED_ORDER_AUTOMSG_SETTINGS_COLUMNS = frozenset(
    {
        "telegram_user_id",
        "enabled",
        "created_at",
        "updated_at",
    }
)

_SQLITE_AUTO_ORDER_JOBS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS auto_order_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id BIGINT NOT NULL,
    order_id VARCHAR(64) NOT NULL,
    supplier_name VARCHAR(255),
    supplier_touid VARCHAR(128),
    chat_url TEXT,
    product_url TEXT,
    shop_url TEXT,
    amount_text VARCHAR(64),
    currency VARCHAR(20),
    status VARCHAR(20) NOT NULL DEFAULT 'new',
    msg1_sent_at DATETIME,
    msg2_due_at DATETIME,
    msg2_sent_at DATETIME,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    task_id INTEGER,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_SQLITE_AUTO_ORDER_JOBS_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_auto_order_jobs_user_order "
    "ON auto_order_jobs (telegram_user_id, order_id)",
    "CREATE INDEX IF NOT EXISTS ix_auto_order_jobs_telegram_user_id "
    "ON auto_order_jobs (telegram_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_auto_order_jobs_order_id "
    "ON auto_order_jobs (order_id)",
    "CREATE INDEX IF NOT EXISTS ix_auto_order_jobs_status "
    "ON auto_order_jobs (status)",
    "CREATE INDEX IF NOT EXISTS ix_auto_order_jobs_task_id "
    "ON auto_order_jobs (task_id)",
)

_SQLITE_ORDER_AUTOMSG_SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS order_automsg_user_settings (
    telegram_user_id BIGINT PRIMARY KEY NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


# Additive column steps applied after the base tables exist.  Each step runs
# at most once per database (recorded in app_schema_migrations) and only adds
# a new nullable column — no rename, no drop, no type change.
_ADDITIVE_COLUMN_STEPS: tuple[tuple[str, str, str, str], ...] = (
    (
        ORDER_AUTOMSG_SCHEMA_VERSION,
        "auto_order_jobs",
        "supplier_name_cn",
        "ALTER TABLE auto_order_jobs ADD COLUMN supplier_name_cn VARCHAR(255)",
    ),
)


class OrderAutomsgMigrationError(RuntimeError):
    """Raised when the explicit order-automsg migration cannot run safely."""


@dataclass(frozen=True, slots=True)
class OrderAutomsgMigrationResult:
    version: str
    status: str


def _column_names(connection: Any, table_name: str) -> set[str]:
    return {str(column["name"]) for column in inspect(connection).get_columns(table_name)}


def _schema_problem(connection: Any) -> str | None:
    table_names = set(inspect(connection).get_table_names())
    if "auto_order_jobs" not in table_names:
        return "missing_table=auto_order_jobs"
    if "order_automsg_user_settings" not in table_names:
        return "missing_table=order_automsg_user_settings"
    missing_job_columns = REQUIRED_AUTO_ORDER_JOB_COLUMNS - _column_names(
        connection, "auto_order_jobs"
    )
    if missing_job_columns:
        return f"missing_columns=auto_order_jobs:{','.join(sorted(missing_job_columns))}"
    missing_settings_columns = REQUIRED_ORDER_AUTOMSG_SETTINGS_COLUMNS - _column_names(
        connection, "order_automsg_user_settings"
    )
    if missing_settings_columns:
        return (
            "missing_columns=order_automsg_user_settings:"
            f"{','.join(sorted(missing_settings_columns))}"
        )
    index_names = {
        str(index["name"])
        for index in inspect(connection).get_indexes("auto_order_jobs")
    }
    if "uq_auto_order_jobs_user_order" not in index_names:
        return "missing_unique_index=uq_auto_order_jobs_user_order"
    return None


def _record_migration_step(connection: Any, version: str) -> None:
    connection.execute(
        text(
            f"INSERT INTO {MIGRATION_TABLE} (version, applied_at) "
            "VALUES (:version, :applied_at)"
        ),
        {
            "version": version,
            "applied_at": datetime.now(timezone.utc).isoformat(),
        },
    )


def _apply_sqlite_migration(connection: Any) -> str:
    connection.exec_driver_sql(
        f"""
        CREATE TABLE IF NOT EXISTS {MIGRATION_TABLE} (
            version VARCHAR(100) PRIMARY KEY NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    recorded_versions: set[str] = {
        str(row)
        for row in connection.execute(
            text(f"SELECT version FROM {MIGRATION_TABLE}")
        ).scalars()
    }
    applied_now = False

    if ORDER_AUTOMSG_BASE_SCHEMA_VERSION not in recorded_versions:
        connection.exec_driver_sql(_SQLITE_AUTO_ORDER_JOBS_TABLE_SQL)
        for index_sql in _SQLITE_AUTO_ORDER_JOBS_INDEX_SQL:
            connection.exec_driver_sql(index_sql)
        connection.exec_driver_sql(_SQLITE_ORDER_AUTOMSG_SETTINGS_TABLE_SQL)
        _record_migration_step(connection, ORDER_AUTOMSG_BASE_SCHEMA_VERSION)
        applied_now = True

    for step_version, table_name, column_name, column_ddl in _ADDITIVE_COLUMN_STEPS:
        if step_version in recorded_versions:
            continue
        if table_name not in set(inspect(connection).get_table_names()):
            raise OrderAutomsgMigrationError(f"missing_table={table_name}")
        if column_name not in _column_names(connection, table_name):
            connection.exec_driver_sql(column_ddl)
        _record_migration_step(connection, step_version)
        applied_now = True

    problem = _schema_problem(connection)
    if problem:
        if applied_now:
            raise OrderAutomsgMigrationError(f"migration_incomplete: {problem}")
        raise OrderAutomsgMigrationError(f"recorded_migration_is_incomplete: {problem}")
    return "applied" if applied_now else "already_applied"


async def apply_order_automsg_migration(target_engine: AsyncEngine) -> OrderAutomsgMigrationResult:
    """Apply the migration explicitly; PostgreSQL is rejected before mutation."""

    dialect = str(target_engine.dialect.name or "unknown")
    if dialect != "sqlite":
        raise OrderAutomsgMigrationError(
            f"order_automsg_migration_unsupported_dialect={dialect}; no changes applied"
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
    return OrderAutomsgMigrationResult(version=ORDER_AUTOMSG_SCHEMA_VERSION, status=status)


async def _main() -> None:
    migration_engine = create_async_engine(settings.database_url, future=True)
    try:
        result = await apply_order_automsg_migration(migration_engine)
        print(f"migration_version={result.version}")
        print(f"migration_status={result.status}")
    finally:
        await migration_engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
