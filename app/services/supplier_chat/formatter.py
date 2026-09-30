from __future__ import annotations

from typing import Protocol

from app.core.config import settings
from app.db.models import SupplierConversationMessage
from app.services.supplier_chat.state_service import SupplierChatState


class SupplierChatResultView(Protocol):
    supplier_message: str
    translated_text: str
    risk_level: str
    risk_notes: list[str]
    generated_reply: str
    next_step: str
    browser_error: str | None
    sent: bool
    send_blocked_reason: str | None


def format_supplier_intro() -> str:
    return (
        "1688 Supplier Chat\n\n"
        "Пришлите китайское сообщение поставщика или ссылку 1688. "
        "Я переведу, отмечу риски и подготовлю вежливый ответ на китайском.\n\n"
        "По умолчанию безопасный режим: бот ничего не отправляет без разрешения."
    )


def format_supplier_result(result: SupplierChatResultView) -> str:
    risk_notes = "\n".join(f"- {note}" for note in result.risk_notes)
    browser_note = f"\n\n{result.browser_error}" if result.browser_error else ""
    send_note = ""
    if result.sent:
        send_note = "\n\nОтправлено в чат 1688."
    elif result.send_blocked_reason:
        send_note = f"\n\nНе отправлено: {result.send_blocked_reason}"

    return (
        "🇨🇳 Сообщение продавца\n"
        f"{result.supplier_message or 'Сообщение не прочитано.'}\n\n"
        "📝 Перевод\n"
        f"{result.translated_text}\n\n"
        "⚠️ Риск\n"
        f"{result.risk_level}: {risk_notes}\n\n"
        "💬 Ответ на китайском\n"
        f"{result.generated_reply}\n\n"
        "➡️ Следующий шаг\n"
        f"{result.next_step}{send_note}{browser_note}"
    )


def format_browser_fallback() -> str:
    return (
        "Не удалось прочитать чат 1688. Возможно, нужно вручную открыть 1688 и войти в аккаунт. "
        "Пока можно вставить сообщение продавца сюда — я переведу и подготовлю ответ."
    )


def format_supplier_mode(state: SupplierChatState) -> str:
    supplier = state.supplier_url or "не выбран"
    auto_send = "включена для пользователя" if state.auto_send_enabled else "выключена"
    global_auto = "включен" if settings.auto_send_1688_messages else "выключен"
    dry_run = "включен" if settings.dry_run_1688_chat else "выключен"
    can_send = "да" if not settings.dry_run_1688_chat else "нет"

    return (
        "Режим 1688 Supplier Chat\n\n"
        f"Статус: {state.status}\n"
        f"Поставщик: {supplier}\n"
        f"Автоотправка пользователя: {auto_send}\n"
        f"Глобальный AUTO_SEND_1688_MESSAGES: {global_auto}\n"
        f"DRY_RUN_1688_CHAT: {dry_run}\n"
        f"Финальная отправка сейчас возможна: {can_send}"
    )


def format_autosend_status(state: SupplierChatState) -> str:
    if state.auto_send_enabled and (settings.dry_run_1688_chat or not settings.auto_send_1688_messages):
        return (
            "Автоотправка отмечена как включенная для пользователя, но глобальный безопасный режим не даст нажать Send.\n"
            f"DRY_RUN_1688_CHAT={settings.dry_run_1688_chat}, "
            f"AUTO_SEND_1688_MESSAGES={settings.auto_send_1688_messages}"
        )

    return "Автоотправка включена." if state.auto_send_enabled else "Автоотправка выключена."


def format_supplier_summary(rows: list[SupplierConversationMessage]) -> str:
    if not rows:
        return "Истории переговоров пока нет. Запустите /supplier_chat и пришлите сообщение поставщика."

    latest = rows[0]
    risks = [row.risk_level for row in rows if row.risk_level]
    high_count = sum(1 for risk in risks if risk == "HIGH")
    medium_count = sum(1 for risk in risks if risk == "MEDIUM")
    supplier = latest.supplier_url or latest.supplier_id or "ручной режим"

    recent_notes: list[str] = []
    for row in rows:
        for note in row.risk_notes or []:
            if note not in recent_notes:
                recent_notes.append(note)
            if len(recent_notes) >= 4:
                break
        if len(recent_notes) >= 4:
            break

    notes_text = "\n".join(f"- {note}" for note in recent_notes) if recent_notes else "- явных рисков мало"
    return (
        "Сводка по поставщику 1688\n\n"
        f"Поставщик: {supplier}\n"
        f"Сообщений в истории: {len(rows)}\n"
        f"Высоких рисков: {high_count}\n"
        f"Средних рисков: {medium_count}\n\n"
        f"Риски:\n{notes_text}"
    )
