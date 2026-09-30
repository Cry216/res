from __future__ import annotations

import logging
from dataclasses import dataclass

from app.core.config import settings
from app.schemas.product import CandidateProduct, CollectorResult, KaspiProduct
from app.services.matching_service import score_candidate_match
from app.services.providers import (
    CandidateSearchProvider,
    get_configured_search_provider,
    get_direct_search_provider,
    provider_result_to_collector_result,
)
from app.services.providers.base import PROVIDER_ERROR, PROVIDER_FAILURE_STATUSES, ProviderSearchResult
from app.services.search.product_fingerprint import ProductFingerprint, build_product_fingerprint
from app.services.search.url_validator import is_search_or_catalog_url, validate_candidate_url


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CandidateSearchResult:
    candidates: list[CandidateProduct]
    collector_results: list[CollectorResult]
    rejected_candidates: list["RejectedCandidate"]
    search_links: list[str]


@dataclass(slots=True)
class RejectedCandidate:
    marketplace: str
    title: str
    product_url: str | None
    reason: str


@dataclass(slots=True)
class CandidateUrlSplit:
    real_product_candidates: list[CandidateProduct]
    rejected_candidates: list[RejectedCandidate]
    search_links: list[str]


async def find_candidate_products(product: KaspiProduct, limit: int = 7) -> list[CandidateProduct]:
    result = await find_candidate_products_with_status(product, limit=limit)
    return result.candidates


async def find_candidate_products_with_status(
    product: KaspiProduct,
    limit: int = 7,
    provider: CandidateSearchProvider | None = None,
) -> CandidateSearchResult:
    fingerprint = build_product_fingerprint(product)
    collect_limit = max(limit, 5)
    search_provider = provider or get_configured_search_provider()
    logger.info(
        "Candidate finder fingerprint: type=%s, color=%s, material=%s, provider=%s",
        fingerprint.product_type,
        fingerprint.color,
        fingerprint.material,
        _provider_name(search_provider),
    )
    logger.info(
        "Candidate finder queries: english=%s, chinese=%s",
        fingerprint.search_queries_en[0] if fingerprint.search_queries_en else "",
        fingerprint.search_queries_zh[0] if fingerprint.search_queries_zh else "",
    )

    provider_results = [
        await _safe_search_provider(search_provider, fingerprint, collect_limit),
    ]

    if _should_run_direct_fallback(search_provider, provider_results[0]):
        logger.info("Primary provider %s failed; trying direct fallback.", _provider_name(search_provider))
        provider_results.append(
            await _safe_search_provider(get_direct_search_provider(), fingerprint, collect_limit)
        )

    collector_results = _collector_results_from_provider_results(provider_results)
    for result in collector_results:
        logger.info("%s returned %s", result.marketplace, len(result.candidates))
    logger.info(
        "Provider/collector statuses: %s",
        ", ".join(f"{result.marketplace}={result.status}" for result in collector_results),
    )

    merged_candidates = [
        candidate
        for result in provider_results
        for candidate in result.candidates
    ]
    logger.info("Merged candidates before dedupe: %s", len(merged_candidates))
    url_split = _split_candidate_urls(merged_candidates)
    logger.info(
        "Candidate URL validation: real=%s, rejected=%s, search_links=%s",
        len(url_split.real_product_candidates),
        len(url_split.rejected_candidates),
        len(url_split.search_links),
    )
    candidates = _deduplicate_candidates(url_split.real_product_candidates)
    logger.info("Candidates after dedupe: %s", len(candidates))
    scored_candidates = await _score_candidates(product, candidates)
    logger.info("Candidates after scoring: %s", len(scored_candidates))

    final_candidates = sorted(
        scored_candidates,
        key=lambda candidate: candidate.similarity_score,
        reverse=True,
    )[:limit]
    logger.info("Final candidates returned to analysis: %s", len(final_candidates))

    return CandidateSearchResult(
        candidates=final_candidates,
        collector_results=collector_results,
        rejected_candidates=url_split.rejected_candidates,
        search_links=url_split.search_links,
    )


