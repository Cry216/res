from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app.db.models import NegotiationTaskStatus
from app.db.repositories import (
    create_negotiation_task,
    find_sent_negotiation_task_for_product,
    get_negotiation_task,
    update_negotiation_task,
)
from app.services.security.sanitizer import sanitize_error, sanitize_text
from app.services.supplier_message_planner import (
    SupplierMessagePlan,
    SupplierMessagePlanner,
    normalize_product_identity,
)
from app.services.supplier_chat.negotiation_service import (
    PreparedSupplierMessageResult,
    SupplierNegotiationService,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NegotiationFirstMessageOutcome:
    task_id: int
    telegram_user_id: int
    product_url: str
    supplier_chat_url: str | None
    sent_message_ru: str
    sent_message_zh: str | None
    status: str
    last_error: str | None
    message_strategy: str | None = None
    planner_warnings: list[str] | None = None
    duplicate_risk: bool = False
    duplicate_blocked: bool = False
    duration_seconds: float | None = None
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False
    browser_start_reason: str | None = None
    primary_startup_error: str | None = None
    fallback_startup_error: str | None = None
    cleanup_attempted: bool = False
    cleanup_killed_process_count: int = 0
    cleanup_killed_process_ids: tuple[int, ...] = ()


class NegotiationFirstMessageService:
    def __init__(
        self,
        sender: SupplierNegotiationService | None = None,
        planner: SupplierMessagePlanner | None = None,
    ) -> None:
        self._sender = sender or SupplierNegotiationService()
        self._planner = planner or SupplierMessagePlanner()

    async def send_first_message(
        self,
        *,
        telegram_id: int,
        username: str | None,
        product_url: str,
        instruction: str,
        force: bool = False,
        allow_two_step: bool = False,
    ) -> NegotiationFirstMessageOutcome:
        safe_instruction = sanitize_text(instruction, max_length=2000) or ""
        identity = normalize_product_identity(product_url)
        normalized_product_url = identity.normalized_url if identity else product_url
        offer_id = identity.offer_id if identity else None
        duplicate_task = None
        if identity:
            duplicate_task = await find_sent_negotiation_task_for_product(
                telegram_id=telegram_id,
                product_url=normalized_product_url,
                offer_id=offer_id,
            )
        if duplicate_task is not None and not force:
            _log_duplicate_blocked(duplicate_task.task_id)
            return NegotiationFirstMessageOutcome(
                task_id=duplicate_task.task_id,
                telegram_user_id=telegram_id,
                product_url=normalized_product_url,
                supplier_chat_url=getattr(duplicate_task, "supplier_chat_url", None),
                sent_message_ru=getattr(duplicate_task, "sent_message_ru", None) or "",
                sent_message_zh=getattr(duplicate_task, "sent_message_zh", None),
                status=str(getattr(duplicate_task, "status", "") or "unknown"),
                last_error=None,
                message_strategy="block_duplicate",
                planner_warnings=["Duplicate first contact blocked. Use --force only when you intentionally want to resend."],
                duplicate_risk=True,
                duplicate_blocked=True,
            )

        plan = self._planner.plan_first_contact(
            instruction=safe_instruction,
            product_url=normalized_product_url,
            duplicate_risk=duplicate_task is not None,
            force=force,
            allow_two_step=allow_two_step,
        )
        _log_planner_decision(plan)

        planned_message_zh = "\n".join(plan.messages_to_send) if plan.messages_to_send else None
        initial_status = NegotiationTaskStatus.QUEUED if plan.send_allowed else NegotiationTaskStatus.NEEDS_REVIEW
        planner_block_reason = None if plan.send_allowed else _planner_block_reason(plan)
        task = await create_negotiation_task(
            telegram_id=telegram_id,
            product_url=normalized_product_url,
            supplier_url=normalized_product_url,
            conditions=safe_instruction,
            sent_message_ru=safe_instruction,
            sent_message_zh=planned_message_zh,
            status=initial_status,
            last_error=planner_block_reason,
        )

        if not plan.send_allowed:
            return NegotiationFirstMessageOutcome(
                task_id=task.task_id,
                telegram_user_id=telegram_id,
                product_url=normalized_product_url,
                supplier_chat_url=None,
                sent_message_ru=safe_instruction,
                sent_message_zh=planned_message_zh,
                status=NegotiationTaskStatus.NEEDS_REVIEW.value,
                last_error=planner_block_reason,
                message_strategy=plan.message_strategy,
                planner_warnings=list(plan.warnings),
                duplicate_risk=plan.duplicate_risk,
                duplicate_blocked=False,
            )

        await update_negotiation_task(task_id=task.task_id, status=NegotiationTaskStatus.RUNNING)

        try:
            send_result = await self._send_planned_messages(
                telegram_id=telegram_id,
                username=username,
                product_url=normalized_product_url,
                instruction=safe_instruction,
                plan=plan,
            )
        except Exception as exc:
            last_error = sanitize_error(exc) or exc.__class__.__name__
            await update_negotiation_task(
                task_id=task.task_id,
                status=NegotiationTaskStatus.FAILED,
                last_error=last_error,
            )
            return NegotiationFirstMessageOutcome(
                task_id=task.task_id,
                telegram_user_id=telegram_id,
                product_url=normalized_product_url,
                supplier_chat_url=None,
                sent_message_ru=safe_instruction,
                sent_message_zh=planned_message_zh,
                status=NegotiationTaskStatus.FAILED.value,
                last_error=last_error,
                message_strategy=plan.message_strategy,
                planner_warnings=list(plan.warnings),
                duplicate_risk=plan.duplicate_risk,
                duplicate_blocked=False,
            )

        status, last_error = _task_status_from_send_result(send_result)
        await update_negotiation_task(
            task_id=task.task_id,
            status=status,
            supplier_chat_url=send_result.supplier_chat_url,
            sent_message_zh=planned_message_zh or send_result.generated_reply,
            last_error=last_error,
        )
        return NegotiationFirstMessageOutcome(
            task_id=task.task_id,
            telegram_user_id=telegram_id,
            product_url=normalized_product_url,
            supplier_chat_url=send_result.supplier_chat_url,
            sent_message_ru=safe_instruction,
            sent_message_zh=planned_message_zh or send_result.generated_reply,
            status=status.value,
            last_error=last_error,
            message_strategy=plan.message_strategy,
            planner_warnings=list(plan.warnings),
            duplicate_risk=plan.duplicate_risk,
            duplicate_blocked=False,
            duration_seconds=getattr(send_result, "duration_seconds", None),
            user_data_dir=getattr(send_result, "user_data_dir", "") or "",
            profile_dir_lock_files=tuple(getattr(send_result, "profile_dir_lock_files", ()) or ()),
            matching_profile_process_count=int(getattr(send_result, "matching_profile_process_count", 0) or 0),
            browser_profile_busy=bool(getattr(send_result, "browser_profile_busy", False)),
            browser_start_reason=getattr(send_result, "browser_start_reason", None),
            primary_startup_error=getattr(send_result, "primary_startup_error", None),
            fallback_startup_error=getattr(send_result, "fallback_startup_error", None),
            cleanup_attempted=bool(getattr(send_result, "cleanup_attempted", False)),
            cleanup_killed_process_count=int(getattr(send_result, "cleanup_killed_process_count", 0) or 0),
            cleanup_killed_process_ids=tuple(getattr(send_result, "cleanup_killed_process_ids", ()) or ()),
        )

    async def retry_first_message(
        self,
        *,
        task_id: int,
        telegram_id: int,
        username: str | None,
    ) -> NegotiationFirstMessageOutcome:
        task = await get_negotiation_task(task_id=task_id)
        if task is None or int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_id):
            return NegotiationFirstMessageOutcome(
                task_id=task_id,
                telegram_user_id=telegram_id,
                product_url="",
                supplier_chat_url=None,
                sent_message_ru="",
                sent_message_zh=None,
                status="task_not_found",
                last_error="task_not_found",
                message_strategy="retry_saved_first_contact",
            )

        status = _status_value(getattr(task, "status", None))
        product_url = str(getattr(task, "product_url", None) or getattr(task, "supplier_url", None) or "").strip()
        instruction = sanitize_text(
            getattr(task, "sent_message_ru", None) or getattr(task, "conditions", None),
            max_length=2000,
        ) or ""
        planned_message = sanitize_text(getattr(task, "sent_message_zh", None), max_length=4000) or ""
        last_error = str(getattr(task, "last_error", None) or "").strip()

        blocked_reason: str | None = None
        if status == NegotiationTaskStatus.SENT.value:
            blocked_reason = "initial_message_already_sent"
        elif status not in {NegotiationTaskStatus.NEEDS_REVIEW.value, NegotiationTaskStatus.FAILED.value}:
            blocked_reason = "initial_retry_not_allowed"
        elif last_error.startswith("planner_"):
            blocked_reason = "initial_retry_requires_manual_review"
        elif not product_url:
            blocked_reason = "initial_product_url_missing"
        elif not planned_message:
            blocked_reason = "initial_message_missing"

        if blocked_reason:
            return _retry_outcome_from_task(
                task=task,
                telegram_id=telegram_id,
                product_url=product_url,
                instruction=instruction,
                planned_message=planned_message or None,
                status=status,
                last_error=blocked_reason,
            )

        await update_negotiation_task(
            task_id=task_id,
            status=NegotiationTaskStatus.RUNNING,
            last_error=None,
        )
        try:
            send_result = await self._send_one_planned_message(
                telegram_id=telegram_id,
                username=username,
                product_url=product_url,
                instruction=instruction,
                planned_message=planned_message,
            )
        except Exception as exc:
            retry_error = sanitize_error(exc) or exc.__class__.__name__
            await update_negotiation_task(
                task_id=task_id,
                status=NegotiationTaskStatus.FAILED,
                last_error=retry_error,
            )
            return _retry_outcome_from_task(
                task=task,
                telegram_id=telegram_id,
                product_url=product_url,
                instruction=instruction,
                planned_message=planned_message,
                status=NegotiationTaskStatus.FAILED.value,
                last_error=retry_error,
            )

        retry_status, retry_error = _task_status_from_send_result(send_result)
        await update_negotiation_task(
            task_id=task_id,
            status=retry_status,
            supplier_chat_url=send_result.supplier_chat_url,
            sent_message_zh=planned_message,
            last_error=retry_error,
        )
        return _retry_outcome_from_task(
            task=task,
            telegram_id=telegram_id,
            product_url=product_url,
            instruction=instruction,
            planned_message=planned_message,
            status=retry_status.value,
            last_error=retry_error,
            send_result=send_result,
        )

    async def _send_planned_messages(
        self,
        *,
        telegram_id: int,
        username: str | None,
        product_url: str,
        instruction: str,
        plan: SupplierMessagePlan,
    ) -> PreparedSupplierMessageResult:
        messages = plan.messages_to_send[:2]
        if not messages:
            return PreparedSupplierMessageResult(
                supplier_url=product_url,
                request_text=instruction,
                generated_reply="",
                blocked_reason="planner produced no message",
                next_step="Planner did not produce a supplier message.",
            )

        last_result: PreparedSupplierMessageResult | None = None
        for index, planned_message in enumerate(messages):
            if index > 0:
                await asyncio.sleep(2)
            last_result = await self._send_one_planned_message(
                telegram_id=telegram_id,
                username=username,
                product_url=product_url,
                instruction=instruction,
                planned_message=planned_message,
            )
            if not last_result.sent:
                return last_result

        return last_result or PreparedSupplierMessageResult(
            supplier_url=product_url,
            request_text=instruction,
            generated_reply="",
            blocked_reason="planner produced no message",
            next_step="Planner did not produce a supplier message.",
        )

    async def _send_one_planned_message(
        self,
        *,
        telegram_id: int,
        username: str | None,
        product_url: str,
        instruction: str,
        planned_message: str,
    ) -> PreparedSupplierMessageResult:
        sender = getattr(self._sender, "send_first_contact_message_for_url", None)
        if callable(sender):
            logger.info("[NEGOTIATE_1688_FIRST_CONTACT] selected_sender_path=first_contact_sender")
            return await sender(
                telegram_id=telegram_id,
                username=username,
                supplier_url=product_url,
                request_text=instruction,
                planned_message=planned_message,
            )
        logger.info("[NEGOTIATE_1688_FIRST_CONTACT] selected_sender_path=generic_sender")
        return await self._sender.send_message_for_url(
            telegram_id=telegram_id,
            username=username,
            supplier_url=product_url,
            request_text=instruction,
            planned_message=planned_message,
        )


