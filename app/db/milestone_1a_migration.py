from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings


MILESTONE_1A_SCHEMA_VERSION = "20260804_01_milestone_1a_send_policy"
MIGRATION_TABLE = "app_schema_migrations"

REQUIRED_USER_COLUMNS = frozenset({"negotiation_autonomy_mode"})
REQUIRED_TASK_COLUMNS = frozenset(
    {
        "autonomy_mode_override",
        "pending_draft_revision",
        "pending_draft_hash",
        "pending_draft_sent_at",
        "pending_approval_token_hash",
        "pending_approval_revision",
        "pending_approval_expires_at",
        "pending_approval_consumed_at",
        "pending_send_claim_token",
        "pending_send_claimed_at",
        "pending_send_claim_status",
    }
)

_SQLITE_USER_COLUMN_SQL = {
    "negotiation_autonomy_mode": "VARCHAR(20) NOT NULL DEFAULT 'manual'",
}
_SQLITE_TASK_COLUMN_SQL = {
    "autonomy_mode_override": "VARCHAR(20)",
    "pending_draft_revision": "INTEGER NOT NULL DEFAULT 0",
    "pending_draft_hash": "VARCHAR(128)",
    "pending_draft_sent_at": "TEXT",
    "pending_approval_token_hash": "VARCHAR(128)",
    "pending_approval_revision": "INTEGER",
    "pending_approval_expires_at": "TEXT",
    "pending_approval_consumed_at": "TEXT",
    "pending_send_claim_token": "VARCHAR(128)",
    "pending_send_claimed_at": "TEXT",
    "pending_send_claim_status": "VARCHAR(50)",
}


class Milestone1ASchemaError(RuntimeError):
    """Raised when startup cannot prove the Milestone 1A schema is complete."""


class Milestone1AMigrationError(RuntimeError):
    """Raised when the explicit Milestone 1A migration cannot run safely."""


@dataclass(frozen=True, slots=True)
class Milestone1AMigrationResult:
    version: str
    status: str


def _column_names(connection: Any, table_name: str) -> set[str]:
    return {str(column["name"]) for column in inspect(connection).get_columns(table_name)}


def _schema_problem(connection: Any, *, require_version: bool) -> str | None:
    table_names = set(inspect(connection).get_table_names())
    missing_tables = {"users", "negotiation_tasks", MIGRATION_TABLE} - table_names
    if missing_tables:
        return f"missing_tables={','.join(sorted(missing_tables))}"

    missing_user_columns = REQUIRED_USER_COLUMNS - _column_names(connection, "users")
    task_columns = _column_names(connection, "negotiation_tasks")
    missing_task_columns = REQUIRED_TASK_COLUMNS - task_columns
    if "auto_1688_enabled" not in task_columns:
        missing_task_columns.add("auto_1688_enabled")
    if missing_user_columns or missing_task_columns:
        parts: list[str] = []
        if missing_user_columns:
            parts.append(f"users={','.join(sorted(missing_user_columns))}")
        if missing_task_columns:
            parts.append(f"negotiation_tasks={','.join(sorted(missing_task_columns))}")
        return "missing_columns=" + ";".join(parts)

    if require_version:
        version = connection.execute(
            text(f"SELECT version FROM {MIGRATION_TABLE} WHERE version = :version"),
            {"version": MILESTONE_1A_SCHEMA_VERSION},
        ).scalar_one_or_none()
        if version is None:
            return f"missing_schema_version={MILESTONE_1A_SCHEMA_VERSION}"
    return None


async def verify_milestone_1a_schema(target_engine: AsyncEngine) -> None:
    """Verify the required version and columns without mutating the database."""

    dialect = str(target_engine.dialect.name or "unknown")
    if dialect not in {"sqlite", "postgresql"}:
        raise Milestone1ASchemaError(f"unsupported_database_dialect={dialect}")
    async with target_engine.connect() as connection:
        problem = await connection.run_sync(_schema_problem, require_version=True)
    if problem:
        raise Milestone1ASchemaError(
            f"milestone_1a_schema_verification_failed: {problem}; "
            "run `python -m app.db.milestone_1a_migration` before startup"
        )


def _apply_sqlite_migration(connection: Any) -> str:
    table_names = set(inspect(connection).get_table_names())
    missing_base_tables = {"users", "negotiation_tasks"} - table_names
    if missing_base_tables:
        raise Milestone1AMigrationError(
            f"missing_base_tables={','.join(sorted(missing_base_tables))}; no changes applied"
        )

    task_columns = _column_names(connection, "negotiation_tasks")
    if "auto_1688_enabled" not in task_columns:
        raise Milestone1AMigrationError(
            "missing_required_legacy_column=negotiation_tasks.auto_1688_enabled; no changes applied"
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
        {"version": MILESTONE_1A_SCHEMA_VERSION},
    ).scalar_one_or_none()
    if existing_version is not None:
        problem = _schema_problem(connection, require_version=True)
        if problem:
            raise Milestone1AMigrationError(f"recorded_migration_is_incomplete: {problem}")
        return "already_applied"

    user_columns = _column_names(connection, "users")
    for column_name, column_sql in _SQLITE_USER_COLUMN_SQL.items():
        if column_name not in user_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE users ADD COLUMN {column_name} {column_sql}"
            )

    task_columns = _column_names(connection, "negotiation_tasks")
    for column_name, column_sql in _SQLITE_TASK_COLUMN_SQL.items():
        if column_name not in task_columns:
            connection.exec_driver_sql(
                f"ALTER TABLE negotiation_tasks ADD COLUMN {column_name} {column_sql}"
            )

    connection.exec_driver_sql(
        """
        UPDATE users
        SET negotiation_autonomy_mode = 'manual'
        WHERE negotiation_autonomy_mode IS NULL
           OR lower(negotiation_autonomy_mode) NOT IN ('manual', 'assisted', 'autopilot')
        """
    )
    connection.exec_driver_sql(
        """
        UPDATE negotiation_tasks
        SET pending_draft_revision = 0
        WHERE pending_draft_revision IS NULL
        """
    )
    # Milestone 1A intentionally retires the legacy auto-send switch.
    connection.exec_driver_sql("UPDATE negotiation_tasks SET auto_1688_enabled = 0")

    problem = _schema_problem(connection, require_version=False)
    if problem:
        raise Milestone1AMigrationError(f"migration_incomplete: {problem}")
    connection.execute(
        text(
            f"INSERT INTO {MIGRATION_TABLE} (version, applied_at) "
            "VALUES (:version, :applied_at)"
        ),
        {
            "version": MILESTONE_1A_SCHEMA_VERSION,
            "applied_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return "applied"


async def apply_milestone_1a_migration(
    target_engine: AsyncEngine,
) -> Milestone1AMigrationResult:
    """Apply the migration explicitly; PostgreSQL is rejected before mutation."""

    dialect = str(target_engine.dialect.name or "unknown")
    if dialect != "sqlite":
        raise Milestone1AMigrationError(
            f"milestone_1a_migration_unsupported_dialect={dialect}; no changes applied"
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
    return Milestone1AMigrationResult(version=MILESTONE_1A_SCHEMA_VERSION, status=status)


async def _main() -> None:
    migration_engine = create_async_engine(settings.database_url, future=True)
    try:
        result = await apply_milestone_1a_migration(migration_engine)
        await verify_milestone_1a_schema(migration_engine)
        print(f"migration_version={result.version}")
        print(f"migration_status={result.status}")
        print("schema_verification=passed")
    finally:
        await migration_engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
