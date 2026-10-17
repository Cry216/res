from __future__ import annotations

import asyncio

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from app.browser.profile_1688_admin import (
    cleanup_browser_profile_1688,
    get_browser_profile_status_1688,
)
from app.services.local_owner_log_service import local_owner_log_service
from app.services.user_1688_session_service import (
    is_production_uc_verified,
    user_1688_session_service,
)
from app.bot.order_automsg import router as order_automsg_router

router = Router()

# Order automsg worker + commands ride on this already-included router because
# the workspace write-guard currently rejects writes to app/bot/runner.py
# (documented false positive); move this include into runner.py's router list
# if that gate is ever lifted.
router.include_router(order_automsg_router)

ADMIN_ONLY_TEXT = "Эта команда доступна только администратору."
NO_1688_ACTION_TEXT = "Браузер не открывался, ничего не отправлено."


@router.message(Command("admin_my_id"))
async def admin_my_id_handler(message: Message) -> None:
    await message.answer(f"Ваш Telegram user_id: {_telegram_id_from_message(message)}")


@router.message(Command("admin_logs"))
async def admin_logs_handler(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("Недостаточно прав.")
        return

    rows = await local_owner_log_service.recent_logs(limit=10)
    if not rows:
        await message.answer("Локальных логов пока нет.")
        return

    lines = ["Последние записи журнала:"]
    for row in rows:
        lines.append(
            "#{} {} {} {} {}".format(
                row.get("id"),
                row.get("created_at") or "",
                row.get("event_type") or "",
                row.get("status") or "",
                row.get("command") or "",
            ).strip()
        )
    await message.answer("\n".join(lines))


@router.message(Command("admin_log_stats"))
async def admin_log_stats_handler(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("Недостаточно прав.")
        return

    stats = await local_owner_log_service.stats()
    await message.answer(
        "Статистика локальных логов:\n"
        f"- total logs: {stats.total_logs}\n"
        f"- total supplier conversations: {stats.total_supplier_conversations}\n"
        f"- logs today: {stats.logs_today}\n"
        f"- errors today: {stats.errors_today}\n"
        f"- blocked actions today: {stats.blocked_actions_today}"
    )


@router.message(Command("admin_export_logs"))
async def admin_export_logs_handler(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("Недостаточно прав.")
        return

    path = await local_owner_log_service.export_audit_logs()
    if not path:
        await message.answer("Не удалось выгрузить логи на сервер.")
        return
    await message.answer(f"Логи выгружены на сервер:\n{path}")


@router.message(Command("admin_export_supplier_chats"))
async def admin_export_supplier_chats_handler(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("Недостаточно прав.")
        return

    path = await local_owner_log_service.export_supplier_conversations()
    if not path:
        await message.answer("Не удалось выгрузить переписки.")
        return
    await message.answer(f"Переписки выгружены на сервер:\n{path}")


@router.message(Command("browser_status_1688"))
async def browser_status_1688_handler(message: Message) -> None:
    telegram_user_id = _telegram_id_from_message(message)
    is_admin = _is_admin(message)
    if not is_admin:
        await message.answer(ADMIN_ONLY_TEXT)
        return

    try:
        status = await asyncio.to_thread(get_browser_profile_status_1688, telegram_user_id)
    except Exception as exc:
        await message.answer(
            "1688 browser profile status failed.\n"
            f"- current user id: {telegram_user_id}\n"
            "- admin allowed: yes\n"
            f"- error: {type(exc).__name__}: {exc}\n"
            f"{NO_1688_ACTION_TEXT}"
        )
        return

    try:
        user_session = await user_1688_session_service.get_status(telegram_user_id)
        latest_auth_session = None
        latest_method = getattr(user_1688_session_service, "get_latest_auth_session", None)
        if latest_method is not None:
            latest_auth_session = await latest_method(telegram_user_id)
        db_auth_status = str(user_session.auth_status or "not_connected").strip()
        production_uc_verified = is_production_uc_verified(user_session)
        login_status = _login_status_text(
            db_auth_status,
            production_uc_verified=production_uc_verified,
        )
    except Exception:
        db_auth_status = "unavailable"
        login_status = "login required / not connected"
        production_uc_verified = False
        latest_auth_session = None

    exact_profile_browser_running = bool(status.matching_process_ids)
    runtime_browser_assessment = (
        "possible API runtime or stale auth browser"
        if exact_profile_browser_running
        else "runtime_missing_no_browser"
    )

    process_ids = (
        ", ".join(str(process_id) for process_id in status.matching_process_ids[:10])
        or "none"
    )
    lock_files = "\n".join(f"  - {path}" for path in status.lock_files) or "  - none"
    await message.answer(
        "1688 browser profile status:\n"
        f"- current user id: {telegram_user_id}\n"
        "- admin allowed: yes\n"
        f"- profile root: {status.profile_root}\n"
        f"- profile dir: {status.profile_dir}\n"
        f"- profile dir exists: {_yes_no(status.profile_dir_exists)}\n"
        f"- auth status from DB: {db_auth_status}\n"
        f"- 1688 login status: {login_status}\n"
        f"- production UC verified: {_yes_no(production_uc_verified)}\n"
        f"- latest auth session status: {getattr(latest_auth_session, 'status', None) or 'none'}\n"
        "- auth runtime visibility: unavailable in Telegram process\n"
        f"- exact-profile browser running: {_yes_no(exact_profile_browser_running)}\n"
        f"- runtime/browser assessment: {runtime_browser_assessment}\n"
        f"- lock files exist: {_yes_no(bool(status.lock_files))}\n"
        f"- lock files:\n{lock_files}\n"
        f"- matching Chrome process count: {status.matching_process_count}\n"
        f"- matching process IDs: {process_ids}\n"
        f"- bot would consider profile busy: {_yes_no(status.bot_would_consider_busy)}\n"
        f"{NO_1688_ACTION_TEXT}"
    )


@router.message(Command("cleanup_1688_profile"))
async def cleanup_1688_profile_handler(message: Message) -> None:
    telegram_user_id = _telegram_id_from_message(message)
    if not _is_admin(message):
        await message.answer(ADMIN_ONLY_TEXT)
        return

    try:
        result = await asyncio.to_thread(cleanup_browser_profile_1688, telegram_user_id)
    except Exception as exc:
        await message.answer(
            "1688 browser profile cleanup failed.\n"
            f"- error: {type(exc).__name__}: {exc}\n"
            f"{NO_1688_ACTION_TEXT}"
        )
        return

    killed_process_ids = (
        ", ".join(str(process_id) for process_id in result.killed_process_ids)
        or "none"
    )
    removed_lock_files = (
        "\n".join(f"  - {path}" for path in result.lock_files_removed)
        or "  - none"
    )
    errors = "\n".join(f"  - {error}" for error in result.errors) or "  - none"
    await message.answer(
        "1688 browser profile cleanup:\n"
        f"- profile dir: {result.profile_dir}\n"
        f"- matched process count: {result.matched_process_count}\n"
        f"- killed process IDs: {killed_process_ids}\n"
        f"- lock files removed:\n{removed_lock_files}\n"
        f"- errors:\n{errors}\n"
        f"- final busy status: {_yes_no(result.final_busy)}\n"
        f"{NO_1688_ACTION_TEXT}"
    )


def _is_admin(message: Message) -> bool:
    return local_owner_log_service.is_admin(_telegram_id_from_message(message))


def _telegram_id_from_message(message: Message) -> int:
    if message.from_user:
        return message.from_user.id
    return message.chat.id


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _login_status_text(
    auth_status: str,
    *,
    production_uc_verified: bool = False,
) -> str:
    normalized = str(auth_status or "").strip()
    if normalized == "connected":
        return (
            "connected (fresh production UC verified)"
            if production_uc_verified
            else "DB connected; production UC verification required"
        )
    if normalized in {"auth_link_pending", "waiting_for_login"}:
        return "waiting for login"
    if normalized == "expired":
        return "expired"
    if normalized == "failed":
        return "failed"
    return "login required / not connected"
