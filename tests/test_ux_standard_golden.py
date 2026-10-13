"""Golden-тесты трёх эталонов docs/UX_STANDARD.md (версия 2026-10-12).

Эталоны: «Отправка (после подтверждения)», «Ответ поставщика (watch)»,
«Неудача».  Форматтеры обязаны воспроизводить их дословно — фиксированный
эмодзи-словарь, порядок секций и формулировки.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.bot.negotiation_1688 import format_send_1688_reply_result
from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.send_1688_reply_service import Send1688ReplyOutcome
from app.services.watch_1688_reply_service import format_watch_1688_reply_notification


def test_golden_send_confirmation_matches_standard():
    outcome = Send1688ReplyOutcome(
        task_id=57,
        final_result="sent",
        sent=True,
        message="您好，请问最低价格是多少？",
        sent_translation_ru="Здравствуйте, какая минимальная цена?",
        task=SimpleNamespace(
            supplier_name="Поставщик Х",
            seller_name=None,
            shop_name=None,
            product_url="https://detail.1688.com/offer/123456.html",
            supplier_url="",
        ),
    )
    text = format_send_1688_reply_result(outcome)
    expected = (
        "✅ Отправлено поставщику\n"
        "\n"
        "💬 Сообщение (кит.):\n"
        "您好，请问最低价格是多少？\n"
        "\n"
        "🌐 Перевод:\n"
        "Здравствуйте, какая минимальная цена?\n"
        "\n"
        "🏪 Поставщик Х · 📦 Заявка #57 · товар 123456\n"
        "\n"
        "✉️ Улетело после твоего подтверждения."
    )
    assert text == expected


def test_golden_watch_reply_notification_matches_standard():
    outcome = Check1688ReplyOutcome(
        task_id=57,
        final_result="reply_found",
        supplier_name="Поставщик Х",
        offer_id="123456",
        original_text="你好，可以发到哈萨克斯坦吗？",
        translation_ru="Здравствуйте, можете ли вы отправить в Казахстан?",
        summary_ru="Спрашивает про доставку в Казахстан.",
        suggested_reply_zh="您好，请问可以发货到哈萨克斯坦吗？谢谢。",
        draft_message_ru="Здравствуйте, можете ли вы отправить товар в Казахстан? Спасибо.",
    )
    text = format_watch_1688_reply_notification(outcome)
    expected = (
        "🔔 Поставщик ответил — заявка #57\n"
        "\n"
        "🏪 Поставщик Х · 📦 товар 123456\n"
        "\n"
        "💬 Его сообщение (кит.):\n"
        "你好，可以发到哈萨克斯坦吗？\n"
        "\n"
        "🌐 Перевод:\n"
        "Здравствуйте, можете ли вы отправить в Казахстан?\n"
        "\n"
        "🧠 Кратко: Спрашивает про доставку в Казахстан.\n"
        "\n"
        "✍️ Черновик ответа (кит.):\n"
        "您好，请问可以发货到哈萨克斯坦吗？谢谢。\n"
        "\n"
        "🌐 Перевод черновика:\n"
        "Здравствуйте, можете ли вы отправить товар в Казахстан? Спасибо.\n"
        "\n"
        "⏸ Пока ничего не отправлено.\n"
        "▶️ Отправить: /send_1688_reply 57"
    )
    assert text == expected


def test_golden_failure_matches_standard():
    outcome = Send1688ReplyOutcome(task_id=57, final_result="login_required")
    text = format_send_1688_reply_result(outcome)
    expected = (
        "⚠️ Не получилось: 1688 просит заново войти в аккаунт.\n"
        "\n"
        "Открой /connect_1688 и пройди вход.\n"
        "\n"
        "Детали: заявка #57 · причина: login_required"
    )
    assert text == expected
