from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.browser import chat_open_probe as probe
from app.browser import hello_1688 as hello
from app.services.chat_open_diagnostic_service import ChatOpenDiagnosticService


def _run(coro):
    return asyncio.run(coro)


class _ProbeElement:
    def __init__(self) -> None:
        self.clicked = False

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        self.clicked = True


class _FrameElement:
    def __init__(self, index: int) -> None:
        self.index = index


class _Switch:
    def __init__(self, driver: "_SnapshotDriver") -> None:
        self._driver = driver

    def default_content(self) -> None:
        self._driver.frame_path = ()

    def frame(self, element: _FrameElement) -> None:
        self._driver.frame_path = (*self._driver.frame_path, element.index)

    def window(self, handle: str) -> None:
        if handle not in getattr(self._driver, "window_handles", []):
            raise RuntimeError("missing window")
        self._driver.current_window_handle = handle


class _SnapshotDriver:
    def __init__(self, snapshots: dict[tuple[int, ...], dict]) -> None:
        self.snapshots = snapshots
        self.frame_path: tuple[int, ...] = ()
        self.switch_to = _Switch(self)

    def execute_script(self, script: str, *_args):
        if "chat_open_probe_exact_button_snapshot" in script:
            return self.snapshots.get(self.frame_path, {"exact_buttons": [], "frames": []})
        raise AssertionError(f"unexpected script: {script[:60]}")

    def find_elements(self, *_args):
        frames = self.snapshots.get(self.frame_path, {}).get("frames") or []
        return [_FrameElement(index) for index, _ in enumerate(frames)]


def _candidate(element: _ProbeElement, *, root_context: dict) -> dict:
    return {
        "element": element,
        "exact_text": probe.EXACT_WEB_CHAT_TEXT,
        "root_context": root_context,
        "tag": "button",
        "class_names": "safe-button popover",
        "role": "button",
        "displayed": True,
        "enabled": True,
        "connected": True,
        "rect": {"x": 4, "y": 5, "w": 100, "h": 30},
        "hit_test_category": "self",
        "overlay_category": "none",
        "outer_html_safe": '<button class="safe-button">',
    }


def test_strict_product_target_requires_exact_https_numeric_offer() -> None:
    assert probe._strict_product_offer_id("https://detail.1688.com/offer/994710929378.html") == "994710929378"
    assert probe._strict_product_offer_id("https://detail.1688.com/offer/994710929378.html?private=1") is None
    assert probe._strict_product_offer_id("https://detail.1688.com/offer/abc.html") is None
    assert probe._strict_product_offer_id("https://example.test/offer/994710929378.html") is None


def test_no_send_guard_fails_closed_when_any_send_state_changes() -> None:
    guard = probe.NoSendGuard()
    guard.assert_intact()
    guard.send_clicked = True
    with pytest.raises(RuntimeError, match="no_send_guard_violated"):
        guard.assert_intact()


def test_isolated_probe_and_service_do_not_import_approval_claim_or_send_services() -> None:
    probe_source = Path(probe.__file__).read_text(encoding="utf-8")
    service_source = Path(__file__).resolve().parents[1].joinpath("app/services/chat_open_diagnostic_service.py").read_text(encoding="utf-8")
    forbidden = ("send_1688_reply_service", "issue_pending_1688_send_approval", "claim_approved_pending_1688_send", "send_message_in_open_1688_chat")
    for symbol in forbidden:
        assert symbol not in probe_source
        assert symbol not in service_source


def test_shadow_aware_snapshot_uses_same_traversal_shape_for_main_and_shadow_button() -> None:
    main = _ProbeElement()
    shadow = _ProbeElement()
    driver = _SnapshotDriver(
        {
            (): {
                "exact_buttons": [
                    _candidate(main, root_context={"kind": "main_document", "shadow_depth": 0, "path": []}),
                    _candidate(shadow, root_context={"kind": "open_shadow_root", "shadow_depth": 2, "path": [3, 1]}),
                ],
                "popup_present": True,
                "challenge_categories": ["version_selection_popup"],
                "frames": [],
            }
        }
    )

    first = probe._snapshot_probe_dom(driver)
    second = probe._snapshot_probe_dom(driver)

    assert [item["root_context"]["kind"] for item in first["exact_buttons"]] == ["main_document", "open_shadow_root"]
    assert [item["root_context"] for item in first["exact_buttons"]] == [item["root_context"] for item in second["exact_buttons"]]
    assert probe._ordinary_click(probe._first_exact_button(first)["element"]) is True
    assert main.clicked is True


