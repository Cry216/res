from __future__ import annotations

from aiogram import Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Message

router = Router(name="telegram_diagnostics")


@router.message()
async def debug_all_messages(message: Message) -> None:
    print(
        f"[TRACE] any_message chat_id={message.chat.id} "
        f"chat_type={message.chat.type} "
        f"from_user={message.from_user.id if message.from_user else None} "
        f"text={message.text!r}",
        flush=True,
    )
    raise SkipHandler
