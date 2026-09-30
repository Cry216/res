from __future__ import annotations

from app.core.config import settings
from app.services.providers.base import PROVIDER_EMPTY, PROVIDER_NOT_CONFIGURED, ProviderSearchResult
from app.services.search.product_fingerprint import ProductFingerprint


class ApifyCandidateSearchProvider:
    name = "apify"

    async def search_candidates(
        self,
        fingerprint: ProductFingerprint,
        limit: int = 10,
    ) -> ProviderSearchResult:
        if not _is_configured():
            return ProviderSearchResult(
                provider_name=self.name,
                status=PROVIDER_NOT_CONFIGURED,
                candidates=[],
                message="APIFY_TOKEN and actor IDs are required for Apify search.",
            )

        return ProviderSearchResult(
            provider_name=self.name,
            status=PROVIDER_EMPTY,
            candidates=[],
            message="Apify search provider is configured but actor execution is not implemented yet.",
        )


def _is_configured() -> bool:
    return bool(
        settings.apify_token
        and settings.apify_aliexpress_actor
        and settings.apify_alibaba_actor
        and settings.apify_1688_actor
    )
