from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.browser.controller_1688 as controller_module
import app.browser.hello_1688 as hello_module
from app.browser.hello_1688 import Hello1688Result, run_hello_1688


@pytest.fixture(autouse=True)
def _default_visible_automation_off(monkeypatch) -> None:
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "false")
    monkeypatch.delenv("UC_CHROME_VERSION_MAIN", raising=False)
    monkeypatch.setattr(hello_module, "CHAT_WEB_VERSION_POPUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_EXACT_POPUP_CLICK_VERIFY_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())


def test_run_hello_1688_wrapper_success(tmp_path: Path) -> None:
    async def run() -> None:
        fake_chat = MagicMock()
        fake_chat.id = 456
        mock_result = Hello1688Result(success=True, message_sent=True)
        profile_path = tmp_path / "client_123"

        with patch(
            "app.browser.hello_1688.get_latest_supplier_chat",
            AsyncMock(return_value=fake_chat),
        ), patch(
            "app.browser.hello_1688.update_supplier_chat_status",
            AsyncMock(),
        ) as mock_update_status, patch(
            "app.browser.hello_1688._browser_profile_dir",
            return_value=profile_path,
        ), patch(
            "app.browser.hello_1688.asyncio.to_thread",
            AsyncMock(return_value=mock_result),
        ) as mock_to_thread:
            result = await run_hello_1688("https://detail.1688.com/offer/123.html", 123)

        assert result.success is True
        assert result.message_sent is True
        mock_to_thread.assert_awaited_once_with(
            hello_module._sync_run_hello_1688,
            "https://detail.1688.com/offer/123.html",
            str(profile_path),
            hello_module.HELLO_MESSAGE,
        )
        mock_update_status.assert_awaited_once_with(chat_id=456, status="IN_PROGRESS")

    asyncio.run(run())


def test_run_hello_1688_wrapper_captcha(tmp_path: Path) -> None:
    async def run() -> None:
        fake_chat = MagicMock()
        fake_chat.id = 456
        mock_result = Hello1688Result(
            success=False,
            needs_auth=True,
            error="captcha_or_login_detected",
        )

        with patch(
            "app.browser.hello_1688.get_latest_supplier_chat",
            AsyncMock(return_value=fake_chat),
        ), patch(
            "app.browser.hello_1688.update_supplier_chat_status",
            AsyncMock(),
        ) as mock_update_status, patch(
            "app.browser.hello_1688._browser_profile_dir",
            return_value=tmp_path / "client_123",
        ), patch(
            "app.browser.hello_1688.asyncio.to_thread",
            AsyncMock(return_value=mock_result),
        ):
            result = await run_hello_1688("https://detail.1688.com/offer/123.html", 123)

        assert result.success is False
        assert result.needs_auth is True
        mock_update_status.assert_awaited_once_with(chat_id=456, status="AUTH_REQUIRED")

    asyncio.run(run())


def test_run_hello_1688_wrapper_failure(tmp_path: Path) -> None:
    async def run() -> None:
        fake_chat = MagicMock()
        fake_chat.id = 456
        mock_result = Hello1688Result(success=False, error="chat_button_not_found")

        with patch(
            "app.browser.hello_1688.get_latest_supplier_chat",
            AsyncMock(return_value=fake_chat),
        ), patch(
            "app.browser.hello_1688.update_supplier_chat_status",
            AsyncMock(),
        ) as mock_update_status, patch(
            "app.browser.hello_1688._browser_profile_dir",
            return_value=tmp_path / "client_123",
        ), patch(
            "app.browser.hello_1688.asyncio.to_thread",
            AsyncMock(return_value=mock_result),
        ):
            result = await run_hello_1688("https://detail.1688.com/offer/123.html", 123)

        assert result.success is False
        assert result.error == "chat_button_not_found"
        mock_update_status.assert_awaited_once_with(
            chat_id=456,
            status="FAILED",
            error_message="chat_button_not_found",
        )

    asyncio.run(run())


def test_legacy_hello_1688_notifies_profile_busy(monkeypatch) -> None:
    import app.bot.hello_1688 as hello_bot_module

    class FakeBot:
        def __init__(self) -> None:
            self.messages: list[tuple[int, str]] = []

        async def send_message(self, chat_id: int, text: str) -> None:
            self.messages.append((chat_id, text))

    async def run() -> None:
        async def fake_run_hello_1688(*, url: str, user_id: int) -> Hello1688Result:
            return Hello1688Result(success=False, error="browser_profile_busy", browser_profile_busy=True)

        bot = FakeBot()
        monkeypatch.setattr(hello_bot_module, "run_hello_1688", fake_run_hello_1688)

        await hello_bot_module._run_and_notify(
            bot=bot,
            chat_tg_id=555,
            telegram_user_id=42,
            url="https://detail.1688.com/offer/123.html",
            chat_id=99,
        )

        assert bot.messages == [
            (
                555,
                "Your 1688 browser profile is already open. Close the existing Chrome window for this bot profile, "
                "then try again. No message was sent.",
            )
        ]

    asyncio.run(run())


def test_is_1688_chat_url_recognizes_chat_markers() -> None:
    assert hello_module.is_1688_chat_url("https://air.1688.com/app/ocms-fusion-components-1688/")
    assert hello_module.is_1688_chat_url("https://im.1688.com/")
    assert hello_module.is_1688_chat_url("https://example.com/cms-fusion-components-1688/")
    assert hello_module.is_1688_chat_url("https://example.com/def_cbu_web_im/")
    assert not hello_module.is_1688_chat_url("https://air.1688.com/chat")
    assert not hello_module.is_1688_chat_url(
        "https://air.1688.com/app/ctf-page/protection-air/claim-rule.html"
    )
    assert not hello_module.is_1688_chat_url("https://detail.1688.com/offer/123.html")


def test_sync_run_hello_1688_rejects_delivery_rules_candidate(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    delivery_link = FakeElement(
        text="\u0414\u043e\u0441\u0442\u0430\u0432\u043a\u0430 \u0432 \u0442\u043e\u0442 \u0436\u0435 \u0434\u0435\u043d\u044c",
        tag_name="a",
        attrs={"href": "https://air.1688.com/app/ctf-page/protection-air/claim-rule.html"},
    )
    fake_driver = FakeDriver(
        chat_button_available=False,
        fast_help_button_available=False,
        generic_elements=[delivery_link],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert delivery_link.clicked is False
    assert fake_driver.visited_urls == ["https://detail.1688.com/offer/625516168777.html"]
    assert fake_driver.scripts.count("visible_1688_fast_supplier_help_button") == 1
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] clicking_chat_candidate" not in output
    assert "[VISIBLE_1688] result=chat_button_not_found" in output
    assert "visible_1688_composer_diagnostics" not in "\n".join(fake_driver.scripts)


def test_sync_run_hello_1688_rejects_store_page_generic_candidate(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    store_link = FakeElement(
        text="РџРѕРјРѕС‰СЊ РѕР±СЃР»СѓР¶РёРІР°РЅРёРµ РєР»РёРµРЅС‚РѕРІ",
        tag_name="a",
        attrs={"href": "https://shop1426697116700.1688.com/?td_page_id=PC-DEFAULT"},
    )
    fake_driver = FakeDriver(
        chat_button_available=False,
        fast_help_button_available=False,
        generic_elements=[store_link],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert store_link.clicked is False
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] clicking_chat_candidate" not in output


def test_sync_run_hello_1688_rejects_claim_rule_page_before_input_detection(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    claim_rule_url = "https://air.1688.com/app/ctf-page/protection-air/claim-rule.html"
    fake_driver = FakeDriver(
        chat_url=claim_rule_url,
        chat_title="\u7406\u8d54\u89c4\u5219\u9875",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    scripts = "\n".join(fake_driver.scripts)
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert result.supplier_chat_url == claim_rule_url
    assert fake_driver.chat_input.clicked is False
    assert "visible_1688_composer_diagnostics" not in scripts
    assert "[VISIBLE_1688] chat_url=https://air.1688.com/app/ctf-page/protection-air/claim-rule.html" in output
    assert "[VISIBLE_1688] strict_chat_url_valid=false" in output
    assert "[VISIBLE_1688] rejected_non_chat_air_page=true" in output
    assert "[VISIBLE_1688] result=chat_open_failed" in output


def test_sync_run_hello_1688_uses_uc_and_sends_message(monkeypatch, tmp_path: Path) -> None:
    fake_driver = FakeDriver()
    fake_options = FakeChromeOptions()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=lambda: fake_options,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "custom supplier message",
        True,
    )

    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    assert result.duration_seconds is not None
    assert fake_options.arguments[:5] == [
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
    ]
    assert fake_driver.started_with["user_data_dir"] == str(tmp_path / "profile")
    assert fake_driver.started_with["use_subprocess"] is True
    assert "version_main" not in fake_driver.started_with
    assert fake_driver.page_load_timeout_seconds == hello_module.PRODUCT_LOAD_TIMEOUT_SECONDS
    assert fake_options.page_load_strategy == "eager"
    assert fake_options.capabilities["pageLoadStrategy"] == "eager"
    assert fake_driver.implicit_wait_seconds == 10
    assert fake_driver.visited_urls == ["https://detail.1688.com/offer/123.html"]
    assert fake_driver.switched_to == "chat"
    assert fake_driver.chat_input.clicked is True
    assert fake_driver._codex_clipboard_text == "custom supplier message"
    assert fake_driver.sent_messages == ["custom supplier message"]
    assert fake_driver.send_button.clicked is True
    assert fake_driver.mouse_actions_performed is True
    assert fake_driver.quit_called is True


def test_sync_run_hello_1688_leaves_browser_open_for_manual_login(monkeypatch, tmp_path: Path) -> None:
    fake_driver = FakeDriver(auth_required=True)
    fake_options = FakeChromeOptions()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module, "PRODUCT_USABLE_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=lambda: fake_options,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setenv("KEEP_1688_BROWSER_OPEN", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        True,
    )

    assert result.success is False
    assert result.needs_auth is True
    assert result.browser_left_open is True
    assert result.supplier_chat_url == "https://login.1688.com/"
    assert fake_driver.quit_called is False
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == [fake_driver]
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_quits_driver_when_chat_button_missing(monkeypatch, tmp_path: Path) -> None:
    fake_driver = FakeDriver(chat_button_available=False)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "false")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
    )

    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert result.browser_left_open is False
    assert fake_driver.quit_called is True


def test_sync_run_hello_1688_uses_env_uc_chrome_version(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setenv("UC_CHROME_VERSION_MAIN", "149")
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert fake_driver.started_with["version_main"] == 149
    assert fake_driver.started_with["use_subprocess"] is True
    assert "[VISIBLE_1688] version_main=149" in output
    assert "[VISIBLE_1688] version_main_passed=true" in output
    assert "[VISIBLE_1688] version_main_source=env:UC_CHROME_VERSION_MAIN" in output


def test_sync_run_hello_1688_auto_detects_version_without_env(monkeypatch, tmp_path: Path) -> None:
    fake_driver = FakeDriver()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 148)
    monkeypatch.delenv("UC_CHROME_VERSION_MAIN", raising=False)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
    )

    assert result.success is True
    assert fake_driver.started_with["use_subprocess"] is True
    assert "version_main" not in fake_driver.started_with


def test_sync_run_hello_1688_invalid_env_uc_chrome_version_does_not_pass_version_main(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setenv("UC_CHROME_VERSION_MAIN", "not-a-number")
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert fake_driver.started_with["use_subprocess"] is True
    assert "version_main" not in fake_driver.started_with
    assert "[VISIBLE_1688] version_main_passed=false" in output
    assert "[VISIBLE_1688] version_main_source=invalid_env:UC_CHROME_VERSION_MAIN" in output
    assert "[VISIBLE_1688] version_main_invalid_value=not-a-number" in output


def test_sync_run_hello_1688_visible_debug_stops_after_chat_open(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(
        chat_input_available=False,
        initial_url="chrome://new-tab-page/",
        initial_title="New Tab",
    )
    fake_options = FakeChromeOptions()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=lambda: fake_options,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is False
    assert result.supplier_chat_url == "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    assert result.browser_left_open is False
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert fake_driver.product_tab_count == 0
    assert fake_driver.closed_handles == []
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert "--headless=new" not in fake_options.arguments
    assert "[VISIBLE_1688] enabled=true" in output
    assert "[VISIBLE_1688] headless=false" in output
    assert "[VISIBLE_1688] product_url=https://detail.1688.com/offer/123.html" in output
    assert "[VISIBLE_1688] requested_offer_id=123" in output
    assert "[VISIBLE_1688] opening_product" in output
    assert "[VISIBLE_1688] existing_window_handles=['main']" in output
    assert "[VISIBLE_1688] created_fresh_product_tab=false" in output
    assert "[VISIBLE_1688] product_tab_handle=main" in output
    assert "[VISIBLE_1688] driver_get_started" in output
    assert "[VISIBLE_1688] driver_get_timeout=false" in output
    assert "[VISIBLE_1688] active_handle_after_get=main" in output
    assert "[VISIBLE_1688] current_url_after_get=https://detail.1688.com/offer/123.html" in output
    assert "[VISIBLE_1688] product_tab_url_verified=true" in output
    assert "[VISIBLE_1688] document_ready_state=interactive" in output
    assert "[VISIBLE_1688] window_stop_called=true" in output
    assert "[VISIBLE_1688] scroll_top_called=true" in output
    assert "[VISIBLE_1688] product_usable=true" in output
    assert "[VISIBLE_1688] window_handles=['main']" in output
    assert "[VISIBLE_1688] current_url=https://detail.1688.com/offer/123.html" in output
    assert "[VISIBLE_1688] current_title=1688 product" in output
    assert "[VISIBLE_1688] product_loaded=true" in output
    assert "[VISIBLE_1688] opening_chat" in output
    assert "[VISIBLE_1688] window_handles_before_chat=['main']" in output
    assert "[VISIBLE_1688] fast_help_button_started" in output
    assert "[VISIBLE_1688] fast_help_button_found=true" in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] chat_candidate_count=" not in output
    assert "[VISIBLE_1688] clicking_chat_candidate" not in output
    assert "[VISIBLE_1688] window_handles_after_chat=['main', 'chat']" in output
    assert "[VISIBLE_1688] switched_to_chat_window=true" in output
    assert "[VISIBLE_1688] selected_chat_handle=chat" in output
    assert "[VISIBLE_1688] chat_url=https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123" in output
    assert "[VISIBLE_1688] chat_open_duration_ms=" in output
    assert "[VISIBLE_1688] result=chat_opened" in output
    assert "[VISIBLE_1688] locating_input" not in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_does_not_send_when_unverified_override_is_false(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is False
    assert result.supplier_chat_url == "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    assert result.browser_left_open is False
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert "[VISIBLE_1688] fast_help_button_found=true" in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] clicking_chat_candidate" not in output
    assert "[VISIBLE_1688] result=chat_opened" in output
    assert "[VISIBLE_1688] locating_send_button" not in output
    assert "[VISIBLE_1688] attempting_send=false" not in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_visible_debug_sends_after_chat_open_when_override_is_true(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    assert result.duration_seconds is not None
    assert result.browser_left_open is False
    assert fake_driver.chat_input.clicked is True
    assert fake_driver.chat_input.value == ""
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert fake_driver.send_button.clicked is True
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert fake_driver.implicit_wait_seconds == 10
    scripts = "\n".join(fake_driver.scripts)
    assert "window.stop()" in scripts
    assert "window.scrollTo(0, 0)" in scripts
    assert "window.scrollBy" not in scripts
    assert "visible_1688_fast_supplier_help_button" in scripts
    assert "visible_1688_composer_diagnostics" in scripts
    assert "visible_1688_targeted_composer" in scripts
    assert "visible_1688_bottom_send_button" in "\n".join(fake_driver.scripts)
    assert "[VISIBLE_1688] total_flow_started" in output
    assert "[VISIBLE_1688] product_open_duration_ms=" in output
    assert "[VISIBLE_1688] fast_help_button_started" in output
    assert "[VISIBLE_1688] fast_help_button_found=true" in output
    assert "[VISIBLE_1688] fast_help_button_click_duration_ms=" in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] chat_open_duration_ms=" in output
    assert "[VISIBLE_1688] send_step_started" in output
    assert "[VISIBLE_1688] active_chat_url=https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123" in output
    assert "[VISIBLE_1688] active_chat_title=1688 chat" in output
    assert "[VISIBLE_1688] fast_input_search_started" in output
    assert "[VISIBLE_1688] composer_debug_started" in output
    assert "[VISIBLE_1688] textarea_count=0" in output
    assert "[VISIBLE_1688] input_count=0" in output
    assert "[VISIBLE_1688] contenteditable_count=1" in output
    assert "[VISIBLE_1688] role_textbox_count=1" in output
    assert "[VISIBLE_1688] iframe_count=0" in output
    assert "[VISIBLE_1688] placeholder_text_found=true" in output
    assert "[VISIBLE_1688] bottom_clickable_count=1" in output
    assert "[VISIBLE_1688] bottom_editable_candidate_count=1" in output
    assert "[VISIBLE_1688] fast_input_search_duration_ms=" in output
    assert "[VISIBLE_1688] input_search_duration_ms=" in output
    assert "[VISIBLE_1688] clicked_placeholder_area=false" in output
    assert "[VISIBLE_1688] active_element_tag=" in output
    assert "[VISIBLE_1688] input_found=true" in output
    assert "[VISIBLE_1688] input_method=placeholder_nearest_editable" in output
    assert "[VISIBLE_1688] inserting_text" in output
    assert "[VISIBLE_1688] insert_duration_ms=" in output
    assert "[VISIBLE_1688] input_text_verified=true" in output
    assert "[VISIBLE_1688] insertion_method_attempted=clipboard_paste" in output
    assert "[VISIBLE_1688] clipboard_paste_attempted=true" in output
    assert "[VISIBLE_1688] insertion_method_used=clipboard_paste" in output
    assert "[VISIBLE_1688] inserted_text_location=none" not in output
    assert "[VISIBLE_1688] locating_bottom_send_button" in output
    assert "[VISIBLE_1688] send_button_candidate text=" in output
    assert "[VISIBLE_1688] selected_send_button_text=" in output
    assert "[VISIBLE_1688] send_button_found=true" in output
    assert "[VISIBLE_1688] send_button_text=" in output
    assert "[VISIBLE_1688] remaining_ms_before_send_click=" in output
    assert "[VISIBLE_1688] send_click_started=true" in output
    assert "[VISIBLE_1688] send_click_method=selenium_click" in output
    assert "[VISIBLE_1688] clicking_bottom_send_button" in output
    assert "[VISIBLE_1688] send_click_duration_ms=" in output
    assert "[VISIBLE_1688] send_verify_duration_ms=" in output
    assert "[VISIBLE_1688] send_verified=true" in output
    assert "[VISIBLE_1688] last_outgoing_matches_planned=true" in output
    assert "[VISIBLE_1688] total_send_step_duration_ms=" in output
    assert "[VISIBLE_1688] total_flow_duration_ms=" in output
    assert "[VISIBLE_1688] result=sent" in output
    audit_path = tmp_path / "data" / "diagnostics" / "1688_send_audit.json"
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["final_result"] == "sent"
    assert audit["planned_message"] == "planned Chinese message"
    assert audit["inserted_text"] == "planned Chinese message"
    assert audit["newest_outgoing_text"] == "planned Chinese message"
    assert audit["send_click_started"] is True
    assert audit["send_click_method"] == "selenium_click"
    assert audit["remaining_ms_before_send_click"] >= 0
    assert audit["planned_message_sha256"] == hello_module._sha256_text("planned Chinese message")
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_first_contact_timeout_budget_can_be_configured_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hello_module.FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV, "240")

    assert hello_module._first_contact_automation_timeout_seconds() == 240.0


