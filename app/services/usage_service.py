from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timezone

from app.core.config import settings
from app.db import repositories


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class UsageLimitStatus:
    allowed: bool
    limit: int
    used: int


class UsageService:
    def __init__(self, *, daily_limit: int | None = None) -> None:
        self.daily_limit = daily_limit if daily_limit is not None else settings.default_daily_search_limit

    async def check_daily_limit(self, telegram_id: int) -> UsageLimitStatus:
        if self.daily_limit <= 0:
            return UsageLimitStatus(allowed=True, limit=self.daily_limit, used=0)

        try:
            used = await repositories.count_product_search_jobs_since(
                telegram_id=telegram_id,
                since=_start_of_utc_day(),
            )
        except Exception as exc:
            logger.info("usage_limit_check_failed error=%s", exc.__class__.__name__)
            return UsageLimitStatus(allowed=True, limit=self.daily_limit, used=0)

        allowed = used < self.daily_limit
        if not allowed:
            logger.info(
                "user_limit_exceeded telegram_id=%s used=%s limit=%s",
                telegram_id,
                used,
                self.daily_limit,
            )

        return UsageLimitStatus(allowed=allowed, limit=self.daily_limit, used=used)

    async def record_provider_call(
        self,
        *,
        telegram_id: int,
        username: str | None,
        job_id: int | None,
        provider_name: str,
        operation: str,
        status: str,
        duration_ms: int | None = None,
        error_message: str | None = None,
    ) -> None:
        try:
            await repositories.record_api_usage(
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                provider_name=provider_name,
                operation=operation,
                status=status,
                duration_ms=duration_ms,
                error_message=error_message,
            )
        except Exception as exc:
            logger.info("api_usage_save_failed provider=%s error=%s", provider_name, exc.__class__.__name__)


def _start_of_utc_day() -> datetime:
    now = datetime.now(timezone.utc)
    return datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
