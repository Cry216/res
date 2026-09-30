from __future__ import annotations

import re
from difflib import SequenceMatcher
from urllib.parse import urlsplit, urlunsplit

from app.domain.models import ProductCandidate
from app.domain.scoring import calculate_source_confidence


def deduplicate_candidates(candidates: list[ProductCandidate]) -> list[ProductCandidate]:
    unique: list[ProductCandidate] = []

    for candidate in candidates:
        duplicate_index = _find_duplicate_index(unique, candidate)
        if duplicate_index is None:
            unique.append(candidate)
            continue

        current = unique[duplicate_index]
        unique[duplicate_index] = _choose_better_candidate(current, candidate)

    return unique


def _find_duplicate_index(candidates: list[ProductCandidate], candidate: ProductCandidate) -> int | None:
    for index, existing in enumerate(candidates):
        if _same_url(existing.url, candidate.url):
            return index

        if existing.image_url and candidate.image_url and _same_url(existing.image_url, candidate.image_url):
            return index

        if _same_source_product(existing, candidate):
            return index

        if _similar_title_and_price(existing, candidate):
            return index

    return None


def _choose_better_candidate(left: ProductCandidate, right: ProductCandidate) -> ProductCandidate:
    left_key = (
        left.similarity_score or 0.0,
        _field_completeness(left),
        calculate_source_confidence(left),
    )
    right_key = (
        right.similarity_score or 0.0,
        _field_completeness(right),
        calculate_source_confidence(right),
    )
    return right if right_key > left_key else left


def _same_url(left: str | None, right: str | None) -> bool:
    left_value = _normalize_url(left)
    right_value = _normalize_url(right)
    return bool(left_value and right_value and left_value == right_value)


def _normalize_url(value: str | None) -> str:
    if not value:
        return ""

    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return value.strip().lower().rstrip("/")

    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, "", "")).rstrip("/")


def _same_source_product(left: ProductCandidate, right: ProductCandidate) -> bool:
    if left.source.lower() != right.source.lower():
        return False

    left_id = _source_product_id(left)
    right_id = _source_product_id(right)
    return bool(left_id and right_id and left_id == right_id)


def _source_product_id(candidate: ProductCandidate) -> str:
    raw = candidate.raw or {}
    for key in ("id", "product_id", "item_id", "offer_id", "goods_id"):
        value = raw.get(key)
        if value:
            return str(value).strip().lower()

    match = re.search(r"(?:offer|item|product)[/-](\d+)", candidate.url or "", flags=re.IGNORECASE)
    return match.group(1) if match else ""


def _similar_title_and_price(left: ProductCandidate, right: ProductCandidate) -> bool:
    if not left.title or not right.title:
        return False

    title_ratio = SequenceMatcher(None, _normalize_title(left.title), _normalize_title(right.title)).ratio()
    if title_ratio < 0.88:
        return False

    return _similar_price(left.price, right.price)


def _normalize_title(value: str) -> str:
    tokens = re.findall(r"[a-z0-9]+|[\u0400-\u04ff]+|[\u4e00-\u9fff]+", value.lower())
    return " ".join(sorted(token for token in tokens if len(token) >= 2))


def _similar_price(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False

    if left == right:
        return True

    denominator = max(abs(left), abs(right), 1.0)
    return abs(left - right) / denominator <= 0.03


def _field_completeness(candidate: ProductCandidate) -> int:
    fields = [
        candidate.title,
        candidate.translated_title,
        candidate.url,
        candidate.image_url,
        candidate.price,
        candidate.currency,
        candidate.moq,
        candidate.supplier_name,
        candidate.supplier_rating,
    ]
    return sum(1 for value in fields if value not in (None, "", []))
