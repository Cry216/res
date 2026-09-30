from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal, Mapping, Sequence, TypedDict

from src.core.config import NegotiatorSettings, settings


Currency = Literal["KZT", "RUB"]


class UnitEconomicsItem(TypedDict):
    source_url: str | None
    title: str | None
    base_cost_cny: float | None
    base_cost_local: float | None
    actual_weight_kg: float | None
    volume_m3: float | None
    volumetric_shipping_cost_usd: float
    actual_weight_shipping_cost_usd: float
    chargeable_shipping_cost_usd: float
    shipping_cost_local: float
    local_delivery_buffer: float
    total_landed_cost_local: float | None
    sale_price_local: float | None
    gross_profit_local: float | None
    gross_margin_percent: float | None
    min_sale_price_for_target_margin: float | None
    recommendation: str


class UnitEconomicsResult(TypedDict):
    currency: Currency
    exchange_rates: dict[str, float]
    shipping_rates: dict[str, float]
    local_delivery_buffer: float
    target_margin_percent: float
    items: list[UnitEconomicsItem]
    best_item: UnitEconomicsItem | None
    recommendation_metrics: dict[str, Any]


@dataclass(frozen=True, slots=True)
class UnitEconomicsParams:
    currency: Currency = "KZT"
    cny_to_local_rate: float | None = None
    usd_to_local_rate: float | None = None
    cargo_usd_per_kg: float | None = None
    cargo_usd_per_m3: float | None = None
    local_delivery_buffer: float | None = None
    target_margin_percent: float = 25.0
    sale_price_local: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UnitEconomicsCalculator:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    def calculate(
        self,
        products: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        params: UnitEconomicsParams | None = None,
    ) -> UnitEconomicsResult:
        effective_params = self._normalize_params(params)
        product_list = [products] if isinstance(products, Mapping) else list(products)

        items = [
            self._calculate_item(product, effective_params)
            for product in product_list
            if isinstance(product, Mapping)
        ]
        best_item = _best_item(items)
        viable_items = [item for item in items if item["total_landed_cost_local"] is not None]

        return {
            "currency": effective_params.currency,
            "exchange_rates": {
                "CNY": effective_params.cny_to_local_rate or 0.0,
                "USD": effective_params.usd_to_local_rate or 0.0,
            },
            "shipping_rates": {
                "usd_per_kg": effective_params.cargo_usd_per_kg or 0.0,
                "usd_per_m3": effective_params.cargo_usd_per_m3 or 0.0,
            },
            "local_delivery_buffer": effective_params.local_delivery_buffer or 0.0,
            "target_margin_percent": effective_params.target_margin_percent,
            "items": items,
            "best_item": best_item,
            "recommendation_metrics": {
                "viable_item_count": len(viable_items),
                "lowest_landed_cost_local": (
                    min(item["total_landed_cost_local"] for item in viable_items if item["total_landed_cost_local"] is not None)
                    if viable_items
                    else None
                ),
                "highest_margin_percent": (
                    max(item["gross_margin_percent"] for item in viable_items if item["gross_margin_percent"] is not None)
                    if any(item["gross_margin_percent"] is not None for item in viable_items)
                    else None
                ),
                "recommended_source_url": best_item["source_url"] if best_item else None,
            },
        }

    def _normalize_params(self, params: UnitEconomicsParams | None) -> UnitEconomicsParams:
        params = params or UnitEconomicsParams()
        if params.currency == "RUB":
            cny_to_local = params.cny_to_local_rate or self._settings.cny_to_rub
            usd_to_local = params.usd_to_local_rate or self._settings.usd_to_rub
            delivery_buffer = params.local_delivery_buffer
            if delivery_buffer is None:
                delivery_buffer = self._settings.default_local_delivery_buffer_rub
        else:
            cny_to_local = params.cny_to_local_rate or self._settings.cny_to_kzt
            usd_to_local = params.usd_to_local_rate or self._settings.usd_to_kzt
            delivery_buffer = params.local_delivery_buffer
            if delivery_buffer is None:
                delivery_buffer = self._settings.default_local_delivery_buffer_kzt

        return UnitEconomicsParams(
            currency=params.currency,
            cny_to_local_rate=cny_to_local,
            usd_to_local_rate=usd_to_local,
            cargo_usd_per_kg=params.cargo_usd_per_kg or self._settings.default_cargo_usd_per_kg,
            cargo_usd_per_m3=params.cargo_usd_per_m3 or self._settings.default_cargo_usd_per_m3,
            local_delivery_buffer=delivery_buffer,
            target_margin_percent=max(0.0, min(95.0, params.target_margin_percent)),
            sale_price_local=params.sale_price_local,
        )

    def _calculate_item(
        self,
        product: Mapping[str, Any],
        params: UnitEconomicsParams,
    ) -> UnitEconomicsItem:
        price_cny = _first_float(product, ("price_cny", "base_cost_cny", "price", "amount"))
        weight_kg = _first_float(product, ("weight_kg", "actual_weight_kg", "weight"))
        volume_m3 = _first_float(product, ("volume_m3", "package_volume_m3", "volume"))
        dimensions = product.get("package_dimensions_cm")
        if volume_m3 is None and isinstance(dimensions, Mapping):
            volume_m3 = _volume_from_dimensions_cm(dimensions)

        cny_to_local = params.cny_to_local_rate or 0.0
        usd_to_local = params.usd_to_local_rate or 0.0
        cargo_usd_per_kg = params.cargo_usd_per_kg or 0.0
        cargo_usd_per_m3 = params.cargo_usd_per_m3 or 0.0
        local_buffer = params.local_delivery_buffer or 0.0

        base_cost_local = price_cny * cny_to_local if price_cny is not None else None
        actual_shipping_usd = (weight_kg or 0.0) * cargo_usd_per_kg
        volumetric_shipping_usd = (volume_m3 or 0.0) * cargo_usd_per_m3
        chargeable_shipping_usd = max(actual_shipping_usd, volumetric_shipping_usd)
        shipping_cost_local = chargeable_shipping_usd * usd_to_local

        total_landed_cost = None
        if base_cost_local is not None:
            total_landed_cost = base_cost_local + shipping_cost_local + local_buffer

        sale_price_local = _first_float(product, ("sale_price_local", "kaspi_price_kzt", "sale_price"))
        if sale_price_local is None:
            sale_price_local = params.sale_price_local

        gross_profit = None
        gross_margin = None
        if total_landed_cost is not None and sale_price_local:
            gross_profit = sale_price_local - total_landed_cost
            gross_margin = gross_profit / sale_price_local * 100

        min_sale_price = None
        if total_landed_cost is not None:
            margin_factor = 1 - (params.target_margin_percent / 100)
            if margin_factor > 0:
                min_sale_price = total_landed_cost / margin_factor

        return {
            "source_url": _first_string(product, ("url", "source_url", "product_url")),
            "title": _first_string(product, ("title", "name", "subject")),
            "base_cost_cny": _round_or_none(price_cny),
            "base_cost_local": _round_or_none(base_cost_local),
            "actual_weight_kg": _round_or_none(weight_kg),
            "volume_m3": _round_or_none(volume_m3, digits=5),
            "volumetric_shipping_cost_usd": round(volumetric_shipping_usd, 2),
            "actual_weight_shipping_cost_usd": round(actual_shipping_usd, 2),
            "chargeable_shipping_cost_usd": round(chargeable_shipping_usd, 2),
            "shipping_cost_local": round(shipping_cost_local, 2),
            "local_delivery_buffer": round(local_buffer, 2),
            "total_landed_cost_local": _round_or_none(total_landed_cost),
            "sale_price_local": _round_or_none(sale_price_local),
            "gross_profit_local": _round_or_none(gross_profit),
            "gross_margin_percent": _round_or_none(gross_margin),
            "min_sale_price_for_target_margin": _round_or_none(min_sale_price),
            "recommendation": _recommend(total_landed_cost, sale_price_local, gross_margin),
        }


