from __future__ import annotations

import asyncio
import logging

from app.schemas.product import CandidateProduct, CollectorResult
from app.services.providers.base import (
    PROVIDER_BLOCKED,
    PROVIDER_EMPTY,
    PROVIDER_OK,
    ProviderSearchResult,
)
from app.services.search.product_fingerprint import ProductFingerprint


logger = logging.getLogger(__name__)


class DirectCollectorProvider:
    name = "direct"

    async def search_candidates(
        self,
        fingerprint: ProductFingerprint,
        limit: int = 10,
    ) -> ProviderSearchResult:
        english_query = _first_query(fingerprint.search_queries_en, "wholesale product")
        chinese_query = _first_query(fingerprint.search_queries_zh, "批发 商品")
        collect_limit = max(limit, 5)

        collector_results = await asyncio.gather(
            _collect_aliexpress(english_query, collect_limit),
            _collect_alibaba(english_query, collect_limit),
            _collect_1688(chinese_query, collect_limit),
        )
        candidates = [
            candidate
            for result in collector_results
            for candidate in result.candidates
        ]
        candidates = await _enrich_candidates(candidates)
        candidates = [_stamp_direct_candidate(candidate) for candidate in candidates]
        status = _provider_status(collector_results, candidates)

        return ProviderSearchResult(
            provider_name=self.name,
            status=status,
            candidates=candidates[:limit],
            message=_provider_message(status, collector_results),
            source_results=list(collector_results),
        )


async def _collect_aliexpress(query: str, limit: int) -> CollectorResult:
    try:
        from app.services.aliexpress_collector import collect_aliexpress_candidates_result

        return await collect_aliexpress_candidates_result(query, limit=limit)
    except Exception as exc:
        logger.info("AliExpress direct provider failed: %s", exc.__class__.__name__)
        return _empty_result("AliExpress", f"Collector failed: {exc.__class__.__name__}")


async def _collect_alibaba(query: str, limit: int) -> CollectorResult:
    try:
        from app.services.alibaba_collector import collect_alibaba_candidates_result

        return await collect_alibaba_candidates_result(query, limit=limit)
    except Exception as exc:
        logger.info("Alibaba direct provider failed: %s", exc.__class__.__name__)
        return _empty_result("Alibaba", f"Collector failed: {exc.__class__.__name__}")


async def _collect_1688(query: str, limit: int) -> CollectorResult:
    try:
        from app.services.collector_1688 import collect_1688_candidates_result

        return await collect_1688_candidates_result(query, limit=limit)
    except Exception as exc:
        logger.info("1688 direct provider failed: %s", exc.__class__.__name__)
        return _empty_result("1688", f"Collector failed: {exc.__class__.__name__}")


async def _enrich_candidates(candidates: list[CandidateProduct]) -> list[CandidateProduct]:
    if not candidates:
        return []

    enriched: list[CandidateProduct] = []
    for candidate in candidates:
        if candidate.marketplace.lower() != "aliexpress":
            enriched.append(candidate)
            continue

        try:
            from app.services.aliexpress_collector import enrich_aliexpress_candidate

            enriched.append(await enrich_aliexpress_candidate(candidate))
        except Exception as exc:
            logger.info("AliExpress enrichment in direct provider failed: %s", exc.__class__.__name__)
            enriched.append(candidate)

    return enriched


def _provider_status(
    collector_results: list[CollectorResult] | tuple[CollectorResult, ...],
    candidates: list[CandidateProduct],
) -> str:
    if candidates:
        return PROVIDER_OK

    statuses = {result.status for result in collector_results}
    if statuses & {"blocked", "login_required"}:
        return PROVIDER_BLOCKED

    return PROVIDER_EMPTY


def _provider_message(
    status: str,
    collector_results: list[CollectorResult] | tuple[CollectorResult, ...],
) -> str | None:
    if status == PROVIDER_OK:
        return None

    details = [
        f"{result.marketplace}: {result.status}"
        for result in collector_results
    ]
    if status == PROVIDER_BLOCKED:
        return "Some public search pages were blocked or required login. " + "; ".join(details)

    return "No public candidates found. " + "; ".join(details)


def _empty_result(marketplace: str, message: str) -> CollectorResult:
    return CollectorResult(
        marketplace=marketplace,
        status="empty",
        candidates=[],
        message=message,
    )


def _stamp_direct_candidate(candidate: CandidateProduct) -> CandidateProduct:
    return candidate.copy(
        update={
            "source_mode": getattr(candidate, "source_mode", None) or "direct",
            "provider_name": getattr(candidate, "provider_name", None) or "direct",
        }
    )


def _first_query(queries: tuple[str, ...], fallback: str) -> str:
    return queries[0] if queries else fallback
