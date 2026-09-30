from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.uc_connect_service as connect_module
from app.browser.chrome_process_session import INTERACTIVE_1688_LANDING_URL
from app.browser.profile_identity import resolve_browser_profile_identity
from app.services.production_1688_auth_service import (
    ProductionAuthEvidence,
    ProductionAuthVerificationResult,
)
from app.services.uc_connect_service import InteractiveChromeConnectOwner


@pytest.fixture
def commercial_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")
    monkeypatch.setenv(
        "SUPPLIER_1688_PROFILE_ROOT",
        str(tmp_path / "browser_profiles_commercial"),
    )
    return resolve_browser_profile_identity(42)


class _RecordingLease:
    def __init__(self, events: list[str], name: str, *, acquired: bool = True) -> None:
        self.acquired = acquired
        self._events = events
        self._name = name
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._events.append(f"{self._name}_released")


class _FailingReleaseLease(_RecordingLease):
    def __init__(self, events: list[str], name: str, error: BaseException) -> None:
        super().__init__(events, name)
        self._error = error

    def release(self) -> None:
        raise self._error


class _FakePage:
    def __init__(self, events: list[str]) -> None:
        self.events = events

class _FakeShutdownResult:
    def __init__(self, diagnostics: dict[str, object] | None) -> None:
        self._diagnostics = dict(
            diagnostics
            or {
                "driver_quit_succeeded": True,
                "exact_profile_processes_after_graceful_quit": 0,
                "cleanup_result_category": "graceful_cleanup",
            }
        )
        self.remaining_owned_process_ids = tuple(
            self._diagnostics.get("remaining_owned_process_ids") or ()
        )
        self.root_process_reaped = bool(
            self._diagnostics.get("root_popen_reaped", True)
        )
        self.cleanup_succeeded = (
            not self.remaining_owned_process_ids and self.root_process_reaped
        )

    def as_diagnostics(self) -> dict[str, object]:
        return dict(self._diagnostics)


class _FakeSession:
    def __init__(
        self,
        identity,
        events: list[str],
        cleanup_diagnostics: dict[str, object] | None,
    ) -> None:
        self.identity = identity
        self.page = _FakePage(events)
        self._events = events
        self._cleanup_diagnostics = cleanup_diagnostics

    async def screenshot(self) -> bytes:
        self._events.append("screenshot_captured")
        return b"synthetic-png"

    async def close(self) -> _FakeShutdownResult:
        self._events.append("manual_browser_closed")
        return _FakeShutdownResult(self._cleanup_diagnostics)


class _FakeFactory:
    def __init__(
        self,
        events: list[str],
        *,
        startup_error: bool = False,
        cleanup_diagnostics: dict[str, object] | None = None,
    ) -> None:
        self.events = events
        self.startup_error = startup_error
        self.cleanup_diagnostics = cleanup_diagnostics

    async def open(self, identity, *, display: str, landing_url: str):
        assert display == ":99"
        assert landing_url == INTERACTIVE_1688_LANDING_URL
        self.events.append("manual_open_raw_chrome")
        self.events.append("homepage_in_launch_command")
        if self.startup_error:
            raise RuntimeError("synthetic startup failure")
        return _FakeSession(identity, self.events, self.cleanup_diagnostics)


class _FakeVerifier:
    def __init__(self, events: list[str], result: ProductionAuthVerificationResult) -> None:
        self.events = events
        self.result = result

    async def verify(self, **kwargs):
        assert kwargs["telegram_user_id"] == self.result.identity.telegram_user_id
        assert kwargs["headless"] is True
        assert kwargs["wait_seconds"] == 0
        self.events.append("fresh_verifier_started")
        return self.result


def _verification(identity, status: str, reason: str) -> ProductionAuthVerificationResult:
    return ProductionAuthVerificationResult(
        identity=identity,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        evidence_category=(
            "strong_buyer_workspace"
            if status == "connected"
            else "definitive_login_challenge"
            if status == "reauth_required"
            else "infrastructure_failure"
        ),
    )


def _release_test_quarantine(identity) -> None:
    key = str(identity.user_data_dir.expanduser().resolve(strict=False))
    retained = connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS.pop(key, None)
    if retained is None:
        return
    if retained.profile_lease is not None:
        retained.profile_lease.release()
    retained.display_lease.release()


def _run_owner(
    monkeypatch: pytest.MonkeyPatch,
    identity,
    *,
    fresh_result: ProductionAuthVerificationResult,
    warm_evidence: list[ProductionAuthEvidence] | None = None,
    startup_error: bool = False,
    profile_acquired: bool = True,
    should_continue: bool = True,
    clock: datetime | None = None,
    process_id_results: list[tuple[int, ...]] | None = None,
    process_check_error: bool = False,
    graceful_close_wait_seconds: float = 0,
    inspect_error: bool = False,
    clock_values: list[datetime] | None = None,
    access_enable_error: bool = False,
    access_disable_failures: int = 0,
    cleanup_diagnostics: dict[str, object] | None = None,
    observability_events: list[tuple[str, dict[str, object]]] | None = None,
    observability_logger=None,
    session_factory=None,
    profile_release_error: BaseException | None = None,
    display_release_error: BaseException | None = None,
):
    events: list[str] = []
    observations = []
    evidence = list(
        warm_evidence
        or [
            ProductionAuthEvidence(
                current_url="https://work.1688.com/home",
                page_title="1688-买家工作台",
                body_text="买家工作台 我的1688 我的订单",
            )
        ]
    )

    async def inspect(_page, **_kwargs):
        events.append("warm_inspected")
        if inspect_error:
            raise RuntimeError("synthetic observation failure")
        return evidence.pop(0)

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def acquire_display(**kwargs):
        assert kwargs == {"display": ":99", "wait_seconds": 0}
        events.append("display_acquired")
        if display_release_error is not None:
            return _FailingReleaseLease(
                events,
                "display",
                display_release_error,
            )
        return _RecordingLease(events, "display")

    async def acquire_profile(**kwargs):
        assert kwargs == {"telegram_user_id": 42, "wait_seconds": 0}
        events.append("profile_acquired")
        if profile_release_error is not None:
            return _FailingReleaseLease(
                events,
                "profile",
                profile_release_error,
            )
        return _RecordingLease(events, "profile", acquired=profile_acquired)

    async def cleanup(profile_dir: str):
        assert Path(profile_dir).resolve(strict=False) == identity.user_data_dir
        events.append("profile_cleanup")

    async def process_ids(user_id: int):
        assert user_id == 42
        events.append("profile_process_check")
        if process_check_error:
            raise RuntimeError("synthetic process diagnostic failure")
        if process_id_results:
            return process_id_results.pop(0)
        return ()

    async def observe(value):
        observations.append(value)
        events.append(f"observed={value.verification.reason}")

    async def set_interactive_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available and access_enable_error:
            raise RuntimeError("synthetic access authorization failure")
        if not available and events.count("interactive_access=false") <= access_disable_failures:
            raise RuntimeError("synthetic viewer drain failure")

    async def current():
        return should_continue

    async def no_delay(_seconds: float):
        return None

    now = clock or datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc)
    times = list(clock_values or [now])

    def current_time() -> datetime:
        if len(times) > 1:
            return times.pop(0)
        return times[0]

    owner = InteractiveChromeConnectOwner(
        session_factory=(
            session_factory
            or _FakeFactory(
                events,
                startup_error=startup_error,
                cleanup_diagnostics=cleanup_diagnostics,
            )
        ),
        verifier=_FakeVerifier(events, fresh_result),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
        sleep=no_delay,
        clock=current_time,
    )

    async def scenario():
        return await owner.run(
            telegram_user_id=42,
            expires_at=now + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            cleanup_profile=cleanup,
            profile_process_ids=process_ids,
            observe=observe,
            set_interactive_access=set_interactive_access,
            should_continue=current,
            poll_interval_seconds=0.05,
            display=":99",
            display_wait_seconds=0,
            graceful_close_wait_seconds=graceful_close_wait_seconds,
            observability_logger=(
                observability_logger
                or (
                    lambda event, fields: observability_events.append((event, fields))
                )
                if observability_events is not None
                else observability_logger
            ),
        )

    return asyncio.run(scenario()), events, observations


def test_owner_publishes_attached_page_and_clears_it_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []
    published: list[object | None] = []
    observability_events: list[tuple[str, dict[str, object]]] = []
    controlled_page = _FakePage(events)

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

    session = RawSession()

    class Factory:
        open_calls = 0
        attach_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            self.open_calls += 1
            return session

        async def attach_controller(self, raw_session) -> None:
            assert raw_session is session
            self.attach_calls += 1
            raw_session.page = controlled_page

    factory = Factory()

    async def inspect(page, **_kwargs):
        assert page is controlled_page
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)
    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "display"),
        ),
        profile_lock_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "profile"),
        ),
        sleep=lambda _seconds: asyncio.sleep(0),
    )

    async def set_controlled_page(page) -> None:
        published.append(page)

    outcome = asyncio.run(
        owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            set_controlled_page=set_controlled_page,
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            display_wait_seconds=0,
            observability_logger=lambda event, fields: observability_events.append(
                (event, fields)
            ),
        )
    )

    assert outcome.status == "verified"
    assert published == [controlled_page, None]
    assert factory.open_calls == 1
    assert factory.attach_calls == 1
    bridge_events = [
        event
        for event in observability_events
        if event[0] == "controlled_page_bridge_update"
    ]
    assert bridge_events == [
        (
            "controlled_page_bridge_update",
            {
                "action": "publish",
                "reason": "controller_attached",
                "page_present": True,
                "previously_published": False,
                "same_object_as_previous": False,
            },
        ),
        (
            "controlled_page_bridge_update",
            {
                "action": "clear",
                "reason": "warm_authenticated_cleanup",
                "page_present": False,
                "previously_published": True,
                "same_object_as_previous": False,
            },
        ),
    ]


