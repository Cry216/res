from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import quote_plus, unquote, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.schemas.product import CandidateProduct, CollectorResult
from app.services.search.url_validator import validate_candidate_url


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

NAVIGATION_TITLE_MARKERS = {
    "home",
    "login",
    "sign in",
    "join",
    "cart",
    "wishlist",
    "orders",
    "help",
    "buyer protection",
    "categories",
    "view more",
    "see more",
    "next",
    "previous",
    "aliexpress",
}
MAX_TITLE_LENGTH = 160
DOM_LINK_SCAN_LIMIT = 140
logger = logging.getLogger(__name__)
BLOCKED_TEXT_MARKERS = (
    "captcha interception",
    "captcha",
    "interception",
    "punish",
    "security verification",
    "security check",
    "risk control",
    "unusual traffic",
    "verify you are human",
    "are you a robot",
    "robot check",
    "access denied",
    "protection page",
    "protecting your security",
)


async def collect_aliexpress_candidates(
    query: str,
    limit: int = 5,
) -> list[CandidateProduct]:
    result = await collect_aliexpress_candidates_result(query, limit=limit)
    return result.candidates


async def collect_aliexpress_candidates_result(
    query: str,
    limit: int = 5,
) -> CollectorResult:
    search_url = f"https://www.aliexpress.com/wholesale?SearchText={quote_plus(query)}"
    logger.info("AliExpress search query: %s", query)
    logger.info("AliExpress target URL: %s", search_url)

    playwright_result = await _collect_aliexpress_candidates_playwright_result(query, limit)
    playwright_candidates = playwright_result.candidates
    logger.info(
        "AliExpress candidates from Playwright: %s, prices: %s, status: %s",
        len(playwright_candidates),
        _count_with_price(playwright_candidates),
        playwright_result.status,
    )
    if playwright_result.status in {"blocked", "login_required"}:
        return playwright_result

    if playwright_candidates:
        return playwright_result.copy(
            update={
                "status": "ok",
                "candidates": playwright_candidates[:limit],
                "message": None,
                "valid_candidate_count": len(playwright_candidates[:limit]),
            }
        )

    httpx_result = await _collect_aliexpress_candidates_httpx_result(query, limit)
    httpx_candidates = httpx_result.candidates
    logger.info(
        "AliExpress search candidates via httpx: %s, prices: %s, status: %s",
        len(httpx_candidates),
        _count_with_price(httpx_candidates),
        httpx_result.status,
    )
    logger.info("AliExpress candidates after filter: %s", len(httpx_candidates))
    if httpx_result.status in {"blocked", "login_required"}:
        return httpx_result

    if httpx_candidates:
        return httpx_result.copy(
            update={
                "status": "ok",
                "candidates": httpx_candidates[:limit],
                "message": None,
                "valid_candidate_count": len(httpx_candidates[:limit]),
            }
        )

    return CollectorResult(
        marketplace="AliExpress",
        status="empty",
        candidates=[],
        message="No public product candidates found.",
        search_query=query,
        search_url=search_url,
    )


async def enrich_aliexpress_candidate(candidate: CandidateProduct) -> CandidateProduct:
    if candidate.marketplace.lower() != "aliexpress":
        return candidate

    normalized_url = normalize_aliexpress_url(candidate.product_url)
    needs_enrichment = not candidate.title or not candidate.price or not candidate.image_url
    if not normalized_url or not needs_enrichment:
        return candidate.copy(update={"product_url": normalized_url or candidate.product_url})

    browser = None

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            page.set_default_timeout(10_000)
            await page.goto(normalized_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3_000)
            html = await page.content()
            final_url = normalize_aliexpress_url(page.url) or normalized_url
            await context.close()
            await browser.close()
            browser = None

        soup = BeautifulSoup(html, "html.parser")
        enriched_title = clean_candidate_title(_extract_detail_title(soup) or candidate.title)
        enriched_price = _extract_detail_price(soup, html) or candidate.price
        enriched_image = _extract_detail_image(soup) or candidate.image_url

        return candidate.copy(
            update={
                "title": enriched_title or candidate.title,
                "price": enriched_price,
                "product_url": final_url,
                "image_url": enriched_image,
            }
        )
    except Exception as exc:
        logger.info(
            "AliExpress enrichment failed for %s: %s: %s",
            normalized_url,
            exc.__class__.__name__,
            _short_error(exc),
        )
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        return candidate.copy(update={"product_url": normalized_url})


