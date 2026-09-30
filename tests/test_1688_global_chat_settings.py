from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.browser import chat_open_probe as probe
from app.browser import hello_1688 as browser
from app.services.supplier_message_planner import (
    normalize_product_identity,
    validated_1688_global_navigation_url,
)
from app.services import negotiation_1688_first_message_service as first_message_module


class _Control:
    def __init__(self, callback=None) -> None:
        self.callback = callback
        self.click_count = 0

    def click(self) -> None:
        self.click_count += 1
        if self.callback:
            self.callback()


class _ModalDriver:
    def __init__(self, *, target_url: str | None = None) -> None:
        self.current_url = "https://detail.1688.com/offer/810358821403.html"
        self.current_window_handle = "main"
        self.window_handles = ["main"]
        self.selected = False
        self.modal_count = 1
        self.visible_modal_count = 1
        self.option_count = 1
        self.confirm_count = 1
        self.disabled_confirm_count = 0
        self.target_url = target_url
        self.option = _Control(lambda: setattr(self, "selected", True))
        self.confirm = _Control(self._confirm)

    def _confirm(self) -> None:
        if self.target_url:
            self.current_url = self.target_url

    def snapshot(self) -> dict:
        return {
            "modalCount": self.modal_count,
            "visibleModalCount": self.visible_modal_count,
            "optionCount": self.option_count,
            "optionElement": self.option if self.option_count == 1 else None,
            "optionSelected": self.selected,
            "confirmCount": self.confirm_count,
            "disabledConfirmCount": self.disabled_confirm_count,
            "confirmElement": self.confirm if self.confirm_count == 1 else None,
            "stateSignature": "selected" if self.selected else "unselected",
        }


def _run_settings_helper(
    monkeypatch: pytest.MonkeyPatch,
    driver: _ModalDriver,
    *,
    challenges: list[str | None] | None = None,
) -> browser.ChatSettingsModalCompletionResult:
    challenge_values = iter(challenges or [None, None, None])
    monkeypatch.setattr(browser, "_snapshot_1688_chat_settings_modal", lambda _driver: driver.snapshot())
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: next(challenge_values, None))
    monkeypatch.setattr(
        browser,
        "resolve_1688_post_help_target",
        lambda *_args, **_kwargs: browser.PostHelpTargetResolution(
            success=browser._is_strict_post_click_air_chat_url(driver.current_url, "810358821403"),
            status=(
                "strict_chat_verified"
                if browser._is_strict_post_click_air_chat_url(driver.current_url, "810358821403")
                else "chat_open_failed"
            ),
        ),
    )
    return browser.complete_1688_chat_settings_modal(
        driver,
        handles_before={"main"},
        requested_offer_id="810358821403",
        product_tab_handle="main",
        detect_timeout_seconds=0,
        transition_timeout_seconds=0,
    )


def test_no_settings_modal_preserves_direct_chat_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.modal_count = 0
    driver.visible_modal_count = 0
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "not_present"
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_confidently_absent_modal_preserves_already_open_strict_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.current_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
    driver.modal_count = 0
    driver.visible_modal_count = 0
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "strict_chat_verified"
    assert result.strict_chat_verified is True
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_active_challenge_wins_over_already_open_strict_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.current_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
    driver.modal_count = 0
    driver.visible_modal_count = 0
    result = _run_settings_helper(monkeypatch, driver, challenges=["captcha"])
    assert result.status == "manual_action_required"
    assert result.strict_chat_verified is False
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_unrecognized_visible_modal_is_unknown_and_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.modal_count = 0
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "chat_settings_unknown"
    assert result.modal_seen is True
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_malformed_modal_snapshot_is_unknown_and_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    malformed = driver.snapshot()
    malformed.pop("visibleModalCount")
    monkeypatch.setattr(browser, "_snapshot_1688_chat_settings_modal", lambda _driver: malformed)
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: None)
    result = browser.complete_1688_chat_settings_modal(
        driver,
        handles_before={"main"},
        requested_offer_id="810358821403",
        product_tab_handle="main",
        detect_timeout_seconds=0,
    )
    assert result.status == "chat_settings_unknown"
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_modal_snapshot_failure_is_explicit_and_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    monkeypatch.setattr(browser, "_snapshot_1688_chat_settings_modal", lambda _driver: None)
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: None)
    result = browser.complete_1688_chat_settings_modal(
        driver,
        handles_before={"main"},
        requested_offer_id="810358821403",
        product_tab_handle="main",
        detect_timeout_seconds=0,
    )
    assert result.status == "chat_settings_snapshot_failed"
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_ambiguous_modal_is_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.modal_count = 2
    driver.visible_modal_count = 2
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "chat_settings_modal_ambiguous"
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_settings_modal_selects_and_confirms_once_for_strict_matching_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver(
        target_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
    )
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "completed"
    assert result.strict_chat_verified is True
    assert driver.option.click_count == 1
    assert driver.confirm.click_count == 1


