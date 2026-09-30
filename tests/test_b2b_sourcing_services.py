from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from src.services.economics_calculator import UnitEconomicsCalculator, UnitEconomicsParams
from src.services.label_generator import generate_thermal_label_pdf
from src.services.okta_integration import handle_okta_cargo_webhook


def test_unit_economics_uses_larger_volumetric_shipping_cost() -> None:
    result = UnitEconomicsCalculator().calculate(
        [
            {
                "url": "https://detail.1688.com/offer/1.html",
                "price_cny": 100,
                "weight_kg": 1,
                "volume_m3": 0.02,
                "sale_price_local": 20_000,
            }
        ],
        UnitEconomicsParams(
            currency="KZT",
            cny_to_local_rate=70,
            usd_to_local_rate=500,
            cargo_usd_per_kg=4.5,
            cargo_usd_per_m3=450,
            local_delivery_buffer=1_000,
        ),
    )

    item = result["items"][0]

    assert item["base_cost_local"] == 7_000
    assert item["actual_weight_shipping_cost_usd"] == 4.5
    assert item["volumetric_shipping_cost_usd"] == 9
    assert item["total_landed_cost_local"] == 12_500
    assert item["recommendation"] == "strong_margin"


def test_thermal_label_generator_returns_pdf_for_supported_sizes() -> None:
    metadata = {
        "order_id": "ORD-1",
        "tracking_number": "TRK-1",
        "customer_name": "Test Buyer",
        "destination": "Almaty",
        "sku": "SKU-1",
        "quantity": 2,
    }

    small = generate_thermal_label_pdf(metadata, size="58x40")
    large = generate_thermal_label_pdf(metadata, size="100x150")

    assert small.startswith(b"%PDF")
    assert large.startswith(b"%PDF")
    assert len(large) > len(small)


def test_okta_webhook_translates_status_and_notifies() -> None:
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        class FakeNotifier:
            async def send_cargo_status_update(self, **kwargs: Any) -> None:
                calls.append(kwargs)

        result = await handle_okta_cargo_webhook(
            {
                "status": "Arrived at China Warehouse",
                "telegram_id": 42,
                "tracking_number": "CN123",
                "order_id": "ORD-1",
            },
            provided_secret="secret",
            config=SimpleNamespace(okta_cargo_webhook_secret="secret"),
            notifier=FakeNotifier(),
        )

        assert result == {
            "accepted": True,
            "normalized_status": "Arrived at China warehouse",
            "telegram_id": 42,
            "telegram_notified": True,
        }
        assert calls == [
            {
                "telegram_id": 42,
                "status": "Arrived at China warehouse",
                "tracking_number": "CN123",
                "order_id": "ORD-1",
            }
        ]

    asyncio.run(run())
