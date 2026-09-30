from __future__ import annotations

from app.db.repositories import create_analysis, create_candidates, get_or_create_user
from app.parsers.kaspi_parser import infer_title_from_url, parse_kaspi_product
from app.schemas.analysis import AnalysisResult
from app.schemas.product import CandidateProduct, ChinaSearchQueries, CollectorResult, KaspiProduct
from app.services.candidate_finder import find_candidate_products_with_status
from app.services.china_search import generate_china_queries
from app.services.margin_calculator import estimate_margin
from app.services.recommendation_service import build_recommendation


async def run_product_analysis(
    telegram_id: int,
    username: str | None,
    kaspi_url: str,
) -> AnalysisResult:
    product = await _safe_parse_product(kaspi_url)
    search_queries = _safe_generate_queries(product)
    candidates, collector_results = await _safe_find_candidates(product)
    margin_summary = estimate_margin(
        product.price_kzt,
        candidates[0].price if candidates else None,
    )
    recommendation = build_recommendation(product, candidates, margin_summary)
    analysis_id = await _safe_save_analysis(
        telegram_id=telegram_id,
        username=username,
        product=product,
        candidates=candidates,
        verdict=recommendation.verdict,
        margin_summary=margin_summary,
    )

    return AnalysisResult(
        product=product,
        candidates=candidates,
        search_queries=search_queries,
        margin_summary=margin_summary,
        verdict=recommendation.verdict,
        verdict_reason=recommendation.reason,
        candidates_found=bool(candidates),
        analysis_id=analysis_id,
        collector_results=collector_results,
    )


async def _safe_parse_product(kaspi_url: str) -> KaspiProduct:
    try:
        return await parse_kaspi_product(kaspi_url)
    except Exception as exc:
        return KaspiProduct(
            url=kaspi_url,
            title=infer_title_from_url(kaspi_url),
            price_kzt=None,
            image_url=None,
            category=None,
            product_code=None,
            availability="неизвестно",
            parse_status=f"fallback_error:{exc.__class__.__name__}",
            confidence=20,
        )


def _safe_generate_queries(product: KaspiProduct) -> ChinaSearchQueries:
    try:
        return generate_china_queries(product)
    except Exception:
        fallback_product = product.copy(update={"title": product.title or "Товар Kaspi"})
        return generate_china_queries(fallback_product)


async def _safe_find_candidates(product: KaspiProduct) -> tuple[list[CandidateProduct], list[CollectorResult]]:
    try:
        search_result = await find_candidate_products_with_status(product)
        return search_result.candidates, search_result.collector_results
    except Exception:
        return [], []


async def _safe_save_analysis(
    *,
    telegram_id: int,
    username: str | None,
    product: KaspiProduct,
    candidates: list[CandidateProduct],
    verdict: str,
    margin_summary: str,
) -> int | None:
    try:
        user = await get_or_create_user(telegram_id=telegram_id, username=username)
        analysis = await create_analysis(
            user_id=user.id,
            kaspi_url=product.url,
            kaspi_title=product.title,
            kaspi_price_kzt=product.price_kzt,
            kaspi_image_url=product.image_url,
            category=product.category,
            availability=product.availability,
            status="completed",
            verdict=verdict,
            margin_summary=margin_summary,
        )
        if candidates:
            await create_candidates(analysis.id, candidates)
        return analysis.id
    except Exception:
        return None
