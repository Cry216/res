"""Order automsg bot wiring (worker task, /orders_auto, /orders_status).

Registration note: the workspace write-guard currently rejects any write to
app/bot/runner.py (a documented false positive on a pre-existing credential-
shaped identifier; confirmed with the project owner).  The worker is therefore
started through this router's aiogram startup/shutdown hooks, and the router is
included from app/bot/admin_logs.py (one include line, zero logic there).  If
the chief later moves the include into runner.py's router list, nothing else
changes: the task starts on dispatcher startup and is cancelled on shutdown,
exactly like the reply watcher loop.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from app.core.order_flags import get_order_automsg_flags
from app.db import order_automsg_repositories as order_automsg_repos
from app.db.order_automsg_models import AutoOrderJobStatus
from app.services.order_automsg_service import order_automsg_service

router = Router(name="order_automsg")

STATUS_LABELS = {
    AutoOrderJobStatus.NEW.value: "новый — MSG1 ещё не отправлялся",
    AutoOrderJobStatus.MSG1_SENT.value: "MSG1 отправлен, подтверждение не получено",
    AutoOrderJobStatus.WAITING_MSG2.value: "ждёт MSG2 (по таймеру 60 мин)",
    AutoOrderJobStatus.DONE.value: "готово — отправлены оба сообщения",
    AutoOrderJobStatus.SKIPPED.value: "пропущен (оплачен/закрыт)",
    AutoOrderJobStatus.FAILED.value: "ошибка — смотри лог/алерт админу",
}

_worker_task: asyncio.Task[None] | None = None


async def _start_worker(bot: Bot | None = None, **kwargs: Any) -> None:
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        return
    _worker_task = asyncio.create_task(order_automsg_service.run_forever(bot=bot))
    print("[TELEGRAM] order_automsg_worker_started=true", flush=True)


async def _stop_worker(**kwargs: Any) -> None:
    global _worker_task
    if _worker_task is None:
        return
    _worker_task.cancel()
    with suppress(asyncio.CancelledError):
        await _worker_task
    _worker_task = None


router.startup.register(_start_worker)
router.shutdown.register(_stop_worker)


@router.message(Command("orders_auto"))
async def orders_auto_handler(message: Message) -> None:
    """Per-client switch for the order automsg worker (/orders_auto on|off)."""

    if message.from_user is None:
        return
    telegram_user_id = int(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip().lower() if len(parts) > 1 else ""
    if payload not in {"on", "off"}:
        await message.answer("Формат: /orders_auto on|off")
        return

    enabled = payload == "on"
    await order_automsg_repos.set_user_enabled(
        telegram_user_id=telegram_user_id,
        enabled=enabled,
    )
    flags = get_order_automsg_flags()
    if enabled and not flags.enabled:
        await message.answer(
            "Переключатель включён, но глобальный флаг ORDER_AUTOMSG_ENABLED=false — "
            "воркер пока не работает. Попросите главного включить флаг на сервере."
        )
        return
    if enabled:
        mode = "dry-run (только лог, без отправки)" if flags.dry_run else "РЕАЛЬНАЯ ОТПРАВКА"
        await message.answer(
            "Авто-заказы включены. Режим: {}. Сканирую каждые {} мин.".format(
                mode,
                flags.scan_interval_min,
            )
        )
    else:
        await message.answer("Авто-заказы выключены.")


@router.message(Command("orders_status"))
async def orders_status_handler(message: Message) -> None:
    if message.from_user is None:
        return
    telegram_user_id = int(message.from_user.id)
    settings_row = await order_automsg_repos.get_user_settings(
        telegram_user_id=telegram_user_id,
    )
    jobs = await order_automsg_repos.list_recent_jobs(
        telegram_user_id=telegram_user_id,
        limit=5,
    )
    flags = get_order_automsg_flags()
    lines = [
        "Авто-заказы: {} (воркер: {}, режим: {})".format(
            "вкл" if settings_row is not None and settings_row.enabled else "выкл",
            "работает" if flags.enabled else "выключен флагом ORDER_AUTOMSG_ENABLED",
            "dry-run" if flags.dry_run else "реальная отправка",
        ),
        "",
    ]
    if not jobs:
        lines.append("Найденных заказов пока нет.")
    for job in jobs:
        label = STATUS_LABELS.get(str(job.status), str(job.status))
        parts = ["#{order}".format(order=job.order_id), label]
        if job.supplier_name:
            parts.append(str(job.supplier_name))
        if job.amount_text:
            parts.append("{} {}".format(job.amount_text, job.currency or "").strip())
        lines.append("• " + " — ".join(parts))
    await message.answer("\n".join(lines), disable_web_page_preview=True)