def test_selected_option_without_confirm_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    driver.selected = True
    driver.confirm_count = 0
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == "chat_settings_confirm_not_found"
    assert driver.option.click_count == driver.confirm.click_count == 0


@pytest.mark.parametrize("confirm_count", [0, 2])
def test_missing_disabled_or_ambiguous_confirm_is_never_clicked(
    monkeypatch: pytest.MonkeyPatch,
    confirm_count: int,
) -> None:
    driver = _ModalDriver()
    driver.confirm_count = confirm_count
    driver.disabled_confirm_count = 1 if confirm_count == 0 else 0
    result = _run_settings_helper(monkeypatch, driver)
    expected = "chat_settings_confirm_not_found" if confirm_count == 0 else "chat_settings_confirm_ambiguous"
    assert result.status == expected
    assert driver.confirm.click_count == 0


@pytest.mark.parametrize(
    ("target_url", "expected"),
    [
        (None, "confirm_no_effect"),
        ("https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999", "confirm_no_effect"),
    ],
)
def test_confirm_product_no_effect_or_wrong_offer_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    target_url: str | None,
    expected: str,
) -> None:
    driver = _ModalDriver(target_url=target_url)
    result = _run_settings_helper(monkeypatch, driver)
    assert result.status == expected
    assert result.strict_chat_verified is False
    assert driver.confirm.click_count == 1


def test_challenge_before_option_click_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    result = _run_settings_helper(monkeypatch, driver, challenges=["captcha"])
    assert result.status == "manual_action_required"
    assert driver.option.click_count == driver.confirm.click_count == 0


def test_challenge_between_option_and_confirm_blocks_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver()
    result = _run_settings_helper(monkeypatch, driver, challenges=[None, "slider"])
    assert result.status == "manual_action_required"
    assert driver.option.click_count == 1
    assert driver.confirm.click_count == 0


def test_challenge_after_confirm_stops_before_any_composer_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _ModalDriver(
        target_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
    )
    result = _run_settings_helper(monkeypatch, driver, challenges=[None, None, "anti_bot_risk_control"])
    assert result.status == "manual_action_required"
    assert driver.confirm.click_count == 1
    assert result.strict_chat_verified is False


def test_production_and_no_send_probe_call_the_same_post_help_resolver() -> None:
    production_source = Path(browser.__file__).read_text(encoding="utf-8")
    diagnostic_source = Path(probe.__file__).read_text(encoding="utf-8")
    symbol = "resolve_1688_post_help_target("
    assert production_source.count(symbol) >= 5  # definition, modal transition, production seams, adapter
    assert diagnostic_source.count(symbol) == 1
    assert "send_message_in_open_1688_chat(" not in diagnostic_source
    assert probe.NoSendGuard().snapshot() == {
        "diagnostic_mode": True,
        "message_text_available": False,
        "approval_created": False,
        "send_claim_created": False,
        "composer_lookup_called": False,
        "message_inserted": False,
        "send_clicked": False,
        "message_sent": False,
    }