def test_owner_finalizes_controller_task_after_page_ready_before_task_done(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []
    published: list[object | None] = []
    observability_events: list[tuple[str, dict[str, object]]] = []
    controlled_page = _FakePage(events)
    page_ready = asyncio.Event()
    allow_controller_return = asyncio.Event()
    controller_returned = asyncio.Event()

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

    session = RawSession()

    class Factory:
        open_calls = 0
        attach_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            self.open_calls += 1
            return session

        async def attach_controller(self, raw_session) -> None:
            assert raw_session is session
            self.attach_calls += 1
            raw_session.page = controlled_page
            page_ready.set()
            await allow_controller_return.wait()
            controller_returned.set()

    factory = Factory()

    async def inspect(page, **_kwargs):
        assert page is controlled_page
        assert controller_returned.is_set()
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)
    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "display"),
        ),
        profile_lock_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "profile"),
        ),
        sleep=lambda _seconds: asyncio.sleep(0),
    )

    async def set_controlled_page(page) -> None:
        published.append(page)

    async def scenario():
        owner_task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda _value: asyncio.sleep(0),
                set_interactive_access=lambda _available: asyncio.sleep(0),
                set_controlled_page=set_controlled_page,
                should_continue=lambda: asyncio.sleep(0, result=True),
                poll_interval_seconds=0.01,
                display=":99",
                display_wait_seconds=0,
                observability_logger=lambda event, fields: observability_events.append(
                    (event, fields)
                ),
            )
        )
        await asyncio.wait_for(page_ready.wait(), timeout=1)
        await asyncio.sleep(0)
        assert session.page is controlled_page
        assert controller_returned.is_set() is False
        assert factory.attach_calls == 1
        assert owner_task.done() is False
        allow_controller_return.set()
        return await asyncio.wait_for(owner_task, timeout=1)

    outcome = asyncio.run(scenario())

    assert outcome.status == "verified"
    assert published == [controlled_page, None]
    assert factory.open_calls == 1
    assert factory.attach_calls == 1
    assert any(
        event == "controlled_page_bridge_update"
        and fields == {
            "action": "publish",
            "reason": "controller_attached",
            "page_present": True,
            "previously_published": False,
            "same_object_as_previous": False,
        }
        for event, fields in observability_events
    )


def test_owner_clears_published_page_after_controller_failure(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []
    published: list[object | None] = []
    observability_events: list[tuple[str, dict[str, object]]] = []
    controlled_page = _FakePage(events)

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None
            self.detach_calls = 0

        async def detach_controller(self) -> bool:
            self.detach_calls += 1
            self.page = None
            return True

    session = RawSession()

    class Factory:
        open_calls = 0
        attach_calls = 0

        async def open(self, *_args, **_kwargs):
            self.open_calls += 1
            return session

        async def attach_controller(self, raw_session) -> None:
            self.attach_calls += 1
            raw_session.page = controlled_page

    factory = Factory()

    async def inspect(*_args, **_kwargs):
        raise RuntimeError("synthetic controller observation failure")

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)
    continue_values = iter((True, False))
    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "display"),
        ),
        profile_lock_acquirer=lambda **_kwargs: asyncio.sleep(
            0,
            result=_RecordingLease(events, "profile"),
        ),
        sleep=lambda _seconds: asyncio.sleep(0),
    )

    async def set_controlled_page(page) -> None:
        published.append(page)

    async def should_continue() -> bool:
        return next(continue_values)

    outcome = asyncio.run(
        owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            set_controlled_page=set_controlled_page,
            should_continue=should_continue,
            poll_interval_seconds=0.01,
            display=":99",
            display_wait_seconds=0,
            observability_logger=lambda event, fields: observability_events.append(
                (event, fields)
            ),
        )
    )

    assert outcome.status == "cancelled"
    assert published == [controlled_page, None]
    assert session.detach_calls == 1
    assert factory.open_calls == 1
    assert factory.attach_calls == 1
    bridge_events = [
        event
        for event in observability_events
        if event[0] == "controlled_page_bridge_update"
    ]
    assert bridge_events == [
        (
            "controlled_page_bridge_update",
            {
                "action": "publish",
                "reason": "controller_attached",
                "page_present": True,
                "previously_published": False,
                "same_object_as_previous": False,
            },
        ),
        (
            "controlled_page_bridge_update",
            {
                "action": "clear",
                "reason": "controller_failure",
                "page_present": False,
                "previously_published": True,
                "same_object_as_previous": False,
            },
        ),
    ]


def test_owner_authorizes_novnc_only_after_landing_before_deferred_controller(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    factory_events: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []
    factory = connect_module.ChromeProcessSessionFactory()
    raw_checkpoints = [
        "raw_chrome_start_begin",
        "raw_chrome_binary_resolved",
        "raw_chrome_process_spawned",
        "devtools_active_port_seen",
        "devtools_socket_owned",
        "devtools_version_candidate_checked",
        "devtools_version_verified",
        "raw_chrome_landing_target_ready",
        "raw_chrome_owned_ready",
    ]
    controller_checkpoints = [
        "playwright_start_begin",
        "playwright_start_success",
        "cdp_attach_begin",
        "cdp_attach_success",
        "controlled_page_ready",
    ]

    async def open_with_checkpoints(
        identity,
        *,
        display: str,
        landing_url: str,
        observability_logger,
    ):
        assert display == ":99"
        assert landing_url == INTERACTIVE_1688_LANDING_URL
        assert observability_logger is not None
        for event in raw_checkpoints:
            observability_logger(event, {})
        session = _FakeSession(identity, factory_events, None)
        session.page = None
        return session

    async def attach_with_checkpoints(
        _session,
        *,
        observability_logger,
    ):
        assert observability_logger is not None
        for event in controller_checkpoints:
            observability_logger(event, {})
        _session.page = _FakePage(factory_events)

    monkeypatch.setattr(factory, "open", open_with_checkpoints)
    monkeypatch.setattr(factory, "attach_controller", attach_with_checkpoints)
    outcome, _events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        observability_events=logged,
        session_factory=factory,
    )

    checkpoint_set = (
        set(raw_checkpoints)
        | set(controller_checkpoints)
        | {"novnc_authorized"}
    )
    assert outcome.status == "verified"
    assert [event for event, _fields in logged if event in checkpoint_set] == [
        *raw_checkpoints,
        "novnc_authorized",
        *controller_checkpoints,
    ]


