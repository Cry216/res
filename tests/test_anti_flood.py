from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from src.services.anti_flood import (
    PRODUCT_CACHE_HARD_TTL_SECONDS,
    PRODUCT_STALE_REVALIDATE_AFTER_SECONDS,
    build_product_cache_keys,
    cache_product_result_and_release_lock,
    enqueue_supplier_negotiation_with_deduplication,
    sanitize_product_url,
)


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.expirations: dict[str, int | None] = {}
        self.closed = False

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(
        self,
        key: str,
        value: Any,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.expirations[key] = ex
        return True

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def ttl(self, key: str) -> int:
        return self.expirations.get(key) or -1

    async def delete(self, key: str) -> int:
        existed = key in self.values
        self.values.pop(key, None)
        return int(existed)

    async def eval(self, script: str, _: int, key: str, token: str, *args: Any) -> int:
        if self.values.get(key) != token:
            return 0
        if "DEL" in script:
            self.values.pop(key, None)
        return 1

    async def aclose(self) -> None:
        self.closed = True


class FakeTask:
    task_id = "task-1"


def test_sanitize_product_url_removes_tracking_fragment_and_sorts_query() -> None:
    assert (
        sanitize_product_url(
            " HTTPS://Detail.1688.com/offer/123.html?utm_source=x&b=2&spm=abc&a=1#frag "
        )
        == "https://detail.1688.com/offer/123.html?a=1&b=2"
    )


def test_cached_result_returns_without_enqueueing() -> None:
    async def run() -> None:
        redis = FakeRedis()
        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        redis.values[keys.cache_key] = json.dumps(
            {
                "product_url": keys.sanitized_url,
                "status": "completed",
                "summary": "Already done",
                "telegram_id": 1,
            }
        )

        async def fail_enqueue(*_: Any, **__: Any) -> FakeTask:
            raise AssertionError("cached request should not enqueue")

        submission = await enqueue_supplier_negotiation_with_deduplication(
            42,
            keys.sanitized_url,
            redis_client=redis,
            task_enqueuer=fail_enqueue,
            watch_task_result=False,
        )

        assert submission.status == "cached"
        assert submission.result is not None
        assert submission.result["summary"] == "Already done"
        assert submission.result["telegram_id"] == 42

    asyncio.run(run())


def test_missing_cache_acquires_lock_and_enqueues_once() -> None:
    async def run() -> None:
        redis = FakeRedis()
        calls: list[dict[str, Any]] = []

        async def enqueue(
            telegram_id: int,
            product_url: str,
            *,
            dedupe_lock_token: str | None,
            notify_user: bool,
            **kwargs: Any,
        ) -> FakeTask:
            calls.append(
                {
                    "telegram_id": telegram_id,
                    "product_url": product_url,
                    "dedupe_lock_token": dedupe_lock_token,
                    "notify_user": notify_user,
                }
            )
            return FakeTask()

        submission = await enqueue_supplier_negotiation_with_deduplication(
            42,
            "https://detail.1688.com/offer/123.html?utm_campaign=noise",
            redis_client=redis,
            task_enqueuer=enqueue,
            watch_task_result=False,
        )

        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        assert submission.status == "queued"
        assert submission.task_id == "task-1"
        assert len(calls) == 1
        assert calls[0]["product_url"] == keys.sanitized_url
        assert calls[0]["dedupe_lock_token"]
        assert calls[0]["notify_user"] is True
        assert redis.values[keys.lock_key] == calls[0]["dedupe_lock_token"]

    asyncio.run(run())


def test_duplicate_request_waits_for_cached_result() -> None:
    async def run() -> None:
        redis = FakeRedis()
        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        redis.values[keys.lock_key] = "owner-token"

        async def fail_enqueue(*_: Any, **__: Any) -> FakeTask:
            raise AssertionError("locked duplicate should wait for cache")

        async def publish_cache() -> None:
            await asyncio.sleep(0.02)
            redis.values[keys.cache_key] = json.dumps(
                {
                    "product_url": keys.sanitized_url,
                    "status": "completed",
                    "summary": "Finished by another worker",
                }
            )

        publisher = asyncio.create_task(publish_cache())
        submission = await enqueue_supplier_negotiation_with_deduplication(
            99,
            keys.sanitized_url,
            redis_client=redis,
            task_enqueuer=fail_enqueue,
            poll_interval_seconds=0.01,
            wait_timeout_seconds=1,
            watch_task_result=False,
        )
        await publisher

        assert submission.status == "waited"
        assert submission.result is not None
        assert submission.result["summary"] == "Finished by another worker"
        assert submission.result["telegram_id"] == 99

    asyncio.run(run())


def test_cache_write_drops_original_telegram_id_and_releases_owned_lock() -> None:
    async def run() -> None:
        redis = FakeRedis()
        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        redis.values[keys.lock_key] = "owner-token"

        await cache_product_result_and_release_lock(
            keys.sanitized_url,
            {
                "telegram_id": 1,
                "product_url": keys.sanitized_url,
                "status": "completed",
                "summary": "Done",
            },
            "owner-token",
            redis_client=redis,
        )

        cached = json.loads(redis.values[keys.cache_key])
        assert cached["data"] == {
            "product_url": keys.sanitized_url,
            "status": "completed",
            "summary": "Done",
        }
        assert cached["__ultraguard_cache_meta"]["fresh_ttl_seconds"] == 3600
        assert redis.expirations[keys.cache_key] == PRODUCT_CACHE_HARD_TTL_SECONDS
        assert keys.lock_key not in redis.values

    asyncio.run(run())


def test_stale_cache_returns_immediately_and_schedules_silent_revalidation() -> None:
    async def run() -> None:
        redis = FakeRedis()
        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        redis.values[keys.cache_key] = json.dumps(
            _wrapped_cache_payload(
                {
                    "product_url": keys.sanitized_url,
                    "status": "completed",
                    "summary": "Old but usable",
                },
                age_seconds=PRODUCT_STALE_REVALIDATE_AFTER_SECONDS + 1,
            )
        )

        calls: list[dict[str, Any]] = []

        async def enqueue(
            telegram_id: int,
            product_url: str,
            *,
            dedupe_lock_token: str | None,
            notify_user: bool,
            **kwargs: Any,
        ) -> FakeTask:
            calls.append(
                {
                    "telegram_id": telegram_id,
                    "product_url": product_url,
                    "dedupe_lock_token": dedupe_lock_token,
                    "notify_user": notify_user,
                }
            )
            return FakeTask()

        submission = await enqueue_supplier_negotiation_with_deduplication(
            42,
            keys.sanitized_url,
            redis_client=redis,
            task_enqueuer=enqueue,
            watch_task_result=False,
        )
        await asyncio.sleep(0)

        assert submission.status == "stale"
        assert submission.result is not None
        assert submission.result["summary"] == "Old but usable"
        assert len(calls) == 1
        assert calls[0]["product_url"] == keys.sanitized_url
        assert calls[0]["dedupe_lock_token"]
        assert calls[0]["notify_user"] is False
        assert redis.values[keys.lock_key] == calls[0]["dedupe_lock_token"]

    asyncio.run(run())


def test_stale_cache_does_not_spawn_duplicate_revalidation_when_locked() -> None:
    async def run() -> None:
        redis = FakeRedis()
        keys = build_product_cache_keys("https://detail.1688.com/offer/123.html")
        redis.values[keys.cache_key] = json.dumps(
            _wrapped_cache_payload(
                {
                    "product_url": keys.sanitized_url,
                    "status": "completed",
                    "summary": "Old but usable",
                },
                age_seconds=PRODUCT_STALE_REVALIDATE_AFTER_SECONDS + 1,
            )
        )
        redis.values[keys.lock_key] = "already-refreshing"

        async def fail_enqueue(*_: Any, **__: Any) -> FakeTask:
            raise AssertionError("existing revalidation lock should suppress enqueue")

        submission = await enqueue_supplier_negotiation_with_deduplication(
            42,
            keys.sanitized_url,
            redis_client=redis,
            task_enqueuer=fail_enqueue,
            watch_task_result=False,
        )
        await asyncio.sleep(0)

        assert submission.status == "stale"
        assert submission.result is not None
        assert submission.result["summary"] == "Old but usable"
        assert redis.values[keys.lock_key] == "already-refreshing"

    asyncio.run(run())


def _wrapped_cache_payload(payload: dict[str, Any], *, age_seconds: float) -> dict[str, Any]:
    return {
        "__ultraguard_cache_meta": {
            "cached_at": time.time() - age_seconds,
            "fresh_ttl_seconds": 3600,
            "revalidate_after_seconds": PRODUCT_STALE_REVALIDATE_AFTER_SECONDS,
        },
        "data": payload,
    }
