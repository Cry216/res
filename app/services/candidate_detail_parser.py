from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.schemas.product import CandidateProduct
from app.services.alibaba_collector import (
    extract_price_from_text as extract_alibaba_price,
    normalize_alibaba_url,
    normalize_image_url as normalize_alibaba_image_url,
)
from app.services.aliexpress_collector import (
    USER_AGENT,
    _detect_aliexpress_page_status,
    _extract_detail_image,
    _extract_detail_price,
    _extract_detail_title,
    clean_candidate_title,
    normalize_aliexpress_url,
)
from app.services.collector_1688 import (
    _detect_1688_page_status,
    extract_yuan_price,
    normalize_1688_url,
    normalize_image_url as normalize_1688_image_url,
)


logger = logging.getLogger(__name__)
UNKNOWN_TITLE = "не удалось определить"


@dataclass(slots=True)
class PageSnapshot:
    final_url: str
    title: str
    html: str
    status: str


async def parse_candidate_product_url(url: str) -> CandidateProduct:
    marketplace = detect_candidate_marketplace(url)
    normalized_url = normalize_candidate_product_url(url, marketplace)

    if not marketplace or not normalized_url:
        return _fallback_candidate(
            marketplace=marketplace or "Unknown",
            url=url,
            parse_status="unsupported",
            reason="ссылка не похожа на товар AliExpress, Alibaba или 1688",
        )

    try:
        snapshot = await _load_detail_page(normalized_url, marketplace)
        if snapshot and snapshot.status in {"blocked", "login_required"}:
            return _fallback_candidate(
                marketplace=marketplace,
                url=snapshot.final_url or normalized_url,
                parse_status=snapshot.status,
                reason=_status_reason(marketplace, snapshot.status),
            )

        html = snapshot.html if snapshot else ""
        final_url = snapshot.final_url if snapshot else normalized_url
        if not html:
            return _fallback_candidate(marketplace=marketplace, url=final_url)

        if marketplace == "AliExpress":
            return _parse_aliexpress_detail(final_url, html)

        if marketplace == "Alibaba":
            return _parse_alibaba_detail(final_url, html)

        if marketplace == "1688":
            return _parse_1688_detail(final_url, html)

    except Exception as exc:
        logger.info("Candidate detail parse failed for %s: %s", url, exc.__class__.__name__)

    return _fallback_candidate(marketplace=marketplace, url=normalized_url)


def detect_candidate_marketplace(url: str) -> str | None:
    parsed = urlsplit((url or "").strip())
    host = parsed.netloc.lower()
    path = parsed.path.lower()

    if ("aliexpress.com" in host or "aliexpress.us" in host) and "/item/" in path:
        return "AliExpress"

    if "alibaba.com" in host and "/product-detail/" in path:
        return "Alibaba"

    if "1688.com" in host and "/offer/" in path:
        return "1688"

    return None


def normalize_candidate_product_url(url: str, marketplace: str | None = None) -> str:
    marketplace = marketplace or detect_candidate_marketplace(url)

    if marketplace == "AliExpress":
        return normalize_aliexpress_url(url)

    if marketplace == "Alibaba":
        return normalize_alibaba_url(url)

    if marketplace == "1688":
        return normalize_1688_url(url)

    return (url or "").strip()


async def _load_detail_page(url: str, marketplace: str) -> PageSnapshot | None:
    snapshot = await _load_with_playwright(url, marketplace)
    if snapshot and snapshot.html:
        return snapshot

    return await _load_with_httpx(url, marketplace)


async def _load_with_playwright(url: str, marketplace: str) -> PageSnapshot | None:
    browser = None

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="en-US" if marketplace != "1688" else "zh-CN",
                timezone_id="Asia/Shanghai" if marketplace == "1688" else "America/New_York",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            page.set_default_timeout(10_000)
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3_000)
            final_url = page.url
            title = await page.title()
            html = await page.content()
            await context.close()
            await browser.close()
            browser = None

        status = _detect_page_status(marketplace, final_url, title, html)
        return PageSnapshot(
            final_url=(_normalize_final_url(final_url, marketplace) if status == "ok" else url) or url,
            title=title,
            html=html,
            status=status,
        )
    except Exception as exc:
        logger.info("Candidate detail Playwright load failed: %s: %s", exc.__class__.__name__, _short_error(exc))
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        return None


