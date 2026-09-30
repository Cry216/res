from __future__ import annotations


def calculate_opportunity_score(
    similarity_score: int | None,
    margin_summary: str | None,
    has_kaspi_price: bool,
    has_candidates: bool,
    availability: str | None,
    category: str | None,
) -> tuple[int, str]:
    score = 0
    normalized_availability = (availability or "").lower().replace("ё", "е")

    if has_candidates:
        score += 30
    else:
        score -= 20

    if similarity_score is not None and similarity_score >= 70:
        score += 25
    elif similarity_score is not None and similarity_score < 50:
        score -= 10

    if has_kaspi_price:
        score += 15
    else:
        score -= 10

    if _margin_has_useful_data(margin_summary):
        score += 15

    if "нет в наличии" in normalized_availability:
        score -= 15
    else:
        score += 10

    if category:
        score += 5

    score = max(0, min(score, 100))
    return score, _build_score_explanation(score, has_candidates, has_kaspi_price, category)


def _margin_has_useful_data(margin_summary: str | None) -> bool:
    if not margin_summary:
        return False

    normalized = margin_summary.lower().replace("ё", "е")
    missing_markers = ("недостаточно данных", "нет данных", "не удалось")
    negative_markers = ("отрицательной", "минус", "убыт")

    return not any(marker in normalized for marker in missing_markers + negative_markers)


def _build_score_explanation(
    score: int,
    has_candidates: bool,
    has_kaspi_price: bool,
    category: str | None,
) -> str:
    if score >= 70 and has_candidates and category:
        return "хороший кандидат для теста: есть похожие товары и понятная категория"

    if score >= 45:
        return "нужна ручная проверка: не хватает цены или кандидатов"

    if not has_candidates or not has_kaspi_price:
        return "слабый кандидат: мало данных для расчёта"

    return "нужна ручная проверка перед тестовой закупкой"
