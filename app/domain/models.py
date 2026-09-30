from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal


SearchStatus = Literal["pending", "running", "succeeded", "failed"]
SearchInputType = Literal["photo", "link", "text"]


@dataclass(slots=True)
class ProductCandidate:
    source: str
    title: str | None
    translated_title: str | None
    url: str
    image_url: str | None = None
    price: float | None = None
    currency: str | None = None
    moq: int | None = None
    supplier_name: str | None = None
    supplier_rating: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    image_similarity: float | None = None
    title_similarity: float | None = None
    similarity_score: float | None = None
    business_score: float | None = None
    risk_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ProductCandidate":
        return cls(
            source=str(value.get("source") or "unknown"),
            title=value.get("title"),
            translated_title=value.get("translated_title"),
            url=str(value.get("url") or ""),
            image_url=value.get("image_url"),
            price=_optional_float(value.get("price")),
            currency=value.get("currency"),
            moq=_optional_int(value.get("moq")),
            supplier_name=value.get("supplier_name"),
            supplier_rating=_optional_float(value.get("supplier_rating")),
            raw=dict(value.get("raw") or {}),
            image_similarity=_optional_float(value.get("image_similarity")),
            title_similarity=_optional_float(value.get("title_similarity")),
            similarity_score=_optional_float(value.get("similarity_score")),
            business_score=_optional_float(value.get("business_score")),
            risk_flags=list(value.get("risk_flags") or []),
        )


@dataclass(slots=True)
class SearchJob:
    id: int | None
    user_id: int
    status: SearchStatus
    input_type: SearchInputType
    input_value: str
    created_at: datetime
    finished_at: datetime | None = None
    error_message: str | None = None


@dataclass(slots=True)
class SearchResult:
    job_id: int | None
    candidates: list[ProductCandidate]
    top_candidates: list[ProductCandidate]
    provider_errors: dict[str, str] = field(default_factory=dict)
    best_matches: list[ProductCandidate] = field(default_factory=list)
    possible_alternatives: list[ProductCandidate] = field(default_factory=list)
    real_candidate_count: int = 0

    def __post_init__(self) -> None:
        if self.real_candidate_count == 0 and self.candidates:
            self.real_candidate_count = len(self.candidates)

        if not self.best_matches and not self.possible_alternatives and self.candidates:
            self.best_matches = [
                candidate for candidate in self.candidates if (candidate.similarity_score or 0.0) >= 0.60
            ]
            self.possible_alternatives = [
                candidate
                for candidate in self.candidates
                if 0.45 <= (candidate.similarity_score or 0.0) < 0.60
            ]


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None