def _retry_outcome_from_task(
    *,
    task: object,
    telegram_id: int,
    product_url: str,
    instruction: str,
    planned_message: str | None,
    status: str,
    last_error: str | None,
    send_result: PreparedSupplierMessageResult | None = None,
) -> NegotiationFirstMessageOutcome:
    return NegotiationFirstMessageOutcome(
        task_id=int(getattr(task, "task_id", 0) or 0),
        telegram_user_id=telegram_id,
        product_url=product_url,
        supplier_chat_url=(
            getattr(send_result, "supplier_chat_url", None)
            if send_result is not None
            else getattr(task, "supplier_chat_url", None)
        ),
        sent_message_ru=instruction,
        sent_message_zh=planned_message,
        status=status,
        last_error=last_error,
        message_strategy="retry_saved_first_contact",
        duration_seconds=getattr(send_result, "duration_seconds", None),
        user_data_dir=getattr(send_result, "user_data_dir", "") or "",
        profile_dir_lock_files=tuple(getattr(send_result, "profile_dir_lock_files", ()) or ()),
        matching_profile_process_count=int(getattr(send_result, "matching_profile_process_count", 0) or 0),
        browser_profile_busy=bool(getattr(send_result, "browser_profile_busy", False)),
        browser_start_reason=getattr(send_result, "browser_start_reason", None),
        primary_startup_error=getattr(send_result, "primary_startup_error", None),
        fallback_startup_error=getattr(send_result, "fallback_startup_error", None),
        cleanup_attempted=bool(getattr(send_result, "cleanup_attempted", False)),
        cleanup_killed_process_count=int(getattr(send_result, "cleanup_killed_process_count", 0) or 0),
        cleanup_killed_process_ids=tuple(getattr(send_result, "cleanup_killed_process_ids", ()) or ()),
    )


