from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from app.db import repositories
from app.domain.candidate_url_filter import CandidateUrlFilter
from app.domain.deduplication import deduplicate_candidates
from app.domain.models import ProductCandidate, SearchInputType, SearchResult
from app.domain.scoring import score_candidate
from app.parsers.candidate_page_parser import CandidatePageData, CandidatePageParser, CandidatePageParserRegistry
from app.providers import Provider1688ImageSearchClient, ProductSearchProvider, SerpApiGoogleLensClient
from app.services.cache_service import CacheService, get_cache_service
from app.services.image_similarity_service import ImageSimilarityService
from app.services.usage_service import UsageLimitStatus, UsageService


logger = logging.getLogger(__name__)


class SearchLimitExceeded(RuntimeError):
    def __init__(self, status: UsageLimitStatus) -> None:
        self.status = status
        super().__init__("daily search limit exceeded")


class SearchPersistence(Protocol):
    async def create_job(
        self,
        *,
        telegram_id: int,
        username: str | None,
        input_type: str,
        input_value: str,
    ) -> int | None:
        ...

    async def mark_job_running(self, job_id: int | None) -> None:
        ...

    async def finish_job(
        self,
        job_id: int | None,
        *,
        status: str,
        error_message: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        ...

    async def save_results(
        self,
        *,
        job_id: int | None,
        candidates: list[ProductCandidate],
        top_candidates: list[ProductCandidate],
    ) -> None:
        ...


class ImageSimilarityComparer(Protocol):
    async def compare_images(
        self,
        source_image_url: str,
        candidate_image_url: str,
    ) -> float | None:
        ...


class DatabaseSearchPersistence:
    async def create_job(
        self,
        *,
        telegram_id: int,
        username: str | None,
        input_type: str,
        input_value: str,
    ) -> int | None:
        try:
            job = await repositories.create_product_search_job(
                telegram_id=telegram_id,
                username=username,
                input_type=input_type,
                input_value=input_value,
                status="pending",
            )
            return job.id
        except Exception as exc:
            logger.info("search_job_create_failed error=%s", exc.__class__.__name__)
            return None

    async def mark_job_running(self, job_id: int | None) -> None:
        if job_id is None:
            return

        try:
            await repositories.update_product_search_job(job_id=job_id, status="running")
        except Exception as exc:
            logger.info("search_job_update_failed job_id=%s error=%s", job_id, exc.__class__.__name__)

    async def finish_job(
        self,
        job_id: int | None,
        *,
        status: str,
        error_message: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        if job_id is None:
            return

        try:
            await repositories.update_product_search_job(
                job_id=job_id,
                status=status,
                finished_at=datetime.now(timezone.utc),
                error_message=error_message,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            logger.info("search_job_finish_failed job_id=%s error=%s", job_id, exc.__class__.__name__)

    async def save_results(
        self,
        *,
        job_id: int | None,
        candidates: list[ProductCandidate],
        top_candidates: list[ProductCandidate],
    ) -> None:
        if job_id is None or not candidates:
            return

        try:
            await repositories.save_product_search_results(
                job_id=job_id,
                candidates=candidates,
                top_candidates=top_candidates,
            )
        except Exception as exc:
            logger.info("search_results_save_failed job_id=%s error=%s", job_id, exc.__class__.__name__)


@dataclass(slots=True)
class _ProviderCallResult:
    provider_name: str
    status: str
    candidates: list[ProductCandidate] = field(default_factory=list)
    error_message: str | None = None
    duration_ms: int | None = None


@dataclass(slots=True)
class _CandidatePreparationResult:
    visible_candidates: list[ProductCandidate]
    best_matches: list[ProductCandidate]
    possible_alternatives: list[ProductCandidate]
    raw_candidates_count: int
    real_candidate_count: int
    rejected_catalog_urls_count: int
    rejected_unsupported_urls_count: int
    rejected_non_product_urls_count: int
    parsed_candidate_pages_count: int
    clip_enabled: bool
    clip_dependencies_available: bool
    clip_model_loaded: bool
    images_downloaded_count: int
    image_similarity_calculated_count: int
    clip_failed_fallback_used: bool
    candidates_reranked_by_clip: bool


class SearchService:
    def __init__(
        self,
        *,
        providers: list[ProductSearchProvider] | None = None,
        cache: CacheService | None = None,
        usage_service: UsageService | None = None,
        persistence: SearchPersistence | None = None,
        url_filter: CandidateUrlFilter | None = None,
        page_parser: CandidatePageParser | None = None,
        image_similarity_service: ImageSimilarityComparer | None = None,
    ) -> None:
        self.providers = providers or [
            SerpApiGoogleLensClient(),
            Provider1688ImageSearchClient(),
        ]
        self.cache = cache or get_cache_service()
        self.usage_service = usage_service or UsageService()
        self.persistence = persistence or DatabaseSearchPersistence()
        self.url_filter = url_filter or CandidateUrlFilter()
        self.page_parser = page_parser or CandidatePageParserRegistry()
        self.image_similarity_service = image_similarity_service or ImageSimilarityService()

    async def search(
        self,
        *,
        telegram_id: int,
        username: str | None,
        input_type: SearchInputType,
        input_value: str,
        image_url: str | None = None,
        image_file_path: str | None = None,
        source_title: str | None = None,
        source_price: float | None = None,
        source_currency: str | None = None,
        source_url: str | None = None,
        source_category: str | None = None,
        source_brand: str | None = None,
        top_limit: int = 5,
    ) -> SearchResult:
        limit_status = await self.usage_service.check_daily_limit(telegram_id)
        if not limit_status.allowed:
            raise SearchLimitExceeded(limit_status)

        job_id = await self.persistence.create_job(
            telegram_id=telegram_id,
            username=username,
            input_type=input_type,
            input_value=input_value,
        )
        await self.persistence.mark_job_running(job_id)
        start_time = time.perf_counter()
        logger.info(
            "search_job_started job_id=%s telegram_id=%s input_type=%s",
            job_id,
            telegram_id,
            input_type,
        )
        if source_category or source_brand:
            logger.info(
                "search_source_context job_id=%s source_category=%s source_brand=%s",
                job_id,
                source_category,
                source_brand,
            )

        try:
            raw_candidates = await self._load_or_search(
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                input_type=input_type,
                input_value=input_value,
                image_url=image_url,
                image_file_path=image_file_path,
                source_title=source_title,
                source_price=source_price,
                source_currency=source_currency,
                source_url=source_url,
            )
            prepared = await self._prepare_candidates(
                raw_candidates,
                query_title=source_title or _query_title(input_type, input_value),
                source_price=source_price,
                source_currency=source_currency,
                source_image_url=image_url,
            )
            top_candidates = prepared.visible_candidates[:top_limit]
            await self.persistence.save_results(
                job_id=job_id,
                candidates=prepared.visible_candidates,
                top_candidates=top_candidates,
            )
            duration_ms = int((time.perf_counter() - start_time) * 1000)
            await self.persistence.finish_job(
                job_id,
                status="succeeded" if top_candidates else "failed",
                error_message=None if top_candidates else "no_visible_candidates",
                duration_ms=duration_ms,
            )
            logger.info(
                (
                    "search_job_finished job_id=%s raw_candidates_count=%s "
                    "rejected_catalog_urls_count=%s rejected_unsupported_urls_count=%s "
                    "rejected_non_product_urls_count=%s parsed_candidate_pages_count=%s "
                    "real_candidate_count=%s final_best_matches_count=%s "
                    "final_possible_alternatives_count=%s fallback_manual_links_used=%s "
                    "search_duration_seconds=%.3f top_candidate_count=%s "
                    "clip_enabled=%s clip_dependencies_available=%s "
                    "clip_model_loaded=%s images_downloaded_count=%s "
                    "image_similarity_calculated_count=%s clip_failed_fallback_used=%s "
                    "candidates_reranked_by_clip=%s"
                ),
                job_id,
                prepared.raw_candidates_count,
                prepared.rejected_catalog_urls_count,
                prepared.rejected_unsupported_urls_count,
                prepared.rejected_non_product_urls_count,
                prepared.parsed_candidate_pages_count,
                prepared.real_candidate_count,
                len(prepared.best_matches),
                len(prepared.possible_alternatives),
                False,
                duration_ms / 1000,
                len(top_candidates),
                prepared.clip_enabled,
                prepared.clip_dependencies_available,
                prepared.clip_model_loaded,
                prepared.images_downloaded_count,
                prepared.image_similarity_calculated_count,
                prepared.clip_failed_fallback_used,
                prepared.candidates_reranked_by_clip,
            )
            return SearchResult(
                job_id=job_id,
                candidates=prepared.visible_candidates,
                top_candidates=top_candidates,
                best_matches=prepared.best_matches,
                possible_alternatives=prepared.possible_alternatives,
                real_candidate_count=prepared.real_candidate_count,
            )
        except Exception as exc:
            await self.persistence.finish_job(
                job_id,
                status="failed",
                error_message=exc.__class__.__name__,
                duration_ms=int((time.perf_counter() - start_time) * 1000),
            )
            logger.warning("search_job_failed job_id=%s error=%s", job_id, exc.__class__.__name__)
            raise

    async def search_by_image(
        self,
        *,
        telegram_id: int,
        username: str | None,
        image_url: str,
        input_value: str | None = None,
        input_type: SearchInputType = "link",
        source_title: str | None = None,
        source_price: float | None = None,
        source_currency: str | None = None,
        source_url: str | None = None,
        source_category: str | None = None,
        source_brand: str | None = None,
        top_limit: int = 5,
    ) -> SearchResult:
        return await self.search(
            telegram_id=telegram_id,
            username=username,
            input_type=input_type,
            input_value=input_value or image_url,
            image_url=image_url,
            source_title=source_title,
            source_price=source_price,
            source_currency=source_currency,
            source_url=source_url,
            source_category=source_category,
            source_brand=source_brand,
            top_limit=top_limit,
        )

    async def search_by_text(
        self,
        *,
        telegram_id: int,
        username: str | None,
        query: str,
        source_title: str | None = None,
        source_price: float | None = None,
        source_currency: str | None = None,
        source_url: str | None = None,
        source_category: str | None = None,
        source_brand: str | None = None,
        top_limit: int = 5,
    ) -> SearchResult:
        return await self.search(
            telegram_id=telegram_id,
            username=username,
            input_type="text",
            input_value=query,
            source_title=source_title or query,
            source_price=source_price,
            source_currency=source_currency,
            source_url=source_url,
            source_category=source_category,
            source_brand=source_brand,
            top_limit=top_limit,
        )

    async def _load_or_search(
        self,
        *,
        telegram_id: int,
        username: str | None,
        job_id: int | None,
        input_type: SearchInputType,
        input_value: str,
        image_url: str | None,
        image_file_path: str | None,
        source_title: str | None,
        source_price: float | None,
        source_currency: str | None,
        source_url: str | None,
    ) -> list[ProductCandidate]:
        cache_key = _cache_key(
            input_type=input_type,
            input_value=input_value,
            image_file_path=image_file_path,
            image_url=image_url,
            source_url=source_url,
        )
        if cache_key:
            cached = await self.cache.get_candidates(cache_key)
            if cached is not None:
                logger.info("search_cache_hit job_id=%s candidate_count=%s", job_id, len(cached))
                return cached

        provider_results = await asyncio.gather(
            *[
                self._call_provider(
                    provider,
                    telegram_id=telegram_id,
                    username=username,
                    job_id=job_id,
                    input_type=input_type,
                    input_value=input_value,
                    image_url=image_url,
                    image_file_path=image_file_path,
                )
                for provider in self.providers
            ]
        )
        candidates = [
            candidate
            for result in provider_results
            for candidate in result.candidates
        ]
        logger.info(
            "search_candidates_merged job_id=%s provider_count=%s merged_candidate_count=%s",
            job_id,
            len(provider_results),
            len(candidates),
        )

        if candidates and cache_key:
            await self.cache.set_candidates(cache_key, candidates)

        return candidates

    async def _call_provider(
        self,
        provider: ProductSearchProvider,
        *,
        telegram_id: int,
        username: str | None,
        job_id: int | None,
        input_type: SearchInputType,
        input_value: str,
        image_url: str | None,
        image_file_path: str | None,
    ) -> _ProviderCallResult:
        provider_name = getattr(provider, "name", provider.__class__.__name__)
        operation = _operation_for_provider(provider_name, input_type, image_url, image_file_path)
        logger.info("provider_started job_id=%s provider=%s operation=%s", job_id, provider_name, operation)
        start_time = time.perf_counter()

        try:
            if operation == "search_by_image_file" and image_file_path:
                candidates = await provider.search_by_image_file(image_file_path)
            elif operation == "search_by_image" and image_url:
                candidates = await provider.search_by_image(image_url)
            else:
                candidates = await provider.search_by_text(input_value)

            duration_ms = int((time.perf_counter() - start_time) * 1000)
            status = "ok" if candidates else "empty"
            logger.info(
                "provider_finished job_id=%s provider=%s status=%s candidate_count=%s duration_ms=%s",
                job_id,
                provider_name,
                status,
                len(candidates),
                duration_ms,
            )
            await self.usage_service.record_provider_call(
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                provider_name=provider_name,
                operation=operation,
                status=status,
                duration_ms=duration_ms,
            )
            return _ProviderCallResult(
                provider_name=provider_name,
                status=status,
                candidates=candidates,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            duration_ms = int((time.perf_counter() - start_time) * 1000)
            error_message = exc.__class__.__name__
            logger.warning(
                "provider_failed job_id=%s provider=%s error=%s duration_ms=%s",
                job_id,
                provider_name,
                error_message,
                duration_ms,
            )
            await self.usage_service.record_provider_call(
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                provider_name=provider_name,
                operation=operation,
                status="failed",
                duration_ms=duration_ms,
                error_message=error_message,
            )
            return _ProviderCallResult(
                provider_name=provider_name,
                status="failed",
                candidates=[],
                error_message=error_message,
                duration_ms=duration_ms,
            )

    async def _prepare_candidates(
        self,
        candidates: list[ProductCandidate],
        *,
        query_title: str | None,
        source_price: float | None = None,
        source_currency: str | None = None,
        source_image_url: str | None = None,
    ) -> _CandidatePreparationResult:
        raw_candidates_count = len(candidates)
        real_candidates: list[ProductCandidate] = []
        rejected_catalog_urls_count = 0
        rejected_unsupported_urls_count = 0
        rejected_non_product_urls_count = 0

        for candidate in candidates:
            result = self.url_filter.classify(candidate.url)
            if result.accepted:
                real_candidates.append(candidate)
                continue

            if result.reason == "search_or_catalog_url":
                rejected_catalog_urls_count += 1
            elif result.reason in {"empty_url", "unsupported_marketplace"}:
                rejected_unsupported_urls_count += 1
            else:
                rejected_non_product_urls_count += 1

        logger.info(
            (
                "search_candidates_filtered raw_candidates_count=%s real_candidate_count=%s "
                "rejected_catalog_urls_count=%s rejected_unsupported_urls_count=%s "
                "rejected_non_product_urls_count=%s"
            ),
            raw_candidates_count,
            len(real_candidates),
            rejected_catalog_urls_count,
            rejected_unsupported_urls_count,
            rejected_non_product_urls_count,
        )

        deduped = deduplicate_candidates(real_candidates)
        logger.info("search_candidates_deduped before=%s after=%s", len(real_candidates), len(deduped))

        enriched, parsed_candidate_pages_count = await self._enrich_candidates(deduped)
        visual_candidates, clip_stats = await self._apply_image_similarity(
            enriched,
            source_image_url=source_image_url,
        )
        ranked_candidates = self._rank_candidates(
            visual_candidates,
            query_title=query_title,
            source_price=source_price,
            source_currency=source_currency,
        )
        best_matches = [
            candidate for candidate in ranked_candidates if (candidate.similarity_score or 0.0) >= 0.60
        ]
        possible_alternatives = [
            candidate
            for candidate in ranked_candidates
            if 0.45 <= (candidate.similarity_score or 0.0) < 0.60
        ]
        visible_candidates = best_matches + possible_alternatives

        return _CandidatePreparationResult(
            visible_candidates=visible_candidates,
            best_matches=best_matches,
            possible_alternatives=possible_alternatives,
            raw_candidates_count=raw_candidates_count,
            real_candidate_count=len(deduped),
            rejected_catalog_urls_count=rejected_catalog_urls_count,
            rejected_unsupported_urls_count=rejected_unsupported_urls_count,
            rejected_non_product_urls_count=rejected_non_product_urls_count,
            parsed_candidate_pages_count=parsed_candidate_pages_count,
            clip_enabled=clip_stats["clip_enabled"],
            clip_dependencies_available=clip_stats["clip_dependencies_available"],
            clip_model_loaded=clip_stats["clip_model_loaded"],
            images_downloaded_count=clip_stats["images_downloaded_count"],
            image_similarity_calculated_count=clip_stats["image_similarity_calculated_count"],
            clip_failed_fallback_used=clip_stats["clip_failed_fallback_used"],
            candidates_reranked_by_clip=clip_stats["candidates_reranked_by_clip"],
        )

    async def _enrich_candidates(
        self,
        candidates: list[ProductCandidate],
    ) -> tuple[list[ProductCandidate], int]:
        if not candidates:
            return [], 0

        semaphore = asyncio.Semaphore(4)
        parsed_count = 0

        async def enrich(candidate: ProductCandidate) -> tuple[ProductCandidate, bool]:
            if not _needs_page_enrichment(candidate):
                return candidate, False

            try:
                async with semaphore:
                    parsed = await asyncio.wait_for(self.page_parser.parse(candidate.url), timeout=8.0)
            except Exception as exc:
                logger.warning(
                    "candidate_page_parser_failed source=%s error=%s",
                    candidate.source,
                    exc.__class__.__name__,
                )
                return candidate, False

            if parsed is None:
                return candidate, False

            return _merge_parsed_candidate(candidate, parsed), True

        enriched_results = await asyncio.gather(*(enrich(candidate) for candidate in candidates))
        enriched: list[ProductCandidate] = []
        for candidate, parsed in enriched_results:
            enriched.append(candidate)
            if parsed:
                parsed_count += 1

        return enriched, parsed_count

    async def _apply_image_similarity(
        self,
        candidates: list[ProductCandidate],
        *,
        source_image_url: str | None,
    ) -> tuple[list[ProductCandidate], dict[str, bool | int]]:
        stats: dict[str, bool | int] = {
            "clip_enabled": _stats_bool(self.image_similarity_service, "clip_enabled", "enabled", False),
            "clip_dependencies_available": False,
            "clip_model_loaded": False,
            "images_downloaded_count": 0,
            "image_similarity_calculated_count": 0,
            "clip_failed_fallback_used": False,
            "candidates_reranked_by_clip": False,
        }
        if not candidates:
            return [], stats

        reset_stats = getattr(self.image_similarity_service, "reset_stats", None)
        if callable(reset_stats):
            reset_stats()
            stats["clip_enabled"] = _stats_bool(self.image_similarity_service, "clip_enabled", "enabled", False)

        if not source_image_url:
            return candidates, stats

        candidates_with_images = [candidate for candidate in candidates if candidate.image_url]
        if not candidates_with_images:
            return candidates, stats

        semaphore = asyncio.Semaphore(3)

        async def compare(candidate: ProductCandidate) -> tuple[ProductCandidate, bool]:
            if not candidate.image_url:
                return candidate, False

            try:
                async with semaphore:
                    image_similarity = await self.image_similarity_service.compare_images(
                        source_image_url,
                        candidate.image_url,
                    )
            except Exception as exc:
                logger.warning("image_similarity_compare_failed error=%s", exc.__class__.__name__)
                return candidate, False

            if image_similarity is None:
                return candidate, False

            return _candidate_with_image_similarity(candidate, image_similarity), True

        compared = await asyncio.gather(*(compare(candidate) for candidate in candidates))
        reranked: list[ProductCandidate] = []
        calculated_count = 0
        for candidate, calculated in compared:
            reranked.append(candidate)
            if calculated:
                calculated_count += 1

        service_stats = _snapshot_image_similarity_stats(self.image_similarity_service)
        stats.update(service_stats)
        if calculated_count:
            stats["image_similarity_calculated_count"] = max(
                int(stats["image_similarity_calculated_count"]),
                calculated_count,
            )
            stats["candidates_reranked_by_clip"] = True
        elif bool(stats["clip_enabled"]):
            stats["clip_failed_fallback_used"] = True

        logger.info(
            (
                "clip_rerank_finished clip_enabled=%s clip_dependencies_available=%s "
                "clip_model_loaded=%s images_downloaded_count=%s "
                "image_similarity_calculated_count=%s clip_failed_fallback_used=%s "
                "candidates_reranked_by_clip=%s"
            ),
            stats["clip_enabled"],
            stats["clip_dependencies_available"],
            stats["clip_model_loaded"],
            stats["images_downloaded_count"],
            stats["image_similarity_calculated_count"],
            stats["clip_failed_fallback_used"],
            stats["candidates_reranked_by_clip"],
        )
        return reranked, stats

    def _rank_candidates(
        self,
        candidates: list[ProductCandidate],
        *,
        query_title: str | None,
        source_price: float | None = None,
        source_currency: str | None = None,
    ) -> list[ProductCandidate]:
        scored = [
            score_candidate(
                candidate,
                query_title=query_title,
                reference_price=_reference_price_for_candidate(
                    candidate,
                    source_price=source_price,
                    source_currency=source_currency,
                ),
            )
            for candidate in candidates
            if candidate.url
        ]
        return sorted(
            scored,
            key=lambda candidate: (
                candidate.similarity_score or 0.0,
                candidate.business_score or 0.0,
            ),
            reverse=True,
        )


def _operation_for_provider(
    provider_name: str,
    input_type: SearchInputType,
    image_url: str | None,
    image_file_path: str | None,
) -> str:
    if image_file_path and "1688" in provider_name:
        return "search_by_image_file"

    if image_url:
        return "search_by_image"

    if image_file_path:
        return "search_by_image_file"

    return "search_by_text"


def _needs_page_enrichment(candidate: ProductCandidate) -> bool:
    return not (candidate.title and candidate.image_url and candidate.price is not None and candidate.currency)


def _merge_parsed_candidate(
    candidate: ProductCandidate,
    parsed: CandidatePageData,
) -> ProductCandidate:
    raw = dict(candidate.raw or {})
    raw.setdefault("page_parser", {})
    raw["page_parser"] = {
        **(raw["page_parser"] if isinstance(raw["page_parser"], dict) else {}),
        **dict(parsed.raw or {}),
    }

    return ProductCandidate(
        source=candidate.source,
        title=candidate.title or parsed.title,
        translated_title=candidate.translated_title,
        url=candidate.url,
        image_url=candidate.image_url or parsed.image_url,
        price=candidate.price if candidate.price is not None else parsed.price,
        currency=candidate.currency or parsed.currency,
        moq=candidate.moq if candidate.moq is not None else parsed.moq,
        supplier_name=candidate.supplier_name or parsed.supplier_name,
        supplier_rating=candidate.supplier_rating if candidate.supplier_rating is not None else parsed.supplier_rating,
        raw=raw,
        image_similarity=candidate.image_similarity,
        title_similarity=candidate.title_similarity,
        similarity_score=candidate.similarity_score,
        business_score=candidate.business_score,
        risk_flags=list(candidate.risk_flags),
    )


def _candidate_with_image_similarity(
    candidate: ProductCandidate,
    image_similarity: float,
) -> ProductCandidate:
    raw = dict(candidate.raw or {})
    raw["clip_image_similarity"] = round(max(0.0, min(1.0, image_similarity)), 4)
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
        raw=raw,
        image_similarity=raw["clip_image_similarity"],
        title_similarity=candidate.title_similarity,
        similarity_score=candidate.similarity_score,
        business_score=candidate.business_score,
        risk_flags=list(candidate.risk_flags),
    )


def _snapshot_image_similarity_stats(
    image_similarity_service: ImageSimilarityComparer,
) -> dict[str, bool | int]:
    snapshot = getattr(image_similarity_service, "snapshot_stats", None)
    if not callable(snapshot):
        return {
            "clip_enabled": _stats_bool(image_similarity_service, "clip_enabled", "enabled", False),
            "clip_dependencies_available": True,
            "clip_model_loaded": True,
            "images_downloaded_count": 0,
            "image_similarity_calculated_count": 0,
            "clip_failed_fallback_used": False,
        }

    stats = snapshot()
    return {
        "clip_enabled": bool(getattr(stats, "clip_enabled", False)),
        "clip_dependencies_available": bool(getattr(stats, "clip_dependencies_available", False)),
        "clip_model_loaded": bool(getattr(stats, "clip_model_loaded", False)),
        "images_downloaded_count": int(getattr(stats, "images_downloaded_count", 0) or 0),
        "image_similarity_calculated_count": int(getattr(stats, "image_similarity_calculated_count", 0) or 0),
        "clip_failed_fallback_used": bool(getattr(stats, "clip_failed_fallback_used", False)),
    }


def _stats_bool(obj: object, preferred_name: str, fallback_name: str, default: bool) -> bool:
    if hasattr(obj, preferred_name):
        return bool(getattr(obj, preferred_name))
    if hasattr(obj, fallback_name):
        return bool(getattr(obj, fallback_name))
    return default


def _query_title(input_type: SearchInputType, input_value: str) -> str | None:
    if input_type == "text":
        return input_value

    return None


def _reference_price_for_candidate(
    candidate: ProductCandidate,
    *,
    source_price: float | None,
    source_currency: str | None,
) -> float | None:
    if source_price is None:
        return None

    if source_currency:
        if not candidate.currency:
            return None

        if source_currency.upper() != candidate.currency.upper():
            return None

    return source_price


def _cache_key(
    *,
    input_type: SearchInputType,
    input_value: str,
    image_file_path: str | None,
    image_url: str | None,
    source_url: str | None,
) -> str | None:
    if image_file_path:
        image_hash = _hash_file(image_file_path)
        return f"product_search:image:{image_hash}" if image_hash else None

    if image_url:
        return f"product_search:image_url:{_hash_text(image_url)}"

    if source_url:
        return f"product_search:url:{_hash_text(source_url)}"

    if input_type == "link":
        return f"product_search:url:{_hash_text(input_value)}"

    if input_type == "text":
        return f"product_search:text:{_hash_text(input_value.lower().strip())}"

    return None


def _hash_file(file_path: str) -> str | None:
    path = Path(file_path)
    if not path.exists():
        return None

    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
