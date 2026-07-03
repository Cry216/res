from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from app.browser.hello_1688 import run_hello_1688
from app.db.repositories import create_supplier_chat, get_latest_supplier_chat

router = Router()
logger = logging.getLogger(__name__)

URL_1688_RE = re.compile(r"(?:https?://)?[^\s<>]*1688\.com[^\s<>]*", flags=re.IGNORECASE)
BROWSER_PROFILE_BUSY_MESSAGE = (
    "Your 1688 browser profile is already open. Close the existing Chrome window for this bot profile, "
    "then try again. No message was sent."
)

_STATUS_LABELS: dict[str, str] = {
    "IN_PROGRESS": "В обработке (IN_PROGRESS). Поставщик еще не ответил.",
    "SENT": "Сообщение отправлено (SENT). Ожидаем ответ поставщика.",
    "FAILED": "Ошибка (FAILED).",
    "AUTH_REQUIRED": "Требуется авторизация (AUTH_REQUIRED). Откройте браузер и войдите вручную.",
}


@router.message(Command("hello_1688"))
async def hello_1688_handler(message: Message) -> None:
    """Handle /hello_1688 <url> — save task and launch browser in background."""
    telegram_id = _telegram_id(message)
    username = _username(message)
    payload = _command_payload(message.text)

    url = _extract_1688_url(payload)
    if not url:
        await message.answer(
            "Формат: /hello_1688 <ссылка на 1688>\n"
            "Пример: /hello_1688 https://detail.1688.com/offer/123456.html"
        )
        return

    # Save task to DB.
    chat = await create_supplier_chat(
        telegram_id=telegram_id,
        username=username,
        url=url,
    )

    await message.answer("Задача принята. Открываю браузер и пишу поставщику...")

    # Run browser task in the background so the handler returns immediately.
    bot: Bot = message.bot  # type: ignore[assignment]
    chat_tg_id = message.chat.id
    asyncio.create_task(
        _run_and_notify(
            bot=bot,
            chat_tg_id=chat_tg_id,
            telegram_user_id=telegram_id,
            url=url,
            chat_id=chat.id,
        )
    )


@router.message(Command("status_1688"))
async def status_1688_handler(message: Message) -> None:
    """Handle /status_1688 — show latest task status."""
    telegram_id = _telegram_id(message)
    chat = await get_latest_supplier_chat(telegram_id=telegram_id)

    if not chat:
        await message.answer("У вас пока нет задач. Используйте /hello_1688 <ссылка>.")
        return

    label = _STATUS_LABELS.get(chat.status, chat.status)
    error_line = f"\nОшибка: {chat.error_message}" if chat.error_message else ""
    await message.answer(
        f"Текущий статус: {label}{error_line}\n"
        f"URL: {chat.url}"
    )


# ---------------------------------------------------------------------------
# Background task
# ---------------------------------------------------------------------------

async def _run_and_notify(
    *,
    bot: Bot,
    chat_tg_id: int,
    telegram_user_id: int,
    url: str,
    chat_id: int,
) -> None:
    """Run the browser task and send the result back to Telegram."""
    try:
        result = await run_hello_1688(
            url=url,
            user_id=telegram_user_id,
        )

        if result.needs_auth:
            await bot.send_message(
                chat_tg_id,
                "🔒 Требуется ручной вход.\n"
                "Откройте браузер и авторизуйтесь на 1688, затем попробуйте ещё раз:\n"
                "/hello_1688 " + url,
            )
        elif result.message_sent:
            await bot.send_message(
                chat_tg_id,
                "✅ Сообщение «你好，在吗？» отправлено поставщику!\n"
                "Вкладка браузера оставлена открытой — можете продолжить диалог.\n"
                "Проверьте статус: /status_1688",
            )
        elif result.error == "browser_profile_busy":
            await bot.send_message(chat_tg_id, BROWSER_PROFILE_BUSY_MESSAGE)
        elif result.error == "chat_button_not_found":
            await bot.send_message(
                chat_tg_id,
                "⚠️ Кнопка чата (旺旺/客服) не найдена на странице товара.\n"
                "Возможно, страница изменилась или поставщик не подключил онлайн-чат.\n"
                "Попробуйте открыть страницу вручную.",
            )
        elif result.error in {"chat_input_not_found", "input_not_found"}:
            await bot.send_message(
                chat_tg_id,
                "⚠️ Чат открылся, но поле ввода не найдено.\n"
                "Возможно, интерфейс чата загрузился некорректно.\n"
                "Попробуйте ещё раз: /hello_1688 " + url,
            )
        elif result.error == "send_button_not_found":
            await bot.send_message(
                chat_tg_id,
                "⚠️ Сообщение набрано, но кнопка «Отправить» не найдена.\n"
                "Окно браузера открыто — попробуйте отправить вручную.",
            )
        elif result.error == "clicked_store_link":
            await bot.send_message(
                chat_tg_id,
                "⚠️ Бот промахнулся мимо кнопки чата и перешел на страницу магазина. "
                "Нужно обновить селекторы.",
            )
        else:
            await bot.send_message(
                chat_tg_id,
                f"❌ Не удалось отправить сообщение: {result.error}\n"
                "Попробуйте открыть страницу вручную.",
            )
    except Exception:
        logger.exception("hello_1688_background_task_failed user=%s", telegram_user_id)
        try:
            await bot.send_message(
                chat_tg_id,
                "Произошла ошибка при работе с браузером. Попробуйте позже.",
            )
        except Exception:
            logger.exception("hello_1688_notify_failed user=%s", telegram_user_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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


def _telegram_id(message: Message) -> int:
    if message.from_user:
        return message.from_user.id
    return message.chat.id


def _username(message: Message) -> str | None:
    return message.from_user.username if message.from_user else None
