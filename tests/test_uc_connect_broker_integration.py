from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app.services.user_1688_auth_browser_service as broker_module
import app.services.uc_connect_service as connect_module
from app.api.routes import auth_1688 as auth_route
from app.browser.profile_identity import resolve_browser_profile_identity
from app.services.production_1688_auth_service import (
    ProductionAuthApplyResult,
    ProductionAuthEvidence,
    ProductionAuthVerificationResult,
)
from app.services.interactive_connect_access import (
    InteractiveConnectAccessRegistry,
    interactive_connect_access_registry,
)
from app.services.uc_connect_service import (
    InteractiveChromeConnectOwner,
    InteractiveConnectObservation,
    InteractiveConnectOutcome,
)
from app.services.user_1688_auth_browser_service import (
    AuthBrowserQrRefreshError,
    AuthBrowserStatusView,
    User1688AuthBrowserBroker,
)


@pytest.fixture
def commercial_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = tmp_path / "browser_profiles_commercial"
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))
    monkeypatch.delenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", raising=False)
    return resolve_browser_profile_identity(42)


def _verification(identity, status: str, reason: str):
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


def _runtime(identity):
    return broker_module._AuthBrowserRuntime(
        auth_session_id=501,
        telegram_user_id=identity.telegram_user_id,
        profile_dir=identity.user_data_dir,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        status="browser_starting",
        connect_engine="raw_chrome",
        interactive_display=":99",
    )


def test_commercial_connect_defaults_to_raw_chrome_with_playwright_rollback_only(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert broker_module._connect_engine_for_user(42) == "raw_chrome"
    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "uc")
    assert broker_module._connect_engine_for_user(42) == "raw_chrome"
    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "playwright")
    assert broker_module._connect_engine_for_user(42) == "playwright"
    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "unknown")
    with pytest.raises(ValueError, match="commercial_1688_connect_engine_invalid"):
        broker_module._connect_engine_for_user(42)