def test_viewer_ready_and_profile_lease_held_while_playwright_start_never_resolves(
    commercial_identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    viewer_ready = asyncio.Event()
    playwright_start_entered = asyncio.Event()
    never_finish = asyncio.Event()

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.playwright = None
            self.browser = None
            self.page = None
            self._pending_playwright = None
            self._controller_attempt = None

    raw_session = RawSession()

    async def never_resolving_playwright_start():
        events.append("playwright_start_entered")
        playwright_start_entered.set()
        await never_finish.wait()

    factory = connect_module.ChromeProcessSessionFactory(
        playwright_starter=never_resolving_playwright_start,
    )

    async def open_raw(
        identity,
        *,
        display: str,
        landing_url: str,
        observability_logger,
    ):
        assert identity == commercial_identity
        assert display == ":99"
        assert landing_url == INTERACTIVE_1688_LANDING_URL
        assert observability_logger is not None
        events.append("raw_chrome_owned_ready")
        return raw_session

    monkeypatch.setattr(factory, "open", open_raw)

    async def acquire_display(**_kwargs):
        events.append("display_acquired")
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        events.append("profile_acquired")
        return _RecordingLease(events, "profile")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            viewer_ready.set()

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def scenario() -> None:
        task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                cleanup_profile=lambda _path: asyncio.sleep(0),
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda _value: asyncio.sleep(0),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                poll_interval_seconds=60,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(viewer_ready.wait(), timeout=1)
        await asyncio.wait_for(playwright_start_entered.wait(), timeout=1)
        assert task.done() is False
        assert "profile_released" not in events
        assert "display_released" not in events
        assert "manual_browser_closed" not in events
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert events.index("raw_chrome_owned_ready") < events.index(
        "interactive_access=true"
    )
    assert events.index("interactive_access=true") < events.index(
        "playwright_start_entered"
    )
    assert events.index("interactive_access=false") < events.index(
        "manual_browser_closed"
    )
    assert events[-2:] == ["profile_released", "display_released"]


@pytest.mark.parametrize(
    "controller_error_type",
    [RuntimeError, TimeoutError, asyncio.CancelledError],
)
def test_deferred_controller_failure_preserves_viewer_and_same_owner_retries(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    controller_error_type: type[BaseException],
) -> None:
    events: list[str] = []
    viewer_ready = asyncio.Event()
    first_failure_detached = asyncio.Event()
    retry_requested = asyncio.Event()
    observations: list[InteractiveConnectObservation] = []

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

        async def detach_controller(self) -> bool:
            events.append("failed_controller_detached")
            self.page = None
            first_failure_detached.set()
            return True

    raw_session = RawSession()

    class RetryableDeferredControllerFactory:
        def __init__(self) -> None:
            self.open_calls = 0
            self.attach_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            self.open_calls += 1
            events.append("raw_chrome_owned_ready")
            return raw_session

        async def attach_controller(self, session) -> None:
            assert session is raw_session
            self.attach_calls += 1
            events.append(f"controller_attach={self.attach_calls}")
            if self.attach_calls == 1:
                raise controller_error_type("synthetic deferred controller failure")
            session.page = _FakePage(events)

    factory = RetryableDeferredControllerFactory()

    async def inspect(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def acquire_display(**_kwargs):
        events.append("display_acquired")
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        events.append("profile_acquired")
        return _RecordingLease(events, "profile")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            viewer_ready.set()

    async def consume_retry() -> bool:
        if not retry_requested.is_set():
            return False
        retry_requested.clear()
        return True

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def scenario():
        task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda value: asyncio.sleep(0, result=observations.append(value)),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                controller_retry_requested=consume_retry,
                poll_interval_seconds=0.01,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(viewer_ready.wait(), timeout=1)
        await asyncio.wait_for(first_failure_detached.wait(), timeout=1)
        assert task.done() is False
        assert "interactive_access=false" not in events
        assert "manual_browser_closed" not in events
        assert "profile_released" not in events
        assert "display_released" not in events
        retry_requested.set()
        return await asyncio.wait_for(task, timeout=1)

    outcome = asyncio.run(scenario())

    assert outcome.status == "verified"
    assert len(observations) == 1
    assert factory.open_calls == 1
    assert factory.attach_calls == 2
    assert events.index("failed_controller_detached") < events.index(
        "controller_attach=2"
    )
    assert events.index("interactive_access=false") < events.index(
        "manual_browser_closed"
    )
    assert events.index("manual_browser_closed") < events.index("display_released")
    assert events.index("display_released") < events.index("fresh_verifier_started")
    assert events[-1] == "profile_released"


def test_cancellation_resistant_controller_deadline_preserves_viewer_and_queues_retry(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=connect_module.__name__)
    monkeypatch.setattr(connect_module, "_DEFERRED_CONTROLLER_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(
        connect_module,
        "_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS",
        0.005,
    )
    events: list[str] = []
    viewer_ready = asyncio.Event()
    first_cancel_seen = asyncio.Event()
    first_attempt_finished = asyncio.Event()
    second_attempt_entered = asyncio.Event()
    release_second_attempt = asyncio.Event()
    retry_requested = asyncio.Event()
    observations: list[InteractiveConnectObservation] = []
    controller_tasks: dict[int, asyncio.Task[None]] = {}

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

        async def detach_controller(self) -> bool:
            events.append("controller_detached")
            self.page = None
            for attempt, active in tuple(factory.controller_resources.items()):
                if active:
                    factory.controller_resources[attempt] = False
                    factory.active_controllers -= 1
            return True

    raw_session = RawSession()

    class ResistantFactory:
        def __init__(self) -> None:
            self.open_calls = 0
            self.attach_calls = 0
            self.active_controllers = 0
            self.maximum_active_controllers = 0
            self.controller_resources: dict[int, bool] = {}

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            self.open_calls += 1
            events.append("raw_chrome_owned_ready")
            return raw_session

        async def attach_controller(self, session) -> None:
            assert session is raw_session
            self.attach_calls += 1
            attempt = self.attach_calls
            controller_tasks[attempt] = asyncio.current_task()
            self.active_controllers += 1
            self.controller_resources[attempt] = True
            self.maximum_active_controllers = max(
                self.maximum_active_controllers,
                self.active_controllers,
            )
            events.append(f"controller_attach={attempt}")
            try:
                if attempt == 1:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        events.append("controller_cancel_seen")
                        first_cancel_seen.set()
                        while True:
                            try:
                                await asyncio.Event().wait()
                            except asyncio.CancelledError:
                                events.append("controller_cancel_seen_again")
                second_attempt_entered.set()
                await release_second_attempt.wait()
                session.page = _FakePage(events)
            finally:
                if self.controller_resources.pop(attempt, False):
                    self.active_controllers -= 1
                if attempt == 1:
                    first_attempt_finished.set()

    factory = ResistantFactory()

    async def inspect(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def acquire_display(**_kwargs):
        events.append("display_acquired")
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        events.append("profile_acquired")
        return _RecordingLease(events, "profile")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            viewer_ready.set()

    async def consume_retry() -> bool:
        if not retry_requested.is_set():
            return False
        retry_requested.clear()
        return True

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def scenario():
        task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda value: asyncio.sleep(0, result=observations.append(value)),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                controller_retry_requested=consume_retry,
                poll_interval_seconds=0.005,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(viewer_ready.wait(), timeout=1)
        await asyncio.wait_for(first_cancel_seen.wait(), timeout=1)
        assert factory.attach_calls == 1
        assert factory.maximum_active_controllers == 1
        assert task.done() is False
        assert "interactive_access=false" not in events
        assert "manual_browser_closed" not in events
        assert "profile_released" not in events
        assert "display_released" not in events
        retry_requested.set()
        await asyncio.wait_for(second_attempt_entered.wait(), timeout=1)
        assert factory.attach_calls == 2
        assert factory.maximum_active_controllers == 1
        assert first_attempt_finished.is_set() is True
        assert controller_tasks[1].done() is True
        release_second_attempt.set()
        outcome = await asyncio.wait_for(task, timeout=1)
        assert controller_tasks[1].done() is True
        return outcome

    outcome = asyncio.run(scenario())

    assert outcome.status == "verified"
    assert len(observations) == 1
    assert factory.open_calls == 1
    assert factory.attach_calls == 2
    assert factory.maximum_active_controllers == 1
    assert events.index("controller_cancel_seen") < events.index("controller_attach=2")
    assert events.index("controller_cancel_seen") < events.index(
        "controller_detached"
    )
    assert events.index("controller_detached") < events.index("controller_attach=2")
    assert any(
        "interactive_1688_deferred_controller_unavailable" in record.message
        and "retry_state=retryable" in record.message
        for record in caplog.records
    )
    assert events.index("interactive_access=false") < events.index(
        "manual_browser_closed"
    )
    assert events[-1] == "profile_released"


def test_repeated_controller_retries_cannot_accumulate_resistant_tasks(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    monkeypatch.setattr(connect_module, "_DEFERRED_CONTROLLER_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        connect_module,
        "_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS",
        0.002,
    )
    events: list[str] = []
    viewer_ready = asyncio.Event()
    observations: list[InteractiveConnectObservation] = []
    controller_tasks: list[asyncio.Task[None]] = []
    stubborn_attempts = 3

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

        async def detach_controller(self) -> bool:
            events.append("controller_detached")
            self.page = None
            for attempt, active in tuple(factory.controller_resources.items()):
                if active:
                    factory.controller_resources[attempt] = False
                    factory.active_controllers -= 1
            return True

    raw_session = RawSession()

    class ResistantFactory:
        def __init__(self) -> None:
            self.attach_calls = 0
            self.active_controllers = 0
            self.maximum_active_controllers = 0
            self.controller_resources: dict[int, bool] = {}

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            return raw_session

        async def attach_controller(self, session) -> None:
            assert session is raw_session
            self.attach_calls += 1
            attempt = self.attach_calls
            controller_tasks.append(asyncio.current_task())
            self.active_controllers += 1
            self.maximum_active_controllers = max(
                self.maximum_active_controllers,
                self.active_controllers,
            )
            self.controller_resources[attempt] = True
            events.append(f"controller_attach={attempt}")
            try:
                if attempt <= stubborn_attempts:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        while True:
                            try:
                                await asyncio.Event().wait()
                            except asyncio.CancelledError:
                                pass
                session.page = _FakePage(events)
            finally:
                if self.controller_resources.pop(attempt, False):
                    self.active_controllers -= 1
                events.append(f"controller_finished={attempt}")

    factory = ResistantFactory()

    async def inspect(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def acquire_display(**_kwargs):
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        return _RecordingLease(events, "profile")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            viewer_ready.set()

    async def consume_retry() -> bool:
        return factory.attach_calls <= stubborn_attempts

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def scenario():
        owner_task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda value: asyncio.sleep(0, result=observations.append(value)),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                controller_retry_requested=consume_retry,
                poll_interval_seconds=0.002,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(viewer_ready.wait(), timeout=1)
        outcome = await asyncio.wait_for(owner_task, timeout=1)
        assert all(task.done() for task in controller_tasks)
        return outcome

    outcome = asyncio.run(scenario())

    assert outcome.status == "verified"
    assert len(observations) == 1
    assert factory.attach_calls == stubborn_attempts + 1
    assert factory.maximum_active_controllers == 1
    assert factory.active_controllers == 0
    assert events.count("controller_detached") == stubborn_attempts
    for attempt in range(1, stubborn_attempts + 1):
        assert events.index(f"controller_finished={attempt}") < events.index(
            f"controller_attach={attempt + 1}"
        )
    assert events.index("interactive_access=false") < events.index(
        "manual_browser_closed"
    )


@pytest.mark.parametrize("termination", ["cancellation", "expiry"])
def test_cancellation_resistant_controller_cannot_block_owner_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    termination: str,
) -> None:
    monkeypatch.setattr(
        connect_module,
        "_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS",
        0.005,
    )
    events: list[str] = []
    viewer_ready = asyncio.Event()
    attach_entered = asyncio.Event()
    attach_cancel_seen = asyncio.Event()
    attach_finished = asyncio.Event()
    controller_tasks: list[asyncio.Task[None]] = []
    expired = False
    started_at = datetime.now(timezone.utc)

    class RawSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__(commercial_identity, events, None)
            self.page = None

        async def detach_controller(self) -> bool:
            events.append("controller_detached")
            self.page = None
            return True

    raw_session = RawSession()

    class ResistantFactory:
        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            return raw_session

        async def attach_controller(self, session) -> None:
            assert session is raw_session
            controller_tasks.append(asyncio.current_task())
            attach_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                attach_cancel_seen.set()
                while True:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        attach_cancel_seen.set()
            finally:
                attach_finished.set()

    async def acquire_display(**_kwargs):
        events.append("display_acquired")
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        events.append("profile_acquired")
        return _RecordingLease(events, "profile")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            viewer_ready.set()

    def clock() -> datetime:
        if expired:
            return started_at + timedelta(minutes=10)
        return started_at

    owner = InteractiveChromeConnectOwner(
        session_factory=ResistantFactory(),
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
        clock=clock,
    )

    async def scenario() -> None:
        nonlocal expired
        owner_task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=started_at + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
                observe=lambda _value: asyncio.sleep(0),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                poll_interval_seconds=0.005,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(viewer_ready.wait(), timeout=1)
        await asyncio.wait_for(attach_entered.wait(), timeout=1)
        if termination == "cancellation":
            owner_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner_task, timeout=0.25)
        else:
            expired = True
            outcome = await asyncio.wait_for(owner_task, timeout=0.25)
            assert outcome.status == "timeout"
            assert outcome.reason == "auth_session_expired"
        await asyncio.wait_for(attach_cancel_seen.wait(), timeout=0.25)
        await asyncio.wait_for(attach_finished.wait(), timeout=0.25)
        assert controller_tasks[0].done() is True
        assert events.index("controller_detached") < events.index(
            "interactive_access=false"
        )
        assert events.index("interactive_access=false") < events.index(
            "manual_browser_closed"
        )
        assert events[-2:] == ["profile_released", "display_released"]

    asyncio.run(scenario())


def test_graceful_manual_shutdown_observability_records_no_forced_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    outcome, _events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        cleanup_diagnostics={
            "driver_quit_succeeded": True,
            "exact_profile_processes_after_graceful_quit": 0,
            "cleanup_result_category": "graceful_cleanup",
        },
        observability_events=logged,
    )

    payloads = {event: fields for event, fields in logged}
    assert outcome.status == "verified"
    assert payloads["manual_chrome_started"]["canonical_profile_match"] is True
    assert [event for event, _fields in logged].index(
        "manual_chrome_started"
    ) < [event for event, _fields in logged].index("novnc_authorized")
    assert payloads["novnc_authorized"] == {}
    shutdown = payloads["manual_chrome_shutdown_finished"]
    assert shutdown["driver_quit_succeeded"] is True
    assert shutdown["graceful_exit_observed"] is True
    assert shutdown["forced_termination_used"] is False
    assert shutdown["exact_profile_processes_before"] == "unknown"
    assert shutdown["exact_profile_processes_after_graceful_wait"] == 0


def test_forced_manual_shutdown_observability_records_process_count(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    outcome, _events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        cleanup_diagnostics={
            "driver_quit_succeeded": True,
            "exact_profile_processes_after_graceful_quit": 2,
            "forced_termination_used": True,
            "forced_terminated_process_count": 2,
            "kill_escalation_used": None,
            "lock_files_removed": 2,
            "cleanup_result_category": "forced_cleanup",
        },
        observability_events=logged,
    )

    shutdown = dict(logged)["manual_chrome_shutdown_finished"]
    assert outcome.status == "verified"
    assert shutdown["forced_termination_used"] is True
    assert shutdown["forced_terminated_process_count"] == 2
    assert shutdown["forced_terminated_process_count_category"] == "multiple"
    assert shutdown["kill_escalation_used"] == "unknown"
    assert shutdown["lock_files_removed"] == 2


def test_shutdown_observability_helper_failure_does_not_change_connect_result(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        connect_module,
        "_manual_shutdown_fields",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic diagnostics failure")
        ),
    )

    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        observability_events=logged,
    )

    assert outcome.status == "verified"
    assert "manual_browser_closed" in events
    assert "fresh_verifier_started" in events


