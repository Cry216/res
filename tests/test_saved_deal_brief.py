from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

from app.bot.negotiation_1688 import (
    format_check_1688_reply_result,
    format_pending_1688_reply_result,
)
from app.services.check_1688_reply_service import Check1688ReplyOutcome


EXACT_SUPPLIER_REPLY = (
    "您好，包装尺寸30×20×12cm，毛重0.8kg，每箱40双，今天发货。"
    "运费按实际下单时系统计算为准哦。"
)
WRAPPED_SUPPLIER_REPLY = (
    "义乌市丽影鞋行:小小\n"
    "2026-07-04 16:06:30\n"
    f"{EXACT_SUPPLIER_REPLY}\n"
    "智能客户专员"
)
SUPPLIER_HASH = "supplier-hash-task-2"
STALE_DRAFT = "您好，请提供包装尺寸、毛重和每箱数量，并确认发货时间和运费。谢谢。"
STALE_NOISE = "7天无理由"
STALE_SUMMARY = (
    "Поставщик ответил, но не ответил на запрошенные детали: стоимость доставки в Казахстан, "
    "срок отправки, упаковка, вес."
)
STALE_RECOMMENDATION = (
    "Запросить только недостающие детали из исходной задачи: стоимость доставки в Казахстан, "
    "срок отправки, упаковка, вес."
)


def _stale_task() -> SimpleNamespace:
    pending = {
        "suggested_reply_text": STALE_DRAFT,
        "supplier_message_hash": SUPPLIER_HASH,
        "context_hash": SUPPLIER_HASH,
        "supplier_reply_text": STALE_NOISE,
        "supplier_messages": [{"text": STALE_NOISE}],
        "sent": False,
    }
    return SimpleNamespace(
        task_id=2,
        supplier_name="Supplier 2",
        offer_id="offer-2",
        negotiation_memory_json={
            "box_dimensions": "30 x 20 x 12 cm",
            "unanswered_fields": ["unit_weight", "pieces_per_box", "lead_time"],
            "evidence": {
                "box_dimensions": [
                    {
                        "value": "30 x 20 x 12 cm",
                        "source": "supplier_message",
                        "text": WRAPPED_SUPPLIER_REPLY,
                        "confidence": 0.96,
                    }
                ]
            },
            "confidence": {"box_dimensions": 0.96},
        },
        last_supplier_messages_json=[{"text": STALE_NOISE}],
        last_check_result_json={
            "final_result": "no_new_reply",
            "newest_incoming_hash": SUPPLIER_HASH,
            "last_seen_supplier_message_hash": SUPPLIER_HASH,
            "newest_incoming_text": STALE_NOISE,
            "translation_ru": "Пока нет данных",
            "supplier_reply_summary_ru": STALE_SUMMARY,
            "recommended_next_step_ru": STALE_RECOMMENDATION,
            "negotiation_memory_context": {
                "known_facts": {"box_dimensions": "30 x 20 x 12 cm"},
            },
            "negotiation_memory_missing_fields": [
                "unit_weight",
                "box_dimensions",
                "pieces_per_box",
                "lead_time",
            ],
            "draft_explanation_ru": "Уточняем вес, коробку и срок отправки.",
            "deal_brief": {
                "context_hash": SUPPLIER_HASH,
                "translation_ru": "Пока нет данных",
                "summary_ru": STALE_SUMMARY,
                "known_facts": {"box_dimensions": "30 x 20 x 12 cm"},
                "missing_fields": ["unit_weight", "pieces_per_box", "lead_time"],
                "recommended_next_step_ru": STALE_RECOMMENDATION,
                "suggested_reply_zh": STALE_DRAFT,
            },
        },
        pending_suggested_reply_json=pending,
    )


