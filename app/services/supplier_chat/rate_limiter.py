from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.config import settings


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _SendEvent:
    telegram_id: int
    supplier_key: str
    created_at: datetime


class SupplierChatRateLimiter:
    def __init__(self) -> None:
        self._sent_events: list[_SendEvent] = []

    def check(self, *, telegram_id: int, supplier_key: str) -> RateLimitResult:
        now = datetime.now(timezone.utc)
        self._prune(now)

        user_events = [event for event in self._sent_events if event.telegram_id == telegram_id]
        supplier_events = [event for event in user_events if event.supplier_key == supplier_key]

        if supplier_events:
            seconds_since_last = (now - supplier_events[-1].created_at).total_seconds()
            if seconds_since_last < settings.min_1688_seconds_between_messages:
                wait_seconds = int(settings.min_1688_seconds_between_messages - seconds_since_last)
                return RateLimitResult(False, f"нужно подождать еще {wait_seconds} сек. перед следующим сообщением")

        hour_ago = now - timedelta(hours=1)
        recent_supplier_count = sum(1 for event in supplier_events if event.created_at >= hour_ago)
        if recent_supplier_count >= settings.max_1688_messages_per_supplier_per_hour:
            return RateLimitResult(False, "лимит сообщений этому поставщику за час исчерпан")

        day_ago = now - timedelta(days=1)
        suppliers_today = {
            event.supplier_key
            for event in user_events
            if event.created_at >= day_ago
        }
        if supplier_key not in suppliers_today and len(suppliers_today) >= settings.max_1688_suppliers_per_day:
            return RateLimitResult(False, "лимит поставщиков 1688 на сегодня исчерпан")

        return RateLimitResult(True)

    def record_sent(self, *, telegram_id: int, supplier_key: str) -> None:
        now = datetime.now(timezone.utc)
        self._prune(now)
        self._sent_events.append(_SendEvent(telegram_id=telegram_id, supplier_key=supplier_key, created_at=now))

    def _prune(self, now: datetime) -> None:
        keep_after = now - timedelta(days=1)
        self._sent_events = [event for event in self._sent_events if event.created_at >= keep_after]


supplier_chat_rate_limiter = SupplierChatRateLimiter()