def test_observability_logger_failure_does_not_change_connect_result(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    def raise_from_logger(_event, _fields) -> None:
        raise RuntimeError("synthetic logger failure")

    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        observability_logger=raise_from_logger,
    )

    assert outcome.status == "verified"
    assert "manual_browser_closed" in events
    assert "fresh_verifier_started" in events


def test_no_observability_logger_skips_shutdown_diagnostic_construction(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    monkeypatch.setattr(
        connect_module,
        "_manual_shutdown_fields",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("diagnostics must not be evaluated")
        ),
    )
    monkeypatch.setattr(
        connect_module,
        "manual_interactive_auth_evidence_fields",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("manual auth diagnostics must not be evaluated")
        ),
    )

    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
    )

    assert outcome.status == "verified"
    assert "manual_browser_closed" in events
    assert "fresh_verifier_started" in events


def test_manual_auth_evidence_logs_first_state_and_meaningful_changes_only(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    waiting = ProductionAuthEvidence(
        current_url=(
            "https://work.1688.com/home/page/index.htm?foo=1&bar=secret"
        ),
        body_text="network timeout",
    )
    connected = ProductionAuthEvidence(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
    )

    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        warm_evidence=[waiting, waiting, connected],
        observability_events=logged,
    )

    evidence_events = [
        fields for event, fields in logged if event == "manual_chrome_auth_evidence"
    ]
    assert outcome.status == "verified"
    assert events.count("warm_inspected") == 3
    assert len(evidence_events) == 2
    assert evidence_events[0]["classifier_status"] == "inconclusive"
    assert evidence_events[0]["query_key_names"] == ["bar", "foo"]
    assert evidence_events[0]["query_key_names_truncated"] is False
    serialized_query_fields = json.dumps(
        {
            "query_key_names": evidence_events[0]["query_key_names"],
            "query_key_names_truncated": evidence_events[0][
                "query_key_names_truncated"
            ],
        }
    )
    assert "1" not in serialized_query_fields
    assert "secret" not in serialized_query_fields
    assert "foo=1&bar=secret" not in serialized_query_fields
    assert evidence_events[1]["classifier_status"] == "connected"
    assert evidence_events[1]["failed_positive_gates"] == ()


def test_manual_auth_diagnostic_helper_failure_does_not_change_connect_result(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        connect_module,
        "manual_interactive_auth_evidence_fields",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic manual evidence diagnostics failure")
        ),
    )

    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        observability_events=logged,
    )

    assert outcome.status == "verified"
    assert observations[0].verification.production_connected is True
    assert "manual_browser_closed" in events
    assert "fresh_verifier_started" in events
    assert all(event != "manual_chrome_auth_evidence" for event, _fields in logged)


def test_warm_success_closes_browser_releases_display_then_fresh_uc_connects(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
    )

    assert outcome.status == "verified"
    assert outcome.warm_authenticated is True
    assert outcome.browser_cleanup_succeeded is True
    assert len(observations) == 1
    assert events.index("display_acquired") < events.index("profile_acquired")
    assert events.index("homepage_in_launch_command") < events.index("interactive_access=true")
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events.index("manual_browser_closed") < events.index("display_released")
    assert events.index("display_released") < events.index("fresh_verifier_started")
    assert events.index("fresh_verifier_started") < events.index("profile_released")


@pytest.mark.parametrize("reason", ["login_required", "qr_login"])
def test_fresh_definitive_login_evidence_remains_not_connected(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    reason: str,
) -> None:
    outcome, _events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(commercial_identity, "reauth_required", reason),
    )

    assert outcome.status == "reauth_required"
    assert outcome.verification is not None
    assert outcome.verification.production_connected is False


def test_fresh_infrastructure_failure_never_promotes_or_claims_auth_loss(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, _events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(commercial_identity, "inconclusive", "startup_failed"),
    )

    assert outcome.status == "inconclusive"
    assert outcome.warm_authenticated is True
    assert outcome.verification is not None
    assert outcome.verification.definitive_auth_loss is False


def test_manual_challenge_is_observed_without_automation_then_warm_success(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        warm_evidence=[
            ProductionAuthEvidence(
                current_url="https://login.1688.com/member/signin.htm",
                challenge_categories=("captcha",),
            ),
            ProductionAuthEvidence(
                current_url="https://work.1688.com/home",
                page_title="1688-买家工作台",
                body_text="买家工作台 我的1688 我的订单",
            ),
        ],
    )

    assert outcome.status == "verified"
    assert [item.verification.reason for item in observations] == [
        "active_security_challenge",
        "buyer_workspace_authenticated",
    ]
    assert not any("click" in event or "type" in event or "fill" in event for event in events)