def test_production_help_path_uses_shared_confirm_result_without_legacy_popup_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = SimpleNamespace(
        window_handles=["main", "chat"],
        current_window_handle="chat",
        current_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403",
        title="1688 chat",
    )
    monkeypatch.setattr(
        browser,
        "_switch_to_alive_handle",
        lambda _driver, handle: browser.AliveWindowResult(
            success=True,
            handle=handle,
            current_url=(
                "https://detail.1688.com/offer/810358821403.html"
                if handle == "main"
                else driver.current_url
            ),
            current_title="product" if handle == "main" else "1688 chat",
        ),
    )
    monkeypatch.setattr(browser, "_wait_for_supplier_chat_entry_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(browser, "_execute_product_open_script", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        browser,
        "click_supplier_help_button_fast",
        lambda *_args, **_kwargs: browser.HelpButtonClickResult(True, True, 1, method="seller_card"),
    )
    monkeypatch.setattr(
        browser,
        "resolve_1688_post_help_target",
        lambda *_args, **_kwargs: browser.PostHelpTargetResolution(
            success=True,
            status="strict_chat_verified",
            selected_handle="chat",
            selected_candidate="new_1",
            resolution_method="chat_settings_confirm",
            switched_to_chat_window=True,
            modal_seen=True,
        ),
    )
    monkeypatch.setattr(
        browser,
        "_click_1688_web_version_popup_if_present",
        lambda *_args, **_kwargs: pytest.fail("legacy incomplete popup click must be unreachable for a settings modal"),
    )
    monkeypatch.setattr(
        browser,
        "_chat_state_after_attempt",
        lambda *_args, **_kwargs: browser.ChatOpenResult(
            success=True,
            supplier_chat_url=driver.current_url,
            chat_handle="chat",
        ),
    )
    result = browser._open_supplier_chat(
        driver,
        product_url="https://detail.1688.com/offer/810358821403.html",
        requested_offer_id="810358821403",
        product_tab_handle="main",
        existing_chat_tab_handles=(),
        visible_debug=False,
    )
    assert result.success is True
    assert result.open_method == "chat_settings_confirm"


def _run_production_with_settings_outcome(
    monkeypatch: pytest.MonkeyPatch,
    settings_result: browser.ChatSettingsModalCompletionResult,
    *,
    current_url: str = "https://detail.1688.com/offer/810358821403.html",
    chat_result: browser.ChatOpenResult | None = None,
) -> browser.ChatOpenResult:
    driver = SimpleNamespace(
        window_handles=["main"],
        current_window_handle="main",
        current_url=current_url,
        title="product",
    )
    monkeypatch.setattr(
        browser,
        "_switch_to_alive_handle",
        lambda _driver, handle: browser.AliveWindowResult(True, handle, driver.current_url, driver.title),
    )
    monkeypatch.setattr(browser, "_wait_for_supplier_chat_entry_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(browser, "_execute_product_open_script", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        browser,
        "click_supplier_help_button_fast",
        lambda *_args, **_kwargs: browser.HelpButtonClickResult(True, True, 1, method="right_floating"),
    )
    def resolve(*_args, **_kwargs):
        if settings_result.strict_chat_verified:
            driver.current_url = (
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im/?offerId=810358821403"
            )
            driver.title = "1688 chat"
            return browser.PostHelpTargetResolution(
                success=True,
                status="strict_chat_verified",
                resolution_method=("chat_settings_confirm" if settings_result.modal_seen else "direct_help_transition"),
                modal_seen=settings_result.modal_seen,
            )
        if settings_result.status == "not_present":
            return browser.PostHelpTargetResolution(
                success=False,
                status="chat_open_failed",
                failure_category="post_help_target_unresolved",
            )
        return browser.PostHelpTargetResolution(
            success=False,
            status=settings_result.status,
            failure_category=settings_result.status,
            modal_seen=settings_result.modal_seen,
        )

    monkeypatch.setattr(browser, "resolve_1688_post_help_target", resolve)
    monkeypatch.setattr(
        browser,
        "_click_1688_web_version_popup_if_present",
        lambda *_args, **_kwargs: pytest.fail("legacy document-wide popup click must be unreachable"),
    )
    monkeypatch.setattr(
        browser,
        "_chat_state_after_attempt",
        lambda *_args, **_kwargs: chat_result or browser.ChatOpenResult(False, reason="chat_open_failed"),
    )
    return browser._open_supplier_chat(
        driver,
        product_url="https://detail.1688.com/offer/810358821403.html",
        requested_offer_id="810358821403",
        product_tab_handle="main",
        existing_chat_tab_handles=(),
        visible_debug=False,
    )


@pytest.mark.parametrize(
    ("status", "modal_seen"),
    [
        ("chat_settings_unknown", False),
        ("chat_settings_snapshot_failed", False),
        ("chat_settings_modal_ambiguous", True),
        ("manual_action_required", True),
        ("chat_settings_confirm_not_found", True),
        ("chat_settings_confirm_ambiguous", True),
        ("confirm_no_effect", True),
    ],
)
def test_production_uncertain_modal_outcomes_never_reach_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    modal_seen: bool,
) -> None:
    result = _run_production_with_settings_outcome(
        monkeypatch,
        browser.ChatSettingsModalCompletionResult(status=status, modal_seen=modal_seen),
    )
    assert result.success is False
    assert result.reason == status


