from __future__ import annotations

import logging
import re

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.services.supplier_chat.formatter import (
    format_autosend_status,
    format_browser_fallback,
    format_supplier_intro,
    format_supplier_mode,
    format_supplier_result,
    format_supplier_summary,
)
from app.services.supplier_chat.browser_diagnostics_service import (
    BrowserDiagnostics,
    SupplierBrowserDiagnosticsService,
    format_browser_diagnostics,
)
from app.services.local_owner_log_service import local_owner_log_service
from app.services.supplier_chat.negotiation_service import (
    PreparedSupplierMessageResult,
    SupplierNegotiationService,
)
from app.services.supplier_chat.session_1688_service import format_1688_status, session_1688_service

router = Router()
logger = logging.getLogger(__name__)
supplier_chat_service = SupplierNegotiationService()
browser_diagnostics_service = SupplierBrowserDiagnosticsService()

SUPPLIER_SEND_APPROVE = "supplier_chat:send_approve"
SUPPLIER_SEND_CANCEL = "supplier_chat:send_cancel"
URL_1688_RE = re.compile(r"(?:https?://)?[^\s<>]*1688\.com[^\s<>]*", flags=re.IGNORECASE)


class SupplierActiveTextFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        text = message.text or ""
        if not text.strip() or text.lstrip().startswith("/"):
            return False
        return supplier_chat_service.get_state(_telegram_id_from_message(message)).status == "active"


@router.message(Command("supplier_chat"))
async def supplier_chat_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    username = _username_from_message(message)
    payload = _command_payload(message.text)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_chat",
        feature="supplier_chat",
        command="/supplier_chat",
        status="started" if not payload else "payload_received",
        mode="manual",
        sanitized_message=payload,
    )

    if not payload:
        await supplier_chat_service.start(telegram_id=telegram_id, username=username)
        await message.answer(format_supplier_intro())
        return

    url = _extract_1688_url(payload)
    if url:
        await _process_supplier_url(message, url)
        return

    await _process_supplier_message(message, payload)


@router.message(Command("supplier_summary"))
async def supplier_summary_handler(message: Message) -> None:
    rows = await supplier_chat_service.get_recent_history(telegram_id=_telegram_id_from_message(message))
    await message.answer(format_supplier_summary(rows))


@router.message(Command("supplier_browser_test"))
async def supplier_browser_test_handler(message: Message) -> None:
    payload = _command_payload(message.text)
    url = _extract_1688_url(payload) if payload else None
    if not url:
        await message.answer(format_browser_diagnostics(BrowserDiagnostics(requested_url=payload, error="invalid_1688_url")))
        return

    await message.answer(
        "Открываю видимый браузер 1688. Если появится логин или captcha, войдите вручную в этом окне. "
        "Бот ничего не отправляет в 1688."
    )
    diagnostics = await browser_diagnostics_service.run_browser_test(
        telegram_user_id=_telegram_id_from_message(message),
        url=url,
    )
    await message.answer(format_browser_diagnostics(diagnostics), disable_web_page_preview=True)


@router.message(Command("supplier_connect_1688"))
async def supplier_connect_1688_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    result = await session_1688_service.connect(telegram_id)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_connect_1688",
        feature="supplier_1688_session",
        command="/supplier_connect_1688",
        status="success" if result.success else "error",
        mode="browser",
        sanitized_error=result.error,
        metadata={"profile_path": str(result.profile_path) if result.profile_path else None},
    )
    await message.answer(result.message)


@router.message(Command("supplier_1688_status"))
async def supplier_1688_status_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    report = await session_1688_service.status(telegram_id)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type=(
            "captcha_checkpoint_detected"
            if report.status == "captcha_or_checkpoint"
            else "supplier_1688_status"
        ),
        feature="supplier_1688_session",
        command="/supplier_1688_status",
        status=report.status,
        mode="browser",
        metadata={
            "page_type": report.diagnostics.page_type,
            "browser_opened": report.diagnostics.browser_opened,
            "page_loaded": report.diagnostics.page_loaded,
        },
    )
    await message.answer(format_1688_status(report), disable_web_page_preview=True)


@router.message(Command("supplier_1688_refresh"))
async def supplier_1688_refresh_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    result = await session_1688_service.refresh(telegram_id)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_1688_refresh",
        feature="supplier_1688_session",
        command="/supplier_1688_refresh",
        status="success" if result.success else "error",
        mode="browser",
        sanitized_error=result.error,
        metadata={"profile_path": str(result.profile_path) if result.profile_path else None},
    )
    await message.answer(result.message)


@router.message(Command("supplier_1688_close"))
async def supplier_1688_close_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    result = await session_1688_service.close(telegram_id)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_1688_close",
        feature="supplier_1688_session",
        command="/supplier_1688_close",
        status="success" if result.success else "error",
        mode="browser",
        sanitized_error=result.error,
    )
    await message.answer(result.message)


