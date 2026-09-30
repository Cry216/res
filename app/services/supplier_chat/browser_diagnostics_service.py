from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.browser.controller_1688 import Controller1688
from app.browser.browser_session import browser_error_message
from app.browser.selectors_1688 import (
    BUTTON_LIKE_SELECTORS,
    CAPTCHA_PAGE_SELECTORS,
    CAPTCHA_TEXT_HINTS,
    CHAT_PAGE_SELECTORS,
    CHAT_TEXT_HINTS,
    CHAT_URL_HINTS,
    CONTENTEDITABLE_SELECTORS,
    IFRAME_SELECTORS,
    INPUT_LIKE_SELECTORS,
    LOGIN_PAGE_SELECTORS,
    LOGIN_TEXT_HINTS,
    POSSIBLE_CHAT_MESSAGE_SELECTORS,
    PRODUCT_PAGE_SELECTORS,
    PRODUCT_TEXT_HINTS,
    PRODUCT_URL_HINTS,
    SEARCH_URL_HINTS,
    TEXTAREA_SELECTORS,
)

PLAYWRIGHT_INSTALL_HINT = ".\\.venv\\Scripts\\python.exe -m playwright install chromium"
PLAYWRIGHT_ERROR_MESSAGE = (
    "Не удалось открыть 1688 через браузер. "
    "Проверьте Playwright/Chromium installation."
)

