from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest

import app.browser.browser_session as browser_session


class FakeEmitter:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[..., None]]] = {}

    def on(self, event_name: str, handler: Callable[..., None]) -> None:
        self._handlers.setdefault(event_name, []).append(handler)

    def remove_listener(self, event_name: str, handler: Callable[..., None]) -> None:
        handlers = self._handlers.get(event_name, [])
        if handler in handlers:
            handlers.remove(handler)

    def emit(self, event_name: str, *args: object) -> None:
        for handler in list(self._handlers.get(event_name, [])):
            handler(*args)

    def listener_count(self, event_name: str) -> int:
        return len(self._handlers.get(event_name, []))


class FakeBrowser(FakeEmitter):
    def __init__(self) -> None:
        super().__init__()
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def disconnect_from_user(self) -> None:
        self.connected = False
        self.emit("disconnected", self)


class FakePage(FakeEmitter):
    def __init__(self) -> None:
        super().__init__()
        self.url = "about:blank"
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def add_init_script(self, _: str) -> None:
        pass

    async def goto(self, url: str, **_: object) -> None:
        self.url = url
        asyncio.get_running_loop().call_soon(self.close_from_user)

    def close_from_user(self) -> None:
        self.closed = True
        self.emit("close", self)


class FakeContext(FakeEmitter):
    def __init__(
        self,
        page: FakePage,
        browser: FakeBrowser,
        *,
        close_error: Exception | None = None,
    ) -> None:
        super().__init__()
        self._page = page
        self.browser = browser
        self.close_calls = 0
        self.closed = False
        self.added_cookies: list[dict[str, object]] = []
        self.storage_state_calls = 0
        self.close_error = close_error

    @property
    def pages(self) -> list[FakePage]:
        return [] if self.closed else [self._page]

    async def new_page(self) -> FakePage:
        return self._page

    def set_default_timeout(self, _: int) -> None:
        pass

    def set_default_navigation_timeout(self, _: int) -> None:
        pass

    async def add_init_script(self, _: str) -> None:
        pass

    async def add_cookies(self, cookies: list[dict[str, object]]) -> None:
        self.added_cookies.extend(cookies)

    async def storage_state(self, path: str | None = None) -> dict[str, object]:
        self.storage_state_calls += 1
        state: dict[str, object] = {
            "cookies": [
                {
                    "name": "session",
                    "value": "saved",
                    "domain": ".1688.com",
                    "path": "/",
                }
            ],
            "origins": [],
        }
        if path:
            Path(path).write_text(json.dumps(state), encoding="utf-8")
        return state

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        self.closed = True
        self.browser.connected = False
        self.emit("close", self)


class FakeChromium:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.launch_calls: list[dict[str, object]] = []
        self.lock_user_data_dir: str | None = None

    async def launch_persistent_context(self, **kwargs: object) -> FakeContext:
        self.launch_calls.append(kwargs)
        if kwargs.get("user_data_dir") == self.lock_user_data_dir:
            raise RuntimeError("user data directory is already in use")
        return self.context


class FakePlaywright:
    def __init__(self, context: FakeContext, *, stop_error: Exception | None = None) -> None:
        self.chromium = FakeChromium(context)
        self.stop_calls = 0
        self.stop_error = stop_error

    async def stop(self) -> None:
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error


class FakeAsyncPlaywright:
    def __init__(self, playwright: FakePlaywright) -> None:
        self.playwright = playwright

    async def start(self) -> FakePlaywright:
        return self.playwright


def _install_fake_playwright(monkeypatch, context: FakeContext, *, stop_error: Exception | None = None) -> FakePlaywright:
    fake_playwright = FakePlaywright(context, stop_error=stop_error)
    monkeypatch.setattr(
        playwright.async_api,
        "async_playwright",
        lambda: FakeAsyncPlaywright(fake_playwright),
    )
    return fake_playwright