def test_snapshot_records_accessible_iframe_and_never_enters_cross_origin_frame() -> None:
    iframe_button = _ProbeElement()
    driver = _SnapshotDriver(
        {
            (): {
                "exact_buttons": [],
                "frames": [
                    {"index": 0, "accessibility": "same_origin", "origin_category": "same_origin"},
                    {"index": 1, "accessibility": "cross_origin", "origin_category": "1688"},
                ],
                "challenge_categories": [],
            },
            (0,): {
                "exact_buttons": [_candidate(iframe_button, root_context={"kind": "iframe", "shadow_depth": 0, "path": [0]})],
                "frames": [],
                "challenge_categories": [],
            },
        }
    )

    snapshot = probe._snapshot_probe_dom(driver)

    assert snapshot["exact_buttons"][0]["frame_path"] == [0]
    root = snapshot["frame_summaries"][0]
    assert {item["accessibility"] for item in root["frames"]} == {"same_origin", "cross_origin"}
    assert all(summary["frame_path"] != [1] for summary in snapshot["frame_summaries"])


def test_wrong_or_client_button_is_not_an_exact_web_chat_candidate() -> None:
    snapshot = {
        "exact_buttons": [
            {"exact_text": "\u4f7f\u7528\u5ba2\u6237\u7aef", "element": _ProbeElement()},
            {"exact_text": "\u626b\u7801\u767b\u5f55", "element": _ProbeElement()},
        ]
    }
    assert probe._first_exact_button(snapshot) is None


@pytest.mark.parametrize(
    "category",
    ["login_required", "captcha", "slider", "anti_bot_risk_control", "phone_sms_confirmation"],
)
def test_challenge_categories_are_allowlisted_without_raw_content(category: str) -> None:
    assert probe._safe_categories([category, "private text", "token=secret"]) == {category}


def test_probe_uses_the_production_challenge_classifier_without_legacy_text_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _SnapshotDriver({(): {"exact_buttons": [], "frames": []}})
    calls: list[object] = []

    def classify(shared_driver: object) -> list[str]:
        calls.append(shared_driver)
        return ["login_required"]

    monkeypatch.setattr(probe.browser, "_visible_1688_challenge_categories", classify)

    assert probe._classify_challenges(driver) == ["login_required"]
    assert probe._snapshot_probe_dom(driver)["challenge_categories"] == ["login_required"]
    assert calls == [driver, driver]
    source = Path(probe.__file__).read_text(encoding="utf-8")
    assert "const challenges =" not in source
    assert "rootText" not in source


def test_visible_product_login_markers_are_structural_login_required_evidence() -> None:
    class Driver:
        current_url = "https://detail.1688.com/offer/994710929378.html"

        def execute_script(self, _script: str, specs, _include_evidence: bool):
            selectors = dict(specs)["login_required"]
            assert ".unlogin-lead" in selectors
            assert "button.login-button" in selectors
            return {"categories": ["login_required"], "evidence": []}

    assert hello._visible_1688_challenge_categories(Driver()) == ["login_required"]


def test_console_network_sanitization_drops_message_bodies_headers_and_queries() -> None:
    browser_entry = {
        "level": "SEVERE",
        "message": "Blocked popup https://example.test/path?token=secret Authorization: Bearer secret",
    }
    performance_entry = {
        "message": json.dumps(
            {
                "message": {
                    "method": "Network.responseReceived",
                    "params": {"response": {"status": 503, "url": "https://detail.1688.com/offer/1.html?cookie=secret"}},
                }
            }
        )
    }
    safe = [probe._sanitize_log_entry(browser_entry, log_type="browser"), probe._sanitize_log_entry(performance_entry, log_type="performance")]
    rendered = repr(safe)
    assert safe[0] == {"severity": "error", "category": "popup_blocked"}
    assert safe[1] == {
        "severity": "info",
        "category": "response_5xx",
        "origin_category": "detail.1688.com",
        "route_category": "product_offer",
    }
    for secret in ("token", "Authorization", "cookie", "example.test"):
        assert secret not in rendered