def _assert_rebuilt_exact_reply_brief(text: str) -> None:
    assert "размер упаковки 30×20×12 см" in text
    assert "вес брутто 0.8 кг" in text
    assert "40 пар в коробке" in text
    assert "отправка сегодня" in text
    assert "рассчитывается системой при фактическом оформлении заказа" in text
    assert "- Размеры коробки / упаковки: 30×20×12 см" in text
    assert "- Вес брутто: 0.8 кг" in text
    assert "- Количество в коробке: 40 пар" in text
    assert "- Срок отправки: сегодня" in text
    assert "- Доставка/стоимость доставки: рассчитывается системой при оформлении заказа" in text

    changed_section = _section(text, "Что изменилось:", "Известно:")
    for answered_fact in (
        "размер упаковки 30×20×12 см",
        "вес брутто 0.8 кг",
        "40 пар в коробке",
        "отправка сегодня",
        "рассчитывается системой при фактическом оформлении заказа",
    ):
        assert answered_fact in changed_section
    assert "не ответил" not in changed_section
    for answered_topic in ("срок отправки", "упаковка", "вес"):
        assert f"не ответил на {answered_topic}" not in changed_section

    missing_section = text.split("Неизвестно / нужно дожать:\n", 1)[1].split("\n\nРиски:", 1)[0]
    for answered_label in (
        "Вес единицы",
        "Вес брутто",
        "Размеры коробки",
        "Количество в коробке",
        "Срок производства/отправки",
    ):
        assert answered_label not in missing_section

    russian_draft = text.split("Черновик на русском:\n", 1)[1].split(
        "\n\nСообщение поставщику на китайском:", 1
    )[0]
    chinese_draft = text.split("Сообщение поставщику на китайском:\n", 1)[1]
    for repeated_ru in ("вес одной единицы", "размер коробки", "количество штук в коробке", "срок производства"):
        assert repeated_ru not in russian_draft
    for repeated_zh in ("包装尺寸", "外箱尺寸", "毛重", "单件重量", "每箱", "发货时间"):
        assert repeated_zh not in chinese_draft

    recommendation = _section(text, "Рекомендуемое действие:", "Черновик на русском:")
    assert "возможность прямой отправки в Казахстан" in recommendation
    for repeated_ru in (
        "срок производства или отправки",
        "размер коробки",
        "количество штук в коробке",
        "вес одной единицы товара",
    ):
        assert repeated_ru not in recommendation
    assert STALE_SUMMARY not in text
    assert STALE_RECOMMENDATION not in text
    assert STALE_DRAFT not in text


def _section(text: str, heading: str, next_heading: str) -> str:
    return text.split(f"{heading}\n", 1)[1].split(f"\n\n{next_heading}", 1)[0]


def test_pending_reply_rebuilds_stale_saved_deal_brief_without_writes() -> None:
    task = _stale_task()
    before = deepcopy(task.__dict__)

    text = format_pending_1688_reply_result(
        task_id=2,
        task=task,
        pending=task.pending_suggested_reply_json,
    )

    _assert_rebuilt_exact_reply_brief(text)
    assert task.__dict__ == before
    assert "Браузер не открывался. Сообщение поставщику не отправлялось." in text


def test_no_new_reply_shows_same_rebuilt_saved_deal_brief_without_writes() -> None:
    task = _stale_task()
    before = deepcopy(task.__dict__)
    outcome = Check1688ReplyOutcome(
        task_id=2,
        final_result="no_new_reply",
        task=task,
        original_text=EXACT_SUPPLIER_REPLY,
    )

    text = format_check_1688_reply_result(outcome)

    assert text.startswith(
        "Новых ответов после последней проверки нет. Показываю последний сохранённый разбор."
    )
    _assert_rebuilt_exact_reply_brief(text)
    pending_text = format_pending_1688_reply_result(
        task_id=2,
        task=task,
        pending=task.pending_suggested_reply_json,
    )
    for heading, next_heading in (
        ("Что изменилось:", "Известно:"),
        ("Рекомендуемое действие:", "Черновик на русском:"),
    ):
        assert _section(text, heading, next_heading) == _section(pending_text, heading, next_heading)
    assert task.__dict__ == before
    assert "Браузер не открывался." not in text
    assert "Сообщение поставщику не отправлялось." in text


def test_no_new_reply_without_saved_context_keeps_existing_fallback() -> None:
    task = SimpleNamespace(
        negotiation_memory_json=None,
        last_supplier_messages_json=None,
        last_check_result_json=None,
        pending_suggested_reply_json=None,
    )
    outcome = Check1688ReplyOutcome(
        task_id=2,
        final_result="no_new_reply",
        task=task,
        original_text=None,
    )

    text = format_check_1688_reply_result(outcome)

    assert "Status: no_new_reply" in text
    assert "Chat opened successfully, but there is no new supplier reply yet." in text
    assert "Показываю последний сохранённый разбор" not in text
