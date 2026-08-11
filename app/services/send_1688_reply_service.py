from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.browser.hello_1688 import send_1688_message_with_uc, send_saved_1688_chat_message_with_uc
from app.browser.profile_identity import resolve_browser_profile_identity
from app.db.repositories import (
    claim_approved_pending_1688_send,
    get_effective_negotiation_autonomy_mode,
    get_user_1688_session,
    get_pending_1688_reply_suggestion,
    mark_pending_1688_send_reconciliation_required,
    mark_pending_1688_reply_sent,
    release_pending_1688_send_claim,
)
from app.db.models import User1688AuthStatus
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.negotiation_send_policy import evaluate_1688_send_policy
from app.services.supplier_message_planner import parse_strict_1688_product_identity
from app.services.user_1688_session_service import is_production_uc_verified


@dataclass(frozen=True, slots=True)
class Send1688ReplyOutcome:
    task_id: int
    final_result: str
    task: Any | None = None
    pending: dict[str, Any] | None = None
    sent: bool = False
    message: str = ""
    error: str | None = None
    sent_at: str | None = None
    pending_reply_text: str = ""
    pending_reply_hash: str = ""
    inserted_text: str = ""
    composer_text_after_insert: str = ""
    send_clicked: bool = False
    send_verified_by: str = "none"
    outgoing_message_hash: str = ""
    outgoing_message_text: str = ""
    supplier_chat_url: str | None = None
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False


class UcSaved1688ReplySender:
    async def send_message(
        self,
        *,
        telegram_user_id: int,
        chat_url: str,
        message_text: str,
        requested_offer_id: str | None,
        pending_reply_hash: str,
        close_browser_after_send: bool = False,
    ) -> Any:
        return await send_saved_1688_chat_message_with_uc(
            chat_url=chat_url,
            user_id=telegram_user_id,
            message_text=message_text,
            requested_offer_id=requested_offer_id,
            pending_reply_hash=pending_reply_hash,
            close_after_send=close_browser_after_send,
        )

    async def send_initial_message(
        self,
        *,
        telegram_user_id: int,
        product_url: str,
        message_text: str,
    ) -> Any:
        return await send_1688_message_with_uc(
            url=product_url,
            user_id=telegram_user_id,
            message_text=message_text,
        )


