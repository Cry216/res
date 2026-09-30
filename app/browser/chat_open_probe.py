from __future__ import annotations

"""Owner-triggered, no-send evidence collection for the 1688 chat handoff.

This module intentionally does not import a sender, a composer helper, or a
pending-send repository.  It is a bounded browser probe, not a second send
implementation.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.browser import hello_1688 as browser
from app.core.config import ROOT_DIR
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.supplier_message_planner import validated_1688_global_navigation_url


logger = logging.getLogger(__name__)

EXACT_WEB_CHAT_TEXT = "1688\u7f51\u9875\u7248\u804a\u5929"
PROBE_TIMELINE_SECONDS = 10.0
PROBE_TIMELINE_POLL_SECONDS = 0.5
PROBE_MAX_FRAME_DEPTH = 3
PROBE_MAX_FRAME_COUNT = 16
_NO_SEND_FLAG_NAMES = (
    "diagnostic_mode",
    "message_text_available",
    "approval_created",
    "send_claim_created",
    "composer_lookup_called",
    "message_inserted",
    "send_clicked",
    "message_sent",
)


@dataclass(slots=True)
class NoSendGuard:
    diagnostic_mode: bool = True
    message_text_available: bool = False
    approval_created: bool = False
    send_claim_created: bool = False
    composer_lookup_called: bool = False
    message_inserted: bool = False
    send_clicked: bool = False
    message_sent: bool = False

    def snapshot(self) -> dict[str, bool]:
        return {name: bool(getattr(self, name)) for name in _NO_SEND_FLAG_NAMES}

    def assert_intact(self) -> None:
        flags = self.snapshot()
        if not flags["diagnostic_mode"] or any(value for key, value in flags.items() if key != "diagnostic_mode"):
            raise RuntimeError("no_send_guard_violated")


@dataclass(slots=True)
class ChatOpenProbeResult:
    final_result: str
    task_id: int
    offer_id: str
    diagnostic_id: str = ""
    error_category: str = ""
    browser_started: bool = False
    browser_closed: bool = False
    no_send_flags: dict[str, bool] = field(default_factory=dict)


class _WindowStopProbeDriver:
    """Pass-through driver that records safe resource summaries around stop()."""

    def __init__(self, driver: Any, recorder: Callable[[str, dict[str, Any]], None]) -> None:
        self._driver = driver
        self._recorder = recorder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._driver, name)

    def execute_script(self, script: str, *args: Any) -> Any:
        if script.strip() == "window.stop();":
            self._recorder("before_window_stop", _safe_resource_summary(self._driver))
            value = self._driver.execute_script(script, *args)
            self._recorder("after_window_stop", _safe_resource_summary(self._driver))
            return value
        return self._driver.execute_script(script, *args)


async def diagnose_1688_chat_open_with_uc(
    *,
    product_url: str,
    user_id: int,
    task_id: int,
    requested_offer_id: str,
    navigation_url: str | None = None,
    timeline_seconds: float = PROBE_TIMELINE_SECONDS,
) -> ChatOpenProbeResult:
    """Run a bounded, no-send browser probe with an exclusive profile lease."""

    if _strict_product_offer_id(product_url) != str(requested_offer_id):
        return ChatOpenProbeResult(
            final_result="diagnostic_failed",
            task_id=task_id,
            offer_id=str(requested_offer_id),
            error_category="invalid_product_target",
            no_send_flags=NoSendGuard().snapshot(),
        )
    if navigation_url is not None and validated_1688_global_navigation_url(
        navigation_url,
        canonical_url=product_url,
    ) is None:
        return ChatOpenProbeResult(
            final_result="diagnostic_failed",
            task_id=task_id,
            offer_id=str(requested_offer_id),
            error_category="invalid_navigation_provenance",
            no_send_flags=NoSendGuard().snapshot(),
        )

    lease = await acquire_1688_browser_profile_lock(telegram_user_id=user_id, wait_seconds=0)
    if not lease.acquired:
        return ChatOpenProbeResult(
            final_result="diagnostic_failed",
            task_id=task_id,
            offer_id=str(requested_offer_id),
            error_category="browser_profile_busy",
            no_send_flags=NoSendGuard().snapshot(),
        )

    try:
        return await asyncio.to_thread(
            _sync_diagnose_1688_chat_open_with_uc,
            product_url,
            str(browser._browser_profile_dir(user_id)),
            task_id,
            str(requested_offer_id),
            timeline_seconds,
            navigation_url,
        )
    finally:
        lease.release()


def _sync_diagnose_1688_chat_open_with_uc(
    product_url: str,
    profile_dir: str,
    task_id: int,
    requested_offer_id: str,
    timeline_seconds: float = PROBE_TIMELINE_SECONDS,
    navigation_url: str | None = None,
) -> ChatOpenProbeResult:
    """Synchronous implementation. It has no message parameter by design."""

    guard = NoSendGuard()
    guard.assert_intact()
    product_navigation_url = product_url
    if navigation_url is not None:
        validated_navigation_url = validated_1688_global_navigation_url(
            navigation_url,
            canonical_url=product_url,
        )
        if validated_navigation_url is None:
            return _probe_result(
                "diagnostic_failed",
                task_id,
                requested_offer_id,
                "",
                "invalid_navigation_provenance",
                False,
                False,
                guard,
            )
        product_navigation_url = validated_navigation_url
    artifact_dir, diagnostic_id = _create_artifact_dir(task_id)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "diagnostic_id": diagnostic_id,
        "task_id": int(task_id),
        "offer_id": str(requested_offer_id),
        "diagnostic_mode": True,
        "product_target": _safe_url_category(product_url),
        "global_origin_navigation_preserved": product_navigation_url != product_url,
        "no_send_before_browser_launch": guard.snapshot(),
        "no_send_finally": {},
        "timeline": [],
        "dom_metadata_file": "dom_metadata.json",
        "pre_click_screenshot": "pre_click.png",
        "post_click_screenshot": "post_click.png",
    }
    dom_metadata: dict[str, Any] = {"snapshots": []}
    driver: Any | None = None
    browser_started = False
    browser_closed = False
    final_result = "diagnostic_inconclusive"
    error_category = ""
    result: ChatOpenProbeResult | None = None
    startup_failure_records: tuple[Any, ...] = ()

    def record(event: str, payload: dict[str, Any]) -> None:
        manifest["timeline"].append(
            {"elapsed_ms": int((time.monotonic() - started) * 1000), "event": event, **payload}
        )

    started = time.monotonic()
    try:
        _write_json(artifact_dir / "manifest.json", manifest)
        browser._ensure_selenium_available()
        startup = browser._start_uc_driver_with_startup_retry(
            profile_dir,
            headless=browser._uc_headless_enabled(False),
            visible_debug=False,
            startup_context="owner_chat_open_probe",
        )
        if startup.failure is not None:
            failure = startup.failure
            startup_failure_records = tuple(
                getattr(startup, "startup_attempt_records", ())
                or getattr(failure, "startup_attempt_records", ())
                or ()
            )
            error_category = _safe_failure_category(getattr(failure, "final_result", ""))
            final_result = "diagnostic_failed"
            record("browser_start_failed", {"category": error_category})
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, False, False, guard)
            return result

        driver = startup.driver
        browser_started = True
        browser._set_driver_implicit_wait(driver, 0)
        browser._set_driver_page_load_timeout(driver, browser.PRODUCT_LOAD_TIMEOUT_SECONDS)
        record("browser_started", {"category": "uc_started"})

        proxy = _WindowStopProbeDriver(driver, record)
        tab_cleanup = browser._prepare_1688_task_tabs(
            proxy,
            requested_offer_id=requested_offer_id,
            visible_debug=False,
        )
        product_open = browser._open_product_nonblocking(
            proxy,
            product_navigation_url,
            requested_offer_id=requested_offer_id,
            reusable_product_tab_handle=tab_cleanup.product_tab_handle,
            visible_debug=False,
            flow_deadline=None,
        )
        record(
            "product_open",
            {
                "product_url_verified": bool(product_open.product_tab_url_verified),
                "product_usable": bool(product_open.product_usable),
                "ready_state_before_stop": _safe_ready_state(product_open.document_ready_state),
                "window_stop_invoked": bool(product_open.window_stop_called),
                "driver_get_timeout": bool(product_open.driver_get_timeout),
            },
        )
        if not product_open.product_tab_url_verified or not product_open.product_usable:
            final_result = "diagnostic_failed"
            error_category = "product_target_not_usable"
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
            return result

        before_challenge_evidence: list[dict[str, Any]] = []
        before_challenge = _classify_challenges(driver, evidence=before_challenge_evidence)
        if before_challenge:
            record(
                "challenge_before_click",
                {
                    "challenge_categories": before_challenge,
                    "challenge_evidence": before_challenge_evidence,
                },
            )
            final_result = "challenge_detected"
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, "", browser_started, False, guard)
            return result

        handles_before_help = set(browser._safe_window_handles(driver) or [])
        help_result = browser.click_supplier_help_button_fast(
            driver,
            visible_debug=False,
            timeout_seconds=browser.HELP_BUTTON_FAST_TIMEOUT_SECONDS,
        )
        record(
            "supplier_help_click",
            {
                "found": bool(help_result.found),
                "clicked": bool(help_result.clicked),
                "method_category": _safe_help_method(help_result.method),
                "failure_category": _safe_failure_category(help_result.failure_reason),
            },
        )
        if not help_result.clicked:
            final_result = "diagnostic_inconclusive"
            error_category = "supplier_help_not_clicked"
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
            return result

        pre_snapshot = _snapshot_probe_dom(driver)
        dom_metadata["snapshots"].append({"phase": "pre_click", **_snapshot_for_artifact(pre_snapshot)})
        record("pre_click_state", _timeline_state(driver, pre_snapshot, requested_offer_id))
        _safe_screenshot(driver, artifact_dir / "pre_click.png", manifest, "pre_click")

        resolution = browser.resolve_1688_post_help_target(
            driver,
            handles_before=handles_before_help,
            requested_offer_id=requested_offer_id,
            same_handle_candidate=product_open.product_tab_handle,
            visible_debug=False,
            timeout_seconds=max(0.0, min(float(timeline_seconds), 12.0)),
        )
        record(
            "post_help_target_resolution",
            {
                "status": _safe_post_help_category(resolution.status),
                "failure_category": _safe_post_help_category(resolution.failure_category),
                "baseline_handle_count": int(resolution.baseline_handle_count),
                "post_handle_count": int(resolution.post_handle_count),
                "new_handle_count": int(resolution.new_handle_count),
                "poll_count": int(resolution.poll_count),
                "elapsed_ms": int(resolution.elapsed_ms),
                "selected_candidate": _safe_post_help_category(resolution.selected_candidate),
                "resolution_method": _safe_post_help_category(resolution.resolution_method),
                "modal_seen": bool(resolution.modal_seen),
                "strict_chat_verified": bool(resolution.success),
                "candidates": [
                    {
                        "candidate": _safe_post_help_category(candidate.candidate),
                        "is_new": bool(candidate.is_new),
                        "state": _safe_post_help_category(candidate.state),
                        "host_category": _safe_post_help_category(candidate.host_category),
                        "path_category": _safe_post_help_category(candidate.path_category),
                        "challenge_category": _safe_post_help_category(candidate.challenge_category),
                    }
                    for candidate in resolution.candidates
                ],
            },
        )
        post_snapshot = _snapshot_probe_dom(driver)
        dom_metadata["snapshots"].append({"phase": "post_resolution", **_snapshot_for_artifact(post_snapshot)})
        record("post_click_state", _timeline_state(driver, post_snapshot, requested_offer_id))
        if resolution.success:
            final_result = "chat_target_verified"
            error_category = ""
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
            return result
        if resolution.status in {"login_required", "manual_action_required"}:
            final_result = "challenge_detected"
            error_category = ""
            result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
            return result
        final_result = "diagnostic_inconclusive"
        error_category = _safe_post_help_category(resolution.failure_category or resolution.status)
        result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
        return result
    except Exception as exc:
        attached_startup_records = tuple(getattr(exc, "_uc_startup_attempt_records", ()) or ())
        if attached_startup_records:
            startup_failure_records = attached_startup_records
        logger.info("chat_open_probe_failed category=%s", exc.__class__.__name__)
        final_result = "diagnostic_failed"
        error_category = _safe_exception_category(exc)
        record("diagnostic_exception", {"category": error_category})
        result = _probe_result(final_result, task_id, requested_offer_id, diagnostic_id, error_category, browser_started, False, guard)
        return result
    finally:
        _safe_screenshot(driver, artifact_dir / "post_click.png", manifest, "post_click")
        manifest["console_network"] = _safe_console_network_categories(driver)
        try:
            guard.assert_intact()
        except RuntimeError:
            final_result = "diagnostic_failed"
            error_category = "no_send_guard_violated"
        manifest["final_result"] = final_result
        manifest["error_category"] = error_category
        manifest["no_send_finally"] = guard.snapshot()
        manifest["browser_closed"] = _close_probe_driver(driver)
        browser_closed = bool(manifest["browser_closed"])
        if result is not None:
            result.final_result = final_result
            result.error_category = error_category
            result.browser_closed = browser_closed
            result.no_send_flags = guard.snapshot()
        if startup_failure_records:
            manifest["browser_startup_file"] = "browser_startup.json"
            manifest["browser_startup_written"] = _write_browser_startup_artifact(
                artifact_dir / "browser_startup.json",
                records=startup_failure_records,
                final_result=final_result,
                final_mapped_error=error_category,
            )
        _write_json(artifact_dir / "dom_metadata.json", dom_metadata)
        _write_json(artifact_dir / "manifest.json", manifest)


def _probe_result(
    final_result: str,
    task_id: int,
    offer_id: str,
    diagnostic_id: str,
    error_category: str,
    browser_started: bool,
    browser_closed: bool,
    guard: NoSendGuard,
) -> ChatOpenProbeResult:
    return ChatOpenProbeResult(
        final_result=final_result,
        task_id=int(task_id),
        offer_id=str(offer_id),
        diagnostic_id=diagnostic_id,
        error_category=error_category,
        browser_started=browser_started,
        browser_closed=browser_closed,
        no_send_flags=guard.snapshot(),
    )


def _strict_product_offer_id(product_url: str) -> str | None:
    parsed = urlparse(str(product_url or ""))
    if parsed.scheme != "https" or (parsed.hostname or "").casefold() != "detail.1688.com":
        return None
    if parsed.query or parsed.fragment or parsed.params:
        return None
    match = re.fullmatch(r"/offer/(\d+)\.html", parsed.path)
    return match.group(1) if match else None


def _create_artifact_dir(task_id: int) -> tuple[Path, str]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    diagnostic_id = f"{stamp}_task_{int(task_id)}"
    path = ROOT_DIR / "data" / "diagnostics" / "chat_open_probe" / diagnostic_id
    path.mkdir(parents=True, exist_ok=False)
    return path, f"data/diagnostics/chat_open_probe/{diagnostic_id}"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _write_browser_startup_artifact(
    path: Path,
    *,
    records: tuple[Any, ...],
    final_result: str,
    final_mapped_error: str,
) -> bool:
    try:
        attempts = [record.to_artifact_dict() for record in records]
        _write_json(
            path,
            {
                "schema_version": 1,
                "capture_limit_bytes_per_attempt": browser.UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES,
                "startup_output_capture": "unavailable_uc_popen_not_exposed",
                "chrome_exit_observation": "unavailable_uc_popen_not_exposed",
                "devtools_probe": "not_attempted_no_extra_wait",
                "post_cleanup_process_count": "unavailable_no_extra_process_scan",
                "attempts": attempts,
                "final_result": "diagnostic_failed" if final_result == "diagnostic_failed" else "other",
                "final_mapped_error": _safe_failure_category(final_mapped_error),
            },
        )
        return True
    except Exception as exc:
        logger.info("chat_open_probe_browser_startup_telemetry_write_failed category=%s", exc.__class__.__name__)
        return False


def _safe_screenshot(driver: Any | None, path: Path, manifest: dict[str, Any], phase: str) -> None:
    saved = False
    if driver is not None:
        try:
            saver = getattr(driver, "save_screenshot", None)
            saved = bool(callable(saver) and saver(str(path)))
        except Exception:
            saved = False
    manifest.setdefault("screenshots", {})[phase] = {"file": path.name, "saved": saved}


def _close_probe_driver(driver: Any | None) -> bool:
    if driver is None:
        return True
    try:
        browser._unregister_manual_auth_driver(driver)
        driver.quit()
        return True
    except Exception:
        logger.info("chat_open_probe_driver_close_failed")
        return False


def _ordinary_click(element: Any | None) -> bool:
    if element is None:
        return False
    try:
        displayed = getattr(element, "is_displayed", None)
        enabled = getattr(element, "is_enabled", None)
        if callable(displayed) and not displayed():
            return False
        if callable(enabled) and not enabled():
            return False
        element.click()
        return True
    except Exception:
        return False


def _first_exact_button(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    for candidate in snapshot.get("exact_buttons", []):
        if isinstance(candidate, dict) and candidate.get("exact_text") == EXACT_WEB_CHAT_TEXT:
            return candidate
    return None


def _snapshot_probe_dom(driver: Any) -> dict[str, Any]:
    """One shadow-aware traversal shared by pre- and post-click snapshots."""

    exact_buttons: list[dict[str, Any]] = []
    frame_summaries: list[dict[str, Any]] = []
    # Challenge classification belongs to the production browser module.  This
    # probe only records its category output; it must not maintain a looser
    # text-based auth detector of its own.
    challenge_categories = set(browser._visible_1688_challenge_categories(driver))
    visited: set[tuple[int, ...]] = set()

    def visit(frame_path: tuple[int, ...], depth: int) -> None:
        if len(visited) >= PROBE_MAX_FRAME_COUNT or depth > PROBE_MAX_FRAME_DEPTH or frame_path in visited:
            return
        visited.add(frame_path)
        if not _switch_to_same_origin_frame_path(driver, frame_path):
            frame_summaries.append({"frame_path": list(frame_path), "accessibility": "unavailable"})
            return
        try:
            raw = driver.execute_script(_PROBE_DOM_SNAPSHOT_SCRIPT, EXACT_WEB_CHAT_TEXT)
        except Exception:
            frame_summaries.append({"frame_path": list(frame_path), "accessibility": "unavailable"})
            return
        if not isinstance(raw, dict):
            return
        for candidate in raw.get("exact_buttons") or []:
            if not isinstance(candidate, dict):
                continue
            root_context = _safe_root_context(candidate)
            if frame_path:
                root_context["iframe_path"] = list(frame_path)
                root_context["iframe_accessibility"] = "same_origin"
                if root_context["kind"] == "main_document":
                    root_context["kind"] = "iframe"
            exact_buttons.append(
                {
                    "element": candidate.get("element"),
                    "exact_text": EXACT_WEB_CHAT_TEXT if candidate.get("exact_text") == EXACT_WEB_CHAT_TEXT else "",
                    "frame_path": list(frame_path),
                    "root_context": root_context,
                    "tag": _safe_tag(candidate.get("tag")),
                    "class_names": _safe_class_names(candidate.get("class_names")),
                    "role": _safe_role(candidate.get("role")),
                    "displayed": bool(candidate.get("displayed")),
                    "enabled": bool(candidate.get("enabled")),
                    "connected": bool(candidate.get("connected")),
                    "rect": _safe_rect(candidate.get("rect")),
                    "hit_test_category": _safe_hit_test_category(candidate.get("hit_test_category")),
                    "overlay_category": _safe_overlay_category(candidate.get("overlay_category")),
                    "outer_html_safe": _safe_outer_html(candidate.get("outer_html_safe")),
                }
            )
        frames = raw.get("frames") or []
        frame_summaries.append(
            {
                "frame_path": list(frame_path),
                "accessibility": "same_origin",
                "document_ready_state": _safe_ready_state(raw.get("document_ready_state")),
                "popup_present": bool(raw.get("popup_present")),
                "embedded_chat_category": _safe_embedded_category(raw.get("embedded_chat_category")),
                "challenge_categories": sorted(_safe_categories(raw.get("challenge_categories"))),
                "frames": [_safe_frame_descriptor(frame) for frame in frames if isinstance(frame, dict)],
            }
        )
        for frame in frames:
            if not isinstance(frame, dict) or frame.get("accessibility") != "same_origin":
                continue
            index = frame.get("index")
            if isinstance(index, int) and index >= 0:
                visit((*frame_path, index), depth + 1)

    try:
        visit((), 0)
    finally:
        _switch_to_default_content(driver)
    return {
        "exact_buttons": exact_buttons,
        "exact_button_present": bool(exact_buttons),
        "popup_present": any(bool(frame.get("popup_present")) for frame in frame_summaries),
        "embedded_chat_categories": sorted(
            {str(frame.get("embedded_chat_category")) for frame in frame_summaries if frame.get("embedded_chat_category")}
        ),
        "challenge_categories": sorted(challenge_categories),
        "frame_summaries": frame_summaries,
    }


def _switch_to_same_origin_frame_path(driver: Any, frame_path: tuple[int, ...]) -> bool:
    if not _switch_to_default_content(driver):
        return False
    try:
        for index in frame_path:
            frames = driver.find_elements(browser.By.CSS_SELECTOR, "iframe, frame")
            if index >= len(frames):
                return False
            driver.switch_to.frame(frames[index])
        return True
    except Exception:
        return False


def _switch_to_default_content(driver: Any) -> bool:
    try:
        default_content = getattr(driver.switch_to, "default_content", None)
        if callable(default_content):
            default_content()
        return True
    except Exception:
        return False


def _observe_post_click(
    driver: Any,
    *,
    requested_offer_id: str,
    pre_snapshot: dict[str, Any],
    timeline_seconds: float,
    record: Callable[[str, dict[str, Any]], None],
    dom_metadata: dict[str, Any],
) -> str:
    deadline = time.monotonic() + max(0.0, min(float(timeline_seconds), 12.0))
    saw_popup_disappear = False
    saw_delayed_transition = False
    saw_chat_title_without_route = False
    before_handles = set(browser._safe_window_handles(driver) or [])
    observed_started = time.monotonic()
    while True:
        snapshot = _snapshot_probe_dom(driver)
        dom_metadata["snapshots"].append({"phase": "post_click", **_snapshot_for_artifact(snapshot)})
        state = _timeline_state(driver, snapshot, requested_offer_id)
        record("post_click_state", state)
        if state["challenge_categories"]:
            return "challenge_detected"
        handles = set(browser._safe_window_handles(driver) or [])
        if handles != before_handles or time.monotonic() - observed_started >= PROBE_TIMELINE_POLL_SECONDS:
            saw_delayed_transition = True
        if state["strict_chat_route"] and state["offer_matches"]:
            return "delayed_transition_detected" if saw_delayed_transition else "chat_target_verified"
        if state["title_category"] == "chat" and not state["strict_chat_route"]:
            saw_chat_title_without_route = True
        if state["embedded_chat_categories"]:
            return "embedded_chat_detected"
        if pre_snapshot.get("exact_button_present") and not snapshot.get("exact_button_present"):
            saw_popup_disappear = True
        if time.monotonic() >= deadline:
            break
        time.sleep(min(PROBE_TIMELINE_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    console_categories = _safe_console_network_categories(driver)
    if any(item.get("category") == "canceled_resource" for item in console_categories):
        return "resource_cancellation_suspected"
    if any(item.get("category") == "popup_blocked" for item in console_categories):
        return "popup_blocked_or_handler_failed"
    if saw_chat_title_without_route:
        return "route_validation_false_negative_suspected"
    if saw_popup_disappear:
        return "popup_click_effect_observed"
    return "popup_click_no_effect"


def _timeline_state(driver: Any, snapshot: dict[str, Any], requested_offer_id: str) -> dict[str, Any]:
    current_url = browser._safe_driver_current_url(driver) or ""
    strict = bool(browser.is_1688_chat_url(current_url))
    return {
        "handle_count": len(browser._safe_window_handles(driver) or []),
        "route": _safe_url_category(current_url),
        "strict_chat_route": strict,
        "offer_matches": bool(strict and browser._chat_url_strictly_matches_offer_id(current_url, requested_offer_id)),
        "same_handle_transition": bool(strict),
        "title_category": _safe_title_category(browser._safe_driver_current_title(driver) or ""),
        "popup_present": bool(snapshot.get("popup_present")),
        "exact_button_present": bool(snapshot.get("exact_button_present")),
        "embedded_chat_categories": list(snapshot.get("embedded_chat_categories") or []),
        "challenge_categories": _snapshot_challenge_categories(snapshot),
        "iframe_count": sum(len(frame.get("frames") or []) for frame in snapshot.get("frame_summaries") or []),
        "document_ready_state": _safe_ready_state(
            next((frame.get("document_ready_state") for frame in snapshot.get("frame_summaries") or [] if frame.get("frame_path") == []), "unknown")
        ),
    }


def _classify_challenges(
    driver: Any,
    *,
    evidence: list[dict[str, Any]] | None = None,
) -> list[str]:
    if evidence is None:
        return browser._visible_1688_challenge_categories(driver)
    return browser._visible_1688_challenge_categories(driver, evidence=evidence)


def _snapshot_challenge_categories(snapshot: dict[str, Any]) -> list[str]:
    return [category for category in snapshot.get("challenge_categories") or [] if category != "version_selection_popup"]


def _snapshot_for_artifact(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Drop WebElement references before any snapshot is serialized."""

    exact_buttons: list[dict[str, Any]] = []
    for candidate in snapshot.get("exact_buttons") or []:
        if not isinstance(candidate, dict):
            continue
        exact_buttons.append({key: value for key, value in candidate.items() if key != "element"})
    return {
        "exact_buttons": exact_buttons,
        "exact_button_present": bool(snapshot.get("exact_button_present")),
        "popup_present": bool(snapshot.get("popup_present")),
        "embedded_chat_categories": list(snapshot.get("embedded_chat_categories") or []),
        "challenge_categories": list(snapshot.get("challenge_categories") or []),
        "frame_summaries": list(snapshot.get("frame_summaries") or []),
    }