async def _load_with_httpx(url: str, marketplace: str) -> PageSnapshot | None:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as client:
            response = await client.get(url)

        soup = BeautifulSoup(response.text, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        final_url = str(response.url)
        status = _detect_page_status(marketplace, final_url, title, response.text)
        if response.status_code >= 400 and status == "ok":
            return None

        return PageSnapshot(
            final_url=(_normalize_final_url(final_url, marketplace) if status == "ok" else url) or url,
            title=title,
            html=response.text,
            status=status,
        )
    except Exception as exc:
        logger.info("Candidate detail httpx load failed: %s: %s", exc.__class__.__name__, _short_error(exc))
        return None


def _parse_aliexpress_detail(url: str, html: str) -> CandidateProduct:
    soup = BeautifulSoup(html, "html.parser")
    title = clean_candidate_title(_extract_detail_title(soup) or "") or UNKNOWN_TITLE
    price = _extract_detail_price(soup, html)
    image_url = _extract_detail_image(soup)

    return CandidateProduct(
        marketplace="AliExpress",
        title=title,
        price=price,
        product_url=normalize_aliexpress_url(url) or url,
        image_url=image_url,
        parse_status="ok" if title != UNKNOWN_TITLE or price or image_url else "partial",
    )


def _parse_alibaba_detail(url: str, html: str) -> CandidateProduct:
    soup = BeautifulSoup(html, "html.parser")
    title = _clean_title(_extract_generic_title(soup)) or UNKNOWN_TITLE
    price = _extract_alibaba_detail_price(soup, html)
    image_url = _extract_generic_image(soup, normalize_alibaba_image_url)

    return CandidateProduct(
        marketplace="Alibaba",
        title=title,
        price=price,
        product_url=normalize_alibaba_url(url) or url,
        image_url=image_url,
        parse_status="ok" if title != UNKNOWN_TITLE or price or image_url else "partial",
    )


def _parse_1688_detail(url: str, html: str) -> CandidateProduct:
    status = _detect_1688_page_status(url, "", html)
    if status in {"blocked", "login_required"}:
        return _fallback_candidate(
            marketplace="1688",
            url=normalize_1688_url(url) or url,
            parse_status=status,
            reason=_status_reason("1688", status),
        )

    soup = BeautifulSoup(html, "html.parser")
    title = _clean_title(_extract_generic_title(soup)) or UNKNOWN_TITLE
    price = _extract_1688_detail_price(soup, html)
    image_url = _extract_generic_image(soup, normalize_1688_image_url)

    return CandidateProduct(
        marketplace="1688",
        title=title,
        price=price,
        product_url=normalize_1688_url(url) or url,
        image_url=image_url,
        parse_status="ok" if title != UNKNOWN_TITLE or price or image_url else "partial",
    )


def _detect_page_status(marketplace: str, final_url: str, title: str, html: str) -> str:
    if marketplace == "AliExpress":
        return _detect_aliexpress_page_status(final_url, title, html)

    if marketplace == "1688":
        return _detect_1688_page_status(final_url, title, html)

    if marketplace == "Alibaba":
        title_lower = (title or "").lower()
        text = BeautifulSoup((html or "")[:40_000], "html.parser").get_text(" ", strip=True).lower()
        if "captcha interception" in title_lower:
            return "blocked"
        if any(marker in text for marker in ("captcha", "interception", "security verification", "access denied")):
            return "blocked"
        if "login.alibaba" in (final_url or "").lower() or "sign in" in title_lower:
            return "login_required"

    return "ok"


def _extract_generic_title(soup: BeautifulSoup) -> str | None:
    candidates = [
        _meta_content(soup, "og:title"),
        _meta_content(soup, "twitter:title"),
        _meta_content(soup, "title"),
        _text_from_first(
            soup,
            [
                "h1",
                "[class*='product-title']",
                "[class*='Product_Title']",
                "[class*='title']",
                "[data-pl*='title']",
            ],
        ),
    ]

    for candidate in candidates:
        cleaned = _clean_title(candidate)
        if cleaned:
            return cleaned

    return None


def _extract_alibaba_detail_price(soup: BeautifulSoup, html: str) -> str | None:
    selectors = [
        "[class*='price']",
        "[class*='Price']",
        "[data-pl*='price']",
        "[aria-label*='$']",
    ]

    for selector in selectors:
        for element in soup.select(selector):
            price = extract_alibaba_price(
                " ".join(
                    value
                    for value in [
                        element.get("aria-label"),
                        element.get("title"),
                        element.get_text(" ", strip=True),
                    ]
                    if value
                )
            )
            if price:
                return price

    return extract_alibaba_price(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))


