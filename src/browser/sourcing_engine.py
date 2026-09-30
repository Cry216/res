from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict
from urllib.parse import urljoin, urlsplit

from src.core.config import NegotiatorSettings, settings

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:
    class PlaywrightError(Exception):
        pass

    class PlaywrightTimeoutError(Exception):
        pass

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright
else:
    Browser = Any
    BrowserContext = Any
    Page = Any
    Playwright = Any


logger = logging.getLogger(__name__)

REALISTIC_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/137.0.0.0 Safari/537.36"
)
ANTI_FINGERPRINT_INIT_SCRIPT = """
(() => {
  try {
    const navigatorPrototype = Object.getPrototypeOf(navigator);
    if (navigatorPrototype && "webdriver" in navigatorPrototype) {
      delete navigatorPrototype.webdriver;
    }
    Object.defineProperty(navigator, "webdriver", { get: () => undefined, configurable: true });
    Object.defineProperty(navigator, "languages", { get: () => ["zh-CN", "zh", "en-US", "en"] });
    Object.defineProperty(navigator, "platform", { get: () => "Win32" });
    Object.defineProperty(navigator, "hardwareConcurrency", { get: () => 8 });
    Object.defineProperty(navigator, "deviceMemory", { get: () => 8 });
    window.chrome = window.chrome || { runtime: {} };
    const patchWebGL = (prototype) => {
      if (!prototype || !prototype.getParameter) return;
      const originalGetParameter = prototype.getParameter;
      prototype.getParameter = function(parameter) {
        if (parameter === 37445) return "Intel Inc.";
        if (parameter === 37446) return "Intel(R) UHD Graphics 620";
        return originalGetParameter.call(this, parameter);
      };
    };
    patchWebGL(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype);
    patchWebGL(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype);
  } catch (_) {}
})();
"""

KASPI_TITLE_SELECTORS = (
    "meta[property='og:title']",
    "meta[name='twitter:title']",
    "meta[name='title']",
    "h1",
    "[itemprop='name']",
    "[data-testid*='title']",
    "[class*='product-title']",
    "[class*='ProductTitle']",
)
KASPI_IMAGE_SELECTORS = (
    "meta[property='og:image']",
    "meta[property='og:image:secure_url']",
    "meta[name='twitter:image']",
    "meta[name='image']",
    "link[rel*='image_src']",
    "img[class*='product']",
    "img[class*='gallery']",
    "img[src*='resources.cdn-kaspi.kz']",
    "img[src]",
)
KASPI_PRICE_SELECTORS = (
    "meta[property='product:price:amount']",
    "meta[property='og:price:amount']",
    "meta[name='price']",
    "[itemprop='price']",
    "[data-testid*='price']",
    "[class*='price']",
    "[class*='Price']",
)

CAMERA_SELECTORS = (
    "input[type='file']",
    "[aria-label*='image']",
    "[aria-label*='camera']",
    "[aria-label*='\u56fe\u7247']",
    "[aria-label*='\u76f8\u673a']",
    "[class*='camera']",
    "[class*='Camera']",
    "[class*='image-search']",
    "[class*='ImageSearch']",
    "[class*='search-by-image']",
    "button:has-text('\u56fe\u7247')",
    "button:has-text('\u627e\u540c\u6b3e')",
    "a:has-text('\u56fe\u7247')",
    "a:has-text('\u627e\u540c\u6b3e')",
)
FILE_INPUT_SELECTOR = "input[type='file']"

PROTECTION_SELECTORS = (
    "[class*='captcha']",
    "[id*='captcha']",
    "iframe[src*='captcha']",
    "[class*='verify']",
    "[id*='verify']",
    "[class*='checkpoint']",
    ".nc-container",
)
PROTECTION_TEXT_MARKERS = (
    "captcha",
    "security verification",
    "security check",
    "risk control",
    "unusual traffic",
    "verify you are human",
    "access denied",
    "alibaba group verification",
    "\u8bf7\u767b\u5f55",
    "\u9a8c\u8bc1",
    "\u5b89\u5168\u9a8c\u8bc1",
    "\u9a8c\u8bc1\u7801",
    "\u6ed1\u5757",
)

