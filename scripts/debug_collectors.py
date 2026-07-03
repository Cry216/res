from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.schemas.product import CollectorResult, KaspiProduct
from app.services.alibaba_collector import collect_alibaba_candidates_result
from app.services.aliexpress_collector import collect_aliexpress_candidates_result
from app.services.collector_1688 import collect_1688_candidates_result
from app.services.china_search import generate_china_queries
from app.services.search.product_fingerprint import build_product_fingerprint
from app.services.search.url_validator import validate_candidate_url


LIMIT = 5


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    product = KaspiProduct(
        url="https://kaspi.kz/shop/p/rjukzak-tekstil-chernyi-123456/",
        title="Рюкзак текстиль черный",
        price_kzt=14990,
        category="Рюкзаки",
    )
    fingerprint = build_product_fingerprint(product)
    search_queries = generate_china_queries(product)
    query = fingerprint.search_queries_en[0] if fingerprint.search_queries_en else "wholesale product"
    chinese_query = fingerprint.search_queries_zh[0] if fingerprint.search_queries_zh else "批发 商品"

    print(f"english query: {query}")
    print(f"chinese query: {chinese_query}")
    await _run_collector(
        "AliExpress",
        query,
        search_queries.aliexpress_url,
        lambda: collect_aliexpress_candidates_result(query, limit=LIMIT),
    )
    await _run_collector(
        "Alibaba",
        query,
        search_queries.alibaba_url,
        lambda: collect_alibaba_candidates_result(query, limit=LIMIT),
    )
    await _run_collector(
        "1688",
        chinese_query,
        search_queries.url_1688,
        lambda: collect_1688_candidates_result(chinese_query, limit=LIMIT),
    )


async def _run_collector(
    name: str,
    query: str,
    target_url: str,
    collector: Callable[[], Awaitable[CollectorResult]],
) -> None:
    print(f"\n{name} candidates")
    print(f"search query: {query}")
    print(f"target search URL: {target_url}")
    try:
        result = await collector()
    except Exception as exc:
        print(f"collector failed: {exc.__class__.__name__}: {_short_error(exc)}")
        return

    valid_candidates = []
    rejected_candidates = []
    for candidate in result.candidates:
        is_valid, reason = validate_candidate_url(candidate.product_url)
        if is_valid:
            valid_candidates.append(candidate)
        else:
            rejected_candidates.append((candidate, reason))

    print(f"final page URL: {result.final_url or '-'}")
    print(f"page title: {result.page_title or '-'}")
    print(f"status: {result.status}")
    if result.message:
        print(f"message: {result.message}")
    print(f"product anchors found: {result.product_anchor_count}")
    print(f"raw candidates count: {result.raw_candidate_count or len(result.candidates)}")
    print(f"valid direct product candidates count: {len(valid_candidates)}")

    if rejected_candidates:
        print("rejected URLs:")
        for candidate, reason in rejected_candidates:
            print(f"- {candidate.product_url or '<empty>'} ({reason})")

    if not valid_candidates:
        print("0 valid direct product candidates")
        return

    print("top candidates:")
    for index, candidate in enumerate(valid_candidates, start=1):
        print(
            f"{index}. {candidate.title}\n"
            f"   price: {candidate.price or '-'}\n"
            f"   method: {candidate.extraction_method or '-'}\n"
            f"   url: {candidate.product_url}\n"
            f"   image: {'yes' if candidate.image_url else 'no'}"
        )


def _short_error(exc: Exception) -> str:
    return " ".join(str(exc).split())[:240]


if __name__ == "__main__":
    asyncio.run(main())
