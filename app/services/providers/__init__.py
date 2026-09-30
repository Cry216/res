from __future__ import annotations

import logging

from app.core.config import settings
from app.services.providers.apify_provider import ApifyCandidateSearchProvider
from app.services.providers.base import (
    CandidateSearchProvider,
    ProviderSearchResult,
    provider_result_to_collector_result,
)
from app.services.providers.direct_provider import DirectCollectorProvider
from app.services.providers.mock_provider import MockCandidateSearchProvider
from app.services.providers.serpapi_provider import SerpApiCandidateSearchProvider


logger = logging.getLogger(__name__)


def get_configured_search_provider(provider_name: str | None = None) -> CandidateSearchProvider:
    name = (provider_name or settings.china_search_provider or "mock").strip().lower()

    if name == "mock":
        return MockCandidateSearchProvider()

    if name == "direct":
        return DirectCollectorProvider()

    if name == "apify":
        return ApifyCandidateSearchProvider()

    if name == "serpapi":
        return SerpApiCandidateSearchProvider()

    logger.info("Unknown CHINA_SEARCH_PROVIDER=%s, falling back to mock provider.", name)
    return MockCandidateSearchProvider()


def get_direct_search_provider() -> DirectCollectorProvider:
    return DirectCollectorProvider()


__all__ = [
    "CandidateSearchProvider",
    "ProviderSearchResult",
    "get_configured_search_provider",
    "get_direct_search_provider",
    "provider_result_to_collector_result",
]
