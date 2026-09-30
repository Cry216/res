"""Retired compatibility adapter for the legacy ``/negotiation_reply`` command.

Commercial reply meaning, Chinese wording, pending-draft persistence, and sending
belong to the canonical check -> pending -> send workflow. This module remains
only so older callers receive a safe redirect result instead of reviving the
former free-form semantic generator.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class NegotiationReplyDraft:
    """Compatibility result with no supplier-facing draft content."""

    task_id: int
    status: str
    draft_zh: str
    summary_ru: str
    send_requested: bool
    send_disabled_reason: str | None = None
    error: str | None = None
    context_missing: bool = False
    warning_ru: str | None = None
    loaded_check_context: bool = False
    supplier_context_messages_count: int = 0
    manual_required_reason: str | None = None
    duplicate_blocked: bool = False
    browser_opened: bool = False
    inserted_verified: bool = False
    sent_verified: bool = False
    message_sent: bool = False
    supplier_chat_url_exists: bool = False


class NegotiationReplyService:
    """Return a redirect only; never generate, persist, approve, or send."""

    def __init__(self, **_legacy_dependencies: Any) -> None:
        """Accept former injection arguments without retaining their capabilities."""

    async def generate_draft(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        instruction: str,
        send_requested: bool = False,
        username: str | None = None,
    ) -> NegotiationReplyDraft:
        """Retire free-form draft generation for direct and Telegram callers alike."""

        del telegram_user_id, instruction, username
        return NegotiationReplyDraft(
            task_id=task_id,
            status="retired",
            draft_zh="",
            summary_ru="",
            send_requested=bool(send_requested),
            send_disabled_reason="legacy_negotiation_reply_retired",
        )


negotiation_reply_service = NegotiationReplyService()
