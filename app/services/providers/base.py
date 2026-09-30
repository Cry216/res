from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from app.schemas.product import CandidateProduct, CollectorResult
from app.services.search.product_fingerprint import ProductFingerprint


PROVIDER_OK = "ok"
PROVIDER_NOT_CONFIGURED = "not_configured"
PROVIDER_BLOCKED = "blocked"
PROVIDER_EMPTY = "empty"
PROVIDER_ERROR = "error"
PROVIDER_FAILURE_STATUSES = {
    PROVIDER_NOT_CONFIGURED,
    PROVIDER_BLOCKED,
    PROVIDER_EMPTY,
    PROVIDER_ERROR,
}


@dataclass(slots=True)
class ProviderSearchResult:
    provider_name: str
    status: str
    candidates: list[CandidateProduct] = field(default_factory=list)
    message: str | None = None
    source_results: list[CollectorResult] = field(default_factory=list)


class CandidateSearchProvider(Protocol):
    name: str

    async def search_candidates(
        self,
        fingerprint: ProductFingerprint,
        limit: int = 10,
    ) -> ProviderSearchResult:
        ...


def provider_result_to_collector_result(result: ProviderSearchResult) -> CollectorResult:
    return CollectorResult(
        marketplace=result.provider_name,
        status=result.status,
        candidates=result.candidates,
        message=result.message,
    )
