from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from os import getenv
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Literal

from app.browser.profile_identity import (
    browser_profile_identity_for_user_data_dir,
    resolve_browser_profile_identity,
)
from app.core.config import ROOT_DIR

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright
else:
    Browser = Any
    BrowserContext = Any
    Page = Any
    Playwright = Any

logger = logging.getLogger(__name__)

DEFAULT_AUTH_WINDOW_SECONDS = 5 * 60
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"
SESSION_STATE_FILENAME = "playwright_storage_state.json"
SESSION_METADATA_FILENAME = "session_metadata.json"
CHROMIUM_BROWSER_ARGS = [
    "--start-maximized",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-search-engine-choice-screen",
    "--lang=zh-CN,zh",
]

AuthWindowStatus = Literal["timeout", "closed", "error"]


def browser_profile_dir(telegram_user_id: int) -> Path:
    return resolve_browser_profile_identity(telegram_user_id).user_data_dir


def managed_browser_profile_dir(telegram_user_id: int) -> Path:
    return resolve_browser_profile_identity(telegram_user_id, managed_only=True).user_data_dir


def browser_profile_root() -> Path:
    configured = (
        getenv("SUPPLIER_1688_PROFILE_ROOT")
        or getenv("NEGOTIATOR_USER_PROFILE_ROOT")
        or ""
    ).strip()
    if configured:
        return Path(configured).expanduser()
    return ROOT_DIR / "browser_profiles"


