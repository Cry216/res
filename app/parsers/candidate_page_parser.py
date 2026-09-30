from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.core.config import settings


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CandidatePageData:
    title: str | None = None
    price: float | None = None
    currency: str | None = None
    image_url: str | None = None
    supplier_name: str | None = None
    supplier_rating: float | None = None
    moq: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class CandidatePageParser(Protocol):
    async def parse(self, url: str) -> CandidatePageData | None:
        ...


class CandidatePageParserRegistry:
    def __init__(self, parsers: list[_HttpProductPageParser] | None = None) -> None:
        self.parsers = parsers or [
            AliExpressProductPageParser(),
            AlibabaProductPageParser(),
            Product1688OfferPageParser(),
        ]

    async def parse(self, url: str) -> CandidatePageData | None:
        for parser in self.parsers:
            if parser.matches(url):
                return await parser.parse(url)
        return None


class _HttpProductPageParser:
    marketplace = "unknown"
    timeout_seconds = 6.0

    def __init__(self, *, timeout_seconds: float | None = None) -> None:
        self.timeout_seconds = timeout_seconds or min(float(settings.search_timeout_seconds), 8.0)

    def matches(self, url: str) -> bool:
        raise NotImplementedError

    async def parse(self, url: str) -> CandidatePageData | None:
        try:
            html, final_url = await self._fetch_html(url)
            if not html:
                return None
            return self._parse_html(html, final_url)
        except Exception as exc:
            logger.warning(
                "candidate_page_parse_failed parser=%s error=%s",
                self.__class__.__name__,
                exc.__class__.__name__,
            )
            return None

    async def _fetch_html(self, url: str) -> tuple[str, str]:
        timeout = httpx.Timeout(self.timeout_seconds, connect=min(self.timeout_seconds, 3.0))
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.text, str(response.url)

    def _parse_html(self, html: str, final_url: str) -> CandidatePageData:
        soup = BeautifulSoup(html, "html.parser")
        json_ld = _extract_json_ld(soup)
        text = soup.get_text(" ", strip=True)[:80_000]

        title = (
            _clean_title(_json_ld_first(json_ld, ("name", "headline")))
            or _clean_title(_meta_content(soup, "og:title"))
            or _clean_title(_meta_content(soup, "twitter:title"))
            or _clean_title(_text_from_first(soup, self.title_selectors()))
            or _clean_title(soup.title.get_text(" ", strip=True) if soup.title else None)
        )
        price, currency = self.extract_price(soup, text, json_ld)
        image_url = self.extract_image_url(soup, json_ld, final_url)
        supplier_name = self.extract_supplier_name(soup, text, json_ld)
        supplier_rating = self.extract_supplier_rating(soup, text, json_ld)
        moq = self.extract_moq(soup, text, json_ld)

        return CandidatePageData(
            title=title,
            price=price,
            currency=currency,
            image_url=image_url,
            supplier_name=supplier_name,
            supplier_rating=supplier_rating,
            moq=moq,
            raw={
                "parser": self.__class__.__name__,
                "marketplace": self.marketplace,
                "final_url": _safe_url_without_query(final_url),
                "title_found": bool(title),
                "price_found": price is not None,
                "image_found": bool(image_url),
                "supplier_found": bool(supplier_name),
                "moq_found": moq is not None,
            },
        )

    def title_selectors(self) -> list[str]:
        return [
            "h1",
            "[class*='product-title']",
            "[class*='Product_Title']",
            "[class*='title']",
            "[data-pl*='title']",
        ]

    def extract_price(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> tuple[float | None, str | None]:
        price = _to_float(
            _meta_content(soup, "product:price:amount")
            or _meta_content(soup, "og:price:amount")
            or _json_ld_first(json_ld, ("offers.price", "offers.lowPrice", "price"))
        )
        currency = _normalize_currency(
            _meta_content(soup, "product:price:currency")
            or _meta_content(soup, "og:price:currency")
            or _json_ld_first(json_ld, ("offers.priceCurrency", "priceCurrency"))
        )
        if price is not None:
            return price, currency

        return _extract_price_from_text(text)

    def extract_image_url(
        self,
        soup: BeautifulSoup,
        json_ld: list[dict[str, Any]],
        final_url: str,
    ) -> str | None:
        candidates = [
            _json_ld_first(json_ld, ("image",)),
            _meta_content(soup, "og:image"),
            _meta_content(soup, "og:image:secure_url"),
            _meta_content(soup, "twitter:image"),
            _meta_content(soup, "image"),
        ]
        for image in soup.select("img, source"):
            candidates.append(
                image.get("src")
                or image.get("data-src")
                or image.get("data-original")
                or image.get("data-lazy-src")
                or _first_srcset_url(image.get("srcset") or image.get("data-srcset"))
            )

        for candidate in candidates:
            normalized = _normalize_image_url(candidate, final_url)
            if normalized:
                return normalized

        return None

    def extract_supplier_name(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> str | None:
        return (
            _clean_title(_json_ld_first(json_ld, ("brand.name", "seller.name", "manufacturer.name")))
            or _clean_title(_meta_content(soup, "og:site_name"))
            or _clean_title(
                _text_from_first(
                    soup,
                    [
                        "[class*='supplier']",
                        "[class*='seller']",
                        "[class*='store-name']",
                        "[class*='company']",
                    ],
                )
            )
        )

    def extract_supplier_rating(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> float | None:
        rating = _to_float(_json_ld_first(json_ld, ("aggregateRating.ratingValue", "ratingValue")))
        if rating is not None:
            return rating

        for pattern in (
            r"(\d+(?:\.\d+)?)\s*/\s*5",
            r"(\d+(?:\.\d+)?)\s*(?:stars?|rating)",
        ):
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                return _to_float(match.group(1))

        return None

    def extract_moq(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> int | None:
        for pattern in (
            r"(?:MOQ|minimum order|min\.?\s*order)[:\s]*(\d{1,7})",
            r"(\d{1,7})\s*(?:pieces?|pcs|sets?)\s*(?:min\.?|minimum)",
        ):
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                return _to_int(match.group(1))

        return None


class AliExpressProductPageParser(_HttpProductPageParser):
    marketplace = "AliExpress"

    def matches(self, url: str) -> bool:
        parsed = urlsplit(url)
        host = parsed.netloc.lower()
        path = parsed.path.lower()
        return ("aliexpress.com" in host or "aliexpress.us" in host) and (
            path.startswith("/item/") or path.startswith("/i/")
        )


class AlibabaProductPageParser(_HttpProductPageParser):
    marketplace = "Alibaba"

    def matches(self, url: str) -> bool:
        parsed = urlsplit(url)
        return "alibaba.com" in parsed.netloc.lower() and "/product-detail/" in parsed.path.lower()

    def title_selectors(self) -> list[str]:
        return [
            "h1",
            "[data-pl*='title']",
            "[class*='product-title']",
            "[class*='productTitle']",
            "[class*='title']",
        ]

    def extract_moq(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> int | None:
        moq = super().extract_moq(soup, text, json_ld)
        if moq is not None:
            return moq

        match = re.search(r"Min\.\s*order[:\s]*(\d{1,7})", text, flags=re.IGNORECASE)
        return _to_int(match.group(1)) if match else None


class Product1688OfferPageParser(_HttpProductPageParser):
    marketplace = "1688"

    def matches(self, url: str) -> bool:
        parsed = urlsplit(url)
        return "1688.com" in parsed.netloc.lower() and "/offer/" in parsed.path.lower()

    def extract_price(
        self,
        soup: BeautifulSoup,
        text: str,
        json_ld: list[dict[str, Any]],
    ) -> tuple[float | None, str | None]:
        price, currency = super().extract_price(soup, text, json_ld)
        if price is not None:
            return price, currency or "CNY"

        match = re.search(r"(?:RMB|CNY|\u00a5|yuan)\s*(\d+(?:[.,]\d+)?)", text, flags=re.IGNORECASE)
        if match:
            return _to_float(match.group(1)), "CNY"

        return None, None


def _extract_json_ld(soup: BeautifulSoup) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for script in soup.select("script[type='application/ld+json']"):
        raw = script.string or script.get_text("", strip=True)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue

        if isinstance(parsed, dict):
            values.append(parsed)
            graph = parsed.get("@graph")
            if isinstance(graph, list):
                values.extend(item for item in graph if isinstance(item, dict))
        elif isinstance(parsed, list):
            values.extend(item for item in parsed if isinstance(item, dict))

    return values


def _json_ld_first(values: list[dict[str, Any]], paths: tuple[str, ...]) -> str | None:
    for path in paths:
        for item in values:
            value = _get_nested(item, path)
            if isinstance(value, list):
                value = value[0] if value else None
            if isinstance(value, dict):
                value = value.get("url") or value.get("name") or value.get("price")
            if value not in (None, ""):
                return str(value).strip()
    return None


def _get_nested(item: dict[str, Any], path: str) -> Any:
    value: Any = item
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    for selector in (
        f"meta[property='{key}']",
        f"meta[name='{key}']",
        f"meta[itemprop='{key}']",
    ):
        element = soup.select_one(selector)
        if not element:
            continue
        content = element.get("content")
        if content:
            return str(content).strip()
    return None


def _text_from_first(soup: BeautifulSoup, selectors: list[str]) -> str | None:
    for selector in selectors:
        element = soup.select_one(selector)
        if not element:
            continue
        text = element.get_text(" ", strip=True)
        if text:
            return text
    return None


def _extract_price_from_text(text: str) -> tuple[float | None, str | None]:
    patterns = (
        r"(US\s*\$|\$)\s*(\d+(?:[.,]\d+)?)",
        r"(CNY|RMB|\u00a5)\s*(\d+(?:[.,]\d+)?)",
        r"(\d+(?:[.,]\d+)?)\s*(USD|CNY|RMB)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        first, second = match.group(1), match.group(2)
        if re.search(r"\d", first):
            return _to_float(first), _normalize_currency(second)
        return _to_float(second), _normalize_currency(first)
    return None, None


def _normalize_image_url(value: Any, page_url: str) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, str) or not value.strip():
        return None

    candidate = value.strip()
    if candidate.startswith("//"):
        parsed = urlsplit(page_url)
        return f"{parsed.scheme or 'https'}:{candidate}"

    return urljoin(page_url, candidate)


def _first_srcset_url(srcset: str | None) -> str | None:
    if not srcset:
        return None
    return srcset.split(",", 1)[0].strip().split(" ", 1)[0]


def _clean_title(value: str | None) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" -|")
    if not text:
        return None

    if len(text) > 180:
        text = text[:180].rsplit(" ", 1)[0].strip()

    return text or None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", ".").strip())
    except ValueError:
        return None


def _to_int(value: Any) -> int | None:
    parsed = _to_float(value)
    return int(parsed) if parsed is not None else None


def _normalize_currency(value: Any) -> str | None:
    if not value:
        return None

    text = str(value).strip().upper()
    if "$" in text or "USD" in text:
        return "USD"
    if "CNY" in text or "RMB" in text or "\u00a5" in text or "YUAN" in text:
        return "CNY"
    if "KZT" in text:
        return "KZT"
    if "EUR" in text:
        return "EUR"
    return text[:12] if text else None


def _safe_url_without_query(url: str) -> str:
    parsed = urlsplit(url)
    return parsed._replace(query="", fragment="").geturl()