async def collect_aliexpress_candidates_playwright(
    query: str,
    limit: int = 5,
) -> list[CandidateProduct]:
    result = await _collect_aliexpress_candidates_playwright_result(query, limit=limit)
    return result.candidates


async def _collect_aliexpress_candidates_playwright_result(
    query: str,
    limit: int = 5,
) -> CollectorResult:
    search_url = f"https://www.aliexpress.com/wholesale?SearchText={quote_plus(query)}"
    browser = None

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            page.set_default_timeout(10_000)
            await page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(5_000)
            final_url = page.url
            page_title = await page.title()
            html = await page.content()
            page_status = _detect_aliexpress_page_status(final_url, page_title, html)
            login_wall = page_status == "login_required"
            logger.info("AliExpress page final URL: %s", final_url)
            logger.info("AliExpress page title: %s", page_title)
            logger.info("AliExpress login wall detected: %s", login_wall)
            logger.info("AliExpress page status: %s", page_status)

            selector_locator = page.locator("a[href*='/item/'], a[href*='item/']")
            selector_link_count = await selector_locator.count()
            all_anchor_locator = page.locator("a[href]")
            all_anchor_count = await all_anchor_locator.count()
            selector_cards = (
                []
                if page_status != "ok"
                else await _extract_dom_cards(
                    selector_locator,
                    selector_link_count,
                    source_query=query,
                    extraction_method="dom_selector",
                )
            )
            all_anchor_cards = (
                []
                if page_status != "ok"
                else await _extract_dom_cards(
                    all_anchor_locator,
                    all_anchor_count,
                    source_query=query,
                    extraction_method="dom_all_anchors",
                )
            )
            raw_cards = selector_cards + all_anchor_cards
            product_link_count = _count_product_anchor_records(raw_cards)
            logger.info("AliExpress product links found: %s", product_link_count)
            logger.info("AliExpress raw cards found: %s", len(raw_cards))
            await context.close()
            await browser.close()
            browser = None

        if page_status != "ok":
            logger.info("AliExpress candidates after filter: 0")
            return CollectorResult(
                marketplace="AliExpress",
                status=page_status,
                candidates=[],
                message=_collector_status_message("AliExpress", page_status),
                search_query=query,
                search_url=search_url,
                final_url=final_url,
                page_title=page_title,
                product_anchor_count=product_link_count,
                raw_candidate_count=0,
                valid_candidate_count=0,
            )

        dom_candidates = _deduplicate_candidates(_extract_from_dom_cards(raw_cards, limit))[:limit]
        logger.info("AliExpress candidates after filter: %s", len(dom_candidates))
        if dom_candidates:
            return CollectorResult(
                marketplace="AliExpress",
                status="ok",
                candidates=dom_candidates,
                search_query=query,
                search_url=search_url,
                final_url=final_url,
                page_title=page_title,
                product_anchor_count=product_link_count,
                raw_candidate_count=len(raw_cards),
                valid_candidate_count=len(dom_candidates),
            )

        soup = BeautifulSoup(html, "html.parser")
        html_candidates = _extract_from_product_links(
            soup,
            limit,
            source_query=query,
            extraction_method="html_anchor",
        )
        if len(html_candidates) < limit:
            html_candidates.extend(
                _extract_from_regex_links(
                    html,
                    limit - len(html_candidates),
                    source_query=query,
                )
            )
        if len(html_candidates) < limit:
            html_candidates.extend(
                _extract_from_embedded_json(
                    html,
                    limit - len(html_candidates),
                    source_query=query,
                )
            )
        html_candidates = _deduplicate_candidates(html_candidates)[:limit]
        logger.info("AliExpress candidates after HTML fallback filter: %s", len(html_candidates))
        return CollectorResult(
            marketplace="AliExpress",
            status="ok" if html_candidates else "empty",
            candidates=html_candidates,
            message=None if html_candidates else "No public product candidates found.",
            search_query=query,
            search_url=search_url,
            final_url=final_url,
            page_title=page_title,
            product_anchor_count=product_link_count,
            raw_candidate_count=len(raw_cards),
            valid_candidate_count=len(html_candidates),
        )
    except Exception as exc:
        logger.info("AliExpress Playwright fallback error: %s: %s", exc.__class__.__name__, _short_error(exc))
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        return CollectorResult(
            marketplace="AliExpress",
            status="empty",
            candidates=[],
            message=f"Playwright collection failed: {exc.__class__.__name__}",
            search_query=query,
            search_url=search_url,
        )


