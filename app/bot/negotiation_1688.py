from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlparse

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.bot.deal_brief import draft_matches_sent_outbound_text, format_1688_deal_brief
from app.core.config import (
    PUBLIC_1688_AUTH_CONFIG_ERROR,
    Public1688AuthBaseUrlConfigurationError,
    get_public_1688_auth_base_url,
    require_public_1688_auth_base_url,
)
from app.db.repositories import (
    get_effective_negotiation_autonomy_mode,
    get_pending_1688_reply_suggestion,
    get_valid_pending_1688_reply_suggestion,
    get_negotiation_task,
    issue_pending_1688_send_approval,
    list_active_1688_reply_watches,
    list_auto_1688_tasks_for_user,
    list_negotiation_tasks_for_user,
    save_pending_1688_reply_suggestion,
    set_1688_auto_mode,
    save_negotiation_memory,
    set_task_negotiation_autonomy_mode_override,
    set_user_negotiation_autonomy_mode,
    validate_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import (
    CANONICAL_NEGOTIATION_SCHEMA_VERSION,
    NegotiationMemory,
    parse_negotiation_memory,
)
from app.services.check_1688_reply_service import (
    Check1688ReplyOutcome,
    FINAL_PLATFORM_WAIT_NOTICE,
    PLATFORM_WAIT_NOTICE_EXPLANATION_RU,
    PLATFORM_WAIT_NOTICE_NO_DETAILS_RU,
    check_1688_reply_service,
)
from app.services.chat_open_diagnostic_service import (
    ChatOpenDiagnosticOutcome,
    chat_open_diagnostic_service,
)
from app.services.heavy_job_guard import chrome_heavy_job_guard
from app.services.watch_1688_reply_service import (
    format_watch_1688_command_result,
    format_watch_1688_status,
    local_display_datetime,
    watch_1688_reply_service,
)
from app.services.local_owner_log_service import local_owner_log_service
from app.services.supplier_message_planner import (
    normalize_product_identity,
    parse_strict_1688_product_identity,
)
from app.services.repair_1688_chat_url_service import (
    Repair1688ChatUrlOutcome,
    repair_1688_chat_url_service,
)
from app.services.negotiation_1688_first_message_service import (
    NegotiationFirstMessageOutcome,
    negotiation_first_message_service,
)
from app.services.negotiation_brain_service import (
    OWNER_DATA_ORIGIN,
    build_negotiation_observation,
    owner_topic_label_ru,
    parse_owner_data_entries,
)
from app.services.negotiation_check_service import (
    NegotiationCheckOutcome,
    negotiation_check_service,
)
from app.services.negotiation_deal_brief_service import build_canonical_deal_brief_view
from app.services.negotiation_reply_service import negotiation_reply_service
from app.services.negotiation_summary_service import negotiation_summary_service
from app.services.supplier_display import supplier_display_name
from app.services.security.sanitizer import sanitize_text
from app.services.send_1688_reply_service import (
    Send1688ReplyOutcome,
    Send1688ReplyPreflightResult,
    send_1688_reply_service,
)
from app.services.send_1688_guard_service import (
    SEND_1688_AUTO_DISABLED_BEFORE_SEND,
    SEND_1688_STOPPED_BEFORE_SEND,
    SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
    SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
    SEND_1688_WATCH_DISABLED_BEFORE_SEND,
)
from app.services.user_1688_session_service import (
    User1688SessionView,
    user_1688_session_service,
)
from app.services.ux_message_text import (
    OLD_TRANSLATION_NOTE_RU,
    contains_chinese,
    details_line,
    failure_message,
)

router = Router()
logger = logging.getLogger(__name__)

NEGOTIATION_AUTONOMY_MODES = {"manual", "assisted", "autopilot"}

URL_1688_RE = re.compile(r"(?:https?://)?[^\s<>]*1688\.com[^\s<>]*", flags=re.IGNORECASE)
NEGOTIATION_LIST_STATUS_FILTERS = {"sent", "needs_review", "failed"}
BROWSER_PROFILE_BUSY_MESSAGE = (
    "Профиль 1688 уже открыт в другом окне. Закройте окно Chrome профиля бота "
    "и попробуйте ещё раз. Ничего не отправлено."
)
CHROME_HEAVY_JOB_BUSY_MESSAGE = "Сейчас уже выполняется другая проверка 1688. Попробуйте чуть позже."
CHROME_HEAVY_JOB_SEND_BUSY_MESSAGE = "Сейчас уже выполняется другая операция 1688. Попробуйте чуть позже."
BROWSER_PROFILE_LOCK_BUSY_MESSAGE = "Бот сейчас проверяет этого поставщика. Попробуй ещё раз через минуту."
BUYER_VISIBLE_REQUEST_LIMIT = 5
BUYER_RECENT_REQUEST_FETCH_LIMIT = 10
BUYER_WATCH_LIMIT_REACHED_MESSAGE = (
    "У тебя уже {max_allowed} активные заявки под слежением. "
    "Останови одну через /my или /stop <номер>, потом включи новую."
)
BUYER_NEW_HELP_MESSAGE = (
    "Отправь ссылку на товар 1688 и что хочешь узнать у поставщика.\n\n"
    "Пример:\n"
    "/new https://detail.1688.com/offer/123.html Узнай цену за 20 шт, доставку, вес и сроки отправки"
)
BUYER_WATCH_HELP_MESSAGE = "Формат: /watch <номер>\nПример: /watch 81"
BUYER_AUTO_HELP_MESSAGE = "Формат: /auto <номер>\nПример: /auto 81"
BUYER_STOP_HELP_MESSAGE = "Формат: /stop <номер>\nПример: /stop 81"
CONNECT_1688_AUTH_BUTTON_TEXT = "🔐 Открыть вход 1688"
LOCAL_1688_AUTH_LINK_WARNING_LINES = (
    "Локальная ссылка не может быть кнопкой Telegram.",
    "Откройте ссылку на этом же компьютере, где запущен auth-server.",
    "С телефона localhost не откроется до подключения VPS/домена.",
)
LOCAL_1688_AUTH_LINK_WARNING = "\n".join(LOCAL_1688_AUTH_LINK_WARNING_LINES)
LOCAL_1688_STATUS_AUTH_LINK_WARNING = (
    "Локальная ссылка работает только на компьютере с запущенным auth-server."
)
FIRST_CONTACT_AUTH_REQUIRED_MESSAGE = (
    "❌ 1688 ждёт входа в аккаунт.\n"
    "Окно Chrome уже открыто.\n"
    "Войдите в 1688 вручную, закройте Chrome и повторите /negotiate_1688."
)
CONNECT_1688_MESSAGE = (
    "Ваш личный профиль 1688 подготовлен.\n"
    "На следующем этапе здесь появится временная ссылка для входа в 1688.\n"
    "Важно: бот будет работать только с вашим личным аккаунтом 1688, не с общим аккаунтом."
)
DISCONNECT_1688_MESSAGE = (
    "1688 отключен. Бот больше не будет использовать этот профиль, пока вы снова не подключите 1688."
)
USER_1688_AUTH_STATUS_LABELS_RU = {
    "not_connected": "1688 не подключен",
    "auth_link_pending": "профиль подготовлен, ожидается ссылка входа",
    "waiting_for_login": "ожидаем вход в 1688",
    "connected": "1688 подключен",
    "expired": "сессия истекла, нужно войти заново",
    "failed": "ошибка подключения",
    "disconnected": "1688 отключен",
}


CONNECT_1688_MESSAGE = (
    "Ваш личный профиль 1688 подготовлен.\n"
    "Временная ссылка для входа:\n\n"
    "{auth_link}\n\n"
    "Ссылка действует 15 минут.\n"
    "Важно: вход выполняется только в ваш личный профиль 1688. Бот не использует общий аккаунт.\n"
    "Не отправляйте пароль в Telegram.\n"
    "На следующем этапе эта ссылка будет открывать серверный браузер для входа в 1688.\n"
    "Пока эта ссылка будет работать после подключения VPS/remote browser."
)
DISCONNECT_1688_MESSAGE = (
    "1688 отключен. Активные временные ссылки отозваны. "
    "Файлы профиля не удалены. Бот больше не будет использовать этот профиль, пока вы снова не подключите 1688."
)
REVOKE_1688_AUTH_LINK_MESSAGE = (
    "Активные временные ссылки 1688 отозваны. "
    "Личный профиль 1688 не отключен."
)
USER_1688_AUTH_STATUS_LABELS_RU["auth_link_pending"] = "ожидаем вход в 1688"
USER_1688_AUTH_STATUS_LABELS_RU[
    "auth_link_pending"
] = "профиль подготовлен, ожидается ссылка входа"
CONNECT_1688_MESSAGE = (
    CONNECT_1688_MESSAGE
    + "\nБот будет работать только с вашим личным аккаунтом 1688, не с общим аккаунтом."
)


def _repair_inserted_text(value: str) -> str:
    try:
        return value.encode("cp1251").decode("utf-8")
    except UnicodeError:
        return value


CONNECT_1688_MESSAGE = _repair_inserted_text(CONNECT_1688_MESSAGE)
DISCONNECT_1688_MESSAGE = _repair_inserted_text(DISCONNECT_1688_MESSAGE)
REVOKE_1688_AUTH_LINK_MESSAGE = _repair_inserted_text(REVOKE_1688_AUTH_LINK_MESSAGE)
USER_1688_AUTH_STATUS_LABELS_RU["auth_link_pending"] = _repair_inserted_text(
    USER_1688_AUTH_STATUS_LABELS_RU["auth_link_pending"]
)


_NEGOTIATE_1688_BROWSER_LOCK = asyncio.Lock()


@router.message(Command("connect_1688", "connect"))
async def connect_1688_handler(message: Message) -> None:
    try:
        require_public_1688_auth_base_url()
    except Public1688AuthBaseUrlConfigurationError:
        await message.answer(PUBLIC_1688_AUTH_CONFIG_ERROR, disable_web_page_preview=True)
        return
    session = await user_1688_session_service.prepare_connection(_telegram_id(message))
    text = format_connect_1688_result(session)
    reply_markup = build_connect_1688_keyboard(session.latest_auth_link)
    try:
        await message.answer(text, disable_web_page_preview=True, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if reply_markup is None or not _is_invalid_url_telegram_error(exc):
            raise
        logger.warning(
            "connect_1688_inline_keyboard_invalid_url_fallback host=%s",
            _safe_auth_link_host(session.latest_auth_link),
        )
        await message.answer(text, disable_web_page_preview=True)


@router.message(Command("1688_status"))
async def user_1688_status_handler(message: Message) -> None:
    session = await user_1688_session_service.get_status(_telegram_id(message))
    await message.answer(format_user_1688_status(session), disable_web_page_preview=True)


@router.message(Command("disconnect_1688"))
async def disconnect_1688_handler(message: Message) -> None:
    session = await user_1688_session_service.disconnect(_telegram_id(message))
    await message.answer(format_disconnect_1688_result(session), disable_web_page_preview=True)


@router.message(Command("revoke_1688_auth_link"))
async def revoke_1688_auth_link_handler(message: Message) -> None:
    revoked_count = await user_1688_session_service.revoke_auth_link(_telegram_id(message))
    await message.answer(format_revoke_1688_auth_link_result(revoked_count), disable_web_page_preview=True)


@router.message(Command("negotiation_reply"))
async def negotiation_reply_handler(message: Message) -> None:
    """Retire the legacy free-form reply command with a safe redirect."""
    print("[TRACE] negotiation_reply retired_handler_reached", flush=True)

    telegram_id = _telegram_id(message)
    payload = _command_payload(message.text)

    # Parse task_id + instruction + optional --send
    parsed = _parse_reply_payload(payload)
    if parsed is None:
        await message.answer(
            "Формат: /negotiation_reply <номер заявки>\n"
            "Пример: /negotiation_reply 45"
        )
        return

    task_id, instruction, send_requested = parsed

    outcome = await negotiation_reply_service.generate_draft(
        task_id=task_id,
        telegram_user_id=telegram_id,
        instruction=instruction,
        send_requested=send_requested,
        username=_username(message),
    )

    await message.answer(
        _format_negotiation_reply_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("check_1688_reply", "check"))
async def check_1688_reply_handler(message: Message) -> None:
    parsed = _parse_check_1688_reply_payload(_command_payload(message.text))
    if parsed is None:
        await message.answer(
            "Формат: /check <номер заявки> [force]\n"
            "Пример: /check 57"
        )
        return

    task_id, force_reanalyze = parsed
    user_id = _telegram_id(message)
    chrome_lease = await chrome_heavy_job_guard.try_acquire(
        chrome_job_type="manual_check_1688_reply",
        task_id=task_id,
        user_id=user_id,
    )
    if chrome_lease is None:
        await message.answer(CHROME_HEAVY_JOB_BUSY_MESSAGE)
        return

    try:
        outcome = await check_1688_reply_service.check_reply(
            task_id=task_id,
            telegram_user_id=user_id,
            force_reanalyze=force_reanalyze,
        )
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_reply_check_completed",
            feature="automated_1688_negotiation",
            command="/check_1688_reply",
            status=outcome.final_result,
            mode="browser_read_only",
            supplier_url=_product_url(outcome.task) if outcome.task is not None else None,
            safe_guard_result="read_only_no_send",
            sanitized_error=outcome.error,
            metadata={
                "task_id": task_id,
                "offer_id": outcome.offer_id,
                "strict_chat_url_valid": outcome.strict_chat_url_valid,
                "is_new_reply": outcome.final_result == "reply_found",
                "translation_failed": outcome.translation_failed,
                "suggested_reply_failed": outcome.suggested_reply_failed,
                "matching_profile_process_count": outcome.matching_profile_process_count,
                "browser_profile_busy": outcome.browser_profile_busy,
                "no_message_sent": True,
                "force_reanalyze": force_reanalyze,
            },
        )
        await message.answer(format_check_1688_reply_result(outcome), disable_web_page_preview=True)
    finally:
        chrome_lease.release()


@router.message(Command("pending_1688_reply", "draft"))
async def pending_1688_reply_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /draft <номер заявки>\n"
            "Пример: /draft 57"
        )
        return

    task, pending = await get_valid_pending_1688_reply_suggestion(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
    )
    await message.answer(
        format_pending_1688_reply_result(task_id=task_id, task=task, pending=pending),
        disable_web_page_preview=True,
    )


