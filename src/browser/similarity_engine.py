from __future__ import annotations

import logging
import re
from html import unescape
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus, urlsplit

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:
    class PlaywrightError(Exception):
        pass

    class PlaywrightTimeoutError(Exception):
        pass

if TYPE_CHECKING:
    from playwright.async_api import Page
else:
    Page = Any


logger = logging.getLogger(__name__)

MAX_INLINE_ALTERNATIVES = 5
MAX_SEARCH_ALTERNATIVES = 3

SIMILARITY_TEXT_MARKERS = (
    "\u76f8\u4f3c\u5546\u54c1",
    "\u540c\u6b3e",
    "\u627e\u76f8\u4f3c",
    "\u76f8\u4f3c",
    "\u770b\u4e86\u53c8\u770b",
    "\u4e3a\u4f60\u63a8\u8350",
    "\u731c\u4f60\u559c\u6b22",
)
SIMILARITY_ATTRIBUTE_MARKERS = (
    "similar",
    "recommend",
    "recommand",
    "related",
    "same",
    "guess",
    "hot",
)
TITLE_SELECTORS = (
    "meta[property='og:title']",
    "meta[name='title']",
    "h1",
    "[class*='title'] h1",
    "[class*='Title'] h1",
    "[class*='title']",
    "[class*='Title']",
)
TITLE_STOP_WORDS = (
    "1688",
    "alibaba",
    "\u963f\u91cc\u5df4\u5df4",
    "\u6279\u53d1",
    "\u5382\u5bb6",
    "\u4f9b\u5e94\u5546",
    "\u4f9b\u5e94",
    "\u8d27\u6e90",
    "\u4ef7\u683c",
    "\u56fe\u7247",
    "\u4e00\u4ef6\u4ee3\u53d1",
    "\u8de8\u5883",
    "\u73b0\u8d27",
    "\u5305\u90ae",
    "\u6e90\u5934\u5de5\u5382",
    "\u7206\u6b3e",
    "\u70ed\u9500",
    "\u65b0\u6b3e",
    "\u652f\u6301\u5b9a\u5236",
)

_OFFER_ID_RE = re.compile(r"(?:^|/|\b)offer/(\d+)\.html?", flags=re.IGNORECASE)
_ABSOLUTE_1688_OFFER_RE = re.compile(
    r"(?:https?:)?//(?:[\w.-]+\.)?1688\.com/offer/(\d+)\.html?",
    flags=re.IGNORECASE,
)
_SEARCH_URL = "https://s.1688.com/selloffer/offer_search.htm?keywords={keywords}"

_INLINE_RECOMMENDATION_SCRIPT = """
({ textMarkers, attrMarkers }) => {
  const urls = [];
  const seen = new Set();
  const addValue = (value) => {
    if (!value || seen.has(value)) return;
    seen.add(value);
    urls.push(value);
  };
  const addAnchors = (root) => {
    if (!root || !root.querySelectorAll) return;
    const anchors = root.matches && root.matches("a[href]") ? [root] : [];
    anchors.push(...root.querySelectorAll("a[href], [data-href], [data-url]"));
    for (const anchor of anchors.slice(0, 80)) {
      addValue(anchor.href || anchor.getAttribute("href"));
      addValue(anchor.getAttribute("data-href"));
      addValue(anchor.getAttribute("data-url"));
    }
  };
  const matchesNode = (node) => {
    const text = ((node.innerText || node.textContent || "") + "").replace(/\\s+/g, " ").slice(0, 500);
    if (textMarkers.some((marker) => text.includes(marker))) return true;
    const attrs = [
      node.id || "",
      node.className || "",
      node.getAttribute && node.getAttribute("aria-label") || "",
      node.getAttribute && node.getAttribute("data-spm") || "",
      node.getAttribute && node.getAttribute("data-module") || "",
    ].join(" ").toLowerCase();
    return attrMarkers.some((marker) => attrs.includes(marker));
  };
  const nodes = Array.from(document.querySelectorAll("section, aside, div, ul, ol, li, a, [class], [id]"));
  for (const node of nodes) {
    if (!matchesNode(node)) continue;
    let root = node;
    for (let depth = 0; root && depth < 5; depth += 1) {
      addAnchors(root);
      if (urls.length >= 40) return urls;
      root = root.parentElement;
    }
  }
  return urls;
}
"""

_ALL_ANCHOR_HREFS_SCRIPT = """
() => Array.from(document.querySelectorAll("a[href], [data-href], [data-url]"))
  .flatMap((node) => [
    node.href || node.getAttribute("href"),
    node.getAttribute("data-href"),
    node.getAttribute("data-url"),
  ])
  .filter(Boolean)
"""

_SCROLL_LAZY_BLOCKS_SCRIPT = """
() => {
  window.scrollBy(0, Math.max(600, Math.floor(window.innerHeight * 0.85)));
}
"""