class Send1688ReplyService:
    def __init__(
        self,
        *,
        pending_loader: Any | None = None,
        sender: Any | None = None,
        sent_marker: Any | None = None,
        auth_loader: Any | None = None,
        mode_loader: Any | None = None,
        send_claim: Any | None = None,
        claim_releaser: Any | None = None,
        reconciliation_marker: Any | None = None,
        profile_lock_acquirer: Any | None = None,
        profile_lock_wait_seconds: float = 1.0,
    ) -> None:
        self._pending_loader = pending_loader or get_pending_1688_reply_suggestion
        self._sender = sender or UcSaved1688ReplySender()
        self._sent_marker = sent_marker or mark_pending_1688_reply_sent
        self._auth_loader = auth_loader or get_user_1688_session
        self._mode_loader = mode_loader or get_effective_negotiation_autonomy_mode
        self._send_claim = send_claim or claim_approved_pending_1688_send
        self._claim_releaser = claim_releaser or release_pending_1688_send_claim
        self._reconciliation_marker = reconciliation_marker or mark_pending_1688_send_reconciliation_required
        self._profile_lock_acquirer = profile_lock_acquirer or acquire_1688_browser_profile_lock
        self._profile_lock_wait_seconds = max(0.0, float(profile_lock_wait_seconds))

    async def send_latest_pending_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        close_browser_after_send: bool = False,
        is_auto_send: bool = False,
        from_watch_auto_path: bool = False,
        approval_token: str | None = None,
        approval_revision: int | None = None,
        approval_draft_hash: str | None = None,
    ) -> Send1688ReplyOutcome:
        task, pending = await self._pending_loader(task_id=task_id, telegram_user_id=telegram_user_id)
        if task is None:
            return Send1688ReplyOutcome(task_id=task_id, final_result="task_not_found")

        if pending is None:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                final_result="no_pending_reply",
                error="No saved pending suggested reply exists.",
            )

        pending_reply_text = str(pending.get("suggested_reply_text") or "")
        pending_reply_hash = _message_hash(pending_reply_text)
        if not pending_reply_text:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="empty_pending_reply",
                error="Saved suggested reply is empty.",
                pending_reply_hash=pending_reply_hash,
            )
        if pending.get("sent") is True:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="already_sent",
                error="Latest saved suggested reply is already marked sent.",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
                sent_at=str(pending.get("sent_at") or "") or None,
                outgoing_message_hash=str(pending.get("outgoing_message_hash") or ""),
                outgoing_message_text=str(pending.get("outgoing_message_text") or ""),
            )

        draft_kind = str(pending.get("draft_kind") or "reply").strip() or "reply"
        supplier_chat_url = str(getattr(task, "supplier_chat_url", None) or "").strip()
        product_url = str(pending.get("target_url") or "")
        if draft_kind == "initial_contact":
            approved_identity = parse_strict_1688_product_identity(product_url)
            task_product_url = str(
                getattr(task, "product_url", None) or getattr(task, "supplier_url", None) or ""
            )
            task_identity = parse_strict_1688_product_identity(task_product_url)
            if (
                approved_identity is None
                or task_identity is None
                or approved_identity.offer_id != task_identity.offer_id
                or approved_identity.normalized_url != task_identity.normalized_url
            ):
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="chat_open_failed",
                    error="initial_target_invalid_or_mismatched",
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                )
            product_url = approved_identity.normalized_url
        if draft_kind != "initial_contact" and not supplier_chat_url:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="chat_open_failed",
                error="supplier_chat_url_missing",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )

        auth_session = await self._auth_loader(telegram_user_id)
        # CONNECTED proves the reusable Buyer Workspace auth/profile state. It
        # is not evidence that a supplier chat for this offer can be opened;
        # that capability is established later by the strict browser target.
        buyer_workspace_connected = (
            str(getattr(auth_session, "auth_status", "") or "") == User1688AuthStatus.CONNECTED.value
        )
        if resolve_browser_profile_identity(telegram_user_id).commercial:
            buyer_workspace_connected = bool(
                buyer_workspace_connected and is_production_uc_verified(auth_session)
            )
        if not buyer_workspace_connected:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="login_required",
                error="auth_not_connected",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )
        mode_resolution = await self._mode_loader(
            telegram_user_id=telegram_user_id,
            task_id=task_id,
        )
        policy = evaluate_1688_send_policy(
            user_default_mode=getattr(mode_resolution, "mode", "manual"),
            task_override_mode=None,
            is_auto_send=is_auto_send,
        )
        if is_auto_send or not policy.approval_required:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result=policy.status,
                error=policy.reason,
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )
        expected_revision = int(approval_revision or 0)
        expected_hash = str(approval_draft_hash or "").strip()
        if not approval_token or expected_revision <= 0 or not expected_hash:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="approval_required",
                error="current_draft_approval_required",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )
        pending_revision = int(pending.get("draft_revision") or 0)
        stored_pending_hash = str(
            pending.get("draft_hash") or getattr(task, "pending_draft_hash", None) or ""
        ).strip()
        if (
            expected_revision != pending_revision
            or expected_hash != pending_reply_hash
            or (stored_pending_hash and stored_pending_hash != pending_reply_hash)
        ):
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="approval_stale_or_consumed",
                error="approval_exact_draft_mismatch",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )

        profile_lock = None
        if draft_kind != "initial_contact":
            profile_lock = await self._profile_lock_acquirer(
                telegram_user_id=telegram_user_id,
                wait_seconds=self._profile_lock_wait_seconds,
            )
            if not profile_lock.acquired:
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="browser_profile_busy",
                    error="profile_lock_busy",
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                    supplier_chat_url=supplier_chat_url,
                    user_data_dir=profile_lock.profile_key,
                    browser_profile_busy=True,
                )

        claim = None
        try:
            claim = await self._send_claim(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                draft_revision=expected_revision,
                draft_hash=expected_hash,
                approval_token=approval_token,
            )
            if claim is None:
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="approval_stale_or_consumed",
                    error="approval_draft_changed_or_claimed",
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                )
            if draft_kind == "initial_contact":
                initial_sender = getattr(self._sender, "send_initial_message", None)
                if not callable(initial_sender):
                    await self._claim_releaser(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                        claim_token=claim.claim_token,
                    )
                    return Send1688ReplyOutcome(
                        task_id=task_id,
                        task=task,
                        pending=pending,
                        final_result="blocked_policy_error",
                        error="initial_sender_not_available",
                        pending_reply_text=pending_reply_text,
                        pending_reply_hash=pending_reply_hash,
                    )
                send_result = await initial_sender(
                    telegram_user_id=telegram_user_id,
                    product_url=product_url,
                    message_text=pending_reply_text,
                )
            else:
                send_result = await self._sender.send_message(
                    telegram_user_id=telegram_user_id,
                    chat_url=supplier_chat_url,
                    message_text=pending_reply_text,
                    requested_offer_id=_offer_id_for_task(task),
                    pending_reply_hash=pending_reply_hash,
                    close_browser_after_send=close_browser_after_send,
                )
            send_error = _send_error_key(send_result)
            if not (bool(getattr(send_result, "success", False)) and bool(getattr(send_result, "message_sent", False))):
                ambiguous = _send_result_is_ambiguous(send_result, send_error=send_error)
                if ambiguous:
                    await self._reconciliation_marker(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                        claim_token=claim.claim_token,
                    )
                else:
                    await self._claim_releaser(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                        claim_token=claim.claim_token,
                    )
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="send_reconciliation_required" if ambiguous else send_error,
                    error=str(getattr(send_result, "error", None) or send_error),
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                    inserted_text=str(getattr(send_result, "inserted_text", "") or ""),
                    composer_text_after_insert=str(getattr(send_result, "composer_text_after_insert", "") or ""),
                    send_clicked=bool(getattr(send_result, "send_clicked", False)),
                    send_verified_by=str(getattr(send_result, "send_verified_by", "") or "none"),
                    supplier_chat_url=getattr(send_result, "supplier_chat_url", None) or supplier_chat_url,
                    user_data_dir=str(getattr(send_result, "user_data_dir", "") or ""),
                    profile_dir_lock_files=tuple(getattr(send_result, "profile_dir_lock_files", ()) or ()),
                    matching_profile_process_count=int(getattr(send_result, "matching_profile_process_count", 0) or 0),
                    browser_profile_busy=bool(getattr(send_result, "browser_profile_busy", False)),
                )

            sent_at = datetime.now(timezone.utc)
            outgoing_text = str(getattr(send_result, "outgoing_message_text", "") or "")
            reported_outgoing_hash = str(getattr(send_result, "outgoing_message_hash", "") or "").strip()
            exact_outgoing_hash = _message_hash(outgoing_text)
            if (
                outgoing_text != pending_reply_text
                or (reported_outgoing_hash and reported_outgoing_hash != exact_outgoing_hash)
            ):
                await self._reconciliation_marker(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    claim_token=claim.claim_token,
                )
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="send_reconciliation_required",
                    error="outgoing_text_mismatch",
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                    outgoing_message_text=outgoing_text,
                )
            outgoing_hash = exact_outgoing_hash
            marked = await self._sent_marker(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                outgoing_message_hash=outgoing_hash,
                outgoing_message_text=outgoing_text,
                claim_token=claim.claim_token,
                supplier_chat_url=getattr(send_result, "supplier_chat_url", None),
                sent_at=sent_at,
            )
            if marked is None:
                await self._reconciliation_marker(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    claim_token=claim.claim_token,
                )
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result="sent_state_update_failed",
                    sent=True,
                    message=pending_reply_text,
                    error="pending_reply_state_update_failed",
                    pending_reply_text=pending_reply_text,
                    pending_reply_hash=pending_reply_hash,
                    outgoing_message_hash=outgoing_hash,
                    outgoing_message_text=outgoing_text,
                    supplier_chat_url=getattr(send_result, "supplier_chat_url", None) or supplier_chat_url,
                )

            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=marked,
                final_result="sent",
                sent=True,
                message=pending_reply_text,
                sent_at=str(marked.get("sent_at") or sent_at.isoformat()),
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
                inserted_text=str(getattr(send_result, "inserted_text", "") or ""),
                composer_text_after_insert=str(getattr(send_result, "composer_text_after_insert", "") or ""),
                send_clicked=bool(getattr(send_result, "send_clicked", False)),
                send_verified_by=str(getattr(send_result, "send_verified_by", "") or "none"),
                outgoing_message_hash=outgoing_hash,
                outgoing_message_text=outgoing_text,
                supplier_chat_url=getattr(send_result, "supplier_chat_url", None) or supplier_chat_url,
            )
        except asyncio.CancelledError:
            if claim is not None:
                await asyncio.shield(
                    self._reconciliation_marker(
                        task_id=task_id,
                        telegram_user_id=telegram_user_id,
                        claim_token=claim.claim_token,
                    )
                )
            raise
        except Exception:
            if claim is not None:
                await self._reconciliation_marker(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    claim_token=claim.claim_token,
                )
            raise
        finally:
            if profile_lock is not None:
                profile_lock.release()


