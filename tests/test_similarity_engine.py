from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, unquote_plus, urlsplit

from src.browser.similarity_engine import (
    _clean_search_keywords,
    _normalize_1688_offer_url,
    find_alternative_products,
)


class FakeLocator:
    def __init__(self, *, text: str = "", attribute: str | None = None, exists: bool = True) -> None:
        self._text = text
        self._attribute = attribute
        self._exists = exists

    @property
    def first(self) -> "FakeLocator":
        return self

    async def count(self) -> int:
        return int(self._exists)

    async def get_attribute(self, name: str, timeout: int = 0) -> str | None:
        return self._attribute

    async def inner_text(self, timeout: int = 0) -> str:
        return self._text


class FakePage:
    def __init__(
        self,
        *,
        current_url: str,
        inline_urls: list[str],
        search_urls: list[str],
        title: str = "",
    ) -> None:
        self.url = current_url
        self.inline_urls = inline_urls
        self.search_urls = search_urls
        self.product_title = title
        self.gotos: list[str] = []

    async def evaluate(self, script: str, arg=None):
        if arg and "textMarkers" in arg:
            return self.inline_urls
        if "querySelectorAll" in script:
            return self.search_urls
        return None

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.gotos.append(url)
        self.url = url

    async def wait_for_timeout(self, timeout_ms: int) -> None:
        return None

    async def wait_for_load_state(self, state: str, *, timeout: int) -> None:
        return None

    def locator(self, selector: str) -> FakeLocator:
        if selector.startswith("meta"):
            return FakeLocator(exists=False)
        if selector == "h1":
            return FakeLocator(text=self.product_title)
        return FakeLocator(exists=False)

    async def title(self) -> str:
        return self.product_title


def test_normalize_1688_offer_url_canonicalizes_detail_urls() -> None:
    assert (
        _normalize_1688_offer_url("//detail.1688.com/offer/123.html?spm=a")
        == "https://detail.1688.com/offer/123.html"
    )
    assert (
        _normalize_1688_offer_url("/offer/456.html")
        == "https://detail.1688.com/offer/456.html"
    )
    assert _normalize_1688_offer_url("https://example.com/offer/456.html") is None


def test_clean_search_keywords_strips_marketplace_noise() -> None:
    title = "\u963f\u91cc\u5df4\u5df4 1688 \u65b0\u6b3e \u9ed1\u8272\u53cc\u80a9\u5305 \u6279\u53d1 \u5382\u5bb6"

    assert _clean_search_keywords(title) == "\u9ed1\u8272\u53cc\u80a9\u5305"


def test_find_alternative_products_uses_inline_similarity_urls() -> None:
    async def run() -> None:
        page = FakePage(
            current_url="https://detail.1688.com/offer/1.html",
            inline_urls=[
                "https://detail.1688.com/offer/1.html?spm=ignored",
                "https://detail.1688.com/offer/2.html?spm=ignored",
                "https://example.com/offer/3.html",
                "/offer/4.html",
                "https://detail.1688.com/offer/2.html",
            ],
            search_urls=[],
        )

        urls = await find_alternative_products(page, "https://detail.1688.com/offer/1.html")

        assert urls == [
            "https://detail.1688.com/offer/2.html",
            "https://detail.1688.com/offer/4.html",
        ]
        assert page.gotos == []

    asyncio.run(run())


def test_find_alternative_products_falls_back_to_text_search() -> None:
    async def run() -> None:
        page = FakePage(
            current_url="https://detail.1688.com/offer/1.html",
            inline_urls=[],
            search_urls=[
                "https://detail.1688.com/offer/99.html",
                "https://detail.1688.com/offer/1.html",
                "https://detail.1688.com/offer/100.html?spm=ignored",
            ],
            title="\u963f\u91cc\u5df4\u5df4 1688 \u65b0\u6b3e \u9ed1\u8272\u53cc\u80a9\u5305 \u6279\u53d1 \u5382\u5bb6",
        )

        urls = await find_alternative_products(page, "https://detail.1688.com/offer/1.html")

        assert urls == [
            "https://detail.1688.com/offer/99.html",
            "https://detail.1688.com/offer/100.html",
        ]
        assert len(page.gotos) == 1
        parsed = urlsplit(page.gotos[0])
        assert parsed.netloc == "s.1688.com"
        assert unquote_plus(parse_qs(parsed.query)["keywords"][0]) == "\u9ed1\u8272\u53cc\u80a9\u5305"

    asyncio.run(run())
