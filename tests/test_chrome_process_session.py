from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

import app.browser.chrome_process_session as chrome_module
from app.browser.chrome_process_session import (
    INTERACTIVE_1688_LANDING_URL,
    PROCESS_KILL_SIGNAL,
    PROCESS_TERMINATE_SIGNAL,
    ChromeProcessRecord,
    ChromeProcessSessionError,
    ChromeProcessSessionFactory,
    OwnedChromeProcess,
    RawChromeOwnedSession,
    build_interactive_chrome_command,
)
from app.browser.profile_identity import resolve_browser_profile_identity
from app.services.production_1688_auth_service import inspect_playwright_auth_evidence


_BROWSER_UUID = "11111111-2222-4333-8444-555555555555"
_BROWSER_PATH = f"/devtools/browser/{_BROWSER_UUID}"


@pytest.fixture
def commercial_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")
    monkeypatch.setenv(
        "SUPPLIER_1688_PROFILE_ROOT",
        str(tmp_path / "browser_profiles_commercial"),
    )
    return resolve_browser_profile_identity(42)


class _FakeProcess:
    def __init__(self, process_id: int = 700) -> None:
        self.pid = process_id
        self.args: tuple[str, ...] = ()
        self.returncode = None
        self.terminate_called = False
        self.kill_called = False
        self.wait_calls = 0

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminate_called = True
        self.returncode = 0

    def kill(self) -> None:
        self.kill_called = True
        self.returncode = -9

    def wait(self, timeout: float | None = None):
        assert timeout == 0
        self.wait_calls += 1
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class _FakePage:
    def __init__(self) -> None:
        self.goto_calls: list[tuple[str, dict[str, object]]] = []

    async def screenshot(self, **kwargs):
        assert kwargs == {"type": "png"}
        return b"png"

    async def goto(self, url: str, **kwargs):
        self.goto_calls.append((url, dict(kwargs)))


class _FakeContext:
    def __init__(self) -> None:
        self.pages = [object(), object()]
        self.controlled_page = _FakePage()
        self.new_page_calls = 0

    async def new_page(self):
        self.new_page_calls += 1
        return self.controlled_page


class _FakeBrowser:
    def __init__(self, records: list[ChromeProcessRecord], *, graceful: bool) -> None:
        self.context = _FakeContext()
        self.contexts = [self.context]
        self._records = records
        self._graceful = graceful
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        if self._graceful:
            self._records.clear()


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser, endpoints: list[str]) -> None:
        self._browser = browser
        self._endpoints = endpoints

    async def connect_over_cdp(self, endpoint: str, *, timeout: float | None = None):
        assert timeout == chrome_module._PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS
        self._endpoints.append(endpoint)
        return self._browser


class _FakePlaywright:
    def __init__(self, browser: _FakeBrowser, endpoints: list[str]) -> None:
        self.chromium = _FakeChromium(browser, endpoints)
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1


def test_failed_controller_detach_does_not_close_or_signal_owned_chrome(
    commercial_identity,
) -> None:
    records = [
        _record(
            700,
            1,
            (
                "google-chrome",
                f"--user-data-dir={commercial_identity.user_data_dir}",
            ),
        )
    ]
    process = _FakeProcess()
    browser = _FakeBrowser(records, graceful=True)
    playwright = _FakePlaywright(browser, [])
    signals: list[tuple[int, int]] = []
    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=records[0].arguments,
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={OwnedChromeProcess(700, "start-700")},
        _process_snapshotter=lambda: tuple(records),
        _process_signaler=lambda process_id, signal: signals.append(
            (process_id, signal)
        ),
        _sleep=asyncio.sleep,
        _clock=lambda: 0.0,
        _shutdown_wait_seconds=0.1,
        playwright=playwright,
        browser=browser,
        page=browser.context.controlled_page,
    )

    assert asyncio.run(session.detach_controller()) is True
    assert playwright.stop_calls == 1
    assert browser.close_calls == 0
    assert process.poll() is None
    assert records
    assert signals == []
    assert session.playwright is None
    assert session.browser is None
    assert session.page is None


def _record(process_id: int, parent: int, arguments: tuple[str, ...]):
    return ChromeProcessRecord(
        process_id=process_id,
        parent_process_id=parent,
        arguments=arguments,
        start_token=f"start-{process_id}",
    )


def test_cancellation_resistant_controller_cleanup_cannot_block_exact_tree_shutdown(
    commercial_identity,
) -> None:
    records = [
        _record(
            710,
            1,
            (
                "google-chrome",
                f"--user-data-dir={commercial_identity.user_data_dir}",
            ),
        ),
        _record(711, 710, ("google-chrome", "--type=renderer")),
    ]
    process = _FakeProcess(710)
    cleanup_release = asyncio.Event()
    cleanup_cancelled: list[str] = []
    cleanup_finished = asyncio.Event()
    ticks = [0.0]

    async def resist_cancellation(name: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_cancelled.append(name)
            await cleanup_release.wait()
            if len(cleanup_cancelled) == 2:
                cleanup_finished.set()

    class ResistantBrowser:
        async def close(self) -> None:
            await resist_cancellation("browser")

    class ResistantPlaywright:
        async def stop(self) -> None:
            await resist_cancellation("playwright")

    async def advance(seconds: float) -> None:
        ticks[0] += max(0.001, float(seconds))
        await asyncio.sleep(0)

    def signal_process(process_id: int, _requested_signal: int) -> None:
        records[:] = [item for item in records if item.process_id != process_id]

    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=records[0].arguments,
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={
            OwnedChromeProcess(710, "start-710"),
            OwnedChromeProcess(711, "start-711"),
        },
        _process_snapshotter=lambda: tuple(records),
        _process_signaler=signal_process,
        _sleep=advance,
        _clock=lambda: ticks[0],
        _shutdown_wait_seconds=0.01,
        playwright=ResistantPlaywright(),
        browser=ResistantBrowser(),
        page=object(),
    )

    async def scenario() -> None:
        shutdown = await asyncio.wait_for(session.close(), timeout=0.25)
        assert shutdown.cleanup_succeeded is True
        assert shutdown.remaining_owned_process_ids == ()
        assert records == []
        assert set(cleanup_cancelled) == {"browser", "playwright"}
        cleanup_release.set()
        await asyncio.wait_for(cleanup_finished.wait(), timeout=0.25)

    asyncio.run(scenario())


def test_snapshot_invisible_root_is_explicitly_reaped_through_its_popen(
    commercial_identity,
) -> None:
    observed: list[tuple[str, dict[str, str]]] = []

    class ZombieLikePopen(_FakeProcess):
        def poll(self):
            if self.returncode is None:
                # waitpid(WNOHANG), as used by Popen.poll(), reaps the zombie.
                self.returncode = 0
            return self.returncode

    process = ZombieLikePopen(713)
    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=("google-chrome", "--type=browser"),
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={OwnedChromeProcess(713, "start-713")},
        _process_snapshotter=lambda: (),
        _process_signaler=lambda _process_id, _signal: None,
        _sleep=asyncio.sleep,
        _clock=lambda: 0.0,
        _shutdown_wait_seconds=0.01,
        _observability_logger=lambda event, fields: observed.append(
            (event, dict(fields))
        ),
    )

    shutdown = asyncio.run(session.close())

    assert shutdown.cleanup_succeeded is True
    assert shutdown.remaining_owned_process_ids == ()
    assert shutdown.root_process_reaped is True
    assert shutdown.root_process_reap_result_category == "reaped"
    assert process.wait_calls == 1
    assert observed == [
        ("root_popen_reap_finished", {"result_category": "reaped"})
    ]


def test_cleanup_cannot_succeed_when_root_popen_reap_is_unproven(
    commercial_identity,
) -> None:
    ticks = [0.0]

    class UnreapablePopen(_FakeProcess):
        def wait(self, timeout: float | None = None):
            assert timeout == 0
            self.wait_calls += 1
            raise chrome_module.subprocess.TimeoutExpired("google-chrome", timeout)

    async def advance(seconds: float) -> None:
        ticks[0] += max(0.001, float(seconds))
        await asyncio.sleep(0)

    process = UnreapablePopen(714)
    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=("google-chrome", "--type=browser"),
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={OwnedChromeProcess(714, "start-714")},
        _process_snapshotter=lambda: (),
        _process_signaler=lambda _process_id, _signal: None,
        _sleep=advance,
        _clock=lambda: ticks[0],
        _shutdown_wait_seconds=0.01,
    )

    shutdown = asyncio.run(session.close())

    assert shutdown.remaining_owned_process_ids == ()
    assert shutdown.root_process_reaped is False
    assert shutdown.root_process_reap_result_category == "timeout"
    assert shutdown.cleanup_succeeded is False
    assert shutdown.as_diagnostics()["cleanup_result_category"] == (
        "incomplete_cleanup"
    )


def test_incomplete_close_can_be_retried_until_root_popen_is_reaped(
    commercial_identity,
) -> None:
    ticks = [0.0]
    reap_allowed = False

    class EventuallyReapablePopen(_FakeProcess):
        def wait(self, timeout: float | None = None):
            assert timeout == 0
            self.wait_calls += 1
            if not reap_allowed:
                raise chrome_module.subprocess.TimeoutExpired(
                    "google-chrome",
                    timeout,
                )
            self.returncode = 0
            return self.returncode

    async def advance(seconds: float) -> None:
        ticks[0] += max(0.001, float(seconds))
        await asyncio.sleep(0)

    process = EventuallyReapablePopen(715)
    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=("google-chrome", "--type=browser"),
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={OwnedChromeProcess(715, "start-715")},
        _process_snapshotter=lambda: (),
        _process_signaler=lambda _process_id, _signal: None,
        _sleep=advance,
        _clock=lambda: ticks[0],
        _shutdown_wait_seconds=0.01,
    )

    async def scenario() -> None:
        nonlocal reap_allowed
        first = await session.close()
        assert first.cleanup_succeeded is False
        reap_allowed = True
        second = await session.close()
        assert second.cleanup_succeeded is True
        assert second.root_process_reaped is True

    asyncio.run(scenario())


