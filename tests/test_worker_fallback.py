from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import src.tasks.worker as worker_module


def test_queue_fallback_negotiations_queues_sequential_tasks(monkeypatch) -> None:
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_kiq(telegram_id: int, product_url: str, **kwargs: Any) -> SimpleNamespace:
            calls.append(
                {
                    "telegram_id": telegram_id,
                    "product_url": product_url,
                    "kwargs": kwargs,
                }
            )
            return SimpleNamespace(task_id=f"task-{len(calls)}")

        monkeypatch.setattr(
            worker_module,
            "run_supplier_negotiation_task",
            SimpleNamespace(kiq=fake_kiq),
        )

        queued_count = await worker_module._queue_fallback_negotiations(
            telegram_id=42,
            failed_product_url="https://detail.1688.com/offer/1.html",
            alternative_urls=[
                "https://detail.1688.com/offer/2.html",
                "https://detail.1688.com/offer/3.html",
            ],
            criteria={"target_quantity": 100, "require_free_shipping": True, "require_discount": False},
            fallback_depth=0,
        )

        assert queued_count == 2
        assert calls == [
            {
                "telegram_id": 42,
                "product_url": "https://detail.1688.com/offer/2.html",
                "kwargs": {
                    "criteria": {
                        "target_quantity": 100,
                        "require_free_shipping": True,
                        "require_discount": False,
                    },
                    "fallback_depth": 1,
                },
            },
            {
                "telegram_id": 42,
                "product_url": "https://detail.1688.com/offer/3.html",
                "kwargs": {
                    "criteria": {
                        "target_quantity": 100,
                        "require_free_shipping": True,
                        "require_discount": False,
                    },
                    "fallback_depth": 1,
                },
            },
        ]

    asyncio.run(run())


def test_queue_fallback_negotiations_stops_after_first_fallback_depth(monkeypatch) -> None:
    async def run() -> None:
        async def fail_kiq(*_: Any, **__: Any) -> SimpleNamespace:
            raise AssertionError("fallback depth should suppress recursive queueing")

        monkeypatch.setattr(
            worker_module,
            "run_supplier_negotiation_task",
            SimpleNamespace(kiq=fail_kiq),
        )

        queued_count = await worker_module._queue_fallback_negotiations(
            telegram_id=42,
            failed_product_url="https://detail.1688.com/offer/1.html",
            alternative_urls=["https://detail.1688.com/offer/2.html"],
            criteria=None,
            fallback_depth=1,
        )

        assert queued_count == 0

    asyncio.run(run())