def test_confidently_absent_modal_without_chat_uses_only_bounded_technical_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_production_with_settings_outcome(
        monkeypatch,
        browser.ChatSettingsModalCompletionResult(status="not_present"),
    )
    assert result.success is False
    assert result.reason == "chat_open_failed"


def test_confidently_absent_modal_with_strict_direct_chat_still_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    strict_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
    result = _run_production_with_settings_outcome(
        monkeypatch,
        browser.ChatSettingsModalCompletionResult(
            status="strict_chat_verified",
            strict_chat_verified=True,
        ),
        chat_result=browser.ChatOpenResult(
            True,
            supplier_chat_url=strict_url,
            chat_handle="main",
        ),
    )
    assert result.success is True
    assert result.supplier_chat_url == strict_url
    assert result.open_method == "direct_help_transition"


def test_wrong_offer_air_chat_fails_closed_without_legacy_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    wrong_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999"
    result = _run_production_with_settings_outcome(
        monkeypatch,
        browser.ChatSettingsModalCompletionResult(status="confirm_no_effect", modal_seen=True),
        current_url=wrong_url,
    )
    assert result.success is False
    assert result.reason == "confirm_no_effect"


def test_production_and_diagnostic_have_no_legacy_click_after_shared_helper() -> None:
    production = inspect.getsource(browser._open_supplier_chat)
    diagnostic = inspect.getsource(probe._sync_diagnose_1688_chat_open_with_uc)
    production_module = Path(browser.__file__).read_text(encoding="utf-8")
    assert "_click_1688_web_version_popup_if_present(" not in production
    assert production_module.count("_click_1688_web_version_popup_if_present(") == 1
    assert production_module.count("_click_1688_web_version_coordinate_fallback(") == 1
    assert "_first_exact_button(" not in diagnostic
    assert "_ordinary_click(" not in diagnostic
    assert "resolve_1688_post_help_target(" in production
    assert "resolve_1688_post_help_target(" in diagnostic


def test_uncertain_modal_outcomes_are_not_pre_send_retryable() -> None:
    assert "chat_settings_unknown" not in browser._PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS
    assert "chat_settings_snapshot_failed" not in browser._PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS
    assert "chat_settings_modal_ambiguous" not in browser._PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS
    assert "manual_action_required" not in browser._PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS
    assert "confirm_no_effect" in browser._PRE_SEND_CHAT_OPEN_RECOVERY_RESULTS