def test_startup_failure_releases_both_owners_and_skips_fresh_verifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        startup_error=True,
        observability_events=logged,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "manual_browser_startup_failed"
    assert observations == []
    assert "fresh_verifier_started" not in events
    assert events[-2:] == ["profile_released", "display_released"]
    assert dict(logged)["raw_chrome_start_failed"] == {
        "stage": "raw_chrome_startup",
        "exception_type": "RuntimeError",
        "sanitized_reason": "raw_chrome_startup_failure",
        "cleanup_result": "owner_cleanup_pending",
    }
    assert "synthetic startup failure" not in repr(logged)


def test_cancel_before_observation_closes_browser_and_releases_owners(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        should_continue=False,
    )

    assert outcome.status == "cancelled"
    assert observations == []
    assert "manual_browser_closed" in events
    assert events[-2:] == ["profile_released", "display_released"]


def test_finalizer_diagnostics_reach_final_release_log_in_order(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        should_continue=False,
        observability_events=logged,
    )

    stages = [
        fields["stage"]
        for event, fields in logged
        if event == "interactive_1688_connect_finalizer_stage"
    ]
    assert outcome.status == "cancelled"
    assert observations == []
    assert "manual_browser_closed" in events
    assert stages == [
        "session_close_returned",
        "profile_process_check_begin",
        "profile_process_check_end",
        "profile_lease_release_begin",
        "profile_lease_release_end",
        "display_lease_release_begin",
        "display_lease_release_end",
        "final_release_log_reached",
    ]
    fields_by_stage = {
        fields["stage"]: fields
        for event, fields in logged
        if event == "interactive_1688_connect_finalizer_stage"
    }
    assert fields_by_stage["session_close_returned"] == {
        "stage": "session_close_returned",
        "cleanup_succeeded": True,
        "root_process_reaped": True,
        "remaining_owned_process_count": 0,
        "interrupted": False,
    }
    assert fields_by_stage["profile_process_check_end"] == {
        "stage": "profile_process_check_end",
        "remaining_count": 0,
        "interrupted": False,
    }


def test_profile_lease_release_failure_is_logged_and_reraised(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    original_error = RuntimeError("synthetic profile release failure")

    with pytest.raises(RuntimeError) as raised:
        _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            should_continue=False,
            profile_release_error=original_error,
            observability_events=logged,
        )

    assert raised.value is original_error
    stages = [
        fields["stage"]
        for event, fields in logged
        if event == "interactive_1688_connect_finalizer_stage"
    ]
    assert stages[-2:] == [
        "profile_lease_release_begin",
        "profile_lease_release_failed",
    ]
    assert dict(logged)["interactive_1688_connect_finalizer_stage"] == {
        "stage": "profile_lease_release_failed",
        "exception_type": "RuntimeError",
    }


def test_display_lease_release_failure_is_logged_and_reraised(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    original_error = RuntimeError("synthetic display release failure")

    with pytest.raises(RuntimeError) as raised:
        _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            should_continue=False,
            display_release_error=original_error,
            observability_events=logged,
        )

    assert raised.value is original_error
    stages = [
        fields["stage"]
        for event, fields in logged
        if event == "interactive_1688_connect_finalizer_stage"
    ]
    assert stages[-2:] == [
        "display_lease_release_begin",
        "display_lease_release_failed",
    ]
    assert dict(logged)["interactive_1688_connect_finalizer_stage"] == {
        "stage": "display_lease_release_failed",
        "exception_type": "RuntimeError",
    }


def test_terminal_owner_removes_only_stale_singletons_after_zero_process_proof(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    profile_dir = commercial_identity.user_data_dir
    profile_dir.mkdir(parents=True)
    singleton_names = (
        "SingletonLock",
        "SingletonCookie",
        "SingletonSocket",
    )
    for name in singleton_names:
        (profile_dir / name).write_text("stale", encoding="utf-8")
    cookies = profile_dir / "Cookies"
    cookies.write_text("preserve", encoding="utf-8")
    logged: list[tuple[str, dict[str, object]]] = []

    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        should_continue=False,
        process_id_results=[(), (), (), ()],
        observability_events=logged,
    )

    assert outcome.status == "cancelled"
    assert all(not (profile_dir / name).exists() for name in singleton_names)
    assert cookies.exists()
    assert events[-2:] == ["profile_released", "display_released"]
    stale_events = [
        (event, fields)
        for event, fields in logged
        if event.startswith("stale_singleton_cleanup")
    ]
    assert stale_events == [
        ("stale_singleton_cleanup_begin", {}),
        ("stale_singleton_cleanup_end", {"removed_count": 3}),
    ]


def test_terminal_owner_quarantines_when_process_appears_before_singleton_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    profile_dir = commercial_identity.user_data_dir
    profile_dir.mkdir(parents=True)
    singleton_lock = profile_dir / "SingletonLock"
    singleton_lock.write_text("stale", encoding="utf-8")
    logged: list[tuple[str, dict[str, object]]] = []
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            should_continue=False,
            process_id_results=[(), (), (701,)],
            observability_events=logged,
        )

        assert outcome.status == "cancelled"
        assert singleton_lock.exists()
        assert "profile_released" not in events
        assert "display_released" not in events
        assert (
            "stale_singleton_cleanup_failed",
            {"reason": "pre_cleanup_processes_present"},
        ) in logged
        key = str(profile_dir.resolve(strict=False))
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
    finally:
        _release_test_quarantine(commercial_identity)


def test_terminal_owner_quarantines_when_process_appears_after_singleton_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    profile_dir = commercial_identity.user_data_dir
    profile_dir.mkdir(parents=True)
    singleton_lock = profile_dir / "SingletonLock"
    singleton_lock.write_text("stale", encoding="utf-8")
    logged: list[tuple[str, dict[str, object]]] = []
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            should_continue=False,
            process_id_results=[(), (), (), (702,)],
            observability_events=logged,
        )

        assert outcome.status == "cancelled"
        assert not singleton_lock.exists()
        assert "profile_released" not in events
        assert "display_released" not in events
        assert (
            "stale_singleton_cleanup_failed",
            {"reason": "post_cleanup_processes_present"},
        ) in logged
        key = str(profile_dir.resolve(strict=False))
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
    finally:
        _release_test_quarantine(commercial_identity)


def test_terminal_owner_quarantines_on_singleton_unlink_failure(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    profile_dir = commercial_identity.user_data_dir
    profile_dir.mkdir(parents=True)
    singleton_lock = profile_dir / "SingletonLock"
    singleton_lock.write_text("stale", encoding="utf-8")
    original_unlink = Path.unlink

    def failing_unlink(path: Path, *args, **kwargs) -> None:
        if path == singleton_lock:
            raise PermissionError("synthetic unlink failure")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    logged: list[tuple[str, dict[str, object]]] = []
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            should_continue=False,
            process_id_results=[(), (), (), ()],
            observability_events=logged,
        )

        assert outcome.status == "cancelled"
        assert singleton_lock.exists()
        assert "profile_released" not in events
        assert "display_released" not in events
        assert (
            "stale_singleton_cleanup_failed",
            {"reason": "singleton_artifact_unlink_failed"},
        ) in logged
        key = str(profile_dir.resolve(strict=False))
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
    finally:
        _release_test_quarantine(commercial_identity)


