from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.models import Base


engine = create_async_engine(settings.database_url, future=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session


async def init_db() -> None:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.run_sync(_ensure_negotiation_tasks_schema)
        await connection.run_sync(_ensure_negotiation_messages_schema)
        await connection.run_sync(_ensure_watch_1688_reply_tasks_schema)
        await connection.run_sync(_ensure_user_1688_sessions_schema)
        await connection.run_sync(_ensure_user_1688_auth_sessions_schema)


def _ensure_negotiation_tasks_schema(connection) -> None:
    inspector = inspect(connection)
    if "negotiation_tasks" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("negotiation_tasks")}
    missing_columns = {
        "product_url": "TEXT",
        "supplier_chat_url": "TEXT",
        "sent_message_ru": "TEXT",
        "sent_message_zh": "TEXT",
        "last_supplier_messages_json": "JSON",
        "last_check_result_json": "JSON",
        "negotiation_memory_json": "JSON",
        "pending_suggested_reply_json": "JSON",
        "auto_1688_enabled": "BOOLEAN DEFAULT FALSE",
        "auto_1688_paused_reason": "TEXT",
        "auto_1688_paused_at": "DATETIME",
        "last_negotiation_status": "TEXT",
        "last_check_at": "DATETIME",
        "last_error": "TEXT",
        "updated_at": "DATETIME",
    }
    for column_name, column_type in missing_columns.items():
        if column_name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE negotiation_tasks ADD COLUMN {column_name} {column_type}")

    connection.exec_driver_sql(
        """
        UPDATE negotiation_tasks
        SET product_url = supplier_url
        WHERE product_url IS NULL AND supplier_url IS NOT NULL
        """
    )
    connection.exec_driver_sql(
        """
        UPDATE negotiation_tasks
        SET sent_message_ru = conditions
        WHERE sent_message_ru IS NULL AND conditions IS NOT NULL
        """
    )
    connection.exec_driver_sql(
        """
        UPDATE negotiation_tasks
        SET auto_1688_enabled = FALSE
        WHERE auto_1688_enabled IS NULL
        """
    )


def _ensure_negotiation_messages_schema(connection) -> None:
    inspector = inspect(connection)
    if "negotiation_messages" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("negotiation_messages")}
    missing_columns = {
        "task_id": "INTEGER",
        "telegram_user_id": "BIGINT",
        "direction": "VARCHAR(20)",
        "message_type": "VARCHAR(50)",
        "message_zh": "TEXT",
        "message_ru": "TEXT",
        "instruction": "TEXT",
        "instruction_normalized": "TEXT",
        "idempotency_key": "VARCHAR(128)",
        "context_hash": "VARCHAR(128)",
        "check_context_at": "DATETIME",
        "status": "VARCHAR(50)",
        "sent_at": "DATETIME",
        "created_at": "DATETIME",
        "metadata_json": "TEXT",
    }
    for column_name, column_type in missing_columns.items():
        if column_name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE negotiation_messages ADD COLUMN {column_name} {column_type}")


def _ensure_watch_1688_reply_tasks_schema(connection) -> None:
    inspector = inspect(connection)
    if "watch_1688_reply_tasks" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("watch_1688_reply_tasks")}
    missing_columns = {
        "notify_empty_every": "INTEGER",
        "consecutive_empty_checks": "INTEGER DEFAULT 0",
    }
    for column_name, column_type in missing_columns.items():
        if column_name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE watch_1688_reply_tasks ADD COLUMN {column_name} {column_type}")

    connection.exec_driver_sql(
        """
        UPDATE watch_1688_reply_tasks
        SET consecutive_empty_checks = 0
        WHERE consecutive_empty_checks IS NULL
        """
    )


def _ensure_user_1688_sessions_schema(connection) -> None:
    inspector = inspect(connection)
    if "user_1688_sessions" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("user_1688_sessions")}
    missing_columns = {
        "telegram_user_id": "BIGINT",
        "profile_dir": "VARCHAR(512)",
        "auth_status": "VARCHAR(50)",
        "auth_started_at": "DATETIME",
        "auth_completed_at": "DATETIME",
        "last_check_at": "DATETIME",
        "last_auth_error": "TEXT",
        "created_at": "DATETIME",
        "updated_at": "DATETIME",
    }
    for column_name, column_type in missing_columns.items():
        if column_name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE user_1688_sessions ADD COLUMN {column_name} {column_type}")

    connection.exec_driver_sql(
        """
        UPDATE user_1688_sessions
        SET auth_status = 'not_connected'
        WHERE auth_status IS NULL OR auth_status = ''
        """
    )


def _ensure_user_1688_auth_sessions_schema(connection) -> None:
    inspector = inspect(connection)
    if "user_1688_auth_sessions" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("user_1688_auth_sessions")}
    missing_columns = {
        "telegram_user_id": "BIGINT",
        "token_hash": "VARCHAR(128)",
        "public_id": "VARCHAR(64)",
        "profile_dir": "VARCHAR(512)",
        "status": "VARCHAR(50)",
        "expires_at": "DATETIME",
        "created_at": "DATETIME",
        "used_at": "DATETIME",
        "revoked_at": "DATETIME",
        "completed_at": "DATETIME",
        "last_error": "TEXT",
    }
    for column_name, column_type in missing_columns.items():
        if column_name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE user_1688_auth_sessions ADD COLUMN {column_name} {column_type}")

    connection.exec_driver_sql(
        """
        UPDATE user_1688_auth_sessions
        SET status = 'created'
        WHERE status IS NULL OR status = ''
        """
    )
