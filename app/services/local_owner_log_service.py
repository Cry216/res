from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.storage.local_owner_log_repo import (
    LocalOwnerLogRepository,
    OwnerLogStats,
    local_owner_log_repo,
)

logger = logging.getLogger(__name__)


class LocalOwnerLogService:
    def __init__(self, repo: LocalOwnerLogRepository | None = None) -> None:
        self._repo = repo or local_owner_log_repo

    def is_admin(self, telegram_user_id: int | None) -> bool:
        return bool(telegram_user_id is not None and telegram_user_id in settings.admin_telegram_ids)

    async def log_audit(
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
    ) -> None:
        try:
            await asyncio.to_thread(
                self._repo.save_audit_log,
                telegram_user_id=telegram_user_id,
                telegram_username=telegram_username,
                telegram_first_name=telegram_first_name,
                telegram_language_code=telegram_language_code,
                event_type=event_type,
                feature=feature,
                command=command,
                status=status,
                mode=mode,
                supplier_url=supplier_url,
                kaspi_url=kaspi_url,
                risk_level=risk_level,
                safe_guard_result=safe_guard_result,
                sanitized_message=sanitized_message,
                sanitized_error=sanitized_error,
                metadata=metadata,
            )
        except Exception:
            logger.exception("local_owner_audit_log_failed")

    async def log_audit_from_message(
        self,
        message: Any,
        *,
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
    ) -> None:
        user = getattr(message, "from_user", None)
        await self.log_audit(
            telegram_user_id=getattr(user, "id", None) or getattr(getattr(message, "chat", None), "id", None),
            telegram_username=getattr(user, "username", None),
            telegram_first_name=getattr(user, "first_name", None),
            telegram_language_code=getattr(user, "language_code", None),
            event_type=event_type,
            feature=feature,
            command=command,
            status=status,
            mode=mode,
            supplier_url=supplier_url,
            kaspi_url=kaspi_url,
            risk_level=risk_level,
            safe_guard_result=safe_guard_result,
            sanitized_message=sanitized_message,
            sanitized_error=sanitized_error,
            metadata=metadata,
        )

    async def log_supplier_conversation(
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
    ) -> None:
        try:
            await asyncio.to_thread(
                self._repo.save_supplier_conversation,
                telegram_user_id=telegram_user_id,
                supplier_url=supplier_url,
                supplier_message_original=supplier_message_original,
                supplier_message_translation=supplier_message_translation,
                generated_chinese_reply=generated_chinese_reply,
                risk_level=risk_level,
                next_step=next_step,
                metadata=metadata,
            )
        except Exception:
            logger.exception("local_owner_supplier_conversation_log_failed")

    async def recent_logs(self, *, limit: int = 10) -> list[dict[str, Any]]:
        try:
            return await asyncio.to_thread(self._repo.get_recent_audit_logs, limit=limit)
        except Exception:
            logger.exception("local_owner_recent_logs_failed")
            return []

    async def stats(self) -> OwnerLogStats:
        try:
            return await asyncio.to_thread(self._repo.get_stats)
        except Exception:
            logger.exception("local_owner_log_stats_failed")
            return OwnerLogStats(0, 0, 0, 0, 0)

    async def export_audit_logs(self) -> Path | None:
        try:
            return await asyncio.to_thread(self._repo.export_audit_logs_csv)
        except Exception:
            logger.exception("local_owner_export_audit_logs_failed")
            return None

    async def export_supplier_conversations(self) -> Path | None:
        try:
            return await asyncio.to_thread(self._repo.export_supplier_conversations_csv)
        except Exception:
            logger.exception("local_owner_export_supplier_chats_failed")
            return None


local_owner_log_service = LocalOwnerLogService()
