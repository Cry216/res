from __future__ import annotations

import asyncio
from types import SimpleNamespace

import app.services.supplier_chat.translation_service as translation_module
from app.services.supplier_chat.translation_service import TranslationService


def test_supplier_translation_extracts_moq_price_photos_and_packaging() -> None:
    text = "这个产品最小起订量是50件，价格是每件18元，可以提供实拍图片，包装可以加固。"

    result = TranslationService().translate_supplier_message(text)

    assert result.translated_text == (
        "Минимальный заказ — 50 штук. "
        "Цена — 18 юаней за штуку. "
        "Продавец может предоставить реальные фото. "
        "Упаковку можно усилить."
    )
    assert "MOQ" in result.matched_topics
    assert "цена" in result.matched_topics
    assert "фото" in result.matched_topics
    assert "упаковка" in result.matched_topics


def test_supplier_translation_understands_common_logistics_terms() -> None:
    text = "材质是塑料，重量是250克，外箱尺寸是40x30x20cm，毛重是12kg，一箱装48件，有质量问题可以退换。"

    result = TranslationService().translate_supplier_message(text)

    assert "Материал — пластик." in result.translated_text
    assert "Вес — 250 г." in result.translated_text
    assert "Размер коробки — 40 x 30 x 20cm." in result.translated_text
    assert "Общий вес — 12 кг." in result.translated_text
    assert "В одной коробке — 48 штук." in result.translated_text
    assert "Поставщик упоминает условия на случай проблем с качеством." in result.translated_text


def test_supplier_translation_uses_configured_ai_provider(monkeypatch) -> None:
    async def fake_openai(self, text):
        return "Минимальный заказ — 50 штук. Цена — 18 юаней за штуку."

    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key="test-key", gemini_api_key=""),
    )
    monkeypatch.setattr(TranslationService, "_translate_with_openai", fake_openai)

    result = asyncio.run(
        TranslationService().translate_supplier_message_async(
            "这个产品最小起订量是50件，价格是每件18元。"
        )
    )

    assert result.translated_text == "Минимальный заказ — 50 штук. Цена — 18 юаней за штуку."