def test_late_cancelled_attach_cannot_republish_a_detached_controller(
    commercial_identity,
) -> None:
    records = [_record(712, 1, ("google-chrome", "--type=browser"))]
    process = _FakeProcess(712)
    browser = _FakeBrowser(records, graceful=False)
    connect_entered = asyncio.Event()
    cancel_seen = asyncio.Event()
    release_connect = asyncio.Event()

    class ResistantChromium:
        async def connect_over_cdp(
            self,
            _endpoint: str,
            *,
            timeout: float | None = None,
        ):
            assert timeout == chrome_module._PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS
            connect_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancel_seen.set()
                await release_connect.wait()
                return browser

    class Playwright:
        chromium = ResistantChromium()

        def __init__(self) -> None:
            self.stop_calls = 0

        async def stop(self) -> None:
            self.stop_calls += 1

    playwright = Playwright()
    session = RawChromeOwnedSession(
        identity=commercial_identity,
        command=records[0].arguments,
        display=":99",
        devtools_endpoint=f"ws://127.0.0.1:43117{_BROWSER_PATH}",
        process=process,
        _owned_processes={OwnedChromeProcess(712, "start-712")},
        _process_snapshotter=lambda: tuple(records),
        _process_signaler=lambda _process_id, _signal: None,
        _sleep=asyncio.sleep,
        _clock=lambda: 0.0,
        _shutdown_wait_seconds=0.01,
    )
    factory = ChromeProcessSessionFactory(
        playwright_starter=lambda: _async_value(playwright),
    )

    async def scenario() -> None:
        attach_task = asyncio.create_task(factory.attach_controller(session))
        await asyncio.wait_for(connect_entered.wait(), timeout=0.25)
        attach_task.cancel()
        await asyncio.wait_for(cancel_seen.wait(), timeout=0.25)
        assert await session.detach_controller() is True
        release_connect.set()
        with pytest.raises(
            ChromeProcessSessionError,
            match="interactive_chrome_controller_attempt_superseded",
        ):
            await asyncio.wait_for(attach_task, timeout=0.25)
        assert session.playwright is None
        assert session.browser is None
        assert session.page is None
        assert session._pending_playwright is None
        assert session._controller_attempt is None
        assert playwright.stop_calls == 2

    asyncio.run(scenario())


def test_raw_chrome_owned_readiness_precedes_healthy_playwright_cdp_attach(
    commercial_identity,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "google-chrome"
    binary.write_bytes(b"fake")
    launched: list[tuple[tuple[str, ...], dict[str, str]]] = []
    endpoints: list[str] = []
    listener_proofs: list[tuple[int, set[int]]] = []
    observed: list[tuple[str, dict[str, str]]] = []
    records: list[ChromeProcessRecord] = []
    playwright_starts: list[str] = []
    landing_target_calls: list[tuple[int, str]] = []
    process = _FakeProcess()

    def launch(command, environment):
        process.args = command
        launched.append((command, dict(environment)))
        records.extend(
            [
                _record(process.pid, 1, command),
                _record(process.pid + 1, process.pid, (str(binary), "--type=utility")),
            ]
        )
        (commercial_identity.user_data_dir / "DevToolsActivePort").write_text(
            f"43117\n{_BROWSER_PATH}\n",
            encoding="utf-8",
        )
        return process

    browser = _FakeBrowser(records, graceful=True)
    playwright = _FakePlaywright(browser, endpoints)

    async def start_playwright():
        playwright_starts.append("started")
        return playwright

    async def ensure_landing_target(
        port: int,
        browser_websocket_url: str,
        landing_url: str,
        _ownership_prover,
    ) -> str:
        assert playwright_starts == []
        assert browser_websocket_url == f"ws://127.0.0.1:{port}{_BROWSER_PATH}"
        landing_target_calls.append((port, landing_url))
        return "reused"

    def prove_listener(port, owned):
        listener_proofs.append((port, {item.process_id for item in owned}))
        return port == 43117 and process.pid + 1 in listener_proofs[-1][1]

    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        playwright_starter=start_playwright,
        listener_ownership_prover=prove_listener,
        json_version_fetcher=lambda port: _async_value(
            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{_BROWSER_PATH}"}
        ),
        landing_target_ensurer=ensure_landing_target,
        shutdown_wait_seconds=0.01,
    )

    async def scenario() -> None:
        session = await factory.open(
            commercial_identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
            observability_logger=lambda event, fields: observed.append(
                (event, dict(fields))
            ),
        )
        assert session.playwright is None
        assert session.browser is None
        assert session.page is None
        assert endpoints == []
        assert playwright_starts == []
        await factory.attach_controller(
            session,
            observability_logger=lambda event, fields: observed.append(
                (event, dict(fields))
            ),
        )
        assert await session.screenshot() == b"png"
        shutdown = await session.close()
        assert shutdown.cleanup_succeeded is True
        assert shutdown.browser_close_succeeded is True

    asyncio.run(scenario())

    command, environment = launched[0]
    assert command[0] == str(binary.resolve(strict=False))
    assert f"--user-data-dir={commercial_identity.user_data_dir}" in command
    assert "--profile-directory=Default" in command
    assert "--remote-debugging-address=127.0.0.1" in command
    assert "--remote-debugging-port=0" in command
    assert command[-1] == "https://www.1688.com/"
    assert environment["DISPLAY"] == ":99"
    assert endpoints == [f"ws://127.0.0.1:43117{_BROWSER_PATH}"]
    assert playwright_starts == ["started"]
    assert landing_target_calls == [(43117, INTERACTIVE_1688_LANDING_URL)]
    assert browser.close_calls == 1
    assert playwright.stop_calls == 1
    assert browser.context.new_page_calls == 1
    assert browser.context.controlled_page.goto_calls == [
        (
            INTERACTIVE_1688_LANDING_URL,
            {"wait_until": "commit", "timeout": 10_000},
        )
    ]
    assert len(listener_proofs) == 2
    assert all(process.pid + 1 in owned_ids for _port, owned_ids in listener_proofs)
    assert [event for event, _fields in observed] == [
        "raw_chrome_start_begin",
        "raw_chrome_binary_resolved",
        "raw_chrome_process_spawned",
        "devtools_active_port_seen",
        "devtools_socket_owned",
        "devtools_version_candidate_checked",
        "devtools_version_verified",
        "raw_chrome_landing_target_ready",
        "raw_chrome_owned_ready",
        "playwright_start_begin",
        "playwright_start_success",
        "cdp_attach_begin",
        "cdp_attach_success",
        "controlled_page_ready",
        "root_popen_reap_finished",
    ]
    assert observed[-1][1] == {"result_category": "reaped"}
    candidate_checked_fields = dict(observed)["devtools_version_candidate_checked"]
    assert candidate_checked_fields == {
        "candidate_present": "true",
        "scheme_is_ws": "true",
        "host_category": "ipv4_loopback",
        "port_match": "true",
        "path_match": "true",
        "path_shape_valid": "true",
        "credentials_present": "false",
        "query_present": "false",
        "fragment_present": "false",
    }
    payload = repr(candidate_checked_fields)
    assert all(
        sensitive not in payload
        for sensitive in (
            f"ws://127.0.0.1:43117{_BROWSER_PATH}",
            _BROWSER_UUID,
            "43117",
        )
    )
    assert all(
        fields == {}
        for event, fields in observed
        if event
        not in {
            "devtools_version_candidate_checked",
            "raw_chrome_landing_target_ready",
            "root_popen_reap_finished",
        }
    )
    assert dict(observed)["raw_chrome_landing_target_ready"] == {
        "transport": "browser_cdp",
        "operation": "activate",
        "result_category": "ready",
        "retry_count": "0",
        "target_result": "reused",
        "elapsed_bucket": "under_1s",
    }


@pytest.mark.parametrize(
    ("candidate", "expected_updates", "expected_reason"),
    [
        (
            f"ws://127.0.0.1:43117{_BROWSER_PATH}",
            {},
            None,
        ),
        (
            f"ws://other-host.invalid:43117{_BROWSER_PATH}",
            {"host_category": "other"},
            "interactive_chrome_version_websocket_mismatch",
        ),
        (
            f"ws://127.0.0.1:43118{_BROWSER_PATH}",
            {"port_match": "false"},
            "interactive_chrome_version_websocket_mismatch",
        ),
        (
            "ws://127.0.0.1:43117/devtools/browser/"
            "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            {"path_match": "false"},
            "interactive_chrome_version_websocket_mismatch",
        ),
        (
            f"ws://127.0.0.1:43117{_BROWSER_PATH}?token=diagnostic-secret",
            {"query_present": "true"},
            "interactive_chrome_version_websocket_mismatch",
        ),
        (
            f"ws://diagnostic-user:diagnostic-password@127.0.0.1:43117{_BROWSER_PATH}",
            {"credentials_present": "true"},
            "interactive_chrome_version_websocket_mismatch",
        ),
        (
            f"ws://127.0.0.1:not-a-port{_BROWSER_PATH}",
            {"port_match": "false"},
            "interactive_chrome_version_websocket_invalid",
        ),
        (
            "ws://[::1",
            {
                "scheme_is_ws": "false",
                "host_category": "invalid",
                "port_match": "false",
                "path_match": "false",
                "path_shape_valid": "false",
            },
            "interactive_chrome_version_websocket_invalid",
        ),
    ],
)
def test_devtools_version_candidate_diagnostics_are_categorical_and_strict(
    candidate: str,
    expected_updates: dict[str, str],
    expected_reason: str | None,
) -> None:
    endpoint = SimpleNamespace(port=43117, browser_path=_BROWSER_PATH)
    fields = chrome_module._devtools_version_candidate_diagnostics(
        {"webSocketDebuggerUrl": candidate},
        endpoint,
    )
    expected_fields = {
        "candidate_present": "true",
        "scheme_is_ws": "true",
        "host_category": "ipv4_loopback",
        "port_match": "true",
        "path_match": "true",
        "path_shape_valid": "true",
        "credentials_present": "false",
        "query_present": "false",
        "fragment_present": "false",
    }
    expected_fields.update(expected_updates)
    assert fields == expected_fields

    observed: list[tuple[str, dict[str, str]]] = []
    chrome_module._emit_raw_chrome_startup_observability(
        lambda event, payload: observed.append((event, dict(payload))),
        "devtools_version_candidate_checked",
        **fields,
    )
    assert observed == [("devtools_version_candidate_checked", expected_fields)]
    payload = repr(observed)
    assert candidate not in payload
    assert all(
        sensitive not in payload
        for sensitive in (
            _BROWSER_UUID,
            "43117",
            "other-host.invalid",
            "diagnostic-secret",
            "diagnostic-user",
            "diagnostic-password",
        )
    )
    if expected_reason is None:
        assert (
            chrome_module._validated_version_websocket_url(
                {"webSocketDebuggerUrl": candidate},
                endpoint,
            )
            == candidate
        )
    else:
        with pytest.raises(ChromeProcessSessionError, match=expected_reason):
            chrome_module._validated_version_websocket_url(
                {"webSocketDebuggerUrl": candidate},
                endpoint,
            )


