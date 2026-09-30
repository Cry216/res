from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


DialogueDirection = Literal["agent", "supplier", "system"]
NegotiationStatus = Literal[
    "completed",
    "partial",
    "failed",
    "FAILED_CRITERIA",
    "SUCCESS_AGREED",
    "PENDING_HUMAN_REVIEW",
    "PENDING_MANUAL_REVIEW",
]

SOFT_STALL_MANAGER_CHECK_ZH = (
    "\u8c22\u8c22\uff0c\u6211\u9700\u8981\u548c\u6211\u7684\u91c7\u8d2d"
    "\u7ecf\u7406/\u8001\u677f\u786e\u8ba4\u4e00\u4e0b\u8fd9\u4e9b"
    "\u6761\u6b3e\uff0c\u7a0d\u540e\u518d\u56de\u590d\u60a8\u3002"
)


class NegotiationCriteria(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_quantity: int = Field(gt=0)
    require_free_shipping: bool
    require_discount: bool
    max_allowed_failures: int = Field(default=2, ge=0)


class NegotiationTurnEvaluation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    next_message_cn: str = ""
    criteria_status: dict[str, bool] = Field(default_factory=dict)
    stop_negotiation: bool = False


@dataclass(frozen=True, slots=True)
class DialogueMessage:
    direction: DialogueDirection
    text: str
    translated_text: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class NegotiationResult:
    telegram_id: int
    product_url: str
    status: NegotiationStatus
    summary: str
    dialogue: list[DialogueMessage]
    error: str | None = None
    alternative_urls: list[str] = field(default_factory=list)

    def as_public_dict(self) -> dict[str, object]:
        return {
            "telegram_id": self.telegram_id,
            "product_url": self.product_url,
            "status": self.status,
            "summary": self.summary,
            "turn_count": len(self.dialogue),
            "error": self.error,
            "alternative_urls": list(self.alternative_urls),
        }