async def _collect_aliexpress_candidates_httpx(
    query: str,
    limit: int = 5,
) -> list[CandidateProduct]:
    result = await _collect_aliexpress_candidates_httpx_result(query, limit=limit)
    return result.candidates


async def _collect_aliexpress_candidates_httpx_result(
    query: str,
    limit: int = 5,
) -> CollectorResult:
    search_url = f"https://www.aliexpress.com/wholesale?SearchText={quote_plus(query)}"

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(12.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as client:
            response = await client.get(search_url)

        soup = BeautifulSoup(response.text, "html.parser")
        page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
        page_status = _detect_aliexpress_page_status(str(response.url), page_title, response.text)
        if page_status != "ok":
            return CollectorResult(
                marketplace="AliExpress",
                status=page_status,
                candidates=[],
                message=_collector_status_message("AliExpress", page_status),
                search_query=query,
                search_url=search_url,
                final_url=str(response.url),
                page_title=page_title,
            )

        if response.status_code >= 400:
            return CollectorResult(
                marketplace="AliExpress",
                status="empty",
                candidates=[],
                message=f"HTTP status {response.status_code}",
                search_query=query,
                search_url=search_url,
                final_url=str(response.url),
                page_title=page_title,
            )

        candidates = _extract_from_product_links(
            soup,
            limit,
            source_query=query,
            extraction_method="httpx_anchor",
        )

        if len(candidates) < limit:
            candidates.extend(
                _extract_from_regex_links(
                    response.text,
                    limit - len(candidates),
                    source_query=query,
                )
            )

        if len(candidates) < limit:
            candidates.extend(
                _extract_from_embedded_json(
                    response.text,
                    limit - len(candidates),
                    source_query=query,
                )
            )

        candidates = _deduplicate_candidates(candidates)[:limit]
        product_anchor_count = _count_product_anchor_records(
            [{"href": link.get("href") or ""} for link in soup.select("a[href]")]
        )
        return CollectorResult(
            marketplace="AliExpress",
            status="ok" if candidates else "empty",
            candidates=candidates,
            message=None if candidates else "No public product candidates found.",
            search_query=query,
            search_url=search_url,
            final_url=str(response.url),
            page_title=page_title,
            product_anchor_count=product_anchor_count,
            raw_candidate_count=product_anchor_count,
            valid_candidate_count=len(candidates),
        )
    except Exception as exc:
        return CollectorResult(
            marketplace="AliExpress",
            status="empty",
            candidates=[],
            message=f"httpx collection failed: {exc.__class__.__name__}",
            search_query=query,
            search_url=search_url,
        )


def _extract_from_product_links(
    soup: BeautifulSoup,
    limit: int,
    *,
    source_query: str | None = None,
    extraction_method: str = "html_anchor",
) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []
    links = soup.select("a[href]")

    for link in links:
        product_url = normalize_aliexpress_url(link.get("href") or "")
        if not _is_valid_product_url(product_url):
            continue

        card = _nearest_card(link)
        card_text = card.get_text("\n", strip=True) if card else link.get_text("\n", strip=True)
        price = extract_price_from_text(card_text)
        image_url = _extract_image_url(card or link)
        title = _extract_title_from_link_or_card(link, card_text)
        title = _fallback_title_if_needed(title, card_text, product_url, price, image_url)

        if not _has_candidate_signal(title, price, image_url):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="AliExpress",
                title=title,
                price=price,
                product_url=product_url,
                image_url=image_url,
                rating=_extract_rating_from_text(card_text),
                orders=_extract_orders_from_text(card_text),
                source_query=source_query,
                extraction_method=extraction_method,
                similarity_score=0,
                reason="",
            )
        )

        if len(candidates) >= limit:
            break

    return candidates


