from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from os import getenv
from urllib.parse import urlsplit, urlunsplit

from aiogram import Bot, Dispatcher

from app.bot.admin_logs import router as admin_logs_router
from app.bot.command_menu import register_client_command_menu
from app.bot.diagnostics import router as diagnostics_router
from app.bot.handlers import router
from app.bot.hello_1688 import router as hello_1688_router
from app.bot.label_sorter import router as label_sorter_router
from app.bot.negotiation_1688 import router as negotiation_1688_router
from app.bot.supplier_chat import router as supplier_chat_router
from app.core.config import settings, validate_bot_token
from app.core.logging import configure_logging
from app.db.session import init_db
from app.services.watch_1688_reply_service import watch_1688_reply_service
from src.handlers.negotiator import router as negotiator_router


logger = logging.getLogger(__name__)


def _sanitize_url_for_logging(value: str) -> str:
    raw_value = str(value or "").strip()
    if not raw_value:
        return "<missing>"

    try:
        parsed = urlsplit(raw_value)
        if not parsed.scheme:
            return raw_value

        hostname = parsed.hostname or ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        try:
            port = f":{parsed.port}" if parsed.port is not None else ""
        except ValueError:
            port = ""
        credentials = "***@" if parsed.username is not None or parsed.password is not None else ""
        netloc = f"{credentials}{hostname}{port}" if parsed.netloc else ""
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except (TypeError, ValueError):
        return "<configured>"


def _log_instance_configuration() -> None:
    public_auth_base_url = settings.public_1688_auth_base_url
    taskiq_queue_name = getenv("TASKIQ_QUEUE_NAME", "supplier-negotiations").strip() or "supplier-negotiations"
    logger.info("bot_instance_name=%s", settings.bot_instance_name)
    logger.info("database_url=%s", _sanitize_url_for_logging(settings.database_url))
    logger.info("local_owner_log_db_path=%s", settings.local_owner_log_db_path)
    logger.info("exports_dir=%s", settings.exports_dir)
    logger.info("public_1688_auth_base_url=%s", public_auth_base_url or "<missing>")
    logger.info("redis_url=%s", _sanitize_url_for_logging(settings.redis_url))
    logger.info("taskiq_queue_name=%s", taskiq_queue_name)
    if not public_auth_base_url:
        logger.warning(
            "PUBLIC_1688_AUTH_BASE_URL is missing; 1688 auth links may point to localhost "
            "and may not work externally"
        )


async def main() -> None:
    configure_logging()
    bot_token = validate_bot_token(settings.bot_token)
    _log_instance_configuration()
    await init_db()

    bot = Bot(token=bot_token)
    me = await bot.get_me()
    print(f"[TELEGRAM] bot_id={me.id}", flush=True)
    print(f"[TELEGRAM] bot_username={me.username or 'unknown'}", flush=True)
    print(f"[TELEGRAM] bot_first_name={me.first_name or 'unknown'}", flush=True)
    menu_registered = await register_client_command_menu(bot)
    print(f"[TELEGRAM] client_command_menu_registered={str(menu_registered).lower()}", flush=True)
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
