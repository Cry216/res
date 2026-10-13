from types import SimpleNamespace

from app.bot.deal_brief import format_1688_deal_brief
from app.services.negotiation_deal_brief_service import (
    build_deterministic_supplier_meaning_ru,
    build_missing_fields_draft_meaning_ru,
    prefer_deterministic_supplier_meaning_ru,
)
from app.services.negotiation_memory_service import (
    build_safe_missing_fields_draft,
    extract_negotiation_memory,
    negotiation_memory_prompt_context,
    plan_missing_negotiation_fields,
)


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

    assert text.startswith("🔔 Поставщик ответил — заявка #81")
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
    assert text.endswith("/reply 81")


def test_deal_brief_degrades_without_fabricating_missing_data() -> None:
    outcome = SimpleNamespace(task_id=45)

    text = format_1688_deal_brief(outcome)

    # UX-стандарт: пустых секций и заглушек нет — без данных ничего не
    # выдумывается, секции просто не показываются.
    assert "🔔 Поставщик ответил — заявка #45" in text
    assert "Пока нет данных" not in text
    assert "Ответ поставщика" not in text
    assert "Что изменилось" not in text
    assert "Известно" not in text
    assert "Неизвестно / нужно дожать" not in text
    assert "Смысл следующего сообщения" not in text
    assert "Следующее сообщение поставщику" not in text
    assert text.endswith("/reply 45")


def test_exact_supplier_reply_extracts_all_deal_brief_facts_and_minimal_plan() -> None:
    memory = extract_negotiation_memory([{"text": EXACT_SUPPLIER_REPLY}])
    plan = plan_missing_negotiation_fields(memory)

    assert memory.box_dimensions == "30 x 20 x 12 cm"
    assert memory.carton_weight == "0.8 kg"
    assert memory.pieces_per_box == "40 pairs"
    assert memory.lead_time == "today"
    assert memory.domestic_shipping_cost == "system-calculated at checkout"

    answered_fields = {
        "unit_weight",
        "box_dimensions",
        "pieces_per_box",
        "lead_time",
        "domestic_shipping_cost",
    }
    assert answered_fields.isdisjoint(plan.missing_fields)

    draft_zh = build_safe_missing_fields_draft(plan)
    for repeated_marker in ("包装尺寸", "外箱尺寸", "毛重", "单件重量", "每箱", "发货时间"):
        assert repeated_marker not in draft_zh

    draft_ru = build_missing_fields_draft_meaning_ru(plan)
    for repeated_topic in ("вес одной единицы", "размер коробки", "количество штук в коробке", "срок производства"):
        assert repeated_topic not in draft_ru


def test_wrapped_supplier_reply_strips_metadata_and_extracts_full_facts() -> None:
    memory = extract_negotiation_memory([{"text": WRAPPED_SUPPLIER_REPLY}])

    assert memory.box_dimensions == "30 x 20 x 12 cm"
    assert memory.carton_weight == "0.8 kg"
    assert memory.pieces_per_box == "40 pairs"
    assert memory.lead_time == "today"
    assert memory.domestic_shipping_cost == "system-calculated at checkout"
    evidence_text = memory.evidence["box_dimensions"][0].text
    assert evidence_text == EXACT_SUPPLIER_REPLY
    assert "义乌市丽影鞋行" not in evidence_text
    assert "2026-07-04 16:06:30" not in evidence_text
    assert "智能客户专员" not in evidence_text


def test_exact_supplier_reply_has_useful_deterministic_offline_russian_meaning() -> None:
    expected = (
        "Поставщик ответил: размер упаковки 30×20×12 см, вес брутто 0.8 кг, "
        "40 пар в коробке, отправка сегодня. Доставка/стоимость доставки рассчитывается "
        "системой при фактическом оформлении заказа."
    )

    assert build_deterministic_supplier_meaning_ru(EXACT_SUPPLIER_REPLY) == expected
    assert prefer_deterministic_supplier_meaning_ru(
        EXACT_SUPPLIER_REPLY,
        "Точный перевод недоступен в офлайн-режиме. Лучше уточнить вес и упаковку.",
    ) == expected