KASPI_SPEC_SCRIPT = """
() => {
  const pairs = [];
  const push = (key, value) => {
    key = (key || "").replace(/\\s+/g, " ").trim();
    value = (value || "").replace(/\\s+/g, " ").trim();
    if (!key || !value || key.length > 80 || value.length > 500) return;
    pairs.push([key.replace(/[:：]+$/, ""), value]);
  };

  document.querySelectorAll("dt").forEach((dt) => {
    const dd = dt.nextElementSibling;
    if (dd) push(dt.innerText || dt.textContent, dd.innerText || dd.textContent);
  });

  document.querySelectorAll("tr").forEach((row) => {
    const cells = Array.from(row.querySelectorAll("th,td"));
    if (cells.length >= 2) push(cells[0].innerText || cells[0].textContent, cells[1].innerText || cells[1].textContent);
  });

  document.querySelectorAll("[class*='spec'], [class*='characteristic'], [class*='param'], [class*='Characteristic']").forEach((node) => {
    const text = ((node.innerText || node.textContent || "") + "").replace(/\\s+/g, " ").trim();
    if (!text || text.length > 500) return;
    const parts = text.split(/[:：]/);
    if (parts.length >= 2) push(parts[0], parts.slice(1).join(":"));
  });

  return pairs.slice(0, 80);
}
"""

RESULT_CARD_SCRIPT = """
() => {
  const cards = [];
  const seen = new Set();
  const attr = (node, names) => {
    if (!node) return "";
    for (const name of names) {
      const value = node.getAttribute && node.getAttribute(name);
      if (value) return value;
    }
    return "";
  };
  const textOf = (node) => ((node && (node.innerText || node.textContent)) || "").replace(/\\s+/g, " ").trim();
  const normalizeUrl = (url) => {
    if (!url) return "";
    if (url.startsWith("//")) return "https:" + url;
    try { return new URL(url, location.href).toString(); } catch (_) { return url; }
  };

  const anchors = Array.from(document.querySelectorAll("a[href*='/offer/'], a[href*='detail.1688.com']"));
  for (const anchor of anchors.slice(0, 160)) {
    const url = normalizeUrl(anchor.href || attr(anchor, ["href", "data-href", "data-url"]));
    if (!/1688\\.com\\/offer\\/\\d+\\.html/i.test(url) || seen.has(url)) continue;
    seen.add(url);

    const card = anchor.closest("[class*='card'], [class*='Card'], [class*='offer'], [class*='item'], [class*='Item'], li, article, div") || anchor;
    const image = card.querySelector("img") || anchor.querySelector("img");
    const title = attr(anchor, ["title", "aria-label"]) || attr(image, ["alt", "title"]) || textOf(anchor).slice(0, 180);
    const imageUrl = normalizeUrl(
      attr(image, ["src", "data-src", "data-original", "data-lazy-src"]) ||
      ((image && image.currentSrc) || "")
    );

    cards.push({
      rank: cards.length + 1,
      url,
      title,
      image_url: imageUrl,
      text: textOf(card).slice(0, 2500),
    });
    if (cards.length >= 24) break;
  }
  return cards;
}
"""

DETAIL_SPEC_SCRIPT = """
() => {
  const pairs = [];
  const push = (key, value) => {
    key = (key || "").replace(/\\s+/g, " ").trim();
    value = (value || "").replace(/\\s+/g, " ").trim();
    if (!key || !value || key.length > 100 || value.length > 500) return;
    pairs.push([key.replace(/[:：]+$/, ""), value]);
  };
  document.querySelectorAll("dt").forEach((dt) => {
    const dd = dt.nextElementSibling;
    if (dd) push(dt.innerText || dt.textContent, dd.innerText || dd.textContent);
  });
  document.querySelectorAll("tr").forEach((row) => {
    const cells = Array.from(row.querySelectorAll("th,td"));
    if (cells.length >= 2) push(cells[0].innerText || cells[0].textContent, cells[1].innerText || cells[1].textContent);
  });
  document.querySelectorAll("[class*='props'], [class*='Props'], [class*='param'], [class*='Param'], [class*='sku']").forEach((node) => {
    const text = ((node.innerText || node.textContent || "") + "").replace(/\\s+/g, " ").trim();
    const parts = text.split(/[:：]/);
    if (parts.length >= 2) push(parts[0], parts.slice(1).join(":"));
  });
  return pairs.slice(0, 120);
}
"""


