from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

import app.services.send_1688_reply_service as send_service_module
from app.browser import hello_1688 as browser
from app.db.models import User1688AuthStatus

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - the synthetic browser harness skips cleanly in minimal CI.
    sync_playwright = None


def _failure(result: str = "chat_open_failed", **kwargs: object) -> browser.Hello1688Result:
    error = kwargs.pop("error", result)
    return browser.Hello1688Result(success=False, final_result=result, error=error, **kwargs)


def _clear_busy_state(profile_dir: Path) -> browser.BrowserProfileBusyState:
    return browser.BrowserProfileBusyState(str(profile_dir), (), 0, False)


def test_first_attempt_success_does_not_restart(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(browser, "_sync_run_hello_1688", lambda *args: calls.append(args) or browser.Hello1688Result(success=True, final_result="sent", message_sent=True))
    result = browser._sync_run_hello_1688_with_bounded_recovery("https://detail.1688.com/offer/1.html", str(tmp_path), "x")
    assert result.final_result == "sent"
    assert len(calls) == 1


def test_technical_pre_send_failure_cleans_then_retries_once(monkeypatch, tmp_path):
    results = iter([_failure(), browser.Hello1688Result(success=True, final_result="sent", message_sent=True)])
    calls, cleanups = [], []
    monkeypatch.setattr(browser, "_sync_run_hello_1688", lambda *args: calls.append(args) or next(results))
    monkeypatch.setattr(browser, "_cleanup_1688_browser_lifecycle", lambda *args, **kwargs: cleanups.append((args, kwargs)) or browser.BrowserStartupCleanupResult(attempted=True))
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *args: browser.BrowserProfileBusyState(str(tmp_path), (), 0, False))
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)
    result = browser._sync_run_hello_1688_with_bounded_recovery("https://detail.1688.com/offer/1.html", str(tmp_path), "x")
    assert result.final_result == "sent"
    assert len(calls) == 2
    assert len(cleanups) == 1


@pytest.mark.parametrize(
    ("relative_lock", "profile_directory"),
    (
        ("SingletonLock", ""),
        ("SingletonCookie", ""),
        ("SingletonSocket", ""),
        ("LOCK", ""),
        ("lockfile", ""),
        ("Default/LOCK", "Default"),
        ("Default/lockfile", "Default"),
    ),
)
def test_remaining_profile_ownership_artifact_blocks_attempt_two(
    monkeypatch,
    tmp_path,
    relative_lock,
    profile_directory,
):
    lock_path = tmp_path / relative_lock
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("still-owned", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        browser,
        "_sync_run_hello_1688",
        lambda *args: calls.append(args) or _failure(),
    )
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(browser, "_browser_process_command_lines", lambda: ())
    if profile_directory:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_DIRECTORY", profile_directory)
    else:
        monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "x",
    )

    assert result.final_result == "browser_cleanup_incomplete"
    assert result.browser_profile_busy is True
    assert result.profile_dir_lock_files == (str(lock_path),)
    assert len(calls) == 1
    assert lock_path.read_text(encoding="utf-8") == "still-owned"


def test_matching_exact_profile_process_blocks_attempt_two(monkeypatch, tmp_path):
    calls = []
    exact_profile = browser._normalized_user_data_dir_for_compare(tmp_path)
    monkeypatch.setattr(
        browser,
        "_sync_run_hello_1688",
        lambda *args: calls.append(args) or _failure(),
    )
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(
        browser,
        "_browser_process_command_lines",
        lambda: (f'chrome.exe --user-data-dir="{tmp_path}" --remote-debugging-port=0',),
    )

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "x",
    )

    assert exact_profile
    assert result.final_result == "browser_cleanup_incomplete"
    assert result.matching_profile_process_count == 1
    assert len(calls) == 1


def test_quit_success_does_not_override_strict_profile_postcondition(monkeypatch, tmp_path):
    class Driver:
        quit_calls = 0

        def quit(self):
            self.quit_calls += 1

    driver = Driver()
    singleton = tmp_path / "SingletonLock"
    singleton.write_text("still-owned", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        browser,
        "_sync_run_hello_1688",
        lambda *args: calls.append(args) or _failure(),
    )

    def cleanup(*_args, **_kwargs):
        driver.quit()
        return browser.BrowserStartupCleanupResult(attempted=True)

    monkeypatch.setattr(browser, "_cleanup_1688_browser_lifecycle", cleanup)
    monkeypatch.setattr(browser, "_browser_process_command_lines", lambda: ())

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "x",
    )

    assert driver.quit_calls == 1
    assert result.final_result == "browser_cleanup_incomplete"
    assert len(calls) == 1