def test_auth_window_returns_closed_and_cleans_up_after_manual_page_close(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        browser = FakeBrowser()
        page = FakePage()
        context = FakeContext(page, browser)
        fake_playwright = FakePlaywright(context)

        monkeypatch.setattr(
            playwright.async_api,
            "async_playwright",
            lambda: FakeAsyncPlaywright(fake_playwright),
        )
        monkeypatch.setattr(
            browser_session,
            "browser_profile_dir",
            lambda telegram_id: tmp_path / f"client_{telegram_id}",
        )

        result = await browser_session.open_auth_window(telegram_id=42, url="https://www.1688.com/")

        assert result.success is True
        assert result.status == "closed"
        assert result.current_url == "https://www.1688.com/"
        assert context.close_calls == 1
        assert context.storage_state_calls == 1
        assert fake_playwright.stop_calls == 1
        assert browser.is_connected() is False
        assert page.listener_count("close") == 0
        assert context.listener_count("close") == 0
        assert browser.listener_count("disconnected") == 0
        assert (tmp_path / "client_42" / browser_session.SESSION_STATE_FILENAME).exists()
        assert (tmp_path / "client_42" / browser_session.SESSION_METADATA_FILENAME).exists()

    asyncio.run(run())


def test_persistent_profile_tolerant_close_suppresses_shutdown_errors(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        context = FakeContext(FakePage(), FakeBrowser(), close_error=RuntimeError("context close failed"))
        fake_playwright = _install_fake_playwright(
            monkeypatch,
            context,
            stop_error=RuntimeError("playwright stop failed"),
        )

        async with browser_session.open_persistent_1688_context_for_profile(tmp_path / "client_42"):
            pass

        assert context.close_calls == 1
        assert fake_playwright.stop_calls == 1

    asyncio.run(run())


def test_persistent_profile_strict_close_reports_context_failure(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        close_error = RuntimeError("context close failed")
        context = FakeContext(FakePage(), FakeBrowser(), close_error=close_error)
        fake_playwright = _install_fake_playwright(monkeypatch, context)
        result = browser_session.BrowserContextShutdownResult()

        async with browser_session.open_persistent_1688_context_for_profile(
            tmp_path / "client_42",
            strict_close_result=result,
        ):
            pass

        assert result.success is False
        assert result.context_closed is False
        assert result.context_close_error is close_error
        assert result.playwright_stopped is True
        assert result.playwright_stop_error is None
        assert fake_playwright.stop_calls == 1

    asyncio.run(run())


def test_persistent_profile_strict_close_reports_playwright_stop_failure(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        context = FakeContext(FakePage(), FakeBrowser())
        stop_error = RuntimeError("playwright stop failed")
        _install_fake_playwright(monkeypatch, context, stop_error=stop_error)
        result = browser_session.BrowserContextShutdownResult()

        async with browser_session.open_persistent_1688_context_for_profile(
            tmp_path / "client_42",
            strict_close_result=result,
        ):
            pass

        assert result.success is False
        assert result.context_closed is True
        assert result.context_close_error is None
        assert result.playwright_stopped is False
        assert result.playwright_stop_error is stop_error

    asyncio.run(run())


def test_persistent_profile_strict_close_success_preserves_profile_and_cookies(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_dir = tmp_path / "client_42"
        profile_dir.mkdir()
        cookie_file = profile_dir / "Cookies"
        cookie_file.write_bytes(b"keep-cookie-db")
        context = FakeContext(FakePage(), FakeBrowser())
        fake_playwright = _install_fake_playwright(monkeypatch, context)
        result = browser_session.BrowserContextShutdownResult()

        async with browser_session.open_persistent_1688_context_for_profile(
            profile_dir,
            strict_close_result=result,
        ) as opened_context:
            assert opened_context is context

        assert result.success is True
        assert result.context_closed is True
        assert result.context_close_error is None
        assert result.playwright_stopped is True
        assert result.playwright_stop_error is None
        assert context.close_calls == 1
        assert fake_playwright.stop_calls == 1
        assert profile_dir.is_dir()
        assert cookie_file.read_bytes() == b"keep-cookie-db"

    asyncio.run(run())


def test_persistent_profile_cleanup_runs_after_body_exception(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        context = FakeContext(FakePage(), FakeBrowser())
        fake_playwright = _install_fake_playwright(monkeypatch, context)
        result = browser_session.BrowserContextShutdownResult()

        with pytest.raises(RuntimeError, match="body failed"):
            async with browser_session.open_persistent_1688_context_for_profile(
                tmp_path / "client_42",
                strict_close_result=result,
            ):
                raise RuntimeError("body failed")

        assert result.success is True
        assert context.close_calls == 1
        assert fake_playwright.stop_calls == 1

    asyncio.run(run())


def test_auth_window_restores_saved_cookies(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_dir = tmp_path / "client_42"
        profile_dir.mkdir()
        (profile_dir / browser_session.SESSION_STATE_FILENAME).write_text(
            json.dumps(
                {
                    "cookies": [
                        {
                            "name": "remembered",
                            "value": "cookie",
                            "domain": ".1688.com",
                            "path": "/",
                        }
                    ],
                    "origins": [],
                }
            ),
            encoding="utf-8",
        )

        browser = FakeBrowser()
        page = FakePage()
        context = FakeContext(page, browser)
        fake_playwright = FakePlaywright(context)

        monkeypatch.setattr(
            playwright.async_api,
            "async_playwright",
            lambda: FakeAsyncPlaywright(fake_playwright),
        )
        monkeypatch.setattr(browser_session, "browser_profile_dir", lambda telegram_id: profile_dir)

        result = await browser_session.open_auth_window(telegram_id=42, url="https://www.1688.com/")

        assert result.success is True
        assert context.added_cookies == [
            {
                "name": "remembered",
                "value": "cookie",
                "domain": ".1688.com",
                "path": "/",
            }
        ]

    asyncio.run(run())


def test_browser_profile_root_can_be_configured(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))

    assert browser_session.browser_profile_dir(77) == tmp_path / "profiles" / "client_77"


def test_browser_profile_dir_can_use_exact_user_data_dir(monkeypatch, tmp_path: Path) -> None:
    user_data_dir = tmp_path / "Brave User Data"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "development_profiles"))
    monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(user_data_dir))

    assert browser_session.browser_profile_dir(77) == user_data_dir


def test_launch_options_can_target_brave_existing_profile(monkeypatch, tmp_path: Path) -> None:
    brave_exe = tmp_path / "brave.exe"
    brave_exe.write_text("", encoding="utf-8")
    user_data_dir = tmp_path / "User Data"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "development_profiles"))
    monkeypatch.setenv("SUPPLIER_1688_BROWSER", "brave")
    monkeypatch.setenv("SUPPLIER_1688_BROWSER_EXECUTABLE_PATH", str(brave_exe))
    monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(user_data_dir))
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_DIRECTORY", "Default")

    options = browser_session._launch_options(browser_session.browser_profile_dir(77))

    assert options["executable_path"] == str(brave_exe)
    assert options["user_data_dir"] == str(user_data_dir)
    assert "--profile-directory=Default" in options["args"]
    assert "channel" not in options
    assert options["headless"] is False


