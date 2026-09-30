from __future__ import annotations

import re
from difflib import SequenceMatcher

from app.domain.candidate_url_filter import CandidateUrlFilter
from app.domain.models import ProductCandidate


HIGH_MOQ_THRESHOLD = 50
LOW_SUPPLIER_RATING_THRESHOLD = 4.0
WEAK_SIMILARITY_THRESHOLD = 0.60

_URL_FILTER = CandidateUrlFilter()


def score_candidate(
    candidate: ProductCandidate,
    *,
    query_title: str | None = None,
    reference_price: float | None = None,
) -> ProductCandidate:
    title_similarity = candidate.title_similarity
    if title_similarity is None and query_title and candidate.title:
        title_similarity = calculate_title_similarity(query_title, candidate.title)

    source_confidence = calculate_source_confidence(candidate)
    price_confidence = calculate_price_confidence(candidate)
    url_confidence = calculate_url_confidence(candidate.url)
    similarity_score = calculate_similarity_score(
        image_similarity=candidate.image_similarity,
        title_similarity=title_similarity,
        source_confidence=source_confidence,
        price_confidence=price_confidence,
        url_confidence=url_confidence,
        has_image=bool(candidate.image_url),
    )
    business_score = calculate_business_score(candidate, reference_price=reference_price)
    risk_flags = calculate_risk_flags(
        candidate,
        similarity_score=similarity_score,
        source_confidence=source_confidence,
        url_confidence=url_confidence,
    )

    return ProductCandidate(
        source=candidate.source,
        title=candidate.title,
        translated_title=candidate.translated_title,
        url=candidate.url,
        image_url=candidate.image_url,
        price=candidate.price,
        currency=candidate.currency,
        moq=candidate.moq,
        supplier_name=candidate.supplier_name,
        supplier_rating=candidate.supplier_rating,
        raw=candidate.raw,
        image_similarity=candidate.image_similarity,
        title_similarity=title_similarity,
        similarity_score=round(similarity_score, 4),
        business_score=round(business_score, 4) if business_score is not None else None,
        risk_flags=risk_flags,
    )


def calculate_similarity_score(
    *,
    image_similarity: float | None,
    title_similarity: float | None,
    source_confidence: float,
    price_confidence: float,
    url_confidence: float = 0.50,
    has_image: bool = True,
) -> float:
    image = _clamp01(image_similarity) if image_similarity is not None else None
    title = _clamp01(title_similarity) if title_similarity is not None else None
    source = _clamp01(source_confidence)
    price = _clamp01(price_confidence)
    url = _clamp01(url_confidence)
    image_presence = 1.0 if has_image else 0.82

    if image is not None:
        score = (image * 0.60) + ((title or 0.0) * 0.20) + (source * 0.10) + (price * 0.05) + (url * 0.05)
        return _clamp01(score * image_presence)

    weighted_parts: list[tuple[float, float]] = [
        (title or 0.0, 0.45),
        (source, 0.25),
        (price, 0.15),
        (url, 0.15),
    ]
    score = sum(value * weight for value, weight in weighted_parts)
    return min(_clamp01(score * image_presence), 0.58)


def calculate_business_score(candidate: ProductCandidate, *, reference_price: float | None = None) -> float | None:
    margin_score = _margin_score(candidate.price, reference_price)
    supplier_score = _supplier_score(candidate.supplier_rating)
    moq_score = _moq_score(candidate.moq)
    price_score = _price_score(candidate.price)

    known = [
        value
        for value in (margin_score, supplier_score, moq_score, price_score)
        if value is not None
    ]
    if len(known) < 2:
        return None

    return _clamp01(
        ((margin_score or 0.0) * 0.35)
        + ((supplier_score or 0.0) * 0.25)
        + ((moq_score or 0.0) * 0.20)
        + ((price_score or 0.0) * 0.20)
    )


