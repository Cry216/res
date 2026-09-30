from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.browser import hello_1688 as browser


class _FakeOptions:
    def __init__(self) -> None:
        self.arguments: list[str] = []
        self.debugger_address = ""
        self.page_load_strategy = "normal"

    def add_argument(self, value: str) -> None:
        self.arguments.append(value)


class _SessionNotCreated(Exception):
    pass


def _clear_busy_state(profile_dir: Path) -> browser.BrowserProfileBusyState:
    return browser.BrowserProfileBusyState(str(profile_dir), (), 0, False)


def _prepare_startup(
    monkeypatch: pytest.MonkeyPatch,
    profile_dir: Path,
    chrome,
    *,
    cleanup=None,
) -> tuple[list[_FakeOptions], list[tuple[int, ...]]]:
    created_options: list[_FakeOptions] = []
    cleanup_exclusions: list[tuple[int, ...]] = []

    def options_factory() -> _FakeOptions:
        options = _FakeOptions()
        created_options.append(options)
        return options

    def default_cleanup(
        _profile_path: Path,
        *,
        startup_context: str,
        visible_debug: bool,
        exclude_process_ids: tuple[int, ...] = (),
    ) -> browser.BrowserStartupCleanupResult:
        del startup_context, visible_debug
        cleanup_exclusions.append(exclude_process_ids)
        return browser.BrowserStartupCleanupResult(attempted=True)

    monkeypatch.setattr(browser, "SessionNotCreatedException", _SessionNotCreated)
    monkeypatch.setattr(browser, "_running_as_root", lambda: False)
    monkeypatch.setattr(browser, "_browser_profile_busy_state", lambda *_args: _clear_busy_state(profile_dir))
    monkeypatch.setattr(
        browser,
        "_log_uc_startup_diagnostics",
        lambda **_kwargs: {
            "chrome_binary": "/usr/bin/google-chrome",
            "chrome_version": "Google Chrome 150.0.7339.12",
            "display_set": True,
        },
    )
    monkeypatch.setattr(browser, "_cleanup_stale_uc_profile_processes", cleanup or default_cleanup)
    monkeypatch.setattr(
        browser,
        "uc",
        SimpleNamespace(__version__="3.5.5", ChromeOptions=options_factory, Chrome=chrome),
    )
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)
    monkeypatch.setenv("UC_CHROME_VERSION_MAIN", "150")
    return created_options, cleanup_exclusions