def _install_fake_devtools_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    port: int,
    responses: list[tuple[int, object] | BaseException],
) -> tuple[
    list[tuple[str, str, dict[str, str]]],
    list[tuple[int, object] | BaseException],
]:
    requested: list[tuple[str, str, dict[str, str]]] = []
    pending = [
        response
        for response in responses
        if response != (200, b"Target activated")
    ]

    class FakeResponse:
        def __init__(self, status: int, value: object) -> None:
            self.status = status
            self._value = value

        def read(self, _maximum_bytes: int) -> bytes:
            if isinstance(self._value, bytes):
                return self._value
            return json.dumps(self._value).encode("utf-8")

    class FakeConnection:
        def __init__(self, host: str, seen_port: int, *, timeout: float) -> None:
            assert (host, seen_port, timeout) == ("127.0.0.1", port, 2.0)

        def request(
            self,
            method: str,
            path: str,
            *,
            headers: dict[str, str],
        ) -> None:
            requested.append((method, path, dict(headers)))

        def getresponse(self) -> FakeResponse:
            assert pending
            response = pending.pop(0)
            if isinstance(response, BaseException):
                raise response
            status, value = response
            return FakeResponse(status, value)

        def close(self) -> None:
            return None

    monkeypatch.setattr(chrome_module.http.client, "HTTPConnection", FakeConnection)
    return requested, pending


@pytest.fixture(autouse=True)
def _fake_browser_cdp_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeConnection:
        def send(self, _message: str) -> None:
            return None

        def recv(self, *, timeout: float) -> str:
            assert timeout > 0
            return '{"id":1,"result":{}}'

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: FakeConnection(),
    )


def _ensure_test_landing_target(port: int, landing_url: str) -> str:
    return chrome_module._ensure_landing_target_sync(
        port,
        f"ws://127.0.0.1:{port}{_BROWSER_PATH}",
        landing_url,
        lambda: None,
    )


def test_blank_only_target_creates_validates_and_activates_approved_landing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43117
    target_id = "TARGET_1688-1"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (
                200,
                [{"id": "BLANK", "type": "page", "url": "about:blank"}],
            ),
            (
                200,
                {
                    "id": target_id,
                    "type": "page",
                    "url": INTERACTIVE_1688_LANDING_URL,
                },
            ),
            (200, b"Target activated"),
        ],
    )

    assert (
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )
        == "created_and_activated"
    )
    assert pending == []
    assert requested == [
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"}),
        (
            "PUT",
            "/json/new?https%3A%2F%2Fwww.1688.com%2F",
            {"Host": f"127.0.0.1:{port}"},
        ),
    ]


def test_existing_approved_1688_target_is_reused_without_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 59342
    target_id = "EXISTING_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (
                200,
                [
                    {"id": "BLANK", "type": "page", "url": "about:blank"},
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    },
                ],
            ),
            (200, b"Target activated"),
        ],
    )

    assert (
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )
        == "reused"
    )
    assert pending == []
    assert requested == [
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"}),
    ]
    assert all(method != "PUT" for method, _path, _headers in requested)


@pytest.mark.parametrize(
    ("url", "approved"),
    [
        ("https://www.1688.com", True),
        (INTERACTIVE_1688_LANDING_URL, True),
        ("https://detail.1688.com/offer/1.html", False),
        ("https://login.1688.com/", False),
        ("https://work.1688.com/home", False),
        ("https://www.1688.com/deep/path", False),
        ("https://www.1688.com/?stale=1", False),
        ("https://www.1688.com/#stale", False),
    ],
    ids=[
        "canonical-empty-path",
        "canonical-root-path",
        "detail-host",
        "login-host",
        "work-host",
        "deep-path",
        "query",
        "fragment",
    ],
)
def test_landing_target_policy_is_canonical_root_only(
    url: str,
    approved: bool,
) -> None:
    assert (
        chrome_module._is_approved_1688_page_target(
            {"id": "TARGET", "type": "page", "url": url}
        )
        is approved
    )


@pytest.mark.parametrize(
    "existing_url",
    [
        "https://detail.1688.com/offer/1.html",
        "https://login.1688.com/",
        "https://work.1688.com/home",
        "https://www.1688.com/deep/path",
        "https://www.1688.com/?stale=1",
        "https://www.1688.com/#stale",
    ],
    ids=["detail-host", "login-host", "work-host", "deep-path", "query", "fragment"],
)
def test_noncanonical_existing_1688_target_creates_canonical_landing(
    monkeypatch: pytest.MonkeyPatch,
    existing_url: str,
) -> None:
    port = 59343
    target_id = "CANONICAL_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (
                200,
                [{"id": "STALE_1688", "type": "page", "url": existing_url}],
            ),
            (
                200,
                {
                    "id": target_id,
                    "type": "page",
                    "url": INTERACTIVE_1688_LANDING_URL,
                },
            ),
            (200, b"Target activated"),
        ],
    )

    assert (
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )
        == "created_and_activated"
    )
    assert pending == []
    assert requested == [
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"}),
        (
            "PUT",
            "/json/new?https%3A%2F%2Fwww.1688.com%2F",
            {"Host": f"127.0.0.1:{port}"},
        ),
    ]


@pytest.mark.parametrize(
    "created_target",
    [
        {"id": "TARGET", "type": "page", "url": "https://example.invalid/"},
        {"id": "TARGET", "type": "page", "url": "http://www.1688.com/"},
        {"id": "TARGET", "type": "page", "url": "https://detail.1688.com/"},
        {"id": "TARGET", "type": "page", "url": "https://login.1688.com/"},
        {"id": "TARGET", "type": "page", "url": "https://work.1688.com/"},
        {"id": "TARGET", "type": "page", "url": "https://www.1688.com/deep/path"},
        {"id": "TARGET", "type": "page", "url": "https://www.1688.com/?query=1"},
        {"id": "TARGET", "type": "page", "url": "https://www.1688.com/#fragment"},
        {
            "id": "TARGET",
            "type": "background_page",
            "url": INTERACTIVE_1688_LANDING_URL,
        },
        {
            "id": "malformed/id?token=secret",
            "type": "page",
            "url": INTERACTIVE_1688_LANDING_URL,
        },
    ],
    ids=[
        "wrong-host",
        "non-https",
        "detail-host",
        "login-host",
        "work-host",
        "deep-path",
        "query",
        "fragment",
        "non-page",
        "malformed-target-id",
    ],
)
def test_created_landing_target_validation_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    created_target: dict[str, str],
) -> None:
    port = 43117
    sleeps: list[float] = []
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[(200, []), (200, created_target)],
    )
    monkeypatch.setattr(chrome_module.time, "sleep", sleeps.append)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_validation_failed",
    ):
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert pending == []
    assert sleeps == []
    assert [method for method, _path, _headers in requested] == ["GET", "PUT"]
    assert all(
        headers == {"Host": f"127.0.0.1:{port}"}
        for _method, _path, headers in requested
    )


def test_landing_target_activation_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43117
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (
                200,
                [
                    {
                        "id": "EXISTING_1688",
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            ),
        ],
    )
    commands: list[str] = []

    class FailingCdpConnection:
        def __enter__(self):
            return self

        def __exit__(self, _type, _value, _traceback) -> None:
            return None

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            raise TimeoutError(f"activation timeout after {timeout}")

    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: FailingCdpConnection(),
    )

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ):
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert pending == []
    assert [method for method, _path, _headers in requested] == ["GET"]
    assert len(commands) == 1


def test_landing_readiness_retries_first_list_failure_then_reuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43117
    target_id = "EXISTING_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            TimeoutError("temporary list timeout"),
            (
                200,
                [
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            ),
            (200, b"Target activated"),
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(chrome_module.time, "sleep", sleeps.append)

    result = _ensure_test_landing_target(
        port,
        INTERACTIVE_1688_LANDING_URL,
    )

    assert result == "reused"
    assert result.operation == "activate"
    assert result.retry_count == 1
    assert sleeps == [chrome_module._LANDING_TARGET_RETRY_DELAY_SECONDS]
    assert pending == []
    assert requested == [
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"}),
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"}),
    ]


def test_landing_readiness_retries_multiple_list_failures_within_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43118
    target_id = "EXISTING_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            TimeoutError("temporary list timeout 1"),
            TimeoutError("temporary list timeout 2"),
            TimeoutError("temporary list timeout 3"),
            (
                200,
                [
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            ),
            (200, b"Target activated"),
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(chrome_module.time, "sleep", sleeps.append)

    result = _ensure_test_landing_target(
        port,
        INTERACTIVE_1688_LANDING_URL,
    )

    assert result == "reused"
    assert result.retry_count == 3
    assert sleeps == [chrome_module._LANDING_TARGET_RETRY_DELAY_SECONDS] * 3
    assert pending == []
    assert [path for _method, path, _headers in requested] == [
        "/json/list",
        "/json/list",
        "/json/list",
        "/json/list",
    ]


def test_landing_readiness_deadline_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = [0.0]
    attempts: list[tuple[int, str, str]] = []

    def request(port: int, method: str, path: str, **_kwargs: object) -> object:
        attempts.append((port, method, path))
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_request_failed"
        )

    def sleep(seconds: float) -> None:
        ticks[0] += seconds

    monkeypatch.setattr(chrome_module, "_devtools_json_request_sync", request)
    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(chrome_module.time, "sleep", sleep)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_READINESS_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_RETRY_DELAY_SECONDS", 0.25)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_MAX_RETRIES", 4)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(
            43117,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert captured.value.operation == "list"
    assert captured.value.retry_count == 4
    assert attempts == [(43117, "GET", "/json/list")] * 4


def test_landing_readiness_malformed_list_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43119
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[(200, b"not-json")],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(chrome_module.time, "sleep", sleeps.append)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_validation_failed",
    ) as captured:
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert captured.value.operation == "list"
    assert captured.value.retry_count == 0
    assert sleeps == []
    assert pending == []
    assert requested == [
        ("GET", "/json/list", {"Host": f"127.0.0.1:{port}"})
    ]