def test_nested_database_lock_is_ignored_and_never_recursively_deleted(monkeypatch, tmp_path):
    nested_db_lock = tmp_path / "Default" / "IndexedDB" / "https_1688.com_0.indexeddb.leveldb" / "LOCK"
    nested_db_lock.parent.mkdir(parents=True)
    nested_db_lock.write_text("database-lock", encoding="utf-8")
    cookies = tmp_path / "Default" / "Cookies"
    cookies.write_text("cookie-storage", encoding="utf-8")
    other_profile = tmp_path / "other_user"
    other_profile.mkdir()
    other_singleton = other_profile / "SingletonLock"
    other_singleton.write_text("other-owner", encoding="utf-8")
    calls = []
    results = iter(
        [
            _failure(),
            browser.Hello1688Result(success=True, final_result="sent", message_sent=True),
        ]
    )
    monkeypatch.setattr(
        browser,
        "_sync_run_hello_1688",
        lambda *args: calls.append(args) or next(results),
    )
    monkeypatch.setattr(
        browser,
        "_cleanup_stale_uc_profile_processes",
        lambda *args, **kwargs: browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(browser, "_browser_process_command_lines", lambda: ())
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "x",
    )

    assert result.final_result == "sent"
    assert len(calls) == 2
    assert nested_db_lock.read_text(encoding="utf-8") == "database-lock"
    assert cookies.read_text(encoding="utf-8") == "cookie-storage"
    assert other_singleton.read_text(encoding="utf-8") == "other-owner"
    assert nested_db_lock not in browser._profile_lock_candidates(tmp_path)


def test_cleanup_and_busy_checks_are_exact_profile_only(monkeypatch, tmp_path):
    current_profile = tmp_path / "client_1"
    other_profile = tmp_path / "client_2"
    current_profile.mkdir()
    other_profile.mkdir()
    current_command = f'chrome.exe --user-data-dir="{current_profile}" --remote-debugging-port=0'
    other_command = f'chrome.exe --user-data-dir="{other_profile}" --remote-debugging-port=0'
    records = (
        browser.BrowserProfileProcess(11, "chrome.exe", current_command),
        browser.BrowserProfileProcess(22, "chrome.exe", other_command),
        browser.BrowserProfileProcess(33, "chrome.exe", "chrome.exe https://example.com"),
    )
    terminated = []
    monkeypatch.setattr(browser, "_browser_process_records", lambda: records)
    monkeypatch.setattr(
        browser,
        "_terminate_browser_profile_processes",
        lambda processes: terminated.extend(process.process_id for process in processes)
        or tuple(process.process_id for process in processes),
    )

    cleanup = browser._cleanup_stale_uc_profile_processes(
        current_profile,
        startup_context="test",
        visible_debug=False,
    )

    assert cleanup.killed_process_ids == (11,)
    assert terminated == [11]
    monkeypatch.setattr(browser, "_browser_process_command_lines", lambda: (other_command,))
    busy = browser._browser_profile_busy_state(current_profile)
    assert busy.browser_profile_busy is False
    assert busy.matching_profile_process_count == 0


@pytest.mark.parametrize(
    "first_result",
    (
        _failure(inserted_text="nonempty"),
        _failure(send_clicked=True),
        _failure(message_sent=True),
        _failure(outgoing_message_hash="sha256-evidence"),
        _failure(outgoing_message_text="outgoing-evidence"),
        _failure(send_verified_by="verification_started"),
        _failure("send_reconciliation_required"),
        _failure(send_clicked=True, error="exception_after_send_click"),
    ),
    ids=(
        "message_inserted",
        "send_clicked",
        "message_sent",
        "outgoing_hash",
        "outgoing_text",
        "post_send_verification_started",
        "ambiguous_result",
        "exception_after_send_click",
    ),
)
def test_no_retry_after_any_send_side_evidence(monkeypatch, tmp_path, first_result):
    calls = []
    monkeypatch.setattr(
        browser,
        "_sync_run_hello_1688",
        lambda *args: calls.append(args) or first_result,
    )
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: pytest.fail("cleanup must not start after send-side evidence"),
    )
    result = browser._sync_run_hello_1688_with_bounded_recovery("https://detail.1688.com/offer/1.html", str(tmp_path), "x")
    assert result is first_result
    assert len(calls) == 1


def test_second_technical_failure_is_retry_exhausted(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(browser, "_sync_run_hello_1688", lambda *args: calls.append(args) or _failure())
    monkeypatch.setattr(browser, "_cleanup_1688_browser_lifecycle", lambda *args, **kwargs: browser.BrowserStartupCleanupResult(attempted=True))
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *args: browser.BrowserProfileBusyState(str(tmp_path), (), 0, False))
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)
    result = browser._sync_run_hello_1688_with_bounded_recovery("https://detail.1688.com/offer/1.html", str(tmp_path), "x")
    assert result.error == "retry_exhausted"
    assert len(calls) == 2


class _Element:
    def __init__(self, visible):
        self.visible = visible
    def is_displayed(self):
        return self.visible


