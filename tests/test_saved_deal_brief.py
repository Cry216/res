from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

from app.bot.negotiation_1688 import (
    format_check_1688_reply_result,
    format_pending_1688_reply_result,
)
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.services import check_1688_reply_service as check_reply_module
from app.services.check_1688_reply_service import Check1688ReplyOutcome, Check1688ReplyService
from app.services.negotiation_reply_analyzer import NegotiationReplyAnalysis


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


def test_pending_reply_fails_closed_for_legacy_saved_deal_brief_without_writes() -> None:
    task = _stale_task()
    before = deepcopy(task.__dict__)

    text = format_pending_1688_reply_result(
        task_id=2,
        task=task,
        pending=task.pending_suggested_reply_json,
    )

    assert "Status: no_valid_pending_reply" in text
    assert STALE_DRAFT not in text
    assert "/send_1688_reply" not in text
    assert task.__dict__ == before
    assert "No browser was opened. No message was sent." in text


def test_fresh_reply_found_uses_same_contradiction_safe_deal_brief(monkeypatch) -> None:
    exact_draft = (
        "您好，请确认当前数量对应的单价；请确认这次报价和交期对应的采购数量；"
        "请确认是否可以直接发货到哈萨克斯坦。谢谢。"
    )
    task = SimpleNamespace(
        task_id=2,
        telegram_user_id=42,
        product_url="https://detail.1688.com/offer/789.html",
        supplier_url="https://detail.1688.com/offer/789.html",
        supplier_chat_url=(
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
            "?offerId=789&touid=cnalichnSupplierX"
        ),
        sent_message_zh="您好，请提供单价、数量、包装、重量、发货时间和运费。",
        conditions=(
            "unit price; quantity for calculation; direct shipping to Kazakhstan; "
            "weight; carton dimensions; pieces per carton; dispatch time; shipping cost"
        ),
        negotiation_memory_json={"unit_weight": "0.8 kg"},
        last_check_result_json={},
        last_supplier_messages_json=[],
        pending_suggested_reply_json=None,
    )
    supplier_message = BrowserChatMessageCandidate(
        text=EXACT_SUPPLIER_REPLY,
        sender_guess="supplier",
        sender_reason="test",
        candidate_zone="central_chat",
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[supplier_message],
        latest_supplier_messages=[supplier_message],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=task.supplier_chat_url,
        pages_count=1,
        frames_count=1,
        supplier_messages_count=1,
        raw_url_loaded=True,
        navigation_started=True,
        current_url_raw_for_validation=task.supplier_chat_url,
        current_url_raw_host="air.1688.com",
        current_url_raw_path="/app/ocms-fusion-components-1688/def_cbu_web_im/",
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        active_contact_text="Supplier 2",
        chat_history_loaded=True,
        central_message_area_found=True,
        final_readiness_reason="ready",
    )

    class ReadOnlyBrowser:
        async def read_chat_messages(self, **_: Any) -> BrowserChatReadResult:
            return read_result

        async def close_browser(self, *, telegram_user_id: int) -> bool:
            return True

        async def send_message(self, **_: Any) -> None:
            raise AssertionError("reply check must never send messages")

        async def fill_message_draft(self, **_: Any) -> None:
            raise AssertionError("reply check must never type into the composer")

    class Translation:
        async def translate_supplier_message_async(self, text: str) -> SimpleNamespace:
            assert text == EXACT_SUPPLIER_REPLY
            return SimpleNamespace(translated_text="Пока нет данных")

    class ContradictoryAnalyzer:
        async def analyze(self, **_: Any) -> NegotiationReplyAnalysis:
            return NegotiationReplyAnalysis(
                supplier_reply_summary_ru=STALE_SUMMARY,
                extracted_facts={
                    "price": None,
                    "currency": None,
                    "moq": None,
                    "discount": None,
                    "packaging": "30×20×12 cm, 40 pairs",
                    "weight": "0.8 kg",
                    "photos": None,
                    "shipping": "system-calculated at checkout",
                    "production_time": "today",
                },
                missing_info=["shipping", "weight"],
                risk_notes=[],
                deal_score=50,
                confidence=0.8,
                decision="CONTINUE_NEGOTIATION",
                reasoning_summary="stale analyzer reasoning",
                recommended_next_step_ru=STALE_RECOMMENDATION,
                chinese_draft_reply=exact_draft,
            )

    async def run() -> tuple[
        Check1688ReplyOutcome,
        str,
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        async def fake_get(*, task_id: int) -> SimpleNamespace:
            assert task_id == 2
            return task

        saved_checks: list[dict[str, Any]] = []
        saved_pending: list[dict[str, Any]] = []

        async def save_check(**kwargs: Any) -> bool:
            saved_checks.append(kwargs)
            return True

        async def save_pending(**kwargs: Any) -> dict[str, Any]:
            saved_pending.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=ReadOnlyBrowser(),
            analyzer=ContradictoryAnalyzer(),
            translation_service=Translation(),
            check_context_saver=save_check,
            suggested_reply_saver=save_pending,
            audit_writer=lambda payload: None,
        )
        outcome = await service.check_reply(task_id=2, telegram_user_id=42)
        return outcome, format_check_1688_reply_result(outcome), saved_checks, saved_pending

    outcome, text, saved_checks, saved_pending = asyncio.run(run())

    assert outcome.final_result == "reply_found"
    assert outcome.missing_fields == ("unit_price", "direct_kazakhstan_shipping")
    assert outcome.canonical_state is not None
    direct_shipping = next(
        requirement
        for requirement in outcome.canonical_state.requirements
        if requirement.origin == "original_buyer_requirement"
        and requirement.semantic_key == "direct_kazakhstan_shipping"
    )
    assert direct_shipping.asked_to_supplier is False
    assert direct_shipping.status == "not_asked"
    assert outcome.suggested_reply_zh
    assert outcome.suggested_reply_zh != exact_draft
    assert outcome.suggested_reply_status in {
        "ai_guarded",
        "canonical_contract_fallback",
        "wording_failed_canonical_fallback",
        "wording_unavailable_canonical_fallback",
    }
    for repeated in ("包装尺寸", "毛重", "每箱数量", "发货时间", "运费如何计算"):
        assert repeated not in (outcome.suggested_reply_zh or "")
    assert "Что удалось узнать:" in text
    assert "Срок отправки: обычно в день заказа" in text
    assert "Что ещё нужно уточнить:\n- Цена за единицу." in text
    assert "Ещё не спрашивали:\n- Прямая отправка в Казахстан." in text
    assert STALE_SUMMARY not in text
    assert STALE_RECOMMENDATION not in text
    assert STALE_DRAFT not in text
    assert len(saved_checks) == 1
    assert len(saved_pending) == 1
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh
    assert saved_checks[0]["check_result"]["supplier_reply_summary_ru"] == outcome.summary_ru
    assert saved_checks[0]["check_result"]["recommended_next_step_ru"] == outcome.recommended_next_step_ru


def test_no_new_reply_without_canonical_state_fails_closed_without_writes() -> None:
    task = _stale_task()
    before = deepcopy(task.__dict__)
    outcome = Check1688ReplyOutcome(
        task_id=2,
        final_result="no_new_reply",
        task=task,
        original_text=EXACT_SUPPLIER_REPLY,
    )

    text = format_check_1688_reply_result(outcome)

    assert "Status: canonical_state_unavailable" in text
    assert STALE_DRAFT not in text
    assert "/send_1688_reply" not in text
    assert task.__dict__ == before
    assert "No message was sent." in text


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

    assert "Status: canonical_state_unavailable" in text
    assert "/check_1688_reply 2" in text
    assert "/send_1688_reply" not in text
