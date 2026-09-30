from __future__ import annotations

from pydantic import BaseModel, Field


class KaspiProduct(BaseModel):
    url: str
    title: str | None = None
    price_kzt: int | None = None
    image_url: str | None = None
    category: str | None = None
    product_code: str | None = None
    availability: str | None = None
    parse_status: str = "unknown"
    confidence: int = 0


class CandidateProduct(BaseModel):
    marketplace: str
    title: str
    price: str | None = None
    product_url: str | None = None
    image_url: str | None = None
    rating: str | None = None
    orders: str | None = None
    source_query: str | None = None
    extraction_method: str | None = None
    similarity_score: int = 0
    reason: str = ""
    parse_status: str = "ok"
    is_mock: bool = False
    source_mode: str | None = None
    provider_name: str | None = None


class CollectorResult(BaseModel):
    marketplace: str
    status: str
    candidates: list[CandidateProduct] = Field(default_factory=list)
    message: str | None = None
    search_query: str | None = None
    search_url: str | None = None
    final_url: str | None = None
    page_title: str | None = None
    product_anchor_count: int = 0
    raw_candidate_count: int = 0
    valid_candidate_count: int = 0


class ChinaSearchQueries(BaseModel):
    english_queries: list[str]
    chinese_queries: list[str]
    aliexpress_url: str
    alibaba_url: str
    url_1688: str

    @property
    def english_query(self) -> str:
        return self.english_queries[0] if self.english_queries else "wholesale product"

    @property
    def chinese_query(self) -> str:
        return self.chinese_queries[0] if self.chinese_queries else "批发 商品"