def test_stale_singleton_cleanup_is_cancellation_safe_before_finalizer_releases(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    async def run() -> None:
        cleanup_started = threading.Event()
        allow_cleanup = threading.Event()

        def blocking_cleanup(*_args, **_kwargs):
            cleanup_started.set()
            assert allow_cleanup.wait(timeout=1)
            return SimpleNamespace(succeeded=True, removed_count=0)

        async def process_ids(_user_id: int) -> tuple[int, ...]:
            return ()

        monkeypatch.setattr(
            connect_module,
            "cleanup_stale_chrome_singleton_artifacts",
            blocking_cleanup,
        )
        task = asyncio.create_task(
            connect_module._cleanup_stale_singletons_after_zero_process_proof(
                identity=commercial_identity,
                profile_process_ids=process_ids,
                observability_logger=None,
                cancellation_safe=True,
            )
        )
        await asyncio.wait_for(asyncio.to_thread(cleanup_started.wait), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        allow_cleanup.set()
        succeeded, reason, interrupted = await task

        assert succeeded is True
        assert reason is None
        assert interrupted is True

    asyncio.run(run())


def test_profile_contention_releases_display_without_opening_browser(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        profile_acquired=False,
    )

    assert outcome.reason == "browser_profile_busy"
    assert "manual_open_raw_chrome" not in events
    assert events[-1] == "display_released"


def test_existing_exact_profile_process_fails_closed_before_raw_chrome_launch(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        process_id_results=[(701,)],
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "browser_profile_busy"
    assert "manual_open_raw_chrome" not in events
    assert "profile_cleanup" not in events
    assert events[-2:] == ["profile_released", "display_released"]


def test_graceful_close_waits_for_exact_profile_exit_before_fresh_verifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        process_id_results=[(), (701,), ()],
        graceful_close_wait_seconds=1,
    )

    assert outcome.status == "verified"
    checks = [index for index, event in enumerate(events) if event == "profile_process_check"]
    assert len(checks) == 4
    assert checks[0] < events.index("manual_open_raw_chrome")
    assert events.index("manual_browser_closed") < checks[1] < checks[2]
    assert checks[2] < events.index("fresh_verifier_started")
    assert events.index("fresh_verifier_started") < checks[3]
    assert checks[3] < events.index("profile_released")
    assert "profile_cleanup" not in events[events.index("manual_browser_closed") + 1 :]


def test_process_diagnostic_failure_is_inconclusive_and_skips_fresh_verifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, _observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        process_check_error=True,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "exact_profile_process_check_failed"
    assert outcome.browser_cleanup_succeeded is False
    assert "fresh_verifier_started" not in events
    assert events[-2:] == ["profile_released", "display_released"]


def test_nonfinite_wait_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPPLIER_1688_INTERACTIVE_DISPLAY_WAIT_SECONDS", "inf")
    monkeypatch.setenv("SUPPLIER_1688_INTERACTIVE_CLOSE_WAIT_SECONDS", "nan")

    assert connect_module.configured_interactive_1688_display_wait_seconds() == 0
    assert connect_module.configured_interactive_1688_close_wait_seconds() == 0


@pytest.mark.parametrize("display", [":98", ":100", "", " :99 "])
def test_owner_rejects_non_exact_interactive_display_before_any_lease_or_launch(
    commercial_identity,
    display: str,
) -> None:
    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("wrong display must fail before ownership acquisition")

    owner = InteractiveChromeConnectOwner(
        session_factory=object(),
        verifier=object(),
        display_lease_acquirer=must_not_run,
        profile_lock_acquirer=must_not_run,
    )

    async def scenario():
        return await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=must_not_run,
            observe=must_not_run,
            set_interactive_access=must_not_run,
            should_continue=must_not_run,
            poll_interval_seconds=0.05,
            display=display,
        )

    outcome = asyncio.run(scenario())
    assert outcome.status == "inconclusive"
    assert outcome.reason == "interactive_display_mismatch"


def test_runtime_timeout_closes_browser_revokes_access_and_releases_owners(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    now = datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc)
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        warm_evidence=[
            ProductionAuthEvidence(
                current_url="https://login.1688.com/member/signin.htm",
                challenge_categories=("captcha",),
            )
        ],
        clock=now,
        clock_values=[now, now, now + timedelta(minutes=10)],
    )

    assert outcome.status == "timeout"
    assert observations == []
    assert "interactive_access=true" in events
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events[-2:] == ["profile_released", "display_released"]
    assert "fresh_verifier_started" not in events


def test_observation_exception_closes_browser_and_releases_all_ownership(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        inspect_error=True,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "manual_browser_unavailable"
    assert observations == []
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events[-2:] == ["profile_released", "display_released"]
    assert "fresh_verifier_started" not in events


def test_external_task_cancellation_revokes_access_before_releasing_display(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []
    access_enabled = asyncio.Event()
    async def inspect(_page):
        return ProductionAuthEvidence(
            current_url="https://login.1688.com/member/signin.htm",
            challenge_categories=("captcha",),
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def acquire_display(**_kwargs):
        return _RecordingLease(events, "display")

    async def acquire_profile(**_kwargs):
        return _RecordingLease(events, "profile")

    async def cleanup(_profile_dir: str):
        events.append("profile_cleanup")

    async def process_ids(_user_id: int):
        return ()

    async def observe(_value):
        events.append("observed")

    async def set_access(available: bool):
        events.append(f"interactive_access={str(available).lower()}")
        if available:
            access_enabled.set()

    async def current():
        return True

    owner = InteractiveChromeConnectOwner(
        session_factory=_FakeFactory(events),
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def scenario() -> None:
        task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                cleanup_profile=cleanup,
                profile_process_ids=process_ids,
                observe=observe,
                set_interactive_access=set_access,
                should_continue=current,
                poll_interval_seconds=60,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(access_enabled.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events[-2:] == ["profile_released", "display_released"]


def test_access_enable_failure_still_revokes_before_display_release(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        access_enable_error=True,
        observability_events=logged,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "manual_browser_startup_failed"
    assert observations == []
    assert events.index("interactive_access=true") < events.index("interactive_access=false")
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events[-2:] == ["profile_released", "display_released"]
    payloads = dict(logged)
    assert "novnc_authorized" not in payloads
    assert payloads["raw_chrome_start_failed"] == {
        "stage": "novnc_authorization",
        "exception_type": "RuntimeError",
        "sanitized_reason": "raw_chrome_novnc_authorization_failure",
        "cleanup_result": "owner_cleanup_pending",
    }
    assert "synthetic access authorization failure" not in repr(logged)


def test_failed_exact_tree_cleanup_quarantines_both_owners_and_skips_fresh_verifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            cleanup_diagnostics={
                "driver_quit_succeeded": False,
                "remaining_owned_process_ids": [701, 702],
                "cleanup_result_category": "owned_process_tree_still_running",
            },
        )

        assert outcome.status == "inconclusive"
        assert outcome.reason == "manual_browser_shutdown_failed"
        assert events.count("manual_browser_closed") == 1
        assert "fresh_verifier_started" not in events
        assert "profile_released" not in events
        assert "display_released" not in events
        key = str(
            commercial_identity.user_data_dir.expanduser().resolve(strict=False)
        )
        assert connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS[key].session is not None
    finally:
        _release_test_quarantine(commercial_identity)


def test_surviving_exact_profile_process_quarantines_locks_and_blocks_fresh_verifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            process_id_results=[(), (777,)],
        )

        assert outcome.status == "inconclusive"
        assert outcome.reason == "exact_profile_browser_still_running"
        assert "fresh_verifier_started" not in events
        assert "profile_released" not in events
        assert "display_released" not in events
        key = str(
            commercial_identity.user_data_dir.expanduser().resolve(strict=False)
        )
        assert connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS[key].session is not None
    finally:
        _release_test_quarantine(commercial_identity)


def test_viewer_drain_timeout_retries_exact_runtime_then_quarantines_ownership(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    try:
        outcome, events, _observations = _run_owner(
            monkeypatch,
            commercial_identity,
            fresh_result=_verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
            access_disable_failures=2,
        )

        assert outcome.status == "inconclusive"
        assert outcome.reason == "interactive_access_viewer_drain_failed"
        assert events.count("interactive_access=false") == 2
        assert "manual_browser_closed" not in events
        assert "fresh_verifier_started" not in events
        assert "profile_released" not in events
        assert "display_released" not in events
    finally:
        _release_test_quarantine(commercial_identity)


@pytest.mark.parametrize("process_recheck", ["remaining", "error"])
def test_quarantine_recheck_retains_leases_when_profile_process_zero_is_not_proven(
    commercial_identity,
    process_recheck: str,
) -> None:
    events: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    old_display = _RecordingLease(events, "old_display")
    old_profile = _RecordingLease(events, "old_profile")
    old_session = _FakeSession(commercial_identity, events, None)

    async def original_access(available: bool) -> None:
        assert available is False
        events.append("old_viewer_drained")

    async def original_process_ids(user_id: int) -> tuple[int, ...]:
        assert user_id == 42
        events.append("old_profile_process_recheck")
        if process_recheck == "error":
            raise RuntimeError("synthetic strict process recheck failure")
        return (777,)

    async def must_not_acquire(**_kwargs):
        raise AssertionError("retained quarantine must block normal lease acquisition")

    owner = InteractiveChromeConnectOwner(
        session_factory=object(),
        verifier=object(),
        display_lease_acquirer=must_not_acquire,
        profile_lock_acquirer=must_not_acquire,
    )

    async def scenario():
        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=old_session,
            reason="exact_profile_browser_still_running",
            set_interactive_access=original_access,
            profile_process_ids=original_process_ids,
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )
        return await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )

    try:
        outcome = asyncio.run(scenario())
        assert outcome.reason == "interactive_display_busy"
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert "old_profile_released" not in events
        assert "old_display_released" not in events
        assert events.index("old_viewer_drained") < events.index(
            "old_profile_process_recheck"
        )
        assert dict(logged)[
            "interactive_ownership_quarantine_still_retained"
        ] == {
            "retain_reason_category": "exact_profile_browser_still_running",
            "recheck_result_category": (
                "profile_process_zero_unproven"
                if process_recheck == "error"
                else "profile_processes_remain"
            ),
        }
    finally:
        _release_test_quarantine(commercial_identity)


def test_viewer_drain_quarantine_cannot_be_reclaimed_from_process_zero_alone(
    commercial_identity,
) -> None:
    events: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    old_display = _RecordingLease(events, "old_display")
    old_profile = _RecordingLease(events, "old_profile")

    class MustNotCloseSession(_FakeSession):
        async def close(self):
            raise AssertionError("session cleanup must wait for original viewer drain")

    async def original_access(available: bool) -> None:
        assert available is False
        events.append("old_viewer_drain_failed")
        raise RuntimeError("synthetic original viewer remains")

    async def process_zero_must_not_run(_user_id: int) -> tuple[int, ...]:
        raise AssertionError("process-zero cannot bypass viewer-drain proof")

    async def must_not_acquire(**_kwargs):
        raise AssertionError("retained quarantine must block normal acquisition")

    owner = InteractiveChromeConnectOwner(
        session_factory=object(),
        verifier=object(),
        display_lease_acquirer=must_not_acquire,
        profile_lock_acquirer=must_not_acquire,
    )

    async def scenario():
        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=MustNotCloseSession(commercial_identity, events, None),
            reason="interactive_access_viewer_drain_failed",
            set_interactive_access=original_access,
            profile_process_ids=process_zero_must_not_run,
            observability_logger=None,
        )
        return await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )

    try:
        outcome = asyncio.run(scenario())
        assert outcome.reason == "interactive_display_busy"
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert events.count("old_viewer_drain_failed") == 2
        assert "old_profile_released" not in events
        assert "old_display_released" not in events
        assert dict(logged)[
            "interactive_ownership_quarantine_still_retained"
        ] == {
            "retain_reason_category": "interactive_access_viewer_drain_failed",
            "recheck_result_category": "viewer_drain_unproven",
        }
    finally:
        _release_test_quarantine(commercial_identity)


def test_quarantine_recheck_requires_root_popen_reap_proof(
    commercial_identity,
) -> None:
    events: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    old_display = _RecordingLease(events, "old_display")
    old_profile = _RecordingLease(events, "old_profile")

    class UnreapedSession(_FakeSession):
        async def close(self) -> _FakeShutdownResult:
            events.append("old_session_close_retried")
            return _FakeShutdownResult(
                {
                    "remaining_owned_process_ids": (),
                    "root_popen_reaped": False,
                    "root_popen_reap_result_category": "timeout",
                }
            )

    async def must_not_recheck_processes(_user_id: int) -> tuple[int, ...]:
        raise AssertionError("root reap proof must precede profile process zero")

    async def must_not_acquire(**_kwargs):
        raise AssertionError("unreaped root must block normal acquisition")

    owner = InteractiveChromeConnectOwner(
        session_factory=object(),
        verifier=object(),
        display_lease_acquirer=must_not_acquire,
        profile_lock_acquirer=must_not_acquire,
    )

    async def scenario():
        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=UnreapedSession(commercial_identity, events, None),
            reason="owned_process_tree_still_running",
            set_interactive_access=lambda _available: asyncio.sleep(0),
            profile_process_ids=must_not_recheck_processes,
            observability_logger=None,
        )
        return await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )

    try:
        outcome = asyncio.run(scenario())
        assert outcome.reason == "interactive_display_busy"
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert "old_profile_released" not in events
        assert "old_display_released" not in events
        assert dict(logged)[
            "interactive_ownership_quarantine_still_retained"
        ] == {
            "retain_reason_category": "owned_process_tree_still_running",
            "recheck_result_category": "root_popen_reap_unproven",
        }
    finally:
        _release_test_quarantine(commercial_identity)


