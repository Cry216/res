from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from app.db.repositories import get_latest_supplier_chat


router = Router()

_STATUS_LABELS: dict[str, str] = {
    "IN_PROGRESS": "В обработке (IN_PROGRESS). Поставщик ещё не ответил.",
    "SENT": "Сообщение отправлено (SENT). Ожидаем ответ поставщика.",
    "FAILED": "Ошибка (FAILED).",
    "AUTH_REQUIRED": "Требуется ручная авторизация (AUTH_REQUIRED).",
}


@router.message(Command("hello_1688"))
async def hello_1688_handler(message: Message) -> None:
    """Deprecated fail-closed entry point; it never starts a browser or sender."""

    await message.answer(
        "Команда /hello_1688 отключена: прямая отправка без подтверждения запрещена.\n"
        "Используйте /new <ссылка_1688> <условия>. Бот создаст черновик, а отправка "
        "потребует отдельного подтверждения."
    )


@router.message(Command("status_1688"))
async def status_1688_handler(message: Message) -> None:
    telegram_id = message.from_user.id if message.from_user else message.chat.id
    chat = await get_latest_supplier_chat(telegram_id=telegram_id)
    if not chat:
        await message.answer(
            "У вас пока нет старых задач /hello_1688. Для новой заявки используйте /new."
        )
        return
    label = _STATUS_LABELS.get(chat.status, chat.status)
    error_line = f"\nОшибка: {chat.error_message}" if chat.error_message else ""
    await message.answer(f"Текущий статус старой задачи: {label}{error_line}")