def test_no_send_probe_reaches_strict_chat_through_shared_helper_without_composer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Driver:
        window_handles = ["main"]
        current_window_handle = "main"
        current_url = "https://detail.1688.com/offer/810358821403.html"
        title = "product"

        def execute_script(self, script: str, *_args):
            if script.strip() == "window.stop();":
                return None
            if "chat_open_probe_resource_summary" in script:
                return {"resource_count": 0, "initiator_counts": {}}
            return None

        def save_screenshot(self, path: str) -> bool:
            Path(path).write_bytes(b"png")
            return True

        def get_log(self, _kind: str):
            return []

        def quit(self) -> None:
            return None

    driver = Driver()
    resolver_calls: list[dict] = []
    opened_urls: list[str] = []
    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(browser, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(browser, "_start_uc_driver_with_startup_retry", lambda *_args, **_kwargs: SimpleNamespace(driver=driver, failure=None))
    monkeypatch.setattr(browser, "_set_driver_implicit_wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(browser, "_set_driver_page_load_timeout", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(browser, "_prepare_1688_task_tabs", lambda *_args, **_kwargs: SimpleNamespace(product_tab_handle="main", existing_chat_tab_handles=()))
    def open_product(*args, **_kwargs):
        opened_urls.append(args[1])
        return browser.ProductOpenResult(
            False,
            driver.current_url,
            "main",
            ("main",),
            True,
            "complete",
            True,
            True,
            True,
            1,
        )

    monkeypatch.setattr(browser, "_open_product_nonblocking", open_product)
    monkeypatch.setattr(browser, "click_supplier_help_button_fast", lambda *_args, **_kwargs: browser.HelpButtonClickResult(True, True, 1, method="seller_card"))
    monkeypatch.setattr(probe, "_classify_challenges", lambda _driver, **_kwargs: [])
    monkeypatch.setattr(
        probe,
        "_snapshot_probe_dom",
        lambda _driver: {"exact_buttons": [], "exact_button_present": False, "popup_present": True, "challenge_categories": [], "frame_summaries": []},
    )

    def resolve(*_args, **kwargs):
        resolver_calls.append(kwargs)
        driver.current_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=810358821403"
        return browser.PostHelpTargetResolution(
            success=True,
            status="strict_chat_verified",
            selected_handle="main",
            selected_candidate="same_handle",
            resolution_method="chat_settings_confirm",
            modal_seen=True,
        )

    monkeypatch.setattr(browser, "resolve_1688_post_help_target", resolve)
    monkeypatch.setattr(browser, "_find_visible_1688_chat_input", lambda *_args, **_kwargs: pytest.fail("composer lookup must be unreachable"))
    monkeypatch.setattr(browser, "send_message_in_open_1688_chat", lambda *_args, **_kwargs: pytest.fail("send must be unreachable"))
    canonical_url = "https://detail.1688.com/offer/810358821403.html"
    global_url = f"{canonical_url}?offerId=810358821403&spm=1688global.home/2025.recommendpart.3"
    result = probe._sync_diagnose_1688_chat_open_with_uc(
        canonical_url,
        str(tmp_path / "profile"),
        8,
        "810358821403",
        timeline_seconds=0,
        navigation_url=global_url,
    )
    assert result.final_result == "chat_target_verified"
    assert result.no_send_flags == probe.NoSendGuard().snapshot()
    assert len(resolver_calls) == 1
    assert opened_urls == [global_url]


def _run_no_send_probe_with_settings_outcome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings_result: browser.ChatSettingsModalCompletionResult,
) -> tuple[probe.ChatOpenProbeResult, list[str]]:
    class Driver:
        window_handles = ["main"]
        current_window_handle = "main"
        current_url = "https://detail.1688.com/offer/810358821403.html"
        title = "product"

        def execute_script(self, script: str, *_args):
            if script.strip() == "window.stop();":
                return None
            if "chat_open_probe_resource_summary" in script:
                return {"resource_count": 0, "initiator_counts": {}}
            return None

        def save_screenshot(self, path: str) -> bool:
            Path(path).write_bytes(b"png")
            return True

        def get_log(self, _kind: str):
            return []

        def quit(self) -> None:
            return None

    driver = Driver()
    observe_calls: list[str] = []
    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(browser, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        browser,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: SimpleNamespace(driver=driver, failure=None),
    )
    monkeypatch.setattr(browser, "_set_driver_implicit_wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(browser, "_set_driver_page_load_timeout", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        browser,
        "_prepare_1688_task_tabs",
        lambda *_args, **_kwargs: SimpleNamespace(product_tab_handle="main", existing_chat_tab_handles=()),
    )
    monkeypatch.setattr(
        browser,
        "_open_product_nonblocking",
        lambda *_args, **_kwargs: browser.ProductOpenResult(
            False,
            driver.current_url,
            "main",
            ("main",),
            True,
            "complete",
            True,
            True,
            True,
            1,
        ),
    )
    monkeypatch.setattr(
        browser,
        "click_supplier_help_button_fast",
        lambda *_args, **_kwargs: browser.HelpButtonClickResult(True, True, 1, method="seller_card"),
    )
    monkeypatch.setattr(probe, "_classify_challenges", lambda _driver, **_kwargs: [])
    monkeypatch.setattr(
        probe,
        "_snapshot_probe_dom",
        lambda _driver: {
            "exact_buttons": [],
            "exact_button_present": False,
            "popup_present": False,
            "challenge_categories": [],
            "frame_summaries": [],
        },
    )
    monkeypatch.setattr(
        browser,
        "resolve_1688_post_help_target",
        lambda *_args, **_kwargs: browser.PostHelpTargetResolution(
            success=bool(settings_result.strict_chat_verified),
            status=(
                "strict_chat_verified"
                if settings_result.strict_chat_verified
                else ("chat_open_failed" if settings_result.status == "not_present" else settings_result.status)
            ),
            failure_category=(
                ""
                if settings_result.strict_chat_verified
                else ("post_help_target_unresolved" if settings_result.status == "not_present" else settings_result.status)
            ),
            modal_seen=settings_result.modal_seen,
        ),
    )
    monkeypatch.setattr(
        probe,
        "_first_exact_button",
        lambda *_args, **_kwargs: pytest.fail("legacy exact-button lookup must be unreachable"),
    )
    monkeypatch.setattr(
        probe,
        "_ordinary_click",
        lambda *_args, **_kwargs: pytest.fail("legacy exact-button click must be unreachable"),
    )

    def observe(*_args, **_kwargs):
        observe_calls.append("called")
        return "chat_target_not_verified"

    monkeypatch.setattr(probe, "_observe_post_click", observe)
    result = probe._sync_diagnose_1688_chat_open_with_uc(
        "https://detail.1688.com/offer/810358821403.html",
        str(tmp_path / "profile"),
        8,
        "810358821403",
        timeline_seconds=0,
    )
    return result, observe_calls


@pytest.mark.parametrize("status", ["chat_settings_unknown", "chat_settings_snapshot_failed", "chat_settings_modal_ambiguous"])
def test_no_send_probe_fails_closed_on_uncertain_modal_without_legacy_click(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: str,
) -> None:
    result, observe_calls = _run_no_send_probe_with_settings_outcome(
        monkeypatch,
        tmp_path,
        browser.ChatSettingsModalCompletionResult(status=status, modal_seen=status.endswith("ambiguous")),
    )
    assert result.final_result == "diagnostic_inconclusive"
    assert result.error_category == status
    assert observe_calls == []
    assert result.no_send_flags == probe.NoSendGuard().snapshot()


def test_no_send_probe_confident_absence_observes_target_without_generic_click(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result, observe_calls = _run_no_send_probe_with_settings_outcome(
        monkeypatch,
        tmp_path,
        browser.ChatSettingsModalCompletionResult(status="not_present"),
    )
    assert result.final_result == "diagnostic_inconclusive"
    assert result.error_category == "post_help_target_unresolved"
    assert observe_calls == []
    assert result.no_send_flags == probe.NoSendGuard().snapshot()


def test_no_ai_onboarding_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "_snapshot_known_1688_ai_inquiry_onboarding", lambda _driver: {"modalCount": 0})
    result = browser.dismiss_known_1688_ai_inquiry_onboarding_if_present(object())
    assert result.status == "not_present"


def test_exact_ai_onboarding_dismisses_once_and_verifies_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"visible": True}
    control = _Control(lambda: state.__setitem__("visible", False))
    monkeypatch.setattr(
        browser,
        "_snapshot_known_1688_ai_inquiry_onboarding",
        lambda _driver: {
            "modalCount": 1 if state["visible"] else 0,
            "acknowledgementCount": 1,
            "closeCount": 1,
            "dismissalElement": control,
        },
    )
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: None)
    result = browser.dismiss_known_1688_ai_inquiry_onboarding_if_present(object(), verify_timeout_seconds=0)
    assert result.status == "dismissed"
    assert control.click_count == 1