@router.message(Command("data"))
async def owner_data_1688_handler(message: Message) -> None:
    """Store task-owner numbers/timing as canonical buyer observations."""

    parsed = _parse_owner_data_payload(_command_payload(message.text))
    if parsed is None:
        await message.answer(
            "Формат: /data <номер заявки> <данные>\n"
            "Пример: /data 4 количество=100, срок=2 недели"
        )
        return

    task_id, owner_payload = parsed
    user_id = _telegram_id(message)
    task = await get_negotiation_task(task_id=task_id)
    if task is None or int(getattr(task, "telegram_user_id", 0) or 0) != int(user_id):
        await message.answer(f"Заявка #{task_id} не найдена среди твоих задач.")
        return

    entries, unrecognized = parse_owner_data_entries(owner_payload)
    memory = parse_negotiation_memory(getattr(task, "negotiation_memory_json", None))
    observation = build_negotiation_observation(
        actor="buyer",
        origin=OWNER_DATA_ORIGIN,
        raw_text=owner_payload,
        observed_at=datetime.now(timezone.utc),
        source_kind="telegram_owner_input",
        source_trust="owner_direct_input",
    )
    if observation is not None:
        memory.observations.append(observation)
    memory.revision = int(memory.revision or 0) + 1
    try:
        saved = await save_negotiation_memory(
            task_id=task_id,
            memory=memory,
            updated_at=datetime.now(timezone.utc),
        )
    except Exception as exc:
        logger.warning(
            "owner_data_1688_save_failed task_id=%s error=%s",
            task_id,
            exc.__class__.__name__,
        )
        saved = None
    if saved is None:
        await message.answer(f"Не смог записать данные в заявку #{task_id}. Попробуй ещё раз.")
        return
    if not entries:
        await message.answer(
            f"Сохранил текст, но не распознал данные по заявке #{task_id}.\n"
            "Формат: /data <номер заявки> <ключ>=<значение>\n"
            "Пример: /data 4 количество=100, срок=2 недели"
        )
        return
    recognized = "; ".join(
        f"{owner_topic_label_ru(entry.semantic_key)}: {entry.value_text}"
        for entry in entries
    )
    answer = f"Записал в заявку #{task_id}: {recognized}."
    if unrecognized:
        answer += " Не распознал: " + "; ".join(unrecognized[:5]) + "."
    answer += f"\nВыполни /check {task_id}, чтобы обновить черновик."
    await message.answer(answer)


@router.message(Command("preflight_1688_reply"))
async def preflight_1688_reply_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /preflight_1688_reply <номер заявки>\n"
            "Пример: /preflight_1688_reply 57"
        )
        return

    user_id = _telegram_id(message)
    chrome_lease = await chrome_heavy_job_guard.try_acquire(
        chrome_job_type="manual_preflight_1688_reply",
        task_id=task_id,
        user_id=user_id,
    )
    if chrome_lease is None:
        await message.answer(CHROME_HEAVY_JOB_BUSY_MESSAGE)
        return
    try:
        outcome = await send_1688_reply_service.preflight_latest_pending_reply(
            task_id=task_id,
            telegram_user_id=user_id,
        )
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_pending_reply_preflight_completed",
            feature="automated_1688_negotiation",
            command="/preflight_1688_reply",
            status=outcome.outcome,
            mode="browser_read_only_preflight",
            safe_guard_result="read_only_no_send",
            metadata={
                "task_id": task_id,
                "canonical_profile": outcome.canonical_profile,
                "strict_chat_valid": outcome.strict_chat_valid,
                "conversation_readable": outcome.conversation_readable,
                "composer_present": outcome.composer_present,
                "no_message_sent": outcome.no_message_sent,
                "cleanup_succeeded": outcome.cleanup_succeeded,
            },
        )
    finally:
        chrome_lease.release()
    await message.answer(
        format_send_1688_reply_preflight_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("negotiation_mode"))
async def negotiation_mode_handler(message: Message) -> None:
    parts = [part.casefold() for part in _command_payload(message.text).split() if part]
    telegram_user_id = _telegram_id(message)
    task_id: int | None = None
    selected_mode: str | None = None
    if len(parts) == 1 and parts[0] in NEGOTIATION_AUTONOMY_MODES:
        selected_mode = parts[0]
        resolution = await set_user_negotiation_autonomy_mode(
            telegram_user_id=telegram_user_id,
            username=_username(message),
            mode=selected_mode,
        )
        await message.answer(format_negotiation_mode_result(resolution, saved=True), disable_web_page_preview=True)
        return
    if len(parts) == 2 and parts[0].isdigit() and parts[1] in NEGOTIATION_AUTONOMY_MODES:
        task_id = int(parts[0])
        resolution = await set_task_negotiation_autonomy_mode_override(
            task_id=task_id,
            telegram_user_id=telegram_user_id,
            mode=parts[1],
        )
        if resolution is None:
            await message.answer("Заявка не найдена.", disable_web_page_preview=True)
            return
        await message.answer(format_negotiation_mode_result(resolution, saved=True, task_id=task_id), disable_web_page_preview=True)
        return
    if len(parts) == 1 and parts[0].isdigit():
        task_id = int(parts[0])
    elif parts:
        await message.answer(
            "Формат: /negotiation_mode [manual|assisted|autopilot] или /negotiation_mode <номер> <режим>",
            disable_web_page_preview=True,
        )
        return

    resolution = await get_effective_negotiation_autonomy_mode(
        telegram_user_id=telegram_user_id,
        task_id=task_id,
    )
    if resolution is None:
        await message.answer("Заявка не найдена.", disable_web_page_preview=True)
        return
    await message.answer(format_negotiation_mode_result(resolution, task_id=task_id), disable_web_page_preview=True)


async def _send_latest_pending_reply_core(
    *,
    task_id: int,
    telegram_user_id: int,
) -> tuple[Send1688ReplyOutcome | None, str | None]:
    """Shared approval+send flow for /send_1688_reply and the notification
    [Отправить] button (3a-1b).  Returns (outcome, error_kind); error_kind is
    "browser_lock" / "chrome_busy" when the flow never started, so callers
    keep their own busy-side texts and audit shapes.
    """
    if _NEGOTIATE_1688_BROWSER_LOCK.locked():
        return None, "browser_lock"
    await _NEGOTIATE_1688_BROWSER_LOCK.acquire()
    try:
        chrome_lease = await chrome_heavy_job_guard.try_acquire(
            chrome_job_type="manual_send_1688_reply",
            task_id=task_id,
            user_id=telegram_user_id,
        )
        if chrome_lease is None:
            return None, "chrome_busy"

        try:
            approval = await issue_pending_1688_send_approval(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )
            outcome = await send_1688_reply_service.send_latest_pending_reply(
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                approval_token=getattr(approval, "approval_token", None),
                approval_revision=getattr(approval, "draft_revision", None),
                approval_draft_hash=getattr(approval, "draft_hash", None),
            )
        finally:
            chrome_lease.release()
    finally:
        _NEGOTIATE_1688_BROWSER_LOCK.release()
    return outcome, None


@router.message(Command("send_1688_reply", "reply"))
async def send_1688_reply_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /reply <номер заявки>\n"
            "Пример: /reply 57"
        )
        return

    user_id = _telegram_id(message)
    outcome, error_kind = await _send_latest_pending_reply_core(
        task_id=task_id,
        telegram_user_id=user_id,
    )
    if error_kind == "browser_lock":
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_pending_reply_send_blocked",
            feature="automated_1688_negotiation",
            command="/send_1688_reply",
            status="browser_task_already_running",
            mode="browser",
            safe_guard_result="not_sent",
            metadata={"task_id": task_id, "final_result": "browser_task_already_running"},
        )
        await message.answer(
            "Сейчас уже выполняется другая операция с браузером 1688. "
            "Подождите пару минут и попробуйте ещё раз. Ничего не отправлено.",
            disable_web_page_preview=True,
        )
        return
    if error_kind == "chrome_busy" or outcome is None:
        await message.answer(CHROME_HEAVY_JOB_SEND_BUSY_MESSAGE)
        return

    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_pending_reply_send_completed",
        feature="automated_1688_negotiation",
        command="/send_1688_reply",
        status=outcome.final_result,
        mode="browser_send_after_user_approval",
        safe_guard_result="human_approved_send" if outcome.sent else "not_sent",
        sanitized_error=outcome.error,
        metadata={
            "task_id": task_id,
            "offer_id": _offer_id_for_pending_task(outcome.task) if outcome.task is not None else "unknown",
            "send_clicked": outcome.send_clicked,
            "send_verified_by": outcome.send_verified_by,
            "final_result": outcome.final_result,
            "browser_profile_busy": outcome.browser_profile_busy,
            "sent": outcome.sent,
        },
    )
    await message.answer(format_send_1688_reply_result(outcome), disable_web_page_preview=True)


# --- 3a-1b: notification buttons -------------------------------------------
#
# The draft notification carries [Отправить][Изменить][Стоп].  Every press
# re-validates the pending draft server-side (approval token/revision/hash),
# so a stale keyboard can never send an outdated or already-sent text.

_WATCH_EDIT_ASK_PREFIX = "Напишите ваш ответ поставщику одним сообщением (заявка #"


def _task_id_from_callback_data(data: str | None) -> int | None:
    value = str(data or "").split(":", 1)[-1].strip()
    if not value.isdigit():
        return None
    return int(value)


async def _clear_notification_buttons(callback: CallbackQuery) -> None:
    # Best effort: the notification keyboard is single-use in practice, so a
    # completed action removes the buttons; failures (old message, edits)
    # never block the flow.
    message = callback.message
    if message is None:
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception as exc:
        logger.warning(
            "watch_button_keyboard_cleanup_failed chat_id=%s error=%s",
            getattr(message, "chat", None) and message.chat.id,
            sanitize_text(str(exc), max_length=200) or exc.__class__.__name__,
        )


def _watch_button_send_result_text(outcome: Send1688ReplyOutcome) -> str:
    task_id = getattr(outcome, "task_id", "?")
    if getattr(outcome, "sent", False):
        return f"✅ Отправил поставщику по заявке #{task_id}."
    final_result = str(getattr(outcome, "final_result", None) or "")
    if final_result == "draft_already_sent":
        return f"Этот черновик по заявке #{task_id} уже был отправлен — повторно не отправлял."
    if final_result == "no_pending_reply":
        return (
            f"Черновик по заявке #{task_id} уже неактуален (устарел или отправлен). "
            "Ничего не отправлял — свежий придёт с ответом поставщика."
        )
    if final_result == "browser_profile_busy" or str(getattr(outcome, "error", None) or "") == "browser_profile_busy":
        return "Профиль 1688 сейчас занят другим действием. Нажмите кнопку ещё раз через пару минут — ничего не отправлено."
    return (
        f"Не смог отправить по заявке #{task_id} — ничего не отправлено. "
        "Нажмите кнопку ещё раз через пару минут."
    )


@router.callback_query(F.data.startswith("watch_send:"))
async def watch_send_callback(callback: CallbackQuery) -> None:
    task_id = _task_id_from_callback_data(callback.data)
    if task_id is None:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return

    from_user = callback.from_user
    user_id = int(getattr(from_user, "id", 0) or 0)
    await callback.answer("Отправляю поставщику…", show_alert=False)
    outcome, error_kind = await _send_latest_pending_reply_core(
        task_id=task_id,
        telegram_user_id=user_id,
    )
    if error_kind == "browser_lock":
        text = (
            "Сейчас уже выполняется другая операция с браузером 1688 — "
            "нажмите кнопку ещё раз через пару минут. Ничего не отправлено."
        )
    elif error_kind == "chrome_busy" or outcome is None:
        text = CHROME_HEAVY_JOB_SEND_BUSY_MESSAGE
    else:
        text = _watch_button_send_result_text(outcome)

    await local_owner_log_service.log_audit(
        telegram_user_id=user_id,
        telegram_username=getattr(from_user, "username", None),
        event_type="1688_pending_reply_send_completed",
        feature="automated_1688_negotiation",
        command="watch_send_button",
        status=str(getattr(outcome, "final_result", None) or error_kind or "unknown"),
        mode="inline_button",
        safe_guard_result="human_approved_send" if getattr(outcome, "sent", False) else "not_sent",
        sanitized_error=getattr(outcome, "error", None),
        metadata={
            "task_id": task_id,
            "final_result": getattr(outcome, "final_result", None),
            "sent": getattr(outcome, "sent", False),
        },
    )
    await _clear_notification_buttons(callback)
    if callback.message is not None:
        await callback.message.answer(text, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("watch_edit:"))