def test_create_timeout_recovers_through_empty_list_without_duplicate_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43120
    target_id = "CREATED_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (200, []),
            TimeoutError("ambiguous create timeout"),
            (200, []),
            (
                200,
                [
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            ),
            (200, b"Target activated"),
        ],
    )
    monkeypatch.setattr(chrome_module.time, "sleep", lambda _seconds: None)

    result = _ensure_test_landing_target(
        port,
        INTERACTIVE_1688_LANDING_URL,
    )

    assert result == "reused"
    assert result.retry_count == 2
    assert pending == []
    assert [method for method, _path, _headers in requested] == [
        "GET",
        "PUT",
        "GET",
        "GET",
    ]
    assert sum(method == "PUT" for method, _path, _headers in requested) == 1


def test_create_timeout_list_failure_recovers_without_second_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43122
    target_id = "CREATED_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (200, []),
            TimeoutError("ambiguous create timeout"),
            TimeoutError("temporary list timeout"),
            (
                200,
                [
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            ),
            (200, b"Target activated"),
        ],
    )
    monkeypatch.setattr(chrome_module.time, "sleep", lambda _seconds: None)

    result = _ensure_test_landing_target(
        port,
        INTERACTIVE_1688_LANDING_URL,
    )

    assert result == "reused"
    assert result.retry_count == 2
    assert pending == []
    assert [method for method, _path, _headers in requested] == [
        "GET",
        "PUT",
        "GET",
        "GET",
    ]
    assert sum(method == "PUT" for method, _path, _headers in requested) == 1


def test_create_timeout_empty_lists_fail_closed_without_second_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = [0.0]
    requests: list[tuple[int, str, str]] = []

    def request(port: int, method: str, path: str, **_kwargs: object) -> object:
        requests.append((port, method, path))
        if method == "PUT":
            raise ChromeProcessSessionError(
                "interactive_chrome_landing_target_request_failed"
            )
        assert (method, path) == ("GET", "/json/list")
        return []

    def sleep(seconds: float) -> None:
        ticks[0] += seconds

    monkeypatch.setattr(chrome_module, "_devtools_json_request_sync", request)
    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(chrome_module.time, "sleep", sleep)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_READINESS_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_RETRY_DELAY_SECONDS", 0.25)
    monkeypatch.setattr(chrome_module, "_LANDING_TARGET_MAX_RETRIES", 4)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(
            43117,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert captured.value.operation == "create"
    assert captured.value.retry_count == 4
    assert sum(method == "PUT" for _port, method, _path in requests) == 1
    assert all(
        (method, path) == ("GET", "/json/list")
        for _port, method, path in requests[2:]
    )


def test_cdp_activation_timeout_fails_closed_with_one_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43121
    target_id = "EXISTING_1688"
    canonical_target = {
        "id": target_id,
        "type": "page",
        "url": INTERACTIVE_1688_LANDING_URL,
    }
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (200, [canonical_target]),
        ],
    )
    commands: list[str] = []

    class TimeoutCdpConnection:
        def __enter__(self):
            return self

        def __exit__(self, _type, _value, _traceback) -> None:
            return None

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            raise TimeoutError(f"timeout={timeout}")

    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: TimeoutCdpConnection(),
    )

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(
            port,
            INTERACTIVE_1688_LANDING_URL,
        )

    assert captured.value.operation == "activate"
    assert pending == []
    assert [method for method, _path, _headers in requested] == ["GET"]
    assert all(method != "PUT" for method, _path, _headers in requested)
    assert len(commands) == 1


def test_browser_cdp_activation_uses_validated_endpoint_and_ignores_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43123
    target_id = "EXISTING_1688"
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[
            (
                200,
                [
                    {
                        "id": target_id,
                        "type": "page",
                        "url": INTERACTIVE_1688_LANDING_URL,
                    }
                ],
            )
        ],
    )
    commands: list[dict[str, object]] = []
    ownership_proofs: list[str] = []
    connection_urls: list[str] = []
    messages = [
        '{"method":"Target.targetCreated","params":{}}',
        '{"id":1,"result":{}}',
    ]

    class CdpConnection:
        def __enter__(self):
            return self

        def __exit__(self, _type, _value, _traceback) -> None:
            return None

        def send(self, message: str) -> None:
            commands.append(json.loads(message))

        def recv(self, *, timeout: float) -> str:
            assert timeout <= chrome_module._LANDING_TARGET_CDP_ACTIVATION_TIMEOUT_SECONDS
            return messages.pop(0)

    def connect(url: str, **kwargs):
        connection_urls.append(url)
        assert kwargs["proxy"] is None
        assert kwargs["open_timeout"] == chrome_module._LANDING_TARGET_CDP_ACTIVATION_TIMEOUT_SECONDS
        return CdpConnection()

    monkeypatch.setattr(chrome_module, "_browser_cdp_websocket_connect", connect)
    result = chrome_module._ensure_landing_target_sync(
        port,
        f"ws://127.0.0.1:{port}{_BROWSER_PATH}",
        INTERACTIVE_1688_LANDING_URL,
        lambda: ownership_proofs.append("proved"),
    )

    assert result == "reused"
    assert pending == []
    assert requested == [("GET", "/json/list", {"Host": f"127.0.0.1:{port}"})]
    assert connection_urls == [f"ws://127.0.0.1:{port}{_BROWSER_PATH}"]
    assert ownership_proofs == ["proved"]
    assert commands == [
        {
            "id": 1,
            "method": "Target.activateTarget",
            "params": {"targetId": target_id},
        }
    ]


def test_browser_cdp_activation_delayed_response_and_protocol_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43124
    target = {"id": "EXISTING_1688", "type": "page", "url": INTERACTIVE_1688_LANDING_URL}
    requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[(200, [target])],
    )
    ticks = [0.0]
    commands: list[str] = []

    class DelayedConnection:
        def __enter__(self):
            return self

        def __exit__(self, _type, _value, _traceback) -> None:
            return None

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            assert timeout == 15.0
            ticks[0] += 11.5
            return '{"id":1,"result":{}}'

    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: DelayedConnection(),
    )
    result = _ensure_test_landing_target(port, INTERACTIVE_1688_LANDING_URL)

    assert result.elapsed_bucket == "5_to_12s"
    assert len(commands) == 1
    assert pending == []
    assert [method for method, _path, _headers in requested] == ["GET"]

    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: type(
            "ProtocolConnection",
            (),
            {
                "__enter__": lambda self: self,
                "__exit__": lambda self, *_args: None,
                "send": lambda self, _message: None,
                "recv": lambda self, *, timeout: '{"id":1,"error":{}}',
            },
        )(),
    )
    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_protocol_error",
    ):
        chrome_module._activate_devtools_target_via_browser_cdp_sync(
            port,
            f"ws://127.0.0.1:{port}{_BROWSER_PATH}",
            "EXISTING_1688",
            deadline=ticks[0] + chrome_module._LANDING_TARGET_READINESS_TIMEOUT_SECONDS,
            cdp_ownership_prover=lambda: None,
        )


def test_unrelated_cdp_events_cannot_extend_activation_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43128
    target = {
        "id": "EXISTING_1688",
        "type": "page",
        "url": INTERACTIVE_1688_LANDING_URL,
    }
    _requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[(200, [target])],
    )
    ticks = [0.0]
    receive_timeouts: list[float] = []
    commands: list[str] = []
    close_timeouts: list[float] = []
    unrelated_event_times = [5.0, 10.0, 14.0]

    class Connection:
        close_timeout = -1.0

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            receive_timeouts.append(timeout)
            if unrelated_event_times:
                ticks[0] = unrelated_event_times.pop(0)
                return '{"method":"Target.targetCreated","params":{}}'
            assert timeout == 1.0
            ticks[0] += timeout
            raise TimeoutError("activation response timed out")

        def close(self) -> None:
            close_timeouts.append(self.close_timeout)

    def connect(_url: str, **kwargs: object) -> Connection:
        assert kwargs["open_timeout"] == 15.0
        assert kwargs["close_timeout"] == 20.0
        return Connection()

    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(chrome_module, "_browser_cdp_websocket_connect", connect)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(port, INTERACTIVE_1688_LANDING_URL)

    assert captured.value.operation == "activate"
    assert pending == []
    assert receive_timeouts == [15.0, 10.0, 5.0, 1.0]
    assert len(commands) == 1
    assert close_timeouts == [5.0]
    assert ticks[0] == 15.0