def test_ai_onboarding_ambiguous_overlay_or_control_requires_manual_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        browser,
        "_snapshot_known_1688_ai_inquiry_onboarding",
        lambda _driver: {"modalCount": 2, "acknowledgementCount": 0, "closeCount": 0},
    )
    result = browser.dismiss_known_1688_ai_inquiry_onboarding_if_present(object())
    assert result.status == "manual_action_required"


def test_challenge_wins_over_known_ai_onboarding(monkeypatch: pytest.MonkeyPatch) -> None:
    control = _Control()
    monkeypatch.setattr(
        browser,
        "_snapshot_known_1688_ai_inquiry_onboarding",
        lambda _driver: {"modalCount": 1, "acknowledgementCount": 1, "closeCount": 0, "dismissalElement": control},
    )
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: "captcha")
    result = browser.dismiss_known_1688_ai_inquiry_onboarding_if_present(object())
    assert result.status == "manual_action_required"
    assert control.click_count == 0


def test_ai_onboarding_that_remains_after_click_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    control = _Control()
    monkeypatch.setattr(
        browser,
        "_snapshot_known_1688_ai_inquiry_onboarding",
        lambda _driver: {"modalCount": 1, "acknowledgementCount": 1, "closeCount": 0, "dismissalElement": control},
    )
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: None)
    result = browser.dismiss_known_1688_ai_inquiry_onboarding_if_present(object(), verify_timeout_seconds=0)
    assert result.status == "onboarding_dismiss_failed"
    assert control.click_count == 1


def test_ai_onboarding_fingerprint_is_container_local_and_requires_both_markers() -> None:
    script = browser._KNOWN_AI_INQUIRY_ONBOARDING_SNAPSHOT_SCRIPT
    assert 'text.includes("ai\\u8be2\\u76d8") && text.includes("\\u529f\\u80fd\\u4e0a\\u65b0")' in script
    assert "modal.querySelectorAll" in script


