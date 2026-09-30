from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from redis.exceptions import RedisError

from src.core.config import NegotiatorSettings, settings
from src.core.telemetry import capture_exception


logger = logging.getLogger(__name__)

PRODUCT_CACHE_TTL_SECONDS = 3_600
PRODUCT_CACHE_HARD_TTL_SECONDS = 86_400
PRODUCT_STALE_REVALIDATE_AFTER_SECONDS = 2_700
PRODUCT_LOCK_TTL_SECONDS = 300
PRODUCT_POLL_INTERVAL_SECONDS = 2.0
_CACHE_META_KEY = "__ultraguard_cache_meta"
_CACHE_DATA_KEY = "data"

_TRACKING_QUERY_KEYS = {
    "spm",
    "scm",
    "scene",
    "src",
    "from",
    "clickid",
    "sk",
    "ck",
}
_TRACKING_QUERY_PREFIXES = ("utm_",)

_RELEASE_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

_REFRESH_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], tonumber(ARGV[2]))
end
return 0
"""


ProductTaskStatus = Literal["cached", "stale", "queued", "queued_without_redis", "waited"]


class ProductTaskEnqueuer(Protocol):
    async def __call__(
        self,
        telegram_id: int,
        product_url: str,
        *,
        dedupe_lock_token: str | None = None,
        notify_user: bool = True,
        negotiation_prompt: str | None = None,
    ) -> Any:
        """Queue a product task and return the taskiq task handle."""


@dataclass(frozen=True, slots=True)
class ProductCacheKeys:
    sanitized_url: str
    url_hash: str
    cache_key: str
    lock_key: str


@dataclass(frozen=True, slots=True)
class ProductTaskSubmission:
    status: ProductTaskStatus
    sanitized_url: str
    cache_key: str
    lock_key: str
    result: dict[str, Any] | None = None
    task_id: str | None = None

    @property
    def has_result(self) -> bool:
        return self.result is not None


@dataclass(frozen=True, slots=True)
class CachedProductResult:
    result: dict[str, Any]
    age_seconds: float | None
    is_stale: bool


class ProductResultWaitTimeout(TimeoutError):
    """Raised when another task keeps a URL lock longer than the wait budget."""


_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


class UltraGuardService:
    def __init__(
        self,
        *,
        config: NegotiatorSettings = settings,
        redis_client: Any | None = None,
        task_enqueuer: ProductTaskEnqueuer | None = None,
    ) -> None:
        self._config = config
        self._redis_client = redis_client
        self._task_enqueuer = task_enqueuer

    async def enqueue_supplier_negotiation(
        self,
        telegram_id: int,
        product_url: str,
        *,
        poll_interval_seconds: float = PRODUCT_POLL_INTERVAL_SECONDS,
        wait_timeout_seconds: float | None = None,
        watch_task_result: bool = True,
        revalidate_stale_cache: bool = True,
    ) -> ProductTaskSubmission:
        return await enqueue_supplier_negotiation_with_deduplication(
            telegram_id,
            product_url,
            config=self._config,
            redis_client=self._redis_client,
            task_enqueuer=self._task_enqueuer,
            poll_interval_seconds=poll_interval_seconds,
            wait_timeout_seconds=wait_timeout_seconds,
            watch_task_result=watch_task_result,
            revalidate_stale_cache=revalidate_stale_cache,
        )


async def enqueue_supplier_negotiation_with_deduplication(
    telegram_id: int,
    product_url: str,
    *,
    negotiation_prompt: str | None = None,
    config: NegotiatorSettings = settings,
    redis_client: Any | None = None,
    task_enqueuer: ProductTaskEnqueuer | None = None,
    poll_interval_seconds: float = PRODUCT_POLL_INTERVAL_SECONDS,
    wait_timeout_seconds: float | None = None,
    watch_task_result: bool = True,
    revalidate_stale_cache: bool = True,
) -> ProductTaskSubmission:
    """Return a cached result or queue exactly one supplier negotiation per URL."""

    keys = build_product_cache_keys(product_url)
    task_enqueuer = task_enqueuer or _default_supplier_negotiation_enqueuer
    wait_timeout_seconds = wait_timeout_seconds or (
        config.negotiation_task_timeout_seconds + PRODUCT_LOCK_TTL_SECONDS
    )

    print(f"DEBUG: redis_client = {redis_client}, type = {type(redis_client)}")
    redis = redis_client or _new_redis_client(config)
    owns_redis = redis_client is None
    try:
        cached = await _read_cached_product_result(redis, keys.cache_key, telegram_id=telegram_id)
        if cached is not None:
            if cached.is_stale:
                if revalidate_stale_cache:
                    _schedule_stale_revalidation(
                        telegram_id=telegram_id,
                        keys=keys,
                        config=config,
                        redis_client=redis_client,
                        task_enqueuer=task_enqueuer,
                        watch_task_result=watch_task_result,
                        wait_timeout_seconds=wait_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                    )
                return ProductTaskSubmission(
                    status="stale",
                    sanitized_url=keys.sanitized_url,
                    cache_key=keys.cache_key,
                    lock_key=keys.lock_key,
                    result=cached.result,
                )

            return ProductTaskSubmission(
                status="cached",
                sanitized_url=keys.sanitized_url,
                cache_key=keys.cache_key,
                lock_key=keys.lock_key,
                result=cached.result,
            )

        lock_token = _new_lock_token()
        lock_acquired = await redis.set(
            keys.lock_key,
            lock_token,
            nx=True,
            ex=PRODUCT_LOCK_TTL_SECONDS,
        )
        if lock_acquired:
            return await _queue_locked_task(
                telegram_id=telegram_id,
                keys=keys,
                lock_token=lock_token,
                task_enqueuer=task_enqueuer,
                watch_task_result=watch_task_result,
                wait_timeout_seconds=wait_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                negotiation_prompt=negotiation_prompt,
            )

        return await _wait_for_cached_result_or_retry(
            redis=redis,
            telegram_id=telegram_id,
            keys=keys,
            task_enqueuer=task_enqueuer,
            watch_task_result=watch_task_result,
            wait_timeout_seconds=wait_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            negotiation_prompt=negotiation_prompt,
        )
    except RedisError as exc:
        await capture_exception(
            exc,
            event="anti_flood_redis_unavailable",
            telegram_id=telegram_id,
            extra={"product_url": keys.sanitized_url},
        )
        task = await task_enqueuer(
            telegram_id,
            keys.sanitized_url,
            dedupe_lock_token=None,
            notify_user=True,
            negotiation_prompt=negotiation_prompt,
        )
        return ProductTaskSubmission(
            status="queued_without_redis",
            sanitized_url=keys.sanitized_url,
            cache_key=keys.cache_key,
            lock_key=keys.lock_key,
            task_id=_task_id(task),
        )
    finally:
        if owns_redis:
            await _close_redis(redis)


def build_product_cache_keys(product_url: str) -> ProductCacheKeys:
    sanitized_url = sanitize_product_url(product_url)
    url_hash = hashlib.sha256(sanitized_url.encode("utf-8")).hexdigest()
    return ProductCacheKeys(
        sanitized_url=sanitized_url,
        url_hash=url_hash,
        cache_key=f"product:cache:{url_hash}",
        lock_key=f"product:lock:{url_hash}",
    )


def sanitize_product_url(product_url: str) -> str:
    raw_url = (product_url or "").strip()
    parsed = urlsplit(raw_url)
    if not parsed.scheme or not parsed.netloc:
        return raw_url

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") if parsed.path != "/" else parsed.path
    query = _sanitize_query(parsed.query)
    return urlunsplit((scheme, netloc, path, query, ""))


async def cache_product_result_and_release_lock(
    product_url: str,
    result: Mapping[str, Any] | Any,
    lock_token: str | None,
    *,
    config: NegotiatorSettings = settings,
    redis_client: Any | None = None,
) -> None:
    if not lock_token:
        return

    keys = build_product_cache_keys(product_url)
    redis = redis_client or _new_redis_client(config)
    owns_redis = redis_client is None
    try:
        cache_payload = _cacheable_result(result)
        await redis.set(
            keys.cache_key,
            json.dumps(_wrap_cache_payload(cache_payload), ensure_ascii=False, separators=(",", ":"), default=str),
            ex=PRODUCT_CACHE_HARD_TTL_SECONDS,
        )
    except Exception as exc:
        await capture_exception(
            exc,
            event="anti_flood_cache_write_failed",
            extra={"product_url": keys.sanitized_url},
        )
    finally:
        await release_product_lock(
            product_url,
            lock_token,
            config=config,
            redis_client=redis,
        )
        if owns_redis:
            await _close_redis(redis)


async def release_product_lock(
    product_url: str,
    lock_token: str | None,
    *,
    config: NegotiatorSettings = settings,
    redis_client: Any | None = None,
) -> None:
    if not lock_token:
        return

    keys = build_product_cache_keys(product_url)
    redis = redis_client or _new_redis_client(config)
    owns_redis = redis_client is None
    try:
        await redis.eval(_RELEASE_LOCK_SCRIPT, 1, keys.lock_key, lock_token)
    except Exception as exc:
        await capture_exception(
            exc,
            event="anti_flood_lock_release_failed",
            extra={"product_url": keys.sanitized_url},
        )
    finally:
        if owns_redis:
            await _close_redis(redis)


def start_product_lock_heartbeat(
    product_url: str,
    lock_token: str | None,
    *,
    config: NegotiatorSettings = settings,
    interval_seconds: float | None = None,
) -> asyncio.Task[None] | None:
    if not lock_token:
        return None

    interval = interval_seconds or max(1.0, PRODUCT_LOCK_TTL_SECONDS / 3)
    task = asyncio.create_task(
        _product_lock_heartbeat(
            product_url=product_url,
            lock_token=lock_token,
            config=config,
            interval_seconds=interval,
        ),
        name="product-lock-heartbeat",
    )
    _track_background_task(task)
    return task


async def stop_product_lock_heartbeat(task: asyncio.Task[None] | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def _schedule_stale_revalidation(
    *,
    telegram_id: int,
    keys: ProductCacheKeys,
    config: NegotiatorSettings,
    redis_client: Any | None,
    task_enqueuer: ProductTaskEnqueuer,
    watch_task_result: bool,
    wait_timeout_seconds: float,
    poll_interval_seconds: float,
) -> None:
    _track_background_task(
        asyncio.create_task(
            _revalidate_stale_product_cache(
                telegram_id=telegram_id,
                keys=keys,
                config=config,
                redis_client=redis_client,
                task_enqueuer=task_enqueuer,
                watch_task_result=watch_task_result,
                wait_timeout_seconds=wait_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            ),
            name="product-stale-revalidate",
        )
    )


async def _revalidate_stale_product_cache(
    *,
    telegram_id: int,
    keys: ProductCacheKeys,
    config: NegotiatorSettings,
    redis_client: Any | None,
    task_enqueuer: ProductTaskEnqueuer,
    watch_task_result: bool,
    wait_timeout_seconds: float,
    poll_interval_seconds: float,
) -> None:
    redis = redis_client or _new_redis_client(config)
    owns_redis = redis_client is None
    lock_token = _new_lock_token()
    try:
        lock_acquired = await redis.set(
            keys.lock_key,
            lock_token,
            nx=True,
            ex=PRODUCT_LOCK_TTL_SECONDS,
        )
        if not lock_acquired:
            return

        try:
            task = await task_enqueuer(
                telegram_id,
                keys.sanitized_url,
                dedupe_lock_token=lock_token,
                notify_user=False,
            )
        except BaseException:
            await release_product_lock(keys.sanitized_url, lock_token, redis_client=redis)
            raise

        if watch_task_result and hasattr(task, "wait_result"):
            _track_background_task(
                asyncio.create_task(
                    _watch_task_and_cache_result(
                        task=task,
                        telegram_id=telegram_id,
                        product_url=keys.sanitized_url,
                        lock_token=lock_token,
                        wait_timeout_seconds=wait_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                    ),
                    name="product-stale-cache-watch",
                )
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await capture_exception(
            exc,
            event="anti_flood_stale_revalidation_failed",
            telegram_id=telegram_id,
            extra={"product_url": keys.sanitized_url},
        )
    finally:
        if owns_redis:
            await _close_redis(redis)


async def _wait_for_cached_result_or_retry(
    *,
    redis: Any,
    telegram_id: int,
    keys: ProductCacheKeys,
    task_enqueuer: ProductTaskEnqueuer,
    watch_task_result: bool,
    wait_timeout_seconds: float,
    poll_interval_seconds: float,
    negotiation_prompt: str | None = None,
) -> ProductTaskSubmission:
    deadline = asyncio.get_running_loop().time() + wait_timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        cached = await _read_cached_product_result(redis, keys.cache_key, telegram_id=telegram_id)
        if cached is not None:
            return ProductTaskSubmission(
                status="waited",
                sanitized_url=keys.sanitized_url,
                cache_key=keys.cache_key,
                lock_key=keys.lock_key,
                result=cached.result,
            )

        lock_exists = await redis.exists(keys.lock_key)
        if not lock_exists:
            lock_token = _new_lock_token()
            lock_acquired = await redis.set(
                keys.lock_key,
                lock_token,
                nx=True,
                ex=PRODUCT_LOCK_TTL_SECONDS,
            )
            if lock_acquired:
                return await _queue_locked_task(
                    telegram_id=telegram_id,
                    keys=keys,
                    lock_token=lock_token,
                    task_enqueuer=task_enqueuer,
                    watch_task_result=watch_task_result,
                    wait_timeout_seconds=wait_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    negotiation_prompt=negotiation_prompt,
                )

        await asyncio.sleep(poll_interval_seconds)

    cached = await _read_cached_product_result(redis, keys.cache_key, telegram_id=telegram_id)
    if cached is not None:
        return ProductTaskSubmission(
            status="waited",
            sanitized_url=keys.sanitized_url,
            cache_key=keys.cache_key,
            lock_key=keys.lock_key,
            result=cached.result,
        )

    raise ProductResultWaitTimeout(f"product result did not appear in cache for {keys.cache_key}")


async def _queue_locked_task(
    *,
    telegram_id: int,
    keys: ProductCacheKeys,
    lock_token: str,
    task_enqueuer: ProductTaskEnqueuer,
    watch_task_result: bool,
    wait_timeout_seconds: float,
    poll_interval_seconds: float,
    negotiation_prompt: str | None = None,
) -> ProductTaskSubmission:
    try:
        task = await task_enqueuer(
            telegram_id,
            keys.sanitized_url,
            dedupe_lock_token=lock_token,
            notify_user=True,
            negotiation_prompt=negotiation_prompt,
        )
    except BaseException:
        await release_product_lock(keys.sanitized_url, lock_token)
        raise

    if watch_task_result and hasattr(task, "wait_result"):
        _track_background_task(
            asyncio.create_task(
                _watch_task_and_cache_result(
                    task=task,
                    telegram_id=telegram_id,
                    product_url=keys.sanitized_url,
                    lock_token=lock_token,
                    wait_timeout_seconds=wait_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                ),
                name="product-cache-watch",
            )
        )

    return ProductTaskSubmission(
        status="queued",
        sanitized_url=keys.sanitized_url,
        cache_key=keys.cache_key,
        lock_key=keys.lock_key,
        task_id=_task_id(task),
    )


async def _watch_task_and_cache_result(
    *,
    task: Any,
    telegram_id: int,
    product_url: str,
    lock_token: str,
    wait_timeout_seconds: float,
    poll_interval_seconds: float,
) -> None:
    heartbeat = start_product_lock_heartbeat(product_url, lock_token)
    try:
        try:
            result = await task.wait_result(
                check_interval=poll_interval_seconds,
                timeout=wait_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if exc.__class__.__name__ == "TaskiqResultTimeoutError":
                await release_product_lock(product_url, lock_token)
            await capture_exception(
                exc,
                event="anti_flood_task_watch_failed",
                telegram_id=telegram_id,
                extra={"product_url": product_url},
            )
            return

        try:
            result.raise_for_error()
        except Exception as exc:
            await release_product_lock(product_url, lock_token)
            await capture_exception(
                exc,
                event="anti_flood_task_watch_failed",
                telegram_id=telegram_id,
                extra={"product_url": product_url},
            )
            return

        await cache_product_result_and_release_lock(
            product_url,
            result.return_value,
            lock_token,
        )
    finally:
        await stop_product_lock_heartbeat(heartbeat)


async def _product_lock_heartbeat(
    *,
    product_url: str,
    lock_token: str,
    config: NegotiatorSettings,
    interval_seconds: float,
) -> None:
    keys = build_product_cache_keys(product_url)
    redis = _new_redis_client(config)
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            refreshed = await redis.eval(
                _REFRESH_LOCK_SCRIPT,
                1,
                keys.lock_key,
                lock_token,
                PRODUCT_LOCK_TTL_SECONDS,
            )
            if not refreshed:
                return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await capture_exception(
            exc,
            event="anti_flood_lock_heartbeat_failed",
            extra={"product_url": keys.sanitized_url},
        )
    finally:
        await _close_redis(redis)


async def _read_cached_product_result(
    redis: Any,
    cache_key: str,
    *,
    telegram_id: int,
) -> CachedProductResult | None:
    raw_value = await redis.get(cache_key)
    if raw_value is None:
        return None

    if isinstance(raw_value, bytes):
        raw_value = raw_value.decode("utf-8")

    try:
        payload = json.loads(raw_value)
    except (TypeError, json.JSONDecodeError):
        await redis.delete(cache_key)
        return None

    if not isinstance(payload, dict):
        await redis.delete(cache_key)
        return None

    result_payload, cached_at = _unwrap_cache_payload(payload)
    if not isinstance(result_payload, dict):
        await redis.delete(cache_key)
        return None

    age_seconds = await _cache_age_seconds(
        redis,
        cache_key,
        cached_at=cached_at,
    )
    result = dict(result_payload)
    result["telegram_id"] = telegram_id
    return CachedProductResult(
        result=result,
        age_seconds=age_seconds,
        is_stale=age_seconds is not None and age_seconds >= PRODUCT_STALE_REVALIDATE_AFTER_SECONDS,
    )


def _cacheable_result(result: Mapping[str, Any] | Any) -> dict[str, Any]:
    if isinstance(result, Mapping):
        payload = dict(result)
    elif hasattr(result, "model_dump"):
        payload = dict(result.model_dump())
    elif hasattr(result, "dict"):
        payload = dict(result.dict())
    else:
        payload = {"result": result}

    payload.pop("telegram_id", None)
    return payload


def _wrap_cache_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        _CACHE_META_KEY: {
            "cached_at": time.time(),
            "fresh_ttl_seconds": PRODUCT_CACHE_TTL_SECONDS,
            "revalidate_after_seconds": PRODUCT_STALE_REVALIDATE_AFTER_SECONDS,
        },
        _CACHE_DATA_KEY: dict(result),
    }


def _unwrap_cache_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any] | Any, float | None]:
    if _CACHE_META_KEY not in payload or _CACHE_DATA_KEY not in payload:
        return dict(payload), _optional_float(payload.get("cached_at"))

    data = payload.get(_CACHE_DATA_KEY)
    meta = payload.get(_CACHE_META_KEY)
    cached_at = None
    if isinstance(meta, Mapping):
        cached_at = _optional_float(meta.get("cached_at"))
    return data, cached_at


async def _cache_age_seconds(
    redis: Any,
    cache_key: str,
    *,
    cached_at: float | None,
) -> float | None:
    if cached_at is not None:
        return max(0.0, time.time() - cached_at)

    ttl = getattr(redis, "ttl", None)
    if not callable(ttl):
        return None

    try:
        remaining_ttl = await ttl(cache_key)
    except Exception:
        return None

    try:
        remaining = int(remaining_ttl)
    except (TypeError, ValueError):
        return None

    if remaining < 0 or remaining > PRODUCT_CACHE_TTL_SECONDS:
        return None
    return float(PRODUCT_CACHE_TTL_SECONDS - remaining)


def _optional_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sanitize_query(query: str) -> str:
    if not query:
        return ""

    pairs = []
    for key, value in parse_qsl(query, keep_blank_values=True):
        lower_key = key.lower()
        if lower_key in _TRACKING_QUERY_KEYS:
            continue
        if any(lower_key.startswith(prefix) for prefix in _TRACKING_QUERY_PREFIXES):
            continue
        pairs.append((key, value))
    return urlencode(sorted(pairs), doseq=True)


async def _default_supplier_negotiation_enqueuer(
    telegram_id: int,
    product_url: str,
    *,
    dedupe_lock_token: str | None = None,
    notify_user: bool = True,
    negotiation_prompt: str | None = None,
) -> Any:
    from src.tasks.worker import run_supplier_negotiation_task

    kwargs = {}
    if negotiation_prompt is not None:
        kwargs["negotiation_prompt"] = negotiation_prompt

    if dedupe_lock_token is None:
        return await run_supplier_negotiation_task.kiq(
            telegram_id,
            product_url,
            notify_user=notify_user,
            **kwargs,
        )
    return await run_supplier_negotiation_task.kiq(
        telegram_id,
        product_url,
        dedupe_lock_token=dedupe_lock_token,
        notify_user=notify_user,
        **kwargs,
    )


def _new_redis_client(config: NegotiatorSettings) -> Any:
    from redis.asyncio import Redis
    from redis.retry import Retry
    from redis.backoff import ExponentialBackoff
    from redis.exceptions import ConnectionError, TimeoutError

    retry = Retry(ExponentialBackoff(cap=5, base=0.5), retries=5)
    return Redis.from_url(
        config.redis_url,
        decode_responses=True,
        retry=retry,
        retry_on_timeout=True,
        retry_on_error=[ConnectionError, TimeoutError],
    )


def _new_lock_token() -> str:
    return secrets.token_urlsafe(32)


def _task_id(task: Any) -> str | None:
    task_id = getattr(task, "task_id", None)
    return str(task_id) if task_id is not None else None


def _track_background_task(task: asyncio.Task[None]) -> None:
    _BACKGROUND_TASKS.add(task)

    def _discard_and_log(done: asyncio.Task[None]) -> None:
        _BACKGROUND_TASKS.discard(done)
        with suppress(asyncio.CancelledError):
            exc = done.exception()
            if exc is not None:
                logger.error(
                    "anti_flood_background_task_failed error_type=%s error=%s",
                    exc.__class__.__name__,
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

    task.add_done_callback(_discard_and_log)


async def _close_redis(redis: Any) -> None:
    try:
        close = getattr(redis, "aclose", None)
        if callable(close):
            await asyncio.shield(close())
            return

        close = getattr(redis, "close", None)
        if callable(close):
            result = close()
            if hasattr(result, "__await__"):
                await asyncio.shield(result)
    except BaseException:
        pass