def test_exact_supplier_reply_renders_known_facts_without_repeated_drafts() -> None:
    memory = extract_negotiation_memory([{"text": EXACT_SUPPLIER_REPLY}])
    plan = plan_missing_negotiation_fields(memory)
    draft_zh = build_safe_missing_fields_draft(plan)
    draft_ru = build_missing_fields_draft_meaning_ru(plan)
    translation_ru = build_deterministic_supplier_meaning_ru(EXACT_SUPPLIER_REPLY)
    outcome = SimpleNamespace(
        task_id=2,
        translation_ru=translation_ru,
        summary_ru="Поставщик подтвердил упаковку, вес, короб и отправку; стоимость доставки рассчитает система.",
        known_facts=negotiation_memory_prompt_context(memory)["known_facts"],
        analysis_facts={},
        missing_fields=plan.missing_fields,
        risk_notes=(),
        recommended_next_step_ru="Уточнить только оставшиеся параметры доставки до Казахстана.",
        draft_explanation_fields=tuple(question.field for question in plan.questions),
        draft_explanation_ru=draft_ru,
        suggested_reply_zh=draft_zh,
    )

    text = format_1688_deal_brief(outcome)

    assert "- Размеры коробки / упаковки: 30×20×12 см" in text
    assert "- Вес брутто: 0.8 кг" in text
    assert "- Количество в коробке: 40 пар" in text
    assert "- Срок отправки: сегодня" in text
    assert "- Доставка/стоимость доставки: рассчитывается системой при оформлении заказа" in text
    assert "Смысл следующего сообщения:" in text
    assert draft_ru not in text
    assert "возможность прямой отправки в Казахстан" in text
    assert "точную цену" in text
    assert "срок производства/отправки" in text
    assert f"Следующее сообщение поставщику (кит.):\n{draft_zh}" in text
    assert "размер коробки" not in draft_ru
    assert "每箱" not in draft_zh


# --- 2C-v2: the canonical brief draft section carries the RU translation ----

_ZH_DRAFT = "感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。"
_RU_DRAFT = (
    "Спасибо за ответ. Возможна ли прямая доставка в Казахстан? "
    "Уточните, пожалуйста, точную цену."
)


def _brief_state_with_pending_draft(zh: str, ru: str) -> dict:
    from app.services.negotiation_brain_service import CanonicalNegotiationBrain

    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=[
            {
                "actor": "supplier",
                "origin": "supplier_reply",
                "raw_text": "你好，很高兴为您服务。",
                "translation_ru": "Здравствуйте, рады вам служить.",
                "translation_source": "test",
                "translation_status": "accepted",
                "observed_at": "2026-10-03T10:00:00+00:00",
                "source_kind": "browser_chat_reader",
                "source_scope": "task:4:central_conversation",
                "source_trust": "owner_validated_conversation_snapshot",
                "source_snapshot_id": "snap-1",
            }
        ],
    ).state.to_dict()
    state["pending_draft"] = {
        "chinese": zh,
        "russian": ru,
        "addresses_requirement_ids": [
            "requirement:sent_buyer_question:direct_kazakhstan_shipping"
        ],
        "based_on_state_revision": 1,
    }
    return state


def test_canonical_brief_appends_draft_russian_translation() -> None:
    outcome = SimpleNamespace(
        task_id=4,
        canonical_state=_brief_state_with_pending_draft(_ZH_DRAFT, _RU_DRAFT),
        suggested_reply_zh=_ZH_DRAFT,
    )

    brief = format_1688_deal_brief(outcome)

    assert f"✍️ Черновик ответа (кит.):\n{_ZH_DRAFT}\n\n🌐 Перевод черновика:\n{_RU_DRAFT}" in brief


def test_canonical_brief_skips_translation_after_draft_edit() -> None:
    outcome = SimpleNamespace(
        task_id=4,
        canonical_state=_brief_state_with_pending_draft(_ZH_DRAFT, _RU_DRAFT),
        suggested_reply_zh="你好，请问运费多少钱？",
    )

    brief = format_1688_deal_brief(outcome)

    assert "(перевод:" not in brief