def test_warm_raw_chrome_success_is_pending_until_fresh_verifier_is_applied(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_seen = asyncio.Event()
    continue_owner = asyncio.Event()
    verification = _verification(
        commercial_profile,
        "connected",
        "buyer_workspace_authenticated",
    )

    class FakeOwner:
        async def run(self, **kwargs):
            assert kwargs["telegram_user_id"] == 42
            assert kwargs["login_url"] == "https://www.1688.com/"
            await kwargs["set_interactive_access"](True)
            viewer = await interactive_connect_access_registry.register_connection(501)
            assert viewer is not None

            async def close_viewer_when_revoked() -> None:
                await viewer.revoked.wait()
                await viewer.release()

            viewer_task = asyncio.create_task(close_viewer_when_revoked())
            await kwargs["observe"](
                InteractiveConnectObservation(
                    verification=verification,
                    screenshot_png=b"synthetic",
                )
            )
            warm_seen.set()
            await continue_owner.wait()
            await kwargs["set_interactive_access"](False)
            await viewer_task
            return InteractiveConnectOutcome(
                identity=commercial_profile,
                status="verified",
                reason=verification.reason,
                verification=verification,
                warm_authenticated=True,
                browser_cleanup_succeeded=True,
            )

    broker = User1688AuthBrowserBroker(interactive_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(True, "connected", value.reason)

    async def forbidden_playwright(_runtime):
        raise AssertionError("commercial Connect must not launch the legacy Playwright path")

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    monkeypatch.setattr(broker, "_run_playwright", forbidden_playwright)

    async def scenario() -> None:
        task = asyncio.create_task(broker._run(runtime))
        await asyncio.wait_for(warm_seen.wait(), timeout=1)
        assert runtime.status == "workspace_verification_pending"
        assert runtime.interactive_access_authorized is True
        assert runtime.login_detection_reason == "manual_chrome_authenticated_fresh_verification_pending"
        assert runtime.status != "connected"
        continue_owner.set()
        await asyncio.wait_for(task, timeout=1)
        assert runtime.status == "connected"
        assert runtime.interactive_access_authorized is False
        assert runtime.login_detection_reason == "fresh_production_uc_verification_succeeded"

    asyncio.run(scenario())


def test_commercial_manual_connect_constructs_raw_chrome_owner_without_uc() -> None:
    owner = InteractiveChromeConnectOwner()
    source = inspect.getsource(User1688AuthBrowserBroker._run_commercial_raw_chrome)

    assert owner._session_factory.__class__.__name__ == "ChromeProcessSessionFactory"
    assert "ProductionUcProfileSessionFactory" not in source
    assert "UcInteractiveConnectOwner" not in source
    assert "undetected_chromedriver" not in source


@pytest.mark.parametrize("interactive_display", [":98", ":100", "", " :99 "])
def test_broker_runtime_refuses_interactive_authorization_outside_exact_display_99(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
    interactive_display: str,
) -> None:
    errors: list[str] = []

    class FakeOwner:
        async def run(self, **kwargs):
            try:
                await kwargs["set_interactive_access"](True)
            except RuntimeError as exc:
                errors.append(str(exc))
            else:
                raise AssertionError("wrong display must not authorize interactive access")
            return InteractiveConnectOutcome(
                identity=commercial_profile,
                status="cancelled",
                reason="synthetic_cancelled",
            )

    class RegistryMustNotAuthorize:
        async def authorize(self, _auth_session_id: int) -> bool:
            raise AssertionError("wrong display must fail before registry authorization")

    monkeypatch.setattr(
        broker_module,
        "interactive_connect_access_registry",
        RegistryMustNotAuthorize(),
    )
    broker = User1688AuthBrowserBroker(interactive_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    runtime.interactive_display = interactive_display
    broker._runtimes[runtime.auth_session_id] = runtime

    asyncio.run(broker._run(runtime))
    assert errors == ["interactive_access_display_mismatch"]
    assert runtime.interactive_access_authorized is False


@pytest.mark.parametrize("reason", ["login_required", "qr_login"])
def test_fresh_uc_auth_loss_maps_runtime_to_not_connected(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.error.auth_1688")
    verification = _verification(commercial_profile, "reauth_required", reason)

    class FakeOwner:
        async def run(self, **_kwargs):
            return InteractiveConnectOutcome(
                identity=commercial_profile,
                status="reauth_required",
                reason=reason,
                verification=verification,
                warm_authenticated=True,
                browser_cleanup_succeeded=True,
            )

    broker = User1688AuthBrowserBroker(interactive_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(True, "reauth_required", reason)

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    asyncio.run(broker._run(runtime))

    assert runtime.status == "login_required"
    assert runtime.login_detection_reason == reason
    assert '"event":"manual_to_fresh_auth_handoff_result"' in caplog.text
    assert '"final_public_status":"login_required"' in caplog.text
    assert '"db_demotion_applied":true' in caplog.text


def test_fresh_uc_infrastructure_failure_stays_pending_and_does_not_demote(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verification = _verification(commercial_profile, "inconclusive", "startup_failed")

    class FakeOwner:
        async def run(self, **_kwargs):
            return InteractiveConnectOutcome(
                identity=commercial_profile,
                status="inconclusive",
                reason="startup_failed",
                verification=verification,
                warm_authenticated=True,
                browser_cleanup_succeeded=True,
            )

    broker = User1688AuthBrowserBroker(interactive_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(False, "inconclusive", value.reason)

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    asyncio.run(broker._run(runtime))

    assert runtime.status == "workspace_verification_pending"
    assert runtime.login_detection_reason == "startup_failed"


def test_raw_chrome_runtime_rejects_legacy_automated_qr_controls(
    commercial_profile,
) -> None:
    blocker = asyncio.Event()

    async def scenario() -> None:
        task = asyncio.create_task(blocker.wait())
        broker = User1688AuthBrowserBroker()
        runtime = _runtime(commercial_profile)
        runtime.task = task
        runtime.status = "waiting_for_scan"
        broker._runtimes[runtime.auth_session_id] = runtime
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(commercial_profile.user_data_dir),
            status="waiting_for_login",
            last_error=None,
            is_expired=False,
        )
        try:
            with pytest.raises(AuthBrowserQrRefreshError) as exc_info:
                await broker.refresh_qr_for_session(session)
            assert exc_info.value.code == "manual_interaction_required"
            with pytest.raises(AuthBrowserQrRefreshError) as fresh_exc:
                await broker.start_fresh_qr_login_for_session(session)
            assert fresh_exc.value.code == "manual_interaction_required"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_raw_chrome_manual_check_requests_retry_on_existing_runtime(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocker = asyncio.Event()

    async def scenario() -> None:
        task = asyncio.create_task(blocker.wait())
        broker = User1688AuthBrowserBroker()
        runtime = _runtime(commercial_profile)
        runtime.task = task
        runtime.status = "waiting_for_scan"
        broker._runtimes[runtime.auth_session_id] = runtime
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(runtime.profile_dir),
            status="waiting_for_login",
            last_error=None,
            is_expired=False,
        )

        async def current(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            assert transition is None
            return runtime

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        try:
            assert runtime.controller_retry_requested.is_set() is False
            status = await broker.check_login_for_session(session)
            assert status.status == "waiting_for_scan"
            assert status.runtime_active is True
            assert runtime.controller_retry_requested.is_set() is True
            assert runtime.task is task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_raw_chrome_connect_page_uses_session_derived_protected_novnc_path() -> None:
    status = AuthBrowserStatusView(
        auth_session_id=42,
        status="waiting_for_scan",
        screenshot_available=True,
        runtime_active=True,
        connect_engine="raw_chrome",
        interactive_display=":99",
        interactive_access_authorized=True,
    )
    payload = auth_route._status_payload(status)
    html = auth_route._auth_browser_page(
        raw_token="do-not-embed-this-token",
        masked_profile="client_****0042",
        initial_status=status.status,
        screenshot_available=True,
        runtime_active=True,
        connect_engine="raw_chrome",
        interactive_display=":99",
        interactive_access_authorized=True,
    )

    assert payload["connect_engine"] == "raw_chrome"
    assert payload["interactive_browser"] is True
    assert payload["interactive_access_authorized"] is True
    assert payload["remote_desktop_mode"] == "external_protected_novnc"
    assert "живой экран настоящего браузера" in html
    assert "Бот не видит и не хранит твой пароль" in html
    assert "desktop/vnc.html" in html
    assert "novnc-websocket" in html
    assert "do-not-embed-this-token" not in html
    assert "ws://" not in html
    assert "wss://" not in html
    assert "password" not in html.casefold()


def test_application_code_does_not_emit_shared_vnc_credentials() -> None:
    application_root = Path(__file__).resolve().parents[1] / "app"
    application_source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in application_root.rglob("*.py")
    ).casefold()

    assert "/home/bot1688/.vnc/passwd" not in application_source
    assert "-rfbauth" not in application_source


def test_novnc_authorization_requires_active_session_display_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_tokens: list[str] = []

    async def accessible(raw_token: str):
        seen_tokens.append(raw_token)
        return SimpleNamespace(
            id=501,
            telegram_user_id=42,
            profile_dir="C:/profiles/client_42",
        )

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", accessible)

    async def scenario() -> None:
        async def authorized(_session):
            return AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="raw_chrome",
                interactive_display=":99",
                interactive_access_authorized=True,
                telegram_user_id=42,
                profile_dir="C:/profiles/client_42",
            )

        monkeypatch.setattr(auth_route, "_get_runtime_state", authorized)
        response = await auth_route.authorize_1688_novnc_session("session-capability")
        assert response.status_code == 204

        for status in (
            AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="raw_chrome",
                interactive_display=":99",
                interactive_access_authorized=False,
                telegram_user_id=42,
                profile_dir="C:/profiles/client_42",
            ),
            AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="playwright",
                interactive_access_authorized=True,
                telegram_user_id=42,
                profile_dir="C:/profiles/client_42",
            ),
            AuthBrowserStatusView(
                auth_session_id=999,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="raw_chrome",
                interactive_display=":99",
                interactive_access_authorized=True,
                telegram_user_id=42,
                profile_dir="C:/profiles/client_42",
            ),
            AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="raw_chrome",
                interactive_display=":99",
                interactive_access_authorized=True,
                telegram_user_id=43,
                profile_dir="C:/profiles/client_42",
            ),
            AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="raw_chrome",
                interactive_display=":99",
                interactive_access_authorized=True,
                telegram_user_id=42,
                profile_dir="C:/profiles/client_99",
            ),
            *(
                AuthBrowserStatusView(
                    auth_session_id=501,
                    status="waiting_for_scan",
                    screenshot_available=True,
                    runtime_active=True,
                    connect_engine="raw_chrome",
                    interactive_display=display,
                    interactive_access_authorized=True,
                    telegram_user_id=42,
                    profile_dir="C:/profiles/client_42",
                )
                for display in (":98", ":100", "", " :99 ")
            ),
        ):
            async def denied(_session, value=status):
                return value

            monkeypatch.setattr(auth_route, "_get_runtime_state", denied)
            with pytest.raises(HTTPException) as exc_info:
                await auth_route.authorize_1688_novnc_session("session-capability")
            assert exc_info.value.status_code == 403

    asyncio.run(scenario())
    assert seen_tokens == ["session-capability"] * 10


def test_novnc_relay_closes_downstream_immediately_when_session_is_revoked() -> None:
    class FakeWebSocket:
        def __init__(self) -> None:
            self.closed_codes: list[int] = []
            self.receive_blocker = asyncio.Event()

        async def receive(self):
            await self.receive_blocker.wait()
            return {"type": "websocket.disconnect"}

        async def send_bytes(self, _value: bytes) -> None:
            raise AssertionError("no upstream payload expected")

        async def send_text(self, _value: str) -> None:
            raise AssertionError("no upstream payload expected")

        async def close(self, *, code: int) -> None:
            self.closed_codes.append(code)

    class FakeUpstream:
        def __init__(self) -> None:
            self.closed = False
            self.iter_blocker = asyncio.Event()

        def __aiter__(self):
            return self

        async def __anext__(self):
            await self.iter_blocker.wait()
            raise StopAsyncIteration

        async def send_bytes(self, _value: bytes) -> None:
            raise AssertionError("no downstream payload expected")

        async def send_str(self, _value: str) -> None:
            raise AssertionError("no downstream payload expected")

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> None:
        websocket = FakeWebSocket()
        upstream = FakeUpstream()
        revoked = asyncio.Event()
        task = asyncio.create_task(
            auth_route._relay_revocable_novnc_websocket(
                websocket,  # type: ignore[arg-type]
                upstream,  # type: ignore[arg-type]
                revoked=revoked,
            )
        )
        await asyncio.sleep(0)
        revoked.set()
        await asyncio.wait_for(task, timeout=1)
        assert websocket.closed_codes == [1008]
        assert upstream.closed is True

    asyncio.run(scenario())


def test_stubborn_old_viewer_blocks_authorizing_the_next_connect_runtime() -> None:
    async def scenario() -> None:
        registry = InteractiveConnectAccessRegistry()
        assert await registry.authorize(501) is True
        old_viewer = await registry.register_connection(501)
        assert old_viewer is not None

        assert await registry.revoke_and_wait(501, wait_seconds=0) is False
        assert await registry.connection_count(501) == 1
        assert await registry.authorize(502) is False

        await old_viewer.release()
        assert await registry.connection_count(501) == 0
        assert await registry.authorize(502) is True
        assert await registry.revoke_and_wait(502, wait_seconds=0) is True

    asyncio.run(scenario())


def test_pruned_cross_user_quarantine_drains_original_viewer_before_new_connect(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_identity = commercial_profile
    new_identity = resolve_browser_profile_identity(43)
    old_key = str(old_identity.user_data_dir.expanduser().resolve(strict=False))
    registry = InteractiveConnectAccessRegistry()
    events: list[str] = []

    class OnceLease:
        acquired = True

        def __init__(self, name: str) -> None:
            self.name = name
            self.release_calls = 0

        def release(self) -> None:
            self.release_calls += 1
            if self.release_calls != 1:
                raise AssertionError(f"{self.name} released more than once")
            events.append(f"{self.name}_released")

    class SuccessfulShutdown:
        cleanup_succeeded = True
        root_process_reaped = True
        remaining_owned_process_ids: tuple[int, ...] = ()

        def as_diagnostics(self) -> dict[str, object]:
            return {
                "remaining_owned_process_ids": (),
                "root_popen_reaped": True,
            }

    class IdempotentLease:
        acquired = True

        def __init__(self, name: str) -> None:
            self.name = name
            self.released = False

        def release(self) -> None:
            if self.released:
                return
            self.released = True
            events.append(f"{self.name}_released")

    class OldSession:
        async def close(self) -> SuccessfulShutdown:
            events.append("old_session_closed")
            return SuccessfulShutdown()

    old_display = OnceLease("old_display")
    old_profile = OnceLease("old_profile")
    viewer_task: asyncio.Task[None] | None = None

    class QuarantiningOwner:
        async def run(self, **kwargs):
            nonlocal viewer_task
            assert kwargs["telegram_user_id"] == old_identity.telegram_user_id
            await kwargs["set_interactive_access"](True)
            old_viewer = await registry.register_connection(501)
            assert old_viewer is not None

            async def close_original_viewer_when_revoked() -> None:
                await old_viewer.revoked.wait()
                events.append("old_viewer_revoked")
                await old_viewer.release()
                events.append("old_viewer_drained")

            viewer_task = asyncio.create_task(close_original_viewer_when_revoked())
            connect_module._retain_quarantined_interactive_ownership(
                identity=old_identity,
                display=":99",
                display_lease=old_display,
                profile_lease=old_profile,
                session=OldSession(),  # type: ignore[arg-type]
                reason="owned_process_tree_still_running",
                set_interactive_access=kwargs["set_interactive_access"],
                profile_process_ids=kwargs["profile_process_ids"],
                observability_logger=None,
            )
            return InteractiveConnectOutcome(
                identity=old_identity,
                status="inconclusive",
                reason="manual_browser_shutdown_failed",
                warm_authenticated=True,
            )

    class NewSession:
        def __init__(self) -> None:
            self.identity = new_identity
            self.page = object()

        async def screenshot(self) -> bytes:
            return b"synthetic"

        async def close(self) -> SuccessfulShutdown:
            events.append("new_session_closed")
            return SuccessfulShutdown()

    class NewFactory:
        def __init__(self) -> None:
            self.open_calls = 0

        async def open(self, identity, *, display: str, landing_url: str):
            assert identity == new_identity
            assert display == ":99"
            assert landing_url == "https://www.1688.com/"
            assert old_key not in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
            assert old_display.release_calls == 1
            assert old_profile.release_calls == 1
            self.open_calls += 1
            events.append("new_chrome_owner_started")
            return NewSession()

    class NewVerifier:
        async def verify(self, **kwargs):
            assert kwargs["telegram_user_id"] == new_identity.telegram_user_id
            return _verification(
                new_identity,
                "connected",
                "buyer_workspace_authenticated",
            )

    new_display = IdempotentLease("new_display")
    new_profile = IdempotentLease("new_profile")
    new_factory = NewFactory()

    async def acquire_new_display(**kwargs):
        assert kwargs["display"] == ":99"
        assert old_display.release_calls == 1
        events.append("new_display_acquired")
        return new_display

    async def acquire_new_profile(**kwargs):
        assert kwargs["telegram_user_id"] == new_identity.telegram_user_id
        assert old_profile.release_calls == 1
        events.append("new_profile_acquired")
        return new_profile

    async def inspect_new_page(_page, **_kwargs):
        return ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-买家工作台",
            body_text="买家工作台 我的1688 我的订单",
        )

    async def strict_profile_process_ids(user_id: int) -> tuple[int, ...]:
        events.append(f"profile_process_zero_{user_id}")
        return ()

    monkeypatch.setattr(broker_module, "interactive_connect_access_registry", registry)
    monkeypatch.setattr(
        broker_module,
        "_profile_process_ids_strict",
        strict_profile_process_ids,
    )
    monkeypatch.setattr(
        connect_module,
        "inspect_playwright_auth_evidence",
        inspect_new_page,
    )

    broker = User1688AuthBrowserBroker(interactive_connect_owner=QuarantiningOwner())
    old_runtime = _runtime(old_identity)
    broker._runtimes[old_runtime.auth_session_id] = old_runtime

    async def guarded_current(runtime, _transition, *_args, **_kwargs):
        return (
            runtime
            if broker._runtimes.get(runtime.auth_session_id) is runtime
            else None
        )

    async def apply(_runtime, verification):
        return ProductionAuthApplyResult(True, "connected", verification.reason)

    monkeypatch.setattr(broker, "_guarded_transition", guarded_current)
    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)

    async def scenario() -> None:
        old_task = asyncio.create_task(broker._run(old_runtime))
        old_runtime.task = old_task
        await old_task
        assert old_key in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert old_runtime.interactive_access_authorized is True

        old_runtime.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        async with broker._lock:
            broker._prune_finished_locked()
        assert old_runtime.auth_session_id not in broker._runtimes

        broker._interactive_connect_owner = InteractiveChromeConnectOwner(
            session_factory=new_factory,
            verifier=NewVerifier(),
            display_lease_acquirer=acquire_new_display,
            profile_lock_acquirer=acquire_new_profile,
        )
        new_runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=502,
            telegram_user_id=new_identity.telegram_user_id,
            profile_dir=new_identity.user_data_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="browser_starting",
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[new_runtime.auth_session_id] = new_runtime
        new_task = asyncio.create_task(broker._run(new_runtime))
        new_runtime.task = new_task
        await asyncio.wait_for(new_task, timeout=1)
        assert viewer_task is not None
        await asyncio.wait_for(viewer_task, timeout=1)

        assert old_runtime.auth_session_id not in broker._runtimes
        assert old_runtime.interactive_access_authorized is True
        assert old_key not in connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS
        assert await registry.connection_count(old_runtime.auth_session_id) == 0
        assert new_runtime.status == "connected"

    try:
        asyncio.run(scenario())
        assert new_factory.open_calls == 1
        assert old_display.release_calls == 1
        assert old_profile.release_calls == 1
        assert events.index("old_viewer_drained") < events.index("old_session_closed")
        assert events.index("old_session_closed") < events.index("profile_process_zero_42")
        assert events.index("profile_process_zero_42") < events.index(
            "old_profile_released"
        )
        assert events.index("old_display_released") < events.index(
            "new_display_acquired"
        )
        assert events.count("new_chrome_owner_started") == 1
    finally:
        retained = connect_module._QUARANTINED_INTERACTIVE_OWNERSHIPS.pop(
            old_key,
            None,
        )
        if retained is not None and not retained.lease_release_attempted:
            retained.profile_lease.release()
            retained.display_lease.release()