def _safe_resource_summary(driver: Any) -> dict[str, Any]:
    try:
        raw = driver.execute_script(
            """
            /* chat_open_probe_resource_summary */
            const entries = performance.getEntriesByType('resource') || [];
            const byType = {};
            for (const entry of entries) {
              const key = String(entry.initiatorType || 'other').slice(0, 32);
              byType[key] = (byType[key] || 0) + 1;
            }
            return {resource_count: entries.length, initiator_counts: byType};
            """
        )
        if isinstance(raw, dict):
            return {
                "resource_count": max(0, min(int(raw.get("resource_count") or 0), 10000)),
                "initiator_counts": _safe_count_map(raw.get("initiator_counts")),
            }
    except Exception:
        pass
    return {"resource_count": 0, "initiator_counts": {}, "available": False}


def _safe_console_network_categories(driver: Any | None) -> list[dict[str, str]]:
    if driver is None:
        return []
    get_log = getattr(driver, "get_log", None)
    if not callable(get_log):
        return []
    categories: set[tuple[str, str, str, str]] = set()
    for log_type in ("browser", "performance"):
        try:
            entries = get_log(log_type) or []
        except Exception:
            continue
        for entry in entries:
            safe = _sanitize_log_entry(entry, log_type=log_type)
            if safe:
                categories.add(
                    (
                        safe["severity"],
                        safe["category"],
                        str(safe.get("origin_category") or ""),
                        str(safe.get("route_category") or ""),
                    )
                )
    output: list[dict[str, str]] = []
    for severity, category, origin_category, route_category in sorted(categories):
        item = {"severity": severity, "category": category}
        if origin_category:
            item["origin_category"] = origin_category
        if route_category:
            item["route_category"] = route_category
        output.append(item)
    return output