def test_missing_x_display_error_maps_to_safe_reason_without_raw_details() -> None:
    raw_error = RuntimeError(
        "BrowserType.launch_persistent_context: Target page, context or browser "
        "has been closed\nMissing X server or $DISPLAY\n"
        "--user-data-dir=/private/profile token=do-not-log"
    )

    assert browser_session.browser_error_kind(raw_error) == "auth_browser_display_unavailable"
    assert browser_session.browser_error_message("auth_browser_display_unavailable") == (
        "The authentication browser display is unavailable. "
        "Please retry after the service is restored."
    )


def test_existing_locked_user_data_dir_falls_back_to_managed_profile(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        existing_profile = tmp_path / "Brave User Data"
        managed_root = tmp_path / "managed"
        browser = FakeBrowser()
        page = FakePage()
        context = FakeContext(page, browser)
        fake_playwright = FakePlaywright(context)
        fake_playwright.chromium.lock_user_data_dir = str(existing_profile)

        monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(existing_profile))
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(managed_root))
        monkeypatch.setenv("SUPPLIER_1688_FALLBACK_MANAGED_PROFILE_ON_LOCK", "true")

        profile_dir, opened_context = await browser_session._open_context_with_profile_fallback(
            playwright=fake_playwright,
            telegram_user_id=77,
            trigger="test",
        )

        assert opened_context is context
        assert profile_dir == managed_root / "client_77"
        assert [call["user_data_dir"] for call in fake_playwright.chromium.launch_calls] == [
            str(existing_profile),
            str(managed_root / "client_77"),
        ]

    asyncio.run(run())


def test_auth_window_wait_returns_closed_on_browser_disconnect() -> None:
    async def run() -> None:
        browser = FakeBrowser()
        page = FakePage()
        context = FakeContext(page, browser)

        wait_task = asyncio.create_task(
            browser_session._wait_for_auth_window_close_or_timeout(
                context,
                page,
                timeout_seconds=30,
            )
        )
        await asyncio.sleep(0)
        browser.disconnect_from_user()

        assert await asyncio.wait_for(wait_task, timeout=1) == "closed"
        assert page.listener_count("close") == 0
        assert context.listener_count("close") == 0
        assert browser.listener_count("disconnected") == 0

    asyncio.run(run())
