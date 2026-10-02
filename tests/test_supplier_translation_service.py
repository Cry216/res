from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import httpx

import app.services.supplier_chat.translation_service as translation_module
from app.services.supplier_chat.translation_service import TranslationService

_TRANSLATION_LOGGER = "app.services.supplier_chat.translation_service"


class _TimeoutingAsyncClient:
    """AsyncClient whose POST dies with an httpx read timeout.

    Battle shape (task 4, 都是5元的基础运费的…): httpx timeout exceptions
    stringify to an empty message, so only exc_type makes the failure mode
    visible in the journal.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        return None

    async def __aenter__(self) -> "_TimeoutingAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def post(self, *args: object, **kwargs: object) -> object:
        raise httpx.ReadTimeout("")


def test_supplier_translation_gemini_failure_logs_exc_type(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key="", gemini_api_key="test-key"),
    )
    monkeypatch.setattr(translation_module.httpx, "AsyncClient", _TimeoutingAsyncClient)

    with caplog.at_level(logging.WARNING, logger=_TRANSLATION_LOGGER):
        translated = asyncio.run(
            TranslationService()._translate_with_gemini("都是5元的基础运费的，偏远地区20起步另算的")
        )

    assert translated is None
    failure_lines = [
        record.getMessage()
        for record in caplog.records
        if "supplier_translation_gemini_failed" in record.getMessage()
    ]
    assert failure_lines
    assert all("exc_type=ReadTimeout" in line for line in failure_lines)
    assert all(line.rstrip().endswith("error=") for line in failure_lines)


def test_supplier_translation_openai_failure_logs_exc_type(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        translation_module,
        "settings",
        SimpleNamespace(openai_api_key="test-key", gemini_api_key=""),
    )
    monkeypatch.setattr(translation_module.httpx, "AsyncClient", _TimeoutingAsyncClient)

    with caplog.at_level(logging.ERROR, logger=_TRANSLATION_LOGGER):
        translated = asyncio.run(
            TranslationService()._translate_with_openai("都是5元的基础运费的，偏远地区20起步另算的")
        )

    assert translated is None
    failure_lines = [
        record.getMessage()
        for record in caplog.records
        if "supplier_translation_openai_failed" in record.getMessage()
    ]
    assert failure_lines
    assert all("exc_type=ReadTimeout" in line for line in failure_lines)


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