_SENSITIVE_TEXT_RE = re.compile(
    r"("
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|(?:\+?\d[\d\s().-]{6,}\d)"
    r"|password|passwd|парол|token|session|cookie|localstorage|authorization|bearer"
    r"|账号|账户|手机号|手机号码|电话|邮箱|密码|用户名|登录名"
    r")",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class BrowserElementCounts:
    iframes: int = 0
    inputs: int = 0
    textareas: int = 0
    buttons: int = 0
    contenteditable: int = 0
    possible_messages: int = 0


@dataclass(slots=True)
class BrowserDiagnostics:
    requested_url: str
    current_url: str = ""
    title: str = ""
    page_type: str = "unknown"
    counts: BrowserElementCounts = field(default_factory=BrowserElementCounts)
    visible_text_sample: list[str] = field(default_factory=list)
    looks_like_login_or_checkpoint: bool = False
    looks_like_captcha: bool = False
    looks_like_product: bool = False
    looks_like_search: bool = False
    looks_like_home: bool = False
    looks_like_chat: bool = False
    browser_opened: bool = False
    page_loaded: bool = False
    error: str | None = None


class SupplierBrowserDiagnosticsService:
    def __init__(
        self,
        *,
        browser_controller: Controller1688 | None = None,
        manual_action_wait_seconds: int = 60,
    ) -> None:
        self._browser = browser_controller or Controller1688()
        self._manual_action_wait_seconds = manual_action_wait_seconds

    async def run_browser_test(self, *, telegram_user_id: int, url: str) -> BrowserDiagnostics:
        normalized_url = normalize_1688_url(url)
        if not normalized_url:
            return BrowserDiagnostics(
                requested_url=url,
                error="invalid_1688_url",
            )

        result = await self._browser.run_debug_session(
            telegram_user_id=telegram_user_id,
            target_url=normalized_url,
            collect_diagnostics=self.collect_page_diagnostics,
            should_wait_for_manual_action=_needs_manual_action_wait,
            manual_action_wait_seconds=self._manual_action_wait_seconds,
        )

        if not result.success or result.diagnostics is None:
            return BrowserDiagnostics(
                requested_url=normalized_url,
                browser_opened=result.browser_opened,
                page_loaded=result.page_loaded,
                error=result.error or "browser_launch_failed",
            )

        diagnostics = result.diagnostics
        diagnostics.requested_url = normalized_url
        diagnostics.browser_opened = result.browser_opened
        diagnostics.page_loaded = result.page_loaded
        return diagnostics

    async def run_status_check(self, *, telegram_user_id: int) -> BrowserDiagnostics:
        result = await self._browser.run_current_or_home_session(
            telegram_user_id=telegram_user_id,
            collect_diagnostics=self.collect_page_diagnostics,
        )

        if not result.success or result.diagnostics is None:
            return BrowserDiagnostics(
                requested_url="https://www.1688.com/",
                browser_opened=result.browser_opened,
                page_loaded=result.page_loaded,
                error=result.error or "browser_launch_failed",
            )

        diagnostics = result.diagnostics
        diagnostics.browser_opened = result.browser_opened
        diagnostics.page_loaded = result.page_loaded
        return diagnostics

    async def collect_page_diagnostics(self, page) -> BrowserDiagnostics:
        current_url = getattr(page, "url", "") or ""
        title = await _safe_title(page)
        body_text = await _safe_body_text(page)
        body_text_lower = body_text.lower()
        current_url_lower = current_url.lower()

        counts = BrowserElementCounts(
            iframes=await _count_selector_matches(page, IFRAME_SELECTORS),
            inputs=await _count_selector_matches(page, INPUT_LIKE_SELECTORS),
            textareas=await _count_selector_matches(page, TEXTAREA_SELECTORS),
            buttons=await _count_selector_matches(page, BUTTON_LIKE_SELECTORS),
            contenteditable=await _count_selector_matches(page, CONTENTEDITABLE_SELECTORS),
            possible_messages=await _count_selector_matches(page, POSSIBLE_CHAT_MESSAGE_SELECTORS),
        )

        login_selector_count = await _count_selector_matches(page, LOGIN_PAGE_SELECTORS)
        captcha_selector_count = await _count_selector_matches(page, CAPTCHA_PAGE_SELECTORS)
        product_selector_count = await _count_selector_matches(page, PRODUCT_PAGE_SELECTORS)
        chat_selector_count = await _count_selector_matches(page, CHAT_PAGE_SELECTORS)

        looks_like_login = login_selector_count > 0 or _contains_any(body_text_lower, LOGIN_TEXT_HINTS)
        looks_like_captcha = captcha_selector_count > 0 or _contains_any(body_text_lower, CAPTCHA_TEXT_HINTS)
        looks_like_product = (
            product_selector_count > 0
            or _contains_any(current_url_lower, PRODUCT_URL_HINTS)
            or _contains_any(body_text_lower, PRODUCT_TEXT_HINTS)
        )
        looks_like_search = _contains_any(current_url_lower, SEARCH_URL_HINTS)
        looks_like_home = _looks_like_1688_home(current_url_lower)
        has_chat_url_or_text = _contains_any(current_url_lower, CHAT_URL_HINTS) or _contains_any(
            body_text_lower,
            CHAT_TEXT_HINTS,
        )
        looks_like_chat = has_chat_url_or_text or (
            chat_selector_count > 0 and (counts.contenteditable > 0 or counts.textareas > 0)
        )

        return BrowserDiagnostics(
            requested_url=current_url or "",
            current_url=current_url,
            title=_clean_text(title)[:120],
            page_type=_detect_page_type(
                looks_like_login=looks_like_login,
                looks_like_captcha=looks_like_captcha,
                looks_like_product=looks_like_product,
                looks_like_search=looks_like_search,
                looks_like_home=looks_like_home,
                looks_like_chat=looks_like_chat,
            ),
            counts=counts,
            visible_text_sample=safe_visible_text_sample(body_text),
            looks_like_login_or_checkpoint=looks_like_login,
            looks_like_captcha=looks_like_captcha,
            looks_like_product=looks_like_product,
            looks_like_search=looks_like_search,
            looks_like_home=looks_like_home,
            looks_like_chat=looks_like_chat,
        )


def format_browser_diagnostics(diagnostics: BrowserDiagnostics) -> str:
    if diagnostics.error == "invalid_1688_url":
        return (
            "Пришлите 1688 URL.\n\n"
            "Пример:\n"
            "/supplier_browser_test https://detail.1688.com/offer/123456.html"
        )

    if diagnostics.error:
        return browser_error_message(diagnostics.error)

    counts = diagnostics.counts
    text_sample = "\n".join(f"- {line}" for line in diagnostics.visible_text_sample)
    if not text_sample:
        text_sample = "- no safe visible text sample"

    status_lines = [
        "✅ Browser opened" if diagnostics.browser_opened else "⚠️ Browser did not open",
        "✅ Page loaded" if diagnostics.page_loaded else "⚠️ Page load timed out or is incomplete",
    ]
    status_lines.extend(_warning_lines(diagnostics))

    return (
        "🔎 1688 Browser Test\n\n"
        f"URL: {diagnostics.current_url or diagnostics.requested_url}\n"
        f"Title: {diagnostics.title or 'unknown'}\n"
        f"Page type: {diagnostics.page_type}\n\n"
        "Elements:\n"
        f"- iframes: {counts.iframes} ({'yes' if counts.iframes else 'no'})\n"
        f"- inputs: {counts.inputs}\n"
        f"- textareas: {counts.textareas}\n"
        f"- buttons: {counts.buttons}\n"
        f"- contenteditable: {counts.contenteditable}\n"
        f"- possible messages: {counts.possible_messages}\n\n"
        "Signals:\n"
        f"- login/captcha/checkpoint: {_yes_no(diagnostics.looks_like_login_or_checkpoint or diagnostics.looks_like_captcha)}\n"
        f"- product: {_yes_no(diagnostics.looks_like_product)}\n"
        f"- search: {_yes_no(diagnostics.looks_like_search)}\n"
        f"- home: {_yes_no(diagnostics.looks_like_home)}\n"
        f"- chat: {_yes_no(diagnostics.looks_like_chat)}\n\n"
        "Text sample:\n"
        f"{text_sample}\n\n"
        "Status:\n"
        f"{chr(10).join(status_lines)}\n\n"
        "Next step:\n"
        "Open the chat manually in the browser, then run the test again with the chat URL."
    )


def normalize_1688_url(raw_url: str) -> str | None:
    url = (raw_url or "").strip().rstrip(").,]")
    if not url:
        return None

    if url.startswith("//"):
        url = f"https:{url}"
    elif not url.lower().startswith(("http://", "https://")):
        url = f"https://{url}"

    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if hostname == "1688.com" or hostname.endswith(".1688.com"):
        return url

    return None


def safe_visible_text_sample(text: str, *, max_lines: int = 6, max_length: int = 80) -> list[str]:
    sample: list[str] = []
    seen: set[str] = set()

    for raw_line in re.split(r"[\r\n]+", text or ""):
        line = _clean_text(raw_line)
        if len(line) < 2:
            continue
        if _looks_sensitive(line):
            continue

        if len(line) > max_length:
            line = f"{line[: max_length - 3].rstrip()}..."

        dedupe_key = line.lower()
        if dedupe_key in seen:
            continue

        seen.add(dedupe_key)
        sample.append(line)
        if len(sample) >= max_lines:
            break

    return sample


async def _safe_title(page) -> str:
    try:
        return await page.title()
    except Exception:
        return ""


async def _safe_body_text(page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=3_000)
    except Exception:
        return ""


async def _count_selector_matches(page, selectors: tuple[str, ...]) -> int:
    if not selectors:
        return 0

    try:
        return await page.locator(", ".join(selectors)).count()
    except Exception:
        total = 0
        for selector in selectors:
            try:
                total += await page.locator(selector).count()
            except Exception:
                continue
        return total


def _needs_manual_action_wait(diagnostics: BrowserDiagnostics) -> bool:
    return diagnostics.looks_like_login_or_checkpoint or diagnostics.looks_like_captcha


def _detect_page_type(
    *,
    looks_like_login: bool,
    looks_like_captcha: bool,
    looks_like_product: bool,
    looks_like_search: bool,
    looks_like_home: bool,
    looks_like_chat: bool,
) -> str:
    if looks_like_captcha:
        return "captcha_or_checkpoint"
    if looks_like_login:
        return "login_required"
    if looks_like_chat:
        return "chat"
    if looks_like_product:
        return "product"
    if looks_like_search:
        return "search"
    if looks_like_home:
        return "home"
    return "unknown"


def _warning_lines(diagnostics: BrowserDiagnostics) -> list[str]:
    warnings: list[str] = []
    if diagnostics.looks_like_login_or_checkpoint:
        warnings.append("⚠️ Login may be required")
    if diagnostics.looks_like_captcha:
        warnings.append("⚠️ Captcha or checkpoint may be shown")
    if diagnostics.looks_like_chat and diagnostics.counts.possible_messages == 0:
        warnings.append("⚠️ Chat selectors need verification")
    if diagnostics.page_type == "unknown":
        warnings.append("⚠️ Page type is unknown")
    return warnings


def _contains_any(text: str, hints: tuple[str, ...]) -> bool:
    return any(hint.lower() in text for hint in hints)


def _looks_like_1688_home(current_url_lower: str) -> bool:
    return current_url_lower.rstrip("/") in {"https://1688.com", "https://www.1688.com", "http://www.1688.com"}


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _looks_sensitive(text: str) -> bool:
    return bool(_SENSITIVE_TEXT_RE.search(text))


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"
