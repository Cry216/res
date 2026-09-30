from __future__ import annotations

import csv
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.scoring_service import calculate_opportunity_score


CSV_COLUMNS = [
    "created_at",
    "kaspi_title",
    "kaspi_url",
    "kaspi_price_kzt",
    "category",
    "availability",
    "verdict",
    "margin_summary",
    "opportunity_score",
    "best_candidate_marketplace",
    "best_candidate_title",
    "best_candidate_price",
    "best_candidate_url",
    "best_similarity_score",
]


@dataclass(slots=True)
class ExportResult:
    file_path: Path | None
    message: str | None = None


async def load_recent_analysis_rows(telegram_id: int, limit: int = 20) -> list[dict[str, Any]]:
    try:
        from app.db.repositories import get_last_analyses_by_telegram_id

        analyses = await get_last_analyses_by_telegram_id(telegram_id, limit=limit)
    except Exception:
        return []

    return [_analysis_to_csv_row(analysis) for analysis in analyses]


async def export_last_analyses_csv(telegram_id: int) -> ExportResult:
    rows = await load_recent_analysis_rows(telegram_id, limit=20)
    if not rows:
        return ExportResult(
            file_path=None,
            message="Экспорт будет доступен после подключения истории анализов.",
        )

    safe_telegram_id = "".join(char for char in str(telegram_id) if char.isdigit()) or "user"
    output = Path(tempfile.gettempdir()) / f"kaspi_china_analysis_{safe_telegram_id}.csv"

    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()

        for row in rows[:20]:
            writer.writerow({column: row.get(column, "") for column in CSV_COLUMNS})

    return ExportResult(file_path=output)


def _analysis_to_csv_row(analysis: Any) -> dict[str, Any]:
    candidates = list(getattr(analysis, "candidates", []) or [])
    best_candidate = max(
        candidates,
        key=lambda candidate: getattr(candidate, "similarity_score", 0) or 0,
        default=None,
    )
    best_similarity = getattr(best_candidate, "similarity_score", None) if best_candidate else None
    score, _ = calculate_opportunity_score(
        similarity_score=best_similarity,
        margin_summary=getattr(analysis, "margin_summary", None),
        has_kaspi_price=getattr(analysis, "kaspi_price_kzt", None) is not None,
        has_candidates=bool(candidates),
        availability=getattr(analysis, "availability", None),
        category=getattr(analysis, "category", None),
    )
    created_at = getattr(analysis, "created_at", None)

    return {
        "created_at": created_at.isoformat() if created_at else "",
        "kaspi_title": getattr(analysis, "kaspi_title", "") or "",
        "kaspi_url": getattr(analysis, "kaspi_url", "") or "",
        "kaspi_price_kzt": getattr(analysis, "kaspi_price_kzt", "") or "",
        "category": getattr(analysis, "category", "") or "",
        "availability": getattr(analysis, "availability", "") or "",
        "verdict": getattr(analysis, "verdict", "") or "",
        "margin_summary": getattr(analysis, "margin_summary", "") or "",
        "opportunity_score": score,
        "best_candidate_marketplace": getattr(best_candidate, "marketplace", "") if best_candidate else "",
        "best_candidate_title": getattr(best_candidate, "title", "") if best_candidate else "",
        "best_candidate_price": getattr(best_candidate, "price", "") if best_candidate else "",
        "best_candidate_url": getattr(best_candidate, "product_url", "") if best_candidate else "",
        "best_similarity_score": best_similarity or "",
    }
