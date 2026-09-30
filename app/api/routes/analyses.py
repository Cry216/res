from __future__ import annotations

from fastapi import APIRouter

from app.db.repositories import get_last_analyses_by_telegram_id
from app.schemas.analysis import AnalysisHistoryItem, AnalysisRequest, AnalysisResult
from app.services.analysis_orchestrator import run_product_analysis


router = APIRouter(prefix="/analyses", tags=["analyses"])


@router.post("", response_model=AnalysisResult)
async def create_analysis(request: AnalysisRequest) -> AnalysisResult:
    return await run_product_analysis(
        telegram_id=request.telegram_id,
        username=request.username,
        kaspi_url=request.kaspi_url,
    )


@router.get("/{telegram_id}", response_model=list[AnalysisHistoryItem])
async def list_analyses(telegram_id: int) -> list[AnalysisHistoryItem]:
    analyses = await get_last_analyses_by_telegram_id(telegram_id=telegram_id, limit=5)

    return [
        AnalysisHistoryItem(
            id=analysis.id,
            kaspi_url=analysis.kaspi_url,
            title=analysis.kaspi_title,
            verdict=analysis.verdict,
            created_at=analysis.created_at,
        )
        for analysis in analyses
    ]
