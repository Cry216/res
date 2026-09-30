from __future__ import annotations

from app.core.config import settings
from app.services.providers.base import PROVIDER_EMPTY, PROVIDER_NOT_CONFIGURED, ProviderSearchResult
from app.services.search.product_fingerprint import ProductFingerprint


class SerpApiCandidateSearchProvider:
    name = "serpapi"

    async def search_candidates(
        self,
        fingerprint: ProductFingerprint,
        limit: int = 10,
    ) -> ProviderSearchResult:
        if not settings.serpapi_key:
            return ProviderSearchResult(
                provider_name=self.name,
                status=PROVIDER_NOT_CONFIGURED,
                candidates=[],
                message="SERPAPI_KEY is required for SerpAPI search.",
            )

        return ProviderSearchResult(
            provider_name=self.name,
            status=PROVIDER_EMPTY,
            candidates=[],
            message="SerpAPI search provider is configured but API execution is not implemented yet.",
        )