class KaspiSnapshot(TypedDict):
    url: str
    title: str | None
    price_kzt: int | None
    image_url: str | None
    specs: dict[str, str]
    parse_status: str


class PackageDimensions(TypedDict):
    length_cm: float
    width_cm: float
    height_cm: float


class SourcingMatch(TypedDict):
    rank: int
    title: str | None
    url: str
    image_url: str | None
    price_cny: float | None
    weight_kg: float | None
    volume_m3: float | None
    package_dimensions_cm: PackageDimensions | None
    moq: int | None
    supplier_name: str | None
    match_basis: str
    raw_text: NotRequired[str]


class SourcingResult(TypedDict):
    status: Literal["matched", "manual_review", "failed"]
    kaspi_product: KaspiSnapshot | None
    matches: list[SourcingMatch]
    manual_review_reason: NotRequired[str]
    error: NotRequired[str]


@dataclass(frozen=True, slots=True)
class ManualReviewRequired(RuntimeError):
    reason: str


class SourcingEngine:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    async def parse_kaspi_and_find_match(self, product_url: str) -> dict[str, Any]:
        """Parse a public Kaspi card and find the cheapest matching 1688 image results."""

        from playwright.async_api import async_playwright

        image_path: Path | None = None
        playwright: Playwright | None = None
        browser: Browser | None = None
        context: BrowserContext | None = None
        kaspi_snapshot: KaspiSnapshot | None = None

        try:
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-infobars",
                    "--disable-search-engine-choice-screen",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-dev-shm-usage",
                ],
            )
            context = await browser.new_context(
                user_agent=REALISTIC_USER_AGENT,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1366, "height": 900},
                extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"},
            )
            context.set_default_timeout(self._settings.sourcing_browser_timeout_seconds * 1_000)
            context.set_default_navigation_timeout(self._settings.sourcing_browser_timeout_seconds * 1_000)
            await context.add_init_script(ANTI_FINGERPRINT_INIT_SCRIPT)
            page = await context.new_page()

            kaspi_snapshot = await self._parse_kaspi_page(page, product_url)
            if not kaspi_snapshot["image_url"]:
                return {
                    "status": "manual_review",
                    "kaspi_product": kaspi_snapshot,
                    "matches": [],
                    "manual_review_reason": "kaspi_primary_image_not_found",
                }

            image_path = await self._download_image(context, kaspi_snapshot["image_url"])
            if image_path is None:
                return {
                    "status": "manual_review",
                    "kaspi_product": kaspi_snapshot,
                    "matches": [],
                    "manual_review_reason": "kaspi_primary_image_download_failed",
                }

            matches = await self._find_1688_matches(page, image_path)
            return {
                "status": "matched" if matches else "manual_review",
                "kaspi_product": kaspi_snapshot,
                "matches": matches,
                **({} if matches else {"manual_review_reason": "1688_image_search_returned_no_candidates"}),
            }
        except ManualReviewRequired as exc:
            logger.info("sourcing_manual_review_required reason=%s", exc.reason)
            return {
                "status": "manual_review",
                "kaspi_product": kaspi_snapshot,
                "matches": [],
                "manual_review_reason": exc.reason,
            }
        except Exception as exc:
            logger.exception("sourcing_engine_failed")
            return {
                "status": "failed",
                "kaspi_product": kaspi_snapshot,
                "matches": [],
                "error": exc.__class__.__name__,
            }
        finally:
            if image_path is not None:
                try:
                    image_path.unlink(missing_ok=True)
                except BaseException:
                    pass
            try:
                if context is not None:
                    await asyncio.shield(_close_quietly(context))
            finally:
                try:
                    if browser is not None:
                        await asyncio.shield(_close_quietly(browser))
                finally:
                    if playwright is not None:
                        try:
                            await asyncio.shield(_stop_playwright(playwright))
                        except BaseException:
                            pass

    async def _parse_kaspi_page(self, page: Page, product_url: str) -> KaspiSnapshot:
        await _safe_goto(page, product_url)
        await _wait_quietly(page, 1_200)

        title = await _first_content(page, KASPI_TITLE_SELECTORS)
        title = _clean_kaspi_title(title)
        image_url = await _first_image_url(page, KASPI_IMAGE_SELECTORS, page.url or product_url)
        price_kzt = _parse_kzt_price(await _first_content(page, KASPI_PRICE_SELECTORS))
        specs = await _extract_spec_pairs(page, KASPI_SPEC_SCRIPT)

        if price_kzt is None:
            try:
                body_text = await page.locator("body").inner_text(timeout=3_000)
                price_kzt = _parse_kzt_price(body_text)
            except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
                price_kzt = None

        return {
            "url": page.url or product_url,
            "title": title,
            "price_kzt": price_kzt,
            "image_url": image_url,
            "specs": specs,
            "parse_status": "ok" if title or image_url or price_kzt else "partial",
        }

    async def _download_image(self, context: BrowserContext, image_url: str) -> Path | None:
        try:
            response = await context.request.get(image_url, timeout=15_000)
            if not response.ok:
                return None
            body = await response.body()
        except Exception:
            logger.info("kaspi_image_download_failed url=%s", _safe_url(image_url))
            return None

        if not body or len(body) > self._settings.sourcing_image_download_max_bytes:
            return None

        content_type = (response.headers.get("content-type") or "").lower()
        suffix = ".jpg"
        if "png" in content_type:
            suffix = ".png"
        elif "webp" in content_type:
            suffix = ".webp"

        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        temp_path = Path(temp_file.name)
        temp_file.close()
        temp_path.write_bytes(body)
        return temp_path

    async def _find_1688_matches(self, page: Page, image_path: Path) -> list[SourcingMatch]:
        await _safe_goto(page, self._settings.sourcing_1688_image_search_url)
        await _wait_quietly(page, 1_500)
        if await _needs_manual_review(page):
            raise ManualReviewRequired("1688_captcha_or_login_required")

        uploaded = await _upload_search_image(page, image_path)
        if not uploaded:
            raise ManualReviewRequired("1688_image_upload_control_not_found")

        await _wait_for_search_results(page)
        if await _needs_manual_review(page):
            raise ManualReviewRequired("1688_captcha_or_login_required")

        raw_cards = await _extract_result_cards(page)
        candidates = [_normalize_result_card(card) for card in raw_cards]
        candidates = [candidate for candidate in candidates if candidate["url"]]
        candidates = _dedupe_matches(candidates)
        candidates.sort(key=lambda item: (item["price_cny"] is None, item["price_cny"] or 999_999_999.0, item["rank"]))
        top_matches = candidates[:3]

        if not top_matches:
            return []

        detail_page = await page.context.new_page()
        try:
            for index, candidate in enumerate(top_matches, start=1):
                candidate["rank"] = index
                await self._enrich_candidate_from_detail(detail_page, candidate)
        finally:
            await _close_quietly(detail_page)

        return top_matches

    async def _enrich_candidate_from_detail(self, page: Page, candidate: SourcingMatch) -> None:
        try:
            await _safe_goto(page, candidate["url"])
            await _wait_quietly(page, 1_500)
            if await _needs_manual_review(page):
                return
            text = await page.locator("body").inner_text(timeout=4_000)
            specs = await _extract_spec_pairs(page, DETAIL_SPEC_SCRIPT)
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
            return

        combined_text = " ".join([text, " ".join(f"{key}: {value}" for key, value in specs.items())])
        if candidate["price_cny"] is None:
            candidate["price_cny"] = _parse_cny_price(combined_text)
        if candidate["weight_kg"] is None:
            candidate["weight_kg"] = _parse_weight_kg(combined_text)
        if candidate["package_dimensions_cm"] is None:
            candidate["package_dimensions_cm"] = _parse_dimensions_cm(combined_text)
        if candidate["volume_m3"] is None:
            candidate["volume_m3"] = _parse_volume_m3(combined_text, candidate["package_dimensions_cm"])
        if candidate["moq"] is None:
            candidate["moq"] = _parse_moq(combined_text)
        if not candidate["supplier_name"]:
            candidate["supplier_name"] = _parse_supplier_name(combined_text)


