"""Registry tests for keep-open manual-auth UC drivers.

Guarantees under test (KEEP_1688_BROWSER_OPEN=true):

* before each new UC driver start, previous keep-open drivers of the SAME
  profile are reaped exactly once, so at most one live keep-open driver per
  profile remains registered;
* keep-open drivers of OTHER profiles are never touched;
* the reap is safe to repeat and survives driver quit failures.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import app.browser.hello_1688 as hello_module


class _FakeKeepOpenDriver:
    """Minimal stand-in for a UC driver kept open after a manual-auth flow."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.quit_calls = 0

    def quit(self) -> None:
        self.quit_calls += 1

    def __repr__(self) -> str:  # pragma: no cover - assertion output only
        return f"_FakeKeepOpenDriver({self.name!r})"


@pytest.fixture(autouse=True)
def _clean_manual_auth_registry():
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()
    yield
    hello_module._OPEN_MANUAL_AUTH_DRIVERS.clear()


@pytest.fixture(autouse=True)
def _no_profile_process_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the reap lifecycle hermetic: never scan or kill real processes."""

    monkeypatch.setattr(hello_module, "_browser_profile_processes", lambda profile_dir: ())


def _register_keep_open(profile_dir: str, driver: _FakeKeepOpenDriver) -> None:
    """Mirror the keep-open append sites (read-check / send / first contact)."""

    hello_module._OPEN_MANUAL_AUTH_DRIVERS.append((str(profile_dir), driver))


def test_third_start_reaps_two_previous_keep_open_drivers_of_same_profile(
    tmp_path: Path,
) -> None:
    profile_dir = str(tmp_path / "profile")
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    first = _FakeKeepOpenDriver("first")
    second = _FakeKeepOpenDriver("second")
    third = _FakeKeepOpenDriver("third")

    # Check 1 keeps its driver open; start 2 reaps it before creating a driver.
    _register_keep_open(profile_dir, first)
    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 1

    # Check 2 keeps its driver open; start 3 reaps it the same way.
    _register_keep_open(profile_dir, second)
    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 1

    # Check 3 keeps its driver open; no further start happened yet.
    _register_keep_open(profile_dir, third)

    assert first.quit_calls == 1
    assert second.quit_calls == 1
    assert third.quit_calls == 0
    assert [entry[1] for entry in hello_module._OPEN_MANUAL_AUTH_DRIVERS] == [third]
    assert [entry[0] for entry in hello_module._OPEN_MANUAL_AUTH_DRIVERS] == [profile_dir]


def test_reap_leaves_other_profile_drivers_untouched(tmp_path: Path) -> None:
    profile_p = str(tmp_path / "profile_p")
    profile_q = str(tmp_path / "profile_q")
    for candidate in (profile_p, profile_q):
        Path(candidate).mkdir(parents=True, exist_ok=True)
    driver_p = _FakeKeepOpenDriver("p")
    driver_q = _FakeKeepOpenDriver("q")
    _register_keep_open(profile_p, driver_p)
    _register_keep_open(profile_q, driver_q)

    closed_count = hello_module._close_manual_auth_drivers_for_profile(profile_p)

    assert closed_count == 1
    assert driver_p.quit_calls == 1
    assert driver_q.quit_calls == 0
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == [(profile_q, driver_q)]


def test_repeated_start_after_cleanup_is_safe(tmp_path: Path) -> None:
    profile_dir = str(tmp_path / "profile")
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    driver = _FakeKeepOpenDriver("d")

    _register_keep_open(profile_dir, driver)
    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 1

    # Registry is empty now: a repeated start hook must be a no-op.
    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 0

    # A fresh keep-open cycle after cleanup works again.
    _register_keep_open(profile_dir, driver)
    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 1

    assert driver.quit_calls == 2
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []


def test_reap_swallows_driver_quit_failure_and_unregisters(tmp_path: Path) -> None:
    class _ExplodingQuitDriver(_FakeKeepOpenDriver):
        def quit(self) -> None:
            self.quit_calls += 1
            raise RuntimeError("simulated driver quit failure")

    profile_dir = str(tmp_path / "profile")
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    driver = _ExplodingQuitDriver("boom")
    _register_keep_open(profile_dir, driver)

    assert hello_module._close_manual_auth_drivers_for_profile(profile_dir) == 1
    assert driver.quit_calls == 1
    assert hello_module._OPEN_MANUAL_AUTH_DRIVERS == []
