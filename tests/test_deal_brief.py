from types import SimpleNamespace

from app.bot.deal_brief import format_1688_deal_brief


def test_deal_brief_uses_guarded_read_model_and_exact_approval_command() -> None:
    outcome = SimpleNamespace(
        task_id=81,
        translation_ru="Цена 43 юаня за штуку, отправка через склад в Китае возможна.",
        summary_ru="Поставщик подтвердил цену и маршрут доставки через китайский склад.",
        known_facts={
            "unit_price": 43,
            "currency": "CNY",
            "quantity_context": "20 pieces",
            "china_forwarder_shipping": True,
            "lead_time": "3-5 days",
        },
        analysis_facts={"packaging": None, "shipping": "China warehouse"},
        missing_fields=("box_dimensions", "pieces_per_box", "domestic_shipping_cost"),
        risk_notes=(),
        recommended_next_step_ru="Уточнить только оставшиеся параметры упаковки и доставки.",
        reasoning_summary="Deterministic negotiation memory limited the draft to unresolved fields.",
        draft_explanation_fields=("box_dimensions", "pieces_per_box", "domestic_shipping_cost"),
        suggested_reply_zh="您好，请提供外箱尺寸，并确认每箱数量和国内运费。谢谢。",
    )

    text = format_1688_deal_brief(outcome)

    assert text.startswith("Поставщик ответил — заявка #81")
    assert "- Цена за единицу: 43 CNY" in text
    assert "- Отправка на склад/карго в Китае: да" in text
    assert "- Размеры коробки" in text
    assert "- Количество в коробке" in text
    assert "- Доставка по Китаю" in text
    assert "Явных рисков в новом ответе не найдено." in text
    assert "размеры упаковки/коробки" in text
    assert "количество товара в коробке" in text
    assert "стоимость доставки по Китаю" in text
    assert outcome.suggested_reply_zh in text
    assert text.endswith("/send_1688_reply 81")


def test_deal_brief_degrades_without_fabricating_missing_data() -> None:
    outcome = SimpleNamespace(task_id=45)

    text = format_1688_deal_brief(outcome)

    assert "Ответ поставщика на русском:\nПока нет данных" in text
    assert "Что изменилось:\nПока нет данных" in text
    assert "Известно:\n- Пока нет данных" in text
    assert "Неизвестно / нужно дожать:\n- Пока нет данных" in text
    assert "Черновик на русском:\nПока нет данных" in text
    assert "Сообщение поставщику на китайском:\nПока нет данных" in text
    assert text.endswith("/send_1688_reply 45")