def test_inconclusive_lease_release_is_never_attempted_twice(
    commercial_identity,
) -> None:
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    callback_counts = {"viewer": 0, "close": 0, "process": 0}

    class ReleaseOnce:
        acquired = True

        def __init__(self, *, raises: bool = False) -> None:
            self.raises = raises
            self.release_calls = 0

        def release(self) -> None:
            self.release_calls += 1
            assert self.release_calls == 1
            if self.raises:
                raise RuntimeError("synthetic inconclusive release")

    class OldSession(_FakeSession):
        async def close(self) -> _FakeShutdownResult:
            callback_counts["close"] += 1
            return _FakeShutdownResult(None)

    old_display = ReleaseOnce(raises=True)
    old_profile = ReleaseOnce()

    async def original_access(available: bool) -> None:
        assert available is False
        callback_counts["viewer"] += 1

    async def original_process_ids(user_id: int) -> tuple[int, ...]:
        assert user_id == commercial_identity.telegram_user_id
        callback_counts["process"] += 1
        return ()

    async def must_not_acquire(**_kwargs):
        raise AssertionError("inconclusive old lease release must fail closed")

    owner = InteractiveChromeConnectOwner(
        session_factory=object(),
        verifier=object(),
        display_lease_acquirer=must_not_acquire,
        profile_lock_acquirer=must_not_acquire,
    )

    async def run_connect():
        return await owner.run(
            telegram_user_id=commercial_identity.telegram_user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
        )

    async def scenario():
        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=OldSession(commercial_identity, [], None),
            reason="owned_process_tree_still_running",
            set_interactive_access=original_access,
            profile_process_ids=original_process_ids,
            observability_logger=None,
        )
        return await run_connect(), await run_connect()

    try:
        first, second = asyncio.run(scenario())
        assert first.reason == "interactive_display_busy"
        assert second.reason == "interactive_display_busy"
        assert old_profile.release_calls == 1
        assert old_display.release_calls == 1
        assert callback_counts == {"viewer": 1, "close": 1, "process": 1}
        assert connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS[
            key
        ].lease_release_attempted is True
    finally:
        connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS.pop(key, None)


def test_recovery_does_not_touch_quarantine_for_another_display(
    commercial_identity,
) -> None:
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    events: list[str] = []
    old_display = _RecordingLease(events, "old_display")
    old_profile = _RecordingLease(events, "old_profile")

    async def must_not_recover(_available: bool) -> None:
        raise AssertionError("unrelated display quarantine must not be reclaimed")

    connect_module._retain_quarantined_interactive_ownership(
        identity=commercial_identity,
        display=":98",
        display_lease=old_display,
        profile_lease=old_profile,
        session=_FakeSession(commercial_identity, events, None),
        reason="owned_process_tree_still_running",
        set_interactive_access=must_not_recover,
        profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
        observability_logger=None,
    )
    try:
        reclaimed, interrupted = asyncio.run(
            connect_module._recover_quarantined_interactive_ownership(
                target_display=":99",
                observability_logger=None,
            )
        )
        assert reclaimed is True
        assert interrupted is False
        assert key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert events == []
    finally:
        _release_test_quarantine(commercial_identity)


def test_safe_quarantine_reclamation_releases_once_before_new_owner_starts(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []
    observations: list[InteractiveConnectObservation] = []
    key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
    old_display = _RecordingLease(events, "old_display")
    old_profile = _RecordingLease(events, "old_profile")

    class OldSession(_FakeSession):
        async def close(self) -> _FakeShutdownResult:
            events.append("old_session_close_retried")
            return _FakeShutdownResult(
                {
                    "remaining_owned_process_ids": (),
                    "root_popen_reaped": True,
                    "root_popen_reap_result_category": "reaped",
                }
            )

    old_session = OldSession(commercial_identity, events, None)

    async def original_access(available: bool) -> None:
        assert available is False
        events.append("old_viewer_drained")

    async def original_process_ids(user_id: int) -> tuple[int, ...]:
        assert user_id == 42
        events.append("old_profile_process_zero")
        return ()

    async def acquire_display(**kwargs):
        assert kwargs["display"] == ":99"
        assert events.count("old_display_released") == 1
        events.append("new_display_acquired")
        return _RecordingLease(events, "new_display")

    async def acquire_profile(**kwargs):
        assert kwargs["telegram_user_id"] == 42
        assert events.count("old_profile_released") == 1
        events.append("new_profile_acquired")
        return _RecordingLease(events, "new_profile")

    class NewFactory:
        def __init__(self) -> None:
            self.open_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == commercial_identity
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            assert events.count("old_display_released") == 1
            assert events.count("old_profile_released") == 1
            self.open_calls += 1
            events.append("new_chrome_owner_started")
            return _FakeSession(identity, events, None)

    factory = NewFactory()

    async def inspect(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=acquire_display,
        profile_lock_acquirer=acquire_profile,
    )

    async def set_new_access(available: bool) -> None:
        events.append(f"new_interactive_access={str(available).lower()}")

    async def new_process_ids(_user_id: int) -> tuple[int, ...]:
        events.append("new_profile_process_check")
        return ()

    async def scenario():
        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=old_session,
            reason="owned_process_tree_still_running",
            set_interactive_access=original_access,
            profile_process_ids=original_process_ids,
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )
        return await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=new_process_ids,
            observe=lambda value: asyncio.sleep(0, result=observations.append(value)),
            set_interactive_access=set_new_access,
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            display_wait_seconds=0,
            observability_logger=lambda event, fields: logged.append(
                (event, dict(fields))
            ),
        )

    try:
        outcome = asyncio.run(scenario())
        assert outcome.status == "verified"
        assert len(observations) == 1
        assert factory.open_calls == 1
        assert key not in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert events.count("old_profile_released") == 1
        assert events.count("old_display_released") == 1
        assert events.index("old_viewer_drained") < events.index(
            "old_session_close_retried"
        )
        assert events.index("old_session_close_retried") < events.index(
            "old_profile_process_zero"
        )
        assert events.index("old_profile_process_zero") < events.index(
            "old_profile_released"
        )
        assert events.index("old_display_released") < events.index(
            "new_display_acquired"
        )
        assert events.index("new_profile_acquired") < events.index(
            "new_chrome_owner_started"
        )
        payloads = dict(logged)
        assert payloads["interactive_ownership_quarantined"] == {
            "retain_reason_category": "owned_process_tree_still_running"
        }
        assert payloads[
            "interactive_ownership_quarantine_safely_reclaimed"
        ] == {"retain_reason_category": "owned_process_tree_still_running"}
    finally:
        _release_test_quarantine(commercial_identity)


