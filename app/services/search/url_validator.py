from __future__ import annotations

from app.domain.candidate_url_filter import CandidateUrlFilter, _is_placeholder_or_mock_url


_FILTER = CandidateUrlFilter()


def is_search_or_catalog_url(url: str | None) -> bool:
    return _FILTER.is_search_or_catalog_url(url)


def is_placeholder_or_mock_url(url: str | None) -> bool:
    return _is_placeholder_or_mock_url(url)


def is_supported_marketplace_url(url: str | None) -> bool:
    return _FILTER.is_supported_marketplace_url(url)


def is_direct_product_url(url: str | None) -> bool:
    return _FILTER.is_direct_product_url(url)


def validate_candidate_url(url: str | None) -> tuple[bool, str]:
    result = _FILTER.classify(url)
    return result.accepted, result.reason
