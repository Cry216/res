from __future__ import annotations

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
NAVIGATION_TEXT = {
    "home",
    "categories",
    "sign in",
    "join free",
    "messages",
    "orders",
    "cart",
    "supplier",
    "request for quotation",
}
DOM_LINK_SCAN_LIMIT = 140
logger = logging.getLogger(__name__)
BLOCKED_TEXT_MARKERS = (
    "captcha interception",
    "captcha",
    "interception",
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


async def collect_alibaba_candidates(query: str, limit: int = 5) -> list[CandidateProduct]:
    result = await collect_alibaba_candidates_result(query, limit=limit)
    return result.candidates


async def collect_alibaba_candidates_result(query: str, limit: int = 5) -> CollectorResult:
    search_url = f"https://www.alibaba.com/trade/search?SearchText={quote_plus(query)}"
    logger.info("Alibaba search query: %s", query)
    logger.info("Alibaba target URL: %s", search_url)

    result = await _collect_with_playwright_result(search_url, query=query, limit=limit)
    if result.status in {"blocked", "login_required"}:
        return result

    candidates = result.candidates
    if not candidates:
        result = await _collect_with_httpx_result(search_url, query=query, limit=limit)
        if result.status in {"blocked", "login_required"}:
            return result
        candidates = result.candidates

    candidates = _deduplicate_candidates(candidates)[:limit]
    price_count = sum(1 for candidate in candidates if candidate.price)
    logger.info(
        "Alibaba candidates found: %s, prices: %s, images: %s",
        len(candidates),
        price_count,
        sum(1 for candidate in candidates if candidate.image_url),
    )
    logger.info("Alibaba prices extracted: %s", price_count)
    logger.info("Alibaba candidates after filter: %s", len(candidates))
    return CollectorResult(
        marketplace="Alibaba",
        status="ok" if candidates else "empty",
        candidates=candidates,
        message=None if candidates else "No public product candidates found.",
        search_query=query,
        search_url=search_url,
        final_url=result.final_url,
        page_title=result.page_title,
        product_anchor_count=result.product_anchor_count,
        raw_candidate_count=result.raw_candidate_count,
        valid_candidate_count=len(candidates),
    )


async def _collect_with_playwright(search_url: str, limit: int) -> list[CandidateProduct]:
    result = await _collect_with_playwright_result(search_url, query="", limit=limit)
    return result.candidates


async def _collect_with_playwright_result(search_url: str, query: str, limit: int) -> CollectorResult:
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
            page.set_default_timeout(12_000)
            await page.goto(search_url, wait_until="domcontentloaded", timeout=35_000)
            await page.wait_for_timeout(5_000)
            final_url = page.url
            page_title = await page.title()
            html = await page.content()
            page_status = _detect_alibaba_page_status(final_url, page_title, html)
            login_wall = page_status == "login_required"
            logger.info("Alibaba page final URL: %s", final_url)
            logger.info("Alibaba page title: %s", page_title)
            logger.info("Alibaba login wall detected: %s", login_wall)
            logger.info("Alibaba page status: %s", page_status)

            selector_locator = page.locator("a[href*='/product-detail/'], a[href*='alibaba.com/product-detail']")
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
            logger.info("Alibaba product links found: %s", product_link_count)
            logger.info("Alibaba raw cards found: %s", len(raw_cards))
            await context.close()
            await browser.close()
            browser = None

        if page_status != "ok":
            logger.info("Alibaba candidates after filter: 0")
            return CollectorResult(
                marketplace="Alibaba",
                status=page_status,
                candidates=[],
                message=_collector_status_message("Alibaba", page_status),
                search_query=query,
                search_url=search_url,
                final_url=final_url,
                page_title=page_title,
                product_anchor_count=product_link_count,
                raw_candidate_count=0,
                valid_candidate_count=0,
            )

        dom_candidates = _deduplicate_candidates(_extract_candidates_from_dom_cards(raw_cards, limit))[:limit]
        logger.info("Alibaba candidates after DOM filter: %s", len(dom_candidates))
        if dom_candidates:
            return CollectorResult(
                marketplace="Alibaba",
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

        html_candidates = _extract_candidates_from_html(
            html,
            limit,
            source_query=query,
            extraction_method="html_anchor",
        )
        if len(html_candidates) < limit:
            html_candidates.extend(
                _extract_candidates_from_regex(
                    html,
                    limit - len(html_candidates),
                    source_query=query,
                )
            )
        html_candidates = _deduplicate_candidates(html_candidates)[:limit]
        logger.info("Alibaba candidates after HTML fallback filter: %s", len(html_candidates))
        return CollectorResult(
            marketplace="Alibaba",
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
        logger.info("Alibaba Playwright collection failed: %s: %s", exc.__class__.__name__, _short_error(exc))
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        return CollectorResult(
            marketplace="Alibaba",
            status="empty",
            candidates=[],
            message=f"Playwright collection failed: {exc.__class__.__name__}",
            search_query=query,
            search_url=search_url,
        )


async def _collect_with_httpx(search_url: str, limit: int) -> list[CandidateProduct]:
    result = await _collect_with_httpx_result(search_url, query="", limit=limit)
    return result.candidates


async def _collect_with_httpx_result(search_url: str, query: str, limit: int) -> CollectorResult:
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
        page_status = _detect_alibaba_page_status(str(response.url), page_title, response.text)
        if page_status != "ok":
            return CollectorResult(
                marketplace="Alibaba",
                status=page_status,
                candidates=[],
                message=_collector_status_message("Alibaba", page_status),
                search_query=query,
                search_url=search_url,
                final_url=str(response.url),
                page_title=page_title,
            )

        if response.status_code >= 400:
            return CollectorResult(
                marketplace="Alibaba",
                status="empty",
                candidates=[],
                message=f"HTTP status {response.status_code}",
                search_query=query,
                search_url=search_url,
                final_url=str(response.url),
                page_title=page_title,
            )

        candidates = _extract_candidates_from_html(
            response.text,
            limit,
            source_query=query,
            extraction_method="httpx_anchor",
        )
        if len(candidates) < limit:
            candidates.extend(
                _extract_candidates_from_regex(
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
            marketplace="Alibaba",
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
            marketplace="Alibaba",
            status="empty",
            candidates=[],
            message=f"httpx collection failed: {exc.__class__.__name__}",
            search_query=query,
            search_url=search_url,
        )


def _extract_candidates_from_html(
    html: str,
    limit: int,
    *,
    source_query: str | None = None,
    extraction_method: str = "html_anchor",
) -> list[CandidateProduct]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[CandidateProduct] = []

    for link in soup.select("a[href]"):
        product_url = normalize_alibaba_url(link.get("href") or "")
        if not _is_valid_product_url(product_url):
            continue

        card = _nearest_card(link)
        card_text = card.get_text("\n", strip=True) if card else link.get_text("\n", strip=True)
        price = extract_price_from_text(card_text)
        image_url = _extract_image_url(card or link)
        title = _extract_title(link, card_text)
        title = _fallback_title_if_needed(title, card_text, product_url, price, image_url)
        if not _has_candidate_signal(title, price, image_url):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="Alibaba",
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


def _extract_candidates_from_regex(
    html: str,
    limit: int,
    *,
    source_query: str | None = None,
) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []
    seen: set[str] = set()
    patterns = (
        r"https?:\\?/\\?/[^\"'<>\s]+?alibaba\.com\\?/product-detail\\?/[^\"'<>\s]+?\.html",
        r"//[^\"'<>\s]+?alibaba\.com/product-detail/[^\"'<>\s]+?\.html",
        r"/product-detail/[^\"'<>\s]+?\.html",
    )

    for pattern in patterns:
        for match in re.finditer(pattern, html or "", flags=re.IGNORECASE):
            raw_url = match.group(0).replace("\\/", "/")
            product_url = normalize_alibaba_url(raw_url)
            if not _is_valid_product_url(product_url) or product_url in seen:
                continue

            seen.add(product_url)
            window = html[max(match.start() - 2500, 0) : min(match.end() + 2500, len(html))]
            text = BeautifulSoup(window, "html.parser").get_text("\n", strip=True)
            price = extract_price_from_text(text)
            title = _fallback_title_if_needed("", text, product_url, price, None)

            candidates.append(
                CandidateProduct(
                    marketplace="Alibaba",
                    title=title or _title_from_product_url(product_url),
                    price=price,
                    product_url=product_url,
                    image_url=_extract_regex_image(window),
                    rating=_extract_rating_from_text(text),
                    orders=_extract_orders_from_text(text),
                    source_query=source_query,
                    extraction_method="html_regex",
                    similarity_score=0,
                    reason="",
                )
            )

            if len(candidates) >= limit:
                return candidates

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
                    const hasPrice = (node) => /(?:\\$\\s?\\d|\\d[\\d\\s.,]*\\s?(?:₸|KZT))/i.test(textOf(node));
                    let card = link;
                    for (let step = 0; step < 8 && card.parentElement; step += 1) {
                        card = card.parentElement;
                        const markers = markerText(card);
                        if (
                            /card|item|product|organic|search|list|gallery|offer/.test(markers) ||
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
                        image_url: attr(image, ["src", "data-src", "data-lazy-src", "data-original"]) || image?.currentSrc || "",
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


def _extract_candidates_from_dom_cards(raw_cards: list[dict[str, str]], limit: int) -> list[CandidateProduct]:
    candidates: list[CandidateProduct] = []

    for raw_card in raw_cards:
        product_url = normalize_alibaba_url(raw_card.get("href", ""))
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
                marketplace="Alibaba",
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


def normalize_alibaba_url(url: str) -> str:
    value = (url or "").strip()
    if not value or value.startswith(("javascript:", "data:")):
        return ""

    value = unquote(value).replace("\\/", "/")
    if value.startswith("//"):
        value = f"https:{value}"
    elif value.startswith("/"):
        value = f"https://www.alibaba.com{value}"
    elif not value.startswith(("http://", "https://")):
        value = urljoin("https://www.alibaba.com", value)

    parsed = urlsplit(value)
    if "alibaba.com" not in parsed.netloc or "/product-detail/" not in parsed.path:
        return ""

    return urlunsplit(("https", parsed.netloc or "www.alibaba.com", parsed.path, "", ""))


def extract_price_from_text(text: str) -> str | None:
    number = r"(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,6})(?:[.,]\d{1,2})?"
    patterns = [
        rf"{number}\s?[-–]\s?{number}\s?(?:₸|KZT)",
        rf"(?:₸|KZT)\s?{number}(?:\s?[-–]\s?{number})?",
        rf"{number}\s?(?:₸|KZT)",
        r"(?:US\s*)?\$\s?\d{1,6}(?:[.,]\d{1,2})?(?:\s?[-–]\s?(?:US\s*)?\$?\s?\d{1,6}(?:[.,]\d{1,2})?)?",
        r"(?:CN¥|CNY|RMB|¥)\s?\d{1,6}(?:[.,]\d{1,2})?",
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
        r"\b\d[\d,.\s]*\+?\s*(?:sold|orders?|pieces?)\b",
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
        title = clean_title(candidate or "")
        if _is_valid_title(title):
            return title

    for candidate in candidates:
        title = clean_title(candidate or "")
        if title and not _is_navigation_title(title):
            return title

    return ""


def _extract_title(link: Any, card_text: str) -> str:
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
        title = clean_title(candidate or "")
        if _is_valid_title(title):
            return title

    return ""


def _fallback_title_if_needed(
    title: str,
    card_text: str,
    product_url: str,
    price: str | None,
    image_url: str | None,
) -> str:
    cleaned = clean_title(title)
    if _is_valid_title(cleaned):
        return cleaned

    if not (price or image_url):
        return cleaned

    for candidate in (_best_imperfect_title(card_text), cleaned, _title_from_product_url(product_url)):
        fallback = clean_title(candidate or "")
        if fallback and not _is_navigation_title(fallback):
            return fallback

    return cleaned


def clean_title(text: str) -> str:
    value = re.sub(r"\s+", " ", text or "").strip()
    value = re.sub(r"(?i)\b(?:verified supplier|trade assurance|contact supplier|chat now)\b", " ", value)
    value = re.sub(r"(?i)\b(?:min\.?\s*order|pieces?|sets?|bags?)\b.*$", "", value)
    value = re.sub(r"(?:US\s*)?\$\s?\d{1,6}(?:[.,]\d{1,2})?.*$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\d[\d \u00a0.,]*\s?(?:₸|KZT).*$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+", " ", value).strip(" -|•")

    if len(value) > 160:
        value = value[:160].rsplit(" ", 1)[0].strip()

    return value


def _title_from_parent_text(text: str) -> str:
    lines = [
        clean_title(line)
        for line in re.split(r"[\n\r]+", text or "")
        if clean_title(line)
    ]
    useful = [line for line in lines if _is_valid_title(line) and not extract_price_from_text(line)]
    return max(useful, key=len) if useful else ""


def _best_imperfect_title(text: str) -> str:
    lines = [
        clean_title(line)
        for line in re.split(r"[\n\r]+", text or "")
        if clean_title(line)
    ]
    useful = [line for line in lines if len(line) >= 5 and not extract_price_from_text(line) and not _is_navigation_title(line)]
    return max(useful, key=len) if useful else ""


def _title_from_product_url(product_url: str) -> str:
    match = re.search(r"_(\d{6,})\.html", product_url or "")
    if not match:
        return ""

    return f"Alibaba product {match.group(1)}"


def _text_from_title_like_child(link: Any) -> str | None:
    for selector in ("[title]", "[class*='title']", "[class*='name']", "h2", "h3"):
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

    if any(marker in url for marker in ("login.alibaba", "passport.alibaba", "accounts.alibaba")):
        return True

    if "sign in" in title and "alibaba" in title:
        return True

    form_markers = ("login-form", "sign-in-form", "fm-login-id")
    return any(marker in html_head for marker in form_markers) and "password" in html_head


def _detect_alibaba_page_status(final_url: str, page_title: str, html: str) -> str:
    if _looks_like_blocked_page(final_url, page_title, html):
        return "blocked"

    if _looks_like_login_wall(final_url, page_title, html):
        return "login_required"

    return "ok"


def _looks_like_blocked_page(final_url: str, page_title: str, html: str) -> bool:
    url = (final_url or "").lower()
    title = (page_title or "").lower()
    text = BeautifulSoup((html or "")[:40_000], "html.parser").get_text(" ", strip=True).lower()

    if any(marker in url for marker in ("captcha", "security", "robot", "punish")):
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

    for _ in range(7):
        current = current.parent
        if current is None:
            return None

        class_text = " ".join(current.get("class", []))
        data_text = " ".join(f"{key}={value}" for key, value in current.attrs.items() if key.startswith("data-"))
        marker_text = f"{class_text} {data_text}".lower()
        if any(marker in marker_text for marker in ("card", "item", "product", "organic", "search")):
            return current

        if current.find("img") and extract_price_from_text(current.get_text(" ", strip=True)):
            return current

    return link.parent


def _extract_image_url(element: Any) -> str | None:
    for image in element.select("img, source"):
        for attribute in ("src", "data-src", "data-lazy-src", "data-original"):
            normalized = normalize_image_url(image.get(attribute))
            if normalized:
                return normalized

        srcset = image.get("srcset") or image.get("data-srcset")
        if srcset:
            normalized = normalize_image_url(srcset.split(",", 1)[0].strip().split(" ", 1)[0])
            if normalized:
                return normalized

    return None


def _extract_regex_image(text: str) -> str | None:
    match = re.search(
        r"(https?:\\?/\\?/[^\"'<>\s]+?\.(?:jpg|jpeg|png|webp))",
        text or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    return normalize_image_url(match.group(1).replace("\\/", "/"))


def _first_srcset_url(srcset: str | None) -> str | None:
    if not srcset:
        return None

    return srcset.split(",", 1)[0].strip().split(" ", 1)[0]


def normalize_image_url(url: str | None) -> str | None:
    value = (url or "").strip()
    if not value or value.startswith("data:"):
        return None

    if value.startswith("//"):
        return f"https:{value}"

    if value.startswith("/"):
        return f"https://www.alibaba.com{value}"

    if value.startswith(("http://", "https://")):
        return value

    return urljoin("https://www.alibaba.com", value)


def _is_navigation_title(title: str) -> bool:
    normalized = clean_title(title).lower()
    if not normalized:
        return True

    if normalized in NAVIGATION_TEXT:
        return True

    return any(marker in normalized for marker in ("privacy policy", "cookie", "filter by", "sort by"))


def _has_candidate_signal(title: str, price: str | None, image_url: str | None) -> bool:
    if _is_valid_title(title):
        return True

    if not (price or image_url):
        return False

    normalized = clean_title(title).lower()
    if _is_navigation_title(normalized):
        return False

    return len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) >= 5


def _is_valid_title(title: str) -> bool:
    normalized = clean_title(title).lower()
    if len(normalized) < 5:
        return False

    if _is_navigation_title(normalized):
        return False

    if len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) < 5:
        return False

    return True


def _deduplicate_candidates(candidates: list[CandidateProduct]) -> list[CandidateProduct]:
    seen: set[str] = set()
    unique: list[CandidateProduct] = []

    for candidate in candidates:
        key = normalize_alibaba_url(candidate.product_url)
        if not key or key in seen or not _is_valid_product_url(key):
            continue

        seen.add(key)
        candidate.product_url = key
        unique.append(candidate)

    return unique


def _is_valid_product_url(product_url: str) -> bool:
    is_valid, _ = validate_candidate_url(product_url)
    return is_valid


def _count_product_anchor_records(raw_cards: list[dict[str, str]]) -> int:
    seen: set[str] = set()

    for raw_card in raw_cards:
        product_url = normalize_alibaba_url(raw_card.get("href", ""))
        if _is_valid_product_url(product_url):
            seen.add(product_url)

    return len(seen)


def _short_error(exc: Exception) -> str:
    return re.sub(r"\s+", " ", str(exc)).strip()[:240]