def _sanitize_log_entry(entry: Any, *, log_type: str) -> dict[str, str] | None:
    raw = entry if isinstance(entry, dict) else {}
    message = str(raw.get("message") or "").casefold()
    level = str(raw.get("level") or "").casefold()
    if log_type == "performance":
        try:
            payload = json.loads(str(raw.get("message") or "{}"))
            method = str(payload.get("message", {}).get("method") or "").casefold()
            params = payload.get("message", {}).get("params") or {}
            if method.endswith("loadingfailed"):
                reason = str(params.get("errorText") or "").casefold()
                return {"severity": "warning", "category": "canceled_resource" if "cancel" in reason else "request_failure"}
            if method.endswith("responsereceived"):
                status = int((params.get("response") or {}).get("status") or 0)
                if status:
                    route = _safe_url_category(str((params.get("response") or {}).get("url") or ""))
                    return {
                        "severity": "info",
                        "category": f"response_{status // 100}xx",
                        "origin_category": route["host"],
                        "route_category": route["path_category"],
                    }
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return None
    if "popup" in message and ("block" in message or "prevent" in message):
        return {"severity": "error", "category": "popup_blocked"}
    if "content security policy" in message or "csp" in message:
        return {"severity": "error", "category": "csp"}
    if "mixed content" in message:
        return {"severity": "error", "category": "mixed_content"}
    if level in {"severe", "error"}:
        return {"severity": "error", "category": "console_error"}
    if level in {"warning", "warn"}:
        return {"severity": "warning", "category": "console_warning"}
    return None