def _configured_user_data_dir() -> Path | None:
    configured = getenv("SUPPLIER_1688_USER_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()

    if _env_bool("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", False):
        return _default_brave_user_data_dir()

    return None


@dataclass(slots=True)
class _ActiveBrowserSession:
    playwright: Playwright
    context: BrowserContext
    profile_dir: Path


@dataclass(frozen=True, slots=True)
class AuthWindowResult:
    success: bool
    status: AuthWindowStatus
    profile_dir: Path
    current_url: str | None = None
    error: str | None = None


@dataclass(slots=True)
class BrowserContextShutdownResult:
    context_closed: bool = False
    playwright_stopped: bool = False
    context_close_error: Exception | None = None
    playwright_stop_error: Exception | None = None

    @property
    def success(self) -> bool:
        return self.context_closed and self.playwright_stopped


class BrowserSessionError(RuntimeError):
    def __init__(self, kind: str, message: str | None = None) -> None:
        self.kind = kind
        super().__init__(message or kind)


class BrowserSessionManager:
    def __init__(self) -> None:
        self._sessions: dict[int, _ActiveBrowserSession] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    async def get_context(self, telegram_user_id: int) -> BrowserContext:
        lock = self._locks.setdefault(telegram_user_id, asyncio.Lock())
        async with lock:
            active = self._sessions.get(telegram_user_id)
            if active and _context_is_alive(active.context):
                return active.context

            if active:
                await _stop_playwright(active.playwright)
                self._sessions.pop(telegram_user_id, None)

            playwright: Playwright | None = None
            try:
                from playwright.async_api import async_playwright

                playwright = await async_playwright().start()
                profile_dir, context = await _open_context_with_profile_fallback(
                    playwright=playwright,
                    telegram_user_id=telegram_user_id,
                    trigger="session_manager",
                )
            except Exception as exc:
                if playwright is not None:
                    await _stop_playwright(playwright)
                raise BrowserSessionError(_browser_error_kind(exc), str(exc)) from exc

            self._sessions[telegram_user_id] = _ActiveBrowserSession(
                playwright=playwright,
                context=context,
                profile_dir=profile_dir,
            )
            return context

    async def close_context(self, telegram_user_id: int) -> bool:
        lock = self._locks.setdefault(telegram_user_id, asyncio.Lock())
        async with lock:
            active = self._sessions.pop(telegram_user_id, None)
            if not active:
                return False

            try:
                if _context_is_alive(active.context):
                    await _snapshot_storage_state(
                        active.context,
                        active.profile_dir,
                        trigger="close_context",
                    )
                    await _close_context_safely(active.context)
            finally:
                await _stop_playwright(active.playwright)
            return True

    async def save_storage_state(self, telegram_user_id: int, *, trigger: str) -> Path | None:
        lock = self._locks.setdefault(telegram_user_id, asyncio.Lock())
        async with lock:
            active = self._sessions.get(telegram_user_id)
            if not active or not _context_is_alive(active.context):
                return None
            return await _snapshot_storage_state(active.context, active.profile_dir, trigger=trigger)

    async def close_all(self) -> None:
        for telegram_user_id in list(self._sessions):
            await self.close_context(telegram_user_id)


browser_session_manager = BrowserSessionManager()


async def open_auth_window(telegram_id: int, url: str) -> AuthWindowResult:
    """Open a headed persistent 1688 auth window for manual login/captcha solving."""
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from playwright.async_api import async_playwright

    profile_dir = browser_profile_dir(telegram_id)

    playwright: Playwright | None = None
    context: BrowserContext | None = None
    page: Page | None = None
    current_url: str | None = None

    try:
        playwright = await async_playwright().start()
        profile_dir, context = await _open_context_with_profile_fallback(
            playwright=playwright,
            telegram_user_id=telegram_id,
            trigger="auth_window",
        )

        page = context.pages[0] if context.pages else await context.new_page()

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        except PlaywrightTimeoutError:
            logger.info("1688_auth_navigation_timeout telegram_id=%s url=%s", telegram_id, url)

        current_url = _safe_page_url(page)
        status = await _wait_for_auth_window_close_or_timeout(
            context,
            page,
            timeout_seconds=DEFAULT_AUTH_WINDOW_SECONDS,
        )
        current_url = _safe_page_url(page) or current_url
        await _snapshot_storage_state(context, profile_dir, trigger=f"auth_window_{status}")

        return AuthWindowResult(
            success=True,
            status=status,
            profile_dir=profile_dir,
            current_url=current_url,
        )
    except Exception as exc:
        if _looks_like_browser_closed(exc):
            return AuthWindowResult(
                success=True,
                status="closed",
                profile_dir=profile_dir,
                current_url=current_url or _safe_page_url(page),
            )

        logger.warning("1688_auth_window_failed telegram_id=%s error=%s", telegram_id, _browser_error_kind(exc))
        return AuthWindowResult(
            success=False,
            status="error",
            profile_dir=profile_dir,
            current_url=current_url or _safe_page_url(page),
            error=_browser_error_kind(exc),
        )
    finally:
        if context is not None:
            await _close_context_safely(context)
        if playwright is not None:
            await _stop_playwright(playwright)


@asynccontextmanager
async def open_persistent_1688_context(telegram_user_id: int) -> AsyncIterator[BrowserContext]:
    from playwright.async_api import async_playwright

    profile_dir = browser_profile_dir(telegram_user_id)

    playwright = await async_playwright().start()
    context: BrowserContext | None = None
    try:
        profile_dir, context = await _open_context_with_profile_fallback(
            playwright=playwright,
            telegram_user_id=telegram_user_id,
            trigger="context_manager",
        )
        yield context
    finally:
        if context is not None:
            await _snapshot_storage_state(context, profile_dir, trigger="context_manager_close")
            await _close_context_safely(context)
        await _stop_playwright(playwright)


@asynccontextmanager
async def open_persistent_1688_context_for_profile(
    profile_dir: Path,
    *,
    strict_close_result: BrowserContextShutdownResult | None = None,
) -> AsyncIterator[BrowserContext]:
    """Open exactly one managed profile without shared-profile fallback."""
    from playwright.async_api import async_playwright

    exact_profile_dir = Path(profile_dir).expanduser().resolve(strict=False)
    exact_profile_dir.mkdir(parents=True, exist_ok=True)
    playwright = await async_playwright().start()
    context: BrowserContext | None = None
    try:
        context = await _launch_persistent_1688_context(playwright, exact_profile_dir)
        _configure_context(context)
        await _restore_storage_state(context, exact_profile_dir)
        yield context
    finally:
        if context is not None:
            await _snapshot_storage_state(context, exact_profile_dir, trigger="auth_broker_close")
            context_close_error = await _close_context_safely(context)
            if strict_close_result is not None:
                strict_close_result.context_closed = context_close_error is None
                strict_close_result.context_close_error = context_close_error
        playwright_stop_error = await _stop_playwright(playwright)
        if strict_close_result is not None:
            strict_close_result.playwright_stopped = playwright_stop_error is None
            strict_close_result.playwright_stop_error = playwright_stop_error


def browser_error_message(kind: str) -> str:
    if kind == "auth_browser_display_unavailable":
        return "The authentication browser display is unavailable. Please retry after the service is restored."
    if kind in {"missing_playwright", "missing_browser"}:
        return (
            "Не удалось открыть браузер. Проверьте Playwright/Chromium installation. "
            "Выполните: .\\.venv\\Scripts\\python.exe -m playwright install chromium"
        )
    if kind == "profile_locked":
        return (
            "Браузерный профиль уже используется. Закройте предыдущее окно Chrome/Brave или выполните "
            "/supplier_1688_close, затем попробуйте снова."
        )
    if kind == "timeout":
        return (
            "Страница 1688 загружается слишком долго. Возможно, 1688 показал проверку, "
            "логин или есть проблема с сетью."
        )
    return "Не удалось открыть браузер 1688. Проверьте, что Chromium доступен и профиль не занят."


def browser_error_kind(exc: Exception) -> str:
    """Return one safe categorical browser failure reason."""
    return _browser_error_kind(exc)


def _context_is_alive(context: BrowserContext) -> bool:
    try:
        browser = _context_browser(context)
        if browser is not None and not _browser_is_connected(browser):
            return False
        _ = context.pages
        return True
    except Exception:
        return False


async def _stop_playwright(playwright: Playwright) -> Exception | None:
    try:
        await playwright.stop()
    except Exception as exc:
        return exc
    return None


async def _launch_persistent_1688_context(playwright: Playwright, profile_dir: Path) -> BrowserContext:
    return await playwright.chromium.launch_persistent_context(**_launch_options(profile_dir))


async def _open_context_with_profile_fallback(
    *,
    playwright: Playwright,
    telegram_user_id: int,
    trigger: str,
) -> tuple[Path, BrowserContext]:
    primary_profile_dir = browser_profile_dir(telegram_user_id)
    primary_profile_dir.mkdir(parents=True, exist_ok=True)

    try:
        context = await _launch_persistent_1688_context(playwright, primary_profile_dir)
        _configure_context(context)
        await _restore_storage_state(context, primary_profile_dir)
        return primary_profile_dir, context
    except Exception as exc:
        if not _should_fallback_to_managed_profile(exc, primary_profile_dir):
            raise

        fallback_profile_dir = managed_browser_profile_dir(telegram_user_id)
        fallback_profile_dir.mkdir(parents=True, exist_ok=True)
        logger.info(
            "1688_profile_locked_falling_back trigger=%s primary_profile=%s fallback_profile=%s",
            trigger,
            primary_profile_dir,
            fallback_profile_dir,
        )
        context = await _launch_persistent_1688_context(playwright, fallback_profile_dir)
        _configure_context(context)
        await _restore_storage_state(context, fallback_profile_dir)
        return fallback_profile_dir, context


def _should_fallback_to_managed_profile(exc: Exception, primary_profile_dir: Path) -> bool:
    if _browser_error_kind(exc) != "profile_locked":
        return False
    if not _env_bool("SUPPLIER_1688_FALLBACK_MANAGED_PROFILE_ON_LOCK", True):
        return False
    configured_user_data_dir = _configured_user_data_dir()
    if configured_user_data_dir is None:
        return False
    return _same_path(primary_profile_dir, configured_user_data_dir)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _launch_options(profile_dir: Path) -> dict[str, Any]:
    args = list(CHROMIUM_BROWSER_ARGS)
    identity = browser_profile_identity_for_user_data_dir(profile_dir)
    args.append(f"--profile-directory={identity.profile_directory}")

    options: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": False,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "extra_http_headers": {"Accept-Language": ACCEPT_LANGUAGE},
        "accept_downloads": True,
        "viewport": {"width": 1920, "height": 1080},
        "args": args,
        "timeout": 45_000,
    }

    executable_path = _browser_executable_path()
    if executable_path:
        options["executable_path"] = str(executable_path)
        return options

    channel = getenv("SUPPLIER_1688_BROWSER_CHANNEL", "").strip()
    browser_name = getenv("SUPPLIER_1688_BROWSER", "chrome").strip().lower()
    if channel:
        options["channel"] = channel
    elif browser_name in {"chrome", "google-chrome"}:
        options["channel"] = "chrome"
    elif browser_name == "brave":
        raise FileNotFoundError("Brave executable not found. Set SUPPLIER_1688_BROWSER_EXECUTABLE_PATH.")
    else:
        options["channel"] = "chrome"

    return options