async def watch_edit_callback(callback: CallbackQuery) -> None:
    task_id = _task_id_from_callback_data(callback.data)
    if task_id is None:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return

    from_user = callback.from_user
    user_id = int(getattr(from_user, "id", 0) or 0)
    _task, pending = await get_valid_pending_1688_reply_suggestion(
        task_id=task_id,
        telegram_user_id=user_id,
    )
    if pending is None:
        await callback.answer(
            "Черновик по этой заявке уже устарел — свежий придёт с следующим ответом поставщика.",
            show_alert=True,
        )
        return

    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(
            f"{_WATCH_EDIT_ASK_PREFIX}{task_id}). "
            "Он заменит черновик; отправка — только после нажатия «Отправить».",
            reply_markup=ForceReply(selective=True),
            disable_web_page_preview=True,
        )


@router.message(F.reply_to_message, F.reply_to_message.text.startswith(_WATCH_EDIT_ASK_PREFIX))
async def watch_edit_text_handler(message: Message) -> None:
    reply_marker = str(getattr(message.reply_to_message, "text", None) or "")
    marker_match = re.search(r"\(заявка #(\d+)\)", reply_marker)
    task_id = int(marker_match.group(1)) if marker_match else None
    new_text = (message.text or "").strip()
    user_id = _telegram_id(message)
    if task_id is None or not new_text:
        await message.answer(
            "Не понял текст — напишите ваш ответ поставщику одним сообщением, "
            "отвечая на запрос черновика."
        )
        return

    _task, pending = await get_valid_pending_1688_reply_suggestion(
        task_id=task_id,
        telegram_user_id=user_id,
    )
    if pending is None:
        await message.answer(
            f"Черновик по заявке #{task_id} уже устарел — сохранить ваш текст нельзя. "
            "Свежий черновик придёт с следующим ответом поставщика."
        )
        return

    saved = await save_pending_1688_reply_suggestion(
        task_id=task_id,
        telegram_user_id=user_id,
        suggested_reply_text=new_text,
        supplier_message_hash=pending.get("supplier_message_hash"),
        supplier_reply_text=pending.get("supplier_reply_text"),
        supplier_messages=pending.get("supplier_messages"),
        draft_kind=str(pending.get("draft_kind") or "reply"),
        target_url=pending.get("target_url"),
        source_provenance=pending.get("source_provenance"),
        canonical_state_revision=pending.get("canonical_state_revision"),
    )
    if saved is None:
        await message.answer(
            f"Не смог сохранить текст по заявке #{task_id} — попробуйте ещё раз."
        )
        return

    await local_owner_log_service.log_audit(
        telegram_user_id=user_id,
        telegram_username=_username(message),
        event_type="1688_watch_reply_edited",
        feature="automated_1688_negotiation",
        command="watch_edit_button",
        status="edited",
        mode="inline_button",
        safe_guard_result="not_sent",
        metadata={
            "task_id": task_id,
            "draft_revision": saved.get("draft_revision"),
            "text_chars": len(new_text),
        },
    )
    await message.answer(
        f"Записал ваш текст по заявке #{task_id} — черновик обновлён. "
        "Кнопкой «Отправить» отправлю его как есть.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Отправить", callback_data=f"watch_send:{task_id}"),
                    InlineKeyboardButton(text="Изменить", callback_data=f"watch_edit:{task_id}"),
                    InlineKeyboardButton(text="Стоп", callback_data=f"watch_stop:{task_id}"),
                ]
            ]
        ),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("watch_stop:"))
async def watch_stop_callback(callback: CallbackQuery) -> None:
    task_id = _task_id_from_callback_data(callback.data)
    if task_id is None:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return

    from_user = callback.from_user
    user_id = int(getattr(from_user, "id", 0) or 0)
    result = await watch_1688_reply_service.disable_watch(
        task_id=task_id,
        telegram_user_id=user_id,
    )
    await local_owner_log_service.log_audit(
        telegram_user_id=user_id,
        telegram_username=getattr(from_user, "username", None),
        event_type="1688_watch_stopped",
        feature="automated_1688_negotiation",
        command="watch_stop_button",
        status=str(getattr(result, "status", None) or "unknown"),
        mode="inline_button",
        safe_guard_result="not_applicable",
        metadata={"task_id": task_id},
    )
    await callback.answer()
    await _clear_notification_buttons(callback)
    if callback.message is not None:
        if getattr(result, "status", None) == "watch_disabled":
            text = (
                f"Остановил слежку по заявке #{task_id} — ответ поставщика больше не придет уведомлением. "
                f"Включить снова: /watch {task_id}."
            )
        else:
            text = f"Эта заявка (# {task_id}) уже не под слежкой."
        await callback.message.answer(text, disable_web_page_preview=True)


@router.message(Command("new"))
async def new_1688_request_handler(message: Message) -> None:
    telegram_id = _telegram_id(message)
    username = _username(message)
    force, payload = _extract_force_flag(_command_payload(message.text))
    parsed = _parse_payload(payload)
    if not parsed:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_buyer_new_invalid_command",
            feature="automated_1688_negotiation",
            command="/new",
            status="blocked",
            safe_guard_result="invalid_input",
        )
        await message.answer(BUYER_NEW_HELP_MESSAGE, disable_web_page_preview=True)
        return

    product_url, conditions = parsed
    safe_conditions = sanitize_text(conditions, max_length=2000) or ""

    # 2B-v4: same non-product URL gate as /negotiate_1688 — refuse BEFORE any
    # task row is created, without waiting on the browser lock.
    if _validate_negotiate_1688_product_url(product_url) is None:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_buyer_new_invalid_product_url",
            feature="automated_1688_negotiation",
            command="/new",
            status="blocked",
            supplier_url=product_url,
            safe_guard_result="invalid_input",
        )
        await message.answer(
            "Пришли ссылку на конкретный товар: https://detail.1688.com/offer/…html — "
            "ссылки на категории и витрины не подходят",
            disable_web_page_preview=True,
        )
        return

    if _NEGOTIATE_1688_BROWSER_LOCK.locked():
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_buyer_new_blocked",
            feature="automated_1688_negotiation",
            command="/new",
            status="blocked",
            mode="browser",
            supplier_url=product_url,
            safe_guard_result="negotiation_already_running",
        )
        await message.answer(
            "Сейчас уже выполняется заявка на 1688. Дождитесь завершения и повторите /new.",
            disable_web_page_preview=True,
        )
        return

    await _NEGOTIATE_1688_BROWSER_LOCK.acquire()
    try:
        outcome = await negotiation_first_message_service.send_first_message(
            telegram_id=telegram_id,
            username=username,
            product_url=product_url,
            instruction=safe_conditions,
            force=force,
        )
    finally:
        _NEGOTIATE_1688_BROWSER_LOCK.release()

    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_buyer_new_completed",
        feature="automated_1688_negotiation",
        command="/new",
        status=outcome.status,
        mode="browser",
        supplier_url=product_url,
        safe_guard_result="not_applicable",
        sanitized_error=outcome.last_error,
        metadata={
            "task_id": outcome.task_id,
            "supplier_chat_url_saved": bool(outcome.supplier_chat_url),
            "message_strategy": outcome.message_strategy,
            "duplicate_risk": outcome.duplicate_risk,
            "duplicate_blocked": outcome.duplicate_blocked,
            "matching_profile_process_count": outcome.matching_profile_process_count,
            "browser_profile_busy": outcome.browser_profile_busy,
            "browser_start_reason": getattr(outcome, "browser_start_reason", None),
            "primary_startup_error": getattr(outcome, "primary_startup_error", None),
            "fallback_startup_error": getattr(outcome, "fallback_startup_error", None),
            "cleanup_attempted": bool(getattr(outcome, "cleanup_attempted", False)),
            "cleanup_killed_process_count": int(getattr(outcome, "cleanup_killed_process_count", 0) or 0),
            "cleanup_killed_process_ids": list(getattr(outcome, "cleanup_killed_process_ids", ()) or ()),
            "no_message_sent": outcome.last_error in {"browser_profile_busy", "browser_start_failed"},
        },
    )

    watch_result = None
    auto_task = None
    setup_errors: list[str] = []
    if _buyer_defaults_allowed_for_new_request(outcome):
        try:
            watch_result = await watch_1688_reply_service.enable_watch(
                task_id=outcome.task_id,
                telegram_user_id=telegram_id,
                notify_empty=None,
            )
        except Exception as exc:
            logger.warning(
                "buyer_new_watch_enable_failed task_id=%s error=%s",
                outcome.task_id,
                sanitize_text(str(exc), max_length=300) or exc.__class__.__name__,
            )
            setup_errors.append("watch")
        try:
            auto_task = await set_1688_auto_mode(
                task_id=outcome.task_id,
                telegram_user_id=telegram_id,
                enabled=True,
            )
        except Exception as exc:
            logger.warning(
                "buyer_new_auto_enable_failed task_id=%s error=%s",
                outcome.task_id,
                sanitize_text(str(exc), max_length=300) or exc.__class__.__name__,
            )
            setup_errors.append("auto")

    await message.answer(
        format_buyer_new_request_result(
            outcome,
            watch_result=watch_result,
            auto_task=auto_task,
            setup_errors=setup_errors,
        ),
        disable_web_page_preview=True,
    )


@router.message(Command("send_1688_initial", "first"))
async def send_1688_initial_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /first <номер заявки>\n"
            "Пример: /first 1"
        )
        return

    if _NEGOTIATE_1688_BROWSER_LOCK.locked():
        await message.answer("Сейчас уже выполняется другая отправка в 1688. Попробуйте чуть позже.")
        return

    telegram_id = _telegram_id(message)
    await _NEGOTIATE_1688_BROWSER_LOCK.acquire()
    try:
        chrome_lease = await chrome_heavy_job_guard.try_acquire(
            chrome_job_type="manual_send_1688_initial",
            task_id=task_id,
            user_id=telegram_id,
        )
        if chrome_lease is None:
            await message.answer(CHROME_HEAVY_JOB_SEND_BUSY_MESSAGE)
            return
        try:
            approval = await issue_pending_1688_send_approval(
                task_id=task_id,
                telegram_user_id=telegram_id,
            )
            outcome = await send_1688_reply_service.send_latest_pending_reply(
                task_id=task_id,
                telegram_user_id=telegram_id,
                approval_token=getattr(approval, "approval_token", None),
                approval_revision=getattr(approval, "draft_revision", None),
                approval_draft_hash=getattr(approval, "draft_hash", None),
            )
        finally:
            chrome_lease.release()
    finally:
        _NEGOTIATE_1688_BROWSER_LOCK.release()

    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_initial_message_retry_completed",
        feature="automated_1688_negotiation",
        command="/send_1688_initial",
        status=outcome.final_result,
        mode="browser_send_after_user_retry",
        safe_guard_result="human_approved_send" if outcome.sent else "not_sent",
        sanitized_error=outcome.error,
        metadata={
            "task_id": task_id,
            "browser_profile_busy": outcome.browser_profile_busy,
        },
    )
    await message.answer(
        format_send_1688_reply_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("diagnose_1688_chat"))
async def diagnose_1688_chat_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer("Формат: /diagnose_1688_chat <номер заявки>")
        return

    telegram_id = _telegram_id(message)
    if not local_owner_log_service.is_admin(telegram_id):
        await message.answer("Эта команда доступна только администратору.")
        return

    chrome_lease = await chrome_heavy_job_guard.try_acquire(
        chrome_job_type="owner_chat_open_diagnostic",
        task_id=task_id,
        user_id=telegram_id,
    )
    if chrome_lease is None:
        await message.answer(CHROME_HEAVY_JOB_BUSY_MESSAGE)
        return
    try:
        outcome = await chat_open_diagnostic_service.diagnose(
            task_id=task_id,
            telegram_user_id=telegram_id,
        )
    finally:
        chrome_lease.release()
    await message.answer(_format_chat_open_diagnostic_result(outcome), disable_web_page_preview=True)


@router.message(Command("watch"))
async def buyer_watch_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(BUYER_WATCH_HELP_MESSAGE)
        return

    outcome = await watch_1688_reply_service.enable_watch(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
        notify_empty=None,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_watch_started",
        feature="automated_1688_negotiation",
        command="/watch",
        status=str(getattr(outcome, "status", None) or "unknown"),
        mode="command",
        safe_guard_result="not_applicable",
        metadata={"task_id": task_id},
    )
    await message.answer(format_buyer_watch_result(outcome), disable_web_page_preview=True)


@router.message(Command("auto"))
async def buyer_auto_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(BUYER_AUTO_HELP_MESSAGE)
        return

    await message.answer(
        "Автоотправка отключена до внедрения проверенной политики. Выберите предпочтение: /negotiation_mode.",
        disable_web_page_preview=True,
    )


@router.message(Command("stop"))
async def buyer_stop_handler(message: Message) -> None:
    payload = _command_payload(message.text)
    task_id = _parse_task_id(payload)
    if task_id is None:
        if payload.strip():
            await message.answer(BUYER_STOP_HELP_MESSAGE)
            return
        watches = await list_active_1688_reply_watches(telegram_user_id=_telegram_id(message), limit=1000)
        await message.answer(format_buyer_stop_without_id(watches), disable_web_page_preview=True)
        return

    watch_result = await watch_1688_reply_service.disable_watch(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_watch_stopped",
        feature="automated_1688_negotiation",
        command="/stop",
        status=str(getattr(watch_result, "status", None) or "unknown"),
        mode="command",
        safe_guard_result="not_applicable",
        metadata={"task_id": task_id},
    )
    task = await set_1688_auto_mode(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
        enabled=False,
    )
    await message.answer(
        format_buyer_stop_result(task_id=task_id, watch_result=watch_result, task=task),
        disable_web_page_preview=True,
    )


