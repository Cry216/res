"""Render-wait before fresh UC auth evidence (workspace_verification fix).

Prod 20.10: the cold verification opened the buyer workspace and read the
evidence immediately (wait_seconds=0, no render wait); the workspace is an
SPA that keeps rendering after the load event, so fresh /connect logins
stalled at workspace_verification_pending ("страница не догрузилась").
These tests pin the bounded wait_for_workspace_render helper: settle
detection, unsupported-driver shortcut (test doubles), deadline bound,
disabled mode, and the env override parsing.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import app.services.production_1688_auth_service as production_auth


class _RenderWaitDriver:
    def __init__(
        self,
        *,
        url: str = "https://work.1688.com/home",
        ready_state: str = "complete",
        body_text: str = "买家工作台 我的1688",
        with_script: bool = True,
    ) -> None:
        self.current_url = url
        self._ready_state = ready_state
        self._body_text = body_text
        if with_script:
            self.execute_script = lambda _script: self._ready_state

    def find_element(self, _by: str, _value: str):
        return SimpleNamespace(text=self._body_text)


def test_wait_for_workspace_render_settles_on_stable_page() -> None:
    driver = _RenderWaitDriver()

    diagnostics = production_auth.wait_for_workspace_render(
        driver, deadline_seconds=5.0, poll_seconds=0.05
    )

    assert diagnostics["wait_outcome"] == "settled"
    assert diagnostics["wait_reads"] >= 2
    assert diagnostics["last_body_chars"] > 0


def test_wait_for_workspace_render_unsupported_driver_is_instant() -> None:
    driver = _RenderWaitDriver(with_script=False)

    started = time.monotonic()
    diagnostics = production_auth.wait_for_workspace_render(
        driver, deadline_seconds=15.0
    )
    elapsed = time.monotonic() - started

    assert diagnostics["wait_outcome"] == "unsupported_driver"
    assert elapsed < 1.0  # no deadline wait for test-double drivers


def test_wait_for_workspace_render_deadline_is_bounded() -> None:
    class FlappyDriver:
        def __init__(self) -> None:
            self.reads = 0

        @property
        def current_url(self) -> str:
            self.reads += 1
            return f"https://work.1688.com/home?redirect={self.reads}"

        def execute_script(self, _script: str) -> str:
            return "complete"

        def find_element(self, _by: str, _value: str):
            return SimpleNamespace(text="买家工作台")

    started = time.monotonic()
    diagnostics = production_auth.wait_for_workspace_render(
        FlappyDriver(), deadline_seconds=0.9, poll_seconds=0.2
    )
    elapsed = time.monotonic() - started

    assert diagnostics["wait_outcome"] == "deadline"
    assert diagnostics["wait_reads"] >= 2
    assert elapsed < 5.0


def test_wait_for_workspace_render_disabled_when_zero() -> None:
    driver = _RenderWaitDriver()

    diagnostics = production_auth.wait_for_workspace_render(
        driver, deadline_seconds=0.0
    )

    assert diagnostics["wait_outcome"] == "disabled"


def test_render_wait_seconds_env_override(
    monkeypatch: __import__("pytest").MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "0")
    assert production_auth._render_wait_seconds() == 0.0

    monkeypatch.setenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "not-a-number")
    assert (
        production_auth._render_wait_seconds()
        == production_auth.RENDER_WAIT_DEFAULT_SECONDS
    )

    monkeypatch.setenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "999")
    assert (
        production_auth._render_wait_seconds()
        == production_auth.RENDER_WAIT_MAX_SECONDS
    )

    monkeypatch.delenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS")
    assert (
        production_auth._render_wait_seconds()
        == production_auth.RENDER_WAIT_DEFAULT_SECONDS
    )


def test_verify_sync_retries_after_render_wait_on_too_early_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """First read before the SPA rendered -> wait -> second read wins.

    Prod 20.10: the cold verification after a fresh QR login read the buyer
    workspace before it rendered, classified 'inconclusive', and stalled the
    connect at workspace_verification_pending.  The retry must promote a
    connected second read.
    """

    from app.browser.uc_profile_session import UcProfileSession

    events: list[str] = []
    wait_calls: list[float] = []

    class FakeDriver:
        def __init__(self) -> None:
            self.current_url = "https://work.1688.com/home"
            self.body_reads = 0

        def get(self, _url: str) -> None:
            events.append("navigation")

        def execute_script(self, _script: str) -> str:
            return "complete"

        def find_element(self, _by: str, _value: str):
            self.body_reads += 1
            events.append("inspection")
            if self.body_reads == 1:
                return SimpleNamespace(text="")  # SPA not rendered yet
            return SimpleNamespace(text="买家工作台 我的1688 我的订单")

        def find_elements(self, _by: str, _value: str):
            return []

    class FakeFactory:
        def open(self, identity, **_kwargs):
            return UcProfileSession(identity=identity, driver=FakeDriver())

    class FakeLease:
        acquired = True

        def release(self) -> None:
            return None

    async def acquire(**_kwargs):
        return FakeLease()

    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)
    monkeypatch.setenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "1.5")
    real_wait = production_auth.wait_for_workspace_render

    def spy_wait(driver, *, deadline_seconds, poll_seconds=0.5):
        wait_calls.append(deadline_seconds)
        result = real_wait(
            driver, deadline_seconds=deadline_seconds, poll_seconds=poll_seconds
        )
        events.append(f"wait_{result['wait_outcome']}")
        return result

    monkeypatch.setattr(production_auth, "wait_for_workspace_render", spy_wait)

    verifier = production_auth.UcProductionAuthVerifier(
        session_factory=FakeFactory(),  # type: ignore[arg-type]
        profile_lock_acquirer=acquire,
        verify_url="https://work.1688.com/home",
    )

    result = asyncio.run(verifier.verify(telegram_user_id=9010))

    assert wait_calls == [1.5]
    # first (failed) read + at least one post-wait re-read; the wait itself
    # polls the page, so the exact count depends on its polling.
    assert events.count("inspection") >= 2
    first_inspection = events.index("inspection")
    first_wait = next(i for i, e in enumerate(events) if e.startswith("wait_"))
    assert first_wait > first_inspection  # wait only AFTER the failed read
    assert result.production_connected is True


def test_verify_sync_connected_first_read_never_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Already-rendered workspace: zero extra calls (verified flows unchanged)."""

    from app.browser.uc_profile_session import UcProfileSession

    class FakeDriver:
        current_url = "https://work.1688.com/home"

        def get(self, _url: str) -> None:
            return None

        def execute_script(self, _script: str) -> str:  # pragma: no cover
            raise AssertionError("connected first read must not wait")

        def find_element(self, _by: str, _value: str):
            return SimpleNamespace(text="买家工作台 我的1688 我的订单")

        def find_elements(self, _by: str, _value: str):
            return []

    class FakeFactory:
        def open(self, identity, **_kwargs):
            return UcProfileSession(identity=identity, driver=FakeDriver())

    class FakeLease:
        acquired = True

        def release(self) -> None:
            return None

    async def acquire(**_kwargs):
        return FakeLease()

    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)
    monkeypatch.setenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "5")

    def failing_wait(*_args, **_kwargs):  # pragma: no cover
        raise AssertionError("wait must not run for connected first reads")

    monkeypatch.setattr(production_auth, "wait_for_workspace_render", failing_wait)

    verifier = production_auth.UcProductionAuthVerifier(
        session_factory=FakeFactory(),  # type: ignore[arg-type]
        profile_lock_acquirer=acquire,
        verify_url="https://work.1688.com/home",
    )

    result = asyncio.run(verifier.verify(telegram_user_id=9010))

    assert result.production_connected is True
