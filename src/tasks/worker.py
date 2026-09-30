from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import asyncio
import base64
import logging
from typing import Any

from taskiq import AsyncBroker, InMemoryBroker, TaskiqEvents

from src.browser.im_automation import IMAutomation, IMManualReviewRequired
from src.browser.sourcing_engine import SourcingEngine
from src.core.config import NegotiatorSettings, settings
from src.core.telemetry import capture_exception, sanitize_for_log
from src.services.economics_calculator import UnitEconomicsCalculator, UnitEconomicsParams
from src.services.label_generator import LabelMetadata, ThermalLabelGenerator
from src.services.okta_integration import CargoManifestPayload, on_item_status_changed
from src.services.anti_flood import (
    cache_product_result_and_release_lock,
    release_product_lock,
    start_product_lock_heartbeat,
    stop_product_lock_heartbeat,
)
from src.services.negotiator_agent import SeniorTurnBasedNegotiatorAgent
from src.services.telegram_notifier import TelegramNegotiationNotifier
from src.tasks.concurrency import PlaywrightSlotLimiter


logger = logging.getLogger(__name__)


def build_task_broker(config: NegotiatorSettings = settings) -> AsyncBroker:
    if config.taskiq_broker == "redis":
        try:
            from taskiq_redis import RedisAsyncResultBackend, RedisStreamBroker
        except ImportError:
            logger.warning("taskiq_redis_unavailable_falling_back_to_in_memory")
            return InMemoryBroker()

        return RedisStreamBroker(
            url=config.redis_url,
            queue_name=config.taskiq_queue_name,
        ).with_result_backend(RedisAsyncResultBackend(redis_url=config.redis_url))

    return InMemoryBroker()


task_broker = build_task_broker()
broker = task_broker
playwright_slots = PlaywrightSlotLimiter()
MAX_FALLBACK_DEPTH = 1