def test_late_cdp_activation_response_fails_before_overall_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43129
    target = {
        "id": "EXISTING_1688",
        "type": "page",
        "url": INTERACTIVE_1688_LANDING_URL,
    }
    _requested, pending = _install_fake_devtools_http(
        monkeypatch,
        port=port,
        responses=[(200, [target])],
    )
    ticks = [0.0]
    commands: list[str] = []
    close_timeouts: list[float] = []

    class Connection:
        close_timeout = -1.0

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            assert timeout == 15.0
            ticks[0] = 15.1
            return '{"id":1,"result":{}}'

        def close(self) -> None:
            close_timeouts.append(self.close_timeout)

    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: Connection(),
    )

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(port, INTERACTIVE_1688_LANDING_URL)

    assert captured.value.operation == "activate"
    assert pending == []
    assert len(commands) == 1
    assert close_timeouts == [pytest.approx(4.9)]


def test_mismatched_browser_websocket_is_rejected_before_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected = False

    def reject_connection(_url: str, **_kwargs):
        nonlocal connected
        connected = True
        raise AssertionError("mismatched endpoint must not connect")

    monkeypatch.setattr(chrome_module, "_browser_cdp_websocket_connect", reject_connection)
    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_version_websocket_mismatch",
    ):
        chrome_module._activate_devtools_target_via_browser_cdp_sync(
            43117,
            f"ws://127.0.0.1:43118{_BROWSER_PATH}",
            "EXISTING_1688",
            deadline=time.monotonic()
            + chrome_module._LANDING_TARGET_READINESS_TIMEOUT_SECONDS,
            cdp_ownership_prover=lambda: None,
        )
    assert connected is False


def test_landing_cdp_activation_uses_shared_deadline_and_bounds_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43125
    target_id = "EXISTING_1688"
    ticks = [0.0]
    open_timeouts: list[float] = []
    receive_timeouts: list[float] = []
    close_timeouts: list[float] = []

    def request(_port: int, method: str, path: str, **_kwargs: object) -> object:
        assert (method, path) == ("GET", "/json/list")
        ticks[0] += 8.0
        return [
            {
                "id": target_id,
                "type": "page",
                "url": INTERACTIVE_1688_LANDING_URL,
            }
        ]

    class Connection:
        close_timeout = -1.0

        def send(self, _message: str) -> None:
            return None

        def recv(self, *, timeout: float) -> str:
            receive_timeouts.append(timeout)
            return '{"id":1,"result":{}}'

        def close(self) -> None:
            close_timeouts.append(self.close_timeout)

    def connect(_url: str, **kwargs: object) -> Connection:
        open_timeouts.append(float(kwargs["open_timeout"]))
        assert kwargs["close_timeout"] == 12.0
        return Connection()

    monkeypatch.setattr(chrome_module, "_devtools_json_request_sync", request)
    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(chrome_module, "_browser_cdp_websocket_connect", connect)

    assert _ensure_test_landing_target(port, INTERACTIVE_1688_LANDING_URL) == "reused"
    assert open_timeouts == [12.0]
    assert receive_timeouts == [12.0]
    assert close_timeouts == [12.0]


def test_landing_cdp_activation_near_deadline_cannot_extend_total_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43126
    ticks = [0.0]
    open_timeouts: list[float] = []
    receive_timeouts: list[float] = []
    commands: list[str] = []

    def request(_port: int, method: str, path: str, **_kwargs: object) -> object:
        assert (method, path) == ("GET", "/json/list")
        ticks[0] += 19.75
        return [
            {
                "id": "EXISTING_1688",
                "type": "page",
                "url": INTERACTIVE_1688_LANDING_URL,
            }
        ]

    class Connection:
        close_timeout = -1.0

        def send(self, message: str) -> None:
            commands.append(message)

        def recv(self, *, timeout: float) -> str:
            receive_timeouts.append(timeout)
            ticks[0] += timeout
            return '{"id":1,"result":{}}'

        def close(self) -> None:
            assert self.close_timeout == 0.0

    def connect(_url: str, **kwargs: object) -> Connection:
        open_timeouts.append(float(kwargs["open_timeout"]))
        return Connection()

    monkeypatch.setattr(chrome_module, "_devtools_json_request_sync", request)
    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(chrome_module, "_browser_cdp_websocket_connect", connect)

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ) as captured:
        _ensure_test_landing_target(port, INTERACTIVE_1688_LANDING_URL)

    assert captured.value.operation == "activate"
    assert open_timeouts == [0.25]
    assert receive_timeouts == [0.25]
    assert len(commands) == 1
    assert ticks[0] == chrome_module._LANDING_TARGET_READINESS_TIMEOUT_SECONDS


def test_landing_http_operations_use_the_remaining_absolute_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = [19.75]
    monkeypatch.setattr(chrome_module.time, "monotonic", lambda: ticks[0])

    assert chrome_module._landing_target_http_timeout_seconds(20.0) == 0.25

    ticks[0] = 20.0
    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_request_failed",
    ):
        chrome_module._landing_target_http_timeout_seconds(20.0)


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff",
        "{\"id\":1",
        "[]",
        "{\"id\":1,\"result\":[]}",
    ],
    ids=["invalid_utf8", "malformed_json", "non_mapping", "invalid_result"],
)
def test_malformed_cdp_payloads_fail_closed_as_protocol_errors(
    monkeypatch: pytest.MonkeyPatch,
    payload: str | bytes,
) -> None:
    port = 43127

    class Connection:
        def send(self, _message: str) -> None:
            return None

        def recv(self, *, timeout: float) -> str | bytes:
            assert timeout > 0
            return payload

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        chrome_module,
        "_browser_cdp_websocket_connect",
        lambda _url, **_kwargs: Connection(),
    )

    with pytest.raises(
        ChromeProcessSessionError,
        match="interactive_chrome_landing_target_protocol_error",
    ):
        chrome_module._activate_devtools_target_via_browser_cdp_sync(
            port,
            f"ws://127.0.0.1:{port}{_BROWSER_PATH}",
            "EXISTING_1688",
            deadline=time.monotonic()
            + chrome_module._LANDING_TARGET_READINESS_TIMEOUT_SECONDS,
            cdp_ownership_prover=lambda: None,
        )


def test_landing_target_readiness_observability_is_categorical() -> None:
    ready = chrome_module._LandingTargetReadinessResult(
        "reused",
        operation="activate",
        retry_count=3,
    )
    failed = chrome_module._LandingTargetReadinessError(
        "interactive_chrome_landing_target_request_failed",
        operation="create",
        retry_count=4,
    )

    assert chrome_module._landing_target_ready_fields(ready) == {
        "transport": "browser_cdp",
        "operation": "activate",
        "result_category": "ready",
        "retry_count": "3",
        "target_result": "reused",
        "elapsed_bucket": "under_1s",
    }
    assert chrome_module._landing_target_failure_fields(failed) == {
        "transport": "devtools_http",
        "operation": "create",
        "result_category": "request_failed",
        "retry_count": "4",
    }


@pytest.mark.parametrize("port", [43117, 59342])
def test_fetch_json_version_sync_sends_exact_dynamic_host_header(
    monkeypatch: pytest.MonkeyPatch,
    port: int,
) -> None:
    requested: list[tuple[str, str, dict[str, str]]] = []

    class FakeResponse:
        status = 200

        def read(self, _maximum_bytes: int) -> bytes:
            return b'{"Browser": "Chrome"}'

    class FakeConnection:
        def __init__(self, host: str, seen_port: int, *, timeout: float) -> None:
            assert (host, seen_port, timeout) == ("127.0.0.1", port, 2.0)

        def request(
            self,
            method: str,
            path: str,
            *,
            headers: dict[str, str],
        ) -> None:
            requested.append((method, path, dict(headers)))

        def getresponse(self) -> FakeResponse:
            return FakeResponse()

        def close(self) -> None:
            return None

    monkeypatch.setattr(chrome_module.http.client, "HTTPConnection", FakeConnection)

    assert chrome_module._fetch_json_version_sync(port) == {"Browser": "Chrome"}
    assert requested == [
        ("GET", "/json/version", {"Host": f"127.0.0.1:{port}"})
    ]


def test_fetch_json_version_sync_cannot_hide_a_portless_host_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = 43117
    endpoint = SimpleNamespace(port=port, browser_path=_BROWSER_PATH)

    class FakeResponse:
        status = 200

        def __init__(self, host_header: str) -> None:
            self._host_header = host_header

        def read(self, _maximum_bytes: int) -> bytes:
            return (
                '{"webSocketDebuggerUrl": "ws://'
                f"{self._host_header}{_BROWSER_PATH}"
                '"}'
            ).encode("ascii")

    class FakeConnection:
        def __init__(self, _host: str, _port: int, *, timeout: float) -> None:
            assert timeout == 2.0
            self._host_header = ""

        def request(
            self,
            _method: str,
            _path: str,
            *,
            headers: dict[str, str],
        ) -> None:
            self._host_header = headers["Host"]

        def getresponse(self) -> FakeResponse:
            return FakeResponse(self._host_header)

        def close(self) -> None:
            return None

    monkeypatch.setattr(chrome_module.http.client, "HTTPConnection", FakeConnection)

    version = chrome_module._fetch_json_version_sync(port)
    assert version["webSocketDebuggerUrl"] == f"ws://127.0.0.1:{port}{_BROWSER_PATH}"
    assert (
        chrome_module._validated_version_websocket_url(version, endpoint)
        == version["webSocketDebuggerUrl"]
    )


def test_devtools_endpoint_wait_accepts_valid_file_after_legacy_20_second_window(
    commercial_identity,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "google-chrome"
    binary.write_bytes(b"fake")
    process = _FakeProcess(880)
    records: list[ChromeProcessRecord] = []
    ticks = [0.0]
    devtools_file = commercial_identity.user_data_dir / "DevToolsActivePort"

    def launch(command, _environment):
        records.extend(
            [
                _record(process.pid, 1, command),
                _record(process.pid + 1, process.pid, (str(binary), "--type=renderer")),
            ]
        )
        return process

    async def advance_time(seconds: float) -> None:
        ticks[0] += max(float(seconds), 0.001)
        if ticks[0] > 20.0 and not devtools_file.exists():
            devtools_file.write_text(
                f"43118\n{_BROWSER_PATH}\n",
                encoding="ascii",
            )

    browser = _FakeBrowser(records, graceful=True)
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        playwright_starter=lambda: _async_value(_FakePlaywright(browser, [])),
        listener_ownership_prover=lambda _port, _owned: True,
        json_version_fetcher=lambda port: _async_value(
            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{_BROWSER_PATH}"}
        ),
        landing_target_ensurer=lambda _port, _websocket, _url, _ownership: _async_value("reused"),
        sleep=advance_time,
        clock=lambda: ticks[0],
        startup_timeout_seconds=0.001,
        devtools_active_port_timeout_seconds=60.0,
        shutdown_wait_seconds=0.001,
    )

    async def scenario() -> None:
        session = await factory.open(
            commercial_identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
        )
        await factory.attach_controller(session)
        assert (await session.close()).cleanup_succeeded is True

    asyncio.run(scenario())

    assert 20.0 < ticks[0] < 60.0
    assert browser.close_calls == 1
    assert records == []


