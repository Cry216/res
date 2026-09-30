from __future__ import annotations

from app.schemas.product import CandidateProduct
from app.services.providers.base import PROVIDER_OK, ProviderSearchResult
from app.services.search.product_fingerprint import ProductFingerprint


class MockCandidateSearchProvider:
    name = "mock"

    async def search_candidates(
        self,
        fingerprint: ProductFingerprint,
        limit: int = 10,
    ) -> ProviderSearchResult:
        title = _title_from_fingerprint(fingerprint)
        candidates = [
            CandidateProduct(
                marketplace="AliExpress",
                title=f"{title} factory wholesale candidate",
                price="$12.40-$15.80",
                product_url=None,
                image_url=None,
                reason="демо-кандидат для локальной проверки",
                parse_status="mock",
                is_mock=True,
                source_mode="mock",
                provider_name=self.name,
            ),
            CandidateProduct(
                marketplace="Alibaba",
                title=f"Custom {title} supplier listing",
                price="$9.90-$13.20",
                product_url=None,
                image_url=None,
                reason="демо-кандидат для локальной проверки",
                parse_status="mock",
                is_mock=True,
                source_mode="mock",
                provider_name=self.name,
            ),
            CandidateProduct(
                marketplace="1688",
                title=_zh_title_from_fingerprint(fingerprint),
                price="¥38-¥52",
                product_url=None,
                image_url=None,
                reason="демо-кандидат для локальной проверки",
                parse_status="mock",
                is_mock=True,
                source_mode="mock",
                provider_name=self.name,
            ),
        ]

        return ProviderSearchResult(
            provider_name=self.name,
            status=PROVIDER_OK,
            candidates=candidates[:limit],
            message="Mock candidates for local development.",
        )


def _title_from_fingerprint(fingerprint: ProductFingerprint) -> str:
    if fingerprint.search_queries_en:
        return fingerprint.search_queries_en[0]

    if fingerprint.keywords_en:
        return " ".join(fingerprint.keywords_en[:4])

    return fingerprint.clean_title or "wholesale product"


def _zh_title_from_fingerprint(fingerprint: ProductFingerprint) -> str:
    if fingerprint.search_queries_zh:
        return fingerprint.search_queries_zh[0]

    if fingerprint.keywords_zh:
        return " ".join(fingerprint.keywords_zh[:4])

    return "批发 商品"