class _ChallengeDriver:
    def __init__(self, *, url="https://detail.1688.com/offer/1.html", selectors=()):
        self.url = url
        self.selectors = set(selectors)
    @property
    def current_url(self):
        return self.url
    def find_elements(self, _by, selector):
        return [_Element(True)] if selector in self.selectors else []
    def execute_script(self, _script, _specs, _include_evidence=False):
        return getattr(self, "observed", [])


def test_attempt_two_strong_challenge_is_propagated_without_another_recovery(
    monkeypatch,
    tmp_path,
):
    attempts = []
    cleanup_calls = []
    insertions = []
    send_clicks = []

    def run(*args):
        attempts.append(args)
        if len(attempts) == 1:
            return _failure()
        driver = _ChallengeDriver(selectors={"#baxia-dialog-content"})
        assert browser._visible_1688_challenge_category(driver) == "captcha"
        return browser.Hello1688Result(
            success=False,
            needs_auth=True,
            error="manual_action_required",
            final_result="manual_action_required",
        )

    monkeypatch.setattr(browser, "_sync_run_hello_1688", run)
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: cleanup_calls.append((args, kwargs))
        or browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *args: _clear_busy_state(tmp_path))
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "approved text",
    )

    assert result.final_result == "manual_action_required"
    assert result.needs_auth is True
    assert len(attempts) == 2
    assert len(cleanup_calls) == 1
    assert insertions == []
    assert send_clicks == []
    assert result.inserted_text == ""
    assert result.send_clicked is False
    assert result.message_sent is False
    assert result.outgoing_message_hash == ""
    assert result.outgoing_message_text == ""


def test_attempt_two_incidental_login_qr_words_remain_technical_state(monkeypatch, tmp_path):
    attempts = []

    def run(*args):
        attempts.append(args)
        if len(attempts) == 1:
            return _failure()
        driver = _ChallengeDriver()
        driver.body_text = "ordinary authenticated content login qr 登录 扫码"
        assert browser._visible_1688_challenge_category(driver) is None
        return _failure("chat_button_not_found")

    monkeypatch.setattr(browser, "_sync_run_hello_1688", run)
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *args: _clear_busy_state(tmp_path))
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)

    result = browser._sync_run_hello_1688_with_bounded_recovery(
        "https://detail.1688.com/offer/1.html",
        str(tmp_path),
        "approved text",
    )

    assert len(attempts) == 2
    assert result.final_result == "chat_open_failed"
    assert result.error == "retry_exhausted"
    assert result.needs_auth is False


