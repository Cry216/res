from __future__ import annotations

from app.domain.models import ProductCandidate


NO_RESULTS_MESSAGE = (
    "Не смог найти похожие товары. Попробуйте другое фото: чёткое, без водяных знаков, "
    "на однотонном фоне, товар крупным планом."
)


def format_product_results(
    candidates: list[ProductCandidate],
    *,
    start_index: int = 0,
    limit: int = 5,
) -> str:
    display_candidates = _displayable_candidates(candidates)
    visible = display_candidates[start_index : start_index + limit]
    if not visible:
        return NO_RESULTS_MESSAGE

    lines = [f"Нашёл похожих товаров: {len(display_candidates)}"]
    best_matches = [
        (index, candidate)
        for index, candidate in enumerate(visible, start=start_index + 1)
        if (candidate.similarity_score or 0.0) >= 0.60
    ]
    possible_alternatives = [
        (index, candidate)
        for index, candidate in enumerate(visible, start=start_index + 1)
        if 0.45 <= (candidate.similarity_score or 0.0) < 0.60
    ]

    if best_matches:
        lines.append("")
        lines.append("Лучшие совпадения:")
        for absolute_index, candidate in best_matches:
            lines.append("")
            lines.append(_format_candidate(candidate, absolute_index))

    if possible_alternatives:
        lines.append("")
        lines.append("Похожие варианты:")
        for absolute_index, candidate in possible_alternatives:
            lines.append("")
            lines.append(_format_candidate(candidate, absolute_index))

    return "\n".join(lines)


def _displayable_candidates(candidates: list[ProductCandidate]) -> list[ProductCandidate]:
    return [candidate for candidate in candidates if (candidate.similarity_score or 0.0) >= 0.45]


def _format_candidate(candidate: ProductCandidate, index: int) -> str:
    title = candidate.title or candidate.translated_title or "Найденный товар"
    risks = ", ".join(candidate.risk_flags) if candidate.risk_flags else "нет"
    return "\n".join(
        [
            f"{index}. {title}",
            f"Источник: {candidate.source}",
            f"Цена: {_format_price(candidate)}",
            f"Сходство: {_format_percent(candidate.similarity_score)}",
            f"Оценка для закупки: {_format_optional_percent(candidate.business_score)}",
            f"Риски: {risks}",
            f"Ссылка: {candidate.url}",
        ]
    )


def _format_price(candidate: ProductCandidate) -> str:
    if candidate.price is None:
        return "неизвестна"

    value = f"{candidate.price:.2f}".rstrip("0").rstrip(".")
    return f"{candidate.currency or ''} {value}".strip()


def _format_percent(value: float | None) -> str:
    if value is None:
        return "нет данных"

    return f"{round(value * 100)}%"


def _format_optional_percent(value: float | None) -> str:
    if value is None:
        return "мало данных"

    return _format_percent(value)