async def _extract_dom_cards(
    link_locator: Any,
    product_link_count: int,
    *,
    source_query: str | None = None,
    extraction_method: str = "dom_selector",
) -> list[dict[str, str]]:
    raw_cards: list[dict[str, str]] = []
    scan_count = min(product_link_count, DOM_LINK_SCAN_LIMIT)

    for index in range(scan_count):
        try:
            data = await link_locator.nth(index).evaluate(
                """
                (link) => {
                    const textOf = (node) => (node?.innerText || node?.textContent || "").trim();
                    const attr = (node, names) => {
                        if (!node) return "";
                        for (const name of names) {
                            const value = node.getAttribute(name);
                            if (value) return value;
                        }
                        return "";
                    };
                    const markerText = (node) => {
                        const attrs = [];
                        for (const item of node.attributes || []) {
                            if (item.name.startsWith("data-") || item.name === "class") {
                                attrs.push(item.value || "");
                            }
                        }
                        return attrs.join(" ").toLowerCase();
                    };
                    const hasPrice = (node) => /(?:US\\s*)?\\$\\s?\\d/.test(textOf(node));
                    let card = link;
                    for (let step = 0; step < 8 && card.parentElement; step += 1) {
                        card = card.parentElement;
                        const markers = markerText(card);
                        if (
                            /card|item|product|search|list|manhattan|multi--|organic/.test(markers) ||
                            (card.querySelector("img, source") && hasPrice(card))
                        ) {
                            break;
                        }
                    }
                    const image = card.querySelector("img, source") || link.querySelector("img, source");
                    return {
                        href: link.href || link.getAttribute("href") || "",
                        link_text: textOf(link),
                        link_title: attr(link, ["title", "aria-label"]),
                        card_text: textOf(card),
                        image_alt: attr(image, ["alt"]),
                        image_title: attr(image, ["title"]),
                        image_url: attr(image, ["src", "data-src", "image-src", "data-original", "data-lazy-src"]) || image?.currentSrc || "",
                        image_srcset: attr(image, ["srcset", "data-srcset"]),
                    };
                }
                """
            )
        except Exception:
            continue

        if isinstance(data, dict):
            raw_card = {str(key): str(value or "") for key, value in data.items()}
            raw_card["source_query"] = source_query or ""
            raw_card["extraction_method"] = extraction_method
            raw_cards.append(raw_card)

    return raw_cards


def _extract_from_dom_cards(raw_cards: list[dict[str, str]], limit: int) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []

    for raw_card in raw_cards:
        product_url = normalize_aliexpress_url(raw_card.get("href", ""))
        if not _is_valid_product_url(product_url):
            continue

        card_text = raw_card.get("card_text", "")
        price = extract_price_from_text(card_text)
        image_url = normalize_image_url(raw_card.get("image_url")) or normalize_image_url(
            _first_srcset_url(raw_card.get("image_srcset"))
        )
        title = _extract_title_from_dom_card(raw_card, card_text)
        title = _fallback_title_if_needed(title, card_text, product_url, price, image_url)

        if not _has_candidate_signal(title, price, image_url):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="AliExpress",
                title=title,
                price=price,
                product_url=product_url,
                image_url=image_url,
                rating=_extract_rating_from_text(card_text),
                orders=_extract_orders_from_text(card_text),
                source_query=raw_card.get("source_query") or None,
                extraction_method=raw_card.get("extraction_method") or "dom_selector",
                similarity_score=0,
                reason="",
            )
        )

        if len(candidates) >= limit:
            break

    return candidates


def _extract_from_embedded_json(
    html: str,
    limit: int,
    *,
    source_query: str | None = None,
) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []
    seen_ids: set[str] = set()

    for match in re.finditer(r'"(?:productId|itemId|item_id)"\s*:\s*"?(\d{6,})"?', html):
        product_id = match.group(1)
        if product_id in seen_ids:
            continue

        seen_ids.add(product_id)
        window = html[max(match.start() - 3500, 0) : min(match.end() + 3500, len(html))]
        title = clean_candidate_title(
            _extract_json_string(window, ["title", "subject", "productTitle", "itemTitle"]) or ""
        )

        if not _is_valid_candidate_title(title):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="AliExpress",
                title=title,
                price=extract_price_from_text(window),
                product_url=f"https://www.aliexpress.com/item/{product_id}.html",
                image_url=normalize_image_url(
                    _extract_json_string(window, ["imageUrl", "imgUrl", "image", "productImage"])
                ),
                rating=_extract_rating_from_text(window),
                orders=_extract_orders_from_text(window),
                source_query=source_query,
                extraction_method="embedded_json",
                similarity_score=0,
                reason="",
            )
        )

        if len(candidates) >= limit:
            break

    return candidates


