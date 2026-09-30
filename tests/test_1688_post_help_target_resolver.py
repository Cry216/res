from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

from app.browser import chat_open_probe as probe
from app.browser import hello_1688 as browser


OFFER_ID = "810358821403"
PRODUCT_URL = f"https://detail.1688.com/offer/{OFFER_ID}.html"
STRICT_CHAT_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    f"def_cbu_web_im/?offerId={OFFER_ID}"
)


class _Switch:
    def __init__(self, driver: "_Driver") -> None:
        self.driver = driver

    def window(self, handle: str) -> None:
        if handle not in self.driver.urls:
            raise browser.NoSuchWindowException("no such window")
        self.driver.current_window_handle = handle


class _Driver:
    def __init__(self, urls: dict[str, str], order: list[str], *, current: str = "product") -> None:
        self.urls = dict(urls)
        self.order = list(order)
        self.current_window_handle = current
        self.switch_to = _Switch(self)
        self.closed_handles: list[str] = []

    @property
    def window_handles(self) -> list[str]:
        return [handle for handle in self.order if handle in self.urls]

    @property
    def current_url(self) -> str:
        if self.current_window_handle not in self.urls:
            raise browser.NoSuchWindowException("no such window")
        return self.urls[self.current_window_handle]

    @property
    def title(self) -> str:
        return "1688 chat" if "air.1688.com" in self.current_url else "product"


@dataclass
class _Clock:
    now: float = 0.0
    sleeps: int = 0
    on_sleep: Callable[[int], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, _deadline: float) -> None:
        self.sleeps += 1
        self.now += 0.1
        if self.on_sleep:
            self.on_sleep(self.sleeps)


def _modal_snapshot(visible: bool = False, *, option=None, confirm=None, selected: bool = False) -> dict:
    count = 1 if visible else 0
    return {
        "modalCount": count,
        "visibleModalCount": count,
        "optionCount": count,
        "optionElement": option,
        "optionSelected": selected,
        "confirmCount": count,
        "disabledConfirmCount": 0,
        "confirmElement": confirm,
        "stateSignature": "selected" if selected else "unselected",
    }


def _install_environment(
    monkeypatch: pytest.MonkeyPatch,
    driver: _Driver,
    *,
    modal_handles: set[str] | None = None,
    challenges: dict[str, str] | None = None,
    on_sleep: Callable[[int], None] | None = None,
) -> _Clock:
    clock = _Clock(on_sleep=on_sleep)
    monkeypatch.setattr(browser.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(browser, "_sleep_until_poll_or_deadline", clock.sleep)
    monkeypatch.setattr(
        browser,
        "_snapshot_1688_chat_settings_modal",
        lambda _driver: _modal_snapshot(_driver.current_window_handle in (modal_handles or set())),
    )
    monkeypatch.setattr(
        browser,
        "_visible_1688_challenge_category",
        lambda _driver: (challenges or {}).get(_driver.current_window_handle),
    )
    return clock


def _resolve(
    driver: _Driver,
    *,
    baseline: set[str],
    same_handle: str = "product",
    timeout: float = 0.0,
) -> browser.PostHelpTargetResolution:
    return browser.resolve_1688_post_help_target(
        driver,
        handles_before=baseline,
        requested_offer_id=OFFER_ID,
        same_handle_candidate=same_handle,
        timeout_seconds=timeout,
    )


def test_live_topology_selects_new_exact_chat_and_ignores_stale_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "stale": STRICT_CHAT_URL, "new_chat": STRICT_CHAT_URL},
        ["stale", "new_chat", "product"],
    )
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product", "stale"})
    assert result.success is True
    assert result.selected_handle == "new_chat"
    assert result.baseline_handle_count == 2
    assert result.new_handle_count == 1
    assert driver.current_window_handle == "new_chat"


def test_new_blank_stabilizes_to_exact_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "popup": "about:blank"}, ["popup", "product"])

    def transition(_sleep: int) -> None:
        driver.urls["popup"] = STRICT_CHAT_URL

    _install_environment(monkeypatch, driver, on_sleep=transition)
    result = _resolve(driver, baseline={"product"}, timeout=0.3)
    assert result.success is True
    assert result.selected_handle == "popup"


def test_new_settings_candidate_uses_existing_helper_once(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "chooser": PRODUCT_URL}, ["chooser", "product"])
    _install_environment(monkeypatch, driver, modal_handles={"chooser"})
    calls = 0

    def complete(_driver, **_kwargs):
        nonlocal calls
        calls += 1
        driver.urls["chooser"] = STRICT_CHAT_URL
        driver.switch_to.window("chooser")
        return browser.ChatSettingsModalCompletionResult(
            status="completed",
            modal_seen=True,
            confirm_clicked=True,
            strict_chat_verified=True,
        )

    monkeypatch.setattr(browser, "complete_1688_chat_settings_modal", complete)
    result = _resolve(driver, baseline={"product"})
    assert result.success is True
    assert result.resolution_method == "chat_settings_confirm"
    assert calls == 1