async def _safe_search_provider(
    provider: CandidateSearchProvider,
    fingerprint: ProductFingerprint,
    limit: int,
) -> ProviderSearchResult:
    try:
        return await provider.search_candidates(fingerprint, limit=limit)
    except Exception as exc:
        name = _provider_name(provider)
        logger.info("%s provider crashed safely: %s", name, exc.__class__.__name__)
        return ProviderSearchResult(
            provider_name=name,
            status=PROVIDER_ERROR,
            candidates=[],
            message=f"Provider failed: {exc.__class__.__name__}",
        )


def _should_run_direct_fallback(
    provider: CandidateSearchProvider,
    result: ProviderSearchResult,
) -> bool:
    if not settings.use_direct_scraping_fallback:
        return False

    if _provider_name(provider) == "direct":
        return False

    return result.status in PROVIDER_FAILURE_STATUSES and not result.candidates


def _collector_results_from_provider_results(
    provider_results: list[ProviderSearchResult],
) -> list[CollectorResult]:
    collector_results: list[CollectorResult] = []

    for result in provider_results:
        if result.source_results:
            collector_results.extend(result.source_results)
        else:
            collector_results.append(provider_result_to_collector_result(result))

    return collector_results


async def _score_candidates(
    product: KaspiProduct,
    candidates: list[CandidateProduct],
) -> list[CandidateProduct]:
    scored_candidates: list[CandidateProduct] = []

    for candidate in candidates:
        try:
            score, reason = await score_candidate_match(product, candidate)
        except Exception as exc:
            logger.info("Candidate scoring failed for %s: %s", candidate.marketplace, exc.__class__.__name__)
            score, reason = 0, "низкая похожесть, нужна ручная проверка"

        scored_candidates.append(
            CandidateProduct(
                marketplace=candidate.marketplace,
                title=candidate.title,
                price=candidate.price,
                product_url=candidate.product_url,
                image_url=candidate.image_url,
                rating=getattr(candidate, "rating", None),
                orders=getattr(candidate, "orders", None),
                source_query=getattr(candidate, "source_query", None),
                extraction_method=getattr(candidate, "extraction_method", None),
                similarity_score=score,
                reason=reason or candidate.reason,
                parse_status=getattr(candidate, "parse_status", "ok"),
                is_mock=getattr(candidate, "is_mock", False),
                source_mode=getattr(candidate, "source_mode", None),
                provider_name=getattr(candidate, "provider_name", None),
            )
        )

    return scored_candidates


def _split_candidate_urls(candidates: list[CandidateProduct]) -> CandidateUrlSplit:
    real_product_candidates: list[CandidateProduct] = []
    rejected_candidates: list[RejectedCandidate] = []
    search_links: list[str] = []
    seen_search_links: set[str] = set()

    for candidate in candidates:
        url = candidate.product_url
        is_valid, reason = validate_candidate_url(url)
        if is_valid:
            real_product_candidates.append(candidate)
            continue

        rejected_candidates.append(
            RejectedCandidate(
                marketplace=candidate.marketplace,
                title=candidate.title,
                product_url=url,
                reason=reason,
            )
        )
        if url and is_search_or_catalog_url(url):
            normalized_url = url.strip()
            if normalized_url not in seen_search_links:
                seen_search_links.add(normalized_url)
                search_links.append(normalized_url)

    return CandidateUrlSplit(
        real_product_candidates=real_product_candidates,
        rejected_candidates=rejected_candidates,
        search_links=search_links,
    )


def _deduplicate_candidates(candidates: list[CandidateProduct]) -> list[CandidateProduct]:
    seen: set[str] = set()
    unique: list[CandidateProduct] = []

    for candidate in candidates:
        key = (candidate.product_url or "").strip().rstrip("/")
        if not key or key in seen:
            continue

        seen.add(key)
        unique.append(candidate)

    return unique


def _provider_name(provider: CandidateSearchProvider) -> str:
    return getattr(provider, "name", provider.__class__.__name__)