@router.message(Command("my"))
async def buyer_my_requests_handler(message: Message) -> None:
    telegram_user_id = _telegram_id(message)
    tasks = await list_negotiation_tasks_for_user(
        telegram_id=telegram_user_id,
        status_filter=None,
        limit=BUYER_RECENT_REQUEST_FETCH_LIMIT,
    )
    watches = await list_active_1688_reply_watches(telegram_user_id=telegram_user_id, limit=1000)
    auto_tasks = await list_auto_1688_tasks_for_user(telegram_user_id=telegram_user_id, limit=1000)
    await message.answer(
        format_buyer_my_requests(
            tasks,
            active_watches=watches,
            auto_task_ids=_task_ids_from_objects(auto_tasks),
        ),
        disable_web_page_preview=True,
    )


@router.message(Command("status"))
async def buyer_status_handler(message: Message) -> None:
    telegram_user_id = _telegram_id(message)
    watches = await list_active_1688_reply_watches(telegram_user_id=telegram_user_id, limit=1000)
    auto_tasks = await list_auto_1688_tasks_for_user(telegram_user_id=telegram_user_id, limit=1000)
    await message.answer(
        format_buyer_status(watches, auto_task_ids=_task_ids_from_objects(auto_tasks)),
        disable_web_page_preview=True,
    )


@router.message(Command("auto_1688_on"))
async def auto_1688_on_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /auto_1688_on <номер заявки>\n"
            "Пример: /auto_1688_on 57"
        )
        return

    task = await set_1688_auto_mode(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
        enabled=False,
    )
    if task is None:
        await message.answer(f"Заявка #{task_id} не найдена.")
        return
    await message.answer(
        "Автоотправка пока недоступна. Предпочтение можно сохранить через /negotiation_mode; подтверждение сообщений остаётся обязательным."
    )


@router.message(Command("auto_1688_off"))
async def auto_1688_off_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /auto_1688_off <номер заявки>\n"
            "Пример: /auto_1688_off 57"
        )
        return

    task = await set_1688_auto_mode(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
        enabled=False,
    )
    await message.answer(format_auto_1688_command_result(task_id=task_id, task=task, enabled=False))


@router.message(Command("auto_1688_status"))
async def auto_1688_status_handler(message: Message) -> None:
    telegram_user_id = _telegram_id(message)
    tasks = await list_auto_1688_tasks_for_user(telegram_user_id=telegram_user_id, limit=100)
    watches = await list_active_1688_reply_watches(telegram_user_id=telegram_user_id, limit=1000)
    watched_task_ids = {int(getattr(watch, "task_id", 0) or 0) for watch in watches}
    await message.answer(
        format_auto_1688_status(tasks, watched_task_ids=watched_task_ids),
        disable_web_page_preview=True,
    )


@router.message(Command("watch_1688"))
async def watch_1688_handler(message: Message) -> None:
    task_id = _parse_watch_1688_payload(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /watch_1688 <номер заявки>\n"
            "Пример: /watch_1688 57"
        )
        return

    # 3a-1a: event-only notifications for every watch — periodic
    # still_waiting pings are retired, so the notify_empty knob is gone.
    outcome = await watch_1688_reply_service.enable_watch(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
        notify_empty=None,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_watch_started",
        feature="automated_1688_negotiation",
        command="/watch_1688",
        status=str(getattr(outcome, "status", None) or "unknown"),
        mode="command",
        safe_guard_result="not_applicable",
        metadata={"task_id": task_id},
    )
    await message.answer(
        format_watch_1688_command_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("unwatch_1688", "unwatch"))
async def unwatch_1688_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /unwatch <номер заявки>\n"
            "Пример: /unwatch 57"
        )
        return

    outcome = await watch_1688_reply_service.disable_watch(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_watch_stopped",
        feature="automated_1688_negotiation",
        command="/unwatch",
        status=str(getattr(outcome, "status", None) or "unknown"),
        mode="command",
        safe_guard_result="not_applicable",
        metadata={"task_id": task_id},
    )
    await message.answer(
        format_watch_1688_command_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("watch_1688_status"))
async def watch_1688_status_handler(message: Message) -> None:
    watches = await watch_1688_reply_service.list_user_watches(telegram_user_id=_telegram_id(message))
    await message.answer(format_watch_1688_status(watches), disable_web_page_preview=True)


@router.message(Command("repair_1688_chat_url"))
async def repair_1688_chat_url_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer(
            "Формат: /repair_1688_chat_url <номер заявки>\n"
            "Пример: /repair_1688_chat_url 55"
        )
        return

    outcome = await repair_1688_chat_url_service.repair_chat_url(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_repair_chat_url_completed",
        feature="automated_1688_negotiation",
        command="/repair_1688_chat_url",
        status=outcome.final_result,
        mode="browser_read_only",
        supplier_url=outcome.product_url,
        safe_guard_result="read_only_no_send",
        sanitized_error=outcome.error,
        metadata={
            "task_id": task_id,
            "offer_id": outcome.offer_id,
            "previous_url_type": outcome.previous_url_type,
            "strict_chat_url_valid": outcome.strict_chat_url_valid,
            "saved_to_db": outcome.saved_to_db,
            "matching_profile_process_count": outcome.matching_profile_process_count,
            "browser_profile_busy": outcome.browser_profile_busy,
            "no_message_sent": True,
        },
    )
    await message.answer(format_repair_1688_chat_url_result(outcome), disable_web_page_preview=True)


@router.message(Command("negotiation_summary"))
async def negotiation_summary_handler(message: Message) -> None:
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] handler_reached=true")
    parsed = _parse_summary_task_id(_command_payload(message.text))
    if parsed[1] == "missing":
        _log_negotiation_summary_empty(task_id="missing")
        await message.answer(
            "Формат: /negotiation_summary <номер заявки>\n"
            "Пример: /negotiation_summary 45"
        )
        return
    if parsed[1] == "invalid" or parsed[0] is None:
        _log_negotiation_summary_empty(task_id="invalid")
        await message.answer(
            "Номер заявки — положительное число.\n"
            "Формат: /negotiation_summary <номер заявки>"
        )
        return

    outcome = await negotiation_summary_service.build_summary(
        task_id=parsed[0],
        telegram_user_id=_telegram_id(message),
    )
    await message.answer(outcome.telegram_text, disable_web_page_preview=True)


@router.message(Command("summary_1688", "summary"))
async def summary_1688_handler(message: Message) -> None:
    parsed = _parse_summary_task_id(_command_payload(message.text))
    if parsed[1] == "missing":
        await message.answer(
            "Формат: /summary <номер заявки>\n"
            "Пример: /summary 72"
        )
        return
    if parsed[1] == "invalid" or parsed[0] is None:
        await message.answer(
            "Номер заявки — положительное число.\n"
            "Формат: /summary <номер заявки>"
        )
        return

    outcome = await negotiation_summary_service.build_1688_summary(
        task_id=parsed[0],
        telegram_user_id=_telegram_id(message),
    )
    await message.answer(outcome.telegram_text, disable_web_page_preview=True)


def _validate_negotiate_1688_product_url(product_url: str) -> object | None:
    """Accept only a real 1688 product URL, in the send boundary's own terms.

    Battle: a category ranking URL (air.1688.com/kapp/1688-global/sales/ranking,
    task 3) was accepted at creation and the task could never send
    (supplier_chat_url=None, chat_open_failed at 16 ms).  Run the same identity
    chain the irreversible send boundary runs: normalize first, then strict-parse
    the canonical product URL, so real product URLs with query params
    (?offerId=…&spm=…) keep passing while category and showcase URLs are refused.
    """
    product_identity = normalize_product_identity(product_url)
    if product_identity is None:
        return None
    return parse_strict_1688_product_identity(product_identity.normalized_url)


@router.message(Command("negotiate_1688"))
async def negotiate_1688_handler(message: Message) -> None:
    print("[TRACE] negotiate_1688 handler reached", flush=True)
    print(f"[TRACE] negotiate_1688 raw_text={message.text!r}", flush=True)
    telegram_id = _telegram_id(message)
    username = _username(message)
    force, payload = _extract_force_flag(_command_payload(message.text))
    parsed = _parse_payload(payload)
    if not parsed:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_negotiation_invalid_command",
            feature="automated_1688_negotiation",
            command="/negotiate_1688",
            status="blocked",
            safe_guard_result="invalid_input",
        )
        await message.answer(
            "Формат: /negotiate_1688 <ссылка 1688> <что узнать>\n"
            "Пример: /negotiate_1688 https://detail.1688.com/offer/123.html цена за 20 шт, доставка в Казахстан"
        )
        return

    product_url, conditions = parsed
    safe_conditions = sanitize_text(conditions, max_length=2000) or ""

    # 2B-v4: refuse non-product URLs BEFORE creating any task row (a rejected
    # URL must leave no negotiation task behind and must not wait on the
    # browser lock).
    if _validate_negotiate_1688_product_url(product_url) is None:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_negotiation_invalid_product_url",
            feature="automated_1688_negotiation",
            command="/negotiate_1688",
            status="blocked",
            supplier_url=product_url,
            safe_guard_result="invalid_input",
        )
        await message.answer(
            "Пришли ссылку на конкретный товар: https://detail.1688.com/offer/…html — "
            "ссылки на категории и витрины не подходят",
            disable_web_page_preview=True,
        )
        return

    if _NEGOTIATE_1688_BROWSER_LOCK.locked():
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="1688_negotiation_first_message_blocked",
            feature="automated_1688_negotiation",
            command="/negotiate_1688",
            status="blocked",
            mode="browser",
            supplier_url=product_url,
            safe_guard_result="negotiation_already_running",
        )
        await message.answer(
            "Сейчас уже выполняется другая заявка на 1688. "
            "Дождитесь завершения и повторите попытку.",
            disable_web_page_preview=True,
        )
        return

    await _NEGOTIATE_1688_BROWSER_LOCK.acquire()
    try:
        outcome = await negotiation_first_message_service.send_first_message(
            telegram_id=telegram_id,
            username=username,
            product_url=product_url,
            instruction=safe_conditions,
            force=force,
        )
    finally:
        _NEGOTIATE_1688_BROWSER_LOCK.release()
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_negotiation_first_message_completed",
        feature="automated_1688_negotiation",
        command="/negotiate_1688",
        status=outcome.status,
        mode="browser",
        supplier_url=product_url,
        safe_guard_result="not_applicable",
        sanitized_error=outcome.last_error,
        metadata={
            "task_id": outcome.task_id,
            "supplier_chat_url_saved": bool(outcome.supplier_chat_url),
            "message_strategy": outcome.message_strategy,
            "duplicate_risk": outcome.duplicate_risk,
            "duplicate_blocked": outcome.duplicate_blocked,
            "matching_profile_process_count": outcome.matching_profile_process_count,
            "browser_profile_busy": outcome.browser_profile_busy,
            "browser_start_reason": getattr(outcome, "browser_start_reason", None),
            "primary_startup_error": getattr(outcome, "primary_startup_error", None),
            "fallback_startup_error": getattr(outcome, "fallback_startup_error", None),
            "cleanup_attempted": bool(getattr(outcome, "cleanup_attempted", False)),
            "cleanup_killed_process_count": int(getattr(outcome, "cleanup_killed_process_count", 0) or 0),
            "cleanup_killed_process_ids": list(getattr(outcome, "cleanup_killed_process_ids", ()) or ()),
            "no_message_sent": outcome.last_error in {"browser_profile_busy", "browser_start_failed"},
        },
    )

    await message.answer(
        format_negotiation_first_message_result(outcome),
        disable_web_page_preview=True,
    )


@router.message(Command("negotiation_status"))
async def negotiation_status_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer("Формат: /negotiation_status <номер заявки>")
        return

    task = await get_negotiation_task(task_id=task_id)
    found = task is not None
    logger.info("[NEGOTIATION_STATUS] task_id=%s found=%s", task_id, str(found).lower())
    if task is None:
        await message.answer(f"Заявка #{task_id} не найдена.")
        return

    await message.answer(format_negotiation_status(task), disable_web_page_preview=True)


@router.message(Command("negotiation_list", "list"))
async def negotiation_list_handler(message: Message) -> None:
    telegram_id = _telegram_id(message)
    status_filter = _parse_list_status_filter(_command_payload(message.text))
    if status_filter == "invalid":
        _log_negotiation_list(telegram_id=telegram_id, count=0, status_filter="invalid")
        await message.answer(
            "Формат: /list [sent|needs_review|failed]\n"
            "Пример: /list sent"
        )
        return

    tasks = await list_negotiation_tasks_for_user(
        telegram_id=telegram_id,
        status_filter=status_filter,
        limit=10,
    )
    _log_negotiation_list(
        telegram_id=telegram_id,
        count=len(tasks),
        status_filter=status_filter or "none",
    )
    await message.answer(
        format_negotiation_list(tasks, status_filter=status_filter),
        disable_web_page_preview=True,
    )


@router.message(Command("negotiation_check"))
async def negotiation_check_handler(message: Message) -> None:
    task_id = _parse_task_id(_command_payload(message.text))
    if task_id is None:
        await message.answer("Format: /negotiation_check <task_id>")
        return

    outcome = await negotiation_check_service.check_task(
        task_id=task_id,
        telegram_user_id=_telegram_id(message),
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="1688_negotiation_check_completed",
        feature="automated_1688_negotiation",
        command="/negotiation_check",
        status=outcome.status,
        mode="browser",
        supplier_url=_product_url(outcome.task) if outcome.task is not None else None,
        safe_guard_result="read_only_no_send",
        sanitized_error=outcome.error,
        metadata={
            "task_id": task_id,
            "manual_required": outcome.manual_required,
            "decision": outcome.analysis.decision if outcome.analysis else None,
        },
    )
    await message.answer(format_negotiation_check_result(outcome), disable_web_page_preview=True)