def _safe_url_category(url: str) -> dict[str, str]:
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    if host == "detail.1688.com" and re.fullmatch(r"/offer/\d+\.html", path):
        category = "product_offer"
    elif browser.is_1688_chat_url(url):
        category = "strict_chat"
    elif "login" in host or "login" in path:
        category = "login"
    elif any(marker in path for marker in ("ctf", "protection", "risk", "verify")):
        category = "risk_or_challenge"
    elif host.endswith(".1688.com"):
        category = "1688_other"
    else:
        category = "other"
    return {"host": host[:80] or "unknown", "path_category": category}


def _safe_title_category(title: str) -> str:
    lowered = str(title or "").casefold()
    if "1688" in lowered and ("chat" in lowered or "\u65fa\u65fa" in lowered):
        return "chat"
    if any(marker in lowered for marker in ("login", "\u767b\u5f55", "\u9a8c\u8bc1")):
        return "login_or_challenge"
    return "other" if lowered else "empty"


def _safe_categories(value: Any) -> set[str]:
    allowed = {
        "login_required",
        "qr_login",
        "captcha",
        "slider",
        "phone_sms_confirmation",
        "identity_verification",
        "account_restriction",
        "anti_bot_risk_control",
        "version_selection_popup",
        "unknown_challenge",
    }
    return {str(item) for item in (value or []) if str(item) in allowed}


