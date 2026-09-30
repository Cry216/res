from __future__ import annotations

"""Task-scoped owner validation for the temporary no-send chat probe."""

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.browser.chat_open_probe import (
    ChatOpenProbeResult,
    _strict_product_offer_id,
    diagnose_1688_chat_open_with_uc,
)
from app.db.repositories import get_negotiation_task
from app.services.supplier_message_planner import validated_1688_global_navigation_url


@dataclass(frozen=True, slots=True)
class ChatOpenDiagnosticOutcome:
    task_id: int
    final_result: str
    offer_id: str = ""
    diagnostic_id: str = ""
    error: str = ""
    browser_started: bool = False
    browser_closed: bool = False
    no_send_flags: dict[str, bool] = field(default_factory=dict)


class ChatOpenDiagnosticService:
    def __init__(
        self,
        *,
        task_loader: Callable[..., Awaitable[Any | None]] | None = None,
        probe_runner: Callable[..., Awaitable[ChatOpenProbeResult]] | None = None,
    ) -> None:
        self._task_loader = task_loader or get_negotiation_task
        self._probe_runner = probe_runner or diagnose_1688_chat_open_with_uc

    async def diagnose(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> ChatOpenDiagnosticOutcome:
        if int(task_id) <= 0:
            return ChatOpenDiagnosticOutcome(task_id=int(task_id or 0), final_result="diagnostic_failed", error="invalid_task_id")
        task = await self._task_loader(task_id=int(task_id))
        if task is None:
            return ChatOpenDiagnosticOutcome(task_id=int(task_id), final_result="task_not_found", error="task_not_found")
        if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            return ChatOpenDiagnosticOutcome(task_id=int(task_id), final_result="forbidden", error="task_owner_mismatch")

        product_url = str(getattr(task, "product_url", "") or "")
        offer_id = _strict_product_offer_id(product_url)
        if offer_id is None:
            return ChatOpenDiagnosticOutcome(
                task_id=int(task_id),
                final_result="diagnostic_failed",
                error="invalid_product_target",
            )

        probe_kwargs: dict[str, Any] = {
            "product_url": product_url,
            "user_id": int(telegram_user_id),
            "task_id": int(task_id),
            "requested_offer_id": offer_id,
        }
        navigation_url, invalid_navigation_provenance = _task_global_navigation_url(
            task,
            canonical_url=product_url,
        )
        if invalid_navigation_provenance:
            return ChatOpenDiagnosticOutcome(
                task_id=int(task_id),
                final_result="diagnostic_failed",
                offer_id=offer_id,
                error="invalid_navigation_provenance",
            )
        if navigation_url is not None:
            probe_kwargs["navigation_url"] = navigation_url

        result = await self._probe_runner(
            **probe_kwargs,
        )
        return ChatOpenDiagnosticOutcome(
            task_id=int(task_id),
            final_result=result.final_result,
            offer_id=offer_id,
            diagnostic_id=result.diagnostic_id,
            error=result.error_category,
            browser_started=result.browser_started,
            browser_closed=result.browser_closed,
            no_send_flags=dict(result.no_send_flags),
        )


def _task_global_navigation_url(
    task: Any,
    *,
    canonical_url: str,
) -> tuple[str | None, bool]:
    pending = getattr(task, "pending_suggested_reply_json", None)
    if not isinstance(pending, dict):
        return None, False
    provenance = pending.get("source_provenance")
    if not isinstance(provenance, dict):
        return None, False
    global_origin = provenance.get("global_origin") is True
    global_context = provenance.get("source_context") == "1688global.home"
    if not global_origin and not global_context:
        return None, False
    if not global_origin or not global_context:
        return None, True
    navigation_url = validated_1688_global_navigation_url(
        str(provenance.get("raw_source_url") or ""),
        canonical_url=canonical_url,
    )
    return navigation_url, navigation_url is None


chat_open_diagnostic_service = ChatOpenDiagnosticService()
