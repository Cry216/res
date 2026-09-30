from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from app.services.check_1688_reply_service import (
    Check1688ReplyOutcome,
    FINAL_NO_NEW_REPLY,
    FINAL_REPLY_FOUND,
    FINAL_TASK_NOT_FOUND,
    check_1688_reply_service,
)
from app.services.negotiation_brain_service import (
    build_canonical_draft_guard_plan,
    canonical_supplier_fact_mapping,
    canonical_supplier_summary_ru,
)
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis


class CanonicalReplyCheck(Protocol):
    async def check_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> Check1688ReplyOutcome:
        ...


@dataclass(frozen=True, slots=True)
class NegotiationCheckOutcome:
    """Compatibility projection of one canonical reply-check outcome.

    ``analysis`` remains for older command renderers, but every value in it is
    projected from the canonical state. It is never an analyzer result.
    """

    task_id: int
    status: str
    task: Any | None = None
    read_result: Any | None = None
    analysis: NegotiationReplyAnalysis | None = None
    error: str | None = None
    manual_required: bool = False
    saved_chat_url: str | None = None
    check_context_saved: bool = False
    supplier_messages_saved_count: int = 0
    canonical_outcome: Check1688ReplyOutcome | None = None
    canonical_state_available: bool = False
    canonical_state_revision: int | None = None
    canonical_negotiation_status: str | None = None
    actionable_fields: tuple[str, ...] = ()
    deferred_fields: tuple[str, ...] = ()


class NegotiationCheckService:
    """Adapter for the legacy command; canonical reply check owns all semantics."""

    def __init__(self, *, canonical_check: CanonicalReplyCheck | None = None) -> None:
        self._canonical_check = canonical_check or check_1688_reply_service

    async def check_task(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> NegotiationCheckOutcome:
        try:
            canonical = await self._canonical_check.check_reply(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )
        except Exception:
            return NegotiationCheckOutcome(
                task_id=task_id,
                status="manual_required",
                error="canonical_check_failed",
                manual_required=True,
            )
        return _project_canonical_outcome(canonical)


_CANONICAL_STATUS_DECISIONS = {
    "needs_review": "NEEDS_HUMAN_REVIEW",
    "needs_clarification": "CONTINUE_NEGOTIATION",
    "requirements_confirmed": "REQUIREMENTS_CONFIRMED",
}


def _project_canonical_outcome(canonical: Check1688ReplyOutcome) -> NegotiationCheckOutcome:
    """Expose canonical state in the legacy result shape without recomputing it."""

    if canonical.final_result == FINAL_TASK_NOT_FOUND:
        # Canonical check intentionally uses this result for both absent tasks
        # and owner mismatches. Do not carry task-owned data across that
        # compatibility boundary.
        return NegotiationCheckOutcome(
            task_id=canonical.task_id,
            status="not_found",
        )

    state = canonical.canonical_state
    decision = _CANONICAL_STATUS_DECISIONS.get(
        str(getattr(state, "negotiation_status", "") or "")
    )
    if (
        canonical.final_result not in {FINAL_REPLY_FOUND, FINAL_NO_NEW_REPLY}
        or state is None
        or decision is None
    ):
        return NegotiationCheckOutcome(
            task_id=canonical.task_id,
            status="manual_required",
            task=canonical.task,
            error=canonical.error or _canonical_unavailable_reason(canonical, state_available=state is not None),
            manual_required=True,
            saved_chat_url=canonical.supplier_chat_url,
            check_context_saved=canonical.check_context_saved,
            canonical_outcome=canonical,
            canonical_state_available=state is not None,
            canonical_state_revision=getattr(state, "revision", None),
            canonical_negotiation_status=getattr(state, "negotiation_status", None),
        )

    plan = build_canonical_draft_guard_plan(state)
    known_facts = canonical_supplier_fact_mapping(state)
    analysis = NegotiationReplyAnalysis(
        supplier_reply_summary_ru=(
            canonical_supplier_summary_ru(state)
            or canonical.summary_ru
            or canonical.translation_ru
            or "Каноническое состояние переговоров доступно."
        ),
        extracted_facts=known_facts,
        missing_info=list(plan.actionable_fields),
        risk_notes=list(state.risks),
        # The legacy DTO requires these fields. They are deliberately neutral:
        # the adapter neither scores nor estimates commercial confidence.
        deal_score=0,
        confidence=0.0,
        decision=decision,
        reasoning_summary=state.recommendation_reason or "",
        recommended_next_step_ru=state.recommendation or "",
        chinese_draft_reply=canonical.suggested_reply_zh or "",
        draft_candidate_source="canonical_check_projection",
    )
    return NegotiationCheckOutcome(
        task_id=canonical.task_id,
        status="ok",
        task=canonical.task,
        analysis=analysis,
        saved_chat_url=canonical.supplier_chat_url,
        check_context_saved=canonical.check_context_saved,
        canonical_outcome=canonical,
        canonical_state_available=True,
        canonical_state_revision=state.revision,
        canonical_negotiation_status=state.negotiation_status,
        actionable_fields=plan.actionable_fields,
        deferred_fields=plan.deferred_fields,
    )


def _canonical_unavailable_reason(
    canonical: Check1688ReplyOutcome,
    *,
    state_available: bool,
) -> str:
    if canonical.final_result not in {FINAL_REPLY_FOUND, FINAL_NO_NEW_REPLY}:
        return f"canonical_check_{canonical.final_result or 'failed'}"
    if not state_available:
        return "canonical_state_unavailable"
    return "canonical_status_invalid"


negotiation_check_service = NegotiationCheckService()
