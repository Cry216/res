from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import random
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from src.core.config import NegotiatorSettings, settings
from src.automation.chat_input_detector import ChatInputDetector
from src.automation.errors import ChatInputNotFoundError, MessageComposeError
from src.automation.message_composer import MessageComposer
from src.automation.chat_send_diagnostics import ChatSendDiagnosticsCollector

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
except ImportError:
    class PlaywrightError(Exception):
        pass

    class PlaywrightTimeoutError(Exception):
        pass

try:
    from playwright_stealth import StealthConfig, stealth_async
except ImportError:
    StealthConfig = None
    stealth_async = None

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright
else:
    Browser = Any
    BrowserContext = Any
    Page = Any
    Playwright = Any


logger = logging.getLogger(__name__)
_STEALTH_MISSING_LOGGED = False

IM_HUB_URL = "https://im.1688.com/"
ManualReviewStatus = Literal["PENDING_MANUAL_REVIEW"]
PENDING_MANUAL_REVIEW_STATUS: ManualReviewStatus = "PENDING_MANUAL_REVIEW"
REALISTIC_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/137.0.0.0 Safari/537.36"
)
STEALTH_INIT_SCRIPT = """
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
    Object.defineProperty(navigator, "plugins", {
      get: () => [
        { name: "Chrome PDF Plugin", filename: "internal-pdf-viewer" },
        { name: "Chrome PDF Viewer", filename: "mhjfbmdgcfjbbpaeojofohoefgiehjai" },
        { name: "Native Client", filename: "internal-nacl-plugin" },
      ],
    });
    window.chrome = window.chrome || { runtime: {} };
    const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
    if (originalQuery) {
      window.navigator.permissions.query = (parameters) => (
        parameters && parameters.name === "notifications"
          ? Promise.resolve({ state: Notification.permission })
          : originalQuery(parameters)
      );
    }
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
SESSION_STATE_FILENAME = "playwright_storage_state.json"
SESSION_METADATA_FILENAME = "session_metadata.json"
LOCAL_STORAGE_FILENAME = "local_storage_snapshot.json"
PROFILE_LOCK_FILENAME = ".automation_profile.lock"
PROFILE_LOCK_STALE_SECONDS = 20 * 60
PROFILE_LOCK_WAIT_SECONDS = 90.0
MANUAL_CLOSE_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_TYPING_DELAY_MIN_MS = 75
DEFAULT_TYPING_DELAY_MAX_MS = 130
DEFAULT_THINK_DELAY_MIN_SECONDS = 5.0
DEFAULT_THINK_DELAY_MAX_SECONDS = 15.0
CHROMIUM_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--use-fake-ui-for-media-stream",
    "--disable-infobars",
    "--disable-search-engine-choice-screen",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-dev-shm-usage",
    "--lang=zh-CN,zh",
]

CHAT_INPUT_SELECTORS = (
    "textarea",
    "[contenteditable='true']",
    "div[role='textbox']",
    "[class*='editor'] [contenteditable='true']",
    "[class*='input'] textarea",
)
SEND_BUTTON_SELECTORS = (
    "button:has-text('发送')",
    "button:has-text('发 送')",
    "[role='button']:has-text('发送')",
    "[class*='send']",
    "[class*='Send']",
)
CONTACT_ENTRY_SELECTORS = (
    "a:has-text('\u8054\u7cfb\u5546\u5bb6')",
    "button:has-text('\u8054\u7cfb\u5546\u5bb6')",
    "[role='button']:has-text('\u8054\u7cfb\u5546\u5bb6')",
    "a:has-text('\u8054\u7cfb\u5ba2\u670d')",
    "button:has-text('\u8054\u7cfb\u5ba2\u670d')",
    "a:has-text('联系供应商')",
    "button:has-text('联系供应商')",
    "a:has-text('联系客服')",
    "button:has-text('联系客服')",
    "a[href*='im.1688.com']",
    "a[href*='amos']",
    "[class*='contact']",
    "[class*='wangwang']",
)
MESSAGE_SELECTORS = (
    ".message-list .message-item",
    "[class*='message-item']",
    "[class*='MessageItem']",
    "[class*='message']",
    "[class*='bubble']",
    "[class*='Bubble']",
)
OWN_MESSAGE_CLASS_MARKERS = ("self", "mine", "right", "owner", "me", "send")


class IMAutomationError(RuntimeError):
    pass


class IMManualReviewRequired(IMAutomationError):
    status: ManualReviewStatus = PENDING_MANUAL_REVIEW_STATUS

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class ChatMessage:
    text: str
    direction: str


@dataclass(frozen=True, slots=True)
class SessionStateSnapshot:
    profile_dir: Path
    storage_state_path: Path
    metadata_path: Path
    local_storage_path: Path
    current_url: str | None


@dataclass(slots=True)
class IMChatSession:
    page: Page
    automation: IMAutomation

    async def send_message(self, text: str) -> None:
        await self.automation.send_message(self.page, text)

    async def wait_for_supplier_reply(
        self,
        *,
        seen_texts: set[str],
        timeout_seconds: int,
    ) -> ChatMessage | None:
        return await self.automation.wait_for_supplier_reply(
            self.page,
            seen_texts=seen_texts,
            timeout_seconds=timeout_seconds,
        )

    async def get_recent_messages(self, *, limit: int = 40) -> list[ChatMessage]:
        return await self.automation.extract_messages(self.page, limit=limit)


class IMAutomation:
    def __init__(
        self,
        config: NegotiatorSettings = settings,
        *,
        headless: bool | None = None,
    ) -> None:
        self._settings = config
        self._headless = headless

    @asynccontextmanager
    async def open_chat_session(
        self,
        *,
        telegram_id: int,
        product_url: str,
    ) -> AsyncIterator[IMChatSession]:
        from playwright.async_api import async_playwright

        profile_dir = self._profile_dir(telegram_id)
        profile_dir.mkdir(parents=True, exist_ok=True)

        playwright: Playwright | None = None
        context: BrowserContext | None = None
        async with _profile_directory_lock(
            profile_dir,
            owner=f"headless:{telegram_id}",
        ):
            try:
                playwright = await async_playwright().start()
                context = await self._launch_context(playwright, profile_dir)
                await self._install_stealth(context)
                page = context.pages[0] if context.pages else await context.new_page()
                await self._apply_stealth(page)
                resume_url = _read_last_chat_url(profile_dir)
                await self._navigate_to_chat(
                    page,
                    product_url=product_url,
                    resume_url=resume_url,
                )
                yield IMChatSession(page=page, automation=self)
            except IMManualReviewRequired:
                raise
            except (IMAutomationError, PlaywrightError, PlaywrightTimeoutError) as exc:
                reason = _manual_review_reason(exc)
                logger.warning(
                    "1688_im_manual_review_required telegram_id=%s reason=%s url=%s",
                    telegram_id,
                    reason,
                    _safe_url(product_url),
                    exc_info=True,
                )
                raise IMManualReviewRequired(reason) from exc
            finally:
                try:
                    if context is not None:
                        await asyncio.shield(self._close_context(context))
                finally:
                    if playwright is not None:
                        try:
                            await asyncio.shield(self._stop_playwright(playwright))
                        except BaseException:
                            pass

    async def open_active_chat(self, *, telegram_id: int, product_url: str) -> None:
        from playwright.async_api import async_playwright

        profile_dir = self._profile_dir(telegram_id)
        profile_dir.mkdir(parents=True, exist_ok=True)

        playwright: Playwright | None = None
        context: BrowserContext | None = None
        handoff: _ManualSessionHandoff | None = None
        should_queue_handoff = False
        async with _profile_directory_lock(
            profile_dir,
            owner=f"manual:{telegram_id}",
        ):
            try:
                playwright = await async_playwright().start()
                context = await self._launch_context(playwright, profile_dir, headless=False)
                await self._install_stealth(context, configure_timeouts=False)
                handoff = _ManualSessionHandoff(
                    context=context,
                    profile_dir=profile_dir,
                    telegram_id=telegram_id,
                    product_url=product_url,
                )
                handoff.attach()
                page = context.pages[0] if context.pages else await context.new_page()
                handoff.watch_page(page)
                await self._apply_stealth(page)
                await self._open_manual_chat_window(page, product_url=product_url)
                await handoff.wait_for_manual_close()
                if handoff.closed_by_user:
                    await handoff.finish_snapshot()
                    should_queue_handoff = True
            finally:
                if handoff is not None:
                    try:
                        if not handoff.closed_by_user:
                            handoff.disarm()
                        handoff.detach()
                    except BaseException:
                        pass
                try:
                    if context is not None:
                        await asyncio.shield(self._close_context(context))
                finally:
                    if playwright is not None:
                        try:
                            await asyncio.shield(self._stop_playwright(playwright))
                        except BaseException:
                            pass

        if should_queue_handoff:
            await self._enqueue_autonomous_handoff(
                telegram_id=telegram_id,
                product_url=product_url,
                profile_dir=profile_dir,
            )

    async def send_message(self, page: Page, text: str) -> None:
        composer = MessageComposer()
        try:
            input_target = await ChatInputDetector().find_input(page)
            compose_result = await composer.compose(
                target=input_target,
                message_text=text,
            )
            if not compose_result.verified:
                raise IMAutomationError("message_compose_verification_failed")
        except (ChatInputNotFoundError, MessageComposeError) as exc:
            fallback = await composer.compose_via_keyboard_fallback(page, text)
            if fallback is None:
                raise IMAutomationError("manual_required: Could not detect 1688 chat input, please copy this message manually") from exc
        except Exception as exc:
            from src.automation.chat_input_detector import SELECTOR_CANDIDATES
            try:
                diagnostics = await ChatSendDiagnosticsCollector.collect(
                    page=page,
                    candidates_tried=SELECTOR_CANDIDATES,
                    error=exc
                )
                logger.error(f"1688_send_message_diagnostics: {diagnostics.to_dict()}")
            except Exception as diag_err:
                logger.error(f"1688_send_message_diagnostics_failed: {diag_err}")

            if "chat_input_not_found" in str(exc) or "Chat input element not found" in str(exc):
                raise IMAutomationError("chat_input_not_found") from exc
            raise IMAutomationError(f"chat_input_insertion_failed: {str(exc)}") from exc

        if not await self._click_send(page):
            raise IMAutomationError("send_button_not_found")

    async def wait_for_supplier_reply(
        self,
        page: Page,
        *,
        seen_texts: set[str],
        timeout_seconds: int,
    ) -> ChatMessage | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            messages = await self.extract_messages(page)
            for message in reversed(messages):
                if message.direction == "agent":
                    continue
                normalized = _clean_text(message.text)
                if normalized and normalized not in seen_texts:
                    return ChatMessage(text=normalized, direction="supplier")
            await page.wait_for_timeout(2_000)
        return None

    async def extract_messages(self, page: Page, *, limit: int = 40) -> list[ChatMessage]:
        for selector in MESSAGE_SELECTORS:
            try:
                locator = page.locator(selector)
                count = min(await locator.count(), limit)
                if count == 0:
                    continue
                messages: list[ChatMessage] = []
                for index in range(max(0, count - limit), count):
                    item = locator.nth(index)
                    text = _clean_text(await item.inner_text(timeout=1_500))
                    if not text:
                        continue
                    class_name = (await item.get_attribute("class")) or ""
                    direction = "agent" if _looks_like_own_message(class_name) else "supplier"
                    messages.append(ChatMessage(text=text, direction=direction))
                if messages:
                    return _dedupe_messages(messages)
            except (PlaywrightError, PlaywrightTimeoutError):
                continue

        try:
            body_text = await page.locator("body").inner_text(timeout=3_000)
        except (PlaywrightError, PlaywrightTimeoutError):
            return []

        lines = [
            _clean_text(line)
            for line in body_text.splitlines()
            if _contains_chinese(line) and 2 <= len(_clean_text(line)) <= 500
        ]
        return [ChatMessage(text=line, direction="supplier") for line in _dedupe_text(lines)[-limit:]]

    async def _launch_context(
        self,
        playwright: Playwright,
        profile_dir: Path,
        *,
        headless: bool | None = None,
    ) -> BrowserContext:
        resolved_headless = (
            headless
            if headless is not None
            else self._headless
            if self._headless is not None
            else self._settings.browser_headless
        )
        return await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            user_agent=REALISTIC_USER_AGENT,
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"},
            args=CHROMIUM_STEALTH_ARGS,
            ignore_default_args=["--enable-automation"],
            timeout=45_000,
        )

    async def _install_stealth(
        self,
        context: BrowserContext,
        *,
        configure_timeouts: bool = True,
    ) -> None:
        if configure_timeouts:
            context.set_default_timeout(30_000)
            context.set_default_navigation_timeout(45_000)
        await context.add_init_script(STEALTH_INIT_SCRIPT)
        for page in context.pages:
            await self._apply_stealth(page)
        context.on("page", self._schedule_page_stealth)

    def _schedule_page_stealth(self, page: Page) -> None:
        try:
            task = asyncio.create_task(
                self._apply_stealth(page),
                name="1688-page-stealth",
            )
        except RuntimeError:
            return
        task.add_done_callback(_log_background_stealth_error)

    async def _apply_stealth(self, page: Page) -> None:
        global _STEALTH_MISSING_LOGGED

        try:
            await page.add_init_script(STEALTH_INIT_SCRIPT)
            await page.evaluate(STEALTH_INIT_SCRIPT)
        except Exception:
            logger.debug("1688_webdriver_runtime_patch_failed", exc_info=True)

        if stealth_async is None or StealthConfig is None:
            if not _STEALTH_MISSING_LOGGED:
                logger.warning("playwright_stealth_unavailable")
                _STEALTH_MISSING_LOGGED = True
            return
        try:
            result = stealth_async(page, config=_build_stealth_config())
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.debug("1688_page_stealth_hook_failed", exc_info=True)

    async def _navigate_to_chat(
        self,
        page: Page,
        *,
        product_url: str,
        resume_url: str | None = None,
    ) -> None:
        if resume_url:
            await self._safe_goto(page, resume_url)
            if await self._has_chat_input(page):
                return

        await self._safe_goto(page, IM_HUB_URL)
        if await self._has_chat_input(page):
            return

        await self._safe_goto(page, product_url)
        clicked = await self._click_first_visible(page, CONTACT_ENTRY_SELECTORS, timeout_ms=30_000)
        if clicked:
            await page.wait_for_timeout(3_000)
            chat_page = await self._find_chat_page(page)
            if chat_page is not page:
                page = chat_page
            if await self._has_chat_input(page):
                return

        await self._safe_goto(page, IM_HUB_URL)
        if not await self._has_chat_input(page):
            current_url = page.url or ""
            print(f"\n[DEBUG] 1688 Chat Not Ready! Current URL: {current_url}")
            print("[DEBUG] WangWang chat button selectors status:")
            for selector in CONTACT_ENTRY_SELECTORS:
                try:
                    locator = page.locator(selector).last
                    count = await locator.count()
                    visible = await locator.is_visible() if count > 0 else False
                    print(f"  - Selector '{selector}': count={count}, visible={visible}")
                except Exception as e:
                    print(f"  - Selector '{selector}': error checking status ({e})")
            
            url_lower = current_url.lower()
            is_login_captcha = False
            reasons = []
            if "login" in url_lower or "passport" in url_lower:
                is_login_captcha = True
                reasons.append("URL contains 'login' or 'passport'")
            if "verify" in url_lower or "captcha" in url_lower:
                is_login_captcha = True
                reasons.append("URL contains 'verify' or 'captcha'")
                
            captcha_selectors = ["[class*='captcha']", "[id*='captcha']", "iframe[src*='captcha']", "[class*='verify']", ".nc-container"]
            for sel in captcha_selectors:
                try:
                    if await page.locator(sel).first.is_visible():
                        is_login_captcha = True
                        reasons.append(f"Captcha element '{sel}' is visible")
                except Exception:
                    pass
            
            if is_login_captcha:
                print(f"[DEBUG WARNING] Page appears to be on a login/captcha page! Reasons: {', '.join(reasons)}")
                logger.warning("1688_im_automation_login_captcha_detected url=%s reasons=%s", current_url, reasons)
            else:
                print("[DEBUG] Page does not show obvious login/captcha markers.")

            # Deep diagnostics
            try:
                page_title = await page.title()
            except Exception:
                page_title = "Unknown (Error fetching title)"
            print(f"[DEBUG] Page Title: {page_title}")
            print(f"[DEBUG] Full URL: {current_url}")
            
            try:
                screenshot_path = os.path.join(str(PROJECT_ROOT), "error_debug.png")
                await page.screenshot(path=screenshot_path)
                print(f"[DEBUG] Screenshot saved to: {screenshot_path}")
            except Exception as e:
                print(f"[DEBUG] Failed to capture screenshot: {e}")
                
            await asyncio.sleep(30)
            raise IMAutomationError("1688_im_chat_not_ready")

    async def _open_manual_chat_window(self, page: Page, *, product_url: str) -> None:
        try:
            await self._safe_goto(page, product_url)
            await page.bring_to_front()
            clicked = await self._click_first_visible(page, CONTACT_ENTRY_SELECTORS, timeout_ms=30_000)
            if clicked:
                await page.wait_for_timeout(1_000)
                chat_page = self._find_page_by_url(
                    page,
                    "im.1688.com",
                ) or await self._find_chat_page(page)
                await chat_page.bring_to_front()
        except (PlaywrightError, PlaywrightTimeoutError):
            logger.info("manual_chat_open_interrupted url=%s", _safe_url(product_url))

    async def _safe_goto(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_load_state("domcontentloaded", timeout=10_000)
        except PlaywrightTimeoutError:
            logger.info("1688_navigation_timeout url=%s", _safe_url(url))

    async def _find_chat_page(self, page: Page) -> Page:
        for candidate in page.context.pages:
            if "im.1688.com" in (candidate.url or "") and await self._has_chat_input(candidate):
                return candidate
        return page

    def _find_page_by_url(self, page: Page, url_part: str) -> Page | None:
        for candidate in page.context.pages:
            if url_part in (candidate.url or ""):
                return candidate
        return None

    async def _has_chat_input(self, page: Page) -> bool:
        if await self._first_visible_selector(page, CHAT_INPUT_SELECTORS, timeout_ms=800) is not None:
            return True
        try:
            await ChatInputDetector(diagnostics_enabled=False).find_input(page)
            return True
        except Exception:
            return False

    async def _first_visible_selector(
        self,
        page: Page,
        selectors: tuple[str, ...],
        *,
        timeout_ms: int = 1_500,
    ) -> str | None:
        for selector in selectors:
            try:
                locator = page.locator(selector).last
                if await locator.count() == 0:
                    continue
                if await locator.is_visible(timeout=timeout_ms):
                    return selector
            except (PlaywrightError, PlaywrightTimeoutError):
                continue
        return None

    async def _click_first_visible(
        self,
        page: Page,
        selectors: tuple[str, ...],
        *,
        timeout_ms: int = 3_000,
    ) -> bool:
        selector = await self._first_visible_selector(page, selectors, timeout_ms=timeout_ms)
        if selector is None:
            return False
        try:
            await page.locator(selector).last.click(timeout=timeout_ms)
            return True
        except (PlaywrightError, PlaywrightTimeoutError):
            return False

    async def _click_send(self, page: Page) -> bool:
        if await self._click_first_visible(page, SEND_BUTTON_SELECTORS):
            return True
        try:
            await page.keyboard.press("Control+Enter")
            return True
        except PlaywrightError:
            return False

    def _typing_delay_ms(self) -> int:
        return random.randint(DEFAULT_TYPING_DELAY_MIN_MS, DEFAULT_TYPING_DELAY_MAX_MS)

    async def _perform_pre_typing_micro_actions(self, page: Page, input_locator: Any) -> None:
        try:
            mouse = getattr(page, "mouse", None)
            if mouse is not None:
                await mouse.wheel(0, random.randint(55, 145))
                if random.random() < 0.45:
                    await mouse.wheel(0, -random.randint(15, 65))
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
            pass

        try:
            await page.wait_for_timeout(random.randint(120, 420))
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError):
            pass

        try:
            await input_locator.hover(timeout=2_000)
            return
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, TypeError):
            pass

        try:
            box = await input_locator.bounding_box(timeout=2_000)
            mouse = getattr(page, "mouse", None)
            if not box or mouse is None:
                return
            jitter_x = random.uniform(-min(8.0, box["width"] / 5), min(8.0, box["width"] / 5))
            jitter_y = random.uniform(-min(4.0, box["height"] / 5), min(4.0, box["height"] / 5))
            await mouse.move(
                box["x"] + box["width"] / 2 + jitter_x,
                box["y"] + box["height"] / 2 + jitter_y,
                steps=random.randint(4, 9),
            )
        except (PlaywrightError, PlaywrightTimeoutError, AttributeError, KeyError, TypeError):
            return

    async def _enqueue_autonomous_handoff(
        self,
        *,
        telegram_id: int,
        product_url: str,
        profile_dir: Path,
    ) -> None:
        try:
            from src.tasks.worker import run_autonomous_negotiation

            await run_autonomous_negotiation.kiq(
                telegram_id,
                product_url,
                handoff_reason="manual_window_closed",
            )
            logger.info(
                "manual_chat_handoff_queued telegram_id=%s profile_dir=%s",
                telegram_id,
                profile_dir,
            )
        except Exception:
            logger.exception(
                "manual_chat_handoff_enqueue_failed telegram_id=%s profile_dir=%s",
                telegram_id,
                profile_dir,
            )

    def _profile_dir(self, telegram_id: int) -> Path:
        return self._settings.user_profile_root / f"user_{telegram_id}"

    async def _close_context(self, context: BrowserContext) -> None:
        try:
            await context.close()
        except BaseException:
            logger.debug("1688_context_close_failed", exc_info=True)

    async def _stop_playwright(self, playwright: Playwright) -> None:
        try:
            await playwright.stop()
        except BaseException:
            logger.debug("playwright_stop_failed", exc_info=True)


class _ManualSessionHandoff:
    def __init__(
        self,
        *,
        context: BrowserContext,
        profile_dir: Path,
        telegram_id: int,
        product_url: str,
    ) -> None:
        self._context = context
        self._profile_dir = profile_dir
        self._telegram_id = telegram_id
        self._product_url = product_url
        self._closed_event = asyncio.Event()
        self._handlers: list[tuple[Any, str, Callable[..., None]]] = []
        self._watched_page_ids: set[int] = set()
        self._snapshot_task: asyncio.Task[SessionStateSnapshot] | None = None
        self._last_trigger = "manual_close"
        self._last_page: Page | None = None
        self._armed = True
        self._closed_by_user = False

    @property
    def closed_by_user(self) -> bool:
        return self._closed_by_user

    def attach(self) -> None:
        self._watch_event(
            self._context,
            "close",
            lambda *_: self._signal_manual_close("context_close"),
        )
        self._watch_event(self._context, "page", self._on_new_page)
        for page in _safe_context_pages(self._context):
            self.watch_page(page)

    def watch_page(self, page: Page) -> None:
        page_id = id(page)
        if page_id in self._watched_page_ids:
            return
        self._watched_page_ids.add(page_id)
        self._watch_event(
            page,
            "close",
            lambda *_: self._signal_manual_close("page_close", page=page),
        )

    def disarm(self) -> None:
        self._armed = False

    def detach(self) -> None:
        for source, event_name, handler in self._handlers:
            _remove_event_listener(source, event_name, handler)
        self._handlers.clear()

    async def wait_for_manual_close(self) -> None:
        browser = _context_browser(self._context)
        while True:
            if (
                self._closed_event.is_set()
                or not _context_is_alive(self._context)
                or (browser is not None and not _browser_is_connected(browser))
            ):
                if not self._closed_event.is_set():
                    self._signal_manual_close("browser_disconnected")
                return
            await asyncio.sleep(MANUAL_CLOSE_POLL_INTERVAL_SECONDS)

    async def finish_snapshot(self) -> SessionStateSnapshot:
        if self._snapshot_task is None:
            self._snapshot_task = asyncio.create_task(
                _dump_session_state(
                    context=self._context,
                    profile_dir=self._profile_dir,
                    telegram_id=self._telegram_id,
                    product_url=self._product_url,
                    trigger=self._last_trigger,
                    page=self._last_page,
                ),
                name="manual-session-state-snapshot",
            )
        return await self._snapshot_task

    def _on_new_page(self, page: Page) -> None:
        self.watch_page(page)

    def _watch_event(self, source: Any, event_name: str, handler: Callable[..., None]) -> None:
        try:
            source.on(event_name, handler)
        except Exception:
            return
        self._handlers.append((source, event_name, handler))

    def _signal_manual_close(self, trigger: str, *, page: Page | None = None) -> None:
        if not self._armed:
            return
        self._closed_by_user = True
        self._last_trigger = trigger
        self._last_page = page
        self._closed_event.set()
        if self._snapshot_task is None:
            self._snapshot_task = asyncio.create_task(
                _dump_session_state(
                    context=self._context,
                    profile_dir=self._profile_dir,
                    telegram_id=self._telegram_id,
                    product_url=self._product_url,
                    trigger=trigger,
                    page=page,
                ),
                name="manual-session-state-snapshot",
            )


def _build_stealth_config() -> Any:
    if StealthConfig is None:
        return None

    try:
        return StealthConfig(
            webdriver=True,
            navigator_languages=True,
            navigator_vendor=True,
            webgl_vendor=True,
            vendor="Intel Inc.",
            renderer="Intel(R) UHD Graphics 620",
            nav_vendor="Google Inc.",
            nav_platform="Win32",
            nav_user_agent=REALISTIC_USER_AGENT,
            languages=("zh-CN", "zh", "en-US", "en"),
        )
    except TypeError:
        try:
            return StealthConfig(webdriver=True, languages=True, vendor=True)
        except TypeError:
            return StealthConfig()


def _log_background_stealth_error(task: asyncio.Task[None]) -> None:
    try:
        task.result()
    except Exception:
        logger.debug("1688_page_stealth_hook_failed", exc_info=True)


def _manual_review_reason(exc: Exception) -> str:
    if isinstance(exc, PlaywrightTimeoutError):
        return "1688_playwright_timeout"
    if isinstance(exc, IMAutomationError):
        if "manual_required" in str(exc):
            return "Could not detect 1688 chat input, please copy this message manually"
        return str(exc) or "1688_selector_or_state_changed"

    message = str(exc).lower()
    name = exc.__class__.__name__.lower()
    if "timeout" in name or "timeout" in message:
        return "1688_playwright_timeout"
    if "selector" in message or "not_found" in message or "not found" in message:
        return "1688_selector_or_state_changed"
    if _looks_like_browser_closed(exc):
        return "1688_browser_closed"
    return "1688_browser_error"


@asynccontextmanager
async def _profile_directory_lock(profile_dir: Path, *, owner: str) -> AsyncIterator[None]:
    token = f"{owner}:{uuid.uuid4()}"
    lock_path = profile_dir / PROFILE_LOCK_FILENAME
    await _acquire_profile_lock(lock_path, token=token, owner=owner)
    heartbeat_task = asyncio.create_task(
        _profile_lock_heartbeat(lock_path, token=token),
        name="profile-directory-lock-heartbeat",
    )
    try:
        yield
    finally:
        heartbeat_task.cancel()
        try:
            await asyncio.shield(heartbeat_task)
        except BaseException:
            pass
        try:
            await asyncio.shield(_release_profile_lock(lock_path, token=token))
        except BaseException:
            pass


async def _acquire_profile_lock(lock_path: Path, *, token: str, owner: str) -> None:
    deadline = time.monotonic() + PROFILE_LOCK_WAIT_SECONDS
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as lock_file:
                json.dump(
                    {
                        "token": token,
                        "owner": owner,
                        "pid": os.getpid(),
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                    lock_file,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            return
        except FileExistsError:
            if _profile_lock_is_stale(lock_path):
                try:
                    lock_path.unlink()
                    continue
                except (FileNotFoundError, PermissionError):
                    pass
        except PermissionError:
            pass

        if time.monotonic() >= deadline:
            raise IMAutomationError("profile_directory_locked")
        await asyncio.sleep(0.5)


async def _release_profile_lock(lock_path: Path, *, token: str) -> None:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return

    if not isinstance(payload, dict) or payload.get("token") != token:
        return

    with suppress(FileNotFoundError, PermissionError):
        lock_path.unlink()


async def _profile_lock_heartbeat(lock_path: Path, *, token: str) -> None:
    while True:
        await asyncio.sleep(30.0)
        try:
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict) or payload.get("token") != token:
            return
        with suppress(OSError):
            os.utime(lock_path, None)


def _profile_lock_is_stale(lock_path: Path) -> bool:
    try:
        return time.time() - lock_path.stat().st_mtime > PROFILE_LOCK_STALE_SECONDS
    except OSError:
        return True


async def _dump_session_state(
    *,
    context: BrowserContext,
    profile_dir: Path,
    telegram_id: int,
    product_url: str,
    trigger: str,
    page: Page | None,
) -> SessionStateSnapshot:
    profile_dir.mkdir(parents=True, exist_ok=True)
    storage_state_path = profile_dir / SESSION_STATE_FILENAME
    metadata_path = profile_dir / SESSION_METADATA_FILENAME
    local_storage_path = profile_dir / LOCAL_STORAGE_FILENAME
    saved_at = datetime.now(UTC).isoformat()
    storage_state: dict[str, Any] = {}
    state_error: str | None = None

    try:
        raw_state = await context.storage_state(path=str(storage_state_path))
        if isinstance(raw_state, dict):
            storage_state = raw_state
    except Exception as exc:
        state_error = exc.__class__.__name__
        logger.info(
            "manual_session_storage_state_snapshot_failed telegram_id=%s error_type=%s",
            telegram_id,
            state_error,
        )

    page_snapshots: list[dict[str, Any]] = []
    for candidate in _safe_context_pages(context):
        page_snapshot = await _capture_page_storage(candidate)
        if page_snapshot is not None:
            page_snapshots.append(page_snapshot)

    focused_page_snapshot = await _capture_page_storage(page) if page is not None else None
    if focused_page_snapshot is not None and focused_page_snapshot not in page_snapshots:
        page_snapshots.append(focused_page_snapshot)

    local_storage_payload = {
        "saved_at": saved_at,
        "telegram_id": telegram_id,
        "product_url": product_url,
        "origins": _local_storage_from_storage_state(storage_state),
        "live_pages": page_snapshots,
    }
    _write_json_file(local_storage_path, local_storage_payload)

    current_url = _safe_page_url(page) or _latest_page_url(page_snapshots)
    metadata_payload = {
        "saved_at": saved_at,
        "telegram_id": telegram_id,
        "product_url": product_url,
        "trigger": trigger,
        "current_url": current_url,
        "chat_url": _first_chat_url(page_snapshots) or current_url,
        "storage_state_path": str(storage_state_path),
        "local_storage_path": str(local_storage_path),
        "page_count": len(page_snapshots),
        "pages": [
            {"url": item.get("url"), "origin": item.get("origin")}
            for item in page_snapshots
        ],
        "storage_state_error": state_error,
    }
    _write_json_file(metadata_path, metadata_payload)
    logger.info(
        "manual_session_state_snapshot_saved telegram_id=%s profile_dir=%s trigger=%s",
        telegram_id,
        profile_dir,
        trigger,
    )
    return SessionStateSnapshot(
        profile_dir=profile_dir,
        storage_state_path=storage_state_path,
        metadata_path=metadata_path,
        local_storage_path=local_storage_path,
        current_url=current_url,
    )


async def _capture_page_storage(page: Page | None) -> dict[str, Any] | None:
    if page is None or _page_is_closed(page):
        return None
    try:
        snapshot = await page.evaluate(
            """
            () => {
              const collect = (storage) => {
                const values = {};
                for (let index = 0; index < storage.length; index += 1) {
                  const key = storage.key(index);
                  if (key) values[key] = storage.getItem(key);
                }
                return values;
              };
              return {
                url: location.href,
                origin: location.origin,
                localStorage: collect(window.localStorage),
                sessionStorage: collect(window.sessionStorage),
              };
            }
            """
        )
        return dict(snapshot) if isinstance(snapshot, dict) else None
    except Exception:
        url = _safe_page_url(page)
        return {"url": url, "origin": _origin_from_url(url), "storage_error": True} if url else None


def _local_storage_from_storage_state(storage_state: dict[str, Any]) -> list[dict[str, Any]]:
    origins = storage_state.get("origins")
    if not isinstance(origins, list):
        return []

    result: list[dict[str, Any]] = []
    for item in origins:
        if not isinstance(item, dict):
            continue
        local_storage_items = item.get("localStorage")
        if not isinstance(local_storage_items, list):
            local_storage_items = []
        values = {
            str(entry.get("name")): entry.get("value")
            for entry in local_storage_items
            if isinstance(entry, dict) and entry.get("name") is not None
        }
        result.append({"origin": item.get("origin"), "localStorage": values})
    return result


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("session_state_json_write_failed path=%s", path, exc_info=True)


def _read_last_chat_url(profile_dir: Path) -> str | None:
    metadata_path = profile_dir / SESSION_METADATA_FILENAME
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(metadata, dict):
        return None

    for key in ("chat_url", "current_url"):
        url = metadata.get(key)
        if isinstance(url, str) and _looks_like_chat_url(url):
            return url

    pages = metadata.get("pages")
    if isinstance(pages, list):
        for page in reversed(pages):
            if not isinstance(page, dict):
                continue
            url = page.get("url")
            if isinstance(url, str) and _looks_like_chat_url(url):
                return url
    return None


def _first_chat_url(page_snapshots: list[dict[str, Any]]) -> str | None:
    for item in reversed(page_snapshots):
        url = item.get("url")
        if isinstance(url, str) and _looks_like_chat_url(url):
            return url
    return None


def _latest_page_url(page_snapshots: list[dict[str, Any]]) -> str | None:
    for item in reversed(page_snapshots):
        url = item.get("url")
        if isinstance(url, str) and url:
            return url
    return None


def _looks_like_chat_url(url: str) -> bool:
    lowered = url.lower()
    return "im.1688.com" in lowered or "air.1688.com" in lowered


def _origin_from_url(url: str | None) -> str | None:
    if not url:
        return None
    match = re.match(r"^([a-z][a-z0-9+.-]*://[^/]+)", url, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _safe_context_pages(context: BrowserContext) -> list[Page]:
    try:
        return list(context.pages)
    except Exception:
        return []


def _context_is_alive(context: BrowserContext) -> bool:
    try:
        browser = _context_browser(context)
        if browser is not None and not _browser_is_connected(browser):
            return False
        _ = context.pages
        return True
    except Exception:
        return False


def _context_browser(context: BrowserContext) -> Browser | None:
    try:
        browser = getattr(context, "browser", None)
        if callable(browser):
            browser = browser()
        return browser
    except Exception:
        return None


def _browser_is_connected(browser: Browser) -> bool:
    try:
        is_connected = getattr(browser, "is_connected", None)
        if callable(is_connected):
            return bool(is_connected())
        return bool(is_connected)
    except Exception:
        return False


def _looks_like_browser_closed(exc: Exception) -> bool:
    message = str(exc).lower()
    name = exc.__class__.__name__.lower()
    return (
        "target page, context or browser has been closed" in message
        or "browser has been closed" in message
        or "context has been closed" in message
        or "targetclosederror" in name
    )


def _page_is_closed(page: Page) -> bool:
    try:
        is_closed = getattr(page, "is_closed", None)
        if callable(is_closed):
            return bool(is_closed())
        return bool(is_closed)
    except Exception:
        return True


def _remove_event_listener(source: Any, event_name: str, handler: Callable[..., None]) -> None:
    try:
        remove_listener = getattr(source, "remove_listener", None)
        if callable(remove_listener):
            remove_listener(event_name, handler)
            return
        off = getattr(source, "off", None)
        if callable(off):
            off(event_name, handler)
    except Exception:
        return


def _safe_page_url(page: Page | None) -> str | None:
    if page is None:
        return None
    try:
        return getattr(page, "url", None)
    except Exception:
        return None


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _contains_chinese(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _looks_like_own_message(class_name: str) -> bool:
    lowered = class_name.lower()
    return any(marker in lowered for marker in OWN_MESSAGE_CLASS_MARKERS)


def _dedupe_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    seen: set[tuple[str, str]] = set()
    result: list[ChatMessage] = []
    for message in messages:
        key = (message.direction, message.text)
        if key in seen:
            continue
        seen.add(key)
        result.append(message)
    return result


def _dedupe_text(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _safe_url(url: str) -> str:
    return url.split("?", maxsplit=1)[0][:200]