def test_send_boundary_rejects_non_strict_air_page_before_onboarding_or_composer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    non_strict_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "fake_def_cbu_web_im_landing/?offerId=810358821403"
    )
    driver = SimpleNamespace(
        current_url=non_strict_url,
        current_window_handle="chat",
        window_handles=["chat"],
        title="1688 chat",
    )
    monkeypatch.setattr(
        browser,
        "switch_to_active_1688_chat_window",
        lambda *_args, **_kwargs: browser.AliveWindowResult(
            success=True,
            handle="chat",
            current_url=non_strict_url,
            current_title="1688 chat",
        ),
    )
    monkeypatch.setattr(
        browser,
        "dismiss_known_1688_ai_inquiry_onboarding_if_present",
        lambda *_args, **_kwargs: pytest.fail("onboarding must be unreachable before strict chat verification"),
    )
    monkeypatch.setattr(
        browser,
        "_set_driver_implicit_wait",
        lambda *_args, **_kwargs: pytest.fail("composer seam must be unreachable before strict chat verification"),
    )

    result = browser.send_message_in_open_1688_chat(
        driver,
        "hello",
        requested_offer_id="810358821403",
    )

    assert result.success is False
    assert result.result == "chat_open_failed"


def test_strict_air_chat_variants_and_offer_binding() -> None:
    base = "https://air.1688.com/app/ocms-fusion-components-1688"
    assert browser._is_strict_post_click_air_chat_url(f"{base}/def_cbu_web_im/?offerId=810358821403", "810358821403")
    assert browser._is_strict_post_click_air_chat_url(f"{base}/def_cbu_web_im_core/?offerId=810358821403", "810358821403")
    assert browser._is_strict_post_click_air_chat_url(
        f"{base}/def_cbu_web_im/?sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%2C%22offerId%22%3A%22810358821403%22%7D",
        "810358821403",
    )
    assert not browser._is_strict_post_click_air_chat_url(f"{base}/def_cbu_web_im/?offerId=999", "810358821403")
    assert not browser._is_strict_post_click_air_chat_url(
        f"{base}/def_cbu_web_im/?offerId=810358821403&sourceValue=%7B%22offerId%22%3A%22999%22%7D",
        "810358821403",
    )
    assert not browser._is_strict_post_click_air_chat_url("https://air.1688.com/unrelated?offerId=810358821403", "810358821403")
    assert not browser._is_strict_post_click_air_chat_url(
        "https://air.1688.com/app/fake_def_cbu_web_im_landing/?offerId=810358821403",
        "810358821403",
    )
    assert not browser._is_strict_post_click_air_chat_url(
        "https://air.1688.com.evil.test/app/def_cbu_web_im/?offerId=810358821403",
        "810358821403",
    )
    assert not browser._is_strict_post_click_air_chat_url(
        f"{base}/def_cbu_web_im/?sourceValue=https%3A%2F%2Fdetail.1688.com%2Foffer%2F999810358821403.html",
        "810358821403",
    )


def test_global_provenance_is_sanitized_and_never_changes_canonical_identity() -> None:
    identity = normalize_product_identity(
        "https://detail.1688.com/offer/810358821403.html?offerId=810358821403&spm=1688global.home/2025.recommendpart.3&token=secret"
    )
    assert identity is not None
    assert identity.normalized_url == "https://detail.1688.com/offer/810358821403.html"
    assert identity.offer_id == "810358821403"
    assert identity.source_provenance == {
        "raw_source_url": "https://detail.1688.com/offer/810358821403.html?offerId=810358821403&spm=1688global.home/2025.recommendpart.3",
        "global_origin": True,
        "source_context": "1688global.home",
    }
    assert "token" not in repr(identity.source_provenance)
    spoofed = normalize_product_identity(
        "https://detail.1688.com/offer/810358821403.html?spm=1688global.homeevil/2025"
    )
    assert spoofed is not None
    assert spoofed.source_provenance["global_origin"] is False
    assert "spm=" not in spoofed.source_provenance["raw_source_url"]


