from __future__ import annotations

import re

from app.core.config import settings

USD_TO_KZT = settings.usd_to_kzt
CNY_TO_KZT = settings.cny_to_kzt


def parse_kzt_price(price_kzt: int | str | None) -> int | None:
    if price_kzt is None:
        return None

    if isinstance(price_kzt, int):
        return price_kzt if price_kzt > 0 else None

    digits = re.sub(r"\D", "", price_kzt)
    if not digits:
        return None

    value = int(digits)
    return value if value > 0 else None


def parse_usd_price(candidate_price: str | None) -> float | None:
    if not candidate_price:
        return None

    normalized = candidate_price.replace(",", ".")
    matches = re.findall(r"\d+(?:\.\d+)?", normalized)
    if not matches:
        return None

    values = [float(match) for match in matches[:2]]
    if len(values) == 2:
        return sum(values) / 2

    return values[0]


def parse_candidate_price_kzt(candidate_price: str | None) -> float | None:
    amount = parse_usd_price(candidate_price)
    if amount is None:
        return None

    if re.search(r"(?:¥|￥|CNY|RMB|元)", candidate_price or "", flags=re.IGNORECASE):
        return amount * CNY_TO_KZT

    return amount * USD_TO_KZT


def estimate_margin(kaspi_price_kzt: int | str | None, candidate_price: str | None) -> str:
    kaspi_price = parse_kzt_price(kaspi_price_kzt)
    china_price_kzt = parse_candidate_price_kzt(candidate_price)

    if kaspi_price is None or china_price_kzt is None:
        return "недостаточно данных для точного расчёта"

    low_total_cost = china_price_kzt * 1.3
    high_total_cost = china_price_kzt * 1.5
    low_profit = kaspi_price - high_total_cost
    high_profit = kaspi_price - low_total_cost
    low_margin = (low_profit / kaspi_price) * 100
    high_margin = (high_profit / kaspi_price) * 100

    if high_profit <= 0:
        return (
            "предварительно маржа может быть отрицательной: "
            f"закупка и расходы около {_format_kzt(low_total_cost)}-{_format_kzt(high_total_cost)}"
        )

    return (
        f"предварительная прибыль {_format_kzt(low_profit)}-{_format_kzt(high_profit)}, "
        f"маржа около {low_margin:.0f}-{high_margin:.0f}% до финальной проверки доставки и комиссии"
    )


def _format_kzt(value: float) -> str:
    rounded = int(round(value / 100) * 100)
    return f"{rounded:,}".replace(",", " ") + " ₸"