def test_unrelated_new_handle_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "new": "https://example.test/help"}, ["new", "product"])
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.failure_category == "post_help_target_unresolved"


def test_wrong_offer_chat_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = STRICT_CHAT_URL.replace(OFFER_ID, "999")
    driver = _Driver({"product": PRODUCT_URL, "new": wrong}, ["new", "product"])
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.status == "chat_open_failed"
    assert result.failure_category == "wrong_offer_chat_target"


def test_generic_air_route_is_not_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "new": f"https://air.1688.com/app/home?offerId={OFFER_ID}"},
        ["new", "product"],
    )
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.failure_category == "generic_air_target"


@pytest.mark.parametrize("category", ["captcha", "slider", "anti_bot_risk_control"])
def test_real_challenge_categories_fail_closed(monkeypatch: pytest.MonkeyPatch, category: str) -> None:
    driver = _Driver({"product": PRODUCT_URL, "new": STRICT_CHAT_URL}, ["new", "product"])
    _install_environment(monkeypatch, driver, challenges={"new": category})
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.status == "manual_action_required"
    assert result.failure_category == category


@pytest.mark.parametrize(
    ("category", "status"),
    [("login_required", "login_required"), ("qr_login", "manual_action_required")],
)
def test_same_handle_login_challenge_never_falls_through_to_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    category: str,
    status: str,
) -> None:
    driver = _Driver({"product": PRODUCT_URL}, ["product"])
    _install_environment(monkeypatch, driver, challenges={"product": category})

    result = _resolve(driver, baseline={"product"})

    assert result.success is False
    assert result.status == status
    assert result.failure_category == category
    assert result.failure_category != "post_help_target_unresolved"


def test_unrelated_and_valid_new_handles_select_only_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "noise": "https://example.test/", "valid": STRICT_CHAT_URL},
        ["noise", "product", "valid"],
    )
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is True
    assert result.selected_handle == "valid"


def test_two_valid_new_handles_are_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "one": STRICT_CHAT_URL, "two": STRICT_CHAT_URL},
        ["two", "product", "one"],
    )
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.failure_category == "ambiguous_strict_chat_targets"


def test_stale_baseline_chat_is_never_a_post_help_result(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "stale": STRICT_CHAT_URL}, ["stale", "product"])
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product", "stale"})
    assert result.success is False
    assert all(candidate.candidate != "stale" for candidate in result.candidates)


def test_same_handle_settings_modal_is_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL}, ["product"])
    _install_environment(monkeypatch, driver, modal_handles={"product"})
    calls = 0

    def complete(_driver, **_kwargs):
        nonlocal calls
        calls += 1
        driver.urls["product"] = STRICT_CHAT_URL
        return browser.ChatSettingsModalCompletionResult(status="completed", strict_chat_verified=True, modal_seen=True)

    monkeypatch.setattr(browser, "complete_1688_chat_settings_modal", complete)
    result = _resolve(driver, baseline={"product"})
    assert result.success is True
    assert result.switched_to_chat_window is False
    assert calls == 1


def test_same_handle_direct_chat_is_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": STRICT_CHAT_URL}, ["product"])
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is True
    assert result.selected_candidate == "same_handle"
    assert result.switched_to_chat_window is False


def test_persistent_blank_times_out_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "new": "about:blank"}, ["new", "product"])
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"}, timeout=0.2)
    assert result.success is False
    assert result.failure_category == "persistent_blank_target"
    assert any(candidate.state == "persistent_blank" for candidate in result.candidates)


def test_disappearing_candidate_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "new": "about:blank"}, ["new", "product"])

    def disappear(_sleep: int) -> None:
        driver.urls.pop("new", None)

    _install_environment(monkeypatch, driver, on_sleep=disappear)
    result = _resolve(driver, baseline={"product"}, timeout=0.2)
    assert result.success is False
    assert result.failure_category == "candidate_window_closed"


def test_challenge_candidate_blocks_other_valid_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "challenge": PRODUCT_URL, "valid": STRICT_CHAT_URL},
        ["valid", "product", "challenge"],
    )
    _install_environment(monkeypatch, driver, challenges={"challenge": "captcha"})
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.status == "manual_action_required"
    assert driver.current_window_handle == "challenge"


def test_success_requires_selected_handle_to_be_active(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "new": STRICT_CHAT_URL}, ["new", "product"])
    _install_environment(monkeypatch, driver)
    monkeypatch.setattr(browser, "_safe_current_window_handle", lambda _driver: "not-selected")
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.failure_category == "active_handle_contract_failed"