def _status_value(value: object) -> str:
    return str(getattr(value, "value", value) or "").strip()


def _task_status_from_send_result(
    result: PreparedSupplierMessageResult,
) -> tuple[NegotiationTaskStatus, str | None]:
    if result.sent:
        return NegotiationTaskStatus.SENT, None

    if result.status == "chat_opened" or result.browser_error == "chat_opened":
        return NegotiationTaskStatus.NEEDS_REVIEW, "chat_opened"

    if result.status == "manual_required":
        return (
            NegotiationTaskStatus.NEEDS_REVIEW,
            result.browser_error or result.manual_required_reason or "send not verified",
        )

    if result.blocked_reason:
        return NegotiationTaskStatus.NEEDS_REVIEW, result.blocked_reason

    if result.browser_error:
        return NegotiationTaskStatus.FAILED, result.browser_error

    return NegotiationTaskStatus.FAILED, "send failed"


def _planner_block_reason(plan: SupplierMessagePlan) -> str:
    if plan.message_strategy == "block_duplicate":
        return "planner_block_duplicate"
    if plan.message_strategy == "draft_only":
        return "planner_draft_only"
    if plan.message_strategy == "needs_human_review":
        return "planner_needs_human_review"
    return f"planner_{plan.message_strategy}"


def _log_planner_decision(plan: SupplierMessagePlan) -> None:
    logger.info("[SUPPLIER_MESSAGE_PLANNER] strategy=%s", plan.message_strategy)
    logger.info("[SUPPLIER_MESSAGE_PLANNER] split_count=%s", plan.split_count)
    logger.info("[SUPPLIER_MESSAGE_PLANNER] spam_risk=%s", plan.spam_risk)
    logger.info("[SUPPLIER_MESSAGE_PLANNER] duplicate_risk=%s", str(plan.duplicate_risk).lower())
    logger.info("[SUPPLIER_MESSAGE_PLANNER] send_allowed=%s", str(plan.send_allowed).lower())


def _log_duplicate_blocked(existing_task_id: int) -> None:
    logger.info("[NEGOTIATION_GUARD] duplicate_blocked=true")
    logger.info("[NEGOTIATION_GUARD] existing_task_id=%s", existing_task_id)
    logger.info("[NEGOTIATION_GUARD] new_task_created=false")


negotiation_first_message_service = NegotiationFirstMessageService()