def test_canonical_approved_initial_send_retries_browser_open_inside_one_claim(
    monkeypatch,
    tmp_path,
):
    approved_text = "您好，请报价 100 件。"
    approved_hash = hashlib.sha256(approved_text.encode("utf-8")).hexdigest()
    counts = {
        "pending_load": 0,
        "approval_validation": 0,
        "claim": 0,
        "claim_release": 0,
        "reconcile": 0,
        "canonical_send": 0,
        "browser_lease_acquire": 0,
        "browser_lease_release": 0,
        "browser_attempt": 0,
        "cleanup": 0,
        "insert": 0,
        "click": 0,
        "persist": 0,
    }

    class CountingPending(dict):
        def get(self, key, default=None):
            if key == "draft_revision":
                counts["approval_validation"] += 1
            return super().get(key, default)

    pending = CountingPending(
        suggested_reply_text=approved_text,
        draft_revision=7,
        draft_hash=approved_hash,
        sent=False,
        draft_kind="initial_contact",
        target_url="https://detail.1688.com/offer/777.html",
    )
    task = SimpleNamespace(
        task_id=777,
        telegram_user_id=777,
        product_url="https://detail.1688.com/offer/777.html",
        supplier_url="https://detail.1688.com/offer/777.html",
        supplier_chat_url=None,
    )

    async def pending_loader(**_kwargs):
        counts["pending_load"] += 1
        return task, pending

    async def auth_loader(_telegram_user_id):
        return SimpleNamespace(
            auth_status=User1688AuthStatus.CONNECTED.value,
            production_uc_verified=True,
        )

    async def mode_loader(**_kwargs):
        return SimpleNamespace(mode="manual")

    async def send_claim(**kwargs):
        counts["claim"] += 1
        assert kwargs["draft_revision"] == 7
        assert kwargs["draft_hash"] == approved_hash
        assert kwargs["approval_token"] == "one-existing-approval"
        return SimpleNamespace(claim_token="one-atomic-claim")

    async def claim_releaser(**_kwargs):
        counts["claim_release"] += 1

    async def reconciliation_marker(**_kwargs):
        counts["reconcile"] += 1

    async def sent_marker(**kwargs):
        counts["persist"] += 1
        assert kwargs["claim_token"] == "one-atomic-claim"
        assert kwargs["outgoing_message_text"] == approved_text
        assert kwargs["outgoing_message_hash"] == approved_hash
        return {"sent_at": "2026-08-09T00:00:00+00:00"}

    class Lease:
        acquired = True
        profile_key = str(tmp_path)

        def release(self):
            counts["browser_lease_release"] += 1

    async def acquire_profile_lock(**_kwargs):
        counts["browser_lease_acquire"] += 1
        return Lease()

    class CountingCanonicalSender(send_service_module.UcSaved1688ReplySender):
        async def send_initial_message(self, **kwargs):
            counts["canonical_send"] += 1
            return await super().send_initial_message(**kwargs)

    def browser_attempt(
        _url,
        _profile_dir,
        message_text,
        _allow_unverified,
        _allow_verified_manual,
    ):
        counts["browser_attempt"] += 1
        assert message_text == approved_text
        assert _allow_unverified is None
        assert _allow_verified_manual is True
        if counts["browser_attempt"] == 1:
            return _failure("chat_button_not_found")
        counts["insert"] += 1
        counts["click"] += 1
        return browser.Hello1688Result(
            success=True,
            message_sent=True,
            inserted_text=message_text,
            composer_text_after_insert=message_text,
            send_clicked=True,
            send_verified_by="new_outgoing_contains_planned_message",
            exact_outgoing_message_text=message_text,
            exact_outgoing_message_sha256=hashlib.sha256(message_text.encode("utf-8")).hexdigest(),
            final_result="sent",
        )

    monkeypatch.setattr(browser, "acquire_1688_browser_profile_lock", acquire_profile_lock)
    monkeypatch.setattr(browser, "_browser_profile_dir", lambda _user_id: tmp_path)
    monkeypatch.setattr(browser, "_sync_run_hello_1688", browser_attempt)
    monkeypatch.setattr(
        browser,
        "_cleanup_1688_browser_lifecycle",
        lambda *args, **kwargs: counts.__setitem__("cleanup", counts["cleanup"] + 1)
        or browser.BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *args: _clear_busy_state(tmp_path))
    monkeypatch.setattr(browser.time, "sleep", lambda _seconds: None)
    service = send_service_module.Send1688ReplyService(
        pending_loader=pending_loader,
        sender=CountingCanonicalSender(),
        sent_marker=sent_marker,
        auth_loader=auth_loader,
        mode_loader=mode_loader,
        send_claim=send_claim,
        claim_releaser=claim_releaser,
        reconciliation_marker=reconciliation_marker,
    )
    hash_before = hashlib.sha256(pending["suggested_reply_text"].encode("utf-8")).hexdigest()

    outcome = asyncio.run(
        service.send_latest_pending_reply(
            task_id=777,
            telegram_user_id=777,
            approval_token="one-existing-approval",
            approval_revision=7,
            approval_draft_hash=approved_hash,
        )
    )
    hash_after = hashlib.sha256(pending["suggested_reply_text"].encode("utf-8")).hexdigest()

    assert outcome.final_result == "sent"
    assert counts["pending_load"] == 1
    assert counts["approval_validation"] == 1
    assert counts["claim"] == 1
    assert counts["claim_release"] == 0
    assert counts["reconcile"] == 0
    assert hash_before == hash_after == approved_hash
    assert counts["canonical_send"] == 1
    assert counts["browser_lease_acquire"] == 1
    assert counts["browser_lease_release"] == 1
    assert counts["browser_attempt"] == 2
    assert counts["cleanup"] == 1
    assert counts["insert"] == 1
    assert counts["click"] == 1
    assert counts["persist"] == 1


def test_initial_sender_passes_only_verified_manual_capability_and_exact_draft(monkeypatch):
    calls = []

    async def fake_send(**kwargs):
        calls.append(kwargs)
        return browser.Hello1688Result(success=False, final_result="synthetic")

    monkeypatch.setattr(send_service_module, "send_1688_message_with_uc", fake_send)
    approved_text = "您好，请问可以发货到哈萨克斯坦吗？"

    asyncio.run(
        send_service_module.UcSaved1688ReplySender().send_initial_message(
            telegram_user_id=88,
            product_url="https://detail.1688.com/offer/88.html",
            message_text=approved_text,
        )
    )

    assert calls == [
        {
            "url": "https://detail.1688.com/offer/88.html",
            "user_id": 88,
            "message_text": approved_text,
            "allow_verified_manual_send": True,
        }
    ]


def test_visible_challenge_categories_are_manual_and_incidental_text_is_not():
    cases = {
        "#baxia-dialog-content": "captcha",
        ".nc-container": "slider",
        ".sms-login": "phone_sms_confirmation",
        ".qrcode-login": "qr_login",
        "[class*='risk-control']": "anti_bot_risk_control",
        "form[action*='login']": "login_required",
    }
    for selector, expected in cases.items():
        assert browser._visible_1688_challenge_category(_ChallengeDriver(selectors={selector})) == expected
    assert browser._visible_1688_challenge_category(_ChallengeDriver()) is None


