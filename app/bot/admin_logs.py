from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from app.services.local_owner_log_service import local_owner_log_service

router = Router()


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
        await message.answer("Локальных audit logs пока нет.")
        return

    lines = ["Последние owner audit logs:"]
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
        await message.answer("Не удалось экспортировать локальные audit logs.")
        return
    await message.answer(f"Audit logs exported locally:\n{path}")


@router.message(Command("admin_export_supplier_chats"))
async def admin_export_supplier_chats_handler(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("Недостаточно прав.")
        return

    path = await local_owner_log_service.export_supplier_conversations()
    if not path:
        await message.answer("Не удалось экспортировать supplier conversations.")
        return
    await message.answer(f"Supplier conversations exported locally:\n{path}")


def _is_admin(message: Message) -> bool:
    return local_owner_log_service.is_admin(_telegram_id_from_message(message))


def _telegram_id_from_message(message: Message) -> int:
    if message.from_user:
        return message.from_user.id
    return message.chat.id