@router.message(Command("supplier_1688_disconnect"))
async def supplier_1688_disconnect_handler(message: Message) -> None:
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_1688_disconnect_requested",
        feature="supplier_1688_session",
        command="/supplier_1688_disconnect",
        status="confirmation_required",
        mode="browser",
    )
    await message.answer(
        "Вы точно хотите удалить локальную сессию 1688? После этого нужно будет войти заново. "
        "Отправьте /supplier_1688_disconnect_confirm."
    )


@router.message(Command("supplier_1688_disconnect_confirm"))
async def supplier_1688_disconnect_confirm_handler(message: Message) -> None:
    telegram_id = _telegram_id_from_message(message)
    result = await session_1688_service.disconnect(telegram_id)
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_1688_disconnect_confirm",
        feature="supplier_1688_session",
        command="/supplier_1688_disconnect_confirm",
        status="success" if result.success else "error",
        mode="browser",
        sanitized_error=result.error,
    )
    await message.answer(result.message)


@router.message(Command("supplier_1688_help"))
async def supplier_1688_help_handler(message: Message) -> None:
    await message.answer(
        "1688 Supplier Chat Assistant\n\n"
        "- Вы входите в 1688 вручную в открытом браузере.\n"
        "- Бот не знает и не хранит пароль, SMS-коды, cookies, tokens или localStorage.\n"
        "- Сессия хранится только как локальный browser profile на этом компьютере.\n"
        "- /supplier_1688_close закрывает браузер, но не удаляет сессию.\n"
        "- /supplier_1688_disconnect удаляет локальную сессию только после подтверждения.\n"
        "- Captcha и проверки 1688 нужно проходить вручную в браузере.\n"
        "- Бот не делает платежи, заказы, изменения аккаунта или адресов.\n"
        "- По умолчанию сообщения в 1688 не отправляются автоматически."
    )


@router.message(Command("supplier_prepare_message"))
async def supplier_prepare_message_handler(message: Message) -> None:
    payload = _command_payload(message.text)
    parsed = _split_1688_url_and_request(payload)
    if not parsed:
        await message.answer("Формат: /supplier_prepare_message <1688_url> <request_text>")
        return

    url, request_text = parsed
    result = await supplier_chat_service.prepare_message_for_url(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        supplier_url=url,
        request_text=request_text,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_prepare_message",
        feature="supplier_chat",
        command="/supplier_prepare_message",
        status="success" if not result.blocked_reason else "blocked",
        mode="draft",
        supplier_url=result.supplier_url,
        safe_guard_result=result.blocked_reason,
        sanitized_message=result.generated_reply,
        sanitized_error=result.browser_error,
    )
    await message.answer(_format_prepared_message_result(result), disable_web_page_preview=True)


@router.message(Command("supplier_send_message"))
async def supplier_send_message_handler(message: Message) -> None:
    payload = _command_payload(message.text)
    parsed = _split_1688_url_and_request(payload)
    if not parsed:
        await message.answer("Формат: /supplier_send_message <1688_url> <request_text>")
        return

    url, request_text = parsed
    result = await supplier_chat_service.send_message_for_url(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        supplier_url=url,
        request_text=request_text,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_send_message",
        feature="supplier_chat",
        command="/supplier_send_message",
        status="success" if result.sent else "blocked",
        mode="send",
        supplier_url=result.supplier_url,
        safe_guard_result=result.blocked_reason,
        sanitized_message=result.generated_reply,
        sanitized_error=result.browser_error,
    )
    await message.answer(_format_prepared_message_result(result), disable_web_page_preview=True)


@router.message(Command("supplier_pause"))
async def supplier_pause_handler(message: Message) -> None:
    await supplier_chat_service.pause(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
    )
    await message.answer("1688 Supplier Chat на паузе. Для продолжения: /supplier_resume")


@router.message(Command("supplier_resume"))
async def supplier_resume_handler(message: Message) -> None:
    await supplier_chat_service.resume(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
    )
    await message.answer("1688 Supplier Chat снова активен. Пришлите сообщение поставщика или ссылку 1688.")


@router.message(Command("supplier_stop"))
async def supplier_stop_handler(message: Message) -> None:
    await supplier_chat_service.stop(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
    )
    await message.answer("1688 Supplier Chat остановлен. Для нового диалога: /supplier_chat")


@router.message(Command("supplier_autosend_on"))
async def supplier_autosend_on_handler(message: Message) -> None:
    state = await supplier_chat_service.set_auto_send(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        enabled=True,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="auto_send_toggled",
        feature="supplier_chat",
        command="/supplier_autosend_on",
        status="enabled",
        mode="manual",
    )
    await message.answer(format_autosend_status(state))


@router.message(Command("supplier_autosend_off"))
async def supplier_autosend_off_handler(message: Message) -> None:
    state = await supplier_chat_service.set_auto_send(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        enabled=False,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="auto_send_toggled",
        feature="supplier_chat",
        command="/supplier_autosend_off",
        status="disabled",
        mode="manual",
    )
    await message.answer(format_autosend_status(state))


@router.message(Command("supplier_mode"))
async def supplier_mode_handler(message: Message) -> None:
    state = supplier_chat_service.get_state(_telegram_id_from_message(message))
    await message.answer(format_supplier_mode(state))