def test_hidden_or_incidental_login_qr_text_is_not_a_challenge():
    driver = _ChallengeDriver()
    driver.body_text = "login qr 登录 扫码"
    assert browser._visible_1688_challenge_category(driver) is None


def test_shadow_and_same_origin_frame_probe_categories_use_stable_priority():
    driver = _ChallengeDriver()
    driver.observed = ["login_required", "qr_login", "captcha"]
    assert browser._visible_1688_challenge_category(driver) == "captcha"


def test_challenge_category_evidence_is_opt_in_and_contains_only_safe_metadata():
    driver = _ChallengeDriver()
    driver.observed = {
        "categories": ["qr_login", "captcha"],
        "evidence": [{
            "category": "qr_login",
            "selector_family": ".qrcode-login",
            "tag": "div",
            "id_category": "",
            "class_category": "qr",
            "rect": {"x": 10, "y": 20, "w": 64, "h": 64},
            "computed_display": "block",
            "computed_visibility": "visible",
            "computed_opacity": 1,
            "hidden": False,
            "aria_hidden": False,
            "inert": False,
            "ancestor_hidden": False,
            "viewport_intersection": True,
            "shadow_depth": 0,
            "frame_depth": 0,
        }],
    }
    evidence: list[dict[str, object]] = []

    assert browser._visible_1688_challenge_categories(driver, evidence=evidence) == ["captcha", "qr_login"]
    assert evidence == driver.observed["evidence"]
    assert "text" not in repr(evidence).casefold()
    assert "html" not in repr(evidence).casefold()


def test_shadow_frame_probe_hidden_incidental_or_cross_origin_failure_is_safe():
    driver = _ChallengeDriver()
    driver.observed = []
    assert browser._visible_1688_challenge_category(driver) is None
    def denied(*_args):
        raise RuntimeError("cross origin")
    driver.execute_script = denied
    assert browser._visible_1688_challenge_category(driver) is None


_SYNTHETIC_CHROME_EXECUTABLE = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
_SYNTHETIC_CHROME_ARGS = (
    "--headless=new",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-component-update",
    "--disable-default-apps",
    "--metrics-recording-only",
    "--no-pings",
)
_CHROME_PROCESS_QUERY = (
    "$ErrorActionPreference='SilentlyContinue'; "
    "Get-CimInstance Win32_Process | "
    "Where-Object { $_.Name -ieq 'chrome.exe' } | "
    "Select-Object @{Name='process_id';Expression={$_.ProcessId}},@{Name='command_line';Expression={$_.CommandLine}} | "
    "ConvertTo-Json -Compress"
)
_SYNTHETIC_COMPONENTS = (
    "captcha",
    "slider",
    "phone_sms_confirmation",
    "identity_verification",
    "account_restriction",
    "anti_bot_risk_control",
    "login_required",
    "qr_login",
)


def _synthetic_chrome_processes() -> tuple[dict[str, object], ...]:
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", _CHROME_PROCESS_QUERY],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        return ()
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return ()
    rows = (parsed,) if isinstance(parsed, dict) else tuple(parsed) if isinstance(parsed, list) else ()
    return tuple(
        {
            "process_id": int(row.get("process_id") or 0),
            "command_line": str(row.get("command_line") or ""),
        }
        for row in rows
        if isinstance(row, dict) and int(row.get("process_id") or 0) > 0
    )


def _uses_disposable_profile(command_line: str, profile_dir: Path) -> bool:
    return browser._command_line_uses_user_data_dir(
        command_line,
        browser._normalized_user_data_dir_for_compare(profile_dir),
    )


def _wait_for_disposable_chrome_processes(
    profile_dir: Path,
    *,
    expected_present: bool,
) -> tuple[dict[str, object], ...]:
    deadline = time.monotonic() + 10
    latest: tuple[dict[str, object], ...] = ()
    while time.monotonic() < deadline:
        latest = tuple(
            process
            for process in _synthetic_chrome_processes()
            if _uses_disposable_profile(str(process["command_line"]), profile_dir)
        )
        if bool(latest) is expected_present:
            return latest
        time.sleep(0.1)
    return latest


class _PlaywrightProductionDriver:
    """Minimal WebDriver-shaped adapter that executes production JS in real Chrome."""

    def __init__(self, page):
        self._page = page

    @property
    def current_url(self) -> str:
        return str(self._page.url)

    def execute_script(self, script: str, *args):
        return self._page.evaluate(
            """({script, args}) => {
                const runner = Function(`return function() {\n${script}\n}`)();
                return runner.apply(null, args);
            }""",
            {"script": script, "args": list(args)},
        )

    def find_elements(self, by, selector):
        if by != browser.By.CSS_SELECTOR:
            return []
        # Playwright selectors pierce open shadow roots, whereas Selenium's
        # WebDriver.find_elements fallback here is main-document scoped.
        visibilities = self._page.evaluate(
            """(selector) => Array.from(document.querySelectorAll(selector)).map((element) => {
                const style = getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden'
                    && Number(style.opacity || '1') !== 0
                    && rect.width > 0 && rect.height > 0;
            })""",
            selector,
        )
        return [_PlaywrightElement(visible) for visible in visibilities]