async def parse_kaspi_and_find_match(product_url: str) -> dict[str, Any]:
    return await SourcingEngine().parse_kaspi_and_find_match(product_url)


async def _safe_goto(page: Page, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
        except PlaywrightTimeoutError:
            pass
    except PlaywrightTimeoutError:
        logger.info("sourcing_navigation_timeout url=%s", _safe_url(url))


async def _first_content(page: Page, selectors: tuple[str, ...]) -> str | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if selector.startswith("meta"):
                value = await locator.get_attribute("content", timeout=1_000)
            elif selector.startswith("link"):
                value = await locator.get_attribute("href", timeout=1_000)
            else:
                value = await locator.get_attribute("content", timeout=800)
                if not value:
                    value = await locator.inner_text(timeout=1_000)
            cleaned = _clean_text(value or "")
            if cleaned:
                return cleaned
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
            continue
    return None


async def _first_image_url(page: Page, selectors: tuple[str, ...], base_url: str) -> str | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if selector.startswith("meta"):
                value = await locator.get_attribute("content", timeout=1_000)
            elif selector.startswith("link"):
                value = await locator.get_attribute("href", timeout=1_000)
            else:
                value = (
                    await locator.get_attribute("src", timeout=800)
                    or await locator.get_attribute("data-src", timeout=800)
                    or await locator.get_attribute("data-original", timeout=800)
                    or await locator.get_attribute("data-lazy-src", timeout=800)
                )
            normalized = _normalize_image_url(value, base_url)
            if normalized and not _is_low_value_image(normalized):
                return normalized
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
            continue
    return None


async def _extract_spec_pairs(page: Page, script: str) -> dict[str, str]:
    try:
        pairs = await page.evaluate(script)
    except (PlaywrightError, PlaywrightTimeoutError, TypeError):
        return {}

    specs: dict[str, str] = {}
    if not isinstance(pairs, list):
        return specs
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) < 2:
            continue
        key = _clean_text(str(pair[0]))
        value = _clean_text(str(pair[1]))
        if key and value and key not in specs:
            specs[key] = value
        if len(specs) >= 50:
            break
    return specs