def _send_error_key(send_result: Any) -> str:
    raw_error = str(getattr(send_result, "error", None) or getattr(send_result, "final_result", None) or "").strip()
    error = raw_error.casefold()
    if bool(getattr(send_result, "browser_profile_busy", False)) or error == "browser_profile_busy":
        return "browser_profile_busy"
    if bool(getattr(send_result, "needs_auth", False)) or "login" in error or "captcha" in error:
        return "login_required"
    if error in {
        "chat_open_failed",
        "chat_open_timeout",
        "supplier_chat_url_missing",
        "wrong_product_tab",
        "window_closed",
    }:
        return "chat_open_failed"
    if error in {"input_not_found", "input_insert_timeout", "message_insert_failed", "chat_input_not_found"}:
        return "input_not_found"
    if error in {"send_verify_timeout", "sent_text_mismatch", "send_click_ignored", "send_not_verified"}:
        return "verification_failed"
    if error in {
        "chat_not_ready",
        "chat_not_loaded_retry_later",
    }:
        return "chat_not_loaded_retry_later"
    if error in {
        "send_button_not_found",
        "send_failed",
        "automation_timeout",
        "browser_version_mismatch",
    }:
        return "send_failed"
    return raw_error or "send_failed"


def _message_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _send_result_is_ambiguous(send_result: Any, *, send_error: str) -> bool:
    if bool(getattr(send_result, "message_sent", False)):
        return True
    if bool(getattr(send_result, "send_clicked", False)):
        return True
    return send_error in {"verification_failed"}


def _offer_id_for_task(task: Any) -> str | None:
    for attr in ("offer_id", "product_url", "supplier_url", "supplier_chat_url"):
        value = str(getattr(task, attr, "") or "")
        match = re.search(r"(?:offerId|offer_id|offer)/(\d+)|(?:offerId|offer_id)=([0-9]+)|/offer/([0-9]+)", value)
        if match:
            return next((group for group in match.groups() if group), None)
    return None


send_1688_reply_service = Send1688ReplyService()
