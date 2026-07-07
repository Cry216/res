from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlparse

from app.browser.browser_session import open_persistent_1688_context_for_profile
from app.db.models import User1688AuthSessionStatus
from app.db.repositories import resolve_user_1688_profile_dir
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.user_1688_session_service import (
    User1688AuthSessionView,
    mark_auth_session_connected,
    mark_auth_session_expired,
    mark_auth_session_failed,
)

logger = logging.getLogger(__name__)

AuthBrowserPublicStatus = Literal[
    "waiting",
    "browser_starting",
    "waiting_for_scan",
    "connected",
    "login_required",
    "failed",
]

_LOGIN_UI_MARKERS = (
    "\u5bc6\u7801\u767b\u5f55",
    "\u77ed\u4fe1\u767b\u5f55",
    "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7",
    "\u626b\u7801\u767b\u5f55",
    "\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55",
)
_CONNECTED_COOKIE_NAMES = {
    "_nk_",
    "cookie2",
    "sgcookie",
    "tracknick",
    "unb",
}
_CONNECTED_TEXT_MARKERS = (
    "\u9000\u51fa\u767b\u5f55",
    "\u6d88\u606f\u4e2d\u5fc3",
    "\u4e70\u5bb6\u4e2d\u5fc3",
)
_CHAT_TEXT_MARKERS = (
    "\u65fa\u65fa",
    "\u8054\u7cfb\u4eba",
    "\u53d1\u9001",
)


@dataclass(frozen=True, slots=True)
class AuthBrowserStatusView:
    auth_session_id: int
    status: AuthBrowserPublicStatus
    screenshot_available: bool
    error: str | None = None


@dataclass(slots=True)
class _AuthBrowserRuntime:
    auth_session_id: int
    telegram_user_id: int
    profile_dir: Path
    expires_at: datetime
    status: AuthBrowserPublicStatus = "waiting"
    screenshot_png: bytes | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = None


