from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Protocol

from app.core.config import settings
from app.domain.models import ProductCandidate


logger = logging.getLogger(__name__)


class CacheService(Protocol):
    async def get_candidates(self, key: str) -> list[ProductCandidate] | None:
        ...

    async def set_candidates(self, key: str, candidates: list[ProductCandidate], ttl_seconds: int = 3600) -> None:
        ...


@dataclass(slots=True)
class _MemoryValue:
    expires_at: float
    value: list[dict]


class InMemoryCacheService:
    def __init__(self) -> None:
        self._values: dict[str, _MemoryValue] = {}

    async def get_candidates(self, key: str) -> list[ProductCandidate] | None:
        cached = self._values.get(key)
        if not cached:
            return None

        if cached.expires_at < time.time():
            self._values.pop(key, None)
            return None

        return [ProductCandidate.from_dict(item) for item in cached.value]

    async def set_candidates(self, key: str, candidates: list[ProductCandidate], ttl_seconds: int = 3600) -> None:
        self._values[key] = _MemoryValue(
            expires_at=time.time() + ttl_seconds,
            value=[candidate.to_dict() for candidate in candidates],
        )


class RedisCacheService:
    def __init__(self, redis_url: str, fallback: CacheService | None = None) -> None:
        self.redis_url = redis_url
        self.fallback = fallback or InMemoryCacheService()
        self._client = None

    async def get_candidates(self, key: str) -> list[ProductCandidate] | None:
        client = await self._get_client()
        if client is None:
            return await self.fallback.get_candidates(key)

        try:
            raw_value = await client.get(key)
            if not raw_value:
                return None
            payload = json.loads(raw_value)
            return [ProductCandidate.from_dict(item) for item in payload]
        except Exception as exc:
            logger.info("cache_read_failed backend=redis error=%s", exc.__class__.__name__)
            return await self.fallback.get_candidates(key)

    async def set_candidates(self, key: str, candidates: list[ProductCandidate], ttl_seconds: int = 3600) -> None:
        await self.fallback.set_candidates(key, candidates, ttl_seconds=ttl_seconds)
        client = await self._get_client()
        if client is None:
            return

        try:
            payload = json.dumps([candidate.to_dict() for candidate in candidates])
            await client.set(key, payload, ex=ttl_seconds)
        except Exception as exc:
            logger.info("cache_write_failed backend=redis error=%s", exc.__class__.__name__)

    async def _get_client(self):
        if self._client is not None:
            return self._client

        try:
            import redis.asyncio as redis

            client = redis.from_url(self.redis_url, socket_connect_timeout=0.2, socket_timeout=0.5)
            await client.ping()
            self._client = client
            return self._client
        except Exception as exc:
            logger.info("cache_unavailable backend=redis error=%s", exc.__class__.__name__)
            return None


def get_cache_service() -> CacheService:
    if settings.redis_url:
        return RedisCacheService(settings.redis_url)

    return InMemoryCacheService()
