from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.browser.hello_1688 import send_saved_1688_chat_message_with_uc
from app.db.repositories import (
    get_pending_1688_reply_suggestion,
    mark_pending_1688_reply_sent,
)
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.send_1688_guard_service import (
    SEND_1688_AUTO_DISABLED_BEFORE_SEND,
    check_1688_send_allowed_before_send,
)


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


class Send1688ReplyService:
    def __init__(
        self,
        *,
        pending_loader: Any | None = None,
        sender: Any | None = None,
        sent_marker: Any | None = None,
        before_send_guard: Any | None = None,
        profile_lock_wait_seconds: float = 1.0,
    ) -> None:
        self._pending_loader = pending_loader or get_pending_1688_reply_suggestion
        self._sender = sender or UcSaved1688ReplySender()
        self._sent_marker = sent_marker or mark_pending_1688_reply_sent
        self._before_send_guard = before_send_guard or check_1688_send_allowed_before_send
        self._profile_lock_wait_seconds = max(0.0, float(profile_lock_wait_seconds))

    async def send_latest_pending_reply(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
        close_browser_after_send: bool = False,
        is_auto_send: bool = False,
        from_watch_auto_path: bool = False,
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

        pending_reply_text = str(pending.get("suggested_reply_text") or "").strip()
        pending_reply_hash = _pending_reply_hash(pending, pending_reply_text)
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

        supplier_chat_url = str(getattr(task, "supplier_chat_url", None) or "").strip()
        if not supplier_chat_url:
            return Send1688ReplyOutcome(
                task_id=task_id,
                task=task,
                pending=pending,
                final_result="chat_open_failed",
                error="supplier_chat_url_missing",
                pending_reply_text=pending_reply_text,
                pending_reply_hash=pending_reply_hash,
            )

        profile_lock = await acquire_1688_browser_profile_lock(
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

        try:
            if is_auto_send:
                before_send_decision = await self._before_send_guard(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    is_auto_send=True,
                    from_watch_auto_path=from_watch_auto_path,
                )
                if not bool(getattr(before_send_decision, "allowed", False)):
                    guard_status = str(
                        getattr(before_send_decision, "status", "") or SEND_1688_AUTO_DISABLED_BEFORE_SEND
                    )
                    guard_reason = str(getattr(before_send_decision, "reason", "") or guard_status)
                    return Send1688ReplyOutcome(
                        task_id=task_id,
                        task=task,
                        pending=pending,
                        final_result=guard_status,
                        error=guard_reason,
                        pending_reply_text=pending_reply_text,
                        pending_reply_hash=pending_reply_hash,
                        supplier_chat_url=supplier_chat_url,
                    )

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
                return Send1688ReplyOutcome(
                    task_id=task_id,
                    task=task,
                    pending=pending,
                    final_result=send_error,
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
            outgoing_text = str(getattr(send_result, "outgoing_message_text", "") or "").strip() or pending_reply_text
            outgoing_hash = (
                str(getattr(send_result, "outgoing_message_hash", "") or "").strip()
                or _message_hash(outgoing_text)
            )
            marked = await self._sent_marker(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                outgoing_message_hash=outgoing_hash,
                outgoing_message_text=outgoing_text,
                sent_at=sent_at,
            )
            if marked is None:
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
        finally:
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


def _pending_reply_hash(pending: dict[str, Any], pending_reply_text: str) -> str:
    existing = str(pending.get("pending_reply_hash") or pending.get("suggested_reply_hash") or "").strip()
    return existing or _message_hash(pending_reply_text)


def _message_hash(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _offer_id_for_task(task: Any) -> str | None:
    for attr in ("offer_id", "product_url", "supplier_url", "supplier_chat_url"):
        value = str(getattr(task, attr, "") or "")
        match = re.search(r"(?:offerId|offer_id|offer)/(\d+)|(?:offerId|offer_id)=([0-9]+)|/offer/([0-9]+)", value)
        if match:
            return next((group for group in match.groups() if group), None)
    return None


send_1688_reply_service = Send1688ReplyService()