def _extract_1688_detail_price(soup: BeautifulSoup, html: str) -> str | None:
    selectors = [
        "[class*='price']",
        "[class*='Price']",
        "[class*='offer-price']",
        "[data-pl*='price']",
    ]

    for selector in selectors:
        for element in soup.select(selector):
            price = extract_yuan_price(
                " ".join(
                    value
                    for value in [
                        element.get("aria-label"),
                        element.get("title"),
                        element.get_text(" ", strip=True),
                    ]
                    if value
                )
            )
            if price:
                return price

    return extract_yuan_price(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))


def _extract_generic_image(soup: BeautifulSoup, normalizer) -> str | None:
    candidates = [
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
        normalized = normalizer(candidate)
        if normalized:
            return normalized

    return None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    selectors = [
        f"meta[property='{key}']",
        f"meta[name='{key}']",
        f"meta[itemprop='{key}']",
    ]

    for selector in selectors:
        element = soup.select_one(selector)
        if element:
            content = element.get("content")
            if content:
                return str(content).strip()

    return None


def _text_from_first(soup: BeautifulSoup, selectors: list[str]) -> str | None:
    for selector in selectors:
        element = soup.select_one(selector)
        if element:
            text = element.get_text(" ", strip=True)
            if text:
                return text

    return None


def _first_srcset_url(srcset: str | None) -> str | None:
    if not srcset:
        return None

    return srcset.split(",", 1)[0].strip().split(" ", 1)[0]


def _normalize_final_url(url: str, marketplace: str) -> str:
    if marketplace == "AliExpress":
        return normalize_aliexpress_url(url)

    if marketplace == "Alibaba":
        return normalize_alibaba_url(url)

    if marketplace == "1688":
        return normalize_1688_url(url)

    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _fallback_candidate(
    *,
    marketplace: str,
    url: str,
    parse_status: str = "partial",
    reason: str = "страница не раскрыла детали товара",
) -> CandidateProduct:
    return CandidateProduct(
        marketplace=marketplace,
        title=UNKNOWN_TITLE,
        price=None,
        product_url=url,
        image_url=None,
        similarity_score=0,
        reason=reason,
        parse_status=parse_status,
    )


def _status_reason(marketplace: str, status: str) -> str:
    if status == "login_required":
        return f"{marketplace}: нужна ручная проверка страницы"

    if status == "blocked":
        return f"{marketplace}: страница временно недоступна для безопасного чтения"

    return "страница не раскрыла детали товара"


def _clean_title(value: str | None) -> str:
    text = re.sub(r"\s+", " ", value or "").strip(" -|•")
    if not text:
        return ""

    text = re.sub(r"(?i)\b(?:wholesale|supplier|manufacturer|alibaba\.com|1688\.com)\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -|•")
    if len(text) > 180:
        text = text[:180].rsplit(" ", 1)[0].strip()

    return text


def _short_error(exc: Exception) -> str:
    return re.sub(r"\s+", " ", str(exc)).strip()[:240]
