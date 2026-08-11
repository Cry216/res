from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import app.services.uc_connect_service as connect_module
from app.browser.profile_identity import resolve_browser_profile_identity
from app.browser.uc_profile_session import UcProfileSession
from app.services.production_1688_auth_service import (
    ProductionAuthEvidence,
    ProductionAuthVerificationResult,
)
from app.services.uc_connect_service import UcInteractiveConnectOwner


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


class _FakeDriver:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def get(self, url: str) -> None:
        assert url == "https://login.1688.com/member/signin.htm"
        self.events.append("login_navigated")

    def get_screenshot_as_png(self) -> bytes:
        self.events.append("screenshot_captured")
        return b"synthetic-png"


class _FakeFactory:
    def __init__(self, events: list[str], *, startup_error: bool = False) -> None:
        self.events = events
        self.startup_error = startup_error

    def open(self, identity, *, headless: bool):
        self.events.append(f"manual_open_headless={headless}")
        if self.startup_error:
            raise RuntimeError("synthetic startup failure")
        driver = _FakeDriver(self.events)

        def close(_driver) -> None:
            self.events.append("manual_browser_closed")

        return UcProfileSession(identity=identity, driver=driver, _close_callback=close)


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

    def inspect(_driver):
        events.append("warm_inspected")
        if inspect_error:
            raise RuntimeError("synthetic observation failure")
        return evidence.pop(0)

    monkeypatch.setattr(connect_module, "inspect_uc_auth_evidence", inspect)

    async def acquire_display(**kwargs):
        assert kwargs == {"display": ":99", "wait_seconds": 0}
        events.append("display_acquired")
        return _RecordingLease(events, "display")

    async def acquire_profile(**kwargs):
        assert kwargs == {"telegram_user_id": 42, "wait_seconds": 0}
        events.append("profile_acquired")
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

    owner = UcInteractiveConnectOwner(
        session_factory=_FakeFactory(events, startup_error=startup_error),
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
            login_url="https://login.1688.com/member/signin.htm",
            cleanup_profile=cleanup,
            profile_process_ids=process_ids,
            observe=observe,
            set_interactive_access=set_interactive_access,
            should_continue=current,
            poll_interval_seconds=0.05,
            display=":99",
            display_wait_seconds=0,
            graceful_close_wait_seconds=graceful_close_wait_seconds,
        )

    return asyncio.run(scenario()), events, observations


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
    assert events.index("login_navigated") < events.index("interactive_access=true")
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
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        startup_error=True,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "manual_browser_startup_failed"
    assert observations == []
    assert "fresh_verifier_started" not in events
    assert events[-2:] == ["profile_released", "display_released"]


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
    assert "manual_open_headless=False" not in events
    assert events[-1] == "display_released"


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
        process_id_results=[(701,), ()],
        graceful_close_wait_seconds=1,
    )

    assert outcome.status == "verified"
    checks = [index for index, event in enumerate(events) if event == "profile_process_check"]
    assert len(checks) == 2
    assert events.index("manual_browser_closed") < checks[0] < checks[1]
    assert checks[1] < events.index("fresh_verifier_started")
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
    monkeypatch.setattr(
        connect_module,
        "inspect_uc_auth_evidence",
        lambda _driver: ProductionAuthEvidence(
            current_url="https://login.1688.com/member/signin.htm",
            challenge_categories=("captcha",),
        ),
    )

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

    owner = UcInteractiveConnectOwner(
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
                login_url="https://login.1688.com/member/signin.htm",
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
    outcome, events, observations = _run_owner(
        monkeypatch,
        commercial_identity,
        fresh_result=_verification(
            commercial_identity,
            "connected",
            "buyer_workspace_authenticated",
        ),
        access_enable_error=True,
    )

    assert outcome.status == "inconclusive"
    assert outcome.reason == "manual_browser_startup_failed"
    assert observations == []
    assert events.index("interactive_access=true") < events.index("interactive_access=false")
    assert events.index("interactive_access=false") < events.index("manual_browser_closed")
    assert events[-2:] == ["profile_released", "display_released"]