def test_no_send_guard_flags_remain_intact() -> None:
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


def test_production_and_diagnostic_use_the_same_resolver() -> None:
    production = inspect.getsource(browser._open_supplier_chat)
    diagnostic = inspect.getsource(probe._sync_diagnose_1688_chat_open_with_uc)
    assert "resolve_1688_post_help_target(" in production
    assert "resolve_1688_post_help_target(" in diagnostic
    assert "complete_1688_chat_settings_modal(" not in diagnostic
    assert "send_message_in_open_1688_chat(" not in diagnostic


def test_shared_resolver_has_no_handle_order_or_window_close_shortcut() -> None:
    source = inspect.getsource(browser.resolve_1688_post_help_target)
    assert "reversed(" not in source
    assert "window_handles[-1]" not in source
    assert "_close_current_window" not in source
    assert ".close(" not in source
    assert "time.sleep(" not in source
    assert "current_handles - baseline_handles" in source


def test_polling_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL}, ["product"])
    clock = _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"}, timeout=0.3)
    assert result.success is False
    assert result.poll_count <= 4
    assert clock.sleeps <= 3


def test_confirm_can_create_another_handle_and_is_clicked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL, "chooser": PRODUCT_URL}, ["chooser", "product"], current="product")
    selected = {"value": False}
    click_counts = {"option": 0, "confirm": 0}

    class Control:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def click(self) -> None:
            click_counts[self.kind] += 1
            if self.kind == "option":
                selected["value"] = True
            else:
                driver.urls["chat"] = STRICT_CHAT_URL
                driver.order.insert(0, "chat")

    option = Control("option")
    confirm = Control("confirm")
    clock = _Clock()
    monkeypatch.setattr(browser.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(browser, "_sleep_until_poll_or_deadline", clock.sleep)
    monkeypatch.setattr(browser, "_visible_1688_challenge_category", lambda _driver: None)

    def snapshot(_driver):
        if _driver.current_window_handle == "chooser":
            return _modal_snapshot(True, option=option, confirm=confirm, selected=selected["value"])
        return _modal_snapshot(False)

    monkeypatch.setattr(browser, "_snapshot_1688_chat_settings_modal", snapshot)
    result = _resolve(driver, baseline={"product"}, timeout=0.5)
    assert result.success is True
    assert result.selected_handle == "chat"
    assert driver.current_window_handle == "chat"
    assert result.new_handle_count == 2
    assert any(candidate.candidate == result.selected_candidate and candidate.state == "strict_chat" for candidate in result.candidates)
    assert click_counts == {"option": 1, "confirm": 1}


def test_handle_list_reordering_does_not_change_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "noise": "https://example.test/", "valid": STRICT_CHAT_URL},
        ["valid", "noise", "product"],
    )
    original_window_handles = type(driver).window_handles
    calls = {"count": 0}

    def reordered(self):
        calls["count"] += 1
        values = original_window_handles.fget(self)
        return list(reversed(values)) if calls["count"] % 2 else values

    monkeypatch.setattr(type(driver), "window_handles", property(reordered))
    _install_environment(monkeypatch, driver)
    result = _resolve(driver, baseline={"product"})
    assert result.success is True
    assert result.selected_handle == "valid"


def test_resolver_never_closes_baseline_or_candidate_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "one": STRICT_CHAT_URL, "two": STRICT_CHAT_URL},
        ["one", "product", "two"],
    )
    _install_environment(monkeypatch, driver)
    monkeypatch.setattr(
        browser,
        "_close_current_window",
        lambda *_args, **_kwargs: pytest.fail("resolver must never close a window"),
    )
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert set(driver.window_handles) == {"product", "one", "two"}


def test_multiple_settings_candidates_are_ambiguous_without_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver(
        {"product": PRODUCT_URL, "one": PRODUCT_URL, "two": PRODUCT_URL},
        ["two", "product", "one"],
    )
    _install_environment(monkeypatch, driver, modal_handles={"one", "two"})
    monkeypatch.setattr(
        browser,
        "complete_1688_chat_settings_modal",
        lambda *_args, **_kwargs: pytest.fail("ambiguous modals must not be clicked"),
    )
    result = _resolve(driver, baseline={"product"})
    assert result.success is False
    assert result.status == "chat_settings_modal_ambiguous"