def test_success_records_existing_constructor_result_without_extra_start_or_wait(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profiles" / "client_9988776655"
    chrome_calls: list[dict[str, object]] = []
    driver = SimpleNamespace(browser_pid=4321, patcher=SimpleNamespace(version_main=150))

    def chrome(**kwargs):
        chrome_calls.append(kwargs)
        kwargs["options"].debugger_address = "127.0.0.1:58123"
        return driver

    created_options, cleanup_calls = _prepare_startup(monkeypatch, profile_dir, chrome)
    monkeypatch.setattr(
        browser.time,
        "sleep",
        lambda _seconds: (_ for _ in ()).throw(AssertionError("startup telemetry must not sleep")),
    )

    result = browser._start_uc_driver_with_startup_retry(
        str(profile_dir),
        headless=False,
        visible_debug=False,
        startup_context="test",
    )

    assert result.driver is driver
    assert result.failure is None
    assert len(chrome_calls) == 1
    assert len(created_options) == 2
    assert cleanup_calls == []
    assert len(result.startup_attempt_records) == 1
    record = result.startup_attempt_records[0]
    assert record.constructor_result == "success"
    assert record.chrome_major == 150
    assert record.driver_major == 150
    assert record.uc_version == "3.5.5"
    assert record.use_subprocess is True
    assert record.debug_address_known is True
    assert record.debug_host_category == "loopback"
    assert record.debug_port == 58123
    assert record.chrome_pid == 4321
    assert record.chrome_process_observation_available is True
    assert record.chrome_process_seen is True
    assert record.devtools_probe_attempted is False
    assert record.devtools_reachable is False
    assert str(profile_dir) not in record.profile_identifier
    assert "9988776655" not in record.profile_identifier


def test_two_failures_record_two_attempts_and_existing_cleanup_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "private" / "client_1234567890"
    chrome_calls: list[dict[str, object]] = []
    cleanup_calls: list[tuple[int, ...]] = []

    def chrome(**kwargs):
        chrome_calls.append(kwargs)
        kwargs["options"].debugger_address = f"127.0.0.1:{58000 + len(chrome_calls)}"
        profile_dir.joinpath("SingletonLock").write_text("transient", encoding="utf-8")
        profile_dir.joinpath("SingletonCookie").write_text("transient", encoding="utf-8")
        raise _SessionNotCreated(
            f"cannot connect to chrome at 127.0.0.1:58001 --user-data-dir={profile_dir} "
            "https://example.test/path?token=secret Cookie: session=secret"
        )

    def cleanup(
        _profile_path: Path,
        *,
        startup_context: str,
        visible_debug: bool,
        exclude_process_ids: tuple[int, ...] = (),
    ) -> browser.BrowserStartupCleanupResult:
        del startup_context, visible_debug
        cleanup_calls.append(exclude_process_ids)
        process_id = 700 + len(cleanup_calls)
        return browser.BrowserStartupCleanupResult(
            attempted=True,
            killed_process_ids=(process_id,),
            matching_profile_processes=(f"pid={process_id} name=chrome",),
        )

    _prepare_startup(monkeypatch, profile_dir, chrome, cleanup=cleanup)

    result = browser._start_uc_driver_with_startup_retry(
        str(profile_dir),
        headless=False,
        visible_debug=False,
        startup_context="test",
    )

    assert result.driver is None
    assert result.failure is not None
    assert result.failure.final_result == "browser_start_failed"
    assert result.failure.startup_attempts == ("primary_bot_options", "smoke_style_profile_fallback")
    assert result.failure.startup_attempt_records == result.startup_attempt_records
    assert len(chrome_calls) == 2
    assert cleanup_calls == [(), (701,)]
    assert len(result.startup_attempt_records) == 2
    for attempt_number, record in enumerate(result.startup_attempt_records, start=1):
        assert record.attempt_number == attempt_number
        assert record.constructor_result == "failure"
        assert record.exception_type == "_SessionNotCreated"
        assert record.exception_category == "SessionNotCreatedException"
        assert record.debug_host_category == "loopback"
        assert record.debug_port_known is True
        assert record.chrome_pid_known is False
        assert record.chrome_pid is None
        assert record.chrome_process_observation_available is True
        assert record.chrome_process_seen is True
        assert record.chrome_exit_known is False
        assert record.startup_output_available is False
        assert record.startup_output_bytes_captured == 0
        assert record.cleanup_invoked is True
        assert record.cleanup_killed_processes == 1
        assert record.before_cleanup_exact_profile_process_count == 1
        assert record.after_cleanup_exact_profile_process_count is None
        assert record.singleton_lock_seen is True
        assert record.singleton_cookie_seen is True
        assert record.singleton_lock_present_after_cleanup is False
        assert record.singleton_cookie_present_after_cleanup is False
        assert set(record.cleanup_singletons_removed) == {"SingletonCookie", "SingletonLock"}
        rendered = repr(record.to_artifact_dict())
        assert str(profile_dir) not in rendered
        assert "1234567890" not in rendered
        assert "secret" not in rendered


def test_first_failure_then_success_keeps_original_retry_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    calls: list[str] = []
    driver = SimpleNamespace()

    def chrome(**kwargs):
        calls.append("chrome")
        if len(calls) == 1:
            raise _SessionNotCreated("chrome not reachable")
        return driver

    _prepare_startup(monkeypatch, profile_dir, chrome)

    result = browser._start_uc_driver_with_startup_retry(
        str(profile_dir), headless=False, visible_debug=False, startup_context="test"
    )

    assert result.driver is driver
    assert calls == ["chrome", "chrome"]
    assert [record.constructor_result for record in result.startup_attempt_records] == ["failure", "success"]
    assert result.startup_attempt_records[0].cleanup_invoked is True
    assert result.startup_attempt_records[1].cleanup_invoked is False


def test_unavailable_pid_port_output_and_exit_do_not_change_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"

    def chrome(**_kwargs):
        raise RuntimeError("plain startup failure")

    _prepare_startup(monkeypatch, profile_dir, chrome)
    result = browser._start_uc_driver_with_startup_retry(
        str(profile_dir), headless=False, visible_debug=False, startup_context="test"
    )

    assert result.failure is not None
    assert result.failure.final_result == "browser_start_failed"
    assert len(result.startup_attempt_records) == 2
    record = result.startup_attempt_records[-1]
    assert record.debug_address_known is False
    assert record.debug_port_known is False
    assert record.chrome_pid_known is False
    assert record.chrome_exit_known is False
    assert record.startup_output_available is False
    assert record.devtools_probe_attempted is False


def test_output_redaction_is_bounded_and_removes_sensitive_values(tmp_path: Path) -> None:
    profile_dir = tmp_path / "users" / "client_9988776655"
    raw = (
        "X" * (browser.UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES + 5000)
        + f"\nchrome --remote-debugging-port=58123 --user-data-dir={profile_dir}"
        + "\nhttps://example.test/start?token=url-secret"
        + "\nAuthorization: Bearer auth-secret"
        + "\nCookie: session=cookie-secret"
        + "\naccess_token=value-secret client_9988776655"
    )

    evidence = browser._bounded_redacted_uc_startup_output(raw, profile_dir=profile_dir)

    assert evidence["available"] is True
    assert evidence["truncated"] is True
    assert evidence["bytes_captured"] <= browser.UC_STARTUP_OUTPUT_CAPTURE_LIMIT_BYTES
    excerpt = evidence["excerpt"]
    for secret in (
        str(profile_dir),
        "9988776655",
        "url-secret",
        "auth-secret",
        "cookie-secret",
        "value-secret",
        "example.test",
    ):
        assert secret not in excerpt
    assert "<browser_command_line_redacted>" in excerpt
    assert "Authorization: <redacted>" in excerpt
    assert "Cookie=<redacted>" in excerpt


def test_cancelled_error_is_re_raised_without_cleanup_or_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    chrome_calls = 0
    cleanup_calls = 0

    def chrome(**_kwargs):
        nonlocal chrome_calls
        chrome_calls += 1
        raise asyncio.CancelledError()

    def cleanup(*_args, **_kwargs):
        nonlocal cleanup_calls
        cleanup_calls += 1
        return browser.BrowserStartupCleanupResult(attempted=True)

    _prepare_startup(monkeypatch, profile_dir, chrome, cleanup=cleanup)

    with pytest.raises(asyncio.CancelledError) as raised:
        browser._start_uc_driver_with_startup_retry(
            str(profile_dir), headless=False, visible_debug=False, startup_context="test"
        )

    assert chrome_calls == 1
    assert cleanup_calls == 0
    records = getattr(raised.value, "_uc_startup_attempt_records")
    assert len(records) == 1
    assert records[0].exception_type == "CancelledError"
    assert records[0].cleanup_invoked is False


def test_cleanup_failure_is_re_raised_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    chrome_calls = 0
    cleanup_error = LookupError("cleanup failed")

    def chrome(**_kwargs):
        nonlocal chrome_calls
        chrome_calls += 1
        raise RuntimeError("constructor failed")

    def cleanup(*_args, **_kwargs):
        raise cleanup_error

    _prepare_startup(monkeypatch, profile_dir, chrome, cleanup=cleanup)

    with pytest.raises(LookupError) as raised:
        browser._start_uc_driver_with_startup_retry(
            str(profile_dir), headless=False, visible_debug=False, startup_context="test"
        )

    assert raised.value is cleanup_error
    assert chrome_calls == 1
    records = getattr(raised.value, "_uc_startup_attempt_records")
    assert len(records) == 1
    assert records[0].constructor_result == "failure"
    assert records[0].cleanup_invoked is True


def test_profile_busy_returns_without_constructor_or_attempt_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    chrome_calls = 0

    def chrome(**_kwargs):
        nonlocal chrome_calls
        chrome_calls += 1
        raise AssertionError("constructor must not run")

    monkeypatch.setattr(
        browser,
        "_browser_profile_busy_state",
        lambda *_args: browser.BrowserProfileBusyState(str(profile_dir), (), 1, True),
    )
    monkeypatch.setattr(
        browser,
        "uc",
        SimpleNamespace(__version__="3.5.5", ChromeOptions=_FakeOptions, Chrome=chrome),
    )

    result = browser._start_uc_driver_with_startup_retry(
        str(profile_dir), headless=False, visible_debug=False, startup_context="test"
    )

    assert result.failure is not None
    assert result.failure.final_result == "browser_profile_busy"
    assert result.startup_attempt_records == ()
    assert chrome_calls == 0