def test_observation_never_treats_popup_disappearance_as_chat_success(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = SimpleNamespace(
        window_handles=["main"],
        current_url="https://detail.1688.com/offer/994710929378.html",
        title="product",
    )
    post_snapshot = {
        "exact_buttons": [],
        "exact_button_present": False,
        "popup_present": False,
        "embedded_chat_categories": [],
        "challenge_categories": [],
        "frame_summaries": [],
    }
    monkeypatch.setattr(probe, "_snapshot_probe_dom", lambda _driver: post_snapshot)
    monkeypatch.setattr(probe, "_safe_console_network_categories", lambda _driver: [])

    result = probe._observe_post_click(
        driver,
        requested_offer_id="994710929378",
        pre_snapshot={"exact_button_present": True},
        timeline_seconds=0,
        record=lambda *_args: None,
        dom_metadata={"snapshots": []},
    )

    assert result == "popup_click_effect_observed"
    assert result != "chat_target_verified"


def test_observation_classifies_popup_no_effect_embedded_and_delayed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = SimpleNamespace(
        window_handles=["main"],
        current_url="https://detail.1688.com/offer/994710929378.html",
        title="product",
    )
    no_effect = {
        "exact_buttons": [{"exact_text": probe.EXACT_WEB_CHAT_TEXT}],
        "exact_button_present": True,
        "popup_present": True,
        "embedded_chat_categories": [],
        "challenge_categories": [],
        "frame_summaries": [],
    }
    monkeypatch.setattr(probe, "_snapshot_probe_dom", lambda _driver: no_effect)
    monkeypatch.setattr(probe, "_safe_console_network_categories", lambda _driver: [])
    assert probe._observe_post_click(
        driver,
        requested_offer_id="994710929378",
        pre_snapshot={"exact_button_present": True},
        timeline_seconds=0,
        record=lambda *_args: None,
        dom_metadata={"snapshots": []},
    ) == "popup_click_no_effect"

    embedded = {**no_effect, "exact_buttons": [], "exact_button_present": False, "embedded_chat_categories": ["chat_frame"]}
    monkeypatch.setattr(probe, "_snapshot_probe_dom", lambda _driver: embedded)
    assert probe._observe_post_click(
        driver,
        requested_offer_id="994710929378",
        pre_snapshot={"exact_button_present": True},
        timeline_seconds=0,
        record=lambda *_args: None,
        dom_metadata={"snapshots": []},
    ) == "embedded_chat_detected"

    def delayed_snapshot(_driver):
        driver.window_handles = ["main", "chat"]
        driver.current_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=994710929378"
        return {**embedded, "embedded_chat_categories": []}

    monkeypatch.setattr(probe, "_snapshot_probe_dom", delayed_snapshot)
    assert probe._observe_post_click(
        driver,
        requested_offer_id="994710929378",
        pre_snapshot={"exact_button_present": True},
        timeline_seconds=0,
        record=lambda *_args: None,
        dom_metadata={"snapshots": []},
    ) == "delayed_transition_detected"


def test_service_rejects_missing_non_owner_and_invalid_target_before_probe() -> None:
    calls: list[dict] = []

    async def runner(**kwargs):
        calls.append(kwargs)
        raise AssertionError("browser probe must not run")

    async def missing(**_kwargs):
        return None

    assert _run(ChatOpenDiagnosticService(task_loader=missing, probe_runner=runner).diagnose(task_id=1, telegram_user_id=1)).final_result == "task_not_found"

    async def other_owner(**_kwargs):
        return SimpleNamespace(telegram_user_id=2, product_url="https://detail.1688.com/offer/1.html")

    assert _run(ChatOpenDiagnosticService(task_loader=other_owner, probe_runner=runner).diagnose(task_id=1, telegram_user_id=1)).final_result == "forbidden"

    async def invalid_target(**_kwargs):
        return SimpleNamespace(telegram_user_id=1, product_url="https://detail.1688.com/offer/invalid.html")

    assert _run(ChatOpenDiagnosticService(task_loader=invalid_target, probe_runner=runner).diagnose(task_id=1, telegram_user_id=1)).error == "invalid_product_target"
    assert calls == []


def test_service_passes_only_url_user_task_and_numeric_offer_to_probe() -> None:
    calls: list[dict] = []

    async def loader(**_kwargs):
        return SimpleNamespace(telegram_user_id=7, product_url="https://detail.1688.com/offer/994710929378.html")

    async def runner(**kwargs):
        calls.append(kwargs)
        return probe.ChatOpenProbeResult(
            final_result="popup_click_no_effect",
            task_id=kwargs["task_id"],
            offer_id=kwargs["requested_offer_id"],
            diagnostic_id="data/diagnostics/chat_open_probe/example",
            browser_started=True,
            browser_closed=True,
            no_send_flags=probe.NoSendGuard().snapshot(),
        )

    outcome = _run(ChatOpenDiagnosticService(task_loader=loader, probe_runner=runner).diagnose(task_id=9, telegram_user_id=7))

    assert outcome.final_result == "popup_click_no_effect"
    assert calls == [{"product_url": "https://detail.1688.com/offer/994710929378.html", "user_id": 7, "task_id": 9, "requested_offer_id": "994710929378"}]


def test_service_preserves_only_sanitized_same_offer_global_navigation_provenance() -> None:
    calls: list[dict] = []
    canonical = "https://detail.1688.com/offer/994710929378.html"
    global_url = f"{canonical}?offerId=994710929378&spm=1688global.home/2025.recommendpart.3"

    async def loader(**_kwargs):
        return SimpleNamespace(
            telegram_user_id=7,
            product_url=canonical,
            pending_suggested_reply_json={
                "source_provenance": {
                    "raw_source_url": global_url,
                    "global_origin": True,
                    "source_context": "1688global.home",
                }
            },
        )

    async def runner(**kwargs):
        calls.append(kwargs)
        return probe.ChatOpenProbeResult(
            final_result="challenge_detected",
            task_id=kwargs["task_id"],
            offer_id=kwargs["requested_offer_id"],
            no_send_flags=probe.NoSendGuard().snapshot(),
        )

    outcome = _run(ChatOpenDiagnosticService(task_loader=loader, probe_runner=runner).diagnose(task_id=9, telegram_user_id=7))

    assert outcome.final_result == "challenge_detected"
    assert calls[0]["product_url"] == canonical
    assert calls[0]["navigation_url"] == global_url


@pytest.mark.parametrize(
    "raw_source_url",
    [
        "https://detail.1688.com/offer/111.html?offerId=111&spm=1688global.home/2025.recommendpart.3",
        "https://detail.1688.com/offer/994710929378.html?offerId=994710929378&spm=1688global.home/2025.recommendpart.3&token=secret",
        "https://detail.1688.com/offer/994710929378.html?spm=1688global.homeevil/2025",
    ],
)
def test_service_rejects_mismatched_or_unsanitized_navigation_provenance(raw_source_url: str) -> None:
    calls: list[dict] = []
    canonical = "https://detail.1688.com/offer/994710929378.html"

    async def loader(**_kwargs):
        return SimpleNamespace(
            telegram_user_id=7,
            product_url=canonical,
            pending_suggested_reply_json={
                "source_provenance": {
                    "raw_source_url": raw_source_url,
                    "global_origin": True,
                    "source_context": "1688global.home",
                }
            },
        )

    async def runner(**kwargs):
        calls.append(kwargs)
        return probe.ChatOpenProbeResult(
            final_result="diagnostic_inconclusive",
            task_id=kwargs["task_id"],
            offer_id=kwargs["requested_offer_id"],
            no_send_flags=probe.NoSendGuard().snapshot(),
        )

    outcome = _run(
        ChatOpenDiagnosticService(task_loader=loader, probe_runner=runner).diagnose(
            task_id=9,
            telegram_user_id=7,
        )
    )

    assert outcome.error == "invalid_navigation_provenance"
    assert outcome.browser_started is False
    assert calls == []


def test_probe_rejects_invalid_navigation_provenance_before_profile_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def acquire(**_kwargs):
        raise AssertionError("profile lock must not be acquired")

    monkeypatch.setattr(probe, "acquire_1688_browser_profile_lock", acquire)
    result = _run(
        probe.diagnose_1688_chat_open_with_uc(
            product_url="https://detail.1688.com/offer/994710929378.html",
            navigation_url="https://detail.1688.com/offer/994710929378.html?token=secret",
            user_id=7,
            task_id=9,
            requested_offer_id="994710929378",
        )
    )

    assert result.error_category == "invalid_navigation_provenance"
    assert result.browser_started is False


def test_sync_probe_snapshot_failure_never_uses_legacy_click_and_closes_browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    element = _ProbeElement()

    class Driver(_SnapshotDriver):
        def __init__(self):
            super().__init__({(): {"exact_buttons": [_candidate(element, root_context={"kind": "open_shadow_root", "shadow_depth": 1, "path": [2]})], "popup_present": True, "challenge_categories": [], "frames": []}})
            self.window_handles = ["main"]
            self.current_url = "https://detail.1688.com/offer/994710929378.html"
            self.title = "product"
            self.quit_called = False

        def execute_script(self, script: str, *_args):
            if "chat_open_probe_exact_button_snapshot" in script:
                if element.clicked:
                    return {"exact_buttons": [], "popup_present": False, "challenge_categories": [], "frames": [], "document_ready_state": "complete"}
                return self.snapshots[()]["exact_buttons"] and {**self.snapshots[()], "document_ready_state": "interactive"}
            if "chat_open_probe_resource_summary" in script:
                return {"resource_count": 2, "initiator_counts": {"script": 1, "img": 1}}
            if script.strip() == "window.stop();":
                return None
            return None

        def save_screenshot(self, path: str) -> bool:
            Path(path).write_bytes(b"screenshot")
            return True

        def quit(self) -> None:
            self.quit_called = True

        def get_log(self, _kind: str):
            return []

    driver = Driver()
    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(hello, "_start_uc_driver_with_startup_retry", lambda *_args, **_kwargs: SimpleNamespace(driver=driver, failure=None))
    monkeypatch.setattr(hello, "_set_driver_implicit_wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hello, "_set_driver_page_load_timeout", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hello, "_prepare_1688_task_tabs", lambda *_args, **_kwargs: SimpleNamespace(product_tab_handle="main"))
    monkeypatch.setattr(
        hello,
        "_open_product_nonblocking",
        lambda *_args, **_kwargs: hello.ProductOpenResult(False, driver.current_url, "main", ("main",), True, "interactive", True, True, True, 1),
    )
    monkeypatch.setattr(hello, "click_supplier_help_button_fast", lambda *_args, **_kwargs: hello.HelpButtonClickResult(True, True, 1, method="seller_card"))
    monkeypatch.setattr(hello, "_unregister_manual_auth_driver", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hello, "send_message_in_open_1688_chat", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("send must be unreachable")))
    monkeypatch.setattr(hello, "_find_visible_1688_chat_input", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("composer lookup must be unreachable")))

    result = probe._sync_diagnose_1688_chat_open_with_uc(
        "https://detail.1688.com/offer/994710929378.html",
        str(tmp_path / "profile"),
        6,
        "994710929378",
        timeline_seconds=0,
    )

    manifest = next((tmp_path / "data" / "diagnostics" / "chat_open_probe").glob("*/manifest.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert result.final_result == "diagnostic_inconclusive"
    assert result.error_category == "post_help_target_unresolved"
    assert result.browser_closed is True
    assert driver.quit_called is True
    assert payload["no_send_before_browser_launch"] == probe.NoSendGuard().snapshot()
    assert payload["no_send_finally"] == probe.NoSendGuard().snapshot()
    assert payload["screenshots"]["pre_click"]["saved"] is True
    assert payload["screenshots"]["post_click"]["saved"] is True
    assert element.clicked is False
    assert all(event["event"] != "exact_web_chat_click" for event in payload["timeline"])


def test_async_probe_releases_profile_lock_without_a_send_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    lease = SimpleNamespace(acquired=True, released=False)
    lease.release = lambda: setattr(lease, "released", True)

    async def acquire(**_kwargs):
        return lease

    monkeypatch.setattr(probe, "acquire_1688_browser_profile_lock", acquire)
    monkeypatch.setattr(probe.browser, "_browser_profile_dir", lambda _user_id: Path("C:/safe/profile"))
    monkeypatch.setattr(
        probe,
        "_sync_diagnose_1688_chat_open_with_uc",
        lambda *_args: probe.ChatOpenProbeResult(
            final_result="diagnostic_inconclusive",
            task_id=6,
            offer_id="994710929378",
            no_send_flags=probe.NoSendGuard().snapshot(),
        ),
    )
    monkeypatch.setattr(probe.browser, "send_1688_message_with_uc", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("sender must be unreachable")))

    result = _run(
        probe.diagnose_1688_chat_open_with_uc(
            product_url="https://detail.1688.com/offer/994710929378.html",
            user_id=6,
            task_id=6,
            requested_offer_id="994710929378",
        )
    )

    assert result.final_result == "diagnostic_inconclusive"
    assert lease.released is True


def test_startup_failure_writes_privacy_safe_attempt_artifact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    records = (
        hello.UcStartupAttemptRecord(
            attempt_number=1,
            attempt_name="primary_bot_options",
            profile_identifier="profile_a1b2c3d4e5f6",
            constructor_result="failure",
            exception_type="SessionNotCreatedException",
            exception_category="SessionNotCreatedException",
            debug_address_known=True,
            debug_host_category="loopback",
            debug_port_known=True,
            debug_port=58123,
        ),
        hello.UcStartupAttemptRecord(
            attempt_number=2,
            attempt_name="smoke_style_profile_fallback",
            profile_identifier="profile_a1b2c3d4e5f6",
            constructor_result="failure",
            exception_type="SessionNotCreatedException",
            exception_category="SessionNotCreatedException",
        ),
    )
    failure = hello.UcStartupFailure(
        final_result="browser_start_failed",
        error="browser_start_failed",
        reason="SessionNotCreatedException",
        startup_attempts=("primary_bot_options", "smoke_style_profile_fallback"),
        profile_dir="C:/private/client_9988776655",
        startup_attempt_records=records,
    )
    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: hello.UcStartupResult(
            failure=failure,
            startup_attempt_records=records,
        ),
    )

    result = probe._sync_diagnose_1688_chat_open_with_uc(
        "https://detail.1688.com/offer/994710929378.html",
        "C:/private/client_9988776655",
        6,
        "994710929378",
        timeline_seconds=0,
    )

    artifact_root = next((tmp_path / "data" / "diagnostics" / "chat_open_probe").iterdir())
    startup_payload = json.loads((artifact_root / "browser_startup.json").read_text(encoding="utf-8"))
    manifest = json.loads((artifact_root / "manifest.json").read_text(encoding="utf-8"))
    assert result.final_result == "diagnostic_failed"
    assert result.browser_started is False
    assert result.browser_closed is True
    assert result.no_send_flags == probe.NoSendGuard().snapshot()
    assert len(startup_payload["attempts"]) == 2
    assert startup_payload["capture_limit_bytes_per_attempt"] == 16 * 1024
    assert startup_payload["startup_output_capture"] == "unavailable_uc_popen_not_exposed"
    assert startup_payload["devtools_probe"] == "not_attempted_no_extra_wait"
    assert startup_payload["final_result"] == "diagnostic_failed"
    assert startup_payload["final_mapped_error"] == "browser_start_failed"
    assert manifest["browser_startup_written"] is True
    rendered = json.dumps(startup_payload, ensure_ascii=False)
    assert "C:/private" not in rendered
    assert "9988776655" not in rendered


