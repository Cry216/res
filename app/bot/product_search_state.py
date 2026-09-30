from __future__ import annotations

from dataclasses import dataclass
from time import time

from app.domain.models import SearchResult
from app.schemas.product import KaspiProduct
from app.services.search_query_builder import SearchQueryResult


@dataclass(slots=True)
class PendingProductSearch:
    product: KaspiProduct
    query: SearchQueryResult
    created_at: float


_search_results_by_job_id: dict[int, SearchResult] = {}
_last_search_result_by_telegram_id: dict[int, SearchResult] = {}
_pending_search_by_telegram_id: dict[int, PendingProductSearch] = {}


def remember_product_search_result(telegram_id: int, result: SearchResult) -> None:
    _last_search_result_by_telegram_id[telegram_id] = result
    if result.job_id is not None:
        _search_results_by_job_id[result.job_id] = result


def get_product_search_result(job_id: int) -> SearchResult | None:
    return _search_results_by_job_id.get(job_id)


def get_last_product_search_result(telegram_id: int) -> SearchResult | None:
    return _last_search_result_by_telegram_id.get(telegram_id)


def remember_pending_product_search(
    telegram_id: int,
    *,
    product: KaspiProduct,
    query: SearchQueryResult,
) -> PendingProductSearch:
    pending = PendingProductSearch(product=product, query=query, created_at=time())
    _pending_search_by_telegram_id[telegram_id] = pending
    return pending


def get_pending_product_search(telegram_id: int) -> PendingProductSearch | None:
    return _pending_search_by_telegram_id.get(telegram_id)


def clear_pending_product_search(telegram_id: int) -> None:
    _pending_search_by_telegram_id.pop(telegram_id, None)