async def _upload_search_image(page: Page, image_path: Path) -> bool:
    direct_uploaded = await _set_input_files_if_present(page, image_path)
    if direct_uploaded:
        return True

    for selector in CAMERA_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.count() == 0:
                continue
            if selector == FILE_INPUT_SELECTOR:
                continue
            if not await locator.is_visible(timeout=1_000):
                continue
            try:
                async with page.expect_file_chooser(timeout=3_000) as chooser_info:
                    await locator.click(timeout=3_000)
                chooser = await chooser_info.value
                await chooser.set_files(str(image_path))
                return True
            except (PlaywrightError, PlaywrightTimeoutError):
                await locator.click(timeout=2_000)
                if await _set_input_files_if_present(page, image_path):
                    return True
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
            continue

    return await _set_input_files_if_present(page, image_path)


async def _set_input_files_if_present(page: Page, image_path: Path) -> bool:
    try:
        input_locator = page.locator(FILE_INPUT_SELECTOR).first
        if await input_locator.count() == 0:
            return False
        await input_locator.set_input_files(str(image_path), timeout=3_000)
        return True
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
        return False


async def _wait_for_search_results(page: Page) -> None:
    for selector in (
        "a[href*='/offer/']",
        "a[href*='detail.1688.com']",
        "[class*='offer']",
        "[class*='item']",
    ):
        try:
            await page.locator(selector).first.wait_for(timeout=12_000)
            return
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
            continue
    await _wait_quietly(page, 2_000)