@router.message(SupplierActiveTextFilter(), F.text)
async def supplier_active_text_handler(message: Message) -> None:
    text = message.text or ""
    url = _extract_1688_url(text)
    if url:
        await _process_supplier_url(message, url)
        return

    await _process_supplier_message(message, text)


@router.callback_query(F.data == SUPPLIER_SEND_APPROVE)
async def supplier_send_approve_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    result = await supplier_chat_service.approve_pending_send(
        telegram_id=_telegram_id_from_callback(callback),
        username=callback.from_user.username if callback.from_user else None,
    )
    if callback.message:
        await callback.message.answer(result.message)


@router.callback_query(F.data == SUPPLIER_SEND_CANCEL)
async def supplier_send_cancel_callback(callback: CallbackQuery) -> None:
    await callback.answer("Отправка отменена.", show_alert=False)
    supplier_chat_service.clear_pending_reply(_telegram_id_from_callback(callback))
    if callback.message:
        await callback.message.answer("Ответ не отправлен. Его можно скопировать вручную из сообщения выше.")


async def _process_supplier_message(message: Message, text: str) -> None:
    result = await supplier_chat_service.process_manual_message(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        message_text=text,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_message_processed",
        feature="supplier_chat",
        command="/supplier_chat",
        status="success",
        mode="manual",
        supplier_url=result.supplier_url,
        risk_level=result.risk_level,
        sanitized_message=text,
    )
    await message.answer(format_supplier_result(result))


async def _process_supplier_url(message: Message, url: str) -> None:
    await message.answer("Открываю 1688. Если нужно, войдите в аккаунт в открывшемся браузере.")
    result = await supplier_chat_service.process_supplier_url(
        telegram_id=_telegram_id_from_message(message),
        username=_username_from_message(message),
        supplier_url=url,
    )
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="supplier_url_processed",
        feature="supplier_chat",
        command="/supplier_chat",
        status="fallback" if result.fallback_to_manual else "success",
        mode="browser",
        supplier_url=url,
        risk_level=result.risk_level,
        sanitized_error=result.browser_error,
    )
    if result.fallback_to_manual:
        await message.answer(format_browser_fallback())
        return

    await message.answer(
        format_supplier_result(result),
        reply_markup=_send_approval_keyboard() if result.approval_required else None,
    )


def _send_approval_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Отправить в 1688", callback_data=SUPPLIER_SEND_APPROVE),
                InlineKeyboardButton(text="Не отправлять", callback_data=SUPPLIER_SEND_CANCEL),
            ]
        ]
    )


def _command_payload(text: str | None) -> str:
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _extract_1688_url(text: str) -> str | None:
    match = URL_1688_RE.search(text.strip())
    if not match:
        return None
    url = match.group(0).rstrip(").,]")
    if not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def _split_1688_url_and_request(text: str) -> tuple[str, str] | None:
    match = URL_1688_RE.search((text or "").strip())
    if not match:
        return None

    raw_url = match.group(0).rstrip(").,]")
    if not raw_url.lower().startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"

    request_text = (text[: match.start()] + " " + text[match.end() :]).strip()
    if not request_text:
        return None
    return raw_url, request_text


def _format_prepared_message_result(result: PreparedSupplierMessageResult) -> str:
    status = "Черновик подготовлен"
    if result.status == "manual_required":
        status = "Нужны действия вручную — бот не смог вставить текст сам"
    elif result.sent:
        status = "Сообщение отправлено"
    elif result.blocked_reason:
        status = f"Заблокировано: {result.blocked_reason}"
    elif result.draft_filled:
        status = "Черновик вставлен в браузере"
    elif result.browser_error:
        status = f"Браузерная отправка пока не готова: {result.browser_error}"

    send_note = ""
    if not result.sent:
        send_note = "\n\nКнопку Send не нажимал."

    if result.status == "manual_required":
        supplier_message = result.message_for_supplier or result.generated_reply or ""
        reason = (
            result.manual_required_reason
            or result.browser_error
            or "не нашёл поле ввода в чате 1688 — скопируйте сообщение вручную"
        )
        return (
            "Нужны действия вручную — бот не смог вставить текст сам.\n\n"
            f"Ссылка 1688: {result.supplier_url}\n\n"
            "Сообщение для поставщика:\n"
            "```\n"
            f"{supplier_message}\n"
            "```\n\n"
            f"Причина: {reason}\n\n"
            "Что дальше:\n"
            f"{result.next_step}{send_note}"
        )

    return (
        f"{status}\n\n"
        f"1688 URL: {result.supplier_url}\n\n"
        "Китайское сообщение:\n"
        f"{result.generated_reply or 'Сообщение не сгенерировано.'}\n\n"
        "Следующий шаг:\n"
        f"{result.next_step}{send_note}"
    )


def _telegram_id_from_message(message: Message) -> int:
    if message.from_user:
        return message.from_user.id
    return message.chat.id


def _telegram_id_from_callback(callback: CallbackQuery) -> int:
    if callback.from_user:
        return callback.from_user.id
    if callback.message:
        return callback.message.chat.id
    return 0


def _username_from_message(message: Message) -> str | None:
    return message.from_user.username if message.from_user else None
