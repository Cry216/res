from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.security.sanitizer import metadata_to_json, sanitize_error, sanitize_text

LOCAL_LOG_DB_PATH = settings.local_owner_log_db_path
EXPORTS_DIR = settings.exports_dir


@dataclass(frozen=True, slots=True)
class OwnerLogStats:
    total_logs: int
    total_supplier_conversations: int
    logs_today: int
    errors_today: int
    blocked_actions_today: int


class LocalOwnerLogRepository:
    def __init__(
        self,
        *,
        db_path: Path | str = LOCAL_LOG_DB_PATH,
        exports_dir: Path | str = EXPORTS_DIR,
    ) -> None:
        self.db_path = Path(db_path)
        self.exports_dir = Path(exports_dir)

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS owner_audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id INTEGER,
                    telegram_username TEXT,
                    telegram_first_name TEXT,
                    telegram_language_code TEXT,
                    event_type TEXT,
                    feature TEXT,
                    command TEXT,
                    status TEXT,
                    mode TEXT,
                    supplier_url TEXT,
                    kaspi_url TEXT,
                    risk_level TEXT,
                    safe_guard_result TEXT,
                    sanitized_message TEXT,
                    sanitized_error TEXT,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS owner_supplier_conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id INTEGER,
                    supplier_url TEXT,
                    supplier_message_original TEXT,
                    supplier_message_translation TEXT,
                    generated_chinese_reply TEXT,
                    risk_level TEXT,
                    next_step TEXT,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS supplier_1688_sessions (
                    telegram_user_id INTEGER PRIMARY KEY,
                    profile_path TEXT NOT NULL,
                    connected_at TEXT NOT NULL,
                    last_status_check_at TEXT,
                    last_status TEXT,
                    refresh_recommended_at TEXT,
                    status_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def save_audit_log(
        self,
        *,
        telegram_user_id: int | None,
        telegram_username: str | None = None,
        telegram_first_name: str | None = None,
        telegram_language_code: str | None = None,
        event_type: str,
        feature: str | None = None,
        command: str | None = None,
        status: str | None = None,
        mode: str | None = None,
        supplier_url: str | None = None,
        kaspi_url: str | None = None,
        risk_level: str | None = None,
        safe_guard_result: str | None = None,
        sanitized_message: str | None = None,
        sanitized_error: str | None = None,
        metadata: Any = None,
    ) -> int:
        self.initialize()
        created_at = _utc_now()
        values = {
            "telegram_user_id": telegram_user_id,
            "telegram_username": sanitize_text(telegram_username, max_length=255),
            "telegram_first_name": sanitize_text(telegram_first_name, max_length=255),
            "telegram_language_code": sanitize_text(telegram_language_code, max_length=50),
            "event_type": sanitize_text(event_type, max_length=100),
            "feature": sanitize_text(feature, max_length=100),
            "command": sanitize_text(command, max_length=100),
            "status": sanitize_text(status, max_length=50),
            "mode": sanitize_text(mode, max_length=50),
            "supplier_url": sanitize_text(supplier_url, max_length=1000),
            "kaspi_url": sanitize_text(kaspi_url, max_length=1000),
            "risk_level": sanitize_text(risk_level, max_length=50),
            "safe_guard_result": sanitize_text(safe_guard_result, max_length=500),
            "sanitized_message": sanitize_text(sanitized_message),
            "sanitized_error": sanitize_error(sanitized_error),
            "metadata_json": metadata_to_json(metadata),
            "created_at": created_at,
        }
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO owner_audit_logs (
                    telegram_user_id, telegram_username, telegram_first_name,
                    telegram_language_code, event_type, feature, command, status, mode,
                    supplier_url, kaspi_url, risk_level, safe_guard_result,
                    sanitized_message, sanitized_error, metadata_json, created_at
                ) VALUES (
                    :telegram_user_id, :telegram_username, :telegram_first_name,
                    :telegram_language_code, :event_type, :feature, :command, :status, :mode,
                    :supplier_url, :kaspi_url, :risk_level, :safe_guard_result,
                    :sanitized_message, :sanitized_error, :metadata_json, :created_at
                )
                """,
                values,
            )
            return int(cursor.lastrowid)

    def save_supplier_conversation(
        self,
        *,
        telegram_user_id: int,
        supplier_url: str | None = None,
        supplier_message_original: str | None = None,
        supplier_message_translation: str | None = None,
        generated_chinese_reply: str | None = None,
        risk_level: str | None = None,
        next_step: str | None = None,
        metadata: Any = None,
    ) -> int:
        self.initialize()
        values = {
            "telegram_user_id": telegram_user_id,
            "supplier_url": sanitize_text(supplier_url, max_length=1000),
            "supplier_message_original": sanitize_text(supplier_message_original),
            "supplier_message_translation": sanitize_text(supplier_message_translation),
            "generated_chinese_reply": sanitize_text(generated_chinese_reply),
            "risk_level": sanitize_text(risk_level, max_length=50),
            "next_step": sanitize_text(next_step, max_length=1000),
            "metadata_json": metadata_to_json(metadata),
            "created_at": _utc_now(),
        }
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO owner_supplier_conversations (
                    telegram_user_id, supplier_url, supplier_message_original,
                    supplier_message_translation, generated_chinese_reply,
                    risk_level, next_step, metadata_json, created_at
                ) VALUES (
                    :telegram_user_id, :supplier_url, :supplier_message_original,
                    :supplier_message_translation, :generated_chinese_reply,
                    :risk_level, :next_step, :metadata_json, :created_at
                )
                """,
                values,
            )
            return int(cursor.lastrowid)

    def get_recent_audit_logs(self, *, limit: int = 10) -> list[dict[str, Any]]:
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM owner_audit_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def get_stats(self) -> OwnerLogStats:
        self.initialize()
        today_prefix = datetime.now(timezone.utc).date().isoformat()
        with self._connect() as connection:
            total_logs = _scalar_int(connection, "SELECT COUNT(*) FROM owner_audit_logs")
            total_conversations = _scalar_int(connection, "SELECT COUNT(*) FROM owner_supplier_conversations")
            logs_today = _scalar_int(
                connection,
                "SELECT COUNT(*) FROM owner_audit_logs WHERE created_at LIKE ?",
                (f"{today_prefix}%",),
            )
            errors_today = _scalar_int(
                connection,
                """
                SELECT COUNT(*) FROM owner_audit_logs
                WHERE created_at LIKE ?
                  AND (status = 'error' OR sanitized_error IS NOT NULL OR event_type LIKE '%error%')
                """,
                (f"{today_prefix}%",),
            )
            blocked_today = _scalar_int(
                connection,
                """
                SELECT COUNT(*) FROM owner_audit_logs
                WHERE created_at LIKE ?
                  AND (status = 'blocked' OR safe_guard_result LIKE '%blocked%')
                """,
                (f"{today_prefix}%",),
            )
        return OwnerLogStats(
            total_logs=total_logs,
            total_supplier_conversations=total_conversations,
            logs_today=logs_today,
            errors_today=errors_today,
            blocked_actions_today=blocked_today,
        )

    def export_audit_logs_csv(self) -> Path:
        return self._export_table("owner_audit_logs", "audit_logs")

    def export_supplier_conversations_csv(self) -> Path:
        return self._export_table("owner_supplier_conversations", "supplier_conversations")

    def upsert_1688_session(
        self,
        *,
        telegram_user_id: int,
        profile_path: str,
        connected_at: str | None = None,
        last_status_check_at: str | None = None,
        last_status: str | None = None,
        refresh_recommended_at: str | None = None,
        status_reason: str | None = None,
    ) -> dict[str, Any]:
        self.initialize()
        existing = self.get_1688_session(telegram_user_id)
        now = _utc_now()
        values = {
            "telegram_user_id": telegram_user_id,
            "profile_path": profile_path,
            "connected_at": connected_at or (existing or {}).get("connected_at") or now,
            "last_status_check_at": last_status_check_at,
            "last_status": last_status,
            "refresh_recommended_at": refresh_recommended_at,
            "status_reason": sanitize_text(status_reason, max_length=1000),
            "created_at": (existing or {}).get("created_at") or now,
            "updated_at": now,
        }
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO supplier_1688_sessions (
                    telegram_user_id, profile_path, connected_at, last_status_check_at,
                    last_status, refresh_recommended_at, status_reason, created_at, updated_at
                ) VALUES (
                    :telegram_user_id, :profile_path, :connected_at, :last_status_check_at,
                    :last_status, :refresh_recommended_at, :status_reason, :created_at, :updated_at
                )
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    profile_path = excluded.profile_path,
                    connected_at = excluded.connected_at,
                    last_status_check_at = COALESCE(excluded.last_status_check_at, supplier_1688_sessions.last_status_check_at),
                    last_status = COALESCE(excluded.last_status, supplier_1688_sessions.last_status),
                    refresh_recommended_at = COALESCE(excluded.refresh_recommended_at, supplier_1688_sessions.refresh_recommended_at),
                    status_reason = COALESCE(excluded.status_reason, supplier_1688_sessions.status_reason),
                    updated_at = excluded.updated_at
                """,
                values,
            )
        return self.get_1688_session(telegram_user_id) or values

    def get_1688_session(self, telegram_user_id: int) -> dict[str, Any] | None:
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM supplier_1688_sessions WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
        return _row_to_dict(row) if row else None

    def delete_1688_session(self, telegram_user_id: int) -> None:
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM supplier_1688_sessions WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )

    def _export_table(self, table_name: str, prefix: str) -> Path:
        self.initialize()
        export_path = self.exports_dir / f"{prefix}_{datetime.now(timezone.utc).date().isoformat()}.csv"
        with self._connect() as connection:
            rows = connection.execute(f"SELECT * FROM {table_name} ORDER BY id ASC").fetchall()

        fieldnames = list(rows[0].keys()) if rows else _fieldnames_for_table(table_name)
        with export_path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(_row_to_dict(row))
        return export_path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection


def _fieldnames_for_table(table_name: str) -> list[str]:
    if table_name == "owner_supplier_conversations":
        return [
            "id",
            "telegram_user_id",
            "supplier_url",
            "supplier_message_original",
            "supplier_message_translation",
            "generated_chinese_reply",
            "risk_level",
            "next_step",
            "metadata_json",
            "created_at",
        ]
    return [
        "id",
        "telegram_user_id",
        "telegram_username",
        "telegram_first_name",
        "telegram_language_code",
        "event_type",
        "feature",
        "command",
        "status",
        "mode",
        "supplier_url",
        "kaspi_url",
        "risk_level",
        "safe_guard_result",
        "sanitized_message",
        "sanitized_error",
        "metadata_json",
        "created_at",
    ]


def _scalar_int(connection: sqlite3.Connection, query: str, params: tuple[Any, ...] = ()) -> int:
    return int(connection.execute(query, params).fetchone()[0] or 0)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


local_owner_log_repo = LocalOwnerLogRepository()
