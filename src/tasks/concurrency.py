from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from src.core.config import NegotiatorSettings, settings


_ACQUIRE_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local ttl_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local token = ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) < limit then
  redis.call('ZADD', key, now + ttl_ms, token)
  redis.call('PEXPIRE', key, ttl_ms)
  return 1
end
return 0
"""

_LOCAL_SEMAPHORE: asyncio.Semaphore | None = None


@dataclass(slots=True)
class _RedisSlot:
    redis: Any
    key: str
    token: str
    ttl_ms: int
    heartbeat_task: asyncio.Task[None] | None = None


class PlaywrightSlotLimiter:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self._settings.taskiq_broker == "redis":
            redis_slot = await self._acquire_redis_slot()
            try:
                yield
            finally:
                await asyncio.shield(self._release_redis_slot(redis_slot))
            return

        semaphore = self._local_semaphore()
        await semaphore.acquire()
        try:
            yield
        finally:
            semaphore.release()

    async def _acquire_redis_slot(self) -> _RedisSlot:
        from redis.asyncio import Redis
        from redis.retry import Retry
        from redis.backoff import ExponentialBackoff
        from redis.exceptions import ConnectionError, TimeoutError

        retry = Retry(ExponentialBackoff(cap=5, base=0.5), retries=5)
        redis = Redis.from_url(
            self._settings.redis_url,
            decode_responses=True,
            retry=retry,
            retry_on_timeout=True,
            retry_on_error=[ConnectionError, TimeoutError],
        )
        key = "negotiator:playwright_slots"
        token = str(uuid.uuid4())
        ttl_ms = self._settings.playwright_slot_ttl_seconds * 1_000
        deadline = time.monotonic() + self._settings.playwright_slot_acquire_timeout_seconds

        while time.monotonic() < deadline:
            now_ms = int(time.time() * 1_000)
            acquired = await redis.eval(
                _ACQUIRE_SCRIPT,
                1,
                key,
                now_ms,
                ttl_ms,
                self._settings.max_playwright_contexts,
                token,
            )
            if int(acquired) == 1:
                slot = _RedisSlot(redis=redis, key=key, token=token, ttl_ms=ttl_ms)
                slot.heartbeat_task = asyncio.create_task(self._heartbeat(slot))
                return slot
            await asyncio.sleep(1.0)

        await _close_redis(redis)
        raise TimeoutError("playwright_concurrency_slot_timeout")

    async def _release_redis_slot(self, slot: _RedisSlot) -> None:
        if slot.heartbeat_task is not None:
            slot.heartbeat_task.cancel()
            await asyncio.gather(slot.heartbeat_task, return_exceptions=True)
        try:
            await slot.redis.zrem(slot.key, slot.token)
        finally:
            await _close_redis(slot.redis)

    async def _heartbeat(self, slot: _RedisSlot) -> None:
        interval = max(5.0, slot.ttl_ms / 3_000)
        while True:
            await asyncio.sleep(interval)
            expires_at = int(time.time() * 1_000) + slot.ttl_ms
            await slot.redis.zadd(slot.key, {slot.token: expires_at})
            await slot.redis.pexpire(slot.key, slot.ttl_ms)

    def _local_semaphore(self) -> asyncio.Semaphore:
        global _LOCAL_SEMAPHORE
        if _LOCAL_SEMAPHORE is None:
            _LOCAL_SEMAPHORE = asyncio.Semaphore(self._settings.max_playwright_contexts)
        return _LOCAL_SEMAPHORE


async def _close_redis(redis: Any) -> None:
    close = getattr(redis, "aclose", None)
    if callable(close):
        await close()
        return
    await redis.close()