def test_startup_telemetry_write_failure_preserves_diagnostic_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    record = hello.UcStartupAttemptRecord(
        attempt_number=1,
        attempt_name="primary_bot_options",
        profile_identifier="profile_a1b2c3d4e5f6",
        constructor_result="failure",
    )
    failure = hello.UcStartupFailure(
        final_result="browser_start_failed",
        error="browser_start_failed",
        reason="browser_start_failed",
        startup_attempts=("primary_bot_options",),
        profile_dir="masked",
        startup_attempt_records=(record,),
    )
    original_write_json = probe._write_json

    def write_json(path: Path, payload: dict) -> None:
        if path.name == "browser_startup.json":
            raise OSError("synthetic telemetry write failure")
        original_write_json(path, payload)

    monkeypatch.setattr(probe, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(probe, "_write_json", write_json)
    monkeypatch.setattr(hello, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: hello.UcStartupResult(
            failure=failure,
            startup_attempt_records=(record,),
        ),
    )

    result = probe._sync_diagnose_1688_chat_open_with_uc(
        "https://detail.1688.com/offer/994710929378.html",
        "masked",
        6,
        "994710929378",
        timeline_seconds=0,
    )

    artifact_root = next((tmp_path / "data" / "diagnostics" / "chat_open_probe").iterdir())
    manifest = json.loads((artifact_root / "manifest.json").read_text(encoding="utf-8"))
    assert result.final_result == "diagnostic_failed"
    assert result.error_category == "browser_start_failed"
    assert result.browser_closed is True
    assert result.no_send_flags == probe.NoSendGuard().snapshot()
    assert manifest["browser_startup_written"] is False
    assert not (artifact_root / "browser_startup.json").exists()


def test_diagnostic_command_rejects_non_admin_before_service(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.bot.negotiation_1688 as bot

    answers: list[str] = []

    class Message:
        text = "/diagnose_1688_chat 6"
        from_user = SimpleNamespace(id=6)

        async def answer(self, text: str, **_kwargs) -> None:
            answers.append(text)

    class OwnerLog:
        def is_admin(self, _user_id):
            return False

    class DiagnosticService:
        async def diagnose(self, **_kwargs):
            raise AssertionError("service must not run for non-admin")

    monkeypatch.setattr(bot, "local_owner_log_service", OwnerLog())
    monkeypatch.setattr(bot, "chat_open_diagnostic_service", DiagnosticService())
    _run(bot.diagnose_1688_chat_handler(Message()))
    assert answers == ["Access denied: admin only."]


def test_diagnostic_command_uses_only_diagnostic_service_for_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.bot.negotiation_1688 as bot

    answers: list[str] = []
    lease = SimpleNamespace(released=False)
    lease.release = lambda: setattr(lease, "released", True)

    class Message:
        text = "/diagnose_1688_chat 6"
        from_user = SimpleNamespace(id=6)

        async def answer(self, text: str, **_kwargs) -> None:
            answers.append(text)

    class OwnerLog:
        def is_admin(self, _user_id):
            return True

    class Guard:
        async def try_acquire(self, **kwargs):
            assert kwargs["chrome_job_type"] == "owner_chat_open_diagnostic"
            return lease

    class DiagnosticService:
        async def diagnose(self, **kwargs):
            assert kwargs == {"task_id": 6, "telegram_user_id": 6}
            return SimpleNamespace(
                task_id=6,
                final_result="popup_click_no_effect",
                diagnostic_id="data/diagnostics/chat_open_probe/safe",
                error="",
                browser_closed=True,
                no_send_flags=probe.NoSendGuard().snapshot(),
            )

    monkeypatch.setattr(bot, "local_owner_log_service", OwnerLog())
    monkeypatch.setattr(bot, "chrome_heavy_job_guard", Guard())
    monkeypatch.setattr(bot, "chat_open_diagnostic_service", DiagnosticService())
    monkeypatch.setattr(bot, "send_1688_reply_service", SimpleNamespace(send_latest_pending_reply=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("send service must be unreachable"))))
    _run(bot.diagnose_1688_chat_handler(Message()))

    assert lease.released is True
    assert answers and "No-send guard: intact" in answers[-1]
