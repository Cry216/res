from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.product import CandidateProduct, ChinaSearchQueries, CollectorResult, KaspiProduct


class AnalysisRequest(BaseModel):
    telegram_id: int
    username: str | None = None
    kaspi_url: str


class VerdictResult(BaseModel):
    verdict: str
    reason: str


class AnalysisResult(BaseModel):
    product: KaspiProduct
    candidates: list[CandidateProduct]
    search_queries: ChinaSearchQueries
    margin_summary: str
    verdict: str
    verdict_reason: str
    candidates_found: bool
    analysis_id: int | None = None
    collector_results: list[CollectorResult] = Field(default_factory=list)


class AnalysisHistoryItem(BaseModel):
    id: int
    kaspi_url: str
    title: str | None = None
    verdict: str | None = None
    created_at: datetime