async def _extract_result_cards(page: Page) -> list[dict[str, Any]]:
    try:
        raw_cards = await page.evaluate(RESULT_CARD_SCRIPT)
    except (PlaywrightError, PlaywrightTimeoutError, TypeError):
        return []
    return [card for card in raw_cards if isinstance(card, dict)] if isinstance(raw_cards, list) else []


async def _needs_manual_review(page: Page) -> bool:
    url = (getattr(page, "url", "") or "").lower()
    if "login" in url or "passport" in url or "verify" in url or "captcha" in url:
        return True

    for selector in PROTECTION_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0 and await locator.is_visible(timeout=700):
                return True
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
            continue

    try:
        body_text = (await page.locator("body").inner_text(timeout=2_000)).lower()[:30_000]
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
        return False
    return any(marker in body_text for marker in PROTECTION_TEXT_MARKERS)


def _normalize_result_card(card: dict[str, Any]) -> SourcingMatch:
    raw_text = _clean_text(str(card.get("text") or ""))
    dimensions = _parse_dimensions_cm(raw_text)
    url = _normalize_1688_offer_url(str(card.get("url") or "")) or ""
    return {
        "rank": _parse_int(card.get("rank")) or 999,
        "title": _clean_text(str(card.get("title") or "")) or None,
        "url": url,
        "image_url": _normalize_image_url(str(card.get("image_url") or ""), url) if url else None,
        "price_cny": _parse_cny_price(raw_text),
        "weight_kg": _parse_weight_kg(raw_text),
        "volume_m3": _parse_volume_m3(raw_text, dimensions),
        "package_dimensions_cm": dimensions,
        "moq": _parse_moq(raw_text),
        "supplier_name": _parse_supplier_name(raw_text),
        "match_basis": "1688_image_search",
        "raw_text": raw_text[:900],
    }


def _dedupe_matches(matches: list[SourcingMatch]) -> list[SourcingMatch]:
    seen: set[str] = set()
    result: list[SourcingMatch] = []
    for match in matches:
        url = match["url"]
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(match)
    return result


def _parse_cny_price(text: str) -> float | None:
    normalized = _clean_text(unescape(text)).replace(",", ".")
    patterns = (
        r"(?:CNY|RMB|JPY|¥|￥|元)\s*(\d+(?:\.\d+)?)",
        r"(\d+(?:\.\d+)?)\s*(?:CNY|RMB|元)",
    )
    values: list[float] = []
    for pattern in patterns:
        for match in re.finditer(pattern, normalized, flags=re.IGNORECASE):
            parsed = _parse_float(match.group(1))
            if parsed is not None and 0 < parsed < 1_000_000:
                values.append(parsed)
    return min(values) if values else None


def _parse_weight_kg(text: str) -> float | None:
    lowered = _clean_text(text).lower()
    values: list[float] = []
    for amount_text, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*(kg|kgs|kilogram|g|gram|公斤|千克|克)", lowered):
        amount = _parse_float(amount_text)
        if amount is None:
            continue
        unit_lower = unit.lower()
        if unit_lower in {"g", "gram", "克"}:
            amount = amount / 1_000
        values.append(amount)
    return min((value for value in values if 0 < value < 500), default=None)


def _parse_volume_m3(text: str, dimensions: PackageDimensions | None = None) -> float | None:
    lowered = _clean_text(text).lower().replace(",", ".")
    for amount_text in re.findall(r"(\d+(?:\.\d+)?)\s*(?:m3|m\^3|cbm|立方|方)", lowered):
        amount = _parse_float(amount_text)
        if amount is not None and 0 < amount < 100:
            return amount

    if dimensions:
        return (
            dimensions["length_cm"]
            * dimensions["width_cm"]
            * dimensions["height_cm"]
            / 1_000_000
        )
    return None


