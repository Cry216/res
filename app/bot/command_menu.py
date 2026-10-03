"""Client-facing Telegram command menu (Phase 3a-1d).

Every bot instance (including each cloned client bot) registers the same
client menu at startup via bot.set_my_commands, so a non-tech client
discovers the short commands without operator help and without BotFather
setup.  Operator commands (auto_1688_*, negotiation_mode, preflight,
diagnose, repair, revoke and all long canonical names) stay OFF the menu
but keep working as typed commands.
"""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import BotCommand

logger = logging.getLogger(__name__)


# Client journey order: start a deal, see your deals, check for answers,
# reply, manage drafts/data/summaries, control watches, connect 1688.
CLIENT_COMMAND_MENU_SPEC: tuple[tuple[str, str], ...] = (
    ("new", "Новая сделка: пришли ссылку на товар 1688 и что узнать"),
    ("my", "Мои сделки: список, слежки, что делает бот"),
    ("check", "Проверить поставщика: свежие ответы и черновик"),
    ("reply", "Отправить черновик ответа поставщику"),
    ("draft", "Показать текущий черновик ответа"),
    ("data", "Записать данные в заявку (количество, сроки, условия)"),
    ("summary", "Сводка по сделке: что выяснили"),
    ("list", "Список сделок"),
    ("watch", "Включить слежку за заявкой"),
    ("unwatch", "Выключить слежку за заявкой"),
    ("connect", "Подключить аккаунт 1688"),
)


def client_command_menu() -> list[BotCommand]:
    return [
        BotCommand(command=command, description=description)
        for command, description in CLIENT_COMMAND_MENU_SPEC
    ]


async def register_client_command_menu(bot: Bot) -> bool:
    """Best-effort menu registration; never blocks bot startup."""
    try:
        await bot.set_my_commands(client_command_menu())
    except Exception:
        logger.warning("client_command_menu_registration_failed", exc_info=True)
        return False
    return True
