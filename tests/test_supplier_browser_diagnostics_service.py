from __future__ import annotations

import asyncio

from app.bot import supplier_chat
from app.services.supplier_chat.browser_diagnostics_service import (
    BrowserDiagnostics,
    BrowserElementCounts,
    format_browser_diagnostics,
    normalize_1688_url,
    safe_visible_text_sample,
)


class FakeUser:
    id = 42
    username = "seller"


class FakeChat:
    id = 420


class FakeMessage:
    def __init__(self, text: str) -> None:
        self.text = text
        self.from_user = FakeUser()
        self.chat = FakeChat()
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})


def test_normalize_1688_url_accepts_only_1688_hosts() -> None:
    assert normalize_1688_url("detail.1688.com/offer/123.html") == "https://detail.1688.com/offer/123.html"
    assert normalize_1688_url("https://www.1688.com/") == "https://www.1688.com/"
    assert normalize_1688_url("https://example.com/offer/123.html") is None


def test_safe_visible_text_sample_filters_private_data() -> None:
    sample = safe_visible_text_sample(
        "\n".join(
            [
                "商品详情",
                "Phone: +7 701 123 45 67",
                "email seller@example.com",
                "session token abc123",
                "起批 10 件",
            ]
        )
    )

    assert "商品详情" in sample
    assert "起批 10 件" in sample
    assert all("Phone" not in line for line in sample)
    assert all("example.com" not in line for line in sample)
    assert all("token" not in line.lower() for line in sample)


def test_format_browser_diagnostics_includes_required_fields() -> None:
    diagnostics = BrowserDiagnostics(
        requested_url="https://detail.1688.com/offer/123.html",
        current_url="https://detail.1688.com/offer/123.html",
        title="1688 offer",
        page_type="product",
        counts=BrowserElementCounts(
            iframes=1,
            inputs=2,
            textareas=3,
            buttons=4,
            contenteditable=5,
            possible_messages=6,
        ),
        visible_text_sample=["商品详情"],
        looks_like_product=True,
        browser_opened=True,
        page_loaded=True,
    )

    text = format_browser_diagnostics(diagnostics)

    assert "1688 Browser Test" in text
    assert "Page type: product" in text
    assert "- iframes: 1 (yes)" in text
    assert "- inputs: 2" in text
    assert "- textareas: 3" in text
    assert "- buttons: 4" in text
    assert "- contenteditable: 5" in text
    assert "- possible messages: 6" in text
    assert "- login/captcha/checkpoint: no" in text
    assert "- product: yes" in text
    assert "- chat: no" in text


def test_supplier_browser_test_handler_uses_diagnostics_service(monkeypatch) -> None:
    async def run():
        calls = []

        class FakeDiagnosticsService:
            async def run_browser_test(self, *, telegram_user_id: int, url: str):
                calls.append({"telegram_user_id": telegram_user_id, "url": url})
                return BrowserDiagnostics(
                    requested_url=url,
                    current_url=url,
                    title="debug",
                    page_type="unknown",
                    browser_opened=True,
                    page_loaded=True,
                )

        monkeypatch.setattr(supplier_chat, "browser_diagnostics_service", FakeDiagnosticsService())

        message = FakeMessage("/supplier_browser_test https://detail.1688.com/offer/123.html")
        await supplier_chat.supplier_browser_test_handler(message)

        assert calls == [
            {
                "telegram_user_id": FakeUser.id,
                "url": "https://detail.1688.com/offer/123.html",
            }
        ]
        assert "Бот ничего не отправляет" in message.answers[0]["text"]
        assert "1688 Browser Test" in message.answers[1]["text"]
        assert message.answers[1]["disable_web_page_preview"] is True

    asyncio.run(run())