def _extract_from_regex_links(
    html: str,
    limit: int,
    *,
    source_query: str | None = None,
) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []
    seen: set[str] = set()
    patterns = (
        r"https?:\\?/\\?/(?:[a-z]{2}\.)?(?:www\.)?aliexpress\.(?:com|us)\\?/item\\?/(\d{6,})\.html",
        r"//(?:[a-z]{2}\.)?(?:www\.)?aliexpress\.(?:com|us)/item/(\d{6,})\.html",
        r"/item/(\d{6,})\.html",
        r'"(?:productId|itemId|item_id)"\s*:\s*"?(\d{6,})"?',
    )

    for pattern in patterns:
        for match in re.finditer(pattern, html or "", flags=re.IGNORECASE):
            product_id = match.group(1)
            product_url = f"https://www.aliexpress.com/item/{product_id}.html"
            if product_url in seen or not _is_valid_product_url(product_url):
                continue

            seen.add(product_url)
            window = html[max(match.start() - 2500, 0) : min(match.end() + 2500, len(html))]
            title = clean_candidate_title(
                _extract_json_string(window, ["title", "subject", "productTitle", "itemTitle"]) or ""
            )
            title = _fallback_title_if_needed(
                title,
                BeautifulSoup(window, "html.parser").get_text("\n", strip=True),
                product_url,
                extract_price_from_text(window),
                None,
            )
            if not _has_candidate_signal(title, extract_price_from_text(window), None):
                title = _title_from_product_url(product_url)

            candidates.append(
                CandidateProduct(
                    marketplace="AliExpress",
                    title=title,
                    price=extract_price_from_text(window),
                    product_url=product_url,
                    image_url=normalize_image_url(
                        _extract_json_string(window, ["imageUrl", "imgUrl", "image", "productImage"])
                    ),
                    rating=_extract_rating_from_text(window),
                    orders=_extract_orders_from_text(window),
                    source_query=source_query,
                    extraction_method="html_regex",
                    similarity_score=0,
                    reason="",
                )
            )

            if len(candidates) >= limit:
                return candidates

    return candidates


def normalize_aliexpress_url(url: str) -> str:
    value = (url or "").strip()
    if not value or value.startswith("javascript:") or value.startswith("data:"):
        return ""

    value = unquote(value)
    if value.startswith("//"):
        value = f"https:{value}"
    elif value.startswith("/"):
        value = f"https://www.aliexpress.com{value}"
    elif not value.startswith(("http://", "https://")):
        value = urljoin("https://www.aliexpress.com", value)

    parsed = urlsplit(value)
    item_match = re.search(r"(?:/item/|item/)(\d{6,})(?:\.html)?", parsed.path)
    if not item_match:
        item_match = re.search(r"(?:productId|itemId|item_id)=(\d{6,})", parsed.query)

    if item_match:
        path = f"/item/{item_match.group(1)}.html"
        return urlunsplit(("https", "www.aliexpress.com", path, "", ""))

    if "aliexpress.com" in parsed.netloc:
        return urlunsplit(("https", "www.aliexpress.com", parsed.path, "", ""))

    return urlunsplit((parsed.scheme or "https", parsed.netloc, parsed.path, "", ""))


def normalize_image_url(url: str | None) -> str | None:
    value = (url or "").strip()
    if not value or value.startswith("data:"):
        return None

    if value.startswith("//"):
        return f"https:{value}"

    if value.startswith("/"):
        return f"https://www.aliexpress.com{value}"

    if value.startswith(("http://", "https://")):
        return value

    return urljoin("https://www.aliexpress.com", value)


def clean_candidate_title(text: str) -> str:
    value = re.sub(r"\s+", " ", text or "").strip()
    value = re.sub(r"(?i)^(?:aliexpress|welcome|shop|official store)\s*[-|:]\s*", "", value)
    value = re.sub(r"(?i)\b(?:add to cart|buy now|view more|free shipping|choice)\b", " ", value)
    value = re.sub(
        r"(?i)\b(?:US\s*)?\$\s?\d+(?:[.,]\d+)?(?:\s?-\s?(?:US\s*)?\$\s?\d+(?:[.,]\d+)?)?",
        "",
        value,
    )
    value = re.sub(r"(?i)\bsold by\b.*$", "", value)
    value = _remove_repeated_words(value)
    value = re.sub(r"\s+", " ", value).strip(" -|•")

    if len(value) > MAX_TITLE_LENGTH:
        value = value[:MAX_TITLE_LENGTH].rsplit(" ", 1)[0].strip()

    return value