def test_linux_listener_proof_requires_matching_socket_inode_and_pid_start_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned = {
        OwnedChromeProcess(700, "root-start"),
        OwnedChromeProcess(701, "child-start"),
    }
    start_tokens = {700: "root-start", 701: "child-start"}
    socket_inodes = {700: {"8000"}, 701: {"43117"}}

    monkeypatch.setattr(chrome_module, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(
        chrome_module,
        "_linux_ipv4_loopback_listener_inodes",
        lambda port: {"43117"} if port == 43117 else set(),
    )
    monkeypatch.setattr(
        chrome_module,
        "_linux_process_start_token",
        lambda process_id: start_tokens.get(process_id),
    )
    monkeypatch.setattr(
        chrome_module,
        "_linux_process_socket_inodes",
        lambda process_id: socket_inodes.get(process_id, set()),
    )

    assert chrome_module._linux_loopback_listener_owned_by(43117, owned) is True
    start_tokens[701] = "reused-pid-start"
    assert chrome_module._linux_loopback_listener_owned_by(43117, owned) is False


def test_shutdown_escalates_only_against_recorded_owned_process_tree(
    commercial_identity,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "google-chrome-stable"
    binary.write_bytes(b"fake")
    process = _FakeProcess(800)
    endpoints: list[str] = []
    signaled: list[tuple[int, int]] = []
    records: list[ChromeProcessRecord] = []

    def launch(command, _environment):
        process.args = command
        records.extend(
            [
                _record(800, 1, command),
                _record(801, 800, (str(binary), "--type=renderer")),
                _record(999, 1, (str(binary), "--user-data-dir=/unrelated")),
            ]
        )
        (commercial_identity.user_data_dir / "DevToolsActivePort").write_text(
            f"43118\n{_BROWSER_PATH}\n",
            encoding="utf-8",
        )
        return process

    def signal_process(process_id: int, requested_signal: int) -> None:
        signaled.append((process_id, requested_signal))
        if process_id == 800 or requested_signal == PROCESS_KILL_SIGNAL:
            records[:] = [item for item in records if item.process_id != process_id]

    browser = _FakeBrowser(records, graceful=False)
    playwright = _FakePlaywright(browser, endpoints)
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        process_signaler=signal_process,
        playwright_starter=lambda: _async_value(playwright),
        listener_ownership_prover=lambda port, owned: port == 43118 and bool(owned),
        json_version_fetcher=lambda port: _async_value(
            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{_BROWSER_PATH}"}
        ),
        landing_target_ensurer=lambda _port, _websocket, _url, _ownership: _async_value("reused"),
        shutdown_wait_seconds=0.001,
    )

    async def scenario() -> None:
        session = await factory.open(
            commercial_identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
        )
        shutdown = await session.close()
        assert shutdown.cleanup_succeeded is True
        assert set(shutdown.terminated_process_ids) == {800, 801}
        assert shutdown.killed_process_ids == (801,)
        assert shutdown.remaining_owned_process_ids == ()

    asyncio.run(scenario())

    assert {process_id for process_id, _sig in signaled} == {800, 801}
    assert all(process_id != 999 for process_id, _sig in signaled)
    assert any(sig == PROCESS_TERMINATE_SIGNAL for _pid, sig in signaled)
    assert any(sig == PROCESS_KILL_SIGNAL for _pid, sig in signaled)
    assert any(item.process_id == 999 for item in records)


@pytest.mark.parametrize(
    ("failure_mode", "expected_reason"),
    [
        ("stale_file", "interactive_chrome_devtools_endpoint_timeout"),
        ("invalid_uuid", "interactive_chrome_devtools_endpoint_timeout"),
        ("listener_unowned", "interactive_chrome_listener_ownership_unproven"),
        ("version_uuid_mismatch", "interactive_chrome_version_websocket_mismatch"),
    ],
)
def test_cdp_attach_is_refused_until_file_listener_and_uuid_are_proven(
    commercial_identity,
    tmp_path: Path,
    failure_mode: str,
    expected_reason: str,
) -> None:
    binary = tmp_path / "google-chrome"
    binary.write_bytes(b"fake")
    process = _FakeProcess(900)
    records: list[ChromeProcessRecord] = []
    signaled: list[int] = []
    attach_calls: list[str] = []
    stale_file = commercial_identity.user_data_dir / "DevToolsActivePort"
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_text(f"44000\n{_BROWSER_PATH}\n", encoding="ascii")

    def launch(command, _environment):
        records.extend(
            [
                _record(900, 1, command),
                _record(901, 900, (str(binary), "--type=renderer")),
            ]
        )
        if failure_mode != "stale_file":
            browser_path = (
                "/devtools/browser/not-a-browser-uuid"
                if failure_mode == "invalid_uuid"
                else _BROWSER_PATH
            )
            stale_file.write_text(f"44001\n{browser_path}\n", encoding="ascii")
        return process

    def signal_process(process_id: int, _requested_signal: int) -> None:
        signaled.append(process_id)
        records[:] = [item for item in records if item.process_id != process_id]

    class NeverAttach:
        async def connect_over_cdp(
            self,
            endpoint: str,
            *,
            timeout: float | None = None,
        ):
            assert timeout == chrome_module._PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS
            attach_calls.append(endpoint)
            raise AssertionError("ambiguous endpoint must not be attached")

    playwright = type(
        "Playwright",
        (),
        {
            "chromium": NeverAttach(),
            "stop": lambda self: _async_value(None),
        },
    )()
    different_uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        process_signaler=signal_process,
        playwright_starter=lambda: _async_value(playwright),
        listener_ownership_prover=(
            (lambda _port, _owned: False)
            if failure_mode == "listener_unowned"
            else (lambda _port, _owned: True)
        ),
        json_version_fetcher=lambda port: _async_value(
            {
                "webSocketDebuggerUrl": (
                    f"ws://127.0.0.1:{port}/devtools/browser/{different_uuid}"
                    if failure_mode == "version_uuid_mismatch"
                    else f"ws://127.0.0.1:{port}{_BROWSER_PATH}"
                )
            }
        ),
        landing_target_ensurer=lambda _port, _websocket, _url, _ownership: _async_value("reused"),
        sleep=lambda _seconds: _async_value(None),
        startup_timeout_seconds=0.001,
        devtools_active_port_timeout_seconds=0.001,
        shutdown_wait_seconds=0.001,
    )

    async def scenario() -> None:
        with pytest.raises(ChromeProcessSessionError, match=expected_reason):
            await factory.open(
                commercial_identity,
                display=":99",
                landing_url=INTERACTIVE_1688_LANDING_URL,
            )

    asyncio.run(scenario())
    assert attach_calls == []
    assert set(signaled) == {900, 901}
    assert records == []


def test_failed_cdp_attach_cleans_the_proven_owned_tree(
    commercial_identity,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "google-chrome"
    binary.write_bytes(b"fake")
    process = _FakeProcess(920)
    records: list[ChromeProcessRecord] = []
    signaled: list[int] = []

    def launch(command, _environment):
        records.extend(
            [
                _record(920, 1, command),
                _record(921, 920, (str(binary), "--type=renderer")),
            ]
        )
        (commercial_identity.user_data_dir / "DevToolsActivePort").write_text(
            f"44002\n{_BROWSER_PATH}\n",
            encoding="ascii",
        )
        return process

    def signal_process(process_id: int, _requested_signal: int) -> None:
        signaled.append(process_id)
        records[:] = [item for item in records if item.process_id != process_id]

    class FailingChromium:
        async def connect_over_cdp(
            self,
            _endpoint: str,
            *,
            timeout: float | None = None,
        ):
            assert timeout == chrome_module._PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS
            raise RuntimeError("synthetic attach failure")

    playwright = type(
        "Playwright",
        (),
        {
            "chromium": FailingChromium(),
            "stop": lambda self: _async_value(None),
        },
    )()
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        process_signaler=signal_process,
        playwright_starter=lambda: _async_value(playwright),
        listener_ownership_prover=lambda _port, _owned: True,
        json_version_fetcher=lambda port: _async_value(
            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{_BROWSER_PATH}"}
        ),
        landing_target_ensurer=lambda _port, _websocket, _url, _ownership: _async_value("reused"),
        sleep=lambda _seconds: _async_value(None),
        shutdown_wait_seconds=0.001,
    )

    async def scenario() -> None:
        session = await factory.open(
            commercial_identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
        )
        try:
            with pytest.raises(RuntimeError, match="synthetic attach failure"):
                await factory.attach_controller(session)
        finally:
            await session.close()

    asyncio.run(scenario())
    assert set(signaled) == {920, 921}
    assert records == []


def test_failure_before_chrome_resolution_is_bounded_and_categorical(
    commercial_identity,
    tmp_path: Path,
) -> None:
    observed: list[tuple[str, dict[str, str]]] = []
    invalid_identity = replace(commercial_identity, commercial=False)
    factory = ChromeProcessSessionFactory(chrome_binary=tmp_path / "not-used")

    async def scenario() -> None:
        with pytest.raises(
            ChromeProcessSessionError,
            match="interactive_chrome_profile_identity_invalid",
        ):
            await factory.open(
                invalid_identity,
                display=":99",
                landing_url=INTERACTIVE_1688_LANDING_URL,
                observability_logger=lambda event, fields: observed.append(
                    (event, dict(fields))
                ),
            )

    asyncio.run(scenario())
    assert observed == [
        ("raw_chrome_start_begin", {}),
        (
            "raw_chrome_start_failed",
            {
                "stage": "chrome_binary",
                "exception_type": "ChromeProcessSessionError",
                "sanitized_reason": "interactive_chrome_profile_identity_invalid",
                "cleanup_result": "not_required",
            },
        ),
    ]