class User1688AuthBrowserBroker:
    def __init__(
        self,
        *,
        poll_interval_seconds: float = 4.0,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self._clock = clock or _utc_now
        self._sleep = sleep or asyncio.sleep
        self._runtimes: dict[int, _AuthBrowserRuntime] = {}
        self._lock = asyncio.Lock()

    async def start(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        profile_dir = _validated_profile_dir(session)
        async with self._lock:
            self._prune_finished_locked()
            existing = self._runtimes.get(session.id)
            if existing is not None:
                return _runtime_view(existing)

            status = _status_from_db_session(session)
            runtime = _AuthBrowserRuntime(
                auth_session_id=session.id,
                telegram_user_id=session.telegram_user_id,
                profile_dir=profile_dir,
                expires_at=_as_utc(session.expires_at) or self._clock(),
                status=status,
                error=session.last_error,
            )
            self._runtimes[session.id] = runtime
            if status not in {"connected", "failed"}:
                runtime.status = "browser_starting"
                runtime.task = asyncio.create_task(
                    self._run(runtime),
                    name=f"user-1688-auth-browser-{session.id}",
                )
            return _runtime_view(runtime)

    async def get_status(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            if runtime is not None:
                return _runtime_view(runtime)
        return AuthBrowserStatusView(
            auth_session_id=session.id,
            status=_status_from_db_session(session),
            screenshot_available=False,
            error=session.last_error,
        )

    async def get_screenshot(self, session: User1688AuthSessionView) -> bytes | None:
        async with self._lock:
            runtime = self._runtimes.get(session.id)
            return bytes(runtime.screenshot_png) if runtime and runtime.screenshot_png else None

    async def wait_until_complete(self, auth_session_id: int) -> None:
        async with self._lock:
            runtime = self._runtimes.get(int(auth_session_id))
            task = runtime.task if runtime else None
        if task is not None:
            await task

    async def shutdown(self) -> None:
        async with self._lock:
            tasks = [
                runtime.task
                for runtime in self._runtimes.values()
                if runtime.task is not None and not runtime.task.done()
            ]
            for task in tasks:
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, runtime: _AuthBrowserRuntime) -> None:
        profile_lease = None
        cleanup_allowed = False
        try:
            profile_lease = await acquire_1688_browser_profile_lock(
                telegram_user_id=runtime.telegram_user_id,
                wait_seconds=0,
            )
            if not profile_lease.acquired:
                await self._fail(runtime, "browser_profile_busy")
                return
            cleanup_allowed = True

            cleanup = await _cleanup_profile(runtime.telegram_user_id)
            if bool(getattr(cleanup, "final_busy", False)):
                await self._fail(runtime, "browser_profile_cleanup_failed")
                return

            async with open_persistent_1688_context_for_profile(runtime.profile_dir) as context:
                pages = list(getattr(context, "pages", ()) or ())
                page = pages[0] if pages else await context.new_page()
                await _navigate_to_login(page, _auth_login_url())
                await _show_qr_login(page)

                while True:
                    now = _as_utc(self._clock()) or _utc_now()
                    if now >= runtime.expires_at:
                        await mark_auth_session_expired(runtime.auth_session_id, expired_at=now)
                        await self._set_runtime(runtime, status="failed", error="auth_session_expired")
                        return

                    screenshot = await _capture_screenshot(page)
                    if screenshot:
                        await self._set_runtime(runtime, screenshot_png=screenshot)

                    page_state = await detect_1688_auth_page_state(page)
                    if page_state == "connected":
                        await mark_auth_session_connected(runtime.auth_session_id, completed_at=now)
                        await self._set_runtime(runtime, status="connected", error=None)
                        return

                    await self._set_runtime(runtime, status=page_state, error=None)
                    remaining = max(0.05, (runtime.expires_at - now).total_seconds())
                    await self._sleep(min(self._poll_interval_seconds, remaining))
        except asyncio.CancelledError:
            if runtime.status not in {"connected", "failed"}:
                await self._fail(runtime, "auth_browser_cancelled")
            raise
        except Exception as exc:
            logger.exception(
                "user_1688_auth_browser_failed auth_session_id=%s telegram_user_id=%s",
                runtime.auth_session_id,
                runtime.telegram_user_id,
            )
            await self._fail(runtime, f"{exc.__class__.__name__}: {exc}")
        finally:
            if cleanup_allowed:
                try:
                    await _cleanup_profile(runtime.telegram_user_id)
                except Exception:
                    logger.exception(
                        "user_1688_auth_browser_cleanup_failed auth_session_id=%s telegram_user_id=%s",
                        runtime.auth_session_id,
                        runtime.telegram_user_id,
                    )
            if profile_lease is not None:
                profile_lease.release()

    async def _fail(self, runtime: _AuthBrowserRuntime, error: str) -> None:
        await mark_auth_session_failed(runtime.auth_session_id, error=error, failed_at=self._clock())
        await self._set_runtime(runtime, status="failed", error=error)

    async def _set_runtime(
        self,
        runtime: _AuthBrowserRuntime,
        *,
        status: AuthBrowserPublicStatus | None = None,
        screenshot_png: bytes | None = None,
        error: str | None | object = ...,
    ) -> None:
        async with self._lock:
            if status is not None:
                runtime.status = status
            if screenshot_png is not None:
                runtime.screenshot_png = bytes(screenshot_png)
            if error is not ...:
                runtime.error = error  # type: ignore[assignment]

    def _prune_finished_locked(self) -> None:
        now = _as_utc(self._clock()) or _utc_now()
        expired_ids = [
            auth_session_id
            for auth_session_id, runtime in self._runtimes.items()
            if runtime.expires_at <= now and (runtime.task is None or runtime.task.done())
        ]
        for auth_session_id in expired_ids:
            self._runtimes.pop(auth_session_id, None)


async def detect_1688_auth_page_state(page: Any) -> AuthBrowserPublicStatus:
    current_url = str(getattr(page, "url", "") or "")
    parsed = urlparse(current_url)
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    body_text = await _safe_body_text(page)
    compact_body = re.sub(r"\s+", "", body_text).casefold()

    login_hits = sum(marker in compact_body for marker in _LOGIN_UI_MARKERS)
    if host in {"login.1688.com", "login.taobao.com"} or login_hits >= 2 or _LOGIN_UI_MARKERS[-1] in compact_body:
        return "waiting_for_scan"

    cookies = await _safe_cookies(page)
    cookie_names = {str(cookie.get("name") or "").casefold() for cookie in cookies if isinstance(cookie, dict)}
    has_connected_cookie = bool(cookie_names & _CONNECTED_COOKIE_NAMES)
    has_connected_text = any(marker in compact_body for marker in _CONNECTED_TEXT_MARKERS)
    looks_like_chat = host == "air.1688.com" and (
        any(marker in compact_body for marker in _CHAT_TEXT_MARKERS)
        or "def_cbu_web_im" in path
        or "ocms-fusion-components-1688" in path
    )
    is_1688_page = host == "1688.com" or host.endswith(".1688.com")
    if is_1688_page and (has_connected_cookie or has_connected_text or looks_like_chat):
        return "connected"
    return "login_required"


def _validated_profile_dir(session: User1688AuthSessionView) -> Path:
    expected = Path(resolve_user_1688_profile_dir(session.telegram_user_id)).expanduser().resolve(strict=False)
    actual = Path(session.profile_dir).expanduser().resolve(strict=False)
    if actual != expected:
        raise ValueError("auth session profile does not match the configured per-user profile")
    return actual


def _status_from_db_session(session: User1688AuthSessionView) -> AuthBrowserPublicStatus:
    status = str(session.status or "").strip()
    if status == User1688AuthSessionStatus.CONNECTED.value:
        return "connected"
    if status == User1688AuthSessionStatus.FAILED.value:
        return "failed"
    if status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value:
        return "waiting"
    return "waiting"


def _runtime_view(runtime: _AuthBrowserRuntime) -> AuthBrowserStatusView:
    return AuthBrowserStatusView(
        auth_session_id=runtime.auth_session_id,
        status=runtime.status,
        screenshot_available=bool(runtime.screenshot_png),
        error=runtime.error,
    )


async def _navigate_to_login(page: Any, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:
        if "timeout" not in exc.__class__.__name__.casefold() and "timeout" not in str(exc).casefold():
            raise


async def _show_qr_login(page: Any) -> None:
    for marker in ("\u626b\u7801\u767b\u5f55", "\u4f7f\u7528 1688 / \u6dd8\u5b9dApp \u626b\u7801\u767b\u5f55"):
        try:
            locator = page.get_by_text(marker, exact=False).first
            if await locator.is_visible(timeout=1_500):
                await locator.click(timeout=2_000)
                return
        except Exception:
            continue


async def _capture_screenshot(page: Any) -> bytes | None:
    try:
        screenshot = await page.screenshot(type="png", full_page=False)
    except Exception:
        return None
    return bytes(screenshot) if screenshot else None


async def _safe_body_text(page: Any) -> str:
    try:
        return str(await page.locator("body").inner_text(timeout=3_000) or "")
    except Exception:
        return ""


async def _safe_cookies(page: Any) -> list[dict[str, Any]]:
    try:
        context = getattr(page, "context")
        cookies = await context.cookies()
        return list(cookies or [])
    except Exception:
        return []


async def _cleanup_profile(telegram_user_id: int) -> Any:
    from app.browser.profile_1688_admin import cleanup_browser_profile_1688

    return await asyncio.to_thread(cleanup_browser_profile_1688, telegram_user_id)


def _auth_login_url() -> str:
    return getenv(
        "SUPPLIER_1688_AUTH_LOGIN_URL",
        "https://login.1688.com/member/signin.htm",
    ).strip() or "https://login.1688.com/member/signin.htm"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


user_1688_auth_browser_broker = User1688AuthBrowserBroker()
