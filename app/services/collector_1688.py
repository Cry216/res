from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote_plus, unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from app.schemas.product import CandidateProduct, CollectorResult
from app.services.search.url_validator import validate_candidate_url


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
BLOCKED_MARKERS = (
    "请登录",
    "登录",
    "验证码",
    "安全验证",
    "访问受限",
    "滑块",
)
PROTECTION_TEXT_MARKERS = (
    "captcha",
    "security verification",
    "security check",
    "risk control",
    "unusual traffic",
    "verify you are human",
    "access denied",
    "blocked",
    "保护",
    "验证",
    "访问受限",
    "安全验证",
    "验证码",
)
NAVIGATION_TEXT = {
    "首页",
    "登录",
    "免费注册",
    "进货单",
    "我的阿里",
    "搜索",
}
logger = logging.getLogger(__name__)
DOM_LINK_SCAN_LIMIT = 120


async def collect_1688_candidates(chinese_query: str, limit: int = 5) -> list[CandidateProduct]:
    result = await collect_1688_candidates_result(chinese_query, limit=limit)
    return result.candidates


async def collect_1688_candidates_result(chinese_query: str, limit: int = 5) -> CollectorResult:
    if not _contains_chinese(chinese_query):
        logger.info("1688 skipped because query is not Chinese: %s", chinese_query)
        return CollectorResult(
            marketplace="1688",
            status="empty",
            candidates=[],
            message="1688 search requires a Chinese query.",
            search_query=chinese_query,
        )

    search_url = f"https://s.1688.com/selloffer/offer_search.htm?keywords={quote_plus(chinese_query, encoding='utf-8')}"
    logger.info("1688 Chinese query: %s", chinese_query)
    logger.info("1688 target URL: %s", search_url)
    browser = None

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            page.set_default_timeout(12_000)
            await page.goto(search_url, wait_until="domcontentloaded", timeout=35_000)
            await page.wait_for_timeout(5_000)
            final_url = page.url
            page_title = await page.title()
            html = await page.content()
            page_status = _detect_1688_page_status(final_url, page_title, html)
            login_wall = page_status == "login_required"
            logger.info("1688 page final URL: %s", final_url)
            logger.info("1688 page title: %s", page_title)
            logger.info("1688 login wall detected: %s", login_wall)
            logger.info("1688 page status: %s", page_status)

            selector_locator = page.locator("a[href*='detail.1688.com/offer/'], a[href*='/offer/']")
            selector_link_count = await selector_locator.count()
            all_anchor_locator = page.locator("a[href]")
            all_anchor_count = await all_anchor_locator.count()
            selector_cards = (
                []
                if page_status != "ok"
                else await _extract_dom_cards(
                    selector_locator,
                    selector_link_count,
                    source_query=chinese_query,
                    extraction_method="dom_selector",
                )
            )
            all_anchor_cards = (
                []
                if page_status != "ok"
                else await _extract_dom_cards(
                    all_anchor_locator,
                    all_anchor_count,
                    source_query=chinese_query,
                    extraction_method="dom_all_anchors",
                )
            )
            raw_cards = selector_cards + all_anchor_cards
            product_link_count = _count_product_anchor_records(raw_cards)
            logger.info("1688 product links found: %s", product_link_count)
            logger.info("1688 raw cards found: %s", len(raw_cards))
            await context.close()
            await browser.close()
            browser = None

        if page_status != "ok":
            logger.info("1688 page status prevents automatic collection: %s", page_status)
            return CollectorResult(
                marketplace="1688",
                status=page_status,
                candidates=[],
                message=_collector_status_message("1688", page_status),
                search_query=chinese_query,
                search_url=search_url,
                final_url=final_url,
                page_title=page_title,
                product_anchor_count=product_link_count,
                raw_candidate_count=0,
                valid_candidate_count=0,
            )

        if _looks_blocked_or_empty(html):
            logger.info("1688 empty or blocked indicator found for query: %s", chinese_query)
            return CollectorResult(
                marketplace="1688",
                status="empty",
                candidates=[],
                message="No public product candidates found.",
                search_query=chinese_query,
                search_url=search_url,
                final_url=final_url,
                page_title=page_title,
                product_anchor_count=product_link_count,
                raw_candidate_count=len(raw_cards),
                valid_candidate_count=0,
            )

        candidates = _deduplicate_candidates(_extract_candidates_from_dom_cards(raw_cards, limit))[:limit]
        if not candidates:
            html_candidates = _extract_candidates_from_html(
                html,
                limit,
                source_query=chinese_query,
                extraction_method="html_anchor",
            )
            if len(html_candidates) < limit:
                html_candidates.extend(
                    _extract_candidates_from_regex(
                        html,
                        limit - len(html_candidates),
                        source_query=chinese_query,
                    )
                )
            candidates = _deduplicate_candidates(html_candidates)[:limit]
        logger.info("1688 candidates after filter: %s", len(candidates))
        return CollectorResult(
            marketplace="1688",
            status="ok" if candidates else "empty",
            candidates=candidates,
            message=None if candidates else "No public product candidates found.",
            search_query=chinese_query,
            search_url=search_url,
            final_url=final_url,
            page_title=page_title,
            product_anchor_count=product_link_count,
            raw_candidate_count=len(raw_cards),
            valid_candidate_count=len(candidates),
        )
    except Exception as exc:
        logger.info("1688 collection failed: %s: %s", exc.__class__.__name__, _short_error(exc))
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        return CollectorResult(
            marketplace="1688",
            status="empty",
            candidates=[],
            message=f"Playwright collection failed: {exc.__class__.__name__}",
            search_query=chinese_query,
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
        product_url = normalize_1688_url(link.get("href") or "")
        if not _is_valid_product_url(product_url):
            continue

        card = _nearest_card(link)
        card_text = card.get_text("\n", strip=True) if card else link.get_text("\n", strip=True)
        price = extract_yuan_price(card_text)
        image_url = _extract_image_url(card or link)
        title = _extract_title(link, card_text)
        title = _fallback_title_if_needed(title, card_text, product_url, price, image_url)
        if not _has_candidate_signal(title, price, image_url):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="1688",
                title=title,
                price=price,
                product_url=product_url,
                image_url=image_url,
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
        r"https?:\\?/\\?/detail\.1688\.com\\?/offer\\?/(\d{6,})\.html",
        r"//detail\.1688\.com/offer/(\d{6,})\.html",
        r"/offer/(\d{6,})\.html",
    )

    for pattern in patterns:
        for match in re.finditer(pattern, html or "", flags=re.IGNORECASE):
            product_url = f"https://detail.1688.com/offer/{match.group(1)}.html"
            if product_url in seen or not _is_valid_product_url(product_url):
                continue

            seen.add(product_url)
            window = html[max(match.start() - 2500, 0) : min(match.end() + 2500, len(html))]
            text = BeautifulSoup(window, "html.parser").get_text("\n", strip=True)
            price = extract_yuan_price(text)
            title = _fallback_title_if_needed("", text, product_url, price, None)

            candidates.append(
                CandidateProduct(
                    marketplace="1688",
                    title=title or _title_from_product_url(product_url),
                    price=price,
                    product_url=product_url,
                    image_url=_extract_regex_image(window),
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
                    const hasPrice = (node) => /(?:¥|￥)\\s?\\d|\\d[\\d.,]*\\s?元/.test(textOf(node));
                    let card = link;
                    for (let step = 0; step < 8 && card.parentElement; step += 1) {
                        card = card.parentElement;
                        const markers = markerText(card);
                        if (
                            /offer|item|card|product|search|list|gallery/.test(markers) ||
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
        product_url = normalize_1688_url(raw_card.get("href", ""))
        if not _is_valid_product_url(product_url):
            continue

        card_text = raw_card.get("card_text", "")
        price = extract_yuan_price(card_text)
        image_url = normalize_image_url(raw_card.get("image_url")) or normalize_image_url(
            _first_srcset_url(raw_card.get("image_srcset"))
        )
        title = _extract_title_from_dom_card(raw_card, card_text)
        title = _fallback_title_if_needed(title, card_text, product_url, price, image_url)

        if not _has_candidate_signal(title, price, image_url):
            continue

        candidates.append(
            CandidateProduct(
                marketplace="1688",
                title=title,
                price=price,
                product_url=product_url,
                image_url=image_url,
                source_query=raw_card.get("source_query") or None,
                extraction_method=raw_card.get("extraction_method") or "dom_selector",
                similarity_score=0,
                reason="",
            )
        )

        if len(candidates) >= limit:
            break

    return candidates


def normalize_1688_url(url: str) -> str:
    value = (url or "").strip()
    if not value or value.startswith(("javascript:", "data:")):
        return ""

    value = unquote(value).replace("\\/", "/")
    if value.startswith("//"):
        value = f"https:{value}"
    elif value.startswith("/"):
        value = f"https://detail.1688.com{value}"
    elif not value.startswith(("http://", "https://")):
        value = urljoin("https://detail.1688.com", value)

    parsed = urlsplit(value)
    match = re.search(r"/offer/(\d{6,})\.html/?", parsed.path)
    if "1688.com" not in parsed.netloc or not match:
        return ""

    return urlunsplit(("https", "detail.1688.com", f"/offer/{match.group(1)}.html", "", ""))


def extract_yuan_price(text: str) -> str | None:
    patterns = [
        r"(?:¥|￥)\s?\d{1,6}(?:[.,]\d{1,2})?(?:\s?[-–]\s?(?:¥|￥)?\s?\d{1,6}(?:[.,]\d{1,2})?)?",
        r"\d{1,6}(?:[.,]\d{1,2})?\s?元",
    ]

    for pattern in patterns:
        match = re.search(pattern, text or "")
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
    value = re.sub(r"(?:¥|￥)\s?\d{1,6}(?:[.,]\d{1,2})?.*$", "", value)
    value = re.sub(r"\b\d+\s?(?:件|个|只|包|箱|套)\b.*$", "", value)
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
    useful = [line for line in lines if _is_valid_title(line) and not extract_yuan_price(line)]
    return max(useful, key=len) if useful else ""


def _best_imperfect_title(text: str) -> str:
    lines = [
        clean_title(line)
        for line in re.split(r"[\n\r]+", text or "")
        if clean_title(line)
    ]
    useful = [line for line in lines if len(line) >= 5 and not extract_yuan_price(line) and not _is_navigation_title(line)]
    return max(useful, key=len) if useful else ""


def _title_from_product_url(product_url: str) -> str:
    match = re.search(r"/offer/(\d{6,})\.html", product_url or "")
    if not match:
        return ""

    return f"1688 offer {match.group(1)}"


def _text_from_title_like_child(link: Any) -> str | None:
    for selector in ("[title]", "[class*='title']", "[class*='name']", "h2", "h3"):
        element = link.select_one(selector)
        if element:
            text = element.get("title") or element.get_text(" ", strip=True)
            if text:
                return text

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
        if any(marker in marker_text for marker in ("offer", "item", "card", "product", "search")):
            return current

        if current.find("img") and extract_yuan_price(current.get_text(" ", strip=True)):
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
        return f"https://img.alicdn.com{value}"

    if value.startswith(("http://", "https://")):
        return value

    return urljoin("https://img.alicdn.com", value)


def _looks_like_login_wall(final_url: str, page_title: str, html: str) -> bool:
    url = (final_url or "").lower()
    title = page_title or ""
    text = BeautifulSoup((html or "")[:30_000], "html.parser").get_text(" ", strip=True)
    text_lower = text.lower()
    html_head = (html or "")[:30_000].lower()

    if "login.taobao.com" in url or "login.1688.com" in url:
        return True

    if "登录" in title and ("1688" in title or "阿里巴巴" in title):
        return True

    strong_markers = ("扫码登录", "密码登录", "验证码", "安全验证", "账号登录", "会员登录")
    html_markers = ("login-form", "fm-login-id", "qrcode", "qr-code", "login-box")
    if any(marker in html_head for marker in html_markers) and any(
        marker in html_head or marker in text_lower
        for marker in ("login", "sign in", "password", "qrcode", "qr-code")
    ):
        return True

    if "登录" in text and any(marker in text for marker in strong_markers):
        return True

    return "登录" in text and any(marker in html_head for marker in html_markers)


def _detect_1688_page_status(final_url: str, page_title: str, html: str) -> str:
    if _looks_like_login_wall(final_url, page_title, html):
        return "login_required"

    if _looks_like_blocked_page(final_url, page_title, html):
        return "blocked"

    return "ok"


def _looks_like_blocked_page(final_url: str, page_title: str, html: str) -> bool:
    url = (final_url or "").lower()
    text = BeautifulSoup((html or "")[:40_000], "html.parser").get_text(" ", strip=True).lower()
    title = (page_title or "").lower()

    if any(marker in url for marker in ("captcha", "security", "robot", "punish", "wrongpage")):
        return True

    if any(marker in title for marker in ("captcha interception", "security check", "robot check")):
        return True

    if any(marker.lower() in text for marker in PROTECTION_TEXT_MARKERS):
        return True

    strong_block_markers = tuple(marker for marker in BLOCKED_MARKERS if marker not in {"登录", "请登录"})
    return any(marker in text for marker in strong_block_markers)


def _collector_status_message(marketplace: str, status: str) -> str | None:
    if status == "blocked":
        return f"{marketplace} showed a protection page."

    if status == "login_required":
        return f"{marketplace} requires login for this page."

    if status == "empty":
        return "No public product candidates found."

    return None


def _looks_blocked_or_empty(html: str) -> bool:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    strong_block_markers = tuple(marker for marker in BLOCKED_MARKERS if marker not in {"登录", "请登录"})
    if any(marker in text for marker in strong_block_markers):
        return True

    if "offer" not in html.lower() and "detail.1688.com" not in html.lower():
        return True

    return False


def _is_valid_title(title: str) -> bool:
    normalized = clean_title(title).lower()
    if len(normalized) < 5:
        return False

    if _is_navigation_title(normalized):
        return False

    if len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) < 5:
        return False

    return True


def _is_navigation_title(title: str) -> bool:
    normalized = clean_title(title).lower()
    if not normalized:
        return True

    if normalized in NAVIGATION_TEXT:
        return True

    return any(marker in normalized for marker in ("cookie", "javascript", "1688.com"))


def _has_candidate_signal(title: str, price: str | None, image_url: str | None) -> bool:
    if _is_valid_title(title):
        return True

    if not (price or image_url):
        return False

    normalized = clean_title(title).lower()
    if _is_navigation_title(normalized):
        return False

    return len(re.sub(r"[^a-zа-я\u4e00-\u9fff0-9]", "", normalized, flags=re.IGNORECASE)) >= 5


def _deduplicate_candidates(candidates: list[CandidateProduct]) -> list[CandidateProduct]:
    seen: set[str] = set()
    unique: list[CandidateProduct] = []

    for candidate in candidates:
        key = normalize_1688_url(candidate.product_url)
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
        product_url = normalize_1688_url(raw_card.get("href", ""))
        if _is_valid_product_url(product_url):
            seen.add(product_url)

    return len(seen)


def _contains_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _short_error(exc: Exception) -> str:
    return re.sub(r"\s+", " ", str(exc)).strip()[:240]
