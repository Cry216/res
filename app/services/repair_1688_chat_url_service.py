from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from app.browser.hello_1688 import Hello1688Result, SessionNotCreatedException, send_1688_message_with_uc
from app.db.repositories import get_negotiation_task, update_negotiation_task
from app.services.check_1688_reply_service import _is_strict_air_1688_chat_url, _offer_id_for_task
from app.services.security.sanitizer import sanitize_error

logger = logging.getLogger(__name__)

REPAIR_CHAT_URL_AUDIT_PATH = Path("data/diagnostics/1688_repair_chat_url_audit.json")

FINAL_REPAIRED = "repaired"
FINAL_ALREADY_VALID = "already_valid"
FINAL_TASK_NOT_FOUND = "task_not_found"
FINAL_PRODUCT_URL_MISSING = "product_url_missing"
FINAL_CHAT_OPEN_FAILED = "chat_open_failed"
FINAL_BROWSER_START_FAILED = "browser_start_failed"
FINAL_BROWSER_PROFILE_BUSY = "browser_profile_busy"
FINAL_CHAT_URL_INVALID = "opened_chat_url_invalid"
FINAL_WRONG_OFFER_ID = "wrong_offer_id"
FINAL_SAVE_FAILED = "save_failed"

REPAIR_BROWSER_OPEN_TIMEOUT_SECONDS = 100.0


class RepairChatUrlAuditWriter(Protocol):
    def __call__(self, payload: dict[str, Any]) -> None:
        ...


class RepairChatUrlSaver(Protocol):
    async def __call__(self, *, task_id: int, supplier_chat_url: str) -> bool:
        ...


class RepairChatUrlBrowser(Protocol):
    async def open_supplier_chat(self, **kwargs: Any) -> Hello1688Result:
        ...