def _parse_dimensions_cm(text: str) -> PackageDimensions | None:
    normalized = _clean_text(text).lower().replace(",", ".")
    pattern = r"(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米|m|米)?"
    match = re.search(pattern, normalized)
    if not match:
        return None

    values = [_parse_float(match.group(index)) for index in range(1, 4)]
    if any(value is None for value in values):
        return None
    unit = match.group(4) or "cm"
    multiplier = 1.0
    if unit in {"mm", "毫米"}:
        multiplier = 0.1
    elif unit in {"m", "米"}:
        multiplier = 100.0
    length, width, height = (float(value) * multiplier for value in values if value is not None)
    if not all(0 < value < 1_000 for value in (length, width, height)):
        return None
    return {"length_cm": length, "width_cm": width, "height_cm": height}


def _parse_moq(text: str) -> int | None:
    patterns = (
        r"(?:moq|min(?:imum)? order|起批|起订|最小起订量)\D{0,16}(\d{1,7})",
        r"(\d{1,7})\s*(?:件|个|pcs|pieces)\s*(?:起批|起订)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        value = _parse_int(match.group(1))
        if value is not None and value > 0:
            return value
    return None


def _parse_supplier_name(text: str) -> str | None:
    patterns = (
        r"(?:supplier|seller|company|店铺|工厂|厂家|供应商)[:：\s]+(.{2,80}?)(?:\s{2,}|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return _clean_text(match.group(1))[:80]
    return None


def _parse_kzt_price(text: str | None) -> int | None:
    if not text:
        return None
    normalized = _clean_text(text).replace("\u00a0", " ")
    patterns = (
        r"(\d[\d\s]{2,})\s*(?:KZT|тг|тенге|₸)",
        r"(?:KZT|тг|тенге|₸)\s*(\d[\d\s]{2,})",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if not match:
            continue
        digits = re.sub(r"\D", "", match.group(1))
        if digits:
            value = int(digits)
            if 0 < value < 100_000_000:
                return value
    return None


def _normalize_1688_offer_url(raw_url: str) -> str | None:
    value = unescape((raw_url or "").strip())
    if not value:
        return None
    parsed = urlsplit(value if "://" in value else f"https://detail.1688.com/{value.lstrip('/')}")
    hostname = (parsed.hostname or "").lower()
    if hostname and hostname != "1688.com" and not hostname.endswith(".1688.com"):
        return None
    match = re.search(r"/offer/(\d+)\.html?", parsed.path, flags=re.IGNORECASE)
    if not match:
        match = re.search(r"offer/(\d+)\.html?", value, flags=re.IGNORECASE)
    if not match:
        return None
    return f"https://detail.1688.com/offer/{match.group(1)}.html"


def _normalize_image_url(value: str | None, base_url: str) -> str | None:
    candidate = (value or "").strip().replace("\\/", "/")
    if not candidate:
        return None
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    return urljoin(base_url, candidate)


def _is_low_value_image(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in ("logo", "favicon", "sprite", "icon", "data:image"))


def _clean_kaspi_title(value: str | None) -> str | None:
    cleaned = _clean_text(value or "")
    cleaned = re.sub(r"\s*(?:\||-|--)\s*(?:магазин\s+на\s+)?kaspi\.kz.*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\|\s*kaspi\.kz.*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned or None


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(value or "")).strip()


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _parse_int(value: Any) -> int | None:
    parsed = _parse_float(value)
    return int(parsed) if parsed is not None else None


def _safe_url(url: str) -> str:
    return (url or "").split("?", maxsplit=1)[0][:180]


async def _wait_quietly(page: Page, timeout_ms: int) -> None:
    try:
        await page.wait_for_timeout(timeout_ms)
    except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
        return


async def _close_quietly(resource: Any) -> None:
    try:
        close = getattr(resource, "close", None)
        if callable(close):
            result = close()
            if hasattr(result, "__await__"):
                await result
    except BaseException:
        logger.debug("sourcing_close_failed", exc_info=True)


async def _stop_playwright(playwright: Playwright) -> None:
    try:
        await playwright.stop()
    except BaseException:
        logger.debug("sourcing_playwright_stop_failed", exc_info=True)
