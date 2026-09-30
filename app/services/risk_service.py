from __future__ import annotations


def analyze_product_risks(
    category: str | None,
    similarity_score: int | None,
    has_candidates: bool,
    has_kaspi_price: bool,
    availability: str | None,
) -> list[str]:
    risks: list[str] = []
    normalized_category = (category or "").lower().replace("ё", "е")
    normalized_availability = (availability or "").lower().replace("ё", "е")

    if "нет в наличии" in normalized_availability:
        risks.append("товар сейчас не в наличии на Kaspi")

    if not has_kaspi_price:
        risks.append("нет точной цены Kaspi для расчёта маржи")

    if not has_candidates:
        risks.append("нужно вручную проверить поставщиков в Китае")
    elif similarity_score is not None and similarity_score < 50:
        risks.append("товар может отличаться по фото или комплектации")

    if _looks_like_backpack(normalized_category):
        risks.append("нужно проверить размеры, материал и качество молний")
        risks.append("высокая конкуренция в категории")
    elif normalized_category:
        risks.append("высокая конкуренция в категории")
    else:
        risks.append("категорию нужно уточнить перед закупкой")

    risks.append("доставка может съесть часть прибыли")

    return _short_unique_list(risks, limit=4)


def _looks_like_backpack(value: str) -> bool:
    return any(marker in value for marker in ("рюкзак", "backpack", "сумки и рюкзаки"))


def _short_unique_list(values: list[str], limit: int) -> list[str]:
    unique: list[str] = []

    for value in values:
        if value not in unique:
            unique.append(value)

        if len(unique) >= limit:
            break

    if len(unique) < 2:
        unique.append("перед закупкой нужно сверить характеристики товара")

    return unique