class UcRepairChatUrlBrowser:
    async def open_supplier_chat(self, **kwargs: Any) -> Hello1688Result:
        product_url = _raw_text(kwargs.get("product_url")) or ""
        telegram_user_id = int(kwargs.get("telegram_user_id") or 0)
        # allow_unverified_chat_send=False exits after chat open, before composer or send handling.
        try:
            return await asyncio.wait_for(
                send_1688_message_with_uc(
                    url=product_url,
                    user_id=telegram_user_id,
                    message_text="",
                    allow_unverified_chat_send=False,
                ),
                timeout=REPAIR_BROWSER_OPEN_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return Hello1688Result(
                success=False,
                message_sent=False,
                error="browser_start_timeout",
                browser_left_open=False,
            )


@dataclass(frozen=True, slots=True)
class Repair1688ChatUrlOutcome:
    task_id: int
    final_result: str
    task: Any | None = None
    offer_id: str | None = None
    product_url: str | None = None
    previous_supplier_chat_url: str | None = None
    previous_url_type: str = "missing"
    repaired_supplier_chat_url: str | None = None
    strict_chat_url_valid: bool = False
    saved_to_db: bool = False
    product_opened: bool = False
    chat_button_found: bool = False
    chat_opened: bool = False
    cleanup_attempted: bool = False
    cleanup_success: bool | None = None
    reason: str | None = None
    error: str | None = None
    audit_path: str = str(REPAIR_CHAT_URL_AUDIT_PATH)
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False


class Repair1688ChatUrlService:
    def __init__(
        self,
        *,
        browser_controller: RepairChatUrlBrowser | None = None,
        chat_url_saver: RepairChatUrlSaver | None = None,
        audit_writer: RepairChatUrlAuditWriter | None = None,
    ) -> None:
        self._browser = browser_controller or UcRepairChatUrlBrowser()
        self._chat_url_saver = chat_url_saver or _save_task_supplier_chat_url
        self._audit_writer = audit_writer or write_repair_chat_url_audit

    async def repair_chat_url(
        self,
        *,
        task_id: int,
        telegram_user_id: int,
    ) -> Repair1688ChatUrlOutcome:
        checked_at = datetime.now(timezone.utc)
        audit = _base_audit(task_id=task_id, checked_at=checked_at)
        task = await get_negotiation_task(task_id=task_id)
        if task is None:
            audit["final_result"] = FINAL_TASK_NOT_FOUND
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(task_id=task_id, final_result=FINAL_TASK_NOT_FOUND)

        if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
            audit["final_result"] = FINAL_TASK_NOT_FOUND
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(task_id=task_id, final_result=FINAL_TASK_NOT_FOUND, task=task)

        offer_id = _offer_id_for_task(task)
        product_url = _raw_text(getattr(task, "product_url", None)) or _raw_text(getattr(task, "supplier_url", None))
        previous_supplier_chat_url = _raw_text(getattr(task, "supplier_chat_url", None))
        previous_url_type = _supplier_chat_url_type(previous_supplier_chat_url, offer_id=offer_id)
        audit.update(
            {
                "offer_id": offer_id,
                "product_url": product_url,
                "previous_supplier_chat_url": previous_supplier_chat_url,
                "previous_url_type": previous_url_type,
            }
        )

        if previous_url_type == "valid_air_chat_url":
            audit.update(
                {
                    "strict_chat_url_valid": True,
                    "final_result": FINAL_ALREADY_VALID,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_ALREADY_VALID,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                strict_chat_url_valid=True,
            )

        if not product_url:
            audit.update(
                {
                    "final_result": FINAL_PRODUCT_URL_MISSING,
                    "reason": FINAL_PRODUCT_URL_MISSING,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_PRODUCT_URL_MISSING,
                task=task,
                offer_id=offer_id,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                reason=FINAL_PRODUCT_URL_MISSING,
                error=FINAL_PRODUCT_URL_MISSING,
            )

        browser_result: Hello1688Result | None = None
        try:
            browser_result = await self._browser.open_supplier_chat(
                telegram_user_id=telegram_user_id,
                product_url=product_url,
                offer_id=offer_id,
                task_id=task_id,
            )
        except SessionNotCreatedException as exc:
            reason = exc.__class__.__name__
            logger.warning("repair_1688_chat_url_browser_start_failed task_id=%s reason=%s", task_id, reason)
            audit.update(
                {
                    "product_opened": False,
                    "chat_button_found": False,
                    "chat_opened": False,
                    "saved_to_db": False,
                    "cleanup_attempted": True,
                    "cleanup_success": True,
                    "final_result": FINAL_BROWSER_START_FAILED,
                    "reason": reason,
                    "error": reason,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_BROWSER_START_FAILED,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                product_opened=False,
                chat_button_found=False,
                chat_opened=False,
                cleanup_attempted=True,
                cleanup_success=True,
                reason=reason,
                error=reason,
            )
        except Exception as exc:
            error = sanitize_error(exc) or exc.__class__.__name__
            logger.warning("repair_1688_chat_url_browser_failed task_id=%s error=%s", task_id, error)
            if _is_browser_start_failure(error):
                cleanup_success = _cleanup_success_for_browser_start_failure(error)
                audit.update(
                    {
                        "product_opened": False,
                        "chat_button_found": False,
                        "chat_opened": False,
                        "saved_to_db": False,
                        "cleanup_attempted": True,
                        "cleanup_success": cleanup_success,
                        "final_result": FINAL_BROWSER_START_FAILED,
                        "reason": "SessionNotCreatedException" if error == "SessionNotCreatedException" else error,
                        "error": error,
                    }
                )
                self._write_audit(audit)
                return Repair1688ChatUrlOutcome(
                    task_id=task_id,
                    final_result=FINAL_BROWSER_START_FAILED,
                    task=task,
                    offer_id=offer_id,
                    product_url=product_url,
                    previous_supplier_chat_url=previous_supplier_chat_url,
                    previous_url_type=previous_url_type,
                    product_opened=False,
                    chat_button_found=False,
                    chat_opened=False,
                    cleanup_attempted=True,
                    cleanup_success=cleanup_success,
                    reason=audit["reason"],
                    error=error,
                )
            audit.update(
                {
                    "product_opened": False,
                    "final_result": FINAL_CHAT_OPEN_FAILED,
                    "reason": error,
                    "error": error,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_CHAT_OPEN_FAILED,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                product_opened=False,
                reason=error,
                error=error,
            )

        repaired_supplier_chat_url = _raw_text(getattr(browser_result, "supplier_chat_url", None))
        strict_chat_url_valid = _is_strict_air_1688_chat_url(repaired_supplier_chat_url, offer_id=offer_id)
        chat_button_found = _chat_button_found(browser_result, repaired_supplier_chat_url=repaired_supplier_chat_url)
        chat_opened = bool(getattr(browser_result, "success", False) and strict_chat_url_valid)
        product_opened = _product_opened_from_browser_result(browser_result, chat_opened=chat_opened)
        startup_failure_reason = _browser_start_failure_reason(browser_result)
        audit.update(
            {
                "product_opened": product_opened,
                "chat_button_found": chat_button_found,
                "chat_opened": chat_opened,
                "repaired_supplier_chat_url": repaired_supplier_chat_url,
                "strict_chat_url_valid": strict_chat_url_valid,
            }
        )
        if startup_failure_reason:
            cleanup_success = _cleanup_success_for_browser_start_failure(startup_failure_reason)
            audit.update(
                {
                    "product_opened": False,
                    "chat_button_found": False,
                    "chat_opened": False,
                    "saved_to_db": False,
                    "cleanup_attempted": True,
                    "cleanup_success": cleanup_success,
                    "final_result": FINAL_BROWSER_START_FAILED,
                    "reason": startup_failure_reason,
                    "error": startup_failure_reason,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_BROWSER_START_FAILED,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                repaired_supplier_chat_url=repaired_supplier_chat_url,
                strict_chat_url_valid=False,
                product_opened=False,
                chat_button_found=False,
                chat_opened=False,
                cleanup_attempted=True,
                cleanup_success=cleanup_success,
                reason=startup_failure_reason,
                error=startup_failure_reason,
            )

        if _browser_profile_busy_result(browser_result):
            profile_lock_files = tuple(getattr(browser_result, "profile_dir_lock_files", ()) or ())
            matching_process_count = int(getattr(browser_result, "matching_profile_process_count", 0) or 0)
            user_data_dir = str(getattr(browser_result, "user_data_dir", "") or "")
            audit.update(
                {
                    "product_opened": False,
                    "chat_button_found": False,
                    "chat_opened": False,
                    "saved_to_db": False,
                    "cleanup_attempted": False,
                    "cleanup_success": None,
                    "user_data_dir": user_data_dir,
                    "profile_dir_lock_files": list(profile_lock_files),
                    "matching_profile_process_count": matching_process_count,
                    "browser_profile_busy": True,
                    "final_result": FINAL_BROWSER_PROFILE_BUSY,
                    "reason": "profile_already_open",
                    "error": FINAL_BROWSER_PROFILE_BUSY,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_BROWSER_PROFILE_BUSY,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                repaired_supplier_chat_url=repaired_supplier_chat_url,
                strict_chat_url_valid=False,
                product_opened=False,
                chat_button_found=False,
                chat_opened=False,
                cleanup_attempted=False,
                cleanup_success=None,
                reason="profile_already_open",
                error=FINAL_BROWSER_PROFILE_BUSY,
                user_data_dir=user_data_dir,
                profile_dir_lock_files=profile_lock_files,
                matching_profile_process_count=matching_process_count,
                browser_profile_busy=True,
            )

        if not getattr(browser_result, "success", False):
            final_result = (
                FINAL_WRONG_OFFER_ID
                if _looks_like_wrong_offer_chat_url(repaired_supplier_chat_url, offer_id=offer_id)
                else (sanitize_error(getattr(browser_result, "error", None)) or FINAL_CHAT_OPEN_FAILED)
            )
            audit.update(
                {
                    "final_result": final_result,
                    "reason": getattr(browser_result, "error", None) or final_result,
                    "error": getattr(browser_result, "error", None) or final_result,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=final_result,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                repaired_supplier_chat_url=repaired_supplier_chat_url,
                strict_chat_url_valid=strict_chat_url_valid,
                product_opened=product_opened,
                chat_button_found=chat_button_found,
                chat_opened=False,
                reason=getattr(browser_result, "error", None) or final_result,
                error=getattr(browser_result, "error", None) or final_result,
            )

        if not strict_chat_url_valid:
            final_result = (
                FINAL_WRONG_OFFER_ID
                if _looks_like_wrong_offer_chat_url(repaired_supplier_chat_url, offer_id=offer_id)
                else FINAL_CHAT_URL_INVALID
            )
            audit.update(
                {
                    "final_result": final_result,
                    "reason": getattr(browser_result, "error", None) or final_result,
                    "error": getattr(browser_result, "error", None) or final_result,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=final_result,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                repaired_supplier_chat_url=repaired_supplier_chat_url,
                strict_chat_url_valid=False,
                product_opened=product_opened,
                chat_button_found=chat_button_found,
                chat_opened=False,
                reason=getattr(browser_result, "error", None) or final_result,
                error=getattr(browser_result, "error", None) or final_result,
            )

        try:
            saved_to_db = await self._chat_url_saver(
                task_id=task_id,
                supplier_chat_url=repaired_supplier_chat_url or "",
            )
        except Exception as exc:
            error = sanitize_error(exc) or exc.__class__.__name__
            logger.warning("repair_1688_chat_url_save_failed task_id=%s error=%s", task_id, error)
            audit.update(
                {
                    "final_result": FINAL_SAVE_FAILED,
                    "reason": error,
                    "error": error,
                }
            )
            self._write_audit(audit)
            return Repair1688ChatUrlOutcome(
                task_id=task_id,
                final_result=FINAL_SAVE_FAILED,
                task=task,
                offer_id=offer_id,
                product_url=product_url,
                previous_supplier_chat_url=previous_supplier_chat_url,
                previous_url_type=previous_url_type,
                repaired_supplier_chat_url=repaired_supplier_chat_url,
                strict_chat_url_valid=True,
                product_opened=product_opened,
                chat_button_found=chat_button_found,
                chat_opened=True,
                reason=error,
                error=error,
            )

        audit.update(
            {
                "saved_to_db": bool(saved_to_db),
                "final_result": FINAL_REPAIRED if saved_to_db else FINAL_SAVE_FAILED,
            }
        )
        self._write_audit(audit)
        return Repair1688ChatUrlOutcome(
            task_id=task_id,
            final_result=FINAL_REPAIRED if saved_to_db else FINAL_SAVE_FAILED,
            task=task,
            offer_id=offer_id,
            product_url=product_url,
            previous_supplier_chat_url=previous_supplier_chat_url,
            previous_url_type=previous_url_type,
            repaired_supplier_chat_url=repaired_supplier_chat_url,
            strict_chat_url_valid=True,
            saved_to_db=bool(saved_to_db),
            product_opened=product_opened,
            chat_button_found=chat_button_found,
            chat_opened=True,
            reason=None if saved_to_db else FINAL_SAVE_FAILED,
            error=None if saved_to_db else FINAL_SAVE_FAILED,
        )

    def _write_audit(self, payload: dict[str, Any]) -> None:
        try:
            self._audit_writer(payload)
        except Exception:
            logger.warning("repair_1688_chat_url_audit_write_failed", exc_info=True)


async def _save_task_supplier_chat_url(*, task_id: int, supplier_chat_url: str) -> bool:
    await update_negotiation_task(task_id=task_id, supplier_chat_url=supplier_chat_url)
    return True


def _base_audit(*, task_id: int, checked_at: datetime) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "checked_at": checked_at.isoformat(),
        "offer_id": None,
        "product_url": None,
        "previous_supplier_chat_url": None,
        "previous_url_type": "missing",
        "product_opened": False,
        "chat_button_found": False,
        "chat_opened": False,
        "repaired_supplier_chat_url": None,
        "strict_chat_url_valid": False,
        "saved_to_db": False,
        "no_message_sent": True,
        "cleanup_attempted": False,
        "cleanup_success": None,
        "user_data_dir": "",
        "profile_dir_lock_files": [],
        "matching_profile_process_count": 0,
        "browser_profile_busy": False,
        "final_result": "",
        "reason": None,
        "error": None,
    }


def _supplier_chat_url_type(raw_url: str | None, *, offer_id: str | None) -> str:
    if not raw_url:
        return "missing"
    if _is_strict_air_1688_chat_url(raw_url, offer_id=offer_id):
        return "valid_air_chat_url"
    if _looks_like_product_url(raw_url):
        return "product_url"
    if _looks_like_wrong_offer_chat_url(raw_url, offer_id=offer_id):
        return "wrong_offer_id"
    return "invalid_chat_url"


def _looks_like_product_url(raw_url: str | None) -> bool:
    if not raw_url:
        return False
    parsed = urlparse(raw_url)
    lowered = raw_url.casefold()
    return (parsed.hostname or "").casefold() == "detail.1688.com" or "/offer/" in lowered


def _looks_like_wrong_offer_chat_url(raw_url: str | None, *, offer_id: str | None) -> bool:
    if not raw_url or not offer_id:
        return False
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold()
    if host != "air.1688.com":
        return False
    if "def_cbu_web_im" not in path and "def_cbu_web_im_core" not in path:
        return False
    return str(offer_id) not in raw_url


def _chat_button_found(
    browser_result: Hello1688Result,
    *,
    repaired_supplier_chat_url: str | None,
) -> bool:
    if getattr(browser_result, "success", False):
        return True
    error = str(getattr(browser_result, "error", "") or "")
    if error in {"help_button_not_found", "chat_button_not_found", "product_not_usable", "login_required"}:
        return False
    return bool(repaired_supplier_chat_url)


def _browser_start_failure_reason(browser_result: Hello1688Result) -> str | None:
    error = str(getattr(browser_result, "error", "") or "")
    if error == "SessionNotCreatedException":
        return "SessionNotCreatedException"
    if _is_browser_start_failure(error):
        return error
    return None


def _browser_profile_busy_result(browser_result: Hello1688Result) -> bool:
    return str(getattr(browser_result, "error", "") or "") == FINAL_BROWSER_PROFILE_BUSY or bool(
        getattr(browser_result, "browser_profile_busy", False)
    )


def _is_browser_start_failure(error: str | None) -> bool:
    value = str(error or "")
    return value in {
        "SessionNotCreatedException",
        "browser_start_timeout",
        "browser_version_mismatch",
    }


def _cleanup_success_for_browser_start_failure(reason: str | None) -> bool:
    return str(reason or "") != "browser_start_timeout"


def _product_opened_from_browser_result(browser_result: Hello1688Result, *, chat_opened: bool) -> bool:
    explicit = getattr(browser_result, "product_opened", None)
    if explicit is not None:
        return bool(explicit)
    if chat_opened:
        return True
    error = str(getattr(browser_result, "error", "") or "")
    return error in {
        "help_button_not_found",
        "chat_button_not_found",
        "chat_open_failed",
        "manual_action_required",
        "wrong_help_click",
    }


def _raw_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def write_repair_chat_url_audit(payload: dict[str, Any]) -> None:
    REPAIR_CHAT_URL_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPAIR_CHAT_URL_AUDIT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )


repair_1688_chat_url_service = Repair1688ChatUrlService()