def test_concurrent_connects_after_reclamation_cannot_start_two_chrome_owners(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SUPPLIER_1688_DISPLAY_LEASE_ROOT",
        str(tmp_path / "display-leases"),
    )
    events: list[str] = []
    recovery_started = asyncio.Event()
    allow_recovery = asyncio.Event()
    open_started = asyncio.Event()
    allow_open = asyncio.Event()
    recovery_calls = 0

    async def inspect(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    class BlockingFactory:
        def __init__(self) -> None:
            self.open_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity.telegram_user_id in {43, 44}
            assert display == ":99"
            assert landing_url == INTERACTIVE_1688_LANDING_URL
            self.open_calls += 1
            events.append("new_chrome_owner_started")
            open_started.set()
            await allow_open.wait()
            return _FakeSession(identity, events, None)

    factory = BlockingFactory()

    class PerUserVerifier:
        async def verify(self, **kwargs):
            identity = resolve_browser_profile_identity(kwargs["telegram_user_id"])
            return _verification(
                identity,
                "connected",
                "buyer_workspace_authenticated",
            )

    owner = InteractiveChromeConnectOwner(
        session_factory=factory,
        verifier=PerUserVerifier(),
        display_lease_acquirer=connect_module.acquire_interactive_1688_display_lease,
        profile_lock_acquirer=connect_module.acquire_1688_browser_profile_lock,
    )

    async def run_connect(telegram_user_id: int):
        return await owner.run(
            telegram_user_id=telegram_user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.01,
            display=":99",
            display_wait_seconds=0,
        )

    async def scenario() -> tuple[InteractiveConnectOutcome, InteractiveConnectOutcome]:
        nonlocal recovery_calls
        old_display_inner = await connect_module.acquire_interactive_1688_display_lease(
            display=":99",
            wait_seconds=0,
        )
        old_profile_inner = await connect_module.acquire_1688_browser_profile_lock(
            telegram_user_id=42,
            wait_seconds=0,
        )
        assert old_display_inner.acquired and old_profile_inner.acquired

        class ReleaseOnce:
            acquired = True

            def __init__(self, lease, name: str) -> None:
                self.lease = lease
                self.name = name
                self.release_calls = 0

            def release(self) -> None:
                self.release_calls += 1
                assert self.release_calls == 1
                events.append(f"{self.name}_released")
                self.lease.release()

        old_display = ReleaseOnce(old_display_inner, "old_display")
        old_profile = ReleaseOnce(old_profile_inner, "old_profile")

        class OldSession(_FakeSession):
            async def close(self) -> _FakeShutdownResult:
                events.append("old_session_closed")
                return _FakeShutdownResult(None)

        async def recover_original_access(available: bool) -> None:
            nonlocal recovery_calls
            assert available is False
            recovery_calls += 1
            recovery_started.set()
            await allow_recovery.wait()

        async def old_profile_process_ids(user_id: int) -> tuple[int, ...]:
            assert user_id == 42
            events.append("old_profile_process_zero")
            return ()

        connect_module._retain_quarantined_interactive_ownership(
            identity=commercial_identity,
            display=":99",
            display_lease=old_display,
            profile_lease=old_profile,
            session=OldSession(commercial_identity, events, None),
            reason="owned_process_tree_still_running",
            set_interactive_access=recover_original_access,
            profile_process_ids=old_profile_process_ids,
            observability_logger=None,
        )
        key = str(commercial_identity.user_data_dir.expanduser().resolve(strict=False))
        first = asyncio.create_task(run_connect(43))
        await asyncio.wait_for(recovery_started.wait(), timeout=1)
        recovery_task = connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS[
            key
        ].recovery_task
        assert recovery_task is not None and not recovery_task.done()
        second = asyncio.create_task(run_connect(44))
        await asyncio.sleep(0)
        assert (
            connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS[key].recovery_task
            is recovery_task
        )
        allow_recovery.set()
        await asyncio.wait_for(open_started.wait(), timeout=1)
        done, pending = await asyncio.wait(
            {first, second},
            timeout=1,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert len(done) == 1
        busy = next(iter(done)).result()
        assert busy.reason == "interactive_display_busy"
        assert len(pending) == 1
        allow_open.set()
        successful = await asyncio.wait_for(next(iter(pending)), timeout=1)
        assert recovery_calls == 1
        assert old_display.release_calls == 1
        assert old_profile.release_calls == 1
        assert events.count("old_session_closed") == 1
        assert events.count("old_profile_process_zero") == 2
        return busy, successful

    try:
        busy, successful = asyncio.run(scenario())
        assert busy.status == "inconclusive"
        assert successful.status == "verified"
        assert factory.open_calls == 1
        assert events.count("new_chrome_owner_started") == 1
    finally:
        _release_test_quarantine(commercial_identity)


def test_quarantined_residual_owner_blocks_a_new_display_and_profile_acquisition(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    monkeypatch.setenv(
        "SUPPLIER_1688_DISPLAY_LEASE_ROOT",
        str(tmp_path / "display-leases"),
    )

    async def inspect(_page):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    owner = InteractiveChromeConnectOwner(
        session_factory=_FakeFactory(
            events,
            cleanup_diagnostics={
                "driver_quit_succeeded": False,
                "remaining_owned_process_ids": [901],
            },
        ),
        verifier=_FakeVerifier(
            events,
            _verification(
                commercial_identity,
                "connected",
                "buyer_workspace_authenticated",
            ),
        ),
        display_lease_acquirer=connect_module.acquire_interactive_1688_display_lease,
        profile_lock_acquirer=connect_module.acquire_1688_browser_profile_lock,
    )

    async def scenario():
        outcome = await owner.run(
            telegram_user_id=42,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            login_url=INTERACTIVE_1688_LANDING_URL,
            cleanup_profile=lambda _path: asyncio.sleep(0),
            profile_process_ids=lambda _user_id: asyncio.sleep(0, result=()),
            observe=lambda _value: asyncio.sleep(0),
            set_interactive_access=lambda _available: asyncio.sleep(0),
            should_continue=lambda: asyncio.sleep(0, result=True),
            poll_interval_seconds=0.05,
            display=":99",
            display_wait_seconds=0,
        )

        async def acquire_display_again():
            return await connect_module.acquire_interactive_1688_display_lease(
                display=":99",
                wait_seconds=0,
            )

        async def acquire_profile_again():
            return await connect_module.acquire_1688_browser_profile_lock(
                telegram_user_id=42,
                wait_seconds=0,
            )

        display_again, profile_again = await asyncio.gather(
            asyncio.create_task(acquire_display_again()),
            asyncio.create_task(acquire_profile_again()),
        )
        return outcome, display_again, profile_again

    try:
        outcome, display_again, profile_again = asyncio.run(scenario())
        assert outcome.reason == "manual_browser_shutdown_failed"
        assert display_again.acquired is False
        assert profile_again.acquired is False
        assert "fresh_verifier_started" not in events
    finally:
        _release_test_quarantine(commercial_identity)


def test_repeated_cancellation_during_close_cannot_release_locks_before_zero_proof(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    events: list[str] = []

    async def inspect(_page):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    monkeypatch.setattr(connect_module, "inspect_playwright_auth_evidence", inspect)

    async def scenario() -> None:
        close_started = asyncio.Event()
        permit_close = asyncio.Event()

        class BlockingSession(_FakeSession):
            async def close(self) -> _FakeShutdownResult:
                events.append("manual_browser_close_started")
                close_started.set()
                await permit_close.wait()
                events.append("manual_browser_closed")
                return _FakeShutdownResult(None)

        class BlockingFactory(_FakeFactory):
            async def open(self, identity, *, display: str, landing_url: str):
                assert display == ":99"
                assert landing_url == INTERACTIVE_1688_LANDING_URL
                events.append("manual_open_raw_chrome")
                return BlockingSession(identity, events, None)

        async def acquire_display(**_kwargs):
            events.append("display_acquired")
            return _RecordingLease(events, "display")

        async def acquire_profile(**_kwargs):
            events.append("profile_acquired")
            return _RecordingLease(events, "profile")

        async def set_access(available: bool):
            events.append(f"interactive_access={str(available).lower()}")

        async def process_ids(_user_id: int):
            events.append("profile_process_check")
            return ()

        owner = InteractiveChromeConnectOwner(
            session_factory=BlockingFactory(events),
            verifier=_FakeVerifier(
                events,
                _verification(
                    commercial_identity,
                    "connected",
                    "buyer_workspace_authenticated",
                ),
            ),
            display_lease_acquirer=acquire_display,
            profile_lock_acquirer=acquire_profile,
        )
        task = asyncio.create_task(
            owner.run(
                telegram_user_id=42,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                login_url=INTERACTIVE_1688_LANDING_URL,
                cleanup_profile=lambda _path: asyncio.sleep(0),
                profile_process_ids=process_ids,
                observe=lambda _value: asyncio.sleep(0),
                set_interactive_access=set_access,
                should_continue=lambda: asyncio.sleep(0, result=True),
                poll_interval_seconds=0.05,
                display=":99",
                display_wait_seconds=0,
            )
        )
        await asyncio.wait_for(close_started.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert "profile_released" not in events
        assert "display_released" not in events
        permit_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert events.index("interactive_access=false") < events.index(
        "manual_browser_close_started"
    )
    assert events.index("manual_browser_closed") < events.index("profile_released")
    assert events[-2:] == ["profile_released", "display_released"]
    assert "fresh_verifier_started" not in events
