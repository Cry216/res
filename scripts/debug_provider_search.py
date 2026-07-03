from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.schemas.product import KaspiProduct
from app.services.candidate_finder import find_candidate_products_with_status
from app.services.china_search import generate_china_queries
from app.services.matching_service import score_candidate_match
from app.services.providers import get_configured_search_provider
from app.services.search.product_fingerprint import build_product_fingerprint
from app.services.search.url_validator import validate_candidate_url


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    kaspi_product = KaspiProduct(
        url="https://kaspi.kz/shop/p/rjukzak-tekstil-chernyi-123456/",
        title="Рюкзак текстиль черный",
        price_kzt=14990,
        image_url=None,
        category="Рюкзаки",
        availability="неизвестно",
        parse_status="debug",
        confidence=80,
    )
    fingerprint = build_product_fingerprint(kaspi_product)
    search_queries = generate_china_queries(kaspi_product)
    provider = get_configured_search_provider()
    result = await provider.search_candidates(fingerprint, limit=5)
    valid_candidates = []
    rejected_candidates = []

    for candidate in result.candidates:
        is_valid, reason = validate_candidate_url(candidate.product_url)
        if is_valid:
            valid_candidates.append(candidate)
        else:
            rejected_candidates.append((candidate, reason))

    final_result = await find_candidate_products_with_status(kaspi_product, limit=5, provider=provider)

    print(f"provider: {result.provider_name}")
    print(f"status: {result.status}")
    print(f"message: {result.message or '-'}")
    print(f"english queries: {', '.join(fingerprint.search_queries_en)}")
    print(f"chinese queries: {', '.join(fingerprint.search_queries_zh)}")
    print(f"AliExpress target search URL: {search_queries.aliexpress_url}")
    print(f"Alibaba target search URL: {search_queries.alibaba_url}")
    print(f"1688 target search URL: {search_queries.url_1688}")
    if result.provider_name == "mock":
        print("debug note: mock provider is development-only and returns no real marketplace product links")
    if result.source_results:
        print("\nprovider source statuses:")
        for source in result.source_results:
            print(
                f"- {source.marketplace}: status={source.status}, "
                f"final_url={source.final_url or '-'}, title={source.page_title or '-'}, "
                f"anchors={source.product_anchor_count}, raw={source.raw_candidate_count}, "
                f"valid={source.valid_candidate_count}"
            )
    print(f"raw candidates count: {len(result.candidates)}")
    print(f"valid direct product candidates count: {len(valid_candidates)}")
    print(f"rejected candidates count: {len(rejected_candidates)}")

    if rejected_candidates:
        print("\nrejected candidates:")
        for candidate, reason in rejected_candidates:
            print(
                f"- {candidate.marketplace}: {reason}\n"
                f"  title: {candidate.title}\n"
                f"  url: {candidate.product_url or '<empty>'}"
            )

    print(f"\nfinal candidates shown to Telegram: {len(final_result.candidates)}")
    if not final_result.candidates:
        print("0 final candidates")
        return

    for index, candidate in enumerate(final_result.candidates, start=1):
        score, reason = await score_candidate_match(kaspi_product, candidate)
        print(
            f"\n{index}. {candidate.marketplace}\n"
            f"title: {candidate.title}\n"
            f"price: {candidate.price or '-'}\n"
            f"url: {candidate.product_url}\n"
            f"score: {score}%\n"
            f"reason: {reason}"
        )


if __name__ == "__main__":
    asyncio.run(main())
