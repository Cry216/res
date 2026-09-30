from __future__ import annotations

import asyncio
from functools import wraps

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

import app.bot.runner as bot_runner
import app.db.session as session_module
from app.db.milestone_1a_migration import (
    MIGRATION_TABLE,
    MILESTONE_1A_SCHEMA_VERSION,
    Milestone1AMigrationError,
    Milestone1ASchemaError,
    apply_milestone_1a_migration,
    verify_milestone_1a_schema,
)


def _run_async(test):
    @wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return wrapper


async def _create_legacy_schema(engine) -> None:
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                username VARCHAR(255),
                unrelated_user_data TEXT
            )
            """
        )
        await connection.exec_driver_sql(
            """
            CREATE TABLE negotiation_tasks (
                task_id INTEGER PRIMARY KEY,
                telegram_user_id BIGINT NOT NULL,
                supplier_url TEXT NOT NULL,
                conditions TEXT NOT NULL,
                status VARCHAR(50) NOT NULL,
                auto_1688_enabled BOOLEAN NOT NULL DEFAULT 0,
                unrelated_task_data TEXT
            )
            """
        )


@_run_async
async def test_sqlite_migration_is_idempotent_and_preserves_unrelated_data(tmp_path) -> None:
    database_path = tmp_path / "migration.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    try:
        await _create_legacy_schema(engine)
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "INSERT INTO users (id, telegram_id, username, unrelated_user_data) "
                "VALUES (1, 11, 'buyer', 'keep-user')"
            )
            await connection.exec_driver_sql(
                "INSERT INTO negotiation_tasks "
                "(task_id, telegram_user_id, supplier_url, conditions, status, auto_1688_enabled, unrelated_task_data) "
                "VALUES (1, 11, 'product', 'terms', 'NEEDS_REVIEW', 1, 'keep-task')"
            )

        first = await apply_milestone_1a_migration(engine)
        second = await apply_milestone_1a_migration(engine)
        await verify_milestone_1a_schema(engine)

        assert first.status == "applied"
        assert second.status == "already_applied"
        async with engine.connect() as connection:
            user = (
                await connection.execute(
                    text(
                        "SELECT negotiation_autonomy_mode, unrelated_user_data "
                        "FROM users WHERE id = 1"
                    )
                )
            ).one()
            task = (
                await connection.execute(
                    text(
                        "SELECT auto_1688_enabled, pending_draft_revision, unrelated_task_data "
                        "FROM negotiation_tasks WHERE task_id = 1"
                    )
                )
            ).one()
            version_count = (
                await connection.execute(
                    text(
                        f"SELECT count(*) FROM {MIGRATION_TABLE} "
                        "WHERE version = :version"
                    ),
                    {"version": MILESTONE_1A_SCHEMA_VERSION},
                )
            ).scalar_one()
            await connection.exec_driver_sql(
                "INSERT INTO users (id, telegram_id, username) VALUES (2, 12, 'new-buyer')"
            )
            await connection.commit()
        async with engine.connect() as connection:
            new_mode = (
                await connection.execute(
                    text("SELECT negotiation_autonomy_mode FROM users WHERE id = 2")
                )
            ).scalar_one()

        assert tuple(user) == ("manual", "keep-user")
        assert tuple(task) == (0, 0, "keep-task")
        assert version_count == 1
        assert new_mode == "manual"
    finally:
        await engine.dispose()


@_run_async
async def test_concurrent_sqlite_migrations_serialize_safely(tmp_path) -> None:
    database_path = tmp_path / "concurrent.db"
    setup_engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    await _create_legacy_schema(setup_engine)
    await setup_engine.dispose()

    first_engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    second_engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    try:
        results = await asyncio.gather(
            apply_milestone_1a_migration(first_engine),
            apply_milestone_1a_migration(second_engine),
        )
        assert sorted(result.status for result in results) == ["already_applied", "applied"]
        await verify_milestone_1a_schema(first_engine)
    finally:
        await first_engine.dispose()
        await second_engine.dispose()


@_run_async
async def test_startup_verifier_refuses_unmigrated_and_partial_schema_without_mutating(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'partial.db').as_posix()}")
    try:
        await _create_legacy_schema(engine)
        with pytest.raises(Milestone1ASchemaError, match="missing_tables=app_schema_migrations"):
            await verify_milestone_1a_schema(engine)
        original_engine = session_module.engine
        session_module.engine = engine
        try:
            with pytest.raises(Milestone1ASchemaError):
                await session_module.init_db()
        finally:
            session_module.engine = original_engine
    finally:
        async with engine.connect() as connection:
            user_columns = await connection.run_sync(
                lambda sync_connection: {
                    column["name"] for column in inspect(sync_connection).get_columns("users")
                }
            )
        assert "negotiation_autonomy_mode" not in user_columns
        await engine.dispose()


@_run_async
async def test_recorded_but_partial_schema_is_rejected_without_attempted_repair(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'recorded-partial.db').as_posix()}")
    try:
        await _create_legacy_schema(engine)
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN negotiation_autonomy_mode "
                "VARCHAR(20) NOT NULL DEFAULT 'manual'"
            )
            await connection.exec_driver_sql(
                f"CREATE TABLE {MIGRATION_TABLE} ("
                "version VARCHAR(100) PRIMARY KEY NOT NULL, applied_at TEXT NOT NULL)"
            )
            await connection.execute(
                text(
                    f"INSERT INTO {MIGRATION_TABLE} (version, applied_at) "
                    "VALUES (:version, 'partial')"
                ),
                {"version": MILESTONE_1A_SCHEMA_VERSION},
            )

        with pytest.raises(Milestone1ASchemaError, match="missing_columns=negotiation_tasks"):
            await verify_milestone_1a_schema(engine)
        with pytest.raises(Milestone1AMigrationError, match="recorded_migration_is_incomplete"):
            await apply_milestone_1a_migration(engine)

        async with engine.connect() as connection:
            task_columns = await connection.run_sync(
                lambda sync_connection: {
                    column["name"]
                    for column in inspect(sync_connection).get_columns("negotiation_tasks")
                }
            )
        assert "pending_draft_revision" not in task_columns
    finally:
        await engine.dispose()


@_run_async
async def test_bot_startup_propagates_schema_verification_failure(monkeypatch) -> None:
    sentinel = Milestone1ASchemaError("schema-not-ready")

    async def fail_verification() -> None:
        raise sentinel

    class ExplodingBot:
        def __init__(self, **kwargs) -> None:
            raise AssertionError("Bot must not be constructed after schema verification fails")

    monkeypatch.setattr(bot_runner, "configure_logging", lambda: None)
    monkeypatch.setattr(bot_runner, "validate_bot_token", lambda value: "123456:TEST_TOKEN_VALUE_ABC")
    monkeypatch.setattr(bot_runner, "_log_instance_configuration", lambda: None)
    monkeypatch.setattr(bot_runner, "init_db", fail_verification)
    monkeypatch.setattr(bot_runner, "Bot", ExplodingBot)

    with pytest.raises(Milestone1ASchemaError) as raised:
        await bot_runner.main()
    assert raised.value is sentinel


@_run_async
async def test_postgresql_migration_is_rejected_before_connect_or_mutation() -> None:
    class FakePostgresEngine:
        dialect = type("Dialect", (), {"name": "postgresql"})()

        def connect(self):
            raise AssertionError("unsupported migration must reject before connecting")

    with pytest.raises(
        Milestone1AMigrationError,
        match="unsupported_dialect=postgresql; no changes applied",
    ):
        await apply_milestone_1a_migration(FakePostgresEngine())  # type: ignore[arg-type]
