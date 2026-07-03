from __future__ import annotations

import asyncio
from contextlib import suppress

from aiogram import Bot, Dispatcher

from app.bot.admin_logs import router as admin_logs_router
from app.bot.diagnostics import router as diagnostics_router
from app.bot.handlers import router
from app.bot.hello_1688 import router as hello_1688_router
from app.bot.label_sorter import router as label_sorter_router
from app.bot.negotiation_1688 import router as negotiation_1688_router
from app.bot.supplier_chat import router as supplier_chat_router
from app.core.config import settings, validate_bot_token
from app.core.logging import configure_logging
from app.services.watch_1688_reply_service import watch_1688_reply_service
from src.handlers.negotiator import router as negotiator_router


def _mask_token(token: str) -> str:
    if len(token) <= 12:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


async def main() -> None:
    configure_logging()
    bot_token = validate_bot_token(settings.bot_token)
    print(f"[TELEGRAM] loaded_token_masked={_mask_token(bot_token)}", flush=True)
    try:
        from app.db.session import init_db

        await init_db()
    except Exception:
        pass

    bot = Bot(token=bot_token)
    me = await bot.get_me()
    print(f"[TELEGRAM] bot_id={me.id}", flush=True)
    print(f"[TELEGRAM] bot_username={me.username or 'unknown'}", flush=True)
    print(f"[TELEGRAM] bot_first_name={me.first_name or 'unknown'}", flush=True)
    dispatcher = Dispatcher()
    router_names = [
        ("app.bot.diagnostics.router", diagnostics_router),
        ("app.bot.hello_1688.router", hello_1688_router),
        ("app.bot.label_sorter.router", label_sorter_router),
        ("app.bot.negotiation_1688.router", negotiation_1688_router),
        ("app.bot.supplier_chat.router", supplier_chat_router),
        ("app.bot.admin_logs.router", admin_logs_router),
        ("src.handlers.negotiator.router", negotiator_router),
        ("app.bot.handlers.router", router),
    ]
    for router_name, included_router in router_names:
        dispatcher.include_router(included_router)
        print(f"[TELEGRAM] router_included={router_name}", flush=True)
    print("[TELEGRAM] negotiate_1688_handler_registered=true", flush=True)
    print("[TELEGRAM] ping_handler_registered=true", flush=True)

    await bot.delete_webhook(drop_pending_updates=True)
    print("[TELEGRAM] webhook_deleted=true", flush=True)
    print("[TELEGRAM] polling_starting=true", flush=True)
    watch_task = asyncio.create_task(watch_1688_reply_service.run_forever(bot=bot))
    print(
        f"[TELEGRAM] watch_1688_reply_started=true interval_seconds={watch_1688_reply_service.interval_seconds}",
        flush=True,
    )
    try:
        await dispatcher.start_polling(bot)
    finally:
        watch_task.cancel()
        with suppress(asyncio.CancelledError):
            await watch_task