def _command_payload(text: str | None) -> str:
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _extract_force_flag(payload: str) -> tuple[bool, str]:
    force = bool(re.search(r"(?<!\S)--force(?!\S)", payload or ""))
    cleaned = re.sub(r"(?<!\S)--force(?!\S)", " ", payload or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return force, cleaned


def _parse_payload(payload: str) -> tuple[str, str] | None:
    match = URL_1688_RE.search(payload.strip())
    if not match:
        return None

    url = match.group(0).rstrip(").,]")
    if not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"
    if not _is_allowed_1688_url(url):
        return None

    conditions = (payload[: match.start()] + " " + payload[match.end() :]).strip()
    if len(conditions) < 3:
        return None

    return url, conditions


def _parse_task_id(payload: str) -> int | None:
    value = (payload or "").strip()
    if not value.isdigit():
        return None
    return int(value)


def _parse_owner_data_payload(payload: str) -> tuple[int, str] | None:
    match = re.match(r"^(\d{1,9})\s+(\S.*)$", (payload or "").strip(), flags=re.DOTALL)
    if match is None:
        return None
    task_id = int(match.group(1))
    if task_id <= 0:
        return None
    return task_id, match.group(2).strip()


def _parse_watch_1688_payload(payload: str) -> int | None:
    # 3a-1a: task id only — the notify_empty knob is retired with the
    # still_waiting pings it controlled.
    parts = (payload or "").strip().split()
    if len(parts) != 1 or not parts[0].isdigit():
        return None
    return int(parts[0])


def _parse_check_1688_reply_payload(payload: str) -> tuple[int, bool] | None:
    parts = (payload or "").strip().split()
    if len(parts) not in {1, 2}:
        return None
    if not parts[0].isdigit():
        return None
    if len(parts) == 1:
        return int(parts[0]), False
    flag = parts[1].casefold()
    if flag not in {"force", "--force"}:
        return None
    return int(parts[0]), True


def _parse_summary_task_id(payload: str) -> tuple[int | None, str | None]:
    value = (payload or "").strip()
    if not value:
        return None, "missing"
    if not value.isdigit():
        return None, "invalid"
    task_id = int(value)
    if task_id <= 0:
        return None, "invalid"
    return task_id, None


def _parse_reply_payload(payload: str) -> tuple[int, str, bool] | None:
    """Parse the legacy command without assigning meaning to its free text.

    Returns (task_id, ignored_legacy_text, send_requested) or None.
    """
    text = (payload or "").strip()
    if not text:
        return None

    # Extract --send flag
    send_requested = bool(re.search(r"(?<!\S)--send(?!\S)", text))
    text = re.sub(r"(?<!\S)--send(?!\S)", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    parts = text.split(maxsplit=1)
    if not parts:
        return None

    if not parts[0].isdigit():
        return None

    task_id = int(parts[0])
    return task_id, (parts[1].strip() if len(parts) > 1 else ""), send_requested


def _parse_list_status_filter(payload: str) -> str | None:
    value = (payload or "").strip().lower()
    if not value:
        return None
    return value if value in NEGOTIATION_LIST_STATUS_FILTERS else "invalid"


def _format_negotiation_reply_result(outcome) -> str:
    """Format the legacy-command retirement redirect without draft content."""
    task_id = int(getattr(outcome, "task_id", 0) or 0)
    send_note = (
        "\n\nФлаг --send больше не работает: отправка — только после проверки "
        "черновика командой /reply."
        if bool(getattr(outcome, "send_requested", False))
        else ""
    )
    return (
        f"Заявка #{task_id}: эта команда устарела — черновики больше не создаёт "
        "и сообщения не отправляет.\n\n"
        "Актуальный порядок:\n"
        f"/check {task_id} — проверить ответ поставщика\n"
        f"/draft {task_id} — посмотреть черновик\n"
        f"/reply {task_id} — отправить черновик"
        f"{send_note}"
    )


def _deal_identity_line(supplier: str, offer_id: str, task_id: int) -> str:
    """Строка деталей сделки по эталону: 🏪 поставщик · 📦 Заявка #N · товар <id>."""

    parts: list[str] = []
    if supplier:
        parts.append(f"🏪 {supplier}")
    parts.append(f"📦 Заявка #{task_id}")
    if offer_id:
        parts.append(f"товар {offer_id}")
    return " · ".join(parts)


def format_check_1688_reply_result(outcome: Check1688ReplyOutcome) -> str:
    if outcome.final_result == "task_not_found":
        return f"Заявка #{outcome.task_id} не найдена."

    if outcome.final_result == "browser_profile_busy":
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result in {"supplier_chat_url_missing", "supplier_chat_url_invalid"}:
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result in {"chat_not_loaded", "chat_not_ready", "chat_open_failed", "chat_not_loaded_retry_later"}:
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result == "login_required":
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result == "manual_action_required":
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result == "extraction_failed":
        return failure_message(outcome.task_id, outcome.final_result)

    if outcome.final_result == "no_new_reply":
        if outcome.canonical_state is not None:
            return (
                "Новых ответов после последней проверки нет.\n"
                "Показываю актуальный разбор переговоров.\n\n"
                + format_1688_deal_brief(outcome, include_event_header=False)
            )
        return (
            f"⏸ Пока ничего не отправлено — переговоры по заявке #{outcome.task_id} "
            "только начинаются.\n\n"
            "Пришлю разбор, когда поставщик ответит.\n"
            f"Запустить проверку: /check {outcome.task_id}"
        )

    if outcome.final_result == FINAL_PLATFORM_WAIT_NOTICE:
        supplier_line = f"🏪 {supplier_display_name(outcome.supplier_name)}\n" if outcome.supplier_name else ""
        offer_line = f"📦 товар {outcome.offer_id}\n" if outcome.offer_id else ""
        translation = str(outcome.translation_ru or "").strip()
        parts = [
            f"⏸ Поставщик ещё не ответил — 1688 показал служебное сообщение. "
            f"Заявка #{outcome.task_id}",
            "💬 Сообщение 1688:\n" + (outcome.original_text or ""),
        ]
        if translation:
            parts.append("🌐 Перевод:\n" + translation)
            parts.append(
                f"{PLATFORM_WAIT_NOTICE_EXPLANATION_RU}\n{PLATFORM_WAIT_NOTICE_NO_DETAILS_RU}"
            )
        else:
            # Служебное сообщение без перевода: пояснение и есть человеческий текст.
            parts.append(
                "🌐 Перевод:\n"
                + f"{PLATFORM_WAIT_NOTICE_EXPLANATION_RU}\n{PLATFORM_WAIT_NOTICE_NO_DETAILS_RU}"
            )
        parts.append("⏸ Пока ничего не отправлено.")
        return "\n\n".join(part for part in parts if part)

    if outcome.final_result == "reply_found":
        return format_1688_deal_brief(outcome)

    return failure_message(
        outcome.task_id,
        outcome.final_result or "unknown",
        phrase="Проверка не прошла.",
        action="Попробуй ещё раз через пару минут. Ничего не отправлено.",
    )


def format_connect_1688_result(session: User1688SessionView) -> str:
    auth_link = str(session.latest_auth_link or "").strip() or "(ссылка ещё не готова)"
    expires_at = _datetime_short_text(session.latest_auth_session_expires_at) or "неизвестно"
    return "\n".join(
        (
            "Ваш личный профиль 1688 подготовлен.",
            "Ссылка для входа:",
            auth_link,
            "",
            f"Действует до: {expires_at}",
            "Открывайте ссылку там, где доступен адрес сервера (VPS/домен).",
            "Проверить статус: /browser_status_1688",
        )
    )


def build_connect_1688_keyboard(auth_link: str | None) -> InlineKeyboardMarkup | None:
    link = str(auth_link or "").strip()
    if not _is_public_https_auth_link(link):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=CONNECT_1688_AUTH_BUTTON_TEXT, url=link)],
        ]
    )


def format_negotiation_mode_result(
    resolution: object,
    *,
    saved: bool = False,
    task_id: int | None = None,
) -> str:
    mode = str(getattr(resolution, "mode", "manual") or "manual")
    scope = f"для заявки #{task_id}" if task_id is not None else "для новых переговоров"
    lines = [f"Текущий режим {scope}: {mode}."]
    if saved:
        if mode in {"assisted", "autopilot"}:
            lines.append(
                "Предпочтение сохранено. Автоматическая отправка пока не включена: "
                "до готовности классификатора все сообщения требуют подтверждения."
            )
        else:
            lines.append("Предпочтение сохранено. Каждое сообщение поставщику требует подтверждения.")
    lines.extend(
        [
            "",
            "Manual — каждое сообщение отправляется только после подтверждения.",
            "Assisted — сохранён для будущих низкорисковых ответов; сейчас подтверждение обязательно.",
            "Autopilot — сохранён для будущих переговоров в заданных лимитах; сейчас подтверждение обязательно.",
            "",
            "Выбрать режим: /negotiation_mode manual, /negotiation_mode assisted или /negotiation_mode autopilot.",
            "Для одной заявки: /negotiation_mode <номер> <режим>.",
        ]
    )
    return "\n".join(lines)


def format_user_1688_status(session: User1688SessionView) -> str:
    status = str(session.auth_status or "not_connected")
    status_text = USER_1688_AUTH_STATUS_LABELS_RU.get(status, status)
    lines = [
        f"Статус 1688: {status_text}",
        "Режим профиля: только личный аккаунт.",
        f"Профиль: {session.profile_dir}",
    ]
    auth_link_status = _format_latest_auth_link_status(session)
    if auth_link_status:
        lines.append(f"Временная ссылка: {auth_link_status}")
    if auth_link_status:
        lines[-1] = _repair_inserted_text(lines[-1])
    if _latest_auth_session_is_active(session) and _current_1688_auth_base_is_local():
        lines.append(LOCAL_1688_STATUS_AUTH_LINK_WARNING)
    if status == "failed" and session.last_auth_error:
        lines.append(f"Ошибка: {_one_line_text(session.last_auth_error, max_length=500)}")
    return "\n".join(lines)


def format_disconnect_1688_result(session: User1688SessionView) -> str:
    return DISCONNECT_1688_MESSAGE


def format_revoke_1688_auth_link_result(revoked_count: int) -> str:
    if revoked_count > 0:
        return REVOKE_1688_AUTH_LINK_MESSAGE
    return "Активных временных ссылок 1688 нет. Личный профиль 1688 не отключен."


def format_pending_1688_reply_result(
    *,
    task_id: int,
    task: object | None,
    pending: dict[str, object] | None,
) -> str:
    if task is None:
        return f"Заявка #{task_id} не найдена."

    validated_pending = validate_pending_1688_reply_suggestion(
        task=task,
        pending=pending,
        task_id=task_id,
    )
    if validated_pending is None:
        return (
            f"Заявка #{task_id}: свежего черновика для отправки нет.\n"
            f"Сначала выполните /check {task_id}.\n\n"
            "Браузер не открывался, ничего не отправлено."
        )

    # 2B-v3: the initial-contact path is status-keyed in the send service, so
    # this task.sent_message_zh comparison must not gate initial drafts — the
    # first-message service writes sent_message_zh at task CREATION with the
    # planned draft (creation-poisoned), which self-matched every new task.
    if (
        str(validated_pending.get("draft_kind") or "reply").strip() or "reply"
    ) != "initial_contact" and draft_matches_sent_outbound_text(
        validated_pending.get("suggested_reply_text"),
        getattr(task, "sent_message_zh", None),
    ):
        return (
            f"Заявка #{task_id}: повторную отправку не делал.\n\n"
            "Этот вопрос уже отправлен — ожидаем ответа поставщика.\n"
            "Повторная отправка продублировала бы сообщение поставщику.\n\n"
            "Браузер не открывался, ничего не отправлено."
        )

    canonical_state = _canonical_state_for_pending(task=task, task_id=task_id)
    if canonical_state is None:
        return (
            f"Заявка #{task_id}: черновик пока не готов — данные переговоров ещё собираются.\n"
            f"Выполните /check {task_id} — после обновления покажу черновик.\n\n"
            "Браузер не открывался, ничего не отправлено."
        )

    view = build_canonical_deal_brief_view(
        state=canonical_state,
        authoritative_suggested_reply_zh=validated_pending["suggested_reply_text"],
        read_only_note="Браузер не открывался. Сообщение поставщику не отправлялось.",
    )
    return format_1688_deal_brief(view)


def _canonical_state_for_pending(*, task: object, task_id: int) -> NegotiationMemory | None:
    state = parse_negotiation_memory(getattr(task, "negotiation_memory_json", None))
    if (
        state.schema_version != CANONICAL_NEGOTIATION_SCHEMA_VERSION
        or state.task_id != task_id
        or state.revision <= 0
        or state.negotiation_status
        not in {"needs_clarification", "needs_review", "requirements_confirmed"}
        or not state.recommendation
    ):
        return None
    return state


