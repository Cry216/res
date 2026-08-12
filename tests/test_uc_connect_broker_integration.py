from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app.services.user_1688_auth_browser_service as broker_module
from app.api.routes import auth_1688 as auth_route
from app.browser.profile_identity import resolve_browser_profile_identity
from app.services.production_1688_auth_service import (
    ProductionAuthApplyResult,
    ProductionAuthVerificationResult,
)
from app.services.interactive_connect_access import interactive_connect_access_registry
from app.services.uc_connect_service import (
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
        connect_engine="uc",
        interactive_display=":99",
    )


def test_commercial_connect_defaults_to_uc_with_explicit_playwright_rollback_only(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert broker_module._connect_engine_for_user(42) == "uc"
    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "playwright")
    assert broker_module._connect_engine_for_user(42) == "playwright"
    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "unknown")
    with pytest.raises(ValueError, match="commercial_1688_connect_engine_invalid"):
        broker_module._connect_engine_for_user(42)


def test_warm_uc_success_is_pending_until_fresh_verifier_outcome_is_applied(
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

    broker = User1688AuthBrowserBroker(uc_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(True, "connected", value.reason)

    async def forbidden_playwright(_runtime):
        raise AssertionError("commercial Connect must not launch Playwright")

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    monkeypatch.setattr(broker, "_run_playwright", forbidden_playwright)

    async def scenario() -> None:
        task = asyncio.create_task(broker._run(runtime))
        await asyncio.wait_for(warm_seen.wait(), timeout=1)
        assert runtime.status == "workspace_verification_pending"
        assert runtime.interactive_access_authorized is True
        assert runtime.login_detection_reason == "manual_uc_authenticated_fresh_verification_pending"
        assert runtime.status != "connected"
        continue_owner.set()
        await asyncio.wait_for(task, timeout=1)
        assert runtime.status == "connected"
        assert runtime.interactive_access_authorized is False
        assert runtime.login_detection_reason == "fresh_production_uc_verification_succeeded"

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["login_required", "qr_login"])
def test_fresh_uc_auth_loss_maps_runtime_to_not_connected(
    commercial_profile,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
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

    broker = User1688AuthBrowserBroker(uc_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(True, "reauth_required", reason)

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    asyncio.run(broker._run(runtime))

    assert runtime.status == "login_required"
    assert runtime.login_detection_reason == reason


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

    broker = User1688AuthBrowserBroker(uc_connect_owner=FakeOwner())
    runtime = _runtime(commercial_profile)
    broker._runtimes[runtime.auth_session_id] = runtime

    async def apply(_runtime, value):
        assert value is verification
        return ProductionAuthApplyResult(False, "inconclusive", value.reason)

    monkeypatch.setattr(broker, "_guarded_apply_production_verification", apply)
    asyncio.run(broker._run(runtime))

    assert runtime.status == "workspace_verification_pending"
    assert runtime.login_detection_reason == "startup_failed"


def test_uc_runtime_rejects_legacy_automated_qr_controls(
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


def test_uc_connect_page_uses_session_derived_protected_novnc_path() -> None:
    status = AuthBrowserStatusView(
        auth_session_id=42,
        status="waiting_for_scan",
        screenshot_available=True,
        runtime_active=True,
        connect_engine="uc",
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
        connect_engine="uc",
        interactive_display=":99",
        interactive_access_authorized=True,
    )

    assert payload["connect_engine"] == "uc"
    assert payload["interactive_browser"] is True
    assert payload["interactive_access_authorized"] is True
    assert payload["remote_desktop_mode"] == "external_protected_novnc"
    assert "protected server display :99" in html
    assert "session-bound interactive" in html
    assert "desktop/vnc.html" in html
    assert "novnc-websocket" in html
    assert "do-not-embed-this-token" not in html
    assert "ws://" not in html
    assert "wss://" not in html
    assert "password" not in html.casefold()


def test_novnc_authorization_requires_active_uc_display_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_tokens: list[str] = []

    async def accessible(raw_token: str):
        seen_tokens.append(raw_token)
        return SimpleNamespace(id=501)

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", accessible)

    async def scenario() -> None:
        async def authorized(_session):
            return AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="uc",
                interactive_access_authorized=True,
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
                connect_engine="uc",
                interactive_access_authorized=False,
            ),
            AuthBrowserStatusView(
                auth_session_id=501,
                status="waiting_for_scan",
                screenshot_available=True,
                runtime_active=True,
                connect_engine="playwright",
                interactive_access_authorized=True,
            ),
        ):
            async def denied(_session, value=status):
                return value

            monkeypatch.setattr(auth_route, "_get_runtime_state", denied)
            with pytest.raises(HTTPException) as exc_info:
                await auth_route.authorize_1688_novnc_session("session-capability")
            assert exc_info.value.status_code == 403

    asyncio.run(scenario())
    assert seen_tokens == ["session-capability"] * 3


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