@task_broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def check_redis_on_worker_startup(state: Any = None) -> None:
    if settings.taskiq_broker == "redis":
        try:
            from redis.asyncio import Redis
            client = Redis.from_url(settings.redis_url)
            await asyncio.wait_for(client.ping(), timeout=2.0)
            await client.aclose()
        except Exception as exc:
            import sys
            import traceback
            print("\n" + "=" * 80, file=sys.stderr)
            print(f"CRITICAL ERROR: Local Redis server is down! Checked URL: {settings.redis_url}", file=sys.stderr)
            print(f"Error details: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            print("=" * 80 + "\n", file=sys.stderr)
            sys.exit(1)


@task_broker.task(task_name="run_b2b_sourcing_task")
async def run_b2b_sourcing_task(
    telegram_id: int,
    kaspi_url: str,
    order_metadata: dict[str, Any] | None = None,
    item_status: str = "PREORDER",
    economics_params: dict[str, Any] | None = None,
    label_size: str = "58x40",
    notify_user: bool = True,
) -> dict[str, Any]:
    order_metadata = dict(order_metadata or {})
    sourcing_engine = SourcingEngine()

    try:
        async with asyncio.timeout(settings.negotiation_task_timeout_seconds):
            async with playwright_slots.slot():
                sourcing_result = await sourcing_engine.parse_kaspi_and_find_match(kaspi_url)

        if sourcing_result.get("status") != "matched":
            result_payload = {
                "status": "PENDING_MANUAL_REVIEW",
                "kaspi_url": kaspi_url,
                "telegram_id": telegram_id,
                "manual_review_reason": sourcing_result.get("manual_review_reason")
                or sourcing_result.get("error")
                or "sourcing_not_matched",
                "sourcing": sourcing_result,
            }
            logger.info(
                "b2b_sourcing_manual_review telegram_id=%s reason=%s",
                telegram_id,
                result_payload["manual_review_reason"],
            )
            if notify_user:
                await TelegramNegotiationNotifier().send_sourcing_manual_review(
                    telegram_id=telegram_id,
                    kaspi_url=kaspi_url,
                    reason=str(result_payload["manual_review_reason"]),
                )
            return result_payload

        matches = list(sourcing_result.get("matches") or [])
        kaspi_product = sourcing_result.get("kaspi_product") or {}
        sale_price = _first_float(
            order_metadata,
            ("sale_price_local", "kaspi_price_kzt", "sale_price"),
        )
        if sale_price is None and isinstance(kaspi_product, dict):
            sale_price = _first_float(kaspi_product, ("price_kzt",))

        economics = UnitEconomicsCalculator().calculate(
            matches,
            _build_unit_economics_params(economics_params, sale_price=sale_price),
        )
        best_item = economics.get("best_item") or (economics["items"][0] if economics["items"] else None)
        best_match = _match_for_best_item(matches, best_item)

        label_metadata = _build_label_metadata(
            telegram_id=telegram_id,
            order_metadata=order_metadata,
            best_match=best_match,
        )
        label_pdf = ThermalLabelGenerator().generate_label_pdf(label_metadata, size=label_size)  # type: ignore[arg-type]

        manifest = _build_manifest_payload(
            telegram_id=telegram_id,
            kaspi_url=kaspi_url,
            order_metadata=order_metadata,
            best_match=best_match,
            economics=economics,
            label_metadata=label_metadata,
        )
        okta_result = await on_item_status_changed(
            item_status=item_status,
            manifest_payload=manifest,
        )

        pipeline_status = (
            "COMPLETED"
            if okta_result["status"] in {"posted", "skipped"}
            else "OKTA_FAILED_LABEL_READY"
        )
        result_payload = {
            "status": pipeline_status,
            "telegram_id": telegram_id,
            "kaspi_url": kaspi_url,
            "sourcing": sourcing_result,
            "economics": economics,
            "label": {
                "size": label_size,
                "content_type": "application/pdf",
                "byte_size": len(label_pdf),
                "pdf_base64": base64.b64encode(label_pdf).decode("ascii"),
                "metadata": label_metadata.to_dict(),
            },
            "okta": okta_result,
        }
        logger.info(
            "b2b_sourcing_completed telegram_id=%s status=%s okta_status=%s",
            telegram_id,
            pipeline_status,
            okta_result["status"],
        )
        return result_payload
    except asyncio.CancelledError as exc:
        await capture_exception(
            exc,
            event="b2b_sourcing_cancelled",
            telegram_id=telegram_id,
            extra={"kaspi_url": kaspi_url},
        )
        raise
    except Exception as exc:
        safe_error = sanitize_for_log(exc.__class__.__name__)
        await capture_exception(
            exc,
            event="b2b_sourcing_failed",
            telegram_id=telegram_id,
            extra={"kaspi_url": kaspi_url},
        )
        if notify_user:
            await TelegramNegotiationNotifier().send_failure(
                telegram_id=telegram_id,
                product_url=kaspi_url,
                error=safe_error,
            )
        raise
    finally:
        import gc
        gc.collect()


@task_broker.task(task_name="run_supplier_negotiation_task")
async def run_supplier_negotiation_task(
    telegram_id: int,
    product_url: str,
    dedupe_lock_token: str | None = None,
    notify_user: bool = True,
    criteria: dict[str, Any] | None = None,
    fallback_depth: int = 0,
    negotiation_prompt: str | None = None,
) -> dict[str, Any]:
    notifier = TelegramNegotiationNotifier()
    agent = SeniorTurnBasedNegotiatorAgent(browser=IMAutomation(settings, headless=True))
    lock_heartbeat = start_product_lock_heartbeat(product_url, dedupe_lock_token)

    try:
        async with asyncio.timeout(settings.negotiation_task_timeout_seconds):
            async with playwright_slots.slot():
                result = await agent.run(
                    telegram_id=telegram_id,
                    product_url=product_url,
                    criteria=criteria,
                    negotiation_prompt=negotiation_prompt,
                )

        result_payload = result.as_public_dict()
        await cache_product_result_and_release_lock(
            product_url,
            result_payload,
            dedupe_lock_token,
        )
        fallback_count = 0
        if notify_user and result.status == "FAILED_CRITERIA":
            fallback_count = await _queue_fallback_negotiations(
                telegram_id=telegram_id,
                failed_product_url=product_url,
                alternative_urls=result.alternative_urls,
                criteria=criteria,
                fallback_depth=fallback_depth,
            )
        if notify_user:
            if fallback_count:
                await notifier.send_fallback_triggered(
                    telegram_id=telegram_id,
                    failed_product_url=product_url,
                    alternative_count=fallback_count,
                )
            else:
                await notifier.send_success(result)
        logger.info(
            "supplier_negotiation_completed telegram_id=%s status=%s",
            telegram_id,
            result.status,
        )
        return result_payload
    except asyncio.CancelledError as exc:
        try:
            await asyncio.shield(release_product_lock(product_url, dedupe_lock_token))
        except BaseException:
            pass
        await capture_exception(
            exc,
            event="supplier_negotiation_cancelled",
            telegram_id=telegram_id,
            extra={"product_url": product_url},
        )
        raise
    except IMManualReviewRequired as exc:
        result_payload = _manual_review_payload(
            telegram_id=telegram_id,
            product_url=product_url,
            reason=exc.reason,
        )
        try:
            await asyncio.shield(
                cache_product_result_and_release_lock(
                    product_url,
                    result_payload,
                    dedupe_lock_token,
                )
            )
        except BaseException:
            pass
        logger.info(
            "supplier_negotiation_manual_review telegram_id=%s reason=%s",
            telegram_id,
            exc.reason,
        )
        if notify_user:
            await notifier.send_failure(
                telegram_id=telegram_id,
                product_url=product_url,
                error=exc.reason,
            )
        return result_payload
    except Exception as exc:
        try:
            await asyncio.shield(release_product_lock(product_url, dedupe_lock_token))
        except BaseException:
            pass
        safe_error = sanitize_for_log(exc.__class__.__name__)
        await capture_exception(
            exc,
            event="supplier_negotiation_failed",
            telegram_id=telegram_id,
            extra={"product_url": product_url},
        )
        if notify_user:
            await notifier.send_failure(
                telegram_id=telegram_id,
                product_url=product_url,
                error=safe_error,
            )
        raise
    finally:
        try:
            if lock_heartbeat is not None:
                await asyncio.shield(stop_product_lock_heartbeat(lock_heartbeat))
        except BaseException:
            pass
        import gc
        gc.collect()


@task_broker.task(task_name="run_autonomous_negotiation")
async def run_autonomous_negotiation(
    telegram_id: int,
    product_url: str,
    *,
    criteria: dict[str, Any] | None = None,
    notify_user: bool = True,
    handoff_reason: str = "manual_window_closed",
) -> dict[str, Any]:
    notifier = TelegramNegotiationNotifier()
    browser = IMAutomation(settings, headless=True)
    agent = SeniorTurnBasedNegotiatorAgent(browser=browser)

    try:
        async with asyncio.timeout(settings.negotiation_task_timeout_seconds):
            async with playwright_slots.slot():
                result = await agent.run(
                    telegram_id=telegram_id,
                    product_url=product_url,
                    criteria=criteria,
                    resume_existing=True,
                )

        result_payload = result.as_public_dict()
        result_payload["handoff_reason"] = handoff_reason
        if notify_user:
            await notifier.send_success(result)
        logger.info(
            "autonomous_negotiation_completed telegram_id=%s status=%s reason=%s",
            telegram_id,
            result.status,
            handoff_reason,
        )
        return result_payload
    except asyncio.CancelledError as exc:
        await capture_exception(
            exc,
            event="autonomous_negotiation_cancelled",
            telegram_id=telegram_id,
            extra={"product_url": product_url, "handoff_reason": handoff_reason},
        )
        raise
    except IMManualReviewRequired as exc:
        result_payload = _manual_review_payload(
            telegram_id=telegram_id,
            product_url=product_url,
            reason=exc.reason,
        )
        result_payload["handoff_reason"] = handoff_reason
        logger.info(
            "autonomous_negotiation_manual_review telegram_id=%s reason=%s handoff_reason=%s",
            telegram_id,
            exc.reason,
            handoff_reason,
        )
        if notify_user:
            await notifier.send_failure(
                telegram_id=telegram_id,
                product_url=product_url,
                error=exc.reason,
            )
        return result_payload
    except Exception as exc:
        safe_error = sanitize_for_log(exc.__class__.__name__)
        await capture_exception(
            exc,
            event="autonomous_negotiation_failed",
            telegram_id=telegram_id,
            extra={"product_url": product_url, "handoff_reason": handoff_reason},
        )
        if notify_user:
            await notifier.send_failure(
                telegram_id=telegram_id,
                product_url=product_url,
                error=safe_error,
            )
        raise
    finally:
        import gc
        gc.collect()


async def _queue_fallback_negotiations(
    *,
    telegram_id: int,
    failed_product_url: str,
    alternative_urls: list[str],
    criteria: dict[str, Any] | None,
    fallback_depth: int,
) -> int:
    if not alternative_urls or fallback_depth >= MAX_FALLBACK_DEPTH:
        return 0

    queued_count = 0
    for alternative_url in alternative_urls:
        try:
            task_kwargs: dict[str, Any] = {
                "fallback_depth": fallback_depth + 1,
            }
            if criteria is not None:
                task_kwargs["criteria"] = criteria
            await run_supplier_negotiation_task.kiq(
                telegram_id,
                alternative_url,
                **task_kwargs,
            )
            queued_count += 1
        except Exception as exc:
            await capture_exception(
                exc,
                event="supplier_fallback_enqueue_failed",
                telegram_id=telegram_id,
                extra={
                    "failed_product_url": failed_product_url,
                    "alternative_url": alternative_url,
                },
            )
    return queued_count


def _manual_review_payload(
    *,
    telegram_id: int,
    product_url: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "status": "PENDING_MANUAL_REVIEW",
        "telegram_id": telegram_id,
        "product_url": product_url,
        "manual_review_reason": reason,
        "error": reason,
    }


async def estimate_negotiation_queue_position(config: NegotiatorSettings = settings) -> int | None:
    if config.taskiq_broker != "redis":
        return None

    try:
        from redis.asyncio import Redis

        redis = Redis.from_url(config.redis_url, decode_responses=True)
        try:
            queue_depth = await redis.xlen(config.taskiq_queue_name)
            return max(1, int(queue_depth))
        finally:
            close = getattr(redis, "aclose", None)
            if callable(close):
                await close()
            else:
                await redis.close()
    except Exception as exc:
        await capture_exception(exc, event="negotiator_queue_position_failed")
        return None


def _build_unit_economics_params(
    raw_params: dict[str, Any] | None,
    *,
    sale_price: float | None,
) -> UnitEconomicsParams:
    raw = dict(raw_params or {})
    currency = str(raw.get("currency") or "KZT").upper()
    if currency not in {"KZT", "RUB"}:
        currency = "KZT"
    return UnitEconomicsParams(
        currency=currency,  # type: ignore[arg-type]
        cny_to_local_rate=_first_float(raw, ("cny_to_local_rate", "cny_to_kzt", "cny_to_rub")),
        usd_to_local_rate=_first_float(raw, ("usd_to_local_rate", "usd_to_kzt", "usd_to_rub")),
        cargo_usd_per_kg=_first_float(raw, ("cargo_usd_per_kg", "shipping_usd_per_kg")),
        cargo_usd_per_m3=_first_float(raw, ("cargo_usd_per_m3", "shipping_usd_per_m3")),
        local_delivery_buffer=_first_float(raw, ("local_delivery_buffer", "delivery_buffer")),
        target_margin_percent=_first_float(raw, ("target_margin_percent",)) or 25.0,
        sale_price_local=sale_price,
    )


def _build_label_metadata(
    *,
    telegram_id: int,
    order_metadata: dict[str, Any],
    best_match: dict[str, Any] | None,
) -> LabelMetadata:
    order_id = str(order_metadata.get("order_id") or order_metadata.get("id") or f"tg-{telegram_id}")
    tracking_numbers = order_metadata.get("warehouse_tracking_numbers") or order_metadata.get("china_tracking_numbers") or []
    if isinstance(tracking_numbers, str):
        tracking_numbers = [tracking_numbers]
    primary_tracking = (
        str(order_metadata.get("tracking_number") or "")
        or (str(tracking_numbers[0]) if tracking_numbers else "")
        or order_id
    )
    return LabelMetadata(
        order_id=order_id,
        tracking_number=primary_tracking,
        customer_name=_optional_string(order_metadata.get("customer_name") or order_metadata.get("customer")),
        customer_phone=_optional_string(order_metadata.get("customer_phone") or order_metadata.get("phone")),
        destination=_optional_string(order_metadata.get("destination") or order_metadata.get("address")),
        sku=_optional_string(order_metadata.get("sku") or (best_match or {}).get("title")),
        quantity=_first_int(order_metadata, ("quantity", "qty")),
        cargo_manifest_id=_optional_string(order_metadata.get("cargo_manifest_id") or order_metadata.get("manifest_id")),
        warehouse_tracking_number=str(tracking_numbers[0]) if tracking_numbers else None,
        note=_optional_string(order_metadata.get("note")),
    )


def _build_manifest_payload(
    *,
    telegram_id: int,
    kaspi_url: str,
    order_metadata: dict[str, Any],
    best_match: dict[str, Any] | None,
    economics: dict[str, Any],
    label_metadata: LabelMetadata,
) -> CargoManifestPayload:
    tracking_numbers = order_metadata.get("warehouse_tracking_numbers") or order_metadata.get("china_tracking_numbers") or []
    if isinstance(tracking_numbers, str):
        tracking_numbers = [tracking_numbers]
    if not isinstance(tracking_numbers, list):
        tracking_numbers = []

    order_id = str(order_metadata.get("order_id") or order_metadata.get("id") or f"tg-{telegram_id}")
    return CargoManifestPayload(
        order_id=order_id,
        telegram_id=telegram_id,
        product_url=kaspi_url,
        source_url_1688=_optional_string((best_match or {}).get("url")),
        quantity=_first_int(order_metadata, ("quantity", "qty")) or 1,
        weight_kg=_first_float(best_match or {}, ("weight_kg",)),
        volume_m3=_first_float(best_match or {}, ("volume_m3",)),
        warehouse_tracking_numbers=tuple(str(value) for value in tracking_numbers if str(value).strip()),
        customer_metadata=dict(order_metadata.get("customer_metadata") or order_metadata.get("customer") or {}),
        economics=economics,
        label_metadata=label_metadata.to_dict(),
    )


def _match_for_best_item(
    matches: list[dict[str, Any]],
    best_item: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not matches:
        return None
    if not best_item:
        return matches[0]
    source_url = best_item.get("source_url")
    for match in matches:
        if source_url and match.get("url") == source_url:
            return match
    return matches[0]


def _first_float(payload: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = payload.get(key)
        if value is None or value == "":
            continue
        try:
            return float(str(value).replace(",", "."))
        except (TypeError, ValueError):
            continue
    return None


def _first_int(payload: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    parsed = _first_float(payload, keys)
    return int(parsed) if parsed is not None else None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