def test_global_navigation_validator_keeps_canonical_identity_fail_closed() -> None:
    canonical = "https://detail.1688.com/offer/810358821403.html"
    global_url = f"{canonical}?offerId=810358821403&spm=1688global.home/2025.recommendpart.3"

    assert validated_1688_global_navigation_url(global_url, canonical_url=canonical) == global_url
    rejected = (
        global_url.replace("https://", "http://"),
        global_url.replace("detail.1688.com", "detail.1688.com.evil.test"),
        global_url.replace("offerId=810358821403", "offerId=999"),
        f"{global_url}&token=secret",
        f"{global_url}&session=secret",
        f"{global_url}&unknown=value",
        f"{global_url}#login",
    )
    assert all(
        validated_1688_global_navigation_url(candidate, canonical_url=canonical) is None
        for candidate in rejected
    )


def test_first_message_persists_provenance_beside_canonical_approved_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    async def no_duplicate(**_kwargs):
        return None

    async def create_task(**kwargs):
        captured["created"] = kwargs
        return SimpleNamespace(task_id=8)

    async def save_pending(**kwargs):
        captured["pending"] = kwargs
        return {"draft_revision": 1}

    async def update_task(**kwargs):
        captured.setdefault("updates", []).append(kwargs)

    monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", no_duplicate)
    monkeypatch.setattr(first_message_module, "create_negotiation_task", create_task)
    monkeypatch.setattr(first_message_module, "save_pending_1688_reply_suggestion", save_pending)
    monkeypatch.setattr(first_message_module, "update_negotiation_task", update_task)
    raw_url = (
        "https://detail.1688.com/offer/810358821403.html?offerId=810358821403&"
        "spm=1688global.home/2025.recommendpart.3&token=secret"
    )
    asyncio.run(
        first_message_module.NegotiationFirstMessageService().send_first_message(
            telegram_id=1,
            username=None,
            product_url=raw_url,
            instruction="100 pieces, quote price",
        )
    )
    canonical = "https://detail.1688.com/offer/810358821403.html"
    assert captured["created"]["product_url"] == canonical
    assert captured["pending"]["target_url"] == canonical
    assert captured["pending"]["supplier_message_hash"] == "initial:810358821403"
    provenance = captured["pending"]["source_provenance"]
    assert provenance["global_origin"] is True
    assert provenance["source_context"] == "1688global.home"
    assert "token" not in provenance["raw_source_url"]


@pytest.mark.parametrize(
    ("result_name", "retryable"),
    [
        ("chat_settings_confirm_not_found", True),
        ("confirm_no_effect", True),
        ("chat_settings_confirm_ambiguous", False),
        ("manual_action_required", False),
    ],
)
def test_bounded_recovery_classification_for_modal_results(result_name: str, retryable: bool) -> None:
    result = browser.Hello1688Result(success=False, final_result=result_name, error=result_name)
    assert browser._is_safe_pre_send_chat_open_recovery(result) is retryable


def test_post_click_poll_logs_transitions_and_one_final_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = SimpleNamespace(window_handles=["main"], current_window_handle="main")
    driver.current_url = "https://detail.1688.com/offer/810358821403.html"
    driver.title = "product"

    class Switch:
        def window(self, _handle: str) -> None:
            return None

    driver.switch_to = Switch()
    clock = {"now": 0.0}
    monkeypatch.setattr(browser.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(browser, "_sleep_until_poll_or_deadline", lambda _deadline: clock.__setitem__("now", clock["now"] + 0.2))
    messages: list[str] = []
    monkeypatch.setattr(browser, "_visible_1688_log", lambda message, *, enabled=False: messages.append(message) if enabled else None)
    assert browser._switch_to_newest_alive_or_chat_window(
        driver,
        {"main"},
        requested_offer_id="810358821403",
        visible_debug=True,
        timeout_seconds=0.5,
        product_tab_handle="main",
    ) is False
    assert sum(message.startswith("post_help_handle_counts ") for message in messages) == 1
    assert sum(message.startswith("post_help_candidate_state ") for message in messages) == 1
    summaries = [message for message in messages if message.startswith("post_help_target_summary ")]
    assert len(summaries) == 1
    assert "poll_count=3" in summaries[0]
    assert "strict_chat_verified=false" in summaries[0]


def test_visible_log_uses_one_emission_path(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    logger_calls: list[str] = []
    monkeypatch.setattr(browser.logger, "info", lambda message, *_args, **_kwargs: logger_calls.append(str(message)))
    browser._visible_1688_log("single=true", enabled=True)
    assert capsys.readouterr().out.count("[VISIBLE_1688] single=true") == 1
    assert logger_calls == []