class _PlaywrightElement:
    def __init__(self, visible: bool):
        self._visible = bool(visible)

    def is_displayed(self) -> bool:
        return self._visible


class _SyntheticChromeSession:
    def __init__(self, *, profile_dir: Path, page, before_process_ids: set[int]):
        self.profile_dir = profile_dir
        self.page = page
        self.driver = _PlaywrightProductionDriver(page)
        self.before_process_ids = before_process_ids
        self.request_urls: list[str] = []

    def load(self, body: str) -> None:
        document = f"<html><body>{body}</body></html>"
        self.page.goto("data:text/html;charset=utf-8," + quote(document), wait_until="load")
        assert self.page.url.startswith("data:text/html")

    def classify(self) -> str | None:
        return browser._visible_1688_challenge_category(self.driver)

    def classify_categories(self, evidence: list[dict[str, object]] | None = None) -> list[str]:
        return browser._visible_1688_challenge_categories(self.driver, evidence=evidence)


@pytest.fixture
def synthetic_chrome_session():
    if sync_playwright is None:
        pytest.skip("Playwright is not installed in this test runtime")
    if not _SYNTHETIC_CHROME_EXECUTABLE.is_file():
        pytest.skip("explicit installed Chrome executable is unavailable")

    profile_dir = Path(tempfile.mkdtemp(prefix="codex_1688_synthetic_"))
    temp_root = Path(tempfile.gettempdir()).resolve()
    assert profile_dir.parent.resolve() == temp_root
    assert profile_dir.name.startswith("codex_1688_synthetic_")
    before_process_ids = {
        int(process["process_id"])
        for process in _synthetic_chrome_processes()
    }
    playwright = None
    context = None
    session = None
    try:
        playwright = sync_playwright().start()
        context = playwright.chromium.launch_persistent_context(
            str(profile_dir),
            executable_path=str(_SYNTHETIC_CHROME_EXECUTABLE),
            headless=True,
            args=list(_SYNTHETIC_CHROME_ARGS),
        )
        page = context.pages[0] if context.pages else context.new_page()
        session = _SyntheticChromeSession(
            profile_dir=profile_dir,
            page=page,
            before_process_ids=before_process_ids,
        )
        page.on("request", lambda request: session.request_urls.append(str(request.url)))
        matching = _wait_for_disposable_chrome_processes(profile_dir, expected_present=True)
        assert matching, "the explicit disposable Chrome profile was not observable in a Chrome command line"
        new_processes = tuple(
            process
            for process in _synthetic_chrome_processes()
            if int(process["process_id"]) not in before_process_ids
        )
        assert new_processes, "no new Chrome process was observed for the synthetic session"
        assert all(
            _uses_disposable_profile(str(process["command_line"]), profile_dir)
            for process in new_processes
        ), "a new Chrome process did not use the explicit disposable profile"
        launch_commands = [
            str(process["command_line"])
            for process in matching
            if "--type=" not in str(process["command_line"])
        ]
        assert any(
            all(flag in command for flag in _SYNTHETIC_CHROME_ARGS)
            for command in launch_commands
        ), "the disposable Chrome launch command omitted a required no-network/no-profile flag"
        assert all(
            "browser_profiles_commercial" not in str(process["command_line"]).casefold()
            for process in matching
        )
        yield session
    finally:
        cleanup_errors: list[str] = []
        if context is not None:
            try:
                context.close()
            except Exception as exc:
                cleanup_errors.append(f"context_close={type(exc).__name__}")
        if playwright is not None:
            try:
                playwright.stop()
            except Exception as exc:
                cleanup_errors.append(f"playwright_stop={type(exc).__name__}")
        remaining = _wait_for_disposable_chrome_processes(profile_dir, expected_present=False)
        if remaining:
            cleanup_errors.append("disposable_chrome_processes_remain")
        try:
            shutil.rmtree(profile_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            cleanup_errors.append(f"profile_remove={type(exc).__name__}")
        if profile_dir.exists():
            cleanup_errors.append("disposable_profile_remains")
        if session is not None:
            external_requests = [
                url
                for url in session.request_urls
                if url.casefold().startswith(("http:", "https:"))
            ]
            if external_requests:
                cleanup_errors.append("external_navigation_observed")
        assert not cleanup_errors, "; ".join(cleanup_errors)


def _challenge_component(category: str, *, hidden: bool = False) -> str:
    style = "display:none" if hidden else "display:block;width:12px;height:12px"
    if category == "captcha":
        return f'<div id="baxia-dialog-content" style="{style}">captcha</div>'
    if category == "slider":
        return f'<div class="nc-container" style="{style}">slider</div>'
    if category == "phone_sms_confirmation":
        return f'<div data-testid="confirm-sms" style="{style}">sms</div>'
    if category == "identity_verification":
        return f'<div class="identity-verify" style="{style}">identity</div>'
    if category == "account_restriction":
        return f'<div class="account-restriction" style="{style}">restriction</div>'
    if category == "anti_bot_risk_control":
        return f'<div class="risk-control" style="{style}">risk</div>'
    if category == "login_required":
        return f'<form action="/login" style="{style}"><input type="text" name="login"><button type="submit">continue</button></form>'
    if category == "qr_login":
        return f'<div class="qrcode-login" style="{style}"><canvas style="display:block;width:64px;height:64px"></canvas></div>'
    raise AssertionError(f"unknown synthetic component: {category}")


def _add_nested_shadow_root(session: _SyntheticChromeSession, *, depth: int, body: str) -> None:
    session.load("")
    session.page.evaluate(
        """({depth, body}) => {
            let root = document.body;
            for (let index = 0; index < depth; index += 1) {
                const host = document.createElement('div');
                root.appendChild(host);
                root = host.attachShadow({mode: 'open'});
            }
            root.innerHTML = body;
        }""",
        {"depth": depth, "body": body},
    )


def _add_iframe_chain(
    session: _SyntheticChromeSession,
    *,
    depth: int,
    body: str,
    shadow_body: str | None = None,
) -> None:
    session.load("")
    session.page.evaluate(
        """({depth, body, shadowBody}) => {
            let activeDocument = document;
            for (let index = 0; index < depth; index += 1) {
                const frame = activeDocument.createElement('iframe');
                activeDocument.body.appendChild(frame);
                activeDocument = frame.contentDocument;
                activeDocument.open();
                activeDocument.write('<html><body></body></html>');
                activeDocument.close();
            }
            if (shadowBody !== null) {
                const host = activeDocument.createElement('div');
                activeDocument.body.appendChild(host);
                host.attachShadow({mode: 'open'}).innerHTML = shadowBody;
            } else {
                activeDocument.body.innerHTML = body;
            }
        }""",
        {"depth": depth, "body": body, "shadowBody": shadow_body},
    )


def _shadow_depth_for_component(session: _SyntheticChromeSession, selector: str) -> int:
    return int(
        session.page.evaluate(
            """(selector) => {
                const find = (root) => {
                    const direct = root.querySelector(selector);
                    if (direct) return direct;
                    for (const node of root.querySelectorAll('*')) {
                        if (node.shadowRoot) {
                            const nested = find(node.shadowRoot);
                            if (nested) return nested;
                        }
                    }
                    return null;
                };
                let node = find(document);
                let depth = 0;
                while (node && node.getRootNode && node.getRootNode().host) {
                    depth += 1;
                    node = node.getRootNode().host;
                }
                return depth;
            }""",
            selector,
        )
    )


def test_synthetic_chrome_smoke_and_main_document_classifier(synthetic_chrome_session):
    session = synthetic_chrome_session
    session.load('<div id="probe">ok</div>')
    assert session.page.locator("#probe").text_content() == "ok"
    assert session.page.evaluate("() => 2 + 2") == 4

    session.load(_challenge_component("captcha"))
    assert session.classify() == "captcha"
    session.load(_challenge_component("captcha", hidden=True))
    assert session.classify() is None
    session.load(_challenge_component("slider"))
    assert session.classify() == "slider"
    session.load("<p>登录 扫码</p>")
    assert session.classify() is None


def test_synthetic_login_qr_visibility_context_regressions(synthetic_chrome_session):
    session = synthetic_chrome_session

    # 1-6: authenticated product-page content and dormant auth fragments must
    # never become a manual challenge solely because they exist in the DOM.
    session.load('<main id="product">product</main><div class="qrcode-login" style="display:none"><canvas style="width:64px;height:64px"></canvas></div>')
    assert session.classify() is None
    session.load('<main id="product">product</main><form action="/login" style="display:none"><input type="text" name="login"><button type="submit">continue</button></form>')
    assert session.classify() is None
    session.load('<main id="product">product</main><form action="/login" style="position:absolute;left:-9999px;top:-9999px;width:64px;height:64px"><input type="text" name="login"><button type="submit">continue</button></form>')
    assert session.classify() is None
    session.load('<main id="product">product</main><div class="qrcode-login" aria-hidden="true"><canvas style="width:64px;height:64px"></canvas></div>')
    assert session.classify() is None
    session.load('<main id="product">product</main><div class="qrcode-login" style="width:0;height:0"><canvas style="width:64px;height:64px"></canvas></div>')
    assert session.classify() is None
    session.load('<main id="product">product</main><p>login to view account orders</p>')
    assert session.classify() is None

    # 7-10: real visible auth/security surfaces remain manual requirements.
    session.load('<div role="dialog" aria-modal="true" class="qrcode-login" style="width:160px;height:160px"><canvas style="display:block;width:96px;height:96px"></canvas></div>')
    evidence: list[dict[str, object]] = []
    assert session.classify_categories(evidence) == ["qr_login"]
    assert session.classify() == "qr_login"
    assert evidence and evidence[0]["selector_family"] == ".qrcode-login"
    assert set(evidence[0]) == {
        "category", "selector_family", "tag", "id_category", "class_category", "rect",
        "computed_display", "computed_visibility", "computed_opacity", "hidden", "aria_hidden",
        "inert", "ancestor_hidden", "viewport_intersection", "shadow_depth", "frame_depth",
    }
    session.load('<form action="/login" style="width:180px;height:80px"><input type="tel" name="phone"><button type="submit">continue</button></form>')
    assert session.classify() == "login_required"
    session.load(_challenge_component("captcha"))
    assert session.classify() == "captcha"
    session.load(_challenge_component("slider"))
    assert session.classify() == "slider"

    # 11-12: the corrected semantics retain bounded open-shadow and same-origin
    # frame traversal for real challenge UI.
    _add_nested_shadow_root(session, depth=1, body=_challenge_component("qr_login"))
    assert session.classify() == "qr_login"
    _add_iframe_chain(session, depth=1, body=_challenge_component("login_required"))
    assert session.classify() == "login_required"


def test_synthetic_open_shadow_roots_use_real_production_traversal(synthetic_chrome_session):
    session = synthetic_chrome_session
    _add_nested_shadow_root(session, depth=1, body=_challenge_component("login_required"))
    assert session.classify() == "login_required"
    _add_nested_shadow_root(
        session,
        depth=1,
        body=_challenge_component("login_required", hidden=True),
    )
    assert session.classify() is None
    _add_nested_shadow_root(session, depth=3, body=_challenge_component("captcha"))
    assert session.classify() == "captcha"


def test_synthetic_same_origin_iframes_use_real_production_traversal(synthetic_chrome_session):
    session = synthetic_chrome_session
    _add_iframe_chain(session, depth=1, body=_challenge_component("qr_login"))
    assert session.classify() == "qr_login"
    _add_iframe_chain(session, depth=1, body=_challenge_component("qr_login", hidden=True))
    assert session.classify() is None
    _add_iframe_chain(session, depth=1, body=_challenge_component("slider"))
    assert session.classify() == "slider"
    _add_iframe_chain(
        session,
        depth=1,
        body="",
        shadow_body=_challenge_component("captcha"),
    )
    assert session.classify() == "captcha"
    _add_iframe_chain(session, depth=1, body="<p>登录 扫码</p>")
    assert session.classify() is None


def test_synthetic_inaccessible_frame_is_swallowed_without_fabricating_a_result(
    synthetic_chrome_session,
):
    session = synthetic_chrome_session
    session.load('<iframe id="synthetic-inaccessible"></iframe>')
    assert session.page.evaluate(
        """() => {
            const frame = document.querySelector('#synthetic-inaccessible');
            Object.defineProperty(frame, 'contentDocument', {
                configurable: true,
                get() { throw new DOMException('synthetic frame access denied', 'SecurityError'); },
            });
            return true;
        }"""
    ) is True
    assert session.classify() is None


def test_synthetic_traversal_limits_are_bounded_and_do_not_fabricate_detection(
    synthetic_chrome_session,
):
    session = synthetic_chrome_session
    started = time.monotonic()
    _add_nested_shadow_root(session, depth=6, body=_challenge_component("captcha"))
    assert _shadow_depth_for_component(session, "#baxia-dialog-content") == 6
    assert session.classify() is None
    _add_iframe_chain(session, depth=4, body=_challenge_component("slider"))
    assert session.classify() is None
    session.load("")
    session.page.evaluate(
        """(challenge) => {
            for (let index = 0; index < 64; index += 1) {
                const host = document.createElement('div');
                document.body.appendChild(host);
                host.attachShadow({mode: 'open'}).innerHTML = '<span>empty</span>';
            }
            const afterLimit = document.createElement('div');
            document.body.appendChild(afterLimit);
            afterLimit.attachShadow({mode: 'open'}).innerHTML = challenge;
        }""",
        _challenge_component("captcha"),
    )
    assert session.classify() is None
    assert time.monotonic() - started < 5


def test_synthetic_category_priority_matches_production_order(synthetic_chrome_session):
    session = synthetic_chrome_session
    for index, expected in enumerate(_SYNTHETIC_COMPONENTS):
        session.load("".join(_challenge_component(category) for category in _SYNTHETIC_COMPONENTS[index:]))
        assert session.classify() == expected