async def find_alternative_products(page: Page, product_url: str) -> list[str]:
    """Find up to 3-5 equivalent 1688 offers from other suppliers."""

    original_url = _normalize_1688_offer_url(product_url)
    if not original_url:
        return []

    if not _same_offer_page(getattr(page, "url", ""), original_url):
        await _safe_goto(page, original_url)

    await _prepare_recommendation_blocks(page)
    inline_urls = await _extract_inline_recommendation_urls(
        page,
        original_url=original_url,
        limit=MAX_INLINE_ALTERNATIVES,
    )
    if inline_urls:
        return inline_urls

    title = await _extract_product_title(page)
    keywords = _clean_search_keywords(title)
    if not keywords:
        return []

    await _safe_goto(page, _build_search_url(keywords))
    await _settle_search_page(page)
    return await _extract_search_result_urls(
        page,
        original_url=original_url,
        limit=MAX_SEARCH_ALTERNATIVES,
    )


async def _extract_inline_recommendation_urls(
    page: Page,
    *,
    original_url: str,
    limit: int,
) -> list[str]:
    try:
        raw_urls = await page.evaluate(
            _INLINE_RECOMMENDATION_SCRIPT,
            {
                "textMarkers": list(SIMILARITY_TEXT_MARKERS),
                "attrMarkers": list(SIMILARITY_ATTRIBUTE_MARKERS),
            },
        )
    except (PlaywrightError, PlaywrightTimeoutError, TypeError):
        raw_urls = []
    return _dedupe_offer_urls(raw_urls, original_url=original_url, limit=limit)


async def _extract_search_result_urls(
    page: Page,
    *,
    original_url: str,
    limit: int,
) -> list[str]:
    try:
        raw_urls = await page.evaluate(_ALL_ANCHOR_HREFS_SCRIPT)
    except (PlaywrightError, PlaywrightTimeoutError, TypeError):
        raw_urls = []
    return _dedupe_offer_urls(raw_urls, original_url=original_url, limit=limit)


async def _extract_product_title(page: Page) -> str:
    for selector in TITLE_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if selector.startswith("meta"):
                value = await locator.get_attribute("content", timeout=1_000)
            else:
                value = await locator.inner_text(timeout=1_000)
            cleaned = _clean_text(value or "")
            if cleaned:
                return cleaned
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
            continue

    try:
        return _clean_text(await page.title())
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
        return ""


async def _prepare_recommendation_blocks(page: Page) -> None:
    await _wait_quietly(page, 600)
    for _ in range(3):
        try:
            await page.evaluate(_SCROLL_LAZY_BLOCKS_SCRIPT)
        except (PlaywrightError, PlaywrightTimeoutError, TypeError):
            break
        await _wait_quietly(page, 500)


async def _settle_search_page(page: Page) -> None:
    await _wait_quietly(page, 900)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=3_000)
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
        return


async def _safe_goto(page: Page, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except PlaywrightTimeoutError:
        logger.info("1688_similarity_navigation_timeout url=%s", _safe_url(url))
    except PlaywrightError:
        logger.info("1688_similarity_navigation_failed url=%s", _safe_url(url))


async def _wait_quietly(page: Page, timeout_ms: int) -> None:
    try:
        await page.wait_for_timeout(timeout_ms)
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
        return


def _dedupe_offer_urls(raw_urls: Any, *, original_url: str, limit: int) -> list[str]:
    if not isinstance(raw_urls, list):
        return []

    seen: set[str] = {original_url}
    result: list[str] = []
    for raw_url in raw_urls:
        normalized = _normalize_1688_offer_url(str(raw_url or ""))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
        if len(result) >= limit:
            break
    return result


def _normalize_1688_offer_url(raw_url: str) -> str | None:
    value = unescape((raw_url or "").strip())
    if not value:
        return None

    absolute_match = _ABSOLUTE_1688_OFFER_RE.search(value)
    if absolute_match:
        return f"https://detail.1688.com/offer/{absolute_match.group(1)}.html"

    if "://" in value:
        parse_target = value
    elif value.startswith("/"):
        parse_target = f"https://detail.1688.com{value}"
    else:
        parse_target = f"https://detail.1688.com/{value}"

    parsed = urlsplit(parse_target)
    hostname = (parsed.hostname or "").lower()
    if hostname and hostname != "1688.com" and not hostname.endswith(".1688.com"):
        return None

    match = _OFFER_ID_RE.search(parsed.path)
    if not match:
        match = _OFFER_ID_RE.search(value)
    if not match:
        return None
    return f"https://detail.1688.com/offer/{match.group(1)}.html"


def _same_offer_page(current_url: str, original_url: str) -> bool:
    current = _normalize_1688_offer_url(current_url)
    return current == original_url


def _clean_search_keywords(title: str) -> str:
    cleaned = _clean_text(title).lower()
    if not cleaned:
        return ""

    cleaned = re.sub(r"\s*[-_|]\s*(?:1688|alibaba|[\u963f][\u91cc][\u5df4][\u5df4]).*$", "", cleaned)
    for word in TITLE_STOP_WORDS:
        cleaned = cleaned.replace(word.lower(), " ")
    cleaned = re.sub(r"[\[\]{}()（）【】「」『』<>《》|_/\\,:;，。；：!！?？]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= 90:
        return cleaned
    trimmed = cleaned[:90].rsplit(" ", maxsplit=1)[0].strip()
    return trimmed or cleaned[:90].strip()


def _build_search_url(keywords: str) -> str:
    return _SEARCH_URL.format(keywords=quote_plus(keywords))


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(text or "")).strip()


def _safe_url(url: str) -> str:
    return (url or "").split("?", maxsplit=1)[0][:200]