def format_send_1688_reply_result(outcome: Send1688ReplyOutcome) -> str:
    if outcome.final_result == "sent":
        task = outcome.task
        supplier = _supplier_text(task) if task is not None else ""
        offer_id = _offer_id_for_pending_task(task) if task is not None else ""
        translation = str(getattr(outcome, "sent_translation_ru", "") or "").strip()
        parts = [
            "✅ Отправлено поставщику",
            "💬 Сообщение (кит.):\n" + (outcome.message or ""),
        ]
        if translation:
            parts.append("🌐 Перевод:\n" + translation)
        parts.append(_deal_identity_line(supplier, offer_id, outcome.task_id))
        parts.append("✉️ Улетело после твоего подтверждения.")
        return "\n\n".join(parts)

    if outcome.final_result == "task_not_found":
        return f"Заявки #{outcome.task_id} не нашёл — проверь номер. Ничего не отправлено."

    if outcome.final_result == "no_pending_reply":
        return (
            f"⏸ Пока ничего не отправлено — свежего черновика по заявке #{outcome.task_id} нет.\n\n"
            f"Собери черновик: /check {outcome.task_id}"
        )

    if outcome.final_result == "empty_pending_reply":
        return failure_message(
            outcome.task_id,
            "empty_pending_reply",
            phrase="Черновик сохранился пустым — отправлять нечего.",
            action=f"Собери черновик заново: /check {outcome.task_id}",
        )

    if outcome.final_result == "already_sent":
        return (
            f"✅ Этот текст по заявке #{outcome.task_id} уже отправлен — повтор не делал.\n\n"
            "⏸ Пока ничего нового не отправлено."
        )

    if outcome.final_result == "draft_already_sent":
        return (
            f"✅ Этот вопрос по заявке #{outcome.task_id} уже отправлен — жду ответа поставщика.\n\n"
            "⏸ Повторную отправку не делал: она продублировала бы сообщение."
        )

    if outcome.final_result == "browser_profile_busy":
        if outcome.error == "profile_lock_busy":
            return failure_message(
                outcome.task_id,
                "profile_lock_busy",
                phrase="Бот сейчас проверяет этого поставщика.",
                action="Подожди минуту и повтори.",
            )
        return failure_message(outcome.task_id, "browser_profile_busy")

    if outcome.final_result == "login_required":
        return failure_message(outcome.task_id, "login_required")

    if outcome.final_result == "chat_not_loaded_retry_later":
        return failure_message(outcome.task_id, "chat_not_loaded_retry_later")

    if outcome.final_result in {
        SEND_1688_STOPPED_BEFORE_SEND,
        SEND_1688_AUTO_DISABLED_BEFORE_SEND,
        SEND_1688_WATCH_DISABLED_BEFORE_SEND,
        SEND_1688_TASK_NOT_ACTIVE_BEFORE_SEND,
        SEND_1688_TASK_NOT_FOUND_BEFORE_SEND,
    }:
        return (
            "⏸ Отправка отменена — заявка уже остановлена или автоответы выключены.\n\n"
            "Ничего не отправлено.\n\n"
            + details_line(outcome.task_id, outcome.final_result)
        )

    reason = sanitize_text(outcome.error or outcome.final_result, max_length=500) or "unknown"
    return failure_message(
        outcome.task_id,
        reason,
        phrase="Не смог отправить сообщение поставщику.",
    )


def format_send_1688_reply_preflight_result(outcome: Send1688ReplyPreflightResult) -> str:
    return "\n".join(
        (
            f"Task ID: {outcome.task_id}",
            f"Status: {outcome.outcome}",
            f"Canonical profile: {'yes' if outcome.canonical_profile else 'no'}",
            f"Strict chat: {'yes' if outcome.strict_chat_valid else 'no'}",
            f"Conversation readable: {'yes' if outcome.conversation_readable else 'no'}",
            f"Composer ready: {'yes' if outcome.composer_present else 'no'}",
            f"Browser cleanup: {'yes' if outcome.cleanup_succeeded else 'no'}",
            f"Would require mutation next: {'yes' if outcome.would_require_mutation_next else 'no'}",
            "No message was sent.",
        )
    )


def format_auto_1688_command_result(*, task_id: int, task: object | None, enabled: bool) -> str:
    if task is None:
        return f"Заявка #{task_id} не найдена."

    if enabled:
        return f"Заявка #{task_id}: автоотправка включена с защитными проверками. Пауза сброшена."

    return f"Заявка #{task_id}: автоотправка выключена."


def _format_chat_open_diagnostic_result(outcome: ChatOpenDiagnosticOutcome) -> str:
    if outcome.final_result == "task_not_found":
        return f"Task ID: {outcome.task_id}\nResult: task_not_found"
    if outcome.final_result == "forbidden":
        return f"Task ID: {outcome.task_id}\nResult: forbidden"
    no_send_flags = outcome.no_send_flags or {}
    no_send_intact = bool(no_send_flags.get("diagnostic_mode")) and not any(
        value for key, value in no_send_flags.items() if key != "diagnostic_mode"
    )
    lines = [
        f"Task ID: {outcome.task_id}",
        f"Result: {outcome.final_result}",
        f"No-send guard: {'intact' if no_send_intact else 'failed'}",
        f"Browser closed: {'yes' if outcome.browser_closed else 'no'}",
    ]
    if outcome.diagnostic_id:
        lines.append(f"Diagnostics: {outcome.diagnostic_id}")
    if outcome.error:
        lines.append(f"Error category: {outcome.error}")
    return "\n".join(lines)


def format_auto_1688_status(tasks: list[object], *, watched_task_ids: set[int] | None = None) -> str:
    if not tasks:
        return "Заявок с включённой автоотправкой нет."

    watched = watched_task_ids or set()
    lines = ["Заявки с автоотправкой:"]
    for task in tasks:
        task_id = int(getattr(task, "task_id", 0) or 0)
        pause_reason = _one_line_text(getattr(task, "auto_1688_paused_reason", None), max_length=500)
        last_status = _one_line_text(getattr(task, "last_negotiation_status", None), max_length=200)
        auto_state = "на паузе" if pause_reason else "включена"
        lines.extend(
            [
                "",
                f"Заявка #{task_id}",
                f"Поставщик: {_supplier_text(task)}",
                f"Товар 1688: {_offer_id_for_pending_task(task)}",
                f"Слежение: {'включено' if task_id in watched else 'выключено'}",
                f"Автоотправка: {auto_state}",
            ]
        )
        if pause_reason:
            lines.extend(
                [
                    f"Причина паузы: {pause_reason}",
                    f"Статус переговоров: {_negotiation_status_label_ru(last_status) if last_status else 'неизвестно'}",
                ]
            )
    return "\n".join(lines)


def _format_buyer_watch_limit_reached(result: object) -> str:
    decision = getattr(result, "limit_decision", None)
    max_allowed = int(getattr(decision, "max_allowed", 3) or 3)
    return BUYER_WATCH_LIMIT_REACHED_MESSAGE.format(max_allowed=max_allowed)


def format_buyer_new_request_result(
    outcome: NegotiationFirstMessageOutcome,
    *,
    watch_result: object | None = None,
    auto_task: object | None = None,
    setup_errors: list[str] | None = None,
) -> str:
    task_id = int(getattr(outcome, "task_id", 0) or 0)
    if getattr(outcome, "duplicate_blocked", False):
        return (
            f"Заявка #{task_id} уже есть.\n"
            "Повторное сообщение поставщику не отправлял.\n\n"
            "/my - мои заявки\n"
            "/status - что сейчас делает бот"
        )

    if getattr(outcome, "last_error", None) == "browser_profile_busy":
        return (
            "Не смог запустить новую заявку: 1688 уже открыт для этого профиля.\n"
            "Закройте окно Chrome с этим профилем и повторите /new."
        )

    if getattr(outcome, "last_error", None) == "browser_start_failed":
        return (
            f"Заявка #{task_id} создана, но я не смог открыть Chrome для 1688.\n"
            "Сообщение поставщику не отправлено."
        )

    if getattr(outcome, "last_error", None) == "approval_required":
        return (
            f"Заявка #{task_id} создана.\n"
            "Черновик первого сообщения сохранён, но ничего не было отправлено.\n\n"
            f"Черновик на китайском:\n{getattr(outcome, 'sent_message_zh', None) or ''}\n\n"
            f"Проверьте текст и подтвердите отправку: /first {task_id}"
        )

    if not _buyer_defaults_allowed_for_new_request(outcome):
        status = _one_line_text(getattr(outcome, "status", None), max_length=100) or "не запущена"
        last_error = _one_line_text(getattr(outcome, "last_error", None), max_length=200)
        if last_error == "login_required":
            return (
                f"Заявка #{task_id} создана, но сообщение поставщику пока не отправлено.\n"
                f"Статус: {status}.\n\n"
                "Сначала авторизуйтесь в открытом окне 1688, затем повторите отправку:\n"
                f"/first {task_id}"
            )
        if not last_error.startswith("planner_"):
            return (
                f"Заявка #{task_id} создана, но сообщение поставщику пока не отправлено.\n"
                f"Статус: {status}.\n\n"
                "После устранения причины повторите отправку:\n"
                f"/first {task_id}"
            )
        return (
            f"Заявка #{task_id} создана, но сообщение поставщику пока не отправлено.\n"
            f"Статус: {status}.\n\n"
            f"Заявка требует ручной проверки: /negotiation_status {task_id}"
        )

    watch_status = getattr(watch_result, "status", None)
    watch_enabled = bool(watch_result is not None and watch_status in {"watch_enabled", "already_watched"})
    auto_enabled = bool(auto_task is not None and getattr(auto_task, "auto_1688_enabled", True))
    setup_errors = setup_errors or []
    watch_limit_reached = watch_status == "watch_limit_reached"

    lines = [
        f"Заявка #{task_id} создана.",
        (
            "Я написал поставщику. Слежение для новой заявки не включено."
            if watch_limit_reached
            else "Я написал поставщику и буду следить за ответом. Когда будет важно - напишу."
        ),
        "",
        f"Слежение: {'включено' if watch_enabled else 'не включено'}",
        f"Автоответы: {'включены' if auto_enabled else 'не включены'}",
        "Пустыми проверками спамить не буду.",
    ]
    if watch_limit_reached:
        lines.extend(["", _format_buyer_watch_limit_reached(watch_result)])
    if setup_errors:
        lines.extend(
            [
                "",
                f"Если нужно, включите вручную: /watch {task_id} и /auto {task_id}",
            ]
        )
    return "\n".join(lines)


def format_buyer_watch_result(result: object) -> str:
    task_id = int(getattr(result, "task_id", 0) or 0)
    status = getattr(result, "status", None)
    if status in {"watch_enabled", "already_watched"}:
        return (
            f"Слежение включено для заявки #{task_id}.\n"
            "Я буду сам проверять поставщика. Если он ответит - сразу пришлю результат.\n"
            "Пустыми проверками спамить не буду."
        )
    if status == "watch_limit_reached":
        return _format_buyer_watch_limit_reached(result)
    if status == "task_not_found":
        return f"Заявка #{task_id} не найдена."
    return f"Не удалось включить слежение для заявки #{task_id}."


def format_buyer_auto_result(*, task_id: int, task: object | None) -> str:
    if task is None:
        return f"Заявка #{task_id} не найдена."
    return (
        f"Автоответы включены для заявки #{task_id}.\n"
        "Если поставщик ответит неполно, я сам задам безопасный уточняющий вопрос."
    )


def format_buyer_stop_result(*, task_id: int, watch_result: object | None, task: object | None) -> str:
    watch_status = getattr(watch_result, "status", None)
    if task is None and watch_status == "not_watched":
        return f"Заявка #{task_id} не найдена или уже остановлена."
    return (
        f"Остановил заявку #{task_id}.\n"
        "Я больше не буду проверять этого поставщика и отправлять автоответы."
    )


def format_buyer_stop_without_id(watches: list[object]) -> str:
    active = _buyer_active_watches(watches)
    if not active:
        return "Сейчас нет активных заявок под слежением."

    if len(active) == 1:
        task_id = _object_task_id(active[0])
        return f"У тебя активна заявка #{task_id}. Чтобы остановить её, отправь /stop {task_id}"

    lines = ["Какую заявку остановить?"]
    for watch in active[:BUYER_VISIBLE_REQUEST_LIMIT]:
        task_id = _object_task_id(watch)
        lines.append(f"#{task_id} — /stop {task_id}")
    hidden_count = len(active) - BUYER_VISIBLE_REQUEST_LIMIT
    if hidden_count > 0:
        lines.append(f"Ещё {hidden_count} скрыто. Открой /my, чтобы выбрать нужную заявку.")
    return "\n".join(lines)


def format_buyer_my_requests(
    tasks: list[object],
    *,
    active_watches: list[object],
    auto_task_ids: set[int],
    visible_limit: int = BUYER_VISIBLE_REQUEST_LIMIT,
) -> str:
    active = _buyer_active_watches(active_watches)
    recent = _buyer_recent_tasks_excluding_active(tasks, active)
    total_count = len(active) + len(recent)
    if total_count == 0:
        return (
            "У вас пока нет заявок.\n"
            "Создайте заявку: /new <ссылка> <что узнать>"
        )

    lines: list[str] = []
    visible_count = 0
    if active:
        lines.append("Ваши активные заявки:")
        for watch in active:
            if visible_count >= visible_limit:
                break
            lines.append(_buyer_request_line_from_watch(watch, auto_task_ids=auto_task_ids))
            visible_count += 1

    if recent and visible_count < visible_limit:
        if lines:
            lines.append("")
        lines.append("Недавние заявки:")
        for task in recent:
            if visible_count >= visible_limit:
                break
            lines.append(_buyer_request_line_from_task(task, watched=False, auto_task_ids=auto_task_ids))
            visible_count += 1

    if total_count > visible_count:
        lines.extend(
            [
                "",
                f"Показано {visible_count} из {total_count}. Старые заявки скрыты, чтобы не засорять чат.",
            ]
        )

    first_active_id = _object_task_id(active[0]) if active else 0
    if first_active_id:
        lines.extend(["", f"Действия: /status, /stop {first_active_id}, /auto {first_active_id}"])
    return "\n".join(lines)


