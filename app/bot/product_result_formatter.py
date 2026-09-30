from __future__ import annotations

from app.domain.models import ProductCandidate


NO_RESULTS_MESSAGE = (
    "Could not find this product. Please try another photo: use a clear image, "
    "no watermark, plain background, and make sure the product is large in the frame."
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

    lines = [f"Found {len(display_candidates)} similar products:"]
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
        lines.append("Best matches:")
        for absolute_index, candidate in best_matches:
            lines.append("")
            lines.append(_format_candidate(candidate, absolute_index))

    if possible_alternatives:
        lines.append("")
        lines.append("Possible alternatives:")
        for absolute_index, candidate in possible_alternatives:
            lines.append("")
            lines.append(_format_candidate(candidate, absolute_index))

    return "\n".join(lines)


def _displayable_candidates(candidates: list[ProductCandidate]) -> list[ProductCandidate]:
    return [candidate for candidate in candidates if (candidate.similarity_score or 0.0) >= 0.45]


def _format_candidate(candidate: ProductCandidate, index: int) -> str:
    title = candidate.title or candidate.translated_title or "Product match"
    risks = ", ".join(candidate.risk_flags) if candidate.risk_flags else "none"
    return "\n".join(
        [
            f"{index}. {title}",
            f"Source: {candidate.source}",
            f"Price: {_format_price(candidate)}",
            f"Similarity: {_format_percent(candidate.similarity_score)}",
            f"Business score: {_format_optional_percent(candidate.business_score)}",
            f"Risks: {risks}",
            f"Link: {candidate.url}",
        ]
    )


def _format_price(candidate: ProductCandidate) -> str:
    if candidate.price is None:
        return "unknown"

    value = f"{candidate.price:.2f}".rstrip("0").rstrip(".")
    return f"{candidate.currency or ''} {value}".strip()


def _format_percent(value: float | None) -> str:
    if value is None:
        return "unknown"

    return f"{round(value * 100)}%"


def _format_optional_percent(value: float | None) -> str:
    if value is None:
        return "not enough data"

    return _format_percent(value)