def test_sync_run_hello_1688_extended_timeout_survives_slow_chat_click(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv(hello_module.FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV, "240")
    clock = {"now": 1000.0}

    def monotonic() -> float:
        clock["now"] += 0.001
        return clock["now"]

    def sleep(seconds: float) -> None:
        clock["now"] += max(0.0, float(seconds or 0.0))

    monkeypatch.setattr(hello_module, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep))
    original_click = hello_module._click_supplier_help_button_element

    def slow_chat_click(*args: object, **kwargs: object) -> bool:
        clicked = original_click(*args, **kwargs)
        clock["now"] += 121.0
        return clicked

    monkeypatch.setattr(hello_module, "_click_supplier_help_button_element", slow_chat_click)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is True
    assert result.message_sent is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] configured_timeout_seconds=240" in output
    assert "[VISIBLE_1688] remaining_ms_before_chat_click=" in output
    assert "[VISIBLE_1688] remaining_ms_after_chat_click=" in output
    assert "[VISIBLE_1688] chat_click_result=clicked" in output
    assert "[VISIBLE_1688] result=automation_timeout" not in output
    assert audit["configured_timeout_seconds"] == 240.0
    assert audit["chat_click_result"] == "clicked"
    assert audit["remaining_ms_after_chat_click"] > 100000
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_timeout_after_chat_click_reports_stage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv(hello_module.FIRST_CONTACT_AUTOMATION_TIMEOUT_ENV, "10")
    clock = {"now": 2000.0}

    def monotonic() -> float:
        clock["now"] += 0.001
        return clock["now"]

    def sleep(seconds: float) -> None:
        clock["now"] += max(0.0, float(seconds or 0.0))

    monkeypatch.setattr(hello_module, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep))
    original_click = hello_module._click_supplier_help_button_element

    def slow_chat_click(*args: object, **kwargs: object) -> bool:
        clicked = original_click(*args, **kwargs)
        clock["now"] += 11.0
        return clicked

    monkeypatch.setattr(hello_module, "_click_supplier_help_button_element", slow_chat_click)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "chat_opened_but_send_timeout"
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] chat_click_result=clicked" in output
    assert "[VISIBLE_1688] timeout_stage=after_chat_click_before_send" in output
    assert "[VISIBLE_1688] result=chat_opened_but_send_timeout" in output
    assert audit["final_result"] == "chat_opened_but_send_timeout"
    assert audit["timeout_stage"] == "after_chat_click_before_send"
    assert audit["chat_click_result"] == "clicked"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_skips_opening_when_already_on_chat_page(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(current_url_after_get=chat_url)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    scripts = "\n".join(fake_driver.scripts)
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "visible_1688_fast_supplier_help_button" not in scripts
    assert "[VISIBLE_1688] already_on_chat_page=true" in output
    assert "[VISIBLE_1688] skip_opening_chat=true" in output
    assert f"[VISIBLE_1688] active_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] opening_chat" not in output
    assert "[VISIBLE_1688] fast_help_button_started" not in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=true" not in output
    assert "[VISIBLE_1688] send_step_started" in output
    assert "[VISIBLE_1688] result=sent" in output
    assert "[VISIBLE_1688] result=chat_open_failed" not in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_limits_existing_matching_chat_tab_to_post_click_candidates(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(chat_url=chat_url)
    fake_driver.window_handles.append("chat")
    fake_driver.handle_urls["chat"] = chat_url
    fake_driver.handle_titles["chat"] = "1688旺旺聊天"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    scripts = "\n".join(fake_driver.scripts)
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.switched_to == "chat2"
    assert fake_driver.closed_handles == ["chat"]
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "visible_1688_fast_supplier_help_button" in scripts
    assert "[VISIBLE_1688] existing_chat_tab_found=true" not in output
    assert "[VISIBLE_1688] chat_open_method=existing_chat_tab" not in output
    assert "[VISIBLE_1688] opening_chat" in output
    assert "[VISIBLE_1688] fast_help_button_started" in output
    assert "[VISIBLE_1688] selected_chat_handle=chat2" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] duplicate_chat_tabs_closed_after_click_count=1" in output
    assert f"[VISIBLE_1688] active_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=true" not in output
    assert "[VISIBLE_1688] send_step_started" in output
    assert "[VISIBLE_1688] result=sent" in output
    assert "[VISIBLE_1688] result=chat_open_failed" not in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_product_handle_is_not_accepted_as_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        initial_url="chrome://new-tab-page/",
        initial_title="New Tab",
    )
    fake_driver.chat_button.opens_chat = False
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert result.supplier_chat_url is None
    assert fake_driver.product_tab_count == 0
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert "[VISIBLE_1688] post_click_poll_started=true" in output
    assert "[VISIBLE_1688] post_click_all_handles=['main']" in output
    assert "[VISIBLE_1688] post_click_handle_url=https://detail.1688.com/offer/625516168777.html" in output
    assert "[VISIBLE_1688] post_click_handle_url=chrome://new-tab-page/" not in output
    assert "[VISIBLE_1688] post_click_handle_is_valid_chat=false" in output
    assert "[VISIBLE_1688] selected_chat_handle=" in output
    assert "[VISIBLE_1688] selected_chat_url=" in output
    assert "[VISIBLE_1688] selected_chat_url=https://detail.1688.com/offer/625516168777.html" not in output
    assert "[VISIBLE_1688] selected_chat_matches_offer_id=false" in output
    assert "[VISIBLE_1688] chat_page_detected=false" in output
    assert "[VISIBLE_1688] send_step_started" not in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    assert audit["selected_product_handle"] == "main"
    assert audit["selected_chat_handle"] == ""
    assert audit["selected_chat_url"] == ""
    assert audit["final_result"] == "chat_open_failed"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_delayed_new_air_chat_tab_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html"
        "?sourceValue=https%3A%2F%2Fdetail.1688.com%2Foffer%2F625516168777.html"
    )
    fake_driver = FakeDriver(chat_url=chat_url, delayed_chat_after_handle_polls=3)
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] post_click_poll_started=true" in output
    assert "[VISIBLE_1688] post_click_handle_url=https://detail.1688.com/offer/625516168777.html" in output
    assert f"[VISIBLE_1688] post_click_handle_url={chat_url}" in output
    assert "[VISIBLE_1688] post_click_handle_is_valid_chat=true" in output
    assert "[VISIBLE_1688] selected_chat_handle=chat" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] selected_chat_matches_offer_id=true" in output
    assert "[VISIBLE_1688] chat_page_detected=true" in output
    assert output.index(f"[VISIBLE_1688] selected_chat_url={chat_url}") < output.index("[VISIBLE_1688] send_step_started")
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_popup_clicks_web_version_and_retries_help_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(chat_url=chat_url, web_version_popup_available=True)
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.web_version_button_click_count == 1
    assert fake_driver.web_version_button_clicks == ["\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248"]
    assert fake_driver.chat_button.click_count == 2
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] web_version_popup_text_sample=" in output
    assert "[VISIBLE_1688] web_version_popup_detected=true" in output
    assert "[VISIBLE_1688] web_version_button_candidates=" in output
    assert "[VISIBLE_1688] web_version_button_clicked=true" in output
    assert "[VISIBLE_1688] web_version_button_text=\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248" in output
    assert "[VISIBLE_1688] web_version_retry_help_click=true" in output
    assert "[VISIBLE_1688] web_version_retry_help_clicked=true" in output
    assert "[VISIBLE_1688] web_version_retry_chat_click_result=clicked" in output
    assert "[VISIBLE_1688] selected_chat_handle=chat" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] selected_chat_matches_offer_id=true" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_popup_two_buttons_clicks_right_web_button(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    left_client_text = "\u4f7f\u7528\u5ba2\u6237\u7aef"
    right_web_text = "\u7f51\u9875\u7248"
    fake_driver = FakeDriver(
        chat_url=chat_url,
        web_version_popup_available=True,
        web_version_popup_buttons=[left_client_text, right_web_text],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.web_version_button_clicks == [right_web_text]
    assert left_client_text not in fake_driver.web_version_button_clicks
    assert fake_driver.chat_button.click_count == 2
    assert "[VISIBLE_1688] web_version_popup_detected=true" in output
    assert "[VISIBLE_1688] web_version_button_text=\u7f51\u9875\u7248" in output
    assert "[VISIBLE_1688] web_version_retry_chat_click_result=clicked" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_exact_popup_web_button_outside_supplier_region_is_clicked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(
        chat_url=chat_url,
        web_version_popup_available=True,
        web_version_popup_button_rects=[{"x": 1019, "y": 106, "w": 105, "h": 30}],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert fake_driver.web_version_button_clicks == ["\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248"]
    assert fake_driver.chat_button.click_count == 2
    assert "[VISIBLE_1688] web_version_exact_button_found=true" in output
    assert "[VISIBLE_1688] web_version_exact_button_box={\"bottom\": 136, \"centerX\": 1072, \"centerY\": 121, \"h\": 30, \"right\": 1124, \"w\": 105, \"x\": 1019, \"y\": 106}" in output
    assert "[VISIBLE_1688] web_version_exact_button_click_verified=true" in output
    assert "[VISIBLE_1688] web_version_exact_button_click_method=selenium" in output
    assert "outside_supplier_region" not in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_exact_popup_web_button_cdp_clicks_center_when_element_clicks_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(
        chat_url=chat_url,
        web_version_popup_available=True,
        web_version_popup_button_rects=[{"x": 1019, "y": 106, "w": 105, "h": 30}],
        web_version_exact_button_click_fails=True,
        web_version_coordinate_fallback_available=True,
        web_version_coordinate_raw_success_point=(1071.5, 121.0),
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert fake_driver.web_version_coordinate_fallback_points == [(1071.5, 121.0)]
    assert fake_driver.web_version_button_clicks == ["\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248"]
    assert fake_driver.chat_button.click_count == 2
    assert "[VISIBLE_1688] web_version_exact_button_click_method=cdp" in output
    assert "[VISIBLE_1688] web_version_exact_button_click_verified=true" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_client_popup_button_is_never_clicked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        web_version_popup_available=True,
        web_version_popup_buttons=["\u4f18\u5148\u5524\u8d77\u5ba2\u6237\u7aef"],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.web_version_button_click_count == 0
    assert fake_driver.web_version_button_clicks == []
    assert "[VISIBLE_1688] web_version_exact_button_found=false" in output
    assert "[VISIBLE_1688] web_version_client_button_rejected_count=1" in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_coordinate_fallback_clicks_visible_popup_and_retries_help_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(
        chat_url=chat_url,
        web_version_popup_available=True,
        web_version_dom_detection_fails=True,
        web_version_coordinate_fallback_available=True,
        web_version_coordinate_raw_success_point=(515.0, 165.0),
        web_version_coordinate_element_text="\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
        web_version_coordinate_element_class="module-od-row",
        web_version_coordinate_element_tag="div",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    expected_points = [
        (490.0, 145.0),
        (490.0, 155.0),
        (490.0, 165.0),
        (490.0, 175.0),
        (515.0, 145.0),
        (515.0, 155.0),
        (515.0, 165.0),
    ]
    assert fake_driver.web_version_coordinate_fallback_attempt_count == len(expected_points)
    assert fake_driver.web_version_coordinate_fallback_click_count == 1
    assert fake_driver.web_version_coordinate_fallback_points == expected_points
    assert all(x > 400.0 for x, _ in fake_driver.web_version_coordinate_fallback_points)
    assert {y for _, y in fake_driver.web_version_coordinate_fallback_points} == {145.0, 155.0, 165.0, 175.0}
    assert 210.0 not in {y for _, y in fake_driver.web_version_coordinate_fallback_points}
    assert fake_driver.web_version_button_click_count == 1
    assert fake_driver.web_version_button_clicks == ["\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248"]
    assert fake_driver.chat_button.click_count == 2
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] web_version_popup_detected=false" in output
    assert "[VISIBLE_1688] web_version_button_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_attempted=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_x=515" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_y=165" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_attempted=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_points=[[490, 145], [490, 155]" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_used_x=515" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_used_y=165" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_success=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_text=\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_class=module-od-row" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_tag=div" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_clicked=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_help_click=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_chat_click_result=clicked" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_coordinate_fallback_rejects_underlying_product_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        web_version_popup_available=True,
        web_version_dom_detection_fails=True,
        web_version_coordinate_fallback_available=True,
        web_version_coordinate_raw_success_point=(490.0, 145.0),
        web_version_coordinate_element_text="300+\u4eba\u5df2\u52a0\u8d2d",
        web_version_coordinate_element_class="module-od-row",
        web_version_coordinate_element_tag="div",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.web_version_coordinate_fallback_attempt_count == 0
    assert fake_driver.web_version_coordinate_fallback_click_count == 0
    assert fake_driver.web_version_coordinate_fallback_points == []
    assert fake_driver.web_version_button_click_count == 0
    assert fake_driver.chat_button.click_count == 1
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_attempted=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_success=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_click_rejected_underlying_text=300+\u4eba\u5df2\u52a0\u8d2d" in output
    assert "[VISIBLE_1688] coordinate_fallback_rejected_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_help_click=false" in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_coordinate_fallback_rejects_currency_price_under_point(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        web_version_popup_available=True,
        web_version_dom_detection_fails=True,
        web_version_coordinate_fallback_available=True,
        web_version_coordinate_raw_success_point=(490.0, 145.0),
        web_version_coordinate_element_text="35",
        web_version_coordinate_element_class="currency",
        web_version_coordinate_element_tag="span",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.web_version_coordinate_fallback_attempt_count == 0
    assert fake_driver.web_version_coordinate_fallback_click_count == 0
    assert fake_driver.web_version_coordinate_fallback_points == []
    assert fake_driver.web_version_button_click_count == 0
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] web_version_coordinate_element_text=35" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_class=currency" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_tag=span" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_attempted=false" in output
    assert "[VISIBLE_1688] coordinate_fallback_rejected_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


@pytest.mark.parametrize(
    ("element_class", "element_text"),
    [
        ("price-panel", "37.92"),
        ("stock-row", "stock 12"),
        ("sku quantity", "quantity 500"),
        ("freight delivery", "delivery fee"),
    ],
)
def test_post_click_web_version_coordinate_fallback_rejects_product_under_point_markers(
    element_class: str,
    element_text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        web_version_popup_available=True,
        web_version_dom_detection_fails=True,
        web_version_coordinate_fallback_available=True,
        web_version_coordinate_raw_success_point=(490.0, 145.0),
        web_version_coordinate_element_text=element_text,
        web_version_coordinate_element_class=element_class,
        web_version_coordinate_element_tag="div",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.web_version_coordinate_fallback_attempt_count == 0
    assert fake_driver.web_version_coordinate_fallback_click_count == 0
    assert fake_driver.web_version_coordinate_fallback_points == []
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_attempted=false" in output
    assert "[VISIBLE_1688] coordinate_fallback_rejected_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_reason=price_or_currency_under_point" in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_coordinate_fallback_does_not_run_when_chat_already_opened(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(
        chat_url=chat_url,
        web_version_dom_detection_fails=True,
        web_version_coordinate_fallback_available=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.web_version_coordinate_fallback_attempt_count == 0
    assert fake_driver.chat_button.click_count == 1
    assert "[VISIBLE_1688] web_version_coordinate_fallback_attempted=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_chat_click_result=not_attempted" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_web_version_popup_without_safe_button_records_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        web_version_popup_available=True,
        web_version_popup_buttons=[],
        web_version_popup_text_sample="\u63d0\u793a \u7f51\u9875\u7248",
        web_version_coordinate_element_text="",
        web_version_coordinate_element_class="",
        web_version_coordinate_element_tag="",
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "WEB_VERSION_COORDINATE_RAW_CLICK_SETTLE_SECONDS", 0.0)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.web_version_button_click_count == 0
    assert fake_driver.web_version_button_clicks == []
    expected_points = [
        (490.0, 145.0),
        (490.0, 155.0),
        (490.0, 165.0),
        (490.0, 175.0),
        (515.0, 145.0),
        (515.0, 155.0),
        (515.0, 165.0),
        (515.0, 175.0),
        (535.0, 145.0),
        (535.0, 155.0),
        (535.0, 165.0),
        (535.0, 175.0),
    ]
    assert fake_driver.web_version_coordinate_fallback_attempt_count == len(expected_points)
    assert fake_driver.web_version_coordinate_fallback_click_count == 0
    assert fake_driver.web_version_coordinate_fallback_points == expected_points
    assert all(x > 400.0 for x, _ in fake_driver.web_version_coordinate_fallback_points)
    assert {y for _, y in fake_driver.web_version_coordinate_fallback_points} == {145.0, 155.0, 165.0, 175.0}
    assert 210.0 not in {y for _, y in fake_driver.web_version_coordinate_fallback_points}
    assert fake_driver.chat_button.click_count == 1
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] web_version_popup_detected=false" in output
    assert "[VISIBLE_1688] web_version_exact_button_found=false" in output
    assert "[VISIBLE_1688] web_version_button_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_attempted=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_x=535" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_y=175" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_attempted=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_points=[[490, 145], [490, 155]" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_used_x=535" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_used_y=175" in output
    assert "[VISIBLE_1688] web_version_coordinate_raw_click_success=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_text=" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_class=" in output
    assert "[VISIBLE_1688] web_version_coordinate_element_tag=" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_clicked=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_reason=web_version_coordinate_fallback_failed" in output
    assert "[VISIBLE_1688] web_version_coordinate_fallback_failed=true" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_help_click=false" in output
    assert "[VISIBLE_1688] web_version_coordinate_retry_chat_click_result=not_attempted" in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_existing_air_chat_tab_is_accepted_when_reused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    fake_driver = FakeDriver(chat_url=chat_url)
    fake_driver.chat_button.opens_chat = False
    fake_driver.window_handles.append("old_chat")
    fake_driver.handle_urls["old_chat"] = chat_url
    fake_driver.handle_titles["old_chat"] = "1688 chat"
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == chat_url
    assert fake_driver.switched_to == "old_chat"
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] post_click_all_handles=['main', 'old_chat']" in output
    assert f"[VISIBLE_1688] post_click_handle_url={chat_url}" in output
    assert "[VISIBLE_1688] post_click_handle_is_valid_chat=true" in output
    assert "[VISIBLE_1688] selected_chat_handle=old_chat" in output
    assert f"[VISIBLE_1688] selected_chat_url={chat_url}" in output
    assert "[VISIBLE_1688] selected_chat_matches_offer_id=true" in output
    assert "[VISIBLE_1688] send_step_started" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_post_click_air_chat_tab_with_wrong_offer_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wrong_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=857795412573"
    fake_driver = FakeDriver(chat_url=wrong_chat_url)
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert f"[VISIBLE_1688] post_click_handle_url={wrong_chat_url}" in output
    assert "[VISIBLE_1688] post_click_handle_is_valid_chat=false" in output
    assert "[VISIBLE_1688] selected_chat_handle=chat" not in output
    assert f"[VISIBLE_1688] selected_chat_url={wrong_chat_url}" not in output
    assert "[VISIBLE_1688] selected_chat_handle=" in output
    assert "[VISIBLE_1688] selected_chat_url=" in output
    assert "[VISIBLE_1688] selected_chat_matches_offer_id=false" in output
    assert "[VISIBLE_1688] send_step_started" not in output
    assert "[VISIBLE_1688] final_result=chat_open_failed" in output
    assert audit["selected_chat_handle"] == ""
    assert audit["selected_chat_url"] == ""
    assert audit["final_result"] == "chat_open_failed"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_already_on_chat_page_maps_missing_input(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(current_url_after_get=chat_url, chat_input_available=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "INPUT_SEARCH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "FAST_PLACEHOLDER_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "FAST_BOTTOM_EDITABLE_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "IFRAME_INPUT_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    scripts = "\n".join(fake_driver.scripts)
    assert result.success is False
    assert result.error == "input_not_found"
    assert result.supplier_chat_url == chat_url
    assert "visible_1688_fast_supplier_help_button" not in scripts
    assert "[VISIBLE_1688] already_on_chat_page=true" in output
    assert "[VISIBLE_1688] skip_opening_chat=true" in output
    assert "[VISIBLE_1688] fast_help_button_started" not in output
    assert "[VISIBLE_1688] input_found=false" in output
    assert "[VISIBLE_1688] result=input_not_found" in output
    assert (tmp_path / "data" / "diagnostics" / "1688_input_not_found.png").exists()
    assert (tmp_path / "data" / "diagnostics" / "1688_input_candidates.json").exists()
    assert "[VISIBLE_1688] result=chat_open_failed" not in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_reports_send_button_not_found(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(send_button_available=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "send_button_not_found"
    assert result.browser_left_open is False
    assert fake_driver.chat_input.value == "planned Chinese message"
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert "[VISIBLE_1688] send_button_found=false" in output
    assert "[VISIBLE_1688] result=send_button_not_found" in output
    assert (tmp_path / "data" / "diagnostics" / "1688_send_failed.png").exists()
    assert (tmp_path / "data" / "diagnostics" / "1688_send_diagnostics.json").exists()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_uses_coordinate_composer_click(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(chat_input_available=False, coordinate_composer_available=True)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert fake_driver.chat_input.clicked is True
    assert fake_driver.mouse_actions_performed is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert fake_driver.send_button.clicked is True
    assert "visible_1688_targeted_composer" in "\n".join(fake_driver.scripts)
    assert "visible_1688_coordinate_composer_click" in "\n".join(fake_driver.scripts)
    assert "[VISIBLE_1688] input_found=true" in output
    assert "[VISIBLE_1688] input_method=coordinate_composer_click" in output
    assert "[VISIBLE_1688] clicked_placeholder_area=true" in output
    assert "[VISIBLE_1688] active_element_tag=div" in output
    assert "[VISIBLE_1688] active_element_contenteditable=true" in output
    assert "[VISIBLE_1688] active_element_role=textbox" in output
    assert "[VISIBLE_1688] active_element_class=message-composer" in output
    assert "[VISIBLE_1688] inserted_text_location=none" not in output
    assert "[VISIBLE_1688] selected_send_button_text=" in output
    assert "[VISIBLE_1688] result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_sends_from_composer_inside_iframe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_input_frame_path=(1,), iframe_count=2)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert fake_driver.frame_path == (1,) or fake_driver.frame_path == ()
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] iframe_count=2" in output
    assert "[VISIBLE_1688] frame_scan_started" in output
    assert "[VISIBLE_1688] frame_index=1 frame_path=0" in output
    assert "[VISIBLE_1688] frame_index=2 frame_path=1" in output
    assert "[VISIBLE_1688] frame_url=https://air.1688.com/frame1.html" in output
    assert "[VISIBLE_1688] frame_input_candidates_count=1" in output
    assert "[VISIBLE_1688] composer_candidate_found=true" in output
    assert "[VISIBLE_1688] composer_candidate_frame_url=https://air.1688.com/frame1.html" in output
    assert "[VISIBLE_1688] prepared_message_length=23" in output
    assert "[VISIBLE_1688] message_inserted=true" in output
    assert "[VISIBLE_1688] composer_text_verified=true" in output
    assert "[VISIBLE_1688] send_button_candidates_count=2" in output
    assert "[VISIBLE_1688] accepted_send_button_text=Отправить" in output
    assert "[VISIBLE_1688] send_clicked=true" in output
    assert "[VISIBLE_1688] composer_cleared=true" in output
    assert "[VISIBLE_1688] result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_accepts_blank_contenteditable_in_chat_core_frame(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_input_frame_path=(0,), iframe_count=1)
    fake_driver.chat_input.text = ""
    fake_driver.chat_input.attrs["contenteditable"] = "plaintext-only"
    fake_driver.chat_input.attrs["class"] = "ww-editor message-composer"
    fake_driver.send_button.attrs["class"] = "next-btn next-small next-btn-primary send-btn"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert fake_driver.send_button.clicked is True
    assert "[VISIBLE_1688] frame_index=1 frame_path=0" in output
    assert "[VISIBLE_1688] frame_input_counts textarea=0 input=0 contenteditable=1 role_textbox=1" in output
    assert "[VISIBLE_1688] frame_input_candidate index=0 selector=div[contenteditable=\"plaintext-only\"]" in output
    assert "class=ww-editor message-composer" in output
    assert "contenteditable=plaintext-only visible=true enabled=true" in output
    assert "[VISIBLE_1688] contenteditable_candidate_found=true" in output
    assert "[VISIBLE_1688] contenteditable_candidate_selector=div[contenteditable=\"plaintext-only\"]" in output
    assert "[VISIBLE_1688] contenteditable_candidate_frame_path=0" in output
    assert "[VISIBLE_1688] input_method=frame_contenteditable_composer" in output
    assert "[VISIBLE_1688] composer_candidate_selector=div[contenteditable=\"plaintext-only\"]" in output
    assert "[VISIBLE_1688] composer_candidate_frame_url=https://air.1688.com/frame0.html" in output
    assert "[VISIBLE_1688] message_inserted=true" in output
    assert "[VISIBLE_1688] composer_text_verified=true" in output
    assert "[VISIBLE_1688] send_button_candidate_found=true" in output
    assert "[VISIBLE_1688] send_button_selector=button.send-btn" in output
    assert "[VISIBLE_1688] send_button_class=next-btn next-small next-btn-primary send-btn" in output
    assert "[VISIBLE_1688] send_clicked=true" in output
    assert "[VISIBLE_1688] result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_selects_pre_edit_composer_in_frame_zero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_input_frame_path=(0,), iframe_count=1)
    fake_driver.chat_input.tag_name = "pre"
    fake_driver.chat_input.attrs = {"contenteditable": "true", "class": "edit"}
    fake_driver.chat_input.rect = {"top": 578, "bottom": 680, "left": 292, "right": 838, "width": 546, "height": 102}
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] frame_index=1 frame_path=0" in output
    assert "[VISIBLE_1688] frame_url=https://air.1688.com/frame0.html" in output
    assert "selector=pre[contenteditable=\"true\"].edit" in output
    assert "[VISIBLE_1688] input_method=frame_contenteditable_composer" in output
    assert "[VISIBLE_1688] composer_selector=pre[contenteditable=\"true\"].edit" in output
    assert "[VISIBLE_1688] composer_text_matches_planned=true" in output
    assert "[VISIBLE_1688] result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_reports_message_insert_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(message_insert_succeeds=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "SEND_VERIFY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "CHAT_READINESS_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_input_candidates.json"
    diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "message_insert_failed"
    assert result.browser_left_open is False
    assert "[VISIBLE_1688] message_inserted=false" in output
    assert "[VISIBLE_1688] composer_text_verified=false" in output
    assert "[VISIBLE_1688] result=message_insert_failed" in output
    assert (tmp_path / "data" / "diagnostics" / "1688_input_not_found.png").exists()
    assert diagnostics["final_failure_reason"] == "message_insert_failed"
    assert diagnostics["accepted_composer_selector"] == "placeholder_nearest_editable"
    assert diagnostics["placeholder_text_detection_result"] is True
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_rejects_message_history_and_toolbar_as_composer() -> None:
    fake_driver = FakeDriver()
    message_history = FakeElement(
        fake_driver,
        tag_name="div",
        attrs={"contenteditable": "true", "class": "ww_message message-list"},
    )
    toolbar_icon = FakeElement(
        fake_driver,
        tag_name="img",
        attrs={"class": "editor-tool-item ybdd-im-picupload"},
    )
    container = FakeElement(fake_driver, tag_name="div", attrs={"class": "ww_input input-area"})
    real_pre = FakeElement(fake_driver, tag_name="pre", attrs={"contenteditable": "true", "class": "edit"})

    assert hello_module._composer_target_reject_reason(fake_driver, message_history) == "message_history_container"
    assert hello_module._composer_target_reject_reason(fake_driver, toolbar_icon) == "toolbar_or_image"
    assert hello_module._composer_target_reject_reason(fake_driver, container) == "composer_container_not_editable"
    assert hello_module._composer_target_reject_reason(fake_driver, real_pre) == ""


def test_sync_run_hello_1688_reports_message_insert_failed_when_inserted_text_differs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(inserted_text_override="different registered text")
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "SEND_VERIFY_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "message_insert_failed"
    assert fake_driver.send_button.clicked is False
    assert "[VISIBLE_1688] composer_text_after_insert=different registered text" in output
    assert "[VISIBLE_1688] composer_text_matches_planned=false" in output
    assert "[VISIBLE_1688] result=message_insert_failed" in output
    assert audit["final_result"] == "message_insert_failed"
    assert audit["inserted_text"] == "different registered text"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_fails_when_only_old_outgoing_contains_planned_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        initial_outgoing_messages=["planned Chinese message"],
        outgoing_message_text="different outgoing text",
    )
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "sent_text_mismatch"
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert fake_driver.send_button.clicked is True
    assert "[VISIBLE_1688] last_outgoing_text=different outgoing text" in output
    assert "[VISIBLE_1688] last_outgoing_matches_planned=false" in output
    assert "[VISIBLE_1688] planned_message_found_in_new_outgoing=false" in output
    assert "[VISIBLE_1688] result=sent_text_mismatch" in output
    assert audit["final_result"] == "sent_text_mismatch"
    assert audit["last_outgoing_before"] == "planned Chinese message"
    assert audit["newest_outgoing_text"] == "different outgoing text"
    assert audit["planned_message_found_in_new_outgoing"] is False
    assert audit["outgoing_count_increased"] is True
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_rejects_no_contact_visible_before_insert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_no_contact_visible=True, contact_row_matches_context=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "chat_not_ready"
    assert fake_driver.chat_input.value == ""
    assert fake_driver.send_button.clicked is False
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] no_contact_visible_before_insert=true" in output
    assert "[VISIBLE_1688] message_inserted=false" in output
    assert "[VISIBLE_1688] result=chat_not_ready" in output
    assert audit["chat_ready_before_insert"] is False
    assert audit["no_contact_visible_before_insert"] is True
    assert audit["final_result"] == "chat_not_ready"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_clicks_reconnect_once_before_insert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_reconnect_visible=True)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is True
    assert fake_driver.reconnect_click_count == 1
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] reconnect_clicked=true" in output
    assert audit["chat_ready_before_insert"] is True
    assert audit["reconnect_clicked"] is True
    assert audit["final_result"] == "sent"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_reports_send_click_ignored_when_composer_and_count_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(send_click_adds_outgoing=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "send_click_ignored"
    assert fake_driver.send_button.clicked is True
    assert fake_driver.sent_messages == []
    assert fake_driver.chat_input.value == "planned Chinese message"
    assert "[VISIBLE_1688] send_clicked=true" in output
    assert "[VISIBLE_1688] outgoing_count_before=0" in output
    assert "[VISIBLE_1688] outgoing_count_after=0" in output
    assert "[VISIBLE_1688] composer_text_after_click=planned Chinese message" in output
    assert "[VISIBLE_1688] result=send_click_ignored" in output
    assert audit["send_clicked"] is True
    assert audit["outgoing_count_before"] == 0
    assert audit["outgoing_count_after"] == 0
    assert audit["composer_text_after_click"] == "planned Chinese message"
    assert audit["final_result"] == "send_click_ignored"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_fails_when_outgoing_count_does_not_increase_after_clear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(send_click_adds_outgoing=False, send_click_clears_composer=True)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "SEND_VERIFY_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "send_click_ignored"
    assert fake_driver.sent_messages == []
    assert fake_driver.chat_input.value == ""
    assert "[VISIBLE_1688] outgoing_count_after=0" in output
    assert "[VISIBLE_1688] composer_cleared_after_send=true" in output
    assert "[VISIBLE_1688] outgoing_count_increased=false" in output
    assert "[VISIBLE_1688] result=send_click_ignored" in output
    assert audit["composer_cleared_after_send"] is True
    assert audit["outgoing_count_after"] == audit["outgoing_count_before"]
    assert audit["outgoing_count_increased"] is False
    assert audit["planned_message_found_in_new_outgoing"] is False
    assert audit["final_result"] == "send_click_ignored"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_fails_when_composer_does_not_clear_after_new_outgoing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(send_click_adds_outgoing=True, send_click_clears_composer=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "SEND_VERIFY_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "send_verify_timeout"
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert fake_driver.chat_input.value == "planned Chinese message"
    assert "[VISIBLE_1688] outgoing_count_after=1" in output
    assert "[VISIBLE_1688] composer_cleared_after_send=false" in output
    assert "[VISIBLE_1688] planned_message_found_in_new_outgoing=true" in output
    assert "[VISIBLE_1688] result=send_verify_timeout" in output
    assert audit["composer_cleared_after_send"] is False
    assert audit["outgoing_count_after"] > audit["outgoing_count_before"]
    assert audit["outgoing_count_increased"] is True
    assert audit["planned_message_found_in_new_outgoing"] is True
    assert audit["final_result"] == "send_verify_timeout"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_sent_requires_new_outgoing_count_and_matching_newest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is True
    assert result.message_sent is True
    assert "[VISIBLE_1688] outgoing_count_before=0" in output
    assert "[VISIBLE_1688] outgoing_count_after=1" in output
    assert "[VISIBLE_1688] last_outgoing_matches_planned=true" in output
    assert audit["outgoing_count_after"] > audit["outgoing_count_before"]
    assert audit["last_outgoing_after"] == "planned Chinese message"
    assert audit["last_outgoing_matches_planned"] is True
    assert audit["composer_cleared_after_send"] is True
    assert audit["send_verified_by"] == "new_outgoing_contains_planned_message"
    assert audit["normalized_planned_message"] == "planned Chinese message"
    assert audit["normalized_newest_outgoing_text"] == "planned Chinese message"
    assert audit["planned_message_found_in_new_outgoing"] is True
    assert audit["outgoing_count_increased"] is True
    assert audit["final_result"] == "sent"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_sent_when_new_outgoing_container_has_ui_noise(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    noisy_outgoing_text = (
        "Нет больше новостей account-1688 12:34 Непрочитанное "
        "planned Chinese message 开启智能找品询盘"
    )
    fake_driver = FakeDriver(outgoing_message_text=noisy_outgoing_text)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is True
    assert result.message_sent is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] send_verified=true" in output
    assert "[VISIBLE_1688] planned_message_found_in_new_outgoing=true" in output
    assert "[VISIBLE_1688] result=sent" in output
    assert audit["final_result"] == "sent"
    assert audit["newest_outgoing_text"] == noisy_outgoing_text
    assert audit["normalized_planned_message"] == "planned Chinese message"
    assert audit["normalized_newest_outgoing_text"] == noisy_outgoing_text
    assert audit["planned_message_found_in_new_outgoing"] is True
    assert audit["outgoing_count_increased"] is True
    assert audit["send_verified_by"] == "new_outgoing_contains_planned_message"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_old_previous_outgoing_does_not_count_as_sent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        send_click_adds_outgoing=False,
        initial_outgoing_messages=["planned Chinese message"],
    )
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "send_click_ignored"
    assert fake_driver.sent_messages == []
    assert "[VISIBLE_1688] outgoing_count_before=1" in output
    assert "[VISIBLE_1688] outgoing_count_after=1" in output
    assert "[VISIBLE_1688] result=send_click_ignored" in output
    assert audit["last_outgoing_before"] == "planned Chinese message"
    assert audit["last_outgoing_after"] == "planned Chinese message"
    assert audit["outgoing_count_after"] == audit["outgoing_count_before"]
    assert audit["final_result"] == "send_click_ignored"
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_reports_input_not_found(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(chat_input_available=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setattr(hello_module, "INPUT_SEARCH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "FAST_PLACEHOLDER_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "FAST_BOTTOM_EDITABLE_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "IFRAME_INPUT_SEARCH_SECONDS", 0.0)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "input_not_found"
    assert result.browser_left_open is False
    assert fake_driver.send_button.clicked is False
    assert "[VISIBLE_1688] input_found=false" in output
    assert "[VISIBLE_1688] input_method=none" in output
    assert "[VISIBLE_1688] send_button_found=false" in output
    assert "[VISIBLE_1688] result=input_not_found" in output
    assert "[VISIBLE_1688] result=automation_timeout" not in output
    assert (tmp_path / "data" / "diagnostics" / "1688_input_not_found.png").exists()
    assert (tmp_path / "data" / "diagnostics" / "1688_input_candidates.json").exists()
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_does_not_use_generic_fallback_after_fast_help_missing(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(fast_help_button_available=False)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert result.message_sent is False
    assert "[VISIBLE_1688] fast_help_button_found=false" in output
    assert "[VISIBLE_1688] generic_chat_fallback_used=false" in output
    assert "[VISIBLE_1688] chat_candidate_count=" not in output
    assert "[VISIBLE_1688] clicking_chat_candidate" not in output
    assert "[VISIBLE_1688] result=chat_button_not_found" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_rejects_price_area_help_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False)
    fake_driver.fast_help_result = {
        "method": "none",
        "supplierCardVisible": True,
        "viewportWidth": 1200,
        "viewportHeight": 900,
        "supplierRegionTextSample": "РџРѕРґРїРёСЃР°РЅ РџРѕРјРѕС‰СЊ Р’СЃРµ С‚РѕРІР°СЂС‹",
        "candidates": [
            {
                "text": "ВҐ 42 .00 ВҐ 48 .00 ВҐ42.00ВҐ48.00 price-comp",
                "ariaLabel": "",
                "title": "",
                "tag": "div",
                "className": "price-comp",
                "href": "",
                "x": 880,
                "y": 123,
                "w": 183,
                "h": 32,
                "accepted": False,
                "rejectReason": "price_area",
            }
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "HELP_BUTTON_FAST_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_chat_button_candidates.json"
    screenshot_path = tmp_path / "data" / "diagnostics" / "1688_chat_button_not_found.png"
    diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))

    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert fake_driver.chat_button.clicked is False
    assert screenshot_path.exists()
    assert fake_driver.screenshots == [str(screenshot_path)]
    assert diagnostics["candidates"][0]["text"].endswith("price-comp")
    assert "aria-label" in diagnostics["candidates"][0]
    assert "tag_name" in diagnostics["candidates"][0]
    assert diagnostics["candidates"][0]["bounding_box"] == {"x": 880, "y": 123, "width": 183, "height": 32}
    assert diagnostics["candidates"][0]["visible"] is True
    assert "surrounding_parent_text" in diagnostics["candidates"][0]
    assert diagnostics["candidates"][0]["inside_seller_card_area"] is False
    assert "viewport_width" in diagnostics["candidates"][0]
    assert "viewport_height" in diagnostics["candidates"][0]
    assert "distance_from_right_edge" in diagnostics["candidates"][0]
    assert diagnostics["candidates"][0]["is_floating_toolbar_candidate"] is False
    assert diagnostics["candidates"][0]["accepted"] is False
    assert diagnostics["candidates"][0]["rejectReason"] == "price_area"
    assert "[VISIBLE_1688] viewport_width=800 viewport_height=900" in output
    assert "[VISIBLE_1688] supplier_region_text_sample=" in output
    assert "help_button_candidate text=ВҐ 42 .00 ВҐ 48 .00" in output
    assert "accepted=false reason=price_area" in output
    assert "[VISIBLE_1688] seller_card_detected=true" in output
    assert "[VISIBLE_1688] chat_button_candidates_count=1" in output
    assert "[VISIBLE_1688] rejected_candidate_reason=price_area" in output
    assert "[VISIBLE_1688] help_button_method=none" in output
    assert "[VISIBLE_1688] help_button_clicked=false" in output
    assert "[VISIBLE_1688] result=chat_button_not_found" in output


def test_fast_supplier_help_floating_label_ignores_class_suffixed_text() -> None:
    script = hello_module._FAST_SUPPLIER_HELP_BUTTON_SCRIPT

    assert 'const semanticLabel = `${visibleLabelOf(el)} ${aria || ""} ${title || ""}`;' in script
    assert "hasExactOrStrongFloatingCustomerServiceText(semanticLabel)" in script
    assert "hasExactOrStrongFloatingCustomerServiceText(label)" not in script
    assert (
        'const combined = `${text || ""} ${aria || ""} ${title || ""} '
        '${className || ""} ${id || ""} ${href || ""}`.toLocaleLowerCase();'
    ) in script
    assert "forceRightFloatingCustomerService" in script
    assert 'method: "right_floating_customer_service"' in script
    assert "rect.left < viewportWidth - 190" in script
    assert "targetAtPoint" not in script
    assert "sellerCardRowSiblings" not in script
    assert "isSupplierCardCustomerServiceCandidate" in script
    assert "if (!sellerCardCustomerService && rejectClassIdRe.test" in script
    assert "score += 700" in script
    for marker in (
        r"\u5ba2\u670d",
        r"\u8054\u7cfb\u4f9b\u5e94\u5546",
        r"\u8054\u7cfb\u5356\u5bb6",
        r"\u8054\u7cfb\u5ba2\u670d",
        r"\u8054\u7cfb\u5546\u5bb6",
        r"\u65fa\u65fa",
        r"\u7acb\u5373\u8054\u7cfb",
        r"\u548c\u6211\u8054\u7cfb",
        r"\u54a8\u8be2",
        r"\u043e\u0431\u0441\u043b\u0443\u0436\u0438\u0432\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u0435\u043d\u0442\u043e\u0432",
        r"\u043f\u043e\u043c\u043e\u0449\u044c",
        "customer service",
        "contact",
        "aibuy",
        "stock",
        "quantity",
        "shipping",
        "freight",
        "delivery",
        "follow-shop",
        r"\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c",
        r"\u6536\u85cf",
        "favorite",
    ):
        assert marker in script


_FAST_HELP_SCRIPT_NODE_HARNESS = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const specs = payload.elements;

class FakeElement {
  constructor(spec) {
    this.id = spec.id;
    this.tagName = String(spec.tag || "div").toUpperCase();
    this.ownText = String(spec.text || "");
    this.attrs = Object.assign({}, spec.attrs || {});
    this.rect = Object.assign({}, spec.rect);
    this.clickable = Boolean(spec.clickable);
    this.parentElement = null;
    this.children = [];
    this.onclick = this.clickable ? function () {} : null;
  }
  get innerText() {
    return [this.ownText, ...this.children.map((child) => child.innerText)].filter(Boolean).join(" ");
  }
  get textContent() { return this.innerText; }
  get childNodes() {
    const directText = this.ownText ? [{nodeType: 3, nodeValue: this.ownText}] : [];
    return [...directText, ...this.children];
  }
  get outerHTML() {
    const attrs = Object.entries(this.attrs)
      .map(([name, value]) => ` ${name}="${String(value)}"`)
      .join("");
    return `<${this.tagName.toLowerCase()}${attrs}>${this.innerText}</${this.tagName.toLowerCase()}>`;
  }
  get attributes() {
    return Object.entries(this.attrs).map(([name, value]) => ({name, value: String(value)}));
  }
  get previousElementSibling() {
    if (!this.parentElement) return null;
    const index = this.parentElement.children.indexOf(this);
    return index > 0 ? this.parentElement.children[index - 1] : null;
  }
  get nextElementSibling() {
    if (!this.parentElement) return null;
    const index = this.parentElement.children.indexOf(this);
    return index >= 0 && index + 1 < this.parentElement.children.length
      ? this.parentElement.children[index + 1]
      : null;
  }
  getAttribute(name) {
    if (name === "id") return this.id;
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : "";
  }
  getBoundingClientRect() { return Object.assign({}, this.rect); }
  querySelectorAll(selector) {
    if (selector !== "*") return descendants(this);
    return descendants(this);
  }
  contains(other) {
    for (let node = other; node; node = node.parentElement) {
      if (node === this) return true;
    }
    return false;
  }
}

function descendants(root) {
  const found = [];
  const visit = (node) => {
    for (const child of node.children) {
      found.push(child);
      visit(child);
    }
  };
  visit(root);
  return found;
}

const elements = specs.map((spec) => new FakeElement(spec));
const byId = new Map(elements.map((element) => [element.id, element]));
for (const spec of specs) {
  if (!spec.parent) continue;
  const element = byId.get(spec.id);
  const parent = byId.get(spec.parent);
  element.parentElement = parent;
  parent.children.push(element);
}

const body = {
  querySelectorAll: () => elements,
  contains: () => true,
};
const directTextNodes = elements
  .filter((element) => element.ownText)
  .map((element) => ({nodeValue: element.ownText, parentElement: element}));

global.NodeFilter = {SHOW_TEXT: 4};
global.window = {
  innerWidth: payload.viewportWidth || 1904,
  innerHeight: payload.viewportHeight || 985,
  scrollTo: () => {},
  getComputedStyle: (element) => ({
    display: "block",
    visibility: "visible",
    opacity: "1",
    cursor: element.clickable ? "pointer" : "default",
  }),
};
global.document = {
  body,
  documentElement: {clientWidth: window.innerWidth, clientHeight: window.innerHeight},
  querySelectorAll: () => elements,
  elementsFromPoint: (x, y) => elements
    .filter((element) => {
      const rect = element.rect;
      return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
    })
    .sort((a, b) => descendants(b).length - descendants(a).length),
  createTreeWalker: () => {
    let index = -1;
    return {
      currentNode: null,
      nextNode() {
        index += 1;
        if (index >= directTextNodes.length) return false;
        this.currentNode = directTextNodes[index];
        return true;
      },
    };
  },
};

const result = new Function(payload.script)(Boolean(payload.forceRightFloatingCustomerService));
process.stdout.write(JSON.stringify({
  method: result.method || "none",
  text: result.text || "",
  selectedElementId: result.element ? result.element.id : "",
  selectedSource: result.selectedSource || "",
  selectionFailureReason: result.selectionFailureReason || "",
  sellerCardRow: result.sellerCardRow || {},
  candidates: result.candidates || [],
}));
"""


def _rect(left: int, top: int, width: int, height: int) -> dict[str, int]:
    return {
        "left": left,
        "right": left + width,
        "top": top,
        "bottom": top + height,
        "width": width,
        "height": height,
    }


def _supplier_card_extractor_result(
    elements: list[dict[str, object]],
    *,
    force_right_floating: bool = False,
) -> dict[str, object]:
    completed = subprocess.run(
        ["node", "-e", _FAST_HELP_SCRIPT_NODE_HARNESS],
        input=json.dumps(
            {
                "script": hello_module._FAST_SUPPLIER_HELP_BUTTON_SCRIPT,
                "elements": elements,
                "viewportWidth": 1904,
                "viewportHeight": 985,
                "forceRightFloatingCustomerService": force_right_floating,
            },
            ensure_ascii=False,
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    return json.loads(completed.stdout)


def _seller_card_row_elements(*, help_child: bool = False, child_clickable: bool = False) -> list[dict[str, object]]:
    elements: list[dict[str, object]] = [
        {"id": "row", "tag": "div", "rect": _rect(90, 90, 250, 50)},
        {
            "id": "follow",
            "parent": "row",
            "tag": "a",
            "text": "\u5173\u6ce8",
            "attrs": {"class": "action-link follow-shop"},
            "rect": _rect(100, 100, 70, 30),
            "clickable": True,
        },
        {
            "id": "seller-help",
            "parent": "row",
            "tag": "a",
            "text": "" if help_child else "\u5ba2\u670d",
            "attrs": {"class": "action-link customer-service", "data-action": "contact-supplier"},
            "rect": _rect(180, 100, 70, 30),
            "clickable": True,
        },
        {
            "id": "products",
            "parent": "row",
            "tag": "a",
            "text": "\u5546\u54c1",
            "attrs": {"class": "action-link products"},
            "rect": _rect(260, 100, 70, 30),
            "clickable": True,
        },
        {
            "id": "floating-help",
            "tag": "a",
            "text": "\u5ba2\u670d",
            "attrs": {"class": "action-item"},
            "rect": _rect(1854, 316, 50, 38),
            "clickable": True,
        },
    ]
    if help_child:
        elements.append(
            {
                "id": "seller-help-label",
                "parent": "seller-help",
                "tag": "span",
                "text": "\u5ba2\u670d",
                "attrs": {"class": "label"},
                "rect": _rect(190, 105, 50, 20),
                "clickable": child_clickable,
            }
        )
    return elements


@pytest.fixture
def vps_20260713_seller_card_elements() -> list[dict[str, object]]:
    """DOM-shaped fixture copied from the July 13 task-5 VPS candidate diagnostics."""
    return [
        {
            "id": "real-winport-title-row",
            "tag": "div",
            "attrs": {"class": "winport-title v-flex"},
            "rect": _rect(279, 100, 556, 30),
        },
        {
            "id": "real-shop-name",
            "parent": "real-winport-title-row",
            "tag": "a",
            "text": "广州糖吉服装批发商行",
            "attrs": {"class": "shop-company-name v-flex"},
            "rect": _rect(279, 101, 203, 28),
            "clickable": True,
        },
        {
            "id": "real-follow",
            "parent": "real-winport-title-row",
            "tag": "a",
            "text": "关注",
            "attrs": {"class": "action-link follow-shop"},
            "rect": _rect(482, 100, 109, 30),
            "clickable": True,
        },
        {
            "id": "real-seller-help",
            "parent": "real-winport-title-row",
            "tag": "a",
            "text": "",
            "attrs": {"class": "action-link customer-service"},
            "rect": _rect(601, 100, 104, 30),
            "clickable": True,
        },
        {
            "id": "real-seller-help-label",
            "parent": "real-seller-help",
            "tag": "od-text",
            "text": "客服",
            "rect": _rect(634, 104, 58, 22),
        },
        {
            "id": "real-products",
            "parent": "real-winport-title-row",
            "tag": "a",
            "text": "商品",
            "attrs": {
                "class": "action-link",
                "href": "https://shop87t3g917301t9.1688.com/page/offerlist.htm?offerId=994710929378",
            },
            "rect": _rect(714, 100, 121, 30),
            "clickable": True,
        },
        {
            "id": "real-floating-help",
            "tag": "a",
            "text": "客服",
            "attrs": {"class": "action-item"},
            "rect": _rect(1854, 316, 50, 38),
            "clickable": True,
        },
    ]


def test_supplier_card_row_selects_middle_customer_service_before_floating() -> None:
    elements = _seller_card_row_elements()
    result = _supplier_card_extractor_result(elements)

    assert result["selectedElementId"] == "seller-help"
    assert result["method"] == "seller_card_row"
    assert result["selectedSource"] == "seller_card_row"
    assert result["selectedElementId"] != "floating-help"

    forced_floating = _supplier_card_extractor_result(elements, force_right_floating=True)
    assert forced_floating["method"] == "none"
    assert forced_floating["selectedElementId"] == ""
    assert forced_floating["sellerCardRow"]["detected"] is True


def test_vps_20260713_real_seller_card_row_selects_x601_and_records_structure(
    vps_20260713_seller_card_elements: list[dict[str, object]],
) -> None:
    result = _supplier_card_extractor_result(vps_20260713_seller_card_elements)

    assert result["selectedElementId"] == "real-seller-help"
    assert result["method"] == "seller_card_row"
    row = result["sellerCardRow"]
    assert row["detected"] is True
    assert row["resolution"] == "accepted_semantic_middle_control"
    assert "winport-title v-flex" in row["commonAncestor"]["outerHTML"]
    assert len(row["directChildren"]) == 4
    follow = next(item for item in row["directChildren"] if item["reason"] == "follow_anchor")
    products = next(item for item in row["directChildren"] if item["reason"] == "all_products_anchor")
    assert follow["rect"]["x"] == 482
    assert products["rect"]["x"] == 714
    assert row["anchors"] == {
        "follow": follow["elementKey"],
        "allProducts": products["elementKey"],
    }
    middle = next(
        item
        for item in row["directChildren"]
        if item["attributes"].get("class") == "action-link customer-service"
    )
    assert middle["directText"] == ""
    assert middle["innerText"] == "客服"
    assert middle["textContent"] == "客服"
    assert middle["descendantText"] == "客服"
    assert {key: middle["rect"][key] for key in ("left", "top", "width", "height")} == {
        "left": 601,
        "top": 100,
        "width": 104,
        "height": 30,
    }
    assert middle["clickable"] is True
    assert middle["accepted"] is True
    assert middle["reason"] == "accepted_semantic_middle_control"


def test_supplier_card_child_span_customer_service_is_accepted() -> None:
    result = _supplier_card_extractor_result(
        _seller_card_row_elements(help_child=True, child_clickable=True)
    )

    assert result["selectedElementId"] == "seller-help"
    assert result["method"] == "seller_card_row"
    assert "\u5ba2\u670d" in result["text"]
    assert any(
        "\u5ba2\u670d" in descendant["evidence"]
        for descendant in result["sellerCardRow"]["betweenAnchorDescendants"]
    )


def test_supplier_card_clickable_parent_without_direct_text_accepts_child_customer_service() -> None:
    result = _supplier_card_extractor_result(
        _seller_card_row_elements(help_child=True, child_clickable=False)
    )

    assert result["selectedElementId"] == "seller-help"
    assert result["method"] == "seller_card_row"
    assert result["selectedSource"] == "seller_card_row"


def test_seller_card_row_without_resolved_middle_does_not_fall_back_to_floating() -> None:
    elements = [
        element
        for element in _seller_card_row_elements()
        if element["id"] != "seller-help"
    ]
    result = _supplier_card_extractor_result(elements)

    assert result["selectedElementId"] == ""
    assert result["method"] == "none"
    assert result["selectionFailureReason"] == "seller_card_middle_control_unresolved"
    assert result["sellerCardRow"]["detected"] is True


def test_floating_customer_service_remains_fallback_when_no_seller_card_row_exists() -> None:
    elements = [
        element
        for element in _seller_card_row_elements()
        if element["id"] == "floating-help"
    ]
    result = _supplier_card_extractor_result(elements)

    assert result["selectedElementId"] == "floating-help"
    assert result["method"] == "floating_customer_service"
    assert result["selectedSource"] == "floating_fallback"


def test_svg_icon_accessible_label_selects_clickable_parent() -> None:
    elements = _seller_card_row_elements()
    middle = next(element for element in elements if element["id"] == "seller-help")
    middle["text"] = ""
    middle["attrs"] = {"class": "action-link middle-control"}
    elements.append(
        {
            "id": "seller-help-icon",
            "parent": "seller-help",
            "tag": "svg",
            "text": "",
            "attrs": {"aria-label": "customer service", "class": "service-icon"},
            "rect": _rect(200, 105, 24, 20),
        }
    )
    result = _supplier_card_extractor_result(elements)

    assert result["selectedElementId"] == "seller-help"
    assert result["sellerCardRow"]["resolution"] == "accepted_semantic_middle_control"
    svg = next(
        item
        for item in result["sellerCardRow"]["betweenAnchorDescendants"]
        if item["tag"] == "svg"
    )
    assert svg["directText"] == ""
    assert svg["attributes"]["aria-label"] == "customer service"
    assert "customer service" in svg["evidence"]
    selected = next(
        item for item in result["sellerCardRow"]["directChildren"] if item["accepted"]
    )
    assert svg["clickableTargetKey"] == selected["elementKey"]


def test_click_help_blocks_floating_when_seller_card_middle_is_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_driver = FakeDriver()
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "floating_customer_service",
        "text": "客服 action-item",
        "rect": fake_driver.chat_button.rect,
        "supplierCardVisible": True,
        "selectionFailureReason": "seller_card_middle_control_unresolved",
        "sellerCardRow": {
            "detected": True,
            "resolution": "",
            "failureReason": "seller_card_middle_control_unresolved",
            "commonAncestor": {"outerHTML": '<div class="winport-title v-flex"></div>'},
            "anchors": {"follow": "a:482:100:109:30", "allProducts": "a:714:100:121:30"},
            "directChildren": [],
            "betweenAnchorDescendants": [],
        },
        "candidates": [],
        "noRetry": True,
    }
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module.click_supplier_help_button_fast(
        fake_driver,
        visible_debug=False,
        timeout_seconds=0.01,
    )

    assert result.found is False
    assert result.clicked is False
    assert result.failure_reason == "seller_card_middle_control_unresolved"
    assert fake_driver.chat_button.clicked is False
    diagnostics = json.loads(
        (tmp_path / "data" / "diagnostics" / "1688_chat_button_candidates.json").read_text(
            encoding="utf-8"
        )
    )
    assert diagnostics["failure_reason"] == "seller_card_middle_control_unresolved"
    assert diagnostics["seller_card_row"]["detected"] is True


@pytest.mark.parametrize("rejected_id", ["follow", "products"])
def test_supplier_card_follow_and_products_are_never_selected(rejected_id: str) -> None:
    result = _supplier_card_extractor_result(_seller_card_row_elements())

    assert result["selectedElementId"] != rejected_id
    assert result["selectedElementId"] == "seller-help"
    rejected = [candidate for candidate in result["candidates"] if candidate["text"].endswith(rejected_id)]
    assert rejected
    assert all(candidate["accepted"] is False for candidate in rejected)


def test_sync_run_hello_1688_failed_click_returns_chat_open_failed_for_needs_review_and_writes_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_driver = FakeDriver()
    fake_driver.chat_button.opens_chat = False
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "exact_dom",
        "text": "\\u5ba2\\u670d",
        "role": "button",
        "rect": fake_driver.chat_button.rect,
        "score": 980,
        "clickX": 657,
        "clickY": 139,
        "supplierCardVisible": True,
        "candidates": [
            {
                "text": "\\u5ba2\\u670d",
                "role": "button",
                "href": "",
                "x": fake_driver.chat_button.rect["left"],
                "y": fake_driver.chat_button.rect["top"],
                "w": fake_driver.chat_button.rect["width"],
                "h": fake_driver.chat_button.rect["height"],
                "score": 980,
                "accepted": True,
                "reason": "accepted",
            }
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "_should_attempt_1688_web_version_coordinate_fallback", lambda *args, **kwargs: False)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    diagnostics_dir = tmp_path / "data" / "diagnostics"
    diagnostics = json.loads((diagnostics_dir / "1688_chat_button_candidates.json").read_text(encoding="utf-8"))
    audit = json.loads((diagnostics_dir / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert result.message_sent is False
    assert fake_driver.chat_button.clicked is True
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert (diagnostics_dir / "1688_chat_button_not_found.png").exists()
    assert diagnostics["failure_reason"] == "chat_open_failed"
    assert diagnostics["click_method"] == "seller_card"
    assert diagnostics["selected_candidate"]["score"] == 980
    assert diagnostics["candidates"][0]["role"] == "button"
    assert diagnostics["window_handles_after_click"] == ["main"]
    assert audit["final_result"] == "chat_open_failed"


def _right_floating_action_item_candidate(
    text: str,
    *,
    accepted: bool,
    reason: str,
    is_floating_toolbar_candidate: bool = False,
    class_name: str = "action-item",
    x: int = 1839,
    y: int = 313,
    w: int = 50,
    h: int = 38,
    viewport_width: int = 1904,
    viewport_height: int = 985,
) -> dict[str, object]:
    return {
        "text": f"{text} action-item",
        "ariaLabel": "",
        "title": "",
        "tag": "a",
        "className": class_name,
        "href": "",
        "x": x,
        "y": y,
        "w": w,
        "h": h,
        "viewportWidth": viewport_width,
        "viewportHeight": viewport_height,
        "distanceFromRightEdge": viewport_width - (x + w),
        "isFloatingToolbarCandidate": is_floating_toolbar_candidate,
        "accepted": accepted,
        "reason": reason,
        "rejectReason": "" if accepted else reason,
    }


def _selected_rect_from_element(element: FakeElement) -> dict[str, float]:
    return {
        "x": element.rect["left"],
        "y": element.rect["top"],
        "width": element.rect["width"],
        "height": element.rect["height"],
    }


def _fast_help_result_for_element(
    element: FakeElement,
    *,
    method: str,
    text: str,
    candidates: list[dict[str, object]],
    supplier_card_visible: bool = True,
) -> dict[str, object]:
    return {
        "element": element,
        "method": method,
        "text": text,
        "rect": _selected_rect_from_element(element),
        "score": 300,
        "clickX": element.rect["left"] + element.rect["width"] / 2,
        "clickY": element.rect["top"] + element.rect["height"] / 2,
        "supplierCardVisible": supplier_card_visible,
        "viewportWidth": 1904,
        "viewportHeight": 985,
        "supplierRegionTextSample": "",
        "candidates": candidates,
    }


def _empty_fast_help_result_with_candidate(candidate: dict[str, object]) -> dict[str, object]:
    return {
        "method": "none",
        "supplierCardVisible": True,
        "viewportWidth": 1904,
        "viewportHeight": 985,
        "supplierRegionTextSample": "",
        "candidates": [candidate],
        "noRetry": True,
    }


def _seller_card_customer_service_result(
    element: FakeElement,
    *,
    row_resolved: bool = False,
) -> dict[str, object]:
    result = _fast_help_result_for_element(
        element,
        method="exact_dom",
        text="\u5ba2\u670d action-link customer-service",
        candidates=[
            {
                "text": "\u5ba2\u670d action-link customer-service",
                "ariaLabel": "",
                "title": "",
                "tag": "a",
                "className": "action-link customer-service",
                "href": "",
                "x": element.rect["left"],
                "y": element.rect["top"],
                "w": element.rect["width"],
                "h": element.rect["height"],
                "viewportWidth": 1904,
                "viewportHeight": 985,
                "accepted": True,
                "reason": "accepted",
            }
        ],
    )
    if row_resolved:
        result["sellerCardRow"] = {
            "detected": True,
            "resolution": "accepted_semantic_middle_control",
            "failureReason": "",
            "commonAncestor": {"outerHTML": '<div class="winport-title v-flex"></div>'},
            "anchors": {"follow": "a:482:100:109:30", "allProducts": "a:714:100:121:30"},
            "directChildren": [],
            "betweenAnchorDescendants": [],
        }
    return result


def _right_floating_fast_help_result(element: FakeElement, label: str = "\u5ba2\u670d") -> dict[str, object]:
    return _fast_help_result_for_element(
        element,
        method="right_floating_customer_service",
        text=f"{label} action-item",
        candidates=[
            _right_floating_action_item_candidate(
                label,
                accepted=True,
                reason="accepted_floating_customer_service",
                is_floating_toolbar_candidate=True,
                class_name=element.attrs.get("class", "action-item"),
                x=int(element.rect["left"]),
                y=int(element.rect["top"]),
                w=int(element.rect["width"]),
                h=int(element.rect["height"]),
            )
        ],
    )


def test_sync_run_hello_1688_retries_right_floating_after_seller_card_click_does_not_open_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False)
    seller_button = fake_driver.chat_button
    seller_button.opens_chat = False
    seller_button.text = "\u5ba2\u670d"
    seller_button.tag_name = "a"
    seller_button.attrs = {"class": "action-link customer-service"}
    seller_button.rect = {"top": 120, "bottom": 158, "left": 610, "right": 704, "width": 94, "height": 38}
    right_button = FakeElement(
        fake_driver,
        opens_chat=True,
        text="\u5ba2\u670d",
        tag_name="a",
        attrs={"class": "action-item"},
        rect={"top": 313, "bottom": 351, "left": 1839, "right": 1889, "width": 50, "height": 38},
    )
    fake_driver.fast_help_results = [
        _seller_card_customer_service_result(seller_button),
        _right_floating_fast_help_result(right_button),
    ]
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "_should_attempt_1688_web_version_coordinate_fallback", lambda *args, **kwargs: False)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    expected_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=1007911507745"
    assert result.success is True
    assert result.message_sent is True
    assert result.supplier_chat_url == expected_chat_url
    assert seller_button.clicked is True
    assert right_button.clicked is True
    assert output.index("accepted_chat_button_method=seller_card") < output.index(
        "accepted_chat_button_method=right_floating_customer_service"
    )
    assert "[VISIBLE_1688] seller_card_click_opened_chat=false" in output
    assert "[VISIBLE_1688] right_floating_retry_attempted=true" in output
    assert "[VISIBLE_1688] right_floating_retry_clicked=true" in output
    assert "[VISIBLE_1688] accepted_chat_button_text=\u5ba2\u670d action-item" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=right_floating_customer_service" in output
    assert "[VISIBLE_1688] chat_open_method=right_floating_customer_service" in output
    assert "[VISIBLE_1688] final_result=sent" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_confirmed_seller_card_row_failure_does_not_retry_right_floating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False)
    seller_button = fake_driver.chat_button
    seller_button.opens_chat = False
    seller_button.text = "客服"
    seller_button.tag_name = "a"
    seller_button.attrs = {"class": "action-link customer-service"}
    right_button = FakeElement(
        fake_driver,
        opens_chat=True,
        text="客服",
        tag_name="a",
        attrs={"class": "action-item"},
        rect={"top": 316, "bottom": 354, "left": 1854, "right": 1904, "width": 50, "height": 38},
    )
    fake_driver.fast_help_results = [
        _seller_card_customer_service_result(seller_button, row_resolved=True),
        _right_floating_fast_help_result(right_button),
    ]
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        hello_module,
        "_should_attempt_1688_web_version_coordinate_fallback",
        lambda *args, **kwargs: False,
    )

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/994710929378.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "chat_open_failed"
    assert result.message_sent is False
    assert seller_button.clicked is True
    assert right_button.clicked is False
    assert "[VISIBLE_1688] right_floating_retry_attempted=false" in output
    assert "[VISIBLE_1688] seller_card_row_click_failed_no_floating_retry=true" in output
    diagnostics = json.loads(
        (tmp_path / "data" / "diagnostics" / "1688_chat_button_candidates.json").read_text(
            encoding="utf-8"
        )
    )
    assert diagnostics["click_method"] == "seller_card"
    assert len(diagnostics["attempts"]) == 1
    assert diagnostics["attempts"][0]["right_floating_only"] is False
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


@pytest.mark.parametrize(
    "label",
    [
        "\u043e\u0431\u0441\u043b\u0443\u0436\u0438\u0432\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u0435\u043d\u0442\u043e\u0432",
        "\u043f\u043e\u043c\u043e\u0449\u044c",
    ],
)
def test_sync_run_hello_1688_accepts_translated_right_floating_customer_service_only_near_edge(
    label: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False)
    fake_driver.chat_button.opens_chat = False
    right_button = FakeElement(
        fake_driver,
        opens_chat=True,
        text=label,
        tag_name="a",
        attrs={"class": "action-item"},
        rect={"top": 313, "bottom": 351, "left": 1839, "right": 1889, "width": 50, "height": 38},
    )
    fake_driver.fast_help_results = [
        _seller_card_customer_service_result(fake_driver.chat_button),
        _right_floating_fast_help_result(right_button, label),
    ]
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_TAB_DISCOVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hello_module, "_should_attempt_1688_web_version_coordinate_fallback", lambda *args, **kwargs: False)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert right_button.clicked is True
    assert "[VISIBLE_1688] right_floating_retry_attempted=true" in output
    assert "[VISIBLE_1688] right_floating_retry_clicked=true" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=right_floating_customer_service" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    far_driver = FakeDriver(chat_button_available=False)
    far_driver.chat_button.opens_chat = False
    far_driver.fast_help_results = [
        _seller_card_customer_service_result(far_driver.chat_button),
        _empty_fast_help_result_with_candidate(
            _right_floating_action_item_candidate(
                label,
                accepted=False,
                reason="outside_right_edge",
                x=1200,
                viewport_width=1904,
            )
        ),
    ]
    _patch_fake_selenium(monkeypatch, far_driver)

    far_result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / f"profile-{len(label)}"),
        "planned Chinese message",
        True,
    )

    far_output = capsys.readouterr().out
    assert far_result.success is False
    assert far_result.error == "chat_open_failed"
    assert "[VISIBLE_1688] right_floating_retry_attempted=true" in far_output
    assert "[VISIBLE_1688] right_floating_retry_clicked=false" in far_output
    assert "accepted=false reason=outside_right_edge" in far_output
    assert "[VISIBLE_1688] accepted_chat_button_method=right_floating_customer_service" not in far_output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_accepts_right_floating_customer_service_action_item(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    fake_driver.chat_button.text = "\u5ba2\u670d"
    fake_driver.chat_button.tag_name = "a"
    fake_driver.chat_button.attrs = {"class": "action-item"}
    fake_driver.chat_button.rect = {"top": 313, "bottom": 351, "left": 1839, "right": 1889, "width": 50, "height": 38}
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "floating_customer_service",
        "text": "\u5ba2\u670d action-item",
        "rect": {"x": 1839, "y": 313, "width": 50, "height": 38},
        "score": 300,
        "clickX": 1864,
        "clickY": 332,
        "supplierCardVisible": True,
        "viewportWidth": 1904,
        "viewportHeight": 985,
        "supplierRegionTextSample": "",
        "candidates": [
            _right_floating_action_item_candidate(
                "\u5ba2\u670d",
                accepted=True,
                reason="accepted_floating_customer_service",
                is_floating_toolbar_candidate=True,
            )
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_OPEN_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        False,
    )

    output = capsys.readouterr().out
    expected_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=1007911507745"
    assert result.success is True
    assert result.error is None
    assert result.message_sent is False
    assert result.supplier_chat_url == expected_chat_url
    assert fake_driver.chat_button.clicked is True
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert "[VISIBLE_1688] seller_card_detected=true" in output
    assert "[VISIBLE_1688] seller_card_contact_found=false" in output
    assert "[VISIBLE_1688] floating_customer_service_candidate_found=true" in output
    assert "[VISIBLE_1688] accepted_chat_button_text=\u5ba2\u670d action-item" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=floating_customer_service" in output
    assert "[VISIBLE_1688] chat_click_result=clicked" in output
    assert "[VISIBLE_1688] final_result=chat_opened" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


@pytest.mark.parametrize(
    "blocked_text",
    [
        "APP",
        "\u66f4\u591a",
        "\u9876\u90e8",
        "AIBUY",
        "buy",
        "cart",
        "order",
        "price",
        "stock",
        "quantity",
        "shipping",
        "freight",
        "delivery",
    ],
)
def test_sync_run_hello_1688_rejects_blocked_right_floating_action_items(
    blocked_text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False)
    fake_driver.fast_help_result = {
        "method": "none",
        "supplierCardVisible": True,
        "viewportWidth": 1904,
        "viewportHeight": 985,
        "supplierRegionTextSample": "",
        "candidates": [
            _right_floating_action_item_candidate(
                blocked_text,
                accepted=False,
                reason="price_area",
            )
        ],
        "noRetry": True,
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "HELP_BUTTON_FAST_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_chat_button_candidates.json"
    diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))

    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert fake_driver.chat_button.clicked is False
    assert diagnostics["candidates"][0]["text"] == f"{blocked_text} action-item"
    assert diagnostics["candidates"][0]["accepted"] is False
    assert diagnostics["candidates"][0]["rejectReason"] == "price_area"
    assert diagnostics["candidates"][0]["is_floating_toolbar_candidate"] is False
    assert f"help_button_candidate text={blocked_text} action-item" in output
    assert "accepted=false reason=price_area" in output
    assert "[VISIBLE_1688] floating_customer_service_candidate_found=false" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=none" in output
    assert "[VISIBLE_1688] chat_click_result=chat_button_not_found" in output
    assert "[VISIBLE_1688] result=chat_button_not_found" in output


@pytest.mark.parametrize(
    ("selected_text", "element_class", "candidate_text", "candidate_class"),
    [
        ("\u0421\u043b\u0435\u0434\u0443\u0439\u0442\u0435 action-link follow-shop", "action-item", "\u0421\u043b\u0435\u0434\u0443\u0439\u0442\u0435 action-link follow-shop", "action-item"),
        ("\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c action-link", "action-item", "\u041f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c action-link", "action-item"),
        ("\u5173\u6ce8 action-link follow-shop", "action-item", "\u5173\u6ce8 action-link follow-shop", "action-item"),
        ("\u6536\u85cf action-link", "action-item", "\u6536\u85cf action-link", "action-item"),
        ("favorite action-link", "action-item", "favorite action-link", "action-item"),
        ("Customer service", "action-item follow-shop", "Customer service action-item", "action-item follow-shop"),
    ],
)
def test_sync_run_hello_1688_rejects_follow_subscribe_favorite_action_candidates(
    selected_text: str,
    element_class: str,
    candidate_text: str,
    candidate_class: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    fake_driver.chat_button.text = selected_text
    fake_driver.chat_button.tag_name = "a"
    fake_driver.chat_button.attrs = {"class": element_class}
    fake_driver.chat_button.rect = {"top": 313, "bottom": 351, "left": 1839, "right": 1889, "width": 50, "height": 38}
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "floating_customer_service",
        "text": selected_text,
        "rect": {"x": 1839, "y": 313, "width": 50, "height": 38},
        "score": 300,
        "clickX": 1864,
        "clickY": 332,
        "supplierCardVisible": True,
        "viewportWidth": 1904,
        "viewportHeight": 985,
        "supplierRegionTextSample": "",
        "candidates": [
            {
                "text": candidate_text,
                "ariaLabel": "",
                "title": "",
                "tag": "a",
                "className": candidate_class,
                "href": "",
                "x": 1839,
                "y": 313,
                "w": 50,
                "h": 38,
                "viewportWidth": 1904,
                "viewportHeight": 985,
                "distanceFromRightEdge": 15,
                "isFloatingToolbarCandidate": True,
                "accepted": True,
                "reason": "accepted_floating_customer_service",
            }
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/1007911507745.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_chat_button_candidates.json"
    diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))

    assert result.success is False
    assert result.error == "chat_button_not_found"
    assert fake_driver.chat_button.clicked is False
    assert diagnostics["candidates"][0]["accepted"] is False
    assert diagnostics["candidates"][0]["rejectReason"] == "follow_candidate"
    assert "[VISIBLE_1688] follow_candidate_rejected=true" in output
    assert "accepted=false reason=follow_candidate" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=none" in output
    assert "[VISIBLE_1688] help_button_clicked=false" in output
    assert "[VISIBLE_1688] result=chat_button_not_found" in output


def test_sync_run_hello_1688_uses_floating_customer_service_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    fake_driver.chat_button.text = "е®ўжњЌ"
    fake_driver.chat_button.attrs = {"class": "action-item"}
    fake_driver.chat_button.rect = {"top": 313, "bottom": 351, "left": 1839, "right": 1889, "width": 50, "height": 38}
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "floating_customer_service",
        "text": "е®ўжњЌ",
        "rect": {"x": 1839, "y": 313, "width": 50, "height": 38},
        "score": 300,
        "clickX": 1864,
        "clickY": 332,
        "supplierCardVisible": False,
        "viewportWidth": 1920,
        "viewportHeight": 900,
        "supplierRegionTextSample": "",
        "candidates": [
            {
                "text": "е®ўжњЌ",
                "ariaLabel": "",
                "title": "",
                "tag": "div",
                "className": "action-item",
                "href": "",
                "x": 1839,
                "y": 313,
                "w": 50,
                "h": 38,
                "viewportWidth": 1920,
                "viewportHeight": 900,
                "distanceFromRightEdge": 31,
                "isFloatingToolbarCandidate": True,
                "accepted": True,
                "reason": "accepted_floating_customer_service",
            }
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_OPEN_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        False,
    )

    output = capsys.readouterr().out
    expected_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=625516168777"
    assert result.success is True
    assert result.error is None
    assert result.message_sent is False
    assert result.supplier_chat_url == expected_chat_url
    assert result.browser_left_open is False
    assert fake_driver.chat_button.clicked is True
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert fake_driver.quit_called is True
    assert "[VISIBLE_1688] seller_card_detected=false" in output
    assert "[VISIBLE_1688] seller_card_contact_found=false" in output
    assert "[VISIBLE_1688] floating_customer_service_candidate_found=true" in output
    assert "[VISIBLE_1688] floating_customer_service_candidate_box=1839,313,50,38" in output
    assert "[VISIBLE_1688] accepted_chat_button_text=е®ўжњЌ" in output
    assert "[VISIBLE_1688] accepted_chat_button_method=floating_customer_service" in output
    assert "[VISIBLE_1688] chat_click_result=clicked" in output
    assert "[VISIBLE_1688] window_handles_before_click=['main']" in output
    assert "[VISIBLE_1688] window_handles_after_click=['main', 'chat']" in output
    assert f"[VISIBLE_1688] inspected_window_handle_url={expected_chat_url}" in output
    assert "[VISIBLE_1688] inspected_window_handle_title=1688 chat" in output
    assert "[VISIBLE_1688] switched_to_chat_window=true" in output
    assert "[VISIBLE_1688] chat_page_detected=true" in output
    assert "[VISIBLE_1688] final_result=chat_opened" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_closes_new_tab_wrong_help_click(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_url="chrome://new-tab-page/", chat_title="New Tab")
    fake_driver.fast_help_result = {
        "element": fake_driver.chat_button,
        "method": "exact_dom",
        "text": fake_driver.chat_button.text,
        "rect": fake_driver.chat_button.rect,
        "score": 400,
        "clickX": 657,
        "clickY": 139,
        "supplierCardVisible": True,
        "viewportWidth": 800,
        "viewportHeight": 900,
        "supplierRegionTextSample": fake_driver.chat_button.text,
        "candidates": [
            {
                "text": fake_driver.chat_button.text,
                "ariaLabel": "",
                "title": "",
                "tag": "button",
                "className": "supplier-help",
                "href": "",
                "x": fake_driver.chat_button.rect["left"],
                "y": fake_driver.chat_button.rect["top"],
                "w": fake_driver.chat_button.rect["width"],
                "h": fake_driver.chat_button.rect["height"],
                "accepted": True,
                "reason": "accepted",
            }
        ],
    }
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "CHAT_OPEN_TIMEOUT_SECONDS", 0.01)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "planned Chinese message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "wrong_help_click"
    assert result.supplier_chat_url == "chrome://new-tab-page/"
    assert result.message_sent is False
    assert fake_driver.closed_handles == ["chat"]
    assert fake_driver.active_handle == "main"
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.send_button.clicked is False
    assert "[VISIBLE_1688] chat_url=chrome://new-tab-page/" in output
    assert "[VISIBLE_1688] strict_chat_url_valid=false" in output
    assert "[VISIBLE_1688] wrong_help_click=true" in output
    assert "[VISIBLE_1688] result=wrong_help_click" in output


def test_sync_run_hello_1688_maps_lost_window_to_window_closed(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(raise_window_closed_on_get=True)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "window_closed"
    assert result.browser_left_open is False
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert "[VISIBLE_1688] result=window_closed" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_product_load_timeout_still_attempts_fast_help(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(raise_timeout_on_get=True)
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is False
    assert result.error is None
    assert result.supplier_chat_url == "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    assert result.browser_left_open is False
    assert result.duration_seconds is not None
    assert fake_driver.page_load_timeout_seconds == hello_module.PRODUCT_LOAD_TIMEOUT_SECONDS
    assert fake_driver.quit_called is True
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
    assert "[VISIBLE_1688] driver_get_started" in output
    assert "[VISIBLE_1688] driver_get_timeout=true" in output
    assert "[VISIBLE_1688] current_url_after_get=https://detail.1688.com/offer/123.html" in output
    assert "[VISIBLE_1688] document_ready_state=interactive" in output
    assert "[VISIBLE_1688] window_stop_called=true" in output
    assert "[VISIBLE_1688] scroll_top_called=true" in output
    assert "[VISIBLE_1688] product_usable=true" in output
    assert "[VISIBLE_1688] product_open_duration_ms=" in output
    assert "[VISIBLE_1688] fast_help_button_started" in output
    assert "[VISIBLE_1688] fast_help_button_found=true" in output
    assert "[VISIBLE_1688] total_flow_duration_ms=" in output
    assert "[VISIBLE_1688] result=chat_opened" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_product_not_usable_returns_specific_result(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver(
        current_url_after_get="about:blank",
        product_usable_indicator=False,
    )
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "product_not_usable"
    assert result.browser_left_open is False
    assert fake_driver.quit_called is True
    assert "[VISIBLE_1688] driver_get_timeout=false" in output
    assert "[VISIBLE_1688] current_url_after_get=about:blank" in output
    assert "[VISIBLE_1688] product_usable=false" in output
    assert "[VISIBLE_1688] fast_help_button_started" not in output
    assert "[VISIBLE_1688] result=product_not_usable" in output
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_sync_run_hello_1688_reports_missing_dependencies(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", ImportError("missing uc"))

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
    )

    assert result.success is False
    assert "selenium and undetected-chromedriver" in (result.error or "")


def test_sync_run_hello_1688_maps_chromedriver_version_mismatch(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_options = FakeChromeOptions()

    def raise_version_mismatch(**kwargs):
        raise FakeSessionNotCreatedException(
            "SessionNotCreatedException: This version of ChromeDriver only supports Chrome version 149. "
            "Current browser version is 148.0.7778.217"
        )

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 0)
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=lambda: fake_options,
            Chrome=raise_version_mismatch,
        ),
    )
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "browser_version_mismatch"
    assert result.browser_left_open is False
    assert "[VISIBLE_1688] result=browser_version_mismatch" in output


def test_sync_run_hello_1688_retries_startup_once_and_continues(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    fake_driver = FakeDriver()
    created_options: list[FakeChromeOptions] = []
    chrome_calls: list[dict[str, object]] = []

    def chrome_options() -> FakeChromeOptions:
        options = FakeChromeOptions()
        created_options.append(options)
        return options

    def flaky_chrome(**kwargs):
        chrome_calls.append(kwargs)
        if len(chrome_calls) == 1:
            raise FakeSessionNotCreatedException("SessionNotCreatedException: DevTools endpoint failed")
        return fake_driver.start(**kwargs)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 0)
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=chrome_options,
            Chrome=flaky_chrome,
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("UC_CHROME_VERSION_MAIN", "149")
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "custom supplier message",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.message_sent is True
    assert len(chrome_calls) == 2
    assert chrome_calls[0]["user_data_dir"] == str(tmp_path / "profile")
    assert chrome_calls[0]["use_subprocess"] is True
    assert chrome_calls[0]["version_main"] == 149
    assert chrome_calls[1]["user_data_dir"] == str(tmp_path / "profile")
    assert chrome_calls[1]["use_subprocess"] is True
    assert chrome_calls[1]["headless"] is False
    assert chrome_calls[1]["version_main"] == 149
    assert created_options[0].arguments[:5] == [
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
    ]
    assert created_options[1].arguments == [
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    assert "[VISIBLE_1688] uc_startup_retrying=true" in output
    assert "[VISIBLE_1688] cleanup_attempted=true" in output
    assert "[VISIBLE_1688] cleanup_killed_process_count=0" in output
    assert "[VISIBLE_1688] uc_startup_succeeded_attempt=smoke_style_profile_fallback" in output
    assert "[VISIBLE_1688] fallback_attempted=true" in output
    assert "[VISIBLE_1688] fallback_started_driver=true" in output
    assert fake_driver.visited_urls == ["https://detail.1688.com/offer/123.html"]


def test_sync_run_hello_1688_startup_failure_records_diagnostics(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    created_options: list[FakeChromeOptions] = []
    chrome_calls: list[dict[str, object]] = []

    def chrome_options() -> FakeChromeOptions:
        options = FakeChromeOptions()
        created_options.append(options)
        return options

    def failing_chrome(**kwargs):
        chrome_calls.append(kwargs)
        raise FakeTimeoutException()

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 0)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=chrome_options,
            Chrome=failing_chrome,
        ),
    )
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "browser_start_failed"
    assert result.browser_left_open is False
    assert result.browser_start_reason == "browser_start_timeout"
    assert result.startup_attempts == ("primary_bot_options", "smoke_style_profile_fallback")
    assert result.primary_startup_error == "browser_start_timeout"
    assert result.fallback_startup_error == "browser_start_timeout"
    assert result.fallback_attempted is True
    assert result.fallback_started_driver is False
    assert result.cleanup_attempted is True
    assert result.cleanup_killed_process_count == 0
    assert result.cleanup_killed_process_ids == ()
    assert len(chrome_calls) == 2
    assert len(created_options) == 2
    assert "[VISIBLE_1688] chrome_options_arguments=" in output
    assert "[VISIBLE_1688] user_data_dir=" in output
    assert "[VISIBLE_1688] profile_dir_exists=true" in output
    assert "[VISIBLE_1688] profile_dir_lock_files=[]" in output
    assert "[VISIBLE_1688] chrome_binary=" in output
    assert "[VISIBLE_1688] use_subprocess_passed=true" in output
    assert "[VISIBLE_1688] version_main=" in output
    assert "[VISIBLE_1688] version_main_passed=false" in output
    assert "[VISIBLE_1688] version_main_source=auto_detect" in output
    assert "[VISIBLE_1688] driver_executable_path=" in output
    assert "[VISIBLE_1688] startup_attempts=[\"primary_bot_options\", \"smoke_style_profile_fallback\"]" in output
    assert "[VISIBLE_1688] primary_startup_error=browser_start_timeout" in output
    assert "[VISIBLE_1688] fallback_startup_error=browser_start_timeout" in output
    assert "[VISIBLE_1688] fallback_attempted=true" in output
    assert "[VISIBLE_1688] fallback_started_driver=false" in output
    assert "[VISIBLE_1688] cleanup_attempted=true" in output
    assert "[VISIBLE_1688] cleanup_killed_process_count=0" in output
    assert "[VISIBLE_1688] product_opened=false" in output
    assert "[VISIBLE_1688] no_message_sent=true" in output
    assert "[VISIBLE_1688] final_result=browser_start_failed" in output


def test_sync_run_hello_1688_both_startup_attempts_fail_with_session_not_created(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    chrome_calls: list[dict[str, object]] = []

    def failing_chrome(**kwargs):
        chrome_calls.append(kwargs)
        raise FakeSessionNotCreatedException(
            "SessionNotCreatedException: cannot connect to chrome at 127.0.0.1:58123 "
            "from chrome not reachable"
        )

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module.settings, "UC_CHROME_VERSION_MAIN", 0)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=failing_chrome,
        ),
    )
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(tmp_path / "profile"),
        "hello",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "browser_start_failed"
    assert result.browser_start_reason == "SessionNotCreatedException"
    assert result.startup_attempts == ("primary_bot_options", "smoke_style_profile_fallback")
    assert result.primary_startup_error == "SessionNotCreatedException"
    assert result.fallback_startup_error == "SessionNotCreatedException"
    assert result.fallback_attempted is True
    assert result.fallback_started_driver is False
    assert result.cleanup_attempted is True
    assert result.cleanup_killed_process_count == 0
    assert result.cleanup_killed_process_ids == ()
    assert len(chrome_calls) == 2
    assert "version_main" not in chrome_calls[0]
    assert "version_main" not in chrome_calls[1]
    assert chrome_calls[0]["use_subprocess"] is True
    assert chrome_calls[1]["use_subprocess"] is True
    assert "[VISIBLE_1688] final_result=browser_start_failed" in output
    assert "[VISIBLE_1688] cleanup_attempted=true" in output


def test_sync_run_hello_1688_cleanup_retry_kills_stale_same_profile_processes(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    profile_dir = tmp_path / "profile"
    other_profile_dir = tmp_path / "other"
    chrome_calls: list[dict[str, object]] = []
    killed: list[int] = []

    def failing_chrome(**kwargs):
        chrome_calls.append(kwargs)
        raise FakeSessionNotCreatedException(
            "SessionNotCreatedException: cannot connect to chrome at 127.0.0.1:58123 "
            "from chrome not reachable"
        )

    def fake_terminate(processes):
        process_ids = tuple(process.process_id for process in processes)
        killed.extend(process_ids)
        return process_ids

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (
            hello_module.BrowserProfileProcess(
                process_id=101,
                name="chrome.exe",
                command_line=f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=58123 --user-data-dir="{profile_dir}"',
            ),
            hello_module.BrowserProfileProcess(
                process_id=102,
                name="chromedriver.exe",
                command_line=f'"C:\\tools\\chromedriver.exe" --user-data-dir="{profile_dir}"',
            ),
            hello_module.BrowserProfileProcess(
                process_id=201,
                name="chrome.exe",
                command_line=f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=58124 --user-data-dir="{other_profile_dir}"',
            ),
        ),
    )
    monkeypatch.setattr(hello_module, "_terminate_browser_profile_processes", fake_terminate)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=failing_chrome,
        ),
    )
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(profile_dir),
        "hello",
        True,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "browser_start_failed"
    assert result.browser_start_reason == "SessionNotCreatedException"
    assert result.cleanup_attempted is True
    assert result.cleanup_killed_process_count == 2
    assert result.cleanup_killed_process_ids == (101, 102)
    assert killed == [101, 102]
    assert len(chrome_calls) == 2
    assert "[VISIBLE_1688] cleanup_attempted=true" in output
    assert "[VISIBLE_1688] cleanup_killed_process_count=2" in output
    assert "[VISIBLE_1688] no_message_sent=true" in output


def test_cleanup_stale_uc_profile_processes_does_not_kill_unrelated_normal_chrome(
    monkeypatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    other_profile_dir = tmp_path / "other"
    terminated: list[int] = []

    def fake_terminate(processes):
        terminated.extend(process.process_id for process in processes)
        return tuple(terminated)

    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (
            hello_module.BrowserProfileProcess(
                process_id=301,
                name="chrome.exe",
                command_line=f'"C:\\Chrome\\chrome.exe" --user-data-dir="{profile_dir}"',
            ),
            hello_module.BrowserProfileProcess(
                process_id=302,
                name="chrome.exe",
                command_line=f'"C:\\Chrome\\chrome.exe" --remote-debugging-port=58124 --user-data-dir="{other_profile_dir}"',
            ),
        ),
    )
    monkeypatch.setattr(hello_module, "_terminate_browser_profile_processes", fake_terminate)

    cleanup = hello_module._cleanup_stale_uc_profile_processes(
        profile_dir,
        startup_context="first_contact",
        visible_debug=False,
    )

    assert cleanup.attempted is True
    assert cleanup.killed_process_ids == ()
    assert terminated == []


def test_failed_startup_without_driver_runs_cleanup_and_removes_locks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    cleanup_calls: list[str] = []

    def failing_chrome(**kwargs: object) -> None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "LOCK").write_text("stale", encoding="utf-8")
        raise RuntimeError("startup exploded before driver assignment")

    def fake_process_cleanup(
        profile_path: Path,
        *,
        startup_context: str,
        visible_debug: bool,
        exclude_process_ids: tuple[int, ...] = (),
    ) -> hello_module.BrowserStartupCleanupResult:
        cleanup_calls.append(startup_context)
        return hello_module.BrowserStartupCleanupResult(attempted=True)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "SessionNotCreatedException", FakeSessionNotCreatedException)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(hello_module, "_cleanup_stale_uc_profile_processes", fake_process_cleanup)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(ChromeOptions=FakeChromeOptions, Chrome=failing_chrome),
    )

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(profile_dir),
        "123",
    )

    assert result.success is False
    assert result.error == "browser_start_failed"
    assert cleanup_calls == ["read_only_reply_check", "read_only_reply_check"]
    assert not (profile_dir / "LOCK").exists()


def test_browser_lifecycle_cleanup_does_not_kill_other_profile_processes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    other_profile_dir = tmp_path / "other"
    terminated: list[int] = []
    profile_dir.mkdir()
    for name in ("LOCK", "SingletonLock", "SingletonCookie", "SingletonSocket"):
        (profile_dir / name).write_text("stale", encoding="utf-8")
    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (
            hello_module.BrowserProfileProcess(
                process_id=901,
                name="chrome",
                command_line=(
                    f"/usr/bin/google-chrome --remote-debugging-port=43210 "
                    f"--user-data-dir={other_profile_dir}"
                ),
            ),
        ),
    )
    monkeypatch.setattr(
        hello_module,
        "_terminate_browser_profile_processes",
        lambda processes: tuple(terminated.append(process.process_id) for process in processes),
    )

    cleanup = hello_module._cleanup_1688_browser_lifecycle(
        None,
        profile_dir,
        cleanup_context="test",
        visible_debug=False,
    )

    assert cleanup.killed_process_ids == ()
    assert terminated == []
    assert {Path(path).name for path in cleanup.removed_lock_files} == {
        "LOCK",
        "SingletonLock",
        "SingletonCookie",
        "SingletonSocket",
    }
    assert not any((profile_dir / name).exists() for name in hello_module.UC_PROFILE_LOCK_FILE_NAMES)


def test_cleanup_links_profile_chrome_to_its_chromedriver_parent_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    other_profile_dir = tmp_path / "other"
    terminated: list[int] = []
    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (
            hello_module.BrowserProfileProcess(
                process_id=1001,
                parent_process_id=1002,
                name="chrome",
                command_line=(
                    f"/usr/bin/google-chrome --remote-debugging-port=43210 "
                    f"--user-data-dir={profile_dir}"
                ),
            ),
            hello_module.BrowserProfileProcess(
                process_id=1002,
                parent_process_id=500,
                name="chromedriver",
                command_line="/tmp/undetected_chromedriver --port=43210",
            ),
            hello_module.BrowserProfileProcess(
                process_id=2001,
                parent_process_id=2002,
                name="chrome",
                command_line=(
                    f"/usr/bin/google-chrome --remote-debugging-port=54321 "
                    f"--user-data-dir={other_profile_dir}"
                ),
            ),
            hello_module.BrowserProfileProcess(
                process_id=2002,
                parent_process_id=500,
                name="chromedriver",
                command_line="/tmp/undetected_chromedriver --port=54321",
            ),
        ),
    )

    def fake_terminate(processes: tuple[hello_module.BrowserProfileProcess, ...]) -> tuple[int, ...]:
        terminated.extend(process.process_id for process in processes)
        return tuple(terminated)

    monkeypatch.setattr(hello_module, "_terminate_browser_profile_processes", fake_terminate)

    cleanup = hello_module._cleanup_stale_uc_profile_processes(
        profile_dir,
        startup_context="test",
        visible_debug=False,
    )

    assert cleanup.killed_process_ids == (1001, 1002)
    assert terminated == [1001, 1002]


def test_sync_run_hello_1688_stale_profile_lockfile_is_cleaned_before_startup(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    chrome_calls: list[dict[str, object]] = []
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    lockfile = profile_dir / "lockfile"
    lockfile.write_text("", encoding="utf-8")
    fake_driver = FakeDriver()

    def chrome(**kwargs):
        chrome_calls.append(kwargs)
        return fake_driver.start(**kwargs)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=chrome,
        ),
    )
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")

    result = hello_module._start_uc_driver_with_startup_retry(
        str(profile_dir),
        headless=False,
        visible_debug=True,
        startup_context="test",
    )

    output = capsys.readouterr().out
    assert result.driver is fake_driver
    assert result.failure is None
    assert len(chrome_calls) == 1
    assert not lockfile.exists()
    assert "[VISIBLE_1688] stale_profile_busy_recovery=true" in output
    assert "[VISIBLE_1688] stale_profile_busy_recovered=true" in output


def test_sync_run_hello_1688_matching_profile_process_is_browser_profile_busy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    chrome_calls: list[dict[str, object]] = []
    terminated: list[int] = []
    profile_dir = tmp_path / "profile with spaces"
    profile_dir.mkdir()
    command_line = f'"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --user-data-dir="{profile_dir}"'

    def blocked_chrome(**kwargs):
        chrome_calls.append(kwargs)
        raise AssertionError("uc.Chrome must not be called when profile is busy")

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: (command_line,))
    monkeypatch.setattr(
        hello_module,
        "_terminate_browser_profile_processes",
        lambda processes: tuple(terminated.extend(process.process_id for process in processes) or ()),
    )
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=blocked_chrome,
        ),
    )

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/123.html",
        str(profile_dir),
        "hello",
        True,
    )

    assert result.success is False
    assert result.error == "browser_profile_busy"
    assert result.browser_profile_busy is True
    assert result.profile_dir_lock_files == ()
    assert result.matching_profile_process_count == 1
    assert chrome_calls == []
    assert terminated == []


def test_sync_read_1688_chat_messages_stale_lock_is_cleaned_and_startup_retried(
    monkeypatch,
    tmp_path: Path,
) -> None:
    chrome_calls: list[dict[str, object]] = []
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    lockfile = profile_dir / "SingletonLock"
    lockfile.write_text("", encoding="utf-8")
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])

    def chrome(**kwargs):
        chrome_calls.append(kwargs)
        return fake_driver.start(**kwargs)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=chrome,
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setenv("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", "true")

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(profile_dir),
        "123",
        None,
        80,
    )

    assert result.success is True
    assert result.browser_started is True
    assert len(chrome_calls) == 1
    assert not lockfile.exists()


def test_browser_profile_dir_uses_existing_user_data_dir(monkeypatch, tmp_path: Path) -> None:
    user_data_dir = tmp_path / "Chrome User Data"
    monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(user_data_dir))

    assert hello_module._browser_profile_dir(77) == user_data_dir


def test_browser_profile_dir_uses_managed_profile_root(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))

    assert hello_module._browser_profile_dir(77) == tmp_path / "profiles" / "client_77"


class FakeTimeoutException(Exception):
    pass


class FakeWebDriverException(Exception):
    pass


class FakeSessionNotCreatedException(Exception):
    pass


class FakeChromeOptions:
    def __init__(self) -> None:
        self.arguments: list[str] = []
        self.capabilities: dict[str, str] = {}
        self.page_load_strategy: str | None = None

    def add_argument(self, argument: str) -> None:
        self.arguments.append(argument)

    def set_capability(self, name: str, value: str) -> None:
        self.capabilities[name] = value


class FakeElement:
    def __init__(
        self,
        driver: FakeDriver | None = None,
        *,
        opens_chat: bool = False,
        text: str = "",
        tag_name: str = "div",
        attrs: dict[str, str] | None = None,
        rect: dict[str, float] | None = None,
    ) -> None:
        self.driver = driver
        self.opens_chat = opens_chat
        self.text = text
        self.tag_name = tag_name
        self.attrs = attrs or {}
        self.rect = rect or {"top": 700, "bottom": 740, "left": 120, "right": 650, "width": 530, "height": 40}
        self.value = ""
        self.clicked = False
        self.click_count = 0
        self.send_keys_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def click(self) -> None:
        if self.driver is not None and "web_version_button_text" in self.attrs:
            if self.driver.web_version_exact_button_click_fails:
                raise RuntimeError("web version exact button click failed")
            self.driver.web_version_popup_visible = False
            self.driver.web_version_selected = True
            self.driver.web_version_button_click_count += 1
            self.driver.web_version_button_clicks.append(self.attrs["web_version_button_text"])
            return
        self.clicked = True
        self.click_count += 1
        if self.driver is not None and self is getattr(self.driver, "send_button", None):
            message = self.driver.chat_input.value
            if not message and self.driver.active_element is not None:
                message = self.driver.active_element.value
            if self.driver.send_click_adds_outgoing:
                self.driver.sent_messages.append(message)
            if self.driver.send_click_clears_composer:
                self.driver.chat_input.value = ""
                if self.driver.active_element is not None:
                    self.driver.active_element.value = ""
            return
        if self.driver is not None:
            self.driver.active_element = self
        if self.opens_chat and self.driver is not None:
            if self.driver.web_version_popup_available and not self.driver.web_version_selected:
                self.driver.web_version_popup_visible = True
                return
            if self.driver.delayed_chat_after_handle_polls is not None:
                self.driver.delayed_chat_armed = True
                self.driver.delayed_chat_handle_poll_count = 0
                return
            self.driver.open_chat_handle()

    def send_keys(self, *args: object, **kwargs: object) -> None:
        self.send_keys_calls.append((args, kwargs))
        if self.driver is not None and not self.driver.message_insert_succeeds and self is self.driver.chat_input:
            return
        if args == (hello_module.Keys.CONTROL, "v"):
            if self.driver is not None:
                self.value += (
                    self.driver.inserted_text_override
                    if self.driver.inserted_text_override is not None
                    else str(getattr(self.driver, "_codex_clipboard_text", ""))
                )
            return
        if args == (hello_module.Keys.CONTROL, "a") or args == (hello_module.Keys.BACKSPACE,):
            if args == (hello_module.Keys.BACKSPACE,):
                self.value = ""
            return
        for arg in args:
            if arg == hello_module.Keys.ENTER:
                if self.driver is not None and self.value:
                    self.driver.sent_messages.append(self.value)
                    self.value = ""
                continue
            self.value += (
                self.driver.inserted_text_override
                if self.driver is not None and self.driver.inserted_text_override is not None
                else str(arg)
            )

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def get_attribute(self, name: str) -> str | None:
        if name == "tagName":
            return self.tag_name
        if name == "value":
            return self.value
        if name == "innerText" or name == "textContent":
            return self.text or self.value
        return self.attrs.get(name)


class FakeSwitchTo:
    def __init__(self, driver: FakeDriver) -> None:
        self.driver = driver

    def window(self, handle: str) -> None:
        self.driver.switched_to = handle
        self.driver.switch_history.append(handle)
        if handle == "chat" and handle not in self.driver.handle_urls:
            self.driver.handle_urls[handle] = self.driver.resolved_chat_url()
            self.driver.handle_titles[handle] = self.driver.chat_title
        self.driver.active_handle = handle
        self.driver.current_url = self.driver.handle_urls.get(handle, self.driver.current_url)
        self.driver.title = self.driver.handle_titles.get(handle, self.driver.title)

    def new_window(self, window_type: str) -> None:
        handle = f"product{self.driver.product_tab_count + 1}"
        self.driver.product_tab_count += 1
        self.driver.window_handles.append(handle)
        self.driver.handle_urls[handle] = "about:blank"
        self.driver.handle_titles[handle] = "1688 product"
        self.window(handle)

    def default_content(self) -> None:
        self.driver.frame_path = ()

    def frame(self, frame: FakeElement) -> None:
        self.driver.frame_path = getattr(frame, "frame_path", ())


class FakeDriver:
    def __init__(
        self,
        *,
        chat_button_available: bool = True,
        chat_input_available: bool = True,
        send_button_available: bool = True,
        auth_required: bool = False,
        raise_window_closed_on_get: bool = False,
        raise_timeout_on_get: bool = False,
        fast_help_button_available: bool | None = None,
        current_url_after_get: str | None = None,
        product_usable_indicator: bool = True,
        coordinate_composer_available: bool = False,
        chat_input_frame_path: tuple[int, ...] = (),
        iframe_count: int = 0,
        message_insert_succeeds: bool = True,
        inserted_text_override: str | None = None,
        outgoing_message_text: str | None = None,
        chat_url: str = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/",
        chat_title: str = "1688 chat",
        generic_elements: list[FakeElement] | None = None,
        fast_help_result: dict[str, object] | None = None,
        fast_help_results: list[dict[str, object]] | None = None,
        chat_loading_visible: bool = False,
        chat_reconnect_visible: bool = False,
        reconnect_persists_after_click: bool = False,
        chat_no_contact_visible: bool = False,
        contact_row_matches_context: bool = True,
        send_click_adds_outgoing: bool = True,
        send_click_clears_composer: bool | None = None,
        initial_outgoing_messages: list[str] | None = None,
        delayed_chat_after_handle_polls: int | None = None,
        incoming_messages: list[dict[str, object]] | None = None,
        chat_ui_ready_after_checks: int | None = None,
        read_only_conversation_present: bool = True,
        read_only_current_contact_selected: bool = True,
        read_only_central_message_area_found: bool = True,
        read_only_chat_history_loaded: bool = True,
        read_only_active_contact_text: str = "current supplier",
        page_body_text: str = "",
        initial_url: str = "",
        initial_title: str = "1688 product",
        web_version_popup_available: bool = False,
        web_version_popup_buttons: list[str] | None = None,
        web_version_popup_button_rects: list[dict[str, float]] | None = None,
        web_version_popup_text_sample: str | None = None,
        web_version_dom_detection_fails: bool = False,
        web_version_exact_button_click_fails: bool = False,
        web_version_coordinate_fallback_available: bool = False,
        web_version_coordinate_raw_success_point: tuple[float, float] | None = None,
        web_version_coordinate_click_text: str = "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
        web_version_coordinate_element_text: str = "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
        web_version_coordinate_element_class: str = "next-btn next-btn-primary",
        web_version_coordinate_element_tag: str = "button",
    ) -> None:
        self.chat_button_available = chat_button_available
        self.chat_input_available = chat_input_available
        self.send_button_available = send_button_available
        self.auth_required = auth_required
        self.raise_window_closed_on_get = raise_window_closed_on_get
        self.raise_timeout_on_get = raise_timeout_on_get
        self.fast_help_button_available = chat_button_available if fast_help_button_available is None else fast_help_button_available
        self.current_url_after_get = current_url_after_get
        self.product_usable_indicator = product_usable_indicator
        self.coordinate_composer_available = coordinate_composer_available
        self.chat_input_frame_path = chat_input_frame_path
        self.iframe_count = iframe_count
        self.message_insert_succeeds = message_insert_succeeds
        self.inserted_text_override = inserted_text_override
        self.outgoing_message_text = outgoing_message_text
        self.chat_url = chat_url
        self.chat_title = chat_title
        self.generic_elements = generic_elements
        self.fast_help_result = fast_help_result
        self.fast_help_results = list(fast_help_results or [])
        self.chat_loading_visible = chat_loading_visible
        self.chat_reconnect_visible = chat_reconnect_visible
        self.reconnect_persists_after_click = reconnect_persists_after_click
        self.chat_no_contact_visible = chat_no_contact_visible
        self.contact_row_matches_context = contact_row_matches_context
        self.send_click_adds_outgoing = send_click_adds_outgoing
        self.send_click_clears_composer = send_click_adds_outgoing if send_click_clears_composer is None else send_click_clears_composer
        self.initial_outgoing_messages = list(initial_outgoing_messages or [])
        self.delayed_chat_after_handle_polls = delayed_chat_after_handle_polls
        self.incoming_messages = list(incoming_messages or [])
        self.chat_ui_ready_after_checks = chat_ui_ready_after_checks
        self.read_only_conversation_present = read_only_conversation_present
        self.read_only_current_contact_selected = read_only_current_contact_selected
        self.read_only_central_message_area_found = read_only_central_message_area_found
        self.read_only_chat_history_loaded = read_only_chat_history_loaded
        self.read_only_active_contact_text = read_only_active_contact_text
        self.page_body_text = page_body_text
        self.web_version_popup_available = web_version_popup_available
        self.web_version_popup_buttons = (
            list(web_version_popup_buttons)
            if web_version_popup_buttons is not None
            else ["\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248"]
        )
        self.web_version_popup_button_rects = list(web_version_popup_button_rects or [])
        self.web_version_popup_text_sample = web_version_popup_text_sample
        self.web_version_dom_detection_fails = web_version_dom_detection_fails
        self.web_version_exact_button_click_fails = web_version_exact_button_click_fails
        self.web_version_coordinate_fallback_available = web_version_coordinate_fallback_available
        self.web_version_coordinate_raw_success_point = web_version_coordinate_raw_success_point
        self.web_version_coordinate_click_text = web_version_coordinate_click_text
        self.web_version_coordinate_element_text = web_version_coordinate_element_text
        self.web_version_coordinate_element_class = web_version_coordinate_element_class
        self.web_version_coordinate_element_tag = web_version_coordinate_element_tag
        self.web_version_popup_visible = False
        self.web_version_selected = False
        self.web_version_button_click_count = 0
        self.web_version_button_clicks: list[str] = []
        self.web_version_coordinate_fallback_attempt_count = 0
        self.web_version_coordinate_fallback_click_count = 0
        self.web_version_coordinate_fallback_points: list[tuple[float, float]] = []
        self.chat_readiness_check_count = 0
        self.delayed_chat_armed = False
        self.delayed_chat_handle_poll_count = 0
        self.reconnect_click_count = 0
        self.contact_click_count = 0
        self.current_url = initial_url
        self.title = initial_title
        self._window_handles = ["main"]
        self.active_handle = "main"
        self.handle_urls = {"main": initial_url}
        self.handle_titles = {"main": initial_title}
        self.product_tab_count = 0
        self.switch_to = FakeSwitchTo(self)
        self.switch_history: list[str] = []
        self.active_element: FakeElement | None = None
        self.chat_button = FakeElement(
            self,
            opens_chat=True,
            text="Помощь",
            tag_name="button",
            attrs={"class": "supplier-help"},
            rect={"top": 120, "bottom": 158, "left": 610, "right": 704, "width": 94, "height": 38},
        )
        self.chat_input = FakeElement(
            self,
            text="Пожалуйста, введите сообщение и нажмите кнопку Enter или кнопку 'Отправить'",
            tag_name="div",
            attrs={"contenteditable": "true", "role": "textbox", "class": "message-composer"},
            rect={"top": 700, "bottom": 745, "left": 120, "right": 650, "width": 530, "height": 45},
        )
        self.send_button = FakeElement(
            self,
            text="Отправить",
            tag_name="button",
            attrs={"class": "send-btn"},
            rect={"top": 820, "bottom": 860, "left": 560, "right": 660, "width": 100, "height": 40},
        )
        self.send_link_button = FakeElement(
            self,
            text="Отправить ссылку",
            tag_name="button",
            attrs={"class": "send-link"},
            rect={"top": 500, "bottom": 525, "left": 560, "right": 660, "width": 100, "height": 25},
        )
        self.frames = [
            FakeElement(
                self,
                tag_name="iframe",
                attrs={"src": f"https://air.1688.com/frame{index}.html"},
                rect={"top": 0, "bottom": 900, "left": 0, "right": 800, "width": 800, "height": 900},
            )
            for index in range(iframe_count)
        ]
        for index, frame in enumerate(self.frames):
            frame.frame_path = (index,)
        self.started_with: dict[str, object] = {}
        self.implicit_wait_seconds: int | None = None
        self.page_load_timeout_seconds: float | None = None
        self.visited_urls: list[str] = []
        self.scripts: list[str] = []
        self.switched_to: str | None = None
        self.frame_path: tuple[int, ...] = ()
        self.sent_messages: list[str] = []
        self._codex_clipboard_text = ""
        self.mouse_actions_performed = False
        self.quit_called = False
        self.closed_handles: list[str] = []
        self.screenshots: list[str] = []
        self.window_stop_calls = 0
        self.scroll_top_calls = 0

    @property
    def window_handles(self) -> list[str]:
        if self.delayed_chat_armed and self.delayed_chat_after_handle_polls is not None:
            self.delayed_chat_handle_poll_count += 1
            if self.delayed_chat_handle_poll_count >= self.delayed_chat_after_handle_polls:
                self.delayed_chat_armed = False
                self.open_chat_handle()
        return self._window_handles

    @window_handles.setter
    def window_handles(self, handles: list[str]) -> None:
        self._window_handles = handles

    @property
    def current_window_handle(self) -> str:
        return self.active_handle

    def start(self, **kwargs: object) -> FakeDriver:
        self.started_with = kwargs
        return self

    def resolved_chat_url(self) -> str:
        if "offerId=" in self.chat_url or "sourceValue=" in self.chat_url:
            return self.chat_url
        if not self.chat_url.startswith("https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"):
            return self.chat_url
        offer_id = hello_module._offer_id_from_1688_url(self.current_url)
        if not offer_id:
            return self.chat_url
        separator = "&" if "?" in self.chat_url else "?"
        return f"{self.chat_url}{separator}offerId={offer_id}"

    def open_chat_handle(self, handle: str | None = None) -> str:
        selected_handle = handle or "chat"
        if selected_handle in self._window_handles:
            index = 2
            while f"chat{index}" in self._window_handles:
                index += 1
            selected_handle = f"chat{index}"
        self._window_handles.append(selected_handle)
        self.active_handle = selected_handle
        self.current_url = self.resolved_chat_url()
        self.title = self.chat_title
        self.handle_urls[selected_handle] = self.current_url
        self.handle_titles[selected_handle] = self.title
        return selected_handle

    def implicitly_wait(self, seconds: int) -> None:
        self.implicit_wait_seconds = seconds

    def set_page_load_timeout(self, seconds: float) -> None:
        self.page_load_timeout_seconds = seconds

    def close(self) -> None:
        handle = self.active_handle
        self.closed_handles.append(handle)
        if handle in self.window_handles:
            self.window_handles.remove(handle)
        self.handle_urls.pop(handle, None)
        self.handle_titles.pop(handle, None)
        if self.window_handles:
            self.active_handle = self.window_handles[-1]
            self.current_url = self.handle_urls.get(self.active_handle, self.current_url)
            self.title = self.handle_titles.get(self.active_handle, self.title)

    def save_screenshot(self, path: str) -> bool:
        self.screenshots.append(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"fake screenshot")
        return True

    def get(self, url: str) -> None:
        if self.raise_window_closed_on_get:
            raise FakeWebDriverException("no such window: target window already closed\nweb view not found")
        self.current_url = (
            self.current_url_after_get
            if self.current_url_after_get is not None
            else ("https://login.1688.com/" if self.auth_required else url)
        )
        if "detail.1688.com" in self.current_url:
            self.title = "1688 product"
        self.handle_urls[self.active_handle] = self.current_url
        self.handle_titles[self.active_handle] = self.title
        self.visited_urls.append(url)
        if self.raise_timeout_on_get:
            raise FakeTimeoutException()

    def _chat_input_available_in_current_frame(self) -> bool:
        return self.chat_input_available and self.frame_path == self.chat_input_frame_path

    def _send_button_available_in_current_frame(self) -> bool:
        return self.send_button_available and self.frame_path == self.chat_input_frame_path

    def _web_version_popup_button_rect(self, index: int) -> dict[str, float]:
        if index < len(self.web_version_popup_button_rects):
            rect = self.web_version_popup_button_rects[index]
            x = float(rect.get("x", rect.get("left", 0.0)))
            y = float(rect.get("y", rect.get("top", 0.0)))
            w = float(rect.get("w", rect.get("width", 0.0)))
            h = float(rect.get("h", rect.get("height", 0.0)))
        else:
            x = float(320 + index * 120)
            y = 260.0
            w = 110.0
            h = 34.0
        return {
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "left": x,
            "top": y,
            "width": w,
            "height": h,
            "right": x + w,
            "bottom": y + h,
            "centerX": round(x + w / 2),
            "centerY": round(y + h / 2),
        }

    def find_elements(self, *args: object) -> list[FakeElement]:
        if self.auth_required:
            return [FakeElement(self)]
        selector = str(args[1]) if len(args) > 1 else ""
        if selector == "iframe, frame":
            return self.frames if self.frame_path == () else []
        if selector in {"textarea", "input[type='text']"}:
            return []
        if "contenteditable" in selector or "textbox" in selector or "editor" in selector or "input" in selector:
            return [self.chat_input] if self._chat_input_available_in_current_frame() else []
        if self.generic_elements is not None and selector in {"button", "[role='button']", "div[role='button']", "span", "a"}:
            return self.generic_elements
        if selector in {"button", "[role='button']", "div", "span", "a", "[class*='send']", "[class*='Send']"}:
            return ([self.send_link_button, self.send_button] if self._send_button_available_in_current_frame() else [self.send_link_button])
        return []

    def execute_script(self, script: str, *args: object) -> object:
        recorded_script = "visible_1688_fast_supplier_help_button" if "visible_1688_fast_supplier_help_button" in script else script
        self.scripts.append(recorded_script)
        element = args[0] if args else None
        if script.startswith("return document.body ?"):
            return self.page_body_text
        if "return document.readyState" in script:
            return "interactive"
        if "visible_1688_product_usable" in script:
            return {
                "domAccessible": True,
                "usable": self.product_usable_indicator,
                "reason": "test_indicator",
            }
        if "arguments[0].click();" in script and isinstance(element, FakeElement):
            element.click()
            return None
        if "visible_1688_exact_web_version_popup_button" in script:
            if self.web_version_popup_visible and not self.web_version_dom_detection_fails:
                sample = self.web_version_popup_text_sample
                if sample is None:
                    sample = " ".join(self.web_version_popup_buttons) or "\u7f51\u9875\u7248"
                candidates = []
                selected_text = ""
                selected_index = -1
                client_rejected_count = 0
                for index, text in enumerate(self.web_version_popup_buttons):
                    has_web = any(
                        marker in text
                        for marker in (
                            "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248",
                            "\u4f7f\u7528\u7f51\u9875\u7248",
                            "\u7f51\u9875\u7248",
                        )
                    )
                    has_client = any(
                        marker in text
                        for marker in (
                            "\u4f18\u5148\u5524\u8d77\u5ba2\u6237\u7aef",
                            "\u5524\u8d77\u5ba2\u6237\u7aef",
                            "\u5ba2\u6237\u7aef",
                        )
                    )
                    if has_client:
                        client_rejected_count += 1
                    rect = self._web_version_popup_button_rect(index)
                    candidates.append(
                        {
                            "text": text,
                            "tag": "button",
                            "role": "button",
                            "className": "next-btn next-btn-primary",
                            "rect": {
                                "x": round(rect["x"]),
                                "y": round(rect["y"]),
                                "w": round(rect["w"]),
                                "h": round(rect["h"]),
                                "right": round(rect["right"]),
                                "bottom": round(rect["bottom"]),
                                "centerX": round(rect["centerX"]),
                                "centerY": round(rect["centerY"]),
                            },
                            "hasWeb": has_web,
                            "hasClient": has_client,
                        }
                    )
                    if has_web and not has_client and not selected_text:
                        selected_text = text
                        selected_index = index
                if selected_text:
                    rect = self._web_version_popup_button_rect(selected_index)
                    element_rect = {
                        "top": rect["top"],
                        "bottom": rect["bottom"],
                        "left": rect["left"],
                        "right": rect["right"],
                        "width": rect["width"],
                        "height": rect["height"],
                    }
                    button = FakeElement(
                        self,
                        text=selected_text,
                        tag_name="button",
                        attrs={"web_version_button_text": selected_text},
                        rect=element_rect,
                    )
                    return {
                        "found": True,
                        "element": button,
                        "text": selected_text,
                        "rect": candidates[selected_index]["rect"],
                        "sample": sample,
                        "candidates": candidates,
                        "clientRejectedCount": client_rejected_count,
                    }
                return {
                    "found": False,
                    "element": None,
                    "text": "",
                    "rect": None,
                    "sample": sample,
                    "candidates": candidates,
                    "clientRejectedCount": client_rejected_count,
                }
            return {"found": False, "element": None, "text": "", "rect": None, "sample": "", "candidates": [], "clientRejectedCount": 0}
        if "visible_1688_web_version_popup_presence_state" in script:
            return {
                "webTextPresent": self.web_version_popup_visible and any("\u7f51\u9875" in text for text in self.web_version_popup_buttons),
                "clientTextPresent": self.web_version_popup_visible and any("\u5ba2\u6237\u7aef" in text for text in self.web_version_popup_buttons),
                "popupTextPresent": self.web_version_popup_visible,
                "candidateCount": len(self.web_version_popup_buttons) if self.web_version_popup_visible else 0,
                "signature": "popup-visible" if self.web_version_popup_visible else "popup-hidden",
            }
        if "visible_1688_web_version_popup" in script:
            if self.web_version_popup_visible:
                if self.web_version_dom_detection_fails:
                    return {"found": False, "clicked": False, "text": "", "sample": "", "candidates": [], "reason": ""}
                sample = self.web_version_popup_text_sample
                if sample is None:
                    sample = " ".join(self.web_version_popup_buttons) or "\u7f51\u9875\u7248"
                candidates = [
                    {
                        "text": text,
                        "tag": "button",
                        "role": "button",
                        "className": "next-btn next-btn-primary",
                        "rect": {"x": 320 + index * 120, "y": 260, "w": 110, "h": 34, "right": 430 + index * 120, "bottom": 294},
                        "hasWeb": "\u7f51\u9875" in text,
                        "hasClient": "\u5ba2\u6237\u7aef" in text,
                        "isBlue": True,
                        "isAction": True,
                    }
                    for index, text in enumerate(self.web_version_popup_buttons)
                ]
                selected_text = ""
                for text in self.web_version_popup_buttons:
                    if text == "\u4f18\u5148\u4f7f\u7528\u7f51\u9875\u7248":
                        selected_text = text
                        break
                if not selected_text:
                    for text in reversed(self.web_version_popup_buttons):
                        if "\u7f51\u9875" in text and "\u5ba2\u6237\u7aef" not in text:
                            selected_text = text
                            break
                if not selected_text and len(self.web_version_popup_buttons) == 2:
                    right_text = self.web_version_popup_buttons[1]
                    if "\u5ba2\u6237\u7aef" not in right_text:
                        selected_text = right_text
                if selected_text:
                    self.web_version_popup_visible = False
                    self.web_version_selected = True
                    self.web_version_button_click_count += 1
                    self.web_version_button_clicks.append(selected_text)
                    return {
                        "found": True,
                        "clicked": True,
                        "text": selected_text,
                        "sample": sample,
                        "candidates": candidates,
                        "reason": "",
                    }
                return {
                    "found": True,
                    "clicked": False,
                    "text": "",
                    "sample": sample,
                    "candidates": candidates,
                    "reason": "web_version_popup_button_not_found",
                }
            return {"found": False, "clicked": False, "text": "", "sample": "", "candidates": [], "reason": ""}
        if "visible_1688_web_version_coordinate_element_probe" in script:
            return {
                "text": self.web_version_coordinate_element_text if self.web_version_popup_visible else "",
                "className": self.web_version_coordinate_element_class if self.web_version_popup_visible else "",
                "tag": self.web_version_coordinate_element_tag if self.web_version_popup_visible else "",
            }
        if "visible_1688_web_version_coordinate_state" in script:
            signature = "popup-visible" if self.web_version_popup_visible else "popup-hidden"
            return {
                "url": self.current_url,
                "title": self.title,
                "popupTextPresent": self.web_version_popup_visible,
                "candidateCount": 1 if self.web_version_popup_visible else 0,
                "signature": signature,
            }
        if "visible_1688_fast_supplier_help_button" in script:
            right_floating_only = bool(args[0]) if args else False
            if self.fast_help_results:
                return self.fast_help_results.pop(0)
            if self.fast_help_result is not None:
                return self.fast_help_result
            if right_floating_only:
                return {
                    "method": "none",
                    "supplierCardVisible": False,
                    "supplierRegionTextSample": "",
                    "candidates": [],
                    "noRetry": True,
                }
            if not self.fast_help_button_available:
                return {
                    "method": "none",
                    "supplierCardVisible": False,
                    "supplierRegionTextSample": "",
                    "candidates": [],
                    "noRetry": True,
                }
            return {
                "element": self.chat_button,
                "method": "exact_dom",
                "text": self.chat_button.text,
                "rect": self.chat_button.rect,
                "score": 400,
                "clickX": 657,
                "clickY": 139,
                "supplierCardVisible": True,
                "candidates": [
                    {
                        "text": self.chat_button.text,
                        "href": "",
                        "x": self.chat_button.rect["left"],
                        "y": self.chat_button.rect["top"],
                        "w": self.chat_button.rect["width"],
                        "h": self.chat_button.rect["height"],
                        "accepted": True,
                        "reason": "accepted",
                    }
                ],
            }
        if "window.stop()" in script:
            self.window_stop_calls += 1
            return None
        if script.strip() == "window.scrollTo(0, 0);":
            self.scroll_top_calls += 1
            return None
        if "document.elementFromPoint" in script and "el.click();" in script and args:
            self.chat_button.click()
            return True
        if "return String(location.href || '')" in script:
            if self.frame_path:
                return f"https://air.1688.com/frame{self.frame_path[-1]}.html"
            return self.current_url
        if "visible_1688_read_only_conversation_state" in script:
            has_messages = bool(self.incoming_messages or self.initial_outgoing_messages or self.sent_messages)
            loading_visible = self.chat_loading_visible
            reconnect_visible = self.chat_reconnect_visible
            no_contact_visible = self.chat_no_contact_visible
            central_message_area_found = self.read_only_central_message_area_found or has_messages
            chat_history_loaded = self.read_only_chat_history_loaded or has_messages
            no_contact_blocks = no_contact_visible and not (central_message_area_found or chat_history_loaded)
            current_contact_selected = self.read_only_current_contact_selected and not no_contact_blocks
            conversation_present = self.read_only_conversation_present and not no_contact_blocks
            if has_messages:
                conversation_present = True
                chat_history_loaded = True
                central_message_area_found = True
            reason = "ready"
            if loading_visible:
                reason = "loading_chat_visible"
            elif reconnect_visible:
                reason = "reconnect_visible"
            elif no_contact_blocks:
                reason = "no_contact_visible"
            elif not (conversation_present or current_contact_selected):
                reason = "conversation_not_selected"
            elif not (central_message_area_found or chat_history_loaded):
                reason = "central_message_area_not_found"
            return {
                "ready": reason == "ready",
                "reason": reason,
                "loadingVisible": loading_visible,
                "reconnectVisible": reconnect_visible,
                "noContactVisible": no_contact_visible,
                "conversationPresent": conversation_present,
                "currentContactSelected": current_contact_selected,
                "activeContactText": self.read_only_active_contact_text if current_contact_selected else "",
                "chatHistoryLoaded": chat_history_loaded,
                "centralMessageAreaFound": central_message_area_found,
            }
        if "visible_1688_chat_readiness_state" in script:
            self.chat_readiness_check_count += 1
            allow_reconnect = bool(args[4]) if len(args) > 4 else False
            allow_contact = bool(args[5]) if len(args) > 5 else False
            reconnect_clicked = False
            contact_clicked = False
            if self.chat_reconnect_visible and allow_reconnect:
                self.reconnect_click_count += 1
                if not self.reconnect_persists_after_click:
                    self.chat_reconnect_visible = False
                reconnect_clicked = True
            if self.chat_no_contact_visible and allow_contact and self.contact_row_matches_context:
                self.contact_click_count += 1
                self.chat_no_contact_visible = False
                contact_clicked = True
            composer_exists = self._chat_input_available_in_current_frame()
            send_button_exists = self._send_button_available_in_current_frame() and "send-btn" in self.send_button.attrs.get("class", "")
            conversation_present = composer_exists and send_button_exists
            current_contact_selected = not self.chat_no_contact_visible
            ready = (
                not self.chat_loading_visible
                and not self.chat_reconnect_visible
                and not self.chat_no_contact_visible
                and current_contact_selected
            )
            if self.chat_ui_ready_after_checks is not None and self.chat_readiness_check_count < self.chat_ui_ready_after_checks:
                ready = False
            reason = "ready"
            if self.chat_ui_ready_after_checks is not None and self.chat_readiness_check_count < self.chat_ui_ready_after_checks:
                reason = "loading_visible"
            elif self.chat_loading_visible:
                reason = "loading_visible"
            elif self.chat_reconnect_visible:
                reason = "reconnect_visible"
            elif reconnect_clicked:
                reason = "reconnect_clicked"
            elif self.chat_no_contact_visible:
                reason = "no_contact_visible"
            elif contact_clicked:
                reason = "contact_clicked"
            return {
                "ready": ready,
                "reason": reason,
                "loadingVisible": self.chat_loading_visible,
                "reconnectVisible": self.chat_reconnect_visible or reconnect_clicked,
                "noContactVisible": self.chat_no_contact_visible or contact_clicked,
                "composerExists": composer_exists,
                "sendButtonExists": send_button_exists,
                "conversationPresent": conversation_present,
                "currentContactSelected": current_contact_selected,
                "activeContactText": "current supplier" if current_contact_selected else "",
                "selectedContactText": "current supplier" if contact_clicked else "",
                "selectedContactSelector": "li.active" if contact_clicked else "",
                "reconnectClicked": reconnect_clicked,
                "contactClicked": contact_clicked,
            }
        if "visible_1688_read_only_message_scan" in script:
            payload: list[dict[str, object]] = []
            for index, text in enumerate(self.initial_outgoing_messages + self.sent_messages):
                payload.append(
                    {
                        "text": text,
                        "candidate_zone": "central_chat",
                        "message_type": "message",
                        "sender_guess": "user",
                        "sender_reason": "test",
                        "dom_order": index,
                        "className": "ww_message right",
                        "bounding_box": {"x": 620, "y": 220 + index * 40, "width": 320, "height": 32},
                    }
                )
            outgoing_count = len(payload)
            for index, item in enumerate(self.incoming_messages):
                raw = dict(item)
                raw.setdefault("candidate_zone", "central_chat")
                raw.setdefault("message_type", "message")
                raw.setdefault("sender_guess", "supplier")
                raw.setdefault("sender_reason", "test")
                raw.setdefault("dom_order", outgoing_count + index)
                raw.setdefault("className", "ww_message left")
                raw.setdefault("bounding_box", {"x": 260, "y": 220 + (outgoing_count + index) * 40, "width": 320, "height": 32})
                payload.append(raw)
            return payload
        if "visible_1688_composer_diagnostics" in script:
            return {
                "bodyTextSample": self.chat_input.text if self.chat_input_available and self.chat_input_frame_path == () or self.coordinate_composer_available else "",
                "textareaCount": 0,
                "inputCount": 0,
                "contenteditableCount": 1 if self._chat_input_available_in_current_frame() else 0,
                "roleTextboxCount": 1 if self._chat_input_available_in_current_frame() else 0,
                "iframeCount": self.iframe_count,
                "placeholderTextFound": self._chat_input_available_in_current_frame() or self.coordinate_composer_available,
                "bottomClickableCount": 1 if self.send_button_available else 0,
                "bottomEditableCandidateCount": 1 if self._chat_input_available_in_current_frame() else 0,
            }
        if "visible_1688_frame_scan" in script:
            input_available = self._chat_input_available_in_current_frame()
            send_available = self._send_button_available_in_current_frame()
            input_candidates = []
            if input_available:
                contenteditable = self.chat_input.attrs.get("contenteditable", "true")
                input_tag = self.chat_input.tag_name.lower()
                input_class = self.chat_input.attrs.get("class", "")
                input_selector = f"{input_tag}[contenteditable=\"{contenteditable}\"]" if contenteditable else f"{input_tag}[contenteditable]"
                if input_tag == "pre" and "edit" in input_class.split() and contenteditable:
                    input_selector = f"pre[contenteditable=\"{contenteditable}\"].edit"
                input_candidates.append(
                    {
                        "index": 0,
                        "selector": input_selector,
                        "text": self.chat_input.text,
                        "tag": input_tag,
                        "class": input_class,
                        "placeholder": self.chat_input.attrs.get("placeholder", ""),
                        "role": "textbox",
                        "contenteditable": contenteditable,
                        "visible": True,
                        "enabled": True,
                        "x": self.chat_input.rect["left"],
                        "y": self.chat_input.rect["top"],
                        "w": self.chat_input.rect["width"],
                        "h": self.chat_input.rect["height"],
                        "bounding_box": {
                            "x": self.chat_input.rect["left"],
                            "y": self.chat_input.rect["top"],
                            "width": self.chat_input.rect["width"],
                            "height": self.chat_input.rect["height"],
                        },
                        "accepted": True,
                        "reason": "accepted_editable",
                    }
                )
            send_candidates = []
            if send_available:
                send_candidates.append(
                    {
                        "index": 0,
                        "selector": "button.send-btn",
                        "text": self.send_button.text,
                        "tag": "button",
                        "class": self.send_button.attrs.get("class", ""),
                        "visible": True,
                        "enabled": True,
                        "x": self.send_button.rect["left"],
                        "y": self.send_button.rect["top"],
                        "w": self.send_button.rect["width"],
                        "h": self.send_button.rect["height"],
                        "bounding_box": {
                            "x": self.send_button.rect["left"],
                            "y": self.send_button.rect["top"],
                            "width": self.send_button.rect["width"],
                            "height": self.send_button.rect["height"],
                        },
                        "accepted": True,
                        "reason": "accepted_send_text",
                    }
                )
            return {
                "url": f"https://air.1688.com/frame{self.frame_path[-1]}.html" if self.frame_path else self.current_url,
                "title": f"frame {self.frame_path[-1]}" if self.frame_path else self.title,
                "bodyTextSample": self.chat_input.text if input_available else "",
                "textareaCount": 0,
                "inputCount": 0,
                "contenteditableCount": 1 if input_available else 0,
                "roleTextboxCount": 1 if input_available else 0,
                "iframeCount": self.iframe_count if self.frame_path == () else 0,
                "placeholderTextFound": input_available,
                "sendTextFound": send_available,
                "visibleButtonTexts": [self.send_button.text] if send_available else [],
                "inputCandidates": input_candidates,
                "sendButtonCandidates": send_candidates,
            }
        if "visible_1688_targeted_composer" in script:
            if self._chat_input_available_in_current_frame():
                contenteditable = self.chat_input.attrs.get("contenteditable", "true")
                input_tag = self.chat_input.tag_name.lower()
                input_class = self.chat_input.attrs.get("class", "")
                input_selector = f"{input_tag}[contenteditable=\"{contenteditable}\"]"
                if input_tag == "pre" and "edit" in input_class.split() and contenteditable:
                    input_selector = f"pre[contenteditable=\"{contenteditable}\"].edit"
                method = (
                    "frame_contenteditable_composer"
                    if self.frame_path and (contenteditable == "plaintext-only" or (input_tag == "pre" and "edit" in input_class.split()))
                    else "placeholder_nearest_editable"
                )
                return {
                    "element": self.chat_input,
                    "method": method,
                    "selector": input_selector,
                    "text": self.chat_input.text,
                    "rect": self.chat_input.rect,
                    "score": 340,
                    "clickedPlaceholderArea": False,
                    "active": {},
                }
            if self.coordinate_composer_available and self.frame_path == self.chat_input_frame_path:
                self.active_element = self.chat_input
                return {
                    "element": self.chat_input,
                    "method": "coordinate_composer_click",
                    "text": self.chat_input.text,
                    "rect": self.chat_input.rect,
                    "score": 260,
                    "clickX": 180,
                    "clickY": 724,
                    "clickedPlaceholderArea": True,
                    "active": {},
                }
            return None
        if "visible_1688_placeholder_nearest_editable" in script:
            if not self._chat_input_available_in_current_frame():
                return None
            return {
                "element": self.chat_input,
                "method": "placeholder_nearest_editable",
                "text": self.chat_input.text,
                "rect": self.chat_input.rect,
                "score": 300,
            }
        if "visible_1688_bottom_editable" in script:
            if not self._chat_input_available_in_current_frame():
                return None
            return {
                "element": self.chat_input,
                "method": "bottom_editable",
                "text": self.chat_input.text,
                "rect": self.chat_input.rect,
                "score": 200,
            }
        if "visible_1688_bottom_send_button" in script:
            if not self._send_button_available_in_current_frame():
                return {
                    "element": None,
                    "candidates": [
                        {
                            "text": self.send_link_button.text,
                            "x": self.send_link_button.rect["left"],
                            "y": self.send_link_button.rect["top"],
                            "w": self.send_link_button.rect["width"],
                            "h": self.send_link_button.rect["height"],
                        }
                    ],
                    "selectedText": "",
                }
            return {
                "element": self.send_button,
                "method": "bottom_send_button",
                "selector": "button.send-btn",
                "className": self.send_button.attrs.get("class", ""),
                "text": self.send_button.text,
                "rect": self.send_button.rect,
                "enabled": True,
                "disabledState": {"disabled": False, "reason": ""},
                "score": 300,
                "candidates": [
                    {
                        "index": 0,
                        "selector": "button.send-link",
                        "text": self.send_link_button.text,
                        "tag": "button",
                        "class": self.send_link_button.attrs.get("class", ""),
                        "x": self.send_link_button.rect["left"],
                        "y": self.send_link_button.rect["top"],
                        "w": self.send_link_button.rect["width"],
                        "h": self.send_link_button.rect["height"],
                        "accepted": False,
                        "reason": "rejected_send_link",
                        "rejected_reason": "rejected_send_link",
                    },
                    {
                        "index": 1,
                        "selector": "button.send-btn",
                        "text": self.send_button.text,
                        "tag": "button",
                        "class": self.send_button.attrs.get("class", ""),
                        "disabled": False,
                        "disabled_reason": "",
                        "x": self.send_button.rect["left"],
                        "y": self.send_button.rect["top"],
                        "w": self.send_button.rect["width"],
                        "h": self.send_button.rect["height"],
                        "accepted": True,
                        "reason": "accepted_send_text_near_composer",
                        "rejected_reason": "",
                    },
                ],
                "selectedText": self.send_button.text,
            }
        if "visible_1688_active_element_debug" in script:
            active = self.active_element
            if active is None:
                return {"tag": "", "contenteditable": "", "role": "", "className": ""}
            return {
                "tag": active.tag_name.lower(),
                "contenteditable": active.attrs.get("contenteditable", ""),
                "role": active.attrs.get("role", ""),
                "className": active.attrs.get("class", ""),
            }
        if "visible_1688_send_button_disabled_state" in script:
            class_name = self.send_button.attrs.get("class", "")
            return {"disabled": "disabled" in class_name, "reason": "disabled_class" if "disabled" in class_name else ""}
        if "const active = document.activeElement" in script and isinstance(element, FakeElement):
            return self.active_element is element
        if "visible_1688_coordinate_composer_click" in script:
            self.active_element = self.chat_input
            self.chat_input.clicked = True
            return True
        if "visible_1688_inserted_text_location" in script:
            message = str(args[1]) if len(args) > 1 else ""
            if self.active_element is not None and message in self.active_element.value:
                return "active_element"
            if message in "\n".join(self.sent_messages):
                return "body_text"
            if message in self.chat_input.value:
                return "composer_area"
            return "none"
        if "visible_1688_outgoing_snapshot" in script:
            messages = list(self.initial_outgoing_messages)
            if self.sent_messages:
                if self.outgoing_message_text is not None:
                    messages.extend([self.outgoing_message_text for _ in self.sent_messages])
                else:
                    messages.extend(self.sent_messages)
            return {"count": len(messages), "lastText": messages[-1] if messages else "", "texts": messages}
        if ".ww_message.self" in script and "last" not in script:
            return self.outgoing_message_text if self.outgoing_message_text is not None else (self.sent_messages[-1] if self.sent_messages else "")
        if "window.scrollBy" in script:
            return None
        if "getBoundingClientRect" in script and isinstance(element, FakeElement):
            return element.rect
        if "isContentEditable" in script and "return false" in script and isinstance(element, FakeElement):
            tag = element.tag_name.lower()
            contenteditable = element.attrs.get("contenteditable", "").lower()
            return bool(contenteditable in {"true", "plaintext-only"} or element.attrs.get("role") == "textbox" or tag in {"textarea", "input"})
        if "window.innerWidth" in script:
            return {"width": 800, "height": 900}
        if "tagName" in script and isinstance(element, FakeElement):
            return element.tag_name
        if "outerHTML" in script and isinstance(element, FakeElement):
            return f"<{element.tag_name}>{element.text or element.value}</{element.tag_name}>"
        if "isContentEditable" in script and "return el.innerText" in script and isinstance(element, FakeElement):
            return element.value or element.text
        if "const value = arguments[1]" in script and isinstance(element, FakeElement):
            if not self.message_insert_succeeds and element is self.chat_input:
                return True
            element.value = self.inserted_text_override if self.inserted_text_override is not None else str(args[1])
            return True
        if "el.textContent = ''" in script and isinstance(element, FakeElement):
            element.value = ""
            return None
        if "arguments[0].click" in script and isinstance(element, FakeElement):
            element.click()
            return None
        if "document.querySelectorAll" in script:
            message = str(args[1]) if len(args) > 1 else ""
            return message in self.sent_messages
        if "document.body" in script:
            return "\n".join(self.sent_messages)
        return None

    def execute_cdp_cmd(self, command: str, params: dict[str, object]) -> object:
        if command == "Input.insertText":
            if self.active_element is not None and self.message_insert_succeeds:
                self.active_element.value += (
                    self.inserted_text_override
                    if self.inserted_text_override is not None
                    else str(params.get("text") or "")
                )
            return {}
        if command == "Input.dispatchMouseEvent":
            if params.get("type") == "mouseReleased":
                x = float(params.get("x") or 0.0)
                y = float(params.get("y") or 0.0)
                self.web_version_coordinate_fallback_attempt_count += 1
                self.web_version_coordinate_fallback_points.append((x, y))
                success_point = self.web_version_coordinate_raw_success_point
                point_matches = success_point is None or (x, y) == success_point
                rejected_product_text = any(
                    marker in self.web_version_coordinate_element_text
                    for marker in ("300+\u4eba\u5df2\u52a0\u8d2d", "\u6ee150\u51cf5\u5238")
                )
                if (
                    self.web_version_popup_visible
                    and self.web_version_coordinate_fallback_available
                    and point_matches
                    and not rejected_product_text
                ):
                    self.web_version_popup_visible = False
                    self.web_version_selected = True
                    self.web_version_button_click_count += 1
                    self.web_version_coordinate_fallback_click_count += 1
                    self.web_version_button_clicks.append(self.web_version_coordinate_click_text)
            return {}
        return {}

    def execute_async_script(self, script: str, *args: object) -> object:
        if "navigator.clipboard.writeText" in script:
            self._codex_clipboard_text = str(args[0]) if args else ""
            return True
        return None

    def quit(self) -> None:
        self.quit_called = True


class FakeWebDriverWait:
    def __init__(self, driver: FakeDriver, timeout: int) -> None:
        self.driver = driver
        self.timeout = timeout

    def until(self, condition: object) -> object:
        result = condition(self.driver)
        if result:
            return result
        raise FakeTimeoutException()


class FakeExpectedConditions:
    @staticmethod
    def element_to_be_clickable(locator: tuple[str, str]) -> object:
        def condition(driver: FakeDriver) -> FakeElement | bool:
            if locator in hello_module.CHAT_ENTRY_LOCATORS:
                return driver.chat_button if driver.chat_button_available else False
            if locator in hello_module.SEND_BUTTON_LOCATORS:
                return driver.send_button if driver.send_button_available else False
            return False

        return condition

    @staticmethod
    def visibility_of_element_located(locator: tuple[str, str]) -> object:
        def condition(driver: FakeDriver) -> FakeElement | bool:
            if locator in hello_module.CHAT_INPUT_LOCATORS:
                return driver.chat_input if driver.chat_input_available else False
            return False

        return condition


class FakeActionChains:
    def __init__(self, driver: FakeDriver) -> None:
        self.driver = driver
        self._events: list[tuple[str, object | None]] = []
        self._target: FakeElement | None = None
        self._click_requested = False

    def move_by_offset(self, _: int, __: int) -> FakeActionChains:
        return self

    def move_to_element(self, element: FakeElement) -> FakeActionChains:
        self._target = element
        return self

    def click(self) -> FakeActionChains:
        self._click_requested = True
        return self

    def send_keys(self, *keys: object) -> FakeActionChains:
        for key in keys:
            self._events.append(("key", key))
        return self

    def key_down(self, key: object) -> FakeActionChains:
        self._events.append(("down", key))
        return self

    def key_up(self, key: object) -> FakeActionChains:
        self._events.append(("up", key))
        return self

    def pause(self, _: float) -> FakeActionChains:
        return self

    def perform(self) -> None:
        self.driver.mouse_actions_performed = True
        if self._click_requested and self._target is not None:
            self._target.click()
        active = self.driver.active_element
        if active is None:
            return
        if active is self.driver.chat_input and not self.driver.message_insert_succeeds:
            return
        control_down = False
        for event, key in self._events:
            if event == "down" and key == hello_module.Keys.CONTROL:
                control_down = True
                continue
            if event == "up" and key == hello_module.Keys.CONTROL:
                control_down = False
                continue
            if event != "key":
                continue
            if control_down and str(key).lower() == "a":
                continue
            if control_down and str(key).lower() == "v":
                active.value += (
                    self.driver.inserted_text_override
                    if self.driver.inserted_text_override is not None
                    else self.driver._codex_clipboard_text
                )
                continue
            if key == hello_module.Keys.BACKSPACE:
                active.value = ""
                continue
            active.value += (
                self.driver.inserted_text_override
                if self.driver.inserted_text_override is not None
                else str(key)
            )


def _patch_fake_selenium(monkeypatch: pytest.MonkeyPatch, fake_driver: FakeDriver) -> FakeChromeOptions:
    fake_options = FakeChromeOptions()
    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=lambda: fake_options,
            Chrome=lambda **kwargs: fake_driver.start(**kwargs),
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")
    return fake_options


def _set_fake_driver_on_chat_page(
    fake_driver: FakeDriver,
    chat_url: str = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
) -> str:
    fake_driver.current_url = chat_url
    fake_driver.title = "1688 chat"
    fake_driver.handle_urls[fake_driver.active_handle] = chat_url
    fake_driver.handle_titles[fake_driver.active_handle] = fake_driver.title
    return chat_url


def test_read_only_1688_reply_checker_navigates_to_raw_chat_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
        "?sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%2C%22offerId%22%3A%22624940568962%22%7D"
    )
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", "true")

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        raw_chat_url,
        str(tmp_path / "profile"),
        "624940568962",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert fake_driver.visited_urls == [raw_chat_url]
    assert fake_driver.window_handles == ["main", "product1"]
    assert fake_driver.active_handle == "product1"
    assert fake_driver.handle_urls["product1"] == raw_chat_url
    assert "visible_1688_read_only_focus_tab" in "\n".join(fake_driver.scripts)
    assert result.raw_url_loaded is True
    assert result.navigation_started is True
    assert result.current_url_raw_for_validation == raw_chat_url
    assert "REDACTED" not in (result.current_url_raw_for_validation or "")
    assert result.strict_chat_url_valid is True
    assert result.chat_opened is True
    assert "read_only_window_handles_before_navigation=['main']" in output
    assert "read_only_active_handle_before_navigation=main" in output
    assert "read_only_selected_handle_reason=fresh_dedicated_tab" in output
    assert "read_only_fresh_tab_created=true" in output
    assert "read_only_active_handle_after_navigation=product1" in output
    assert "read_only_raw_chat_url_loaded_in_selected_handle=true" in output
    assert "handle=main url=" in output
    assert f"handle=product1 url={raw_chat_url}" in output
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False


def test_read_only_1688_reply_checker_reopens_fresh_tab_once_when_contact_is_not_selected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(iframe_count=1)
    _patch_fake_selenium(monkeypatch, fake_driver)
    supplier_message = SimpleNamespace(text="\u53ef\u4ee5")
    read_results = iter(
        [
            (
                [],
                [],
                {"supplier": 0, "user": 0},
                hello_module.ChatReadinessResult(
                    False,
                    reason="conversation_not_selected",
                    current_contact_selected=False,
                    central_message_area_found=False,
                    chat_history_loaded=False,
                ),
            ),
            (
                [supplier_message],
                [supplier_message],
                {"supplier": 1, "user": 0},
                hello_module.ChatReadinessResult(
                    True,
                    reason="ready",
                    conversation_present=True,
                    current_contact_selected=False,
                    central_message_area_found=True,
                    chat_history_loaded=True,
                ),
            ),
        ]
    )
    monkeypatch.setattr(
        hello_module,
        "_read_saved_1688_chat_messages_with_retry",
        lambda *args, **kwargs: next(read_results),
    )

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        raw_chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.latest_supplier_messages == [supplier_message]
    assert fake_driver.visited_urls == [raw_chat_url, raw_chat_url]
    assert fake_driver.window_handles == ["main", "product1", "product2"]
    assert fake_driver.active_handle == "product2"
    assert fake_driver.handle_urls["product2"] == raw_chat_url
    assert "read_only_selected_handle_reason=fresh_tab_for_retry" in output
    assert "read_only_retry_attempted=true" in output
    assert "read_only_readiness_reason_after_retry=ready" in output
    assert "read_only_result=reply_found" in output
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False


def test_read_only_1688_reply_checker_visible_close_after_read_quits_driver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)
    terminated: list[int] = []
    monkeypatch.setattr(
        hello_module,
        "_terminate_browser_profile_processes",
        lambda processes: tuple(terminated.extend(process.process_id for process in processes) or ()),
    )
    monkeypatch.setenv("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", "true")
    monkeypatch.setenv("KEEP_1688_BROWSER_OPEN", "true")
    monkeypatch.setenv("CLOSE_1688_BROWSER_ON_SUCCESS", "false")
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
        True,
        False,
    )

    assert result.success is True
    assert fake_driver.quit_called is True
    assert fake_driver not in hello_module._OPEN_MANUAL_AUTH_DRIVERS
    assert terminated == []


def test_read_only_1688_reply_checker_keeps_browser_open_when_configured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", "false")
    monkeypatch.setenv("KEEP_1688_BROWSER_OPEN", "true")
    monkeypatch.setenv("CLOSE_1688_BROWSER_ON_SUCCESS", "true")
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
        True,
        False,
    )

    assert result.success is True
    assert fake_driver.quit_called is False
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == [fake_driver]
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


def test_read_only_1688_reply_checker_failure_after_driver_creation_quits_driver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setenv("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", "false")
    monkeypatch.delenv("KEEP_1688_BROWSER_OPEN", raising=False)
    monkeypatch.setenv("CLOSE_1688_BROWSER_ON_SUCCESS", "true")
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())
    monkeypatch.setattr(
        hello_module,
        "_open_read_only_chat_in_dedicated_tab",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("chat open exploded")),
    )

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    assert result.success is False
    assert result.error == "RuntimeError"
    assert fake_driver.quit_called is True


def test_read_only_1688_reply_checker_close_after_read_uses_fresh_driver_each_tick(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    drivers = [
        FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}]),
        FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}]),
    ]
    created: list[FakeDriver] = []

    def chrome(**kwargs: object) -> FakeDriver:
        driver = drivers[len(created)]
        created.append(driver)
        return driver.start(**kwargs)

    monkeypatch.setattr(hello_module, "SELENIUM_IMPORT_ERROR", None)
    monkeypatch.setattr(hello_module, "TimeoutException", FakeTimeoutException)
    monkeypatch.setattr(hello_module, "WebDriverException", FakeWebDriverException)
    monkeypatch.setattr(
        hello_module,
        "uc",
        SimpleNamespace(
            ChromeOptions=FakeChromeOptions,
            Chrome=chrome,
        ),
    )
    monkeypatch.setattr(hello_module, "WebDriverWait", FakeWebDriverWait)
    monkeypatch.setattr(hello_module, "EC", FakeExpectedConditions)
    monkeypatch.setattr(hello_module, "ActionChains", FakeActionChains)
    monkeypatch.setattr(hello_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(hello_module.random, "uniform", lambda start, stop: start)
    monkeypatch.setattr(hello_module.random, "randint", lambda start, stop: start)
    monkeypatch.setenv("VISIBLE_1688_AUTOMATION", "true")
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()

    first = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
        True,
        True,
    )
    second = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
        True,
        True,
    )

    assert first.success is True
    assert second.success is True
    assert created == drivers
    assert created[0] is not created[1]
    assert all(driver.quit_called for driver in drivers)
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []


def test_read_only_1688_reply_checker_rejects_about_blank_without_reading(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(current_url_after_get="about:blank", incoming_messages=[{"text": "\u53ef\u4ee5"}])
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        0.01,
        0.01,
        0.01,
    )

    assert result.success is False
    assert result.chat_opened is False
    assert result.error == "about_blank"
    assert result.messages == []
    assert result.current_url_raw_for_validation == "about:blank"
    assert "visible_1688_read_only_message_scan" not in fake_driver.scripts


def test_read_only_1688_reply_checker_rejects_product_url_without_reading(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(current_url_after_get="https://detail.1688.com/offer/123.html", incoming_messages=[{"text": "\u53ef\u4ee5"}])
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        0.01,
        0.01,
        0.01,
    )

    assert result.success is False
    assert result.chat_opened is False
    assert result.error == "product_url"
    assert result.current_url_raw_host == "detail.1688.com"
    assert result.current_url_raw_path == "/offer/123.html"
    assert result.messages == []
    assert "visible_1688_read_only_message_scan" not in fake_driver.scripts


def test_read_only_1688_reply_checker_accepts_matching_air_chat_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.chat_opened is True
    assert result.strict_chat_url_valid is True
    assert result.chat_ui_ready is True
    assert result.no_contact_visible is False
    assert result.conversation_present is True
    assert result.current_contact_selected is True
    assert result.chat_history_loaded is True
    assert result.central_message_area_found is True
    assert result.final_readiness_reason == "ready"
    assert [message.text for message in result.messages] == ["\u53ef\u4ee5"]
    assert result.latest_supplier_messages[-1].text == "\u53ef\u4ee5"
    assert "read_only_result=reply_found" in output


def test_read_only_contact_block_ui_only_no_contact_without_real_messages() -> None:
    readiness = hello_module.ChatReadinessResult(
        ready=False,
        reason="no_contact_visible",
        no_contact_visible=True,
        conversation_present=True,
        current_contact_selected=False,
        chat_history_loaded=True,
        central_message_area_found=True,
    )

    reason = hello_module._read_only_contact_block_reason(
        readiness,
        counts={"supplier": 0, "user": 0, "system": 1},
    )

    assert reason == "current_contact_not_selected"


def test_loaded_real_conversation_ignores_stale_no_contact_with_supplier_messages() -> None:
    readiness = hello_module.ChatReadinessResult(
        ready=True,
        reason="ready",
        no_contact_visible=True,
        conversation_present=True,
        current_contact_selected=False,
        chat_history_loaded=True,
        central_message_area_found=True,
    )

    reason = hello_module._read_only_contact_block_reason(
        readiness,
        counts={"supplier": 1, "user": 0},
    )

    assert reason is None


def test_loaded_real_conversation_ignores_false_contact_selection_with_own_messages() -> None:
    readiness = hello_module.ChatReadinessResult(
        ready=True,
        reason="ready",
        conversation_present=True,
        current_contact_selected=False,
        chat_history_loaded=True,
        central_message_area_found=True,
    )

    reason = hello_module._read_only_contact_block_reason(
        readiness,
        counts={"supplier": 0, "user": 1},
    )

    assert reason is None


def test_read_only_contact_block_false_selection_without_real_messages() -> None:
    readiness = hello_module.ChatReadinessResult(
        ready=False,
        reason="conversation_not_selected",
        conversation_present=False,
        current_contact_selected=False,
        chat_history_loaded=False,
        central_message_area_found=False,
    )

    reason = hello_module._read_only_contact_block_reason(
        readiness,
        counts={"supplier": 0, "user": 0},
    )

    assert reason == "current_contact_not_selected"


@pytest.mark.parametrize(
    "no_contact_text",
    [
        "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba",
        "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
    ],
)
def test_read_only_1688_reply_checker_reports_chat_not_loaded_when_no_contact_selected(
    no_contact_text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        chat_reconnect_visible=True,
        chat_no_contact_visible=True,
        incoming_messages=[{"text": no_contact_text, "sender_guess": "supplier"}],
        read_only_conversation_present=False,
        read_only_current_contact_selected=False,
        read_only_central_message_area_found=False,
        read_only_chat_history_loaded=False,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.chat_opened is True
    assert result.error == "current_contact_not_selected"
    assert result.no_contact_visible is True
    assert result.current_contact_selected is False
    assert result.final_readiness_reason == "current_contact_not_selected"
    assert result.messages == []
    assert result.latest_supplier_messages == []
    assert result.supplier_messages_count == 0
    assert "read_only_result=chat_not_loaded" in output
    assert "read_only_result=reply_found" not in output
    assert fake_driver.contact_click_count == 0
    assert fake_driver.reconnect_click_count == 0
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False


def test_read_only_1688_reply_checker_treats_login_ui_as_login_required(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    login_ui_text = (
        "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 "
        "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7 \u767b\u5f55 "
        "\u4f7f\u7528 1688 / \u6dd8\u5b9dApp \u626b\u7801\u767b\u5f55"
    )
    fake_driver = FakeDriver(
        iframe_count=1,
        page_body_text=login_ui_text,
        incoming_messages=[{"text": login_ui_text, "sender_guess": "supplier"}],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "login_required"
    assert result.manual_required is True
    assert result.messages == []
    assert result.latest_supplier_messages == []
    assert result.supplier_messages_count == 0
    assert "read_only_result=login_required" in output
    assert "read_only_result=reply_found" not in output
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False


def test_read_only_1688_reply_checker_allows_stale_no_contact_when_real_own_history_loaded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        chat_reconnect_visible=True,
        chat_no_contact_visible=True,
        initial_outgoing_messages=["planned Chinese message"],
        read_only_conversation_present=True,
        read_only_current_contact_selected=False,
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        "planned Chinese message",
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.chat_opened is True
    assert result.error is None
    assert result.chat_ui_ready is True
    assert result.no_contact_visible is True
    assert result.reconnect_visible is True
    assert result.conversation_present is True
    assert result.current_contact_selected is False
    assert result.central_message_area_found is True
    assert result.chat_history_loaded is True
    assert result.final_readiness_reason == "ready"
    assert result.latest_supplier_messages == []
    assert result.own_messages_count == 1
    assert result.supplier_messages_count == 0
    assert "read_only_result=chat_not_loaded" not in output
    assert "read_only_result=no_new_reply" in output
    assert "read_only_loaded_by_central_history=true" in output
    assert "read_only_loaded_override_no_contact=true" in output
    assert fake_driver.contact_click_count == 0
    assert fake_driver.reconnect_click_count == 0
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False


def test_read_only_1688_reply_checker_allows_false_contact_selection_with_real_supplier_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    supplier_text = "\u53ef\u4ee5"
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[{"text": supplier_text, "sender_guess": "supplier"}],
        read_only_current_contact_selected=False,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.error is None
    assert result.current_contact_selected is False
    assert [message.text for message in result.messages] == [supplier_text]
    assert [message.text for message in result.latest_supplier_messages] == [supplier_text]
    assert result.supplier_messages_count == 1
    assert result.final_readiness_reason == "ready"
    assert "read_only_supplier_message_count=1" in output
    assert "read_only_result=chat_not_loaded" not in output
    assert "read_only_result=reply_found" in output


def test_read_only_1688_reply_checker_no_selected_contact_without_messages_is_chat_not_loaded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        read_only_conversation_present=False,
        read_only_current_contact_selected=False,
        read_only_central_message_area_found=False,
        read_only_chat_history_loaded=False,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "current_contact_not_selected"
    assert result.current_contact_selected is False
    assert result.messages == []
    assert result.latest_supplier_messages == []
    assert result.final_readiness_reason == "current_contact_not_selected"
    assert "read_only_result=chat_not_loaded" in output
    assert "read_only_result=no_new_reply" not in output


@pytest.mark.parametrize("visible_state", ["loading", "reconnect"])
def test_read_only_1688_reply_checker_no_selected_contact_with_loading_state_is_chat_not_loaded(
    visible_state: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        chat_loading_visible=visible_state == "loading",
        chat_reconnect_visible=visible_state == "reconnect",
        read_only_conversation_present=False,
        read_only_current_contact_selected=False,
        read_only_central_message_area_found=False,
        read_only_chat_history_loaded=False,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "current_contact_not_selected"
    assert result.current_contact_selected is False
    assert result.loading_chat_visible is (visible_state == "loading")
    assert result.reconnect_visible is (visible_state == "reconnect")
    assert result.final_readiness_reason == "current_contact_not_selected"
    assert "read_only_result=chat_not_loaded" in output


def test_read_only_1688_reply_checker_selected_contact_without_new_messages_is_no_new_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(iframe_count=1)
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.error is None
    assert result.current_contact_selected is True
    assert result.messages == []
    assert result.latest_supplier_messages == []
    assert result.final_readiness_reason == "ready"
    assert "read_only_result=no_new_reply" in output


@pytest.mark.parametrize(
    ("expected_result", "driver_kwargs", "last_sent_message"),
    [
        (
            "chat_not_loaded",
            {
                "chat_no_contact_visible": True,
                "chat_reconnect_visible": True,
                "read_only_conversation_present": False,
                "read_only_current_contact_selected": False,
                "read_only_central_message_area_found": False,
                "read_only_chat_history_loaded": False,
            },
            None,
        ),
        (
            "no_new_reply",
            {"initial_outgoing_messages": ["planned Chinese message"]},
            "planned Chinese message",
        ),
        (
            "reply_found",
            {"incoming_messages": [{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}]},
            None,
        ),
    ],
)
def test_read_only_candidate_diagnostics_are_saved_for_each_final_read_path(
    expected_result: str,
    driver_kwargs: dict[str, object],
    last_sent_message: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    fake_driver = FakeDriver(iframe_count=1, **driver_kwargs)
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        last_sent_message,
        80,
        1.0,
        0.01,
        0.01,
        diagnostic_task_id=2,
    )

    actual_result = (
        "reply_found"
        if result.latest_supplier_messages
        else "no_new_reply"
        if result.success
        else "chat_not_loaded"
    )
    assert actual_result == expected_result

    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_read_only_chat_candidates_task_2.json"
    payload = json.loads(diagnostics_path.read_text(encoding="utf-8"))
    assert payload["task_id"] == 2
    assert isinstance(payload["candidates"], list)
    if expected_result != "chat_not_loaded":
        assert payload["candidates"]
        required_fields = {
            "raw_text",
            "cleaned_text",
            "selector",
            "class",
            "tag",
            "source",
            "frame_path",
            "frame_url",
            "rect",
            "viewport_width",
            "viewport_height",
            "candidate_zone",
            "inside_central_chat",
            "accepted",
            "rejection_reason",
            "direction",
        }
        assert required_fields <= payload["candidates"][0].keys()


@pytest.mark.parametrize(
    "marker",
    [
        "\u041f\u0440\u043e\u043a\u0440\u0443\u0442\u0438\u0442\u0435 \u0432\u043d\u0438\u0437 \u0438\u043b\u0438 \u043d\u0430\u0436\u043c\u0438\u0442\u0435 \u0437\u0434\u0435\u0441\u044c, \u0447\u0442\u043e\u0431\u044b \u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u0431\u043e\u043b\u044c\u0448\u0435",
        "Scroll down or click here to load more",
        "\u67e5\u770b\u66f4\u591a",
        "\u52a0\u8f7d\u66f4\u591a",
    ],
)
def test_read_only_1688_reply_checker_ignores_history_load_more_markers(
    marker: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    own_message = "\u60a8\u597d\uff0c\u6211\u5bf9\u8fd9\u4e2a\u4ea7\u54c1\u611f\u5174\u8da3\uff0c\u8bf7\u95ee\u5982\u679c\u8ba2\u8d2d10\u4e2a\uff0c\u4ef7\u683c\u662f\u591a\u5c11\uff1f\u53e6\u5916\u53d1\u8d27\u65f6\u95f4\u548c\u8fd0\u8d39\u5982\u4f55\u8ba1\u7b97\uff1f\u8c22\u8c22\u3002"
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        initial_outgoing_messages=[own_message],
        incoming_messages=[{"text": marker, "sender_guess": "supplier"}],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        own_message,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.latest_supplier_messages == []
    assert [message.text for message in result.messages] == [own_message]
    assert result.own_messages_count == 1
    assert result.supplier_messages_count == 0
    assert "ignored_ui_candidate" in output
    assert "reason=history_load_more_marker" in output


def test_read_only_1688_reply_checker_ignores_feedback_rating_widget_with_supplier_messages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    own_message = "您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。"
    welcome = "亲，欢迎光临，请问有什么可以帮您的吗?"
    lowest = "最低价啊哈"
    feedback = "期待您的真实反馈 很不满 不满 一般 满意 很满意"
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        initial_outgoing_messages=[own_message],
        incoming_messages=[
            {"text": welcome, "sender_guess": "supplier"},
            {"text": lowest, "sender_guess": "supplier"},
            {"text": feedback, "sender_guess": "supplier"},
        ],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        own_message,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert [message.text for message in result.latest_supplier_messages] == [welcome, lowest]
    assert [message.text for message in result.messages] == [own_message, welcome, lowest]
    assert result.own_messages_count == 1
    assert result.supplier_messages_count == 2
    assert result.ignored_feedback_marker_count == 1
    assert "ignored_ui_candidate" in output
    assert "reason=feedback_rating_marker" in output
    assert "read_only_real_supplier_message_count=2" in output
    assert "read_only_ignored_feedback_marker_count=1" in output
    assert feedback not in [message.text for message in result.latest_supplier_messages]


def test_read_only_1688_reply_checker_removes_supplier_metadata_from_container(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    supplier_message = "最低价啊哈"
    polluted = "\n".join(
        [
            "瑞安男鞋实力商家 2026-06-19 05:29:28",
            "瑞安男鞋实力商家",
            supplier_message,
        ]
    )
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[{"text": polluted, "sender_guess": "supplier"}],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert [message.text for message in result.latest_supplier_messages] == [supplier_message]
    assert [message.text for message in result.messages] == [supplier_message]
    assert result.supplier_messages_count == 1
    assert "ignored_ui_candidate" in output
    assert "reason=message_metadata" in output
    assert "read_only_clean_supplier_message_count=1" in output


def test_read_only_1688_reply_checker_removes_browser_translation_duplicate_line(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    supplier_message = "最低价啊哈"
    polluted = f"{supplier_message}\nСамая низкая цена, ха-ха!"
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[{"text": polluted, "sender_guess": "supplier"}],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert [message.text for message in result.latest_supplier_messages] == [supplier_message]
    assert [message.text for message in result.messages] == [supplier_message]
    assert "Самая низкая цена" not in [message.text for message in result.messages]
    assert "ignored_ui_candidate" in output
    assert "reason=browser_translation_duplicate" in output
    assert "browser_translation_fallback_kept" not in output
    assert "read_only_clean_supplier_message_count=1" in output


def _browser_translation_fallback_raw_message(
    translated_text: str,
    *,
    sender_guess: str = "supplier",
    candidate_zone: str = "central_chat",
    message_type: str = "message",
    class_name: str = "message-item-line incoming",
    original_text: str = "\u745e\u5b89\u7537\u978b\u5b9e\u529b\u5546\u5bb6",
) -> dict[str, object]:
    return {
        "text": f"{original_text}\n{translated_text}",
        "sender_guess": sender_guess,
        "candidate_zone": candidate_zone,
        "message_type": message_type,
        "className": class_name,
    }


def test_read_only_1688_reply_checker_keeps_translated_supplier_when_original_not_captured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    translated_text = (
        "\u041c\u044b \u043c\u043e\u0436\u0435\u043c \u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440 \u0442\u043e\u043b\u044c\u043a\u043e \u043d\u0430 \u0432\u0430\u0448 \u043f\u0435\u0440\u0435\u0433\u0440\u0443\u0437\u043e\u0447\u043d\u044b\u0439 \u0441\u043a\u043b\u0430\u0434, "
        "\u043d\u043e \u043d\u0435 \u043c\u043e\u0436\u0435\u043c \u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0435\u0433\u043e \u043d\u0430\u043f\u0440\u044f\u043c\u0443\u044e \u0432 \u041a\u0430\u0437\u0430\u0445\u0441\u0442\u0430\u043d."
    )
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[_browser_translation_fallback_raw_message(translated_text)],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert [message.text for message in result.messages] == [translated_text]
    assert [message.text for message in result.latest_supplier_messages] == [translated_text]
    assert result.supplier_messages_count == 1
    assert result.own_messages_count == 0
    assert "reason=message_metadata" in output
    assert "browser_translation_fallback_kept" in output
    assert "read_only_result=reply_found" in output


def test_read_only_1688_reply_checker_translated_supplier_overrides_stale_no_contact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    translated_text = "\u041e\u043a\u043e\u043b\u043e 300 \u0433 \u0437\u0430 \u0448\u0442\u0443\u043a\u0443."
    fake_driver = FakeDriver(
        iframe_count=1,
        chat_no_contact_visible=True,
        read_only_current_contact_selected=False,
        incoming_messages=[_browser_translation_fallback_raw_message(translated_text)],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.error is None
    assert result.no_contact_visible is True
    assert result.current_contact_selected is False
    assert [message.text for message in result.latest_supplier_messages] == [translated_text]
    assert result.supplier_messages_count == 1
    assert "read_only_result=chat_not_loaded" not in output
    assert "read_only_result=reply_found" in output


def test_read_only_1688_reply_checker_only_translated_own_history_is_no_new_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    translated_text = "\u041a\u0430\u043a\u0430\u044f \u0446\u0435\u043d\u0430 \u0437\u0430 100 \u0448\u0442\u0443\u043a?"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[
            _browser_translation_fallback_raw_message(
                translated_text,
                sender_guess="user",
                class_name="message-item-line outgoing",
            )
        ],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert [message.text for message in result.messages] == [translated_text]
    assert result.latest_supplier_messages == []
    assert result.own_messages_count == 1
    assert result.supplier_messages_count == 0
    assert "browser_translation_fallback_kept" in output
    assert "read_only_result=no_new_reply" in output


@pytest.mark.parametrize(
    ("candidate_zone", "message_type", "class_name"),
    [
        ("right_ai_panel", "message", "message-item-line ai-panel"),
        ("input_composer", "message", "composer editor"),
        ("central_chat", "product_card", "message-item-line product-card"),
        ("header", "message", "message-item-line header"),
    ],
)
def test_read_only_1688_reply_checker_does_not_keep_translated_non_message_surfaces(
    candidate_zone: str,
    message_type: str,
    class_name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[
            _browser_translation_fallback_raw_message(
                "\u0422\u043e\u0432\u0430\u0440 \u0433\u043e\u0442\u043e\u0432 \u043a \u043e\u0442\u043f\u0440\u0430\u0432\u043a\u0435.",
                candidate_zone=candidate_zone,
                message_type=message_type,
                class_name=class_name,
            )
        ],
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.messages == []
    assert result.latest_supplier_messages == []
    assert result.supplier_messages_count == 0
    assert "browser_translation_fallback_kept" not in output
    assert "read_only_result=reply_found" not in output


def _browser_translation_message_candidate(
    text: str,
    *,
    sender_guess: str = "supplier",
    candidate_zone: str = "central_chat",
    message_type: str = "message",
    candidate_source: str = "message_dom",
    class_name: str = "message-item-line incoming",
) -> controller_module.BrowserChatMessageCandidate:
    return controller_module.BrowserChatMessageCandidate(
        text=text,
        sender_guess=sender_guess,
        candidate_zone=candidate_zone,
        message_type=message_type,
        candidate_source=candidate_source,
        class_name=class_name,
    )


def test_browser_translation_fallback_keeps_supplier_when_original_not_captured() -> None:
    candidate = _browser_translation_message_candidate(
        "Около 300 г за штуку."
    )

    assert controller_module._should_keep_browser_translation_fallback(
        candidate,
        original_message_captured=False,
    ) is True


def test_browser_translation_fallback_ignores_supplier_when_original_captured() -> None:
    candidate = _browser_translation_message_candidate(
        "Около 300 г за штуку."
    )

    assert controller_module._should_keep_browser_translation_fallback(
        candidate,
        original_message_captured=True,
    ) is False


def test_browser_translation_fallback_keeps_own_message_when_original_not_captured() -> None:
    candidate = _browser_translation_message_candidate(
        "Какая цена за 100 штук?",
        sender_guess="user",
        class_name="message-item-line outgoing",
    )

    assert controller_module._should_keep_browser_translation_fallback(
        candidate,
        original_message_captured=False,
    ) is True


@pytest.mark.parametrize(
    "text",
    [
        "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba",
        "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
        "\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0430 \u0447\u0430\u0442\u0430",
        "\u041f\u0435\u0440\u0435\u043f\u043e\u0434\u043a\u043b\u044e\u0447\u0438\u0442\u044c\u0441\u044f",
    ],
)
def test_browser_translation_fallback_rejects_no_contact_and_connection_ui(text: str) -> None:
    candidate = _browser_translation_message_candidate(text)

    assert controller_module._should_keep_browser_translation_fallback(
        candidate,
        original_message_captured=False,
    ) is False


@pytest.mark.parametrize(
    ("candidate_zone", "message_type", "candidate_source", "class_name"),
    [
        ("right_ai_panel", "message", "message_dom", "message-item-line ai-panel"),
        ("input_composer", "message", "message_dom", "message-item-line composer"),
        ("central_chat", "product_card", "message_dom", "message-item-line product-card"),
        ("header", "message", "message_dom", "message-item-line header"),
        ("central_chat", "message", "text_node", "message-item-line incoming"),
    ],
)
def test_browser_translation_fallback_rejects_non_message_surfaces(
    candidate_zone: str,
    message_type: str,
    candidate_source: str,
    class_name: str,
) -> None:
    candidate = _browser_translation_message_candidate(
        "Товар готов к отправке.",
        candidate_zone=candidate_zone,
        message_type=message_type,
        candidate_source=candidate_source,
        class_name=class_name,
    )

    assert controller_module._should_keep_browser_translation_fallback(
        candidate,
        original_message_captured=False,
    ) is False


def test_loaded_real_conversation_counts_kept_translation_fallback_as_real_message() -> None:
    candidate = _browser_translation_message_candidate(
        "Мы можем отправить товар только на ваш склад."
    )
    kept = [
        candidate
        for candidate in [candidate]
        if controller_module._should_keep_browser_translation_fallback(
            candidate,
            original_message_captured=False,
        )
    ]
    counts = controller_module._chat_message_counts(kept)
    readiness = hello_module.ChatReadinessResult(
        ready=True,
        reason="ready",
        conversation_present=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )

    assert counts["supplier"] == 1
    assert hello_module._has_loaded_real_conversation_evidence(readiness, counts=counts) is True


def test_read_only_1688_reply_checker_ignores_standalone_digit_counters(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[{"text": "1\n2\n3", "sender_guess": "supplier"}],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.latest_supplier_messages == []
    assert result.messages == []
    assert result.supplier_messages_count == 0
    assert "reason=message_metadata" in output
    assert "read_only_clean_supplier_message_count=0" in output


def test_read_only_1688_reply_checker_counts_matching_chinese_message_as_own(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    own_message = "\u60a8\u597d\uff0c\u6211\u5bf9\u8fd9\u4e2a\u4ea7\u54c1\u611f\u5174\u8da3\uff0c\u8bf7\u95ee\u5982\u679c\u8ba2\u8d2d10\u4e2a\uff0c\u4ef7\u683c\u662f\u591a\u5c11\uff1f\u53e6\u5916\u53d1\u8d27\u65f6\u95f4\u548c\u8fd0\u8d39\u5982\u4f55\u8ba1\u7b97\uff1f\u8c22\u8c22\u3002"
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        iframe_count=1,
        incoming_messages=[{"text": own_message, "sender_guess": "supplier"}],
        read_only_central_message_area_found=True,
        read_only_chat_history_loaded=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        own_message,
        80,
        1.0,
        0.01,
        0.01,
    )

    assert result.success is True
    assert result.latest_supplier_messages == []
    assert [message.sender_guess for message in result.messages] == ["user"]
    assert result.own_messages_count == 1
    assert result.supplier_messages_count == 0


def test_read_only_1688_reply_checker_rejects_wrong_offer_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999"
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        0.01,
        0.01,
        0.01,
    )

    assert result.success is False
    assert result.chat_opened is False
    assert result.strict_chat_url_valid is False
    assert result.error == "wrong_offer_id"
    assert result.messages == []


def test_read_only_1688_reply_checker_does_not_click_send_or_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}])
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        "planned outgoing",
        80,
        1.0,
        0.01,
        0.01,
    )

    assert result.success is True
    assert fake_driver.sent_messages == []
    assert fake_driver.chat_input.send_keys_calls == []
    assert fake_driver.send_button.clicked is False
    assert fake_driver.chat_input.clicked is False
    assert fake_driver.contact_click_count == 0
    assert fake_driver.reconnect_click_count == 0


def test_read_only_1688_reply_checker_accepts_late_chat_ui_after_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"
    fake_driver = FakeDriver(
        incoming_messages=[{"text": "\u53ef\u4ee5", "sender_guess": "supplier"}],
        chat_ui_ready_after_checks=3,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_read_1688_chat_messages_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "123",
        None,
        80,
        1.0,
        0.01,
        0.01,
    )

    assert result.success is True
    assert result.chat_opened is True
    assert fake_driver.chat_readiness_check_count >= 3
    assert result.messages


def test_send_message_in_open_chat_extends_low_deadline_before_send_click(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver()
    chat_url = _set_fake_driver_on_chat_page(fake_driver)
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module.send_message_in_open_1688_chat(
        fake_driver,
        "planned Chinese message",
        requested_offer_id="123",
        visible_debug=True,
        flow_deadline=hello_module.time.monotonic() + 0.001,
    )

    output = capsys.readouterr().out
    assert result.success is True
    assert result.result == "sent"
    assert result.supplier_chat_url == chat_url
    assert fake_driver.send_button.clicked is True
    assert fake_driver.sent_messages == ["planned Chinese message"]
    assert "[VISIBLE_1688] send_step_deadline_extended=true" in output
    assert "[VISIBLE_1688] remaining_ms_before_send_click=" in output
    assert "[VISIBLE_1688] send_click_started=true" in output
    assert "[VISIBLE_1688] send_click_method=selenium_click" in output
    assert "[VISIBLE_1688] send_clicked=true" in output
    assert "[VISIBLE_1688] result=automation_timeout" not in output


def test_sync_send_saved_1688_chat_message_with_uc_navigates_and_verifies_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver()
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)

    result = hello_module._sync_send_saved_1688_chat_message_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "approved saved draft",
        "123",
        "pending-hash-1",
    )

    output = capsys.readouterr().out
    assert fake_driver.visited_urls == [chat_url]
    assert result.success is True
    assert result.message_sent is True
    assert result.final_result == "sent"
    assert result.inserted_text == "approved saved draft"
    assert result.composer_text_after_insert == "approved saved draft"
    assert result.send_clicked is True
    assert result.send_verified_by == "new_outgoing_contains_planned_message"
    assert result.outgoing_message_text == "approved saved draft"
    assert result.outgoing_message_hash == hello_module._sha256_text("approved saved draft")
    assert fake_driver.sent_messages == ["approved saved draft"]
    assert "[VISIBLE_1688] raw_chat_url_for_navigation=" in output
    assert "[VISIBLE_1688] send_1688_reply=true" in output
    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert audit["saved_chat_send"] is True
    assert audit["supplier_chat_url_raw_for_navigation"] == chat_url
    assert audit["pending_reply_text"] == "approved saved draft"
    assert audit["pending_reply_hash"] == "pending-hash-1"
    assert audit["inserted_text"] == "approved saved draft"
    assert audit["composer_text_after_insert"] == "approved saved draft"
    assert audit["send_clicked"] is True
    assert audit["send_verified_by"] == "new_outgoing_contains_planned_message"
    assert audit["outgoing_message_text"] == "approved saved draft"
    assert audit["outgoing_message_hash"] == hello_module._sha256_text("approved saved draft")
    assert audit["final_result"] == "sent"


def test_sync_send_saved_1688_chat_not_ready_returns_retry_later_without_insert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver(chat_no_contact_visible=True, contact_row_matches_context=False)
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_READINESS_TIMEOUT_SECONDS", 0.05)

    result = hello_module._sync_send_saved_1688_chat_message_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "approved saved draft",
        "123",
        "pending-hash-1",
        close_after_send=True,
    )

    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.success is False
    assert result.message_sent is False
    assert result.error == "chat_not_loaded_retry_later"
    assert result.final_result == "chat_not_loaded_retry_later"
    assert fake_driver.chat_input.value == ""
    assert fake_driver.send_button.clicked is False
    assert fake_driver.sent_messages == []
    assert fake_driver.quit_called is True
    assert audit["chat_ready_before_insert"] is False
    assert audit["no_contact_visible_before_insert"] is True
    assert audit["message_inserted"] is False
    assert audit["send_verified"] is False
    assert audit["final_result"] == "chat_not_loaded_retry_later"


def test_sync_send_saved_1688_reconnect_retry_attempted_before_retry_later(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver(chat_reconnect_visible=True, reconnect_persists_after_click=True)
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_READINESS_TIMEOUT_SECONDS", 0.05)

    result = hello_module._sync_send_saved_1688_chat_message_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "approved saved draft",
        "123",
        "pending-hash-1",
        close_after_send=True,
    )

    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.final_result == "chat_not_loaded_retry_later"
    assert fake_driver.reconnect_click_count == 1
    assert fake_driver.chat_input.value == ""
    assert fake_driver.sent_messages == []
    assert audit["reconnect_clicked"] is True
    assert audit["message_inserted"] is False
    assert audit["final_result"] == "chat_not_loaded_retry_later"


def test_sync_send_saved_1688_contact_retry_attempted_before_retry_later(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123&touid=SupplierX"
    fake_driver = FakeDriver(
        chat_loading_visible=True,
        chat_no_contact_visible=True,
        contact_row_matches_context=True,
    )
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello_module, "CHAT_READINESS_TIMEOUT_SECONDS", 0.05)

    result = hello_module._sync_send_saved_1688_chat_message_with_uc(
        chat_url,
        str(tmp_path / "profile"),
        "approved saved draft",
        "123",
        "pending-hash-1",
        close_after_send=True,
    )

    audit = json.loads((tmp_path / "data" / "diagnostics" / "1688_send_audit.json").read_text(encoding="utf-8"))
    assert result.final_result == "chat_not_loaded_retry_later"
    assert fake_driver.contact_click_count == 1
    assert fake_driver.chat_input.value == ""
    assert fake_driver.sent_messages == []
    assert audit["contact_clicked"] is True
    assert audit["message_inserted"] is False
    assert audit["final_result"] == "chat_not_loaded_retry_later"


def test_send_message_in_open_chat_timeout_after_click_is_not_pre_click_timeout(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(send_click_adds_outgoing=False)
    _set_fake_driver_on_chat_page(fake_driver)
    _patch_fake_selenium(monkeypatch, fake_driver)
    monkeypatch.setattr(hello_module, "SEND_VERIFY_TIMEOUT_SECONDS", 0.01)

    result = hello_module.send_message_in_open_1688_chat(
        fake_driver,
        "planned Chinese message",
        requested_offer_id="123",
        visible_debug=True,
        flow_deadline=hello_module.time.monotonic() + 0.001,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.result == "send_click_ignored"
    assert fake_driver.send_button.clicked is True
    assert fake_driver.sent_messages == []
    assert fake_driver.chat_input.value == "planned Chinese message"
    assert "[VISIBLE_1688] send_click_started=true" in output
    assert "[VISIBLE_1688] send_clicked=true" in output
    assert "[VISIBLE_1688] send_verify_duration_ms=" in output
    assert "[VISIBLE_1688] result=send_click_ignored" in output
    assert "[VISIBLE_1688] result=automation_timeout" not in output


def test_sync_run_hello_1688_returns_wrong_product_tab_for_different_offer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(current_url_after_get="https://detail.1688.com/offer/857795412573.html")
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert result.error == "wrong_product_tab"
    assert "[VISIBLE_1688] requested_offer_id=625516168777" in output
    assert "[VISIBLE_1688] created_fresh_product_tab=false" in output
    assert "[VISIBLE_1688] active_handle_after_get=main" in output
    assert "[VISIBLE_1688] product_tab_url_verified=false" in output
    assert "[VISIBLE_1688] wrong_product_tab_detected=true" in output
    assert "[VISIBLE_1688] expected_offer_id=625516168777" in output
    assert "[VISIBLE_1688] actual_url=https://detail.1688.com/offer/857795412573.html" in output
    assert "[VISIBLE_1688] current_url=https://detail.1688.com/offer/857795412573.html" not in output
    assert "[VISIBLE_1688] fast_help_button_started" not in output
    assert "[VISIBLE_1688] result=wrong_product_tab" in output


def test_existing_chat_tab_for_other_offer_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False, fast_help_button_available=False)
    fake_driver.window_handles.append("old_chat")
    fake_driver.handle_urls["old_chat"] = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=857795412573"
    fake_driver.handle_titles["old_chat"] = "old 1688 chat"
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert fake_driver.closed_handles == ["old_chat"]
    assert "[VISIBLE_1688] stale_chat_tabs_closed_count=1" in output
    assert "[VISIBLE_1688] stale_product_tabs_closed_count=0" in output
    assert "[VISIBLE_1688] kept_handles=['main']" in output
    assert "[VISIBLE_1688] chat_handle_candidate=old_chat" not in output
    assert "[VISIBLE_1688] existing_chat_tab_found=false" not in output
    assert "[VISIBLE_1688] chat_open_method=product_button" in output
    assert "[VISIBLE_1688] selected_chat_handle=old_chat" not in output
    assert "[VISIBLE_1688] opening_chat" in output


def test_old_product_tab_for_other_offer_is_closed_before_product_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False, fast_help_button_available=False)
    fake_driver.window_handles.append("old_product")
    fake_driver.handle_urls["old_product"] = "https://detail.1688.com/offer/857795412573.html"
    fake_driver.handle_titles["old_product"] = "old 1688 product"
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert fake_driver.closed_handles == ["old_product"]
    assert "[VISIBLE_1688] stale_product_tabs_closed_count=1" in output
    assert "[VISIBLE_1688] stale_chat_tabs_closed_count=0" in output
    assert "[VISIBLE_1688] kept_handles=['main']" in output
    assert "[VISIBLE_1688] product_tab_handle=main" in output
    assert "[VISIBLE_1688] opening_chat" in output


def test_duplicate_matching_product_tab_is_closed_before_product_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_driver = FakeDriver(chat_button_available=False, fast_help_button_available=False)
    fake_driver.window_handles.extend(["product_current", "product_duplicate"])
    fake_driver.handle_urls["product_current"] = "https://detail.1688.com/offer/625516168777.html"
    fake_driver.handle_titles["product_current"] = "current 1688 product"
    fake_driver.handle_urls["product_duplicate"] = "https://detail.1688.com/offer/625516168777.html?offerId=625516168777"
    fake_driver.handle_titles["product_duplicate"] = "duplicate 1688 product"
    _patch_fake_selenium(monkeypatch, fake_driver)

    result = hello_module._sync_run_hello_1688(
        "https://detail.1688.com/offer/625516168777.html",
        str(tmp_path / "profile"),
        "hello",
        False,
    )

    output = capsys.readouterr().out
    assert result.success is False
    assert fake_driver.closed_handles == ["product_duplicate", "main"]
    assert "[VISIBLE_1688] duplicate_product_tabs_closed_count=1" in output
    assert "[VISIBLE_1688] unused_start_tabs_closed_count=1" in output
    assert "[VISIBLE_1688] product_tab_handle=product_current" in output
    assert "[VISIBLE_1688] created_fresh_product_tab=false" in output