def format_buyer_status(watches: list[object], *, auto_task_ids: set[int]) -> str:
    active = _buyer_active_watches(watches)
    if not active:
        return (
            "Сейчас я не слежу ни за одной заявкой.\n"
            "Создайте заявку: /new <ссылка> <что узнать>"
        )

    lines = ["Сейчас я слежу за:"]
    for watch in active:
        task = getattr(watch, "task", None)
        task_id = _object_task_id(watch)
        state = _buyer_task_state(task)
        auto_state = (
            "автоответы включены"
            if _buyer_auto_enabled(task=task, task_id=task_id, auto_task_ids=auto_task_ids)
            else "автоответы выключены"
        )
        last_checked = _buyer_last_checked_text(getattr(watch, "last_checked_at", None))
        line = f"#{task_id} — {state}, {auto_state}, последняя проверка: {last_checked}"
        last_error = _one_line_text(getattr(watch, "last_error_key", None), max_length=120)
        if last_error:
            line = f"{line}, нужна проверка: {last_error}"
        lines.append(line)
    first_task_id = _object_task_id(active[0])
    if first_task_id:
        lines.extend(["", f"Действия: /my, /stop {first_task_id}, /auto {first_task_id}"])
    lines.append("Пустыми проверками не спамлю. Если поставщик ответит - напишу сразу.")
    return "\n".join(lines)


def _buyer_defaults_allowed_for_new_request(outcome: NegotiationFirstMessageOutcome) -> bool:
    return (
        int(getattr(outcome, "task_id", 0) or 0) > 0
        and getattr(outcome, "status", None) == "sent"
        and not getattr(outcome, "last_error", None)
        and not getattr(outcome, "duplicate_blocked", False)
    )


def _task_ids_from_objects(items: list[object]) -> set[int]:
    task_ids: set[int] = set()
    for item in items:
        task_id = _object_task_id(item)
        if task_id:
            task_ids.add(task_id)
    return task_ids


def _buyer_active_watches(watches: list[object]) -> list[object]:
    active = [watch for watch in watches if _object_task_id(watch)]
    return sorted(
        active,
        key=lambda watch: (
            _sort_time_value(getattr(watch, "last_checked_at", None)),
            _object_task_id(watch),
        ),
        reverse=True,
    )


def _buyer_recent_tasks_excluding_active(tasks: list[object], active_watches: list[object]) -> list[object]:
    active_ids = _task_ids_from_objects(active_watches)
    recent: list[object] = []
    seen: set[int] = set()
    for task in tasks:
        task_id = _object_task_id(task)
        if not task_id or task_id in active_ids or task_id in seen:
            continue
        recent.append(task)
        seen.add(task_id)
    return recent


def _buyer_request_line_from_watch(watch: object, *, auto_task_ids: set[int]) -> str:
    task = getattr(watch, "task", None)
    return _buyer_request_line_from_task(task, watched=True, auto_task_ids=auto_task_ids, fallback=watch)


def _buyer_request_line_from_task(
    task: object | None,
    *,
    watched: bool,
    auto_task_ids: set[int],
    fallback: object | None = None,
) -> str:
    source = task if task is not None else fallback
    task_id = _object_task_id(source)
    details = [_buyer_task_state(task)]
    if watched:
        details.append("слежение включено")
    if _buyer_auto_enabled(task=task, task_id=task_id, auto_task_ids=auto_task_ids):
        details.append("автоответы включены")
    return f"#{task_id} — {', '.join(details)}"