def _browser_executable_path() -> Path | None:
    configured = (
        getenv("SUPPLIER_1688_BROWSER_EXECUTABLE_PATH")
        or getenv("SUPPLIER_1688_BROWSER_EXECUTABLE")
        or ""
    ).strip()
    if configured:
        return Path(configured).expanduser()

    browser_name = getenv("SUPPLIER_1688_BROWSER", "chrome").strip().lower()
    if browser_name == "brave":
        return _default_brave_executable_path()

    return None


def _default_brave_executable_path() -> Path | None:
    candidates = [
        Path(getenv("PROGRAMFILES", r"C:\Program Files")) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(getenv("LOCALAPPDATA", "")) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _default_brave_user_data_dir() -> Path:
    return Path(getenv("LOCALAPPDATA", "")) / "BraveSoftware" / "Brave-Browser" / "User Data"


async def _restore_storage_state(context: BrowserContext, profile_dir: Path) -> None:
    storage_state_path = profile_dir / SESSION_STATE_FILENAME
    if not storage_state_path.exists():
        return

    try:
        raw = json.loads(storage_state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.info("1688_storage_state_restore_read_failed profile_dir=%s error=%s", profile_dir, _browser_error_kind(exc))
        return

    cookies = raw.get("cookies") if isinstance(raw, dict) else None
    if not isinstance(cookies, list) or not cookies:
        return

    try:
        await context.add_cookies(cookies)
        logger.info("1688_storage_state_cookies_restored profile_dir=%s count=%s", profile_dir, len(cookies))
    except Exception as exc:
        logger.info("1688_storage_state_restore_failed profile_dir=%s error=%s", profile_dir, _browser_error_kind(exc))


async def _snapshot_storage_state(context: BrowserContext, profile_dir: Path, *, trigger: str) -> Path | None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    storage_state_path = profile_dir / SESSION_STATE_FILENAME
    metadata_path = profile_dir / SESSION_METADATA_FILENAME
    saved_at = datetime.now(UTC).isoformat()
    storage_state_error: str | None = None

    try:
        await context.storage_state(path=str(storage_state_path))
    except Exception as exc:
        storage_state_error = exc.__class__.__name__
        logger.info(
            "1688_storage_state_snapshot_failed profile_dir=%s trigger=%s error=%s",
            profile_dir,
            trigger,
            storage_state_error,
        )

    metadata = {
        "saved_at": saved_at,
        "trigger": trigger,
        "profile_dir": str(profile_dir),
        "storage_state_path": str(storage_state_path),
        "storage_state_error": storage_state_error,
        "pages": [{"url": _safe_page_url(page)} for page in _safe_context_pages(context)],
    }
    _write_json_file(metadata_path, metadata)
    return storage_state_path if storage_state_error is None else None


def _safe_context_pages(context: BrowserContext) -> list[Page]:
    try:
        return list(context.pages)
    except Exception:
        return []


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.info("1688_session_metadata_write_failed path=%s error=%s", path, _browser_error_kind(exc))


def _configure_context(context: BrowserContext) -> None:
    context.set_default_timeout(30_000)
    context.set_default_navigation_timeout(45_000)


async def _wait_for_auth_window_close_or_timeout(
    context: BrowserContext,
    page: Page,
    *,
    timeout_seconds: int,
) -> AuthWindowStatus:
    closed_event = asyncio.Event()
    browser = _context_browser(context)
    close_handlers: list[tuple[Any, str, Callable[..., None]]] = []

    def signal_closed(*_: object) -> None:
        closed_event.set()

    def watch_close(source: Any, event_name: str) -> None:
        try:
            source.on(event_name, signal_closed)
        except Exception:
            return
        close_handlers.append((source, event_name, signal_closed))

    watch_close(page, "close")
    watch_close(context, "close")
    if browser is not None:
        watch_close(browser, "disconnected")

    close_task = asyncio.create_task(
        _wait_for_manual_browser_close(closed_event, context, page, browser)
    )
    timeout_task = asyncio.create_task(asyncio.sleep(max(1, timeout_seconds)))

    try:
        done, pending = await asyncio.wait(
            {close_task, timeout_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

        if close_task in done:
            await close_task
            return "closed"

        return "timeout"
    except Exception as exc:
        if _looks_like_browser_closed(exc):
            return "closed"
        raise
    finally:
        for source, event_name, handler in close_handlers:
            _remove_event_listener(source, event_name, handler)
        for task in (close_task, timeout_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(close_task, timeout_task, return_exceptions=True)


async def _wait_for_manual_browser_close(
    closed_event: asyncio.Event,
    context: BrowserContext,
    page: Page,
    browser: Browser | None,
) -> None:
    while True:
        if (
            closed_event.is_set()
            or _page_is_closed(page)
            or (browser is not None and not _browser_is_connected(browser))
            or not _context_is_alive(context)
        ):
            return
        await asyncio.sleep(0.25)


def _page_is_closed(page: Page) -> bool:
    try:
        is_closed = getattr(page, "is_closed", None)
        if callable(is_closed):
            return bool(is_closed())
        return bool(is_closed)
    except Exception:
        return True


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
        pass


async def _close_context_safely(context: BrowserContext) -> Exception | None:
    try:
        await context.close()
    except Exception as exc:
        if _looks_like_browser_closed(exc):
            return None
        logger.debug("1688_context_close_failed error=%s", _browser_error_kind(exc))
        return exc
    return None


def _safe_page_url(page: Page | None) -> str | None:
    if page is None:
        return None
    try:
        return getattr(page, "url", None)
    except Exception:
        return None


def _looks_like_browser_closed(exc: Exception) -> bool:
    message = str(exc).lower()
    return (
        "target page, context or browser has been closed" in message
        or "browser has been closed" in message
        or "context has been closed" in message
        or "targetclosederror" in exc.__class__.__name__.lower()
    )


def _browser_error_kind(exc: Exception) -> str:
    name = exc.__class__.__name__.lower()
    message = str(exc).lower()
    if isinstance(exc, ImportError) or "no module named 'playwright'" in message:
        return "missing_playwright"
    if "executable doesn't exist" in message or "playwright install" in message:
        return "missing_browser"
    if (
        "missing x server or $display" in message
        or "cannot open display" in message
        or "failed to open display" in message
        or "no x server" in message
    ):
        return "auth_browser_display_unavailable"
    if (
        "processsingleton" in message
        or "user data directory" in message
        or "already in use" in message
        or "profile" in message and "lock" in message
    ):
        return "profile_locked"
    if "timeout" in name or "timeout" in message:
        return "timeout"
    return "browser_error"


def _env_bool(name: str, default: bool) -> bool:
    raw = getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