def test_delayed_new_handle_is_discovered(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Driver({"product": PRODUCT_URL}, ["product"])

    def appear(_sleep: int) -> None:
        driver.urls["new"] = STRICT_CHAT_URL
        driver.order.insert(0, "new")

    _install_environment(monkeypatch, driver, on_sleep=appear)
    result = _resolve(driver, baseline={"product"}, timeout=0.2)
    assert result.success is True
    assert result.selected_handle == "new"


def test_diagnostic_serialization_omits_raw_selected_handle() -> None:
    source = Path(probe.__file__).read_text(encoding="utf-8")
    record_block = source[source.index('"post_help_target_resolution"'):source.index('post_snapshot =', source.index('"post_help_target_resolution"'))]
    assert "resolution.selected_handle" not in record_block
    assert '"candidates"' in record_block
    assert '"host_category"' in record_block


def test_diagnostic_post_help_categories_are_allowlisted() -> None:
    assert probe._safe_post_help_category("new_12") == "new_12"
    assert probe._safe_post_help_category("wrong_offer_chat_target") == "wrong_offer_chat_target"
    assert probe._safe_post_help_category("def_cbu_web_im_core") == "def_cbu_web_im_core"
    assert probe._safe_post_help_category("https://air.1688.com/?token=secret") == "other"


def test_no_send_probe_records_shared_resolution_without_composer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Driver:
        window_handles = ["product"]
        current_window_handle = "product"
        current_url = PRODUCT_URL
        title = "product"
        quit_called = False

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
            self.quit_called = True

    driver = Driver()
    snapshot = {
        "exact_buttons": [],
        "exact_button_present": False,
        "popup_present": False,
        "embedded_chat_categories": [],
        "challenge_categories": [],
        "frame_summaries": [],
    }
    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(browser, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        browser,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: type("Startup", (), {"driver": driver, "failure": None})(),
    )
    monkeypatch.setattr(browser, "_set_driver_implicit_wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(browser, "_set_driver_page_load_timeout", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        browser,
        "_prepare_1688_task_tabs",
        lambda *_args, **_kwargs: type("Tabs", (), {"product_tab_handle": "product"})(),
    )
    monkeypatch.setattr(
        browser,
        "_open_product_nonblocking",
        lambda *_args, **_kwargs: browser.ProductOpenResult(
            False,
            PRODUCT_URL,
            "product",
            ("product",),
            True,
            "interactive",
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
    monkeypatch.setattr(probe, "_classify_challenges", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(probe, "_snapshot_probe_dom", lambda _driver: snapshot)
    monkeypatch.setattr(probe, "_safe_console_network_categories", lambda _driver: [])
    monkeypatch.setattr(browser, "_unregister_manual_auth_driver", lambda *_args, **_kwargs: None)

    def resolve(*_args, **_kwargs):
        driver.window_handles = ["product", "chat"]
        driver.current_window_handle = "chat"
        driver.current_url = STRICT_CHAT_URL
        driver.title = "1688 chat"
        return browser.PostHelpTargetResolution(
            success=True,
            status="strict_chat_verified",
            selected_handle="chat",
            selected_candidate="new_1",
            resolution_method="direct_help_transition",
            switched_to_chat_window=True,
            baseline_handle_count=1,
            post_handle_count=2,
            new_handle_count=1,
            poll_count=2,
            elapsed_ms=100,
            candidates=(
                browser.PostHelpCandidateObservation(
                    candidate="new_1",
                    is_new=True,
                    state="strict_chat",
                    host_category="air_1688",
                    path_category="def_cbu_web_im",
                ),
            ),
        )

    monkeypatch.setattr(browser, "resolve_1688_post_help_target", resolve)
    monkeypatch.setattr(
        browser,
        "_find_visible_1688_chat_input",
        lambda *_args, **_kwargs: pytest.fail("composer lookup must be unreachable"),
    )
    monkeypatch.setattr(
        browser,
        "send_message_in_open_1688_chat",
        lambda *_args, **_kwargs: pytest.fail("sender must be unreachable"),
    )

    result = probe._sync_diagnose_1688_chat_open_with_uc(
        PRODUCT_URL,
        str(tmp_path / "profile"),
        7,
        OFFER_ID,
        timeline_seconds=0,
    )

    manifest_path = next((tmp_path / "data" / "diagnostics" / "chat_open_probe").glob("*/manifest.json"))
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    resolution_event = next(item for item in payload["timeline"] if item["event"] == "post_help_target_resolution")
    assert result.final_result == "chat_target_verified"
    assert result.browser_closed is True
    assert driver.quit_called is True
    assert result.no_send_flags == probe.NoSendGuard().snapshot()
    assert resolution_event["new_handle_count"] == 1
    assert resolution_event["candidates"] == [
        {
            "candidate": "new_1",
            "challenge_category": "",
            "host_category": "air_1688",
            "is_new": True,
            "path_category": "def_cbu_web_im",
            "state": "strict_chat",
        }
    ]