def extract_price_from_text(text: str) -> str | None:
    patterns = [
        r"(?:US\s*)?\$\s?\d{1,5}(?:[.,]\d{1,2})?(?:\s?[-–]\s?(?:US\s*)?\$?\s?\d{1,5}(?:[.,]\d{1,2})?)?",
        r"\d{1,5}(?:[.,]\d{1,2})?\s?USD",
    ]

    for pattern in patterns:
        match = re.search(pattern, text or "", flags=re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip()

    return None


def _extract_rating_from_text(text: str) -> str | None:
    match = re.search(r"\b([1-5](?:[.,]\d)?)\s*(?:/ ?5|stars?)?\b", text or "", flags=re.IGNORECASE)
    if not match:
        return None

    return match.group(1).replace(",", ".")


def _extract_orders_from_text(text: str) -> str | None:
    patterns = (
        r"\b\d[\d,.\s]*\+?\s*(?:sold|orders?)\b",
        r"\b(?:sold|orders?)\s*\d[\d,.\s]*\+?\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text or "", flags=re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip()

    return None


def _extract_title_from_dom_card(raw_card: dict[str, str], card_text: str) -> str:
    candidates = [
        raw_card.get("link_title"),
        raw_card.get("image_alt"),
        raw_card.get("image_title"),
        raw_card.get("link_text"),
        _title_from_parent_text(card_text),
    ]

    for candidate in candidates:
        title = clean_candidate_title(candidate or "")
        if _is_valid_candidate_title(title):
            return title

    for candidate in candidates:
        title = clean_candidate_title(candidate or "")
        if title and not _is_navigation_title(title):
            return title

    return ""


def _extract_title_from_link_or_card(link: Any, card_text: str) -> str:
    image = link.find("img")
    candidates = [
        link.get("title"),
        link.get("aria-label"),
        image.get("alt") if image else None,
        _text_from_title_like_child(link),
        link.get_text(" ", strip=True),
        _title_from_parent_text(card_text),
    ]

    for candidate in candidates:
        title = clean_candidate_title(candidate or "")
        if _is_valid_candidate_title(title):
            return title

    return ""


def _fallback_title_if_needed(
    title: str,
    card_text: str,
    product_url: str,
    price: str | None,
    image_url: str | None,
) -> str:
    cleaned = clean_candidate_title(title)
    if _is_valid_candidate_title(cleaned):
        return cleaned

    if not (price or image_url):
        return cleaned

    for candidate in (_best_imperfect_title(card_text), cleaned, _title_from_product_url(product_url)):
        fallback = clean_candidate_title(candidate or "")
        if fallback and not _is_navigation_title(fallback):
            return fallback

    return cleaned


def _title_from_parent_text(text: str) -> str:
    lines = [
        clean_candidate_title(line)
        for line in re.split(r"[\n\r]+", text or "")
        if clean_candidate_title(line)
    ]
    useful_lines = [
        line
        for line in lines
        if _is_valid_candidate_title(line) and not extract_price_from_text(line)
    ]

    if not useful_lines:
        return ""

    return max(useful_lines, key=len)


def _best_imperfect_title(text: str) -> str:
    lines = [
        clean_candidate_title(line)
        for line in re.split(r"[\n\r]+", text or "")
        if clean_candidate_title(line)
    ]
    useful_lines = [
        line
        for line in lines
        if len(line) >= 5 and not extract_price_from_text(line) and not _is_navigation_title(line)
    ]

    return max(useful_lines, key=len) if useful_lines else ""


def _title_from_product_url(product_url: str) -> str:
    match = re.search(r"/item/(\d{6,})\.html", product_url or "")
    if not match:
        return ""

    return f"AliExpress item {match.group(1)}"


def _text_from_title_like_child(link: Any) -> str | None:
    for selector in ("[title]", "[class*='title']", "[class*='name']", "h3"):
        element = link.select_one(selector)
        if element:
            text = element.get("title") or element.get_text(" ", strip=True)
            if text:
                return text

    return None


def _looks_like_login_wall(final_url: str, page_title: str, html: str) -> bool:
    url = (final_url or "").lower()
    title = (page_title or "").lower()
    html_head = (html or "")[:15_000].lower()

    if any(marker in url for marker in ("login.aliexpress", "passport.aliexpress", "account.aliexpress")):
        return True

    if "sign in" in title and "aliexpress" in title:
        return True

    form_markers = ("fm-login-id", "login-form", "loginpassword", "sign-in-form")
    return any(marker in html_head for marker in form_markers) and "password" in html_head


def _detect_aliexpress_page_status(final_url: str, page_title: str, html: str) -> str:
    if _looks_like_blocked_page(final_url, page_title, html):
        return "blocked"

    if _looks_like_login_wall(final_url, page_title, html):
        return "login_required"

    return "ok"


def _looks_like_blocked_page(final_url: str, page_title: str, html: str) -> bool:
    url = (final_url or "").lower()
    title = (page_title or "").lower()
    text = BeautifulSoup((html or "")[:40_000], "html.parser").get_text(" ", strip=True).lower()

    if any(marker in url for marker in ("/punish", "captcha", "security", "robot")):
        return True

    if any(marker in title for marker in ("captcha interception", "security check", "robot check")):
        return True

    return any(marker in text for marker in BLOCKED_TEXT_MARKERS)


def _collector_status_message(marketplace: str, status: str) -> str | None:
    if status == "blocked":
        return f"{marketplace} showed a protection page."

    if status == "login_required":
        return f"{marketplace} requires login for this page."

    if status == "empty":
        return "No public product candidates found."

    return None


def _nearest_card(link: Any) -> Any | None:
    current = link

    for _ in range(6):
        current = current.parent
        if current is None:
            return None

        class_text = " ".join(current.get("class", []))
        data_text = " ".join(f"{key}={value}" for key, value in current.attrs.items() if key.startswith("data-"))
        marker_text = f"{class_text} {data_text}".lower()
        if any(marker in marker_text for marker in ("card", "item", "product", "search", "list")):
            return current

        if current.find("img") and extract_price_from_text(current.get_text(" ", strip=True)):
            return current

    return link.parent


def _extract_image_url(element: Any) -> str | None:
    for image in element.select("img, source"):
        for attribute in ("src", "data-src", "image-src", "data-original", "data-lazy-src"):
            normalized = normalize_image_url(image.get(attribute))
            if normalized:
                return normalized

        srcset = image.get("srcset") or image.get("data-srcset")
        if srcset:
            first_src = _first_srcset_url(srcset)
            normalized = normalize_image_url(first_src)
            if normalized:
                return normalized

    return None


def _extract_detail_title(soup: BeautifulSoup) -> str | None:
    candidates = [
        _meta_content(soup, "og:title"),
        _meta_content(soup, "twitter:title"),
        _text_from_first(
            soup,
            [
                "h1",
                "[data-pl='product-title']",
                "[class*='product-title']",
                "[class*='Product_Title']",
                "[class*='title--']",
            ],
        ),
    ]

    for data in _iter_json_dicts(soup):
        for key in ("title", "subject", "productTitle", "itemTitle", "name"):
            value = data.get(key)
            if isinstance(value, str):
                candidates.append(value)

    for candidate in candidates:
        title = clean_candidate_title(candidate or "")
        if _is_valid_candidate_title(title):
            return title

    return None


def _extract_detail_price(soup: BeautifulSoup, html: str) -> str | None:
    selectors = [
        "[class*='price']",
        "[data-pl*='price']",
        "[aria-label*='$']",
        "span",
        "div",
    ]

    for selector in selectors:
        for element in soup.select(selector):
            price = extract_price_from_text(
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

    for data in _iter_json_dicts(soup):
        for key in ("salePrice", "price", "minPrice", "maxPrice", "formattedPrice", "displayPrice"):
            value = data.get(key)
            if isinstance(value, (int, float)):
                return f"${value}"
            if isinstance(value, str):
                price = extract_price_from_text(value)
                if price:
                    return price

    return extract_price_from_text(html)


def _extract_detail_image(soup: BeautifulSoup) -> str | None:
    candidates = [
        _meta_content(soup, "og:image"),
        _meta_content(soup, "og:image:secure_url"),
        _meta_content(soup, "twitter:image"),
        _meta_content(soup, "image"),
    ]

    for data in _iter_json_dicts(soup):
        for key in ("imageUrl", "imgUrl", "image", "productImage", "mainImage"):
            value = data.get(key)
            if isinstance(value, str):
                candidates.append(value)
            elif isinstance(value, list):
                candidates.extend(item for item in value if isinstance(item, str))

    for image in soup.select("img, source"):
        candidates.append(
            image.get("src")
            or image.get("data-src")
            or image.get("data-original")
            or image.get("data-lazy-src")
            or _first_srcset_url(image.get("srcset") or image.get("data-srcset"))
        )

    for candidate in candidates:
        normalized = normalize_image_url(candidate)
        if normalized:
            return normalized

    return None


def _iter_json_dicts(soup: BeautifulSoup) -> list[dict[str, Any]]:
    dicts: list[dict[str, Any]] = []

    for script in soup.find_all("script"):
        raw = script.string or script.get_text()
        if not raw or not any(marker in raw.lower() for marker in ("product", "price", "image", "title")):
            continue

        for candidate in _extract_json_objects(raw):
            if isinstance(candidate, dict):
                dicts.extend(_flatten_dicts(candidate))

    return dicts


def _extract_json_objects(text: str) -> list[Any]:
    objects: list[Any] = []
    decoder = json.JSONDecoder()

    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue

        objects.append(value)
        if len(objects) >= 20:
            break

    return objects


def _flatten_dicts(value: Any) -> list[dict[str, Any]]:
    dicts: list[dict[str, Any]] = []

    if isinstance(value, dict):
        dicts.append(value)
        for item in value.values():
            dicts.extend(_flatten_dicts(item))
    elif isinstance(value, list):
        for item in value:
            dicts.extend(_flatten_dicts(item))

    return dicts


def _extract_json_string(text: str, keys: list[str]) -> str | None:
    for key in keys:
        pattern = rf'"{re.escape(key)}"\s*:\s*"((?:\\.|[^"\\])*)"'
        match = re.search(pattern, text)
        if match:
            try:
                return json.loads(f'"{match.group(1)}"')
            except json.JSONDecodeError:
                return match.group(1)

    return None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    for attribute in ("property", "name", "itemprop"):
        element = soup.find("meta", attrs={attribute: key})
        if element and element.get("content"):
            return str(element["content"])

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


def _remove_repeated_words(text: str) -> str:
    words = re.split(r"(\s+)", text or "")
    result: list[str] = []
    previous_word = ""

    for part in words:
        normalized = part.lower().strip(" ,;:.-|")
        if normalized and normalized == previous_word:
            continue
        result.append(part)
        if normalized:
            previous_word = normalized

    return "".join(result)


def _is_valid_product_url(product_url: str) -> bool:
    is_valid, _ = validate_candidate_url(product_url)
    return is_valid


def _count_product_anchor_records(raw_cards: list[dict[str, str]]) -> int:
    seen: set[str] = set()

    for raw_card in raw_cards:
        product_url = normalize_aliexpress_url(raw_card.get("href", ""))
        if _is_valid_product_url(product_url):
            seen.add(product_url)

    return len(seen)


def _is_navigation_title(title: str) -> bool:
    normalized = clean_candidate_title(title).lower()
    if not normalized:
        return True

    if normalized in NAVIGATION_TITLE_MARKERS:
        return True

    return any(marker in normalized for marker in ("privacy policy", "terms of use", "cookie", "download app"))


def _has_candidate_signal(title: str, price: str | None, image_url: str | None) -> bool:
    if _is_valid_candidate_title(title):
        return True

    if not (price or image_url):
        return False

    normalized = clean_candidate_title(title).lower()
    if _is_navigation_title(normalized):
        return False

    return len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) >= 5


def _is_valid_candidate_title(title: str) -> bool:
    normalized = clean_candidate_title(title).lower()
    if len(normalized) < 5:
        return False

    if _is_navigation_title(normalized):
        return False

    if extract_price_from_text(normalized) and len(normalized) < 45:
        return False

    if len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) < 5:
        return False

    return True


def _deduplicate_candidates(candidates: list[CandidateProduct]) -> list[CandidateProduct]:
    seen: set[str] = set()
    unique: list[CandidateProduct] = []

    for candidate in candidates:
        key = normalize_aliexpress_url(candidate.product_url)
        if not key or key in seen or not _is_valid_product_url(key):
            continue

        seen.add(key)
        candidate.product_url = key
        unique.append(candidate)

    return unique


def _short_error(exc: Exception) -> str:
    message = re.sub(r"\s+", " ", str(exc)).strip()
    return message[:240]


def _count_with_price(candidates: list[CandidateProduct]) -> int:
    return sum(1 for candidate in candidates if candidate.price)