def calculate_unit_economics(
    products: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    params: UnitEconomicsParams | None = None,
) -> UnitEconomicsResult:
    return UnitEconomicsCalculator().calculate(products, params)


def _best_item(items: list[UnitEconomicsItem]) -> UnitEconomicsItem | None:
    viable = [item for item in items if item["total_landed_cost_local"] is not None]
    if not viable:
        return None
    return min(viable, key=lambda item: item["total_landed_cost_local"] or 999_999_999.0)


def _first_float(product: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        parsed = _to_float(product.get(key))
        if parsed is not None:
            return parsed
    return None


def _first_string(product: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = product.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _volume_from_dimensions_cm(dimensions: Mapping[str, Any]) -> float | None:
    length = _to_float(dimensions.get("length_cm") or dimensions.get("length"))
    width = _to_float(dimensions.get("width_cm") or dimensions.get("width"))
    height = _to_float(dimensions.get("height_cm") or dimensions.get("height"))
    if length is None or width is None or height is None:
        return None
    if min(length, width, height) <= 0:
        return None
    return length * width * height / 1_000_000


def _round_or_none(value: float | None, *, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _recommend(
    landed_cost: float | None,
    sale_price: float | None,
    gross_margin_percent: float | None,
) -> str:
    if landed_cost is None:
        return "insufficient_supplier_price"
    if sale_price is None:
        return "cost_ready_needs_sale_price"
    if gross_margin_percent is None:
        return "insufficient_margin_data"
    if gross_margin_percent >= 30:
        return "strong_margin"
    if gross_margin_percent >= 18:
        return "acceptable_margin"
    if gross_margin_percent > 0:
        return "thin_margin"
    return "negative_margin"
