"""UX-стандарт сообщений бота: карта технических причин → человеческие фразы.

Источник правил: docs/UX_STANDARD.md (версия 2026-10-12).
Технические коды показываются клиенту только в строке «Детали:»,
основной текст — человеческая фраза и следующий шаг.
"""
from __future__ import annotations

DETAILS_LINE_PREFIX = "Детали:"

# Показывается вместо секции перевода, когда контент китайский, а перевод
# не сохранён (старые записи до ввода UX-стандарта).
OLD_TRANSLATION_NOTE_RU = "🌐 Перевод для старых заявок недоступен."

# (человеческая фраза, следующий шаг). Эмодзи не входят: заголовок
# «⚠️ Не получилось: …» добавляет обёртка неудачи. Коды из карты стандарта —
# browser_start_failed, browser_profile_busy, supplier_chat_url_missing,
# chat_open_failed / chat_not_loaded_retry_later, login_required / needs_auth,
# approval_required; остальные коды добавлены в том же стиле для поверхностей,
# у которых есть свои технические причины вне карты.
_HUMAN_ERROR_MAP: dict[str, tuple[str, str]] = {
    "browser_start_failed": (
        "Не удалось открыть браузер.",
        "Попробуй ещё раз через пару минут — если повторится, напиши мне позже.",
    ),
    "browser_profile_busy": (
        "Браузер сейчас занят другой задачей.",
        "Подожди минуту и повтори.",
    ),
    "supplier_chat_url_missing": (
        "У этой заявки ещё нет чата с поставщиком.",
        "Сначала отправь первое сообщение: /send_1688_initial <id>",
    ),
    "supplier_chat_url_invalid": (
        "Ссылка на чат с поставщиком не работает.",
        "Запусти восстановление ссылки: /repair_1688_chat_url <id>",
    ),
    "chat_open_failed": (
        "Чат не открылся с первого раза.",
        "Попробуй ещё раз через пару минут.",
    ),
    "chat_not_loaded": (
        "Чат не открылся с первого раза.",
        "Попробуй ещё раз через пару минут.",
    ),
    "chat_not_ready": (
        "Чат не открылся с первого раза.",
        "Попробуй ещё раз через пару минут.",
    ),
    "chat_not_loaded_retry_later": (
        "Чат не открылся с первого раза.",
        "Попробуй ещё раз через пару минут.",
    ),
    "login_required": (
        "1688 просит заново войти в аккаунт.",
        "Открой /connect_1688 и пройди вход.",
    ),
    "needs_auth": (
        "1688 просит заново войти в аккаунт.",
        "Открой /connect_1688 и пройди вход.",
    ),
    "manual_action_required": (
        "1688 просит подтвердить, что ты человек (проверка или капча).",
        "Пройди проверку в открытом браузере и повтори.",
    ),
    "extraction_failed": (
        "Не смог прочитать переписку с поставщиком.",
        "Попробуй ещё раз через пару минут.",
    ),
    "browser_session_died_before_product_open": (
        "Окно браузера закрылось до открытия товара.",
        "Закрой лишние окна Chrome и повтори команду.",
    ),
    "browser_version_mismatch": (
        "Служебный драйвер не совпадает с версией Chrome.",
        "Обнови Chrome и повтори попытку.",
    ),
    "automation_timeout": (
        "Не успел закончить за отведённое время.",
        "Повтори попытку — обычно со второго раза успевает.",
    ),
}

# Действие по умолчанию, когда причина не из карты.
GENERIC_FAILURE_ACTION_RU = (
    "Попробуй ещё раз через пару минут — если повторится, напиши мне позже."
)


def human_error_pair(reason: object) -> tuple[str, str] | None:
    """(человеческая фраза, следующий шаг) для технического кода или None."""

    key = str(reason or "").strip()
    if not key:
        return None
    return _HUMAN_ERROR_MAP.get(key)


def details_line(task_id: object, reason: object) -> str:
    """Строка деталей эталона неудачи: заявка + технический код для поддержки."""

    code = str(reason or "").strip() or "unknown"
    try:
        task_number = int(task_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        task_number = str(task_id or "?")
    return f"{DETAILS_LINE_PREFIX} заявка #{task_number} · причина: {code}"


def failure_message(
    task_id: object,
    reason: object,
    *,
    phrase: str | None = None,
    action: str | None = None,
) -> str:
    """Эталон неудачи: заголовок → что делать → строка «Детали»."""

    mapped = human_error_pair(reason)
    shown_phrase = phrase or (mapped[0] if mapped else "Запрос не выполнен.")
    shown_action = action or (mapped[1] if mapped else GENERIC_FAILURE_ACTION_RU)
    lines = [f"⚠️ Не получилось: {shown_phrase}"]
    if shown_action:
        lines.append("")
        lines.append(shown_action)
    lines.append("")
    lines.append(details_line(task_id, reason))
    return "\n".join(lines)


def contains_chinese(text: object) -> bool:
    """Есть ли в тексте китайские иероглифы (для примечания о старых переводах)."""

    value = str(text or "")
    return any("\u4e00" <= char <= "\u9fff" for char in value)