def calculate_source_confidence(candidate: ProductCandidate) -> float:
    source = candidate.source.lower()
    result_type = str(candidate.raw.get("result_type") or candidate.raw.get("serpapi_result_type") or "").lower()
    url_confidence = calculate_url_confidence(candidate.url)

    if not source or source in {"unknown", "unknown_source"}:
        return min(0.20, url_confidence)

    if "serpapi" in source and "exact" in result_type:
        base = 0.95

    elif "serpapi" in source and "visual" in result_type:
        base = 0.70

    elif "1688" in source and candidate.title and candidate.image_url and candidate.price is not None:
        base = 0.78

    elif "1688" in source and (candidate.title or candidate.image_url):
        base = 0.60

    else:
        base = 0.45

    if url_confidence < 0.40:
        return min(base, 0.35)

    return _clamp01((base * 0.85) + (url_confidence * 0.15))


def calculate_url_confidence(url: str | None) -> float:
    result = _URL_FILTER.classify(url)
    if result.accepted:
        return 0.85

    if result.reason == "search_or_catalog_url":
        return 0.10

    if result.reason in {"empty_url", "unsupported_marketplace"}:
        return 0.15

    return 0.25


def calculate_price_confidence(candidate: ProductCandidate) -> float:
    if candidate.price is None:
        return 0.20

    if candidate.price <= 0:
        return 0.10

    if candidate.currency:
        return 0.80

    return 0.65


def calculate_title_similarity(left: str, right: str) -> float:
    left_tokens = _tokens(left)
    right_tokens = _tokens(right)
    if not left_tokens or not right_tokens:
        return 0.0

    overlap = len(left_tokens & right_tokens) / max(len(left_tokens | right_tokens), 1)
    sequence = SequenceMatcher(None, _normalize_title(left), _normalize_title(right)).ratio()
    return _clamp01((overlap * 0.65) + (sequence * 0.35))


def calculate_risk_flags(
    candidate: ProductCandidate,
    *,
    similarity_score: float | None = None,
    source_confidence: float | None = None,
    url_confidence: float | None = None,
) -> list[str]:
    risks: list[str] = []

    if candidate.price is None:
        risks.append("no_price")

    if not candidate.image_url:
        risks.append("no_image")

    if candidate.moq is not None and candidate.moq > HIGH_MOQ_THRESHOLD:
        risks.append("high_moq")

    if candidate.supplier_rating is None:
        risks.append("no_supplier_rating")
    elif candidate.supplier_rating < LOW_SUPPLIER_RATING_THRESHOLD:
        risks.append("low_supplier_rating")

    if candidate.image_similarity is not None and candidate.image_similarity < 0.65:
        risks.append("weak_similarity")
    elif similarity_score is not None and similarity_score < WEAK_SIMILARITY_THRESHOLD:
        risks.append("weak_similarity")

    confidence = source_confidence if source_confidence is not None else calculate_source_confidence(candidate)
    if confidence <= 0.25:
        risks.append("unknown_source")

    url_quality = url_confidence if url_confidence is not None else calculate_url_confidence(candidate.url)
    if url_quality <= 0.25:
        risks.append("weak_url")

    return risks


def _margin_score(candidate_price: float | None, reference_price: float | None) -> float | None:
    if candidate_price is None or reference_price is None or reference_price <= 0:
        return None

    gross_margin = (reference_price - candidate_price) / reference_price
    if gross_margin <= 0:
        return 0.0

    return _clamp01(gross_margin / 0.70)


def _supplier_score(rating: float | None) -> float | None:
    if rating is None:
        return None

    return _clamp01((rating - 3.0) / 2.0)


def _moq_score(moq: int | None) -> float | None:
    if moq is None:
        return None

    if moq <= 1:
        return 1.0

    if moq <= 10:
        return 0.85

    if moq <= HIGH_MOQ_THRESHOLD:
        return 0.55

    return 0.15


def _price_score(price: float | None) -> float | None:
    if price is None or price <= 0:
        return None

    if price <= 10:
        return 0.90

    if price <= 50:
        return 0.70

    if price <= 150:
        return 0.45

    return 0.25


def _tokens(value: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+|[\u0400-\u04ff]+|[\u4e00-\u9fff]+", value.lower())
        if len(token) >= 2
    }


def _normalize_title(value: str) -> str:
    return " ".join(sorted(_tokens(value)))


def _clamp01(value: float | None) -> float:
    if value is None:
        return 0.0

    return max(0.0, min(1.0, float(value)))