def _safe_root_context(value: Any) -> dict[str, Any]:
    raw = value.get("root_context") if isinstance(value, dict) and "root_context" in value else value
    raw = raw if isinstance(raw, dict) else {}
    kind = str(raw.get("kind") or "main_document")
    if kind not in {"main_document", "open_shadow_root", "iframe"}:
        kind = "main_document"
    path = raw.get("path") or []
    safe_path = [max(0, min(int(item), 99)) for item in path if isinstance(item, int)][:8]
    return {"kind": kind, "shadow_depth": max(0, min(int(raw.get("shadow_depth") or 0), 8)), "path": safe_path}


def _safe_frame_descriptor(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    access = str(raw.get("accessibility") or "inaccessible")
    if access not in {"same_origin", "cross_origin", "inaccessible"}:
        access = "inaccessible"
    category = str(raw.get("origin_category") or "unknown")
    if category not in {"same_origin", "1688", "other", "unknown"}:
        category = "unknown"
    index = raw.get("index")
    return {"index": int(index) if isinstance(index, int) and index >= 0 else -1, "accessibility": access, "origin_category": category}


def _safe_rect(value: Any) -> dict[str, int]:
    raw = value if isinstance(value, dict) else {}
    return {key: max(-100000, min(int(raw.get(key) or 0), 100000)) for key in ("x", "y", "w", "h")}


def _safe_tag(value: Any) -> str:
    tag = re.sub(r"[^a-z0-9-]", "", str(value or "").casefold())[:32]
    return tag or "unknown"


def _safe_class_names(value: Any) -> list[str]:
    return [re.sub(r"[^a-z0-9_-]", "", item.casefold())[:48] for item in str(value or "").split() if item][:8]


def _safe_role(value: Any) -> str:
    return re.sub(r"[^a-z-]", "", str(value or "").casefold())[:32]


def _safe_hit_test_category(value: Any) -> str:
    return str(value) if str(value) in {"self", "descendant", "other", "none"} else "unknown"


def _safe_overlay_category(value: Any) -> str:
    return str(value) if str(value) in {"none", "intercepted", "unknown"} else "unknown"


def _safe_outer_html(value: Any) -> str:
    text = re.sub(r"[^a-zA-Z0-9_\-<>=\"' ]", "", str(value or ""))[:300]
    return text if text.startswith("<") else ""


def _safe_embedded_category(value: Any) -> str:
    return str(value) if str(value) in {"chat_frame", "chat_panel"} else ""


def _safe_ready_state(value: Any) -> str:
    return str(value) if str(value) in {"loading", "interactive", "complete"} else "unknown"


def _safe_count_map(value: Any) -> dict[str, int]:
    raw = value if isinstance(value, dict) else {}
    return {
        re.sub(r"[^a-z0-9_-]", "", str(key).casefold())[:32]: max(0, min(int(count or 0), 10000))
        for key, count in raw.items()
    }


def _safe_help_method(value: Any) -> str:
    allowed = {"seller_card", "right_floating_customer_service", "exact_dom", "none"}
    return str(value) if str(value) in allowed else "other"


def _safe_failure_category(value: Any) -> str:
    text = str(value or "").casefold()
    if text in {"browser_profile_busy", "browser_start_failed", "browser_version_mismatch"}:
        return text
    if text in {"help_button_not_found", "chat_button_not_found", "wrong_product_tab", "window_closed"}:
        return text
    if text in {
        "strict_chat_verified",
        "chat_settings_modal_ambiguous",
        "chat_settings_unknown",
        "chat_settings_snapshot_failed",
        "chat_settings_web_option_not_found",
        "chat_settings_web_option_ambiguous",
        "chat_settings_web_option_click_failed",
        "chat_settings_web_option_selection_not_verified",
        "chat_settings_confirm_not_found",
        "chat_settings_confirm_ambiguous",
        "confirm_no_effect",
    }:
        return text
    return "" if not text else "other"


def _safe_post_help_category(value: Any) -> str:
    text = str(value or "").casefold()
    if not text:
        return ""
    if re.fullmatch(r"new_[1-9]\d{0,2}", text):
        return text
    allowed = {
        "same_handle",
        "strict_chat_verified",
        "chat_open_failed",
        "window_closed",
        "login_required",
        "manual_action_required",
        "chat_settings_modal_ambiguous",
        "chat_settings_unknown",
        "chat_settings_snapshot_failed",
        "chat_settings_web_option_not_found",
        "chat_settings_web_option_ambiguous",
        "chat_settings_web_option_click_failed",
        "chat_settings_web_option_selection_not_verified",
        "chat_settings_confirm_not_found",
        "chat_settings_confirm_ambiguous",
        "confirm_no_effect",
        "direct_help_transition",
        "chat_settings_confirm",
        "strict_chat",
        "chat_settings_modal",
        "wrong_offer",
        "generic_air",
        "transient_blank",
        "persistent_blank",
        "product_wait",
        "unknown_modal_state",
        "unrelated",
        "challenge",
        "air_1688",
        "detail_1688",
        "auth",
        "other_1688",
        "other",
        "blank",
        "invalid",
        "def_cbu_web_im",
        "def_cbu_web_im_core",
        "product_offer",
        "rejected_non_chat",
        "active_handle_contract_failed",
        "ambiguous_strict_chat_targets",
        "multiple_chat_settings_targets",
        "wrong_offer_chat_target",
        "generic_air_target",
        "chat_settings_target_unresolved",
        "persistent_blank_target",
        "candidate_window_closed",
        "post_help_target_unresolved",
        "captcha",
        "slider",
        "phone_sms_confirmation",
        "identity_verification",
        "account_restriction",
        "anti_bot_risk_control",
        "qr_login",
        "version_selection_popup",
        "unknown_challenge",
    }
    return text if text in allowed else "other"


def _safe_exception_category(exc: BaseException) -> str:
    name = exc.__class__.__name__.casefold()
    if "timeout" in name:
        return "timeout"
    if "window" in name:
        return "window_closed"
    if "webdriver" in name or "selenium" in name:
        return "webdriver_error"
    if "permission" in name:
        return "permission_error"
    return "unexpected_error"


_PROBE_DOM_SNAPSHOT_SCRIPT = r"""
/* chat_open_probe_exact_button_snapshot */
const exactText = String(arguments[0] || '');
const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim();
const textOf = (el) => normalize(el && (el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || ''));
const visible = (el) => {
  if (!el || !el.getBoundingClientRect) return false;
  const style = getComputedStyle(el); const rect = el.getBoundingClientRect();
  return style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || '1') !== 0 && rect.width > 0 && rect.height > 0;
};
const safeOuter = (el) => {
  const tag = String(el && el.tagName || 'div').toLowerCase();
  const cls = String(el && el.getAttribute && el.getAttribute('class') || '').replace(/[^a-zA-Z0-9_\- ]/g, '').slice(0, 160);
  const role = String(el && el.getAttribute && el.getAttribute('role') || '').replace(/[^a-zA-Z\-]/g, '').slice(0, 40);
  return `<${tag}${cls ? ` class="${cls}"` : ''}${role ? ` role="${role}"` : ''}>`;
};
const exactButtons = []; const roots = [];
function scanRoot(root, context) {
  if (!root || roots.includes(root)) return; roots.push(root);
  const nodes = root.querySelectorAll ? Array.from(root.querySelectorAll('*')) : [];
  for (const el of nodes) {
    const text = textOf(el);
    if (el.shadowRoot) scanRoot(el.shadowRoot, {kind: 'open_shadow_root', shadow_depth: context.shadow_depth + 1, path: [...context.path, nodes.indexOf(el)]});
    if (text !== exactText || !visible(el)) continue;
    const target = el.closest('button,a,[role="button"],input[type="button"],input[type="submit"]') || el;
    if (!visible(target) || textOf(target) !== exactText) continue;
    const rect = target.getBoundingClientRect(); const atPoint = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
    const hit = atPoint === target ? 'self' : (atPoint && target.contains(atPoint) ? 'descendant' : (atPoint ? 'other' : 'none'));
    exactButtons.push({element: target, exact_text: exactText, root_context: context, tag: String(target.tagName || '').toLowerCase(), class_names: String(target.getAttribute('class') || ''), role: target.getAttribute('role') || '', displayed: visible(target), enabled: !target.disabled && target.getAttribute('aria-disabled') !== 'true', connected: target.isConnected, rect: {x: Math.round(rect.left), y: Math.round(rect.top), w: Math.round(rect.width), h: Math.round(rect.height)}, hit_test_category: hit, overlay_category: hit === 'other' ? 'intercepted' : 'none', outer_html_safe: safeOuter(target)});
  }
}
scanRoot(document, {kind: 'main_document', shadow_depth: 0, path: []});
const frames = Array.from(document.querySelectorAll('iframe,frame')).map((frame, index) => {
  let accessibility = 'inaccessible'; let origin_category = 'unknown';
  try { const url = new URL(frame.getAttribute('src') || '', location.href); origin_category = url.origin === location.origin ? 'same_origin' : (url.hostname.endsWith('.1688.com') ? '1688' : 'other'); if (frame.contentDocument) accessibility = url.origin === location.origin ? 'same_origin' : 'cross_origin'; } catch (_) {}
  return {index, accessibility, origin_category};
});
const embedded_chat_category = document.querySelector("iframe[src*='im.1688.com'],iframe[src*='def_cbu_web_im'],iframe[src*='cms-fusion-components-1688']") ? 'chat_frame' : (document.querySelector("[class*='chat'],[class*='wangwang'],[class*='im-']") ? 'chat_panel' : '');
return {exact_buttons: exactButtons, popup_present: exactButtons.length > 0, frames, embedded_chat_category, document_ready_state: document.readyState || 'unknown'};
"""