def _object_task_id(value: object | None) -> int:
    try:
        return int(getattr(value, "task_id", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _sort_time_value(value: object | None) -> float:
    if hasattr(value, "timestamp"):
        try:
            return float(value.timestamp())
        except (TypeError, ValueError, OSError):
            return 0.0
    return 0.0


def _buyer_auto_enabled(*, task: object | None, task_id: int, auto_task_ids: set[int]) -> bool:
    return task_id in auto_task_ids or bool(getattr(task, "auto_1688_enabled", False))


def _buyer_task_state(task: object | None) -> str:
    if task is None:
        return "поставщик пока не ответил"

    last_status = _one_line_text(getattr(task, "last_negotiation_status", None), max_length=100)
    if last_status == "ready_for_user_decision":
        return "ответ получен, нужно решение"
    if last_status == "blocked_by_supplier":
        return "поставщик отказал, нужна проверка"
    if last_status == "needs_manual_review":
        return "нужна ручная проверка"
    if last_status == "needs_more_info":
        return "уточняем детали у поставщика"
    if last_status == "waiting_supplier":
        return "ждём ответ поставщика"

    status = getattr(task, "status", None)
    status_value = _one_line_text(getattr(status, "value", status), max_length=100)
    if status_value == "sent":
        return "ждём ответ поставщика"
    if status_value == "needs_review":
        return "нужно проверить вручную"
    if status_value == "failed":
        return "остановлена"
    if status_value == "queued":
        return "создаётся"
    return "в работе"


def _buyer_last_checked_text(value: object | None) -> str:
    if hasattr(value, "strftime"):
        return local_display_datetime(value).strftime("%H:%M")
    return "ещё не проверял"


def format_repair_1688_chat_url_result(outcome: Repair1688ChatUrlOutcome) -> str:
    if outcome.final_result == "repaired":
        return (
            f"Заявка #{outcome.task_id}: ссылку на чат поставщика восстановил. "
            f"Теперь выполните /check {outcome.task_id}. Ничего не отправлено."
        )

    if outcome.final_result == "already_valid":
        return (
            f"Заявка #{outcome.task_id}: ссылка на чат поставщика уже рабочая. "
            "Браузер не открывался, ничего не отправлено."
        )

    if outcome.final_result == "task_not_found":
        return f"Заявка #{outcome.task_id} не найдена."

    if outcome.final_result == "browser_profile_busy":
        return BROWSER_PROFILE_BUSY_MESSAGE

    return (
        f"Заявка #{outcome.task_id}: не смог восстановить ссылку на чат "
        f"({outcome.final_result or 'unknown'}).\n"
        f"Техническая причина: {outcome.error or outcome.final_result or 'unknown'}.\n"
        "Ничего не отправлено."
    )


def format_send_1688_initial_result(outcome: NegotiationFirstMessageOutcome) -> str:
    task_id = int(getattr(outcome, "task_id", 0) or 0)
    status = _one_line_text(getattr(outcome, "status", None), max_length=100) or "unknown"
    error = _one_line_text(getattr(outcome, "last_error", None), max_length=300)

    if error == "task_not_found":
        return f"Заявки #{task_id} не нашёл — первое сообщение не отправлено."
    if error == "initial_message_already_sent":
        return f"✅ Первое сообщение по заявке #{task_id} уже отправлено — повторно не отправлял."
    if error == "initial_retry_not_allowed":
        return (
            f"⏸ Повторная отправка сейчас недоступна — статус заявки: {_negotiation_status_label_ru(status)}.\n\n"
            + details_line(task_id, error)
        )
    if error == "initial_retry_requires_manual_review":
        return failure_message(
            task_id,
            error,
            phrase="Заявка заблокирована планировщиком — нужна ручная проверка.",
            action=f"Проверь заявку и повтори: /first {task_id}",
        )
    if error in {"initial_message_missing", "initial_product_url_missing"}:
        return failure_message(
            task_id,
            error,
            phrase="Не хватает сохранённых данных для повторной отправки.",
            action=f"Повтори первую отправку: /first {task_id}",
        )
    if status == "sent" and not error:
        sent_zh = str(getattr(outcome, "sent_message_zh", None) or "")
        sent_ru = str(getattr(outcome, "sent_message_ru", None) or "").strip()
        parts = [
            "✅ Первое сообщение отправлено поставщику",
            "💬 Сообщение (кит.):\n" + sent_zh,
        ]
        if sent_ru:
            parts.append("🌐 Перевод:\n" + sent_ru)
        parts.append(f"📦 Заявка #{task_id}")
        parts.append("✉️ Улетело после твоего подтверждения.")
        return "\n\n".join(part for part in parts if part)
    if error == "browser_profile_busy":
        return failure_message(task_id, "browser_profile_busy")
    if error == "login_required":
        return failure_message(
            task_id,
            "login_required",
            action=f"Открой /connect_1688 и пройди вход, затем повтори: /first {task_id}",
        )
    if error == "browser_session_died_before_product_open":
        return failure_message(
            task_id,
            error,
            action=f"Закрой открытое окно Chrome и повтори: /first {task_id}",
        )
    status_label = _negotiation_status_label_ru(status)
    return failure_message(
        task_id,
        error or "send_not_verified",
        phrase=f"Первое сообщение не отправлено (статус — {status_label}).",
        action=f"После устранения причины повтори: /first {task_id}",
    )


def format_negotiation_first_message_result(outcome: NegotiationFirstMessageOutcome) -> str:
    if outcome.duplicate_blocked:
        return (
            "⚠️ Этому поставщику уже писал по этому товару — повторно не отправлял.\n\n"
            f"Существующая заявка: #{outcome.task_id}\n\n"
            f"Посмотреть: /negotiation_status {outcome.task_id}\n\n"
            "Если нужно отправить снова — повтори команду с --force."
        )

    if outcome.last_error == "browser_profile_busy":
        return failure_message(outcome.task_id, "browser_profile_busy")

    if outcome.last_error == "browser_start_failed":
        technical_reason = _browser_start_technical_reason(outcome)
        return failure_message(
            outcome.task_id,
            technical_reason or "browser_start_failed",
            phrase="Не удалось открыть браузер.",
            action="Закрой лишние окна Chrome и повтори: /negotiate_1688",
        )

    sent_ru = str(getattr(outcome, "sent_message_ru", None) or "").strip()
    sent_zh = outcome.sent_message_zh or ""

    def _draft_translation_note() -> str:
        if sent_ru:
            return "🌐 Перевод:\n" + sent_ru
        if contains_chinese(sent_zh):
            return OLD_TRANSLATION_NOTE_RU
        return ""

    if outcome.last_error == "approval_required":
        parts = [
            f"✍️ Черновик первого сообщения готов — заявка #{outcome.task_id}",
            "💬 Сообщение (кит.):\n" + sent_zh,
        ]
        translation_note = _draft_translation_note()
        if translation_note:
            parts.append(translation_note)
        parts.append("⏸ Пока ничего не отправлено.")
        parts.append(f"▶️ Отправить: /first {outcome.task_id}")
        return "\n\n".join(part for part in parts if part)

    if outcome.status == "sent":
        parts = [
            f"✅ Отправлено поставщику — заявка #{outcome.task_id}",
            "💬 Сообщение (кит.):\n" + sent_zh,
        ]
        if sent_ru:
            parts.append("🌐 Перевод:\n" + sent_ru)
        parts.append("✉️ Улетело после твоего подтверждения.")
        return "\n\n".join(part for part in parts if part)

    if outcome.last_error == "browser_version_mismatch":
        return failure_message(outcome.task_id, "browser_version_mismatch")

    if outcome.last_error == "chat_opened":
        return failure_message(
            outcome.task_id,
            "chat_opened",
            phrase="Чат открылся, но текст не вводился и не отправлялся.",
            action=f"Повтори попытку: /first {outcome.task_id}",
        )

    if outcome.last_error == "window_closed":
        return failure_message(
            outcome.task_id,
            "window_closed",
            phrase="Окно Chrome закрылось до открытия чата поставщика.",
            action="Ничего не вводилось и не отправлялось — повтори попытку.",
        )

    if outcome.last_error == "automation_timeout":
        return failure_message(outcome.task_id, "automation_timeout")

    if outcome.last_error == "wrong_product_tab":
        return failure_message(
            outcome.task_id,
            "wrong_product_tab",
            phrase="Браузер открыл страницу другого товара — отправка остановлена.",
            action="Ничего не отправлено. Повтори попытку.",
        )

    if outcome.status == "needs_review":
        if outcome.last_error == "login_required":
            return failure_message(
                outcome.task_id,
                "login_required",
                action=(
                    "Окно Chrome уже открыто — войди в 1688 вручную, "
                    "закрой Chrome и повтори /negotiate_1688"
                ),
            )
        if outcome.last_error in {
            "product_not_usable",
            "help_button_not_found",
            "chat_button_not_found",
            "manual_action_required",
            "chat_open_failed",
            "chat_not_ready",
            "input_not_found",
            "input_insert_timeout",
            "message_insert_failed",
            "send_button_not_found",
            "send_click_ignored",
            "send_verify_timeout",
            "sent_text_mismatch",
            "send_not_verified",
            "send_failed",
        }:
            parts = [
                "⚠️ Не получилось: автоматическая отправка не прошла — нужна ручная проверка.",
                "✍️ Подготовленный текст (кит.):\n" + sent_zh,
            ]
            translation_note = _draft_translation_note()
            if translation_note:
                parts.append(translation_note)
            parts.append(f"Ничего не отправлено. Проверь заявку и повтори: /first {outcome.task_id}")
            parts.append(details_line(outcome.task_id, outcome.last_error or "unknown"))
            return "\n\n".join(part for part in parts if part)
        status_label = _negotiation_status_label_ru(outcome.status)
        parts = [
            "⚠️ Не получилось: нужна ручная проверка — сообщение не отправлено.",
            "✍️ Подготовленный текст (кит.):\n" + sent_zh,
        ]
        translation_note = _draft_translation_note()
        if translation_note:
            parts.append(translation_note)
        parts.append(f"Статус заявки: {status_label}. Повтори: /first {outcome.task_id} после проверки.")
        parts.append(details_line(outcome.task_id, outcome.last_error or "unknown"))
        return "\n\n".join(part for part in parts if part)

    status_label = _negotiation_status_label_ru(outcome.status)
    parts = [
        f"⏸ Пока ничего не отправлено — статус заявки: {status_label}.",
        "✍️ Подготовленный текст (кит.):\n" + sent_zh,
    ]
    translation_note = _draft_translation_note()
    if translation_note:
        parts.append(translation_note)
    return "\n\n".join(part for part in parts if part)


def _duration_line(duration_seconds: float | None) -> str:
    if duration_seconds is None:
        return ""
    try:
        seconds = float(duration_seconds)
    except (TypeError, ValueError):
        return ""
    if seconds < 0:
        return ""
    text = f"{seconds:.1f}".rstrip("0").rstrip(".")
    return f"Время: {text} с\n"


def _browser_start_technical_reason(outcome: object) -> str:
    candidates = [
        getattr(outcome, "browser_start_reason", None),
        getattr(outcome, "fallback_startup_error", None),
        getattr(outcome, "primary_startup_error", None),
    ]
    normalized = [str(item) for item in candidates if item]
    if "SessionNotCreatedException" in normalized:
        return "Chrome not reachable / SessionNotCreatedException"
    if "browser_start_timeout" in normalized:
        return "Chrome startup timed out"
    return normalized[0] if normalized else ""


def format_negotiation_status(task: object) -> str:
    supplier_chat_url = getattr(task, "supplier_chat_url", None)
    return (
        f"Заявка #{getattr(task, 'task_id')}\n"
        f"Статус: {_negotiation_status_label_ru(_status_text(getattr(task, 'status', 'unknown')))}\n"
        f"Товар: {_product_url(task)}\n"
        f"Ссылка на чат поставщика: {'сохранена' if supplier_chat_url else 'нет'}\n"
        f"Отправленное сообщение: {getattr(task, 'sent_message_zh', None) or ''}\n"
        f"Последняя ошибка: {getattr(task, 'last_error', None) or '—'}\n"
        f"Обновлено: {_datetime_text(getattr(task, 'updated_at', None))}"
    )


def format_negotiation_list(tasks: list[object], *, status_filter: str | None = None) -> str:
    if not tasks:
        return "Сохранённых переговоров пока нет."

    title = "Недавние переговоры:"
    if status_filter:
        title = f"Недавние переговоры ({status_filter}):"

    blocks = [title]
    for index, task in enumerate(tasks, start=1):
        task_id = getattr(task, "task_id")
        product_url = _product_url(task)
        blocks.append(
            f"{index}) Заявка #{task_id}\n"
            f"Статус: {_negotiation_status_label_ru(_status_text(getattr(task, 'status', 'unknown')))}\n"
            f"Товар 1688: {_offer_text(product_url)}\n"
            f"Ссылка: {_shorten(product_url, limit=86)}\n"
            f"Чат сохранён: {'да' if getattr(task, 'supplier_chat_url', None) else 'нет'}\n"
            f"Сообщение: {_shorten(getattr(task, 'sent_message_zh', None) or '', limit=48)}\n"
            f"Обновлено: {_datetime_short_text(getattr(task, 'updated_at', None))}\n\n"
            f"Подробнее: /negotiation_status {task_id}\n"
            f"Проверить ответ: /negotiation_check {task_id}"
        )
    return "\n\n".join(blocks)


def format_negotiation_check_result(outcome: NegotiationCheckOutcome) -> str:
    if outcome.status == "not_found":
        return f"Заявка #{outcome.task_id} не найдена."

    if outcome.status == "forbidden":
        return f"Заявка #{outcome.task_id} принадлежит другому пользователю."

    if outcome.manual_required and outcome.analysis is None:
        return (
            f"Заявка #{outcome.task_id}: не смог безопасно открыть и прочитать чат поставщика.\n"
            f"Техническая причина: {outcome.error or 'unknown'}.\n\n"
            "Ничего не отправлено."
        )

    analysis = outcome.analysis
    if analysis is None:
        return (
            f"Заявка #{outcome.task_id}: разбор не удался.\n"
            "Ничего не отправлено — попробуйте ещё раз позже."
        )

    if outcome.canonical_state_available:
        facts_text = _canonical_facts_text(analysis.extracted_facts)
        return (
            f"Заявка #{outcome.task_id}\n\n"
            "Кратко об ответе поставщика:\n"
            f"{analysis.supplier_reply_summary_ru}\n\n"
            "Что известно:\n"
            f"{facts_text}\n\n"
            "Ещё нужно уточнить:\n"
            f"{_list_text(list(outcome.actionable_fields))}\n\n"
            "Обещано позже (не срочно):\n"
            f"{_list_text(list(outcome.deferred_fields))}\n\n"
            "Риски:\n"
            f"{_list_text(analysis.risk_notes)}\n\n"
            "Рекомендация:\n"
            f"{analysis.recommended_next_step_ru or 'не указано'}\n"
            f"Решение: {_decision_label_ru(analysis.decision)}\n\n"
            "Черновик ответа на китайском:\n"
            f"{analysis.chinese_draft_reply or 'не нужен'}\n\n"
            "Ничего не отправлено."
        )

    if analysis.decision == "WAIT_FOR_SUPPLIER":
        return (
            f"Заявка #{outcome.task_id}: новых ответов поставщика пока нет.\n\n"
            "Ничего не отправлено — проверьте позже."
        )

    facts = analysis.extracted_facts
    return (
        f"Заявка #{outcome.task_id}\n\n"
        "Кратко об ответе поставщика:\n"
        f"{analysis.supplier_reply_summary_ru}\n\n"
        "Что удалось узнать:\n"
        f"Цена: {_fact_text(facts.get('price'), facts.get('currency'))}\n"
        f"Минимальный заказ: {_fact_text(facts.get('moq'))}\n"
        f"Скидка: {_fact_text(facts.get('discount'))}\n"
        f"Упаковка: {_fact_text(facts.get('packaging'))}\n"
        f"Вес: {_fact_text(facts.get('weight'))}\n"
        f"Фото/видео: {_fact_text(facts.get('photos'))}\n"
        f"Доставка: {_fact_text(facts.get('shipping'))}\n"
        f"Срок производства: {_fact_text(facts.get('production_time'))}\n\n"
        "Не хватает данных:\n"
        f"{_list_text(analysis.missing_info)}\n\n"
        "Риски:\n"
        f"{_list_text(analysis.risk_notes)}\n\n"
        "Рекомендация:\n"
        f"{analysis.recommended_next_step_ru}\n"
        f"Решение: {_decision_label_ru(analysis.decision)}\n"
        f"Уверенность: {analysis.confidence}\n\n"
        "Черновик ответа на китайском:\n"
        f"{analysis.chinese_draft_reply or 'не нужен'}\n\n"
        "Ничего не отправлено."
    )


def _fact_text(value: object, currency: object | None = None) -> str:
    if value is None or value == "":
        return "не указано"
    if currency:
        return f"{value} {currency}"
    return str(value)


def _canonical_facts_text(facts: dict[str, object]) -> str:
    if not facts:
        return "не указано"
    return "\n".join(f"- {key}: {_fact_text(value)}" for key, value in facts.items())


def _list_text(values: list[str]) -> str:
    if not values:
        return "—"
    return "\n".join(f"- {value}" for value in values)


def _status_text(status: object) -> str:
    return str(getattr(status, "value", status) or "unknown")


_NEGOTIATION_STATUS_LABELS_RU = {
    "sent": "отправлено, ждём ответа",
    "queued": "создаётся",
    "needs_review": "нужна проверка",
    "failed": "остановлена",
    "ready_for_user_decision": "ответ получен, нужно решение",
    "blocked_by_supplier": "поставщик отказал",
    "needs_manual_review": "нужна ручная проверка",
    "needs_more_info": "уточняем детали у поставщика",
    "waiting_supplier": "ждём ответ поставщика",
}


def _negotiation_status_label_ru(status: object) -> str:
    value = str(status or "").strip()
    return _NEGOTIATION_STATUS_LABELS_RU.get(value, value)


_DECISION_LABELS_RU = {
    "WAIT_FOR_SUPPLIER": "ждём ответа поставщика",
    "SEND_FOLLOW_UP": "отправить уточнение",
    "NEEDS_REVIEW": "нужна ручная проверка",
    "ASK_SUPPLIER": "спросить поставщика",
    "READY_TO_SEND": "можно отправлять",
}


def _decision_label_ru(decision: object) -> str:
    value = str(decision or "").strip()
    return _DECISION_LABELS_RU.get(value, value)


def _is_local_auth_link(auth_link: str | None) -> bool:
    parsed = urlparse(str(auth_link or "").strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}:
        return True
    if host.endswith((".localhost", ".local", ".test", ".invalid", ".example")):
        return True
    if "." not in host and ":" not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local or address.is_unspecified


def _is_public_https_auth_link(auth_link: str | None) -> bool:
    parsed = urlparse(str(auth_link or "").strip())
    return parsed.scheme.lower() == "https" and bool(parsed.hostname) and not _is_local_auth_link(auth_link)


def _is_invalid_url_telegram_error(exc: TelegramBadRequest) -> bool:
    text = str(getattr(exc, "message", exc) or "").lower()
    return ("button url" in text and "invalid" in text) or "wrong http url" in text


def _safe_auth_link_host(auth_link: str | None) -> str:
    parsed = urlparse(str(auth_link or "").strip())
    return (parsed.hostname or "missing").lower()


def _current_1688_auth_base_is_local() -> bool:
    return _is_local_auth_link(get_public_1688_auth_base_url() or "http://localhost:8000/auth/1688")


def _latest_auth_session_is_active(session: User1688SessionView) -> bool:
    status = str(session.latest_auth_session_status or "").strip()
    return status in {"created", "waiting_for_login"} and not session.latest_auth_session_is_expired


def _format_latest_auth_link_status(session: User1688SessionView) -> str:
    status = str(session.latest_auth_session_status or "").strip()
    if not status:
        return ""
    if session.latest_auth_session_is_expired or status == "expired":
        return "истекла"
    if status == "revoked":
        return "отозвана"
    if status == "failed":
        return "ошибка"
    if status == "connected":
        return "использована"
    if status in {"created", "waiting_for_login"}:
        expires_at = _datetime_short_text(session.latest_auth_session_expires_at)
        if expires_at:
            return f"активна до {expires_at}"
        return "активна"
    return status


def _one_line_text(value: object, *, max_length: int) -> str:
    text = str(value or "").strip().replace("\r", " ").replace("\n", " ")
    if len(text) > max_length:
        return text[: max_length - 3].rstrip() + "..."
    return text


def _product_url(task: object) -> str:
    return str(getattr(task, "product_url", None) or getattr(task, "supplier_url", "") or "")


def _supplier_text(task: object) -> str:
    for attr in ("supplier_name", "seller_name", "shop_name"):
        value = sanitize_text(getattr(task, attr, None), max_length=200)
        if value:
            return supplier_display_name(value)

    chat_url = str(getattr(task, "supplier_chat_url", None) or "")
    params = parse_qs(urlparse(chat_url).query)
    for key in ("targetLoginId", "loginId", "sellerLoginId", "touid"):
        values = params.get(key)
        if values:
            value = sanitize_text(unquote(values[0]), max_length=200)
            if value:
                return supplier_display_name(value)

    return _shorten(getattr(task, "supplier_url", None) or chat_url or "unknown", limit=100) or "unknown"


def _offer_id_for_pending_task(task: object) -> str:
    for value in (
        getattr(task, "product_url", None),
        getattr(task, "supplier_url", None),
        getattr(task, "supplier_chat_url", None),
    ):
        offer_id = _offer_id_from_url(str(value or ""))
        if offer_id:
            return offer_id
    return "unknown"


def _datetime_text(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(local_display_datetime(value).isoformat())
    return str(value or "")


def _datetime_short_text(value: object) -> str:
    strftime = getattr(value, "strftime", None)
    if callable(strftime):
        return str(local_display_datetime(value).strftime("%Y-%m-%d %H:%M"))
    text = _datetime_text(value).replace("T", " ")
    return text[:16] if text else ""


def _offer_text(product_url: str) -> str:
    return _offer_id_from_url(product_url) or "unknown"


def _offer_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        return path_match.group(1)
    query_match = re.search(r"(?:offerId|offer_id|itemId|item_id|id)=(\d+)", parsed.query)
    return query_match.group(1) if query_match else None


def _shorten(value: object, *, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _log_negotiation_list(*, telegram_id: int, count: int, status_filter: str) -> None:
    logger.info("[NEGOTIATION_LIST] telegram_user_id=%s", telegram_id)
    logger.info("[NEGOTIATION_LIST] count=%s", count)
    logger.info("[NEGOTIATION_LIST] status_filter=%s", status_filter)


def _log_negotiation_summary_empty(*, task_id: str) -> None:
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] task_id=%s", task_id)
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] task_loaded=false")
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] check_context_exists=false")
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] supplier_messages_count=0")
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] followup_messages_count=0")
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] browser_opened=false")
    _log_negotiation_summary("[NEGOTIATION_SUMMARY] message_sent=false")


def _log_negotiation_summary(message: str, *args: object) -> None:
    rendered = message % args if args else message
    logger.info(rendered)
    print(rendered, flush=True)


def _is_allowed_1688_url(url: str) -> bool:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return hostname == "1688.com" or hostname.endswith(".1688.com")


def _telegram_id(message: Message) -> int:
    if message.from_user:
        return message.from_user.id
    return message.chat.id


def _username(message: Message) -> str | None:
    return message.from_user.username if message.from_user else None