@pytest.mark.parametrize(
    (
        "failure_mode",
        "expected_stage",
        "expected_type",
        "expected_reason",
        "expected_cleanup",
    ),
    [
        (
            "subprocess_launch",
            "subprocess_launch",
            "OSError",
            "raw_chrome_process_launch_failure",
            "not_required",
        ),
        (
            "devtools_timeout",
            "devtools_active_port",
            "ChromeProcessSessionError",
            "interactive_chrome_devtools_endpoint_timeout",
            "cleanup_succeeded",
        ),
        (
            "socket_ownership",
            "socket_ownership",
            "ChromeProcessSessionError",
            "interactive_chrome_listener_ownership_unproven",
            "cleanup_succeeded",
        ),
        (
            "version_mismatch",
            "devtools_version",
            "ChromeProcessSessionError",
            "interactive_chrome_version_websocket_mismatch",
            "cleanup_succeeded",
        ),
        (
            "landing_target",
            "landing_target",
            "ChromeProcessSessionError",
            "interactive_chrome_landing_target_request_failed",
            "cleanup_succeeded",
        ),
        (
            "landing_target_validation",
            "landing_target",
            "ChromeProcessSessionError",
            "interactive_chrome_landing_target_validation_failed",
            "cleanup_succeeded",
        ),
        (
            "landing_target_deadline",
            "landing_target",
            "_LandingTargetReadinessError",
            "interactive_chrome_landing_target_request_failed",
            "cleanup_succeeded",
        ),
        (
            "playwright_start",
            "playwright_start",
            "RuntimeError",
            "raw_chrome_playwright_start_failure",
            "owner_cleanup_pending",
        ),
        (
            "cdp_attach",
            "cdp_attach",
            "RuntimeError",
            "raw_chrome_cdp_attach_failure",
            "owner_cleanup_pending",
        ),
        (
            "cdp_context",
            "cdp_context",
            "ChromeProcessSessionError",
            "interactive_chrome_cdp_context_unavailable",
            "owner_cleanup_pending",
        ),
        (
            "controlled_page",
            "controlled_page",
            "RuntimeError",
            "raw_chrome_controlled_page_failure",
            "owner_cleanup_pending",
        ),
    ],
)
def test_raw_chrome_failure_stages_are_specific_and_sanitized(
    commercial_identity,
    tmp_path: Path,
    failure_mode: str,
    expected_stage: str,
    expected_type: str,
    expected_reason: str,
    expected_cleanup: str,
) -> None:
    observed, _raised, sensitive_values = _run_observed_startup_failure(
        commercial_identity,
        tmp_path,
        failure_mode=failure_mode,
    )

    failures = [item for item in observed if item[0] == "raw_chrome_start_failed"]
    expected_fields = {
        "stage": expected_stage,
        "exception_type": expected_type,
        "sanitized_reason": expected_reason,
        "cleanup_result": expected_cleanup,
    }
    if failure_mode == "devtools_timeout":
        expected_fields.update(
            process_state="alive",
            devtools_file_state="absent_or_unreadable",
        )
    assert failures == [
        (
            "raw_chrome_start_failed",
            expected_fields,
        )
    ]
    events = [
        event
        for event, _fields in observed
        if event != "root_popen_reap_finished"
    ]
    if failure_mode == "playwright_start":
        assert events[-2:] == [
            "playwright_start_begin",
            "raw_chrome_start_failed",
        ]
        assert "playwright_start_success" not in events
        assert "cdp_attach_begin" not in events
    elif failure_mode == "cdp_attach":
        assert events[-4:] == [
            "playwright_start_begin",
            "playwright_start_success",
            "cdp_attach_begin",
            "raw_chrome_start_failed",
        ]
        assert "cdp_attach_success" not in events
    elif failure_mode == "cdp_context":
        assert events[-2:] == ["cdp_attach_success", "raw_chrome_start_failed"]
    elif failure_mode in {
        "landing_target",
        "landing_target_validation",
        "landing_target_deadline",
    }:
        assert [
            item
            for item in observed
            if item[0] == "raw_chrome_landing_target_failed"
        ] == [
            (
                "raw_chrome_landing_target_failed",
                {
                    "transport": "devtools_http",
                    "operation": "list",
                    "result_category": (
                        "validation_failed"
                        if failure_mode == "landing_target_validation"
                        else "request_failed"
                    ),
                    "retry_count": (
                        str(chrome_module._LANDING_TARGET_MAX_RETRIES)
                        if failure_mode == "landing_target_deadline"
                        else "0"
                    ),
                },
            )
        ]
        assert "raw_chrome_owned_ready" not in events
        assert "playwright_start_begin" not in events
    if failure_mode != "subprocess_launch":
        assert any(
            event == "root_popen_reap_finished"
            and fields["result_category"] in {"reaped", "already_reaped"}
            for event, fields in observed
        )
    payload = repr(observed)
    assert all(sensitive not in payload for sensitive in sensitive_values)


@pytest.mark.parametrize(
    ("failure_mode", "expected_process_state", "expected_file_state"),
    [
        ("devtools_timeout", "alive", "absent_or_unreadable"),
        ("devtools_stale", "alive", "stale"),
        ("devtools_changed_invalid", "alive", "changed_invalid"),
        ("devtools_final_exit", "exited", "absent_or_unreadable"),
        ("devtools_unknown_process", "unknown", "absent_or_unreadable"),
    ],
)
def test_devtools_timeout_evidence_is_bounded_and_captured_before_cleanup(
    commercial_identity,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    expected_process_state: str,
    expected_file_state: str,
) -> None:
    observed, _raised, sensitive_values = _run_observed_startup_failure(
        commercial_identity,
        tmp_path,
        failure_mode=failure_mode,
        monkeypatch=monkeypatch,
    )

    assert [item for item in observed if item[0] == "raw_chrome_start_failed"] == [
        (
            "raw_chrome_start_failed",
            {
                "stage": "devtools_active_port",
                "exception_type": "ChromeProcessSessionError",
                "sanitized_reason": "interactive_chrome_devtools_endpoint_timeout",
                "cleanup_result": "cleanup_succeeded",
                "process_state": expected_process_state,
                "devtools_file_state": expected_file_state,
            },
        )
    ]
    payload = repr(observed)
    assert all(sensitive not in payload for sensitive in sensitive_values)


def test_cleanup_failure_cannot_overwrite_captured_devtools_timeout_evidence(
    commercial_identity,
    tmp_path: Path,
) -> None:
    observed, raised, sensitive_values = _run_observed_startup_failure(
        commercial_identity,
        tmp_path,
        failure_mode="devtools_changed_invalid",
        cleanup_failure=True,
    )

    assert str(raised) == sensitive_values[-1]
    assert [item for item in observed if item[0] == "raw_chrome_start_failed"] == [
        (
            "raw_chrome_start_failed",
            {
                "stage": "devtools_active_port",
                "exception_type": "ChromeProcessSessionError",
                "sanitized_reason": "interactive_chrome_devtools_endpoint_timeout",
                "cleanup_result": "cleanup_failed",
                "process_state": "alive",
                "devtools_file_state": "changed_invalid",
            },
        )
    ]
    payload = repr(observed)
    assert all(sensitive not in payload for sensitive in sensitive_values)


def test_deferred_controller_failure_reports_owner_cleanup_pending(
    commercial_identity,
    tmp_path: Path,
) -> None:
    observed, raised, sensitive_values = _run_observed_startup_failure(
        commercial_identity,
        tmp_path,
        failure_mode="cdp_attach",
    )

    assert isinstance(raised, RuntimeError)
    assert [item for item in observed if item[0] == "raw_chrome_start_failed"] == [
        (
            "raw_chrome_start_failed",
            {
                "stage": "cdp_attach",
                "exception_type": "RuntimeError",
                "sanitized_reason": "raw_chrome_cdp_attach_failure",
                "cleanup_result": "owner_cleanup_pending",
            },
        )
    ]
    payload = repr(observed)
    assert all(sensitive not in payload for sensitive in sensitive_values)


def _run_observed_startup_failure(
    identity,
    tmp_path: Path,
    *,
    failure_mode: str,
    cleanup_failure: bool = False,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> tuple[
    list[tuple[str, dict[str, str]]],
    BaseException,
    tuple[str, ...],
]:
    binary = tmp_path / f"google-chrome-{failure_mode}"
    binary.write_bytes(b"fake")
    process = _FakeProcess(9753)
    records: list[ChromeProcessRecord] = []
    observed: list[tuple[str, dict[str, str]]] = []
    port = 45555
    raw_url = "https://private.example.invalid/path?account=123&token=secret"
    startup_secret = (
        f"auth_token=top-secret telegram=42 profile={identity.user_data_dir} "
        f"pid={process.pid} port={port} uuid={_BROWSER_UUID} url={raw_url}"
    )
    cleanup_secret = f"cleanup leaked {startup_secret}"
    ticks = [0.0]

    if failure_mode == "devtools_stale":
        identity.user_data_dir.mkdir(parents=True, exist_ok=True)
        devtools_file = identity.user_data_dir / "DevToolsActivePort"
        devtools_file.write_text(
            f"{port}\n{_BROWSER_PATH}\n",
            encoding="ascii",
        )
        stale_snapshot = chrome_module._snapshot_devtools_active_port(devtools_file)
        assert stale_snapshot is not None
        assert monkeypatch is not None
        real_snapshotter = chrome_module._snapshot_devtools_active_port

        def preserve_prelaunch_snapshot(path: Path):
            current = real_snapshotter(path)
            if Path(path) == devtools_file and current is not None:
                return stale_snapshot
            return current

        monkeypatch.setattr(
            chrome_module,
            "_snapshot_devtools_active_port",
            preserve_prelaunch_snapshot,
        )

    async def no_delay(seconds: float) -> None:
        ticks[0] += max(float(seconds), 0.001)
        if failure_mode == "devtools_final_exit":
            process.returncode = 0

    original_poll = process.poll

    def poll_process():
        if failure_mode == "devtools_unknown_process" and ticks[0] >= 0.001:
            raise OSError(startup_secret)
        return original_poll()

    process.poll = poll_process

    def launch(command, _environment):
        if failure_mode == "subprocess_launch":
            raise OSError(startup_secret)
        records.extend(
            [
                _record(process.pid, 1, command),
                _record(process.pid + 1, process.pid, (str(binary), "--type=renderer")),
            ]
        )
        devtools_file = identity.user_data_dir / "DevToolsActivePort"
        if failure_mode == "devtools_changed_invalid":
            devtools_file.write_text(
                f"{port}\ninvalid-{_BROWSER_UUID}-{startup_secret}\n",
                encoding="ascii",
            )
        elif failure_mode not in {
            "devtools_timeout",
            "devtools_final_exit",
            "devtools_unknown_process",
        }:
            devtools_file.write_text(
                f"{port}\n{_BROWSER_PATH}\n",
                encoding="ascii",
            )
        return process

    def signal_process(process_id: int, _requested_signal: int) -> None:
        records[:] = [item for item in records if item.process_id != process_id]

    browser = _FakeBrowser(records, graceful=True)
    if failure_mode == "cdp_context":
        browser.contexts = []
    if failure_mode == "controlled_page":

        async def fail_goto(_url: str, **_kwargs) -> None:
            raise RuntimeError(startup_secret)

        browser.context.controlled_page.goto = fail_goto

    class FailableChromium:
        async def connect_over_cdp(
            self,
            _endpoint: str,
            *,
            timeout: float | None = None,
        ):
            assert timeout == chrome_module._PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS
            if failure_mode == "cdp_attach":
                raise RuntimeError(startup_secret)
            return browser

    class FailablePlaywright:
        chromium = FailableChromium()

        async def stop(self) -> None:
            return None

    async def start_playwright():
        if failure_mode == "playwright_start":
            raise RuntimeError(startup_secret)
        return FailablePlaywright()

    async def ensure_landing_target(
        _port: int,
        _websocket: str,
        _url: str,
        _ownership_prover,
    ) -> str:
        if failure_mode == "landing_target":
            raise ChromeProcessSessionError(
                "interactive_chrome_landing_target_request_failed"
            )
        if failure_mode == "landing_target_validation":
            raise ChromeProcessSessionError(
                "interactive_chrome_landing_target_validation_failed"
            )
        if failure_mode == "landing_target_deadline":
            raise chrome_module._LandingTargetReadinessError(
                "interactive_chrome_landing_target_request_failed",
                operation="list",
                retry_count=chrome_module._LANDING_TARGET_MAX_RETRIES,
            )
        return "reused"

    different_uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        process_signaler=signal_process,
        playwright_starter=start_playwright,
        listener_ownership_prover=lambda _port, _owned: (
            failure_mode != "socket_ownership"
        ),
        json_version_fetcher=lambda seen_port: _async_value(
            {
                "webSocketDebuggerUrl": (
                    f"ws://127.0.0.1:{seen_port}/devtools/browser/{different_uuid}"
                    if failure_mode == "version_mismatch"
                    else f"ws://127.0.0.1:{seen_port}{_BROWSER_PATH}"
                )
            }
        ),
        landing_target_ensurer=ensure_landing_target,
        sleep=no_delay,
        clock=lambda: ticks[0],
        startup_timeout_seconds=0.001,
        devtools_active_port_timeout_seconds=0.001,
        shutdown_wait_seconds=0.001,
    )
    if cleanup_failure:

        async def fail_cleanup(**_kwargs):
            raise OSError(cleanup_secret)

        factory._cleanup_failed_open = fail_cleanup

    async def scenario() -> None:
        session = await factory.open(
            identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
            observability_logger=lambda event, fields: observed.append(
                (event, dict(fields))
            ),
        )
        if failure_mode in {
            "playwright_start",
            "cdp_attach",
            "cdp_context",
            "controlled_page",
        }:
            try:
                await factory.attach_controller(
                    session,
                    observability_logger=lambda event, fields: observed.append(
                        (event, dict(fields))
                    ),
                )
            finally:
                await session.close()

    with pytest.raises(BaseException) as captured:
        asyncio.run(scenario())
    return (
        observed,
        captured.value,
        (
            "top-secret",
            "42",
            str(identity.user_data_dir),
            str(process.pid),
            str(port),
            _BROWSER_UUID,
            raw_url,
            cleanup_secret,
        ),
    )


def test_repeated_cancellation_waits_for_owned_cleanup_before_propagating(
    commercial_identity,
    tmp_path: Path,
) -> None:
    binary = tmp_path / "google-chrome"
    binary.write_bytes(b"fake")
    process = _FakeProcess(940)
    records: list[ChromeProcessRecord] = []
    close_started = asyncio.Event()
    allow_close = asyncio.Event()

    def launch(command, _environment):
        records.append(_record(940, 1, command))
        (commercial_identity.user_data_dir / "DevToolsActivePort").write_text(
            f"44003\n{_BROWSER_PATH}\n",
            encoding="ascii",
        )
        return process

    class BlockingBrowser(_FakeBrowser):
        async def close(self) -> None:
            self.close_calls += 1
            close_started.set()
            await allow_close.wait()
            records.clear()

    browser = BlockingBrowser(records, graceful=True)
    playwright = _FakePlaywright(browser, [])
    factory = ChromeProcessSessionFactory(
        chrome_binary=binary,
        process_launcher=launch,
        process_snapshotter=lambda: tuple(records),
        playwright_starter=lambda: _async_value(playwright),
        listener_ownership_prover=lambda _port, _owned: True,
        json_version_fetcher=lambda port: _async_value(
            {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{_BROWSER_PATH}"}
        ),
        landing_target_ensurer=lambda _port, _websocket, _url, _ownership: _async_value("reused"),
        shutdown_wait_seconds=1.0,
    )

    async def scenario() -> None:
        session = await factory.open(
            commercial_identity,
            display=":99",
            landing_url=INTERACTIVE_1688_LANDING_URL,
        )
        await factory.attach_controller(session)
        closing = asyncio.create_task(session.close())
        await close_started.wait()
        closing.cancel()
        closing.cancel()
        await asyncio.sleep(0)
        assert records
        allow_close.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert records == []
        assert process.wait_calls == 1
        shutdown = await session.close()
        assert shutdown.cleanup_succeeded is True
        assert shutdown.root_process_reaped is True

    asyncio.run(scenario())


def test_commands_keep_two_telegram_users_on_isolated_canonical_profiles(
    commercial_identity,
) -> None:
    other = resolve_browser_profile_identity(43)
    first = build_interactive_chrome_command("/usr/bin/google-chrome", commercial_identity)
    second = build_interactive_chrome_command("/usr/bin/google-chrome", other)

    assert first[-1] == second[-1] == INTERACTIVE_1688_LANDING_URL
    assert "--profile-directory=Default" in first
    assert "--profile-directory=Default" in second
    assert f"--user-data-dir={commercial_identity.user_data_dir}" in first
    assert f"--user-data-dir={other.user_data_dir}" in second
    assert commercial_identity.user_data_dir != other.user_data_dir


def test_playwright_page_observation_reuses_existing_challenge_categories() -> None:
    diagnostics: dict[str, object] = {}

    class Body:
        async def count(self):
            return 1

        async def inner_text(self, **kwargs):
            assert kwargs == {"timeout": 2_000}
            return "manual challenge"

        async def is_visible(self):
            return True

    class Page:
        url = "https://www.1688.com/"

        async def title(self):
            return "1688"

        def locator(self, selector: str):
            assert selector == "body"
            return Body()

        async def evaluate(self, script: str, argument=None):
            if script == "() => document.readyState":
                return "complete"
            assert argument is not None
            assert any(category == "captcha" for category, _selectors in argument[0])
            return {"categories": ["captcha"], "evidence": []}

    evidence = asyncio.run(
        inspect_playwright_auth_evidence(
            Page(),
            diagnostics_observer=diagnostics.update,
        )
    )

    assert evidence.current_url == INTERACTIVE_1688_LANDING_URL
    assert evidence.page_title == "1688"
    assert evidence.body_text == "manual challenge"
    assert evidence.challenge_categories == ("captcha",)
    assert diagnostics == {
        "document_ready_state": "complete",
        "top_level_body_available": True,
        "visible_content_category": "body_visible_nonempty",
    }


def test_start_playwright_uses_normal_uninstrumented_starter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import playwright.async_api as playwright_async_api

    sentinel = object()
    calls: list[str] = []

    class NormalManager:
        async def start(self):
            calls.append("normal_start")
            return sentinel

    monkeypatch.setattr(
        playwright_async_api,
        "async_playwright",
        lambda: NormalManager(),
    )

    assert asyncio.run(chrome_module._start_playwright()) is sentinel
    assert calls == ["normal_start"]


def test_start_playwright_concurrently_starts_and_stops_without_chrome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from playwright._impl import _transport as transport_module

    original_get_driver_env = transport_module.get_driver_env
    parent_environment = dict(os.environ)

    async def scenario() -> None:
        first, second = await asyncio.gather(
            chrome_module._start_playwright(),
            chrome_module._start_playwright(),
        )
        try:
            assert transport_module.get_driver_env is original_get_driver_env
            assert dict(os.environ) == parent_environment
        finally:
            await asyncio.gather(first.stop(), second.stop())

    asyncio.run(scenario())
    assert transport_module.get_driver_env is original_get_driver_env
    assert dict(os.environ) == parent_environment


async def _async_value(value):
    return value
