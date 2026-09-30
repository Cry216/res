from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.browser import browser_session, hello_1688
from app.browser.profile_identity import (
    BrowserProfileConfigurationError,
    browser_profile_identity_for_user_data_dir,
    resolve_browser_profile_identity,
)
from app.browser.uc_profile_session import (
    ProductionUcProfileSessionFactory,
    UcProfileSession,
    UcProfileSessionError,
    UcProfileSessionFactory,
)
from app.db.repositories import resolve_user_1688_profile_dir


@pytest.fixture(autouse=True)
def _clean_profile_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_COMMERCIAL_MULTI_USER", raising=False)


def test_connect_repository_and_production_resolve_identical_commercial_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "browser_profiles_commercial"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))

    identity = resolve_browser_profile_identity(1682256862)

    assert identity.commercial is True
    assert identity.telegram_user_id == 1682256862
    assert identity.user_data_dir == (root / "client_1682256862").resolve(strict=False)
    assert identity.profile_directory == "Default"
    assert browser_session.browser_profile_dir(1682256862) == identity.user_data_dir
    assert hello_1688._browser_profile_dir(1682256862) == identity.user_data_dir
    assert resolve_user_1688_profile_dir(1682256862) == str(identity.user_data_dir)
    assert browser_profile_identity_for_user_data_dir(identity.user_data_dir) == identity


def test_different_users_have_isolated_commercial_profile_roots(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))

    first = resolve_browser_profile_identity(42)
    second = resolve_browser_profile_identity(77)

    assert first.user_data_dir != second.user_data_dir
    assert first.effective_profile_dir != second.effective_profile_dir
    assert first.user_data_dir.name == "client_42"
    assert second.user_data_dir.name == "client_77"


@pytest.mark.parametrize("profile_directory", ["Default", "Profile 2"])
def test_explicit_default_and_named_profile_semantics_are_deterministic(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    profile_directory: str,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_DIRECTORY", profile_directory)

    identity = resolve_browser_profile_identity(42)

    assert identity.profile_directory == profile_directory
    assert identity.effective_profile_dir == identity.user_data_dir / profile_directory


@pytest.mark.parametrize("profile_directory", ["../Default", "Profile/2", "C:Default", "Profile*"])
def test_invalid_profile_directory_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    profile_directory: str,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_DIRECTORY", profile_directory)

    with pytest.raises(BrowserProfileConfigurationError, match="invalid_1688_profile_directory"):
        resolve_browser_profile_identity(42)


@pytest.mark.parametrize("override", ["exact_user_data_dir", "existing_brave"])
def test_commercial_shared_profile_overrides_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    override: str,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))
    if override == "exact_user_data_dir":
        monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(tmp_path / "shared"))
    else:
        monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "true")

    with pytest.raises(
        BrowserProfileConfigurationError,
        match="commercial_1688_shared_profile_override_forbidden",
    ):
        resolve_browser_profile_identity(42)


def test_commercial_exact_canonical_override_does_not_change_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "browser_profiles_commercial"
    canonical = root / "client_42"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))
    monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(canonical))

    identity = resolve_browser_profile_identity(42)

    assert identity.commercial is True
    assert identity.user_data_dir == canonical.resolve(strict=False)


def test_development_shared_profile_override_remains_available(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared-development-profile"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setenv("SUPPLIER_1688_USER_DATA_DIR", str(shared))

    identity = resolve_browser_profile_identity(42)

    assert identity.commercial is False
    assert identity.user_data_dir == shared.resolve(strict=False)


def test_uc_factory_binds_constructor_to_exact_identity_and_explicit_default(tmp_path: Path) -> None:
    class FakeOptions:
        def __init__(self) -> None:
            self.arguments: list[str] = []
            self.page_load_strategy = None

        def add_argument(self, value: str) -> None:
            self.arguments.append(value)

    calls: list[dict[str, object]] = []
    fake_uc = SimpleNamespace(
        ChromeOptions=FakeOptions,
        Chrome=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(quit=lambda: None),
    )
    identity = browser_profile_identity_for_user_data_dir(
        tmp_path / "client_42",
        telegram_user_id=42,
        profile_directory="Default",
        commercial=True,
    )
    factory = UcProfileSessionFactory(fake_uc)

    session = factory.open(identity, headless=True, version_main=149)

    assert session.identity == identity
    assert calls[0]["user_data_dir"] == str(identity.user_data_dir)
    assert calls[0]["version_main"] == 149
    assert "--profile-directory=Default" in calls[0]["options"].arguments
    session.close()


def test_uc_factory_rejects_conflicting_profile_directory(tmp_path: Path) -> None:
    class FakeOptions:
        def __init__(self) -> None:
            self.arguments: list[str] = []

        def add_argument(self, value: str) -> None:
            self.arguments.append(value)

    fake_uc = SimpleNamespace(
        ChromeOptions=FakeOptions,
        Chrome=lambda **_kwargs: SimpleNamespace(),
    )
    identity = browser_profile_identity_for_user_data_dir(
        tmp_path / "client_42",
        telegram_user_id=42,
        profile_directory="Default",
    )
    factory = UcProfileSessionFactory(fake_uc)
    options = factory.build_options(identity, headless=True)
    options.add_argument("--profile-directory=Profile 2")
    kwargs = factory.startup_kwargs(identity, options=options, version_main=None)

    with pytest.raises(UcProfileSessionError, match="uc_profile_directory_mismatch"):
        factory.create_driver(identity, startup_kwargs=kwargs)


def test_production_session_adapter_reuses_mature_startup_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = browser_profile_identity_for_user_data_dir(
        tmp_path / "client_42",
        telegram_user_id=42,
        profile_directory="Profile 3",
        commercial=True,
    )
    driver = SimpleNamespace()
    calls: list[tuple[str, dict[str, object]]] = []

    def startup(profile_dir: str, **kwargs):
        calls.append(("startup", {"profile_dir": profile_dir, **kwargs}))
        return SimpleNamespace(driver=driver, failure=None)

    def cleanup(browser, profile_dir, **kwargs):
        calls.append(("cleanup", {"driver": browser, "profile_dir": profile_dir, **kwargs}))
        if "diagnostics_observer" in kwargs:
            kwargs["diagnostics_observer"](
                {
                    "driver_quit_succeeded": False,
                    "exact_profile_processes_after_graceful_quit": 2,
                    "kill_escalation_used": None,
                }
            )
        return SimpleNamespace(
            killed_process_ids=(701, 702),
            removed_lock_files=("SingletonLock",),
        )

    monkeypatch.setattr(hello_1688, "_start_uc_driver_with_startup_retry", startup)
    monkeypatch.setattr(hello_1688, "_cleanup_1688_browser_lifecycle", cleanup)

    diagnostics: dict[str, dict[str, object]] = {}
    session = ProductionUcProfileSessionFactory().open(
        identity,
        headless=False,
        diagnostics_observer=(
            lambda category, fields: diagnostics.__setitem__(category, fields)
        ),
    )
    first_close_result = session.close()
    second_close_result = session.close()

    assert calls[0][0] == "startup"
    assert calls[0][1]["profile_identity"] == identity
    assert calls[0][1]["startup_context"] == "production_auth_verification"
    assert calls[1][0] == "cleanup"
    assert calls[1][1]["driver"] is driver
    assert calls[1][1]["profile_directory"] == "Profile 3"
    assert len([call for call in calls if call[0] == "cleanup"]) == 1
    assert first_close_result is None
    assert second_close_result is None
    assert diagnostics["cleanup"] == {
        "driver_quit_succeeded": False,
        "exact_profile_processes_after_graceful_quit": 2,
        "forced_termination_used": True,
        "forced_terminated_process_count": 2,
        "kill_escalation_used": None,
        "lock_files_removed": 1,
        "cleanup_result_category": "driver_quit_failed_forced_cleanup",
    }

    calls.clear()
    no_diagnostics_session = ProductionUcProfileSessionFactory().open(
        identity,
        headless=False,
    )
    assert no_diagnostics_session.close() is None
    assert "diagnostics_observer" not in calls[1][1]


def test_uc_profile_session_dataclass_contract_matches_head(tmp_path: Path) -> None:
    identity = browser_profile_identity_for_user_data_dir(tmp_path / "client_42")
    driver = SimpleNamespace()

    def close_callback(_driver) -> None:
        return None

    first = UcProfileSession(identity, driver, close_callback, False)
    second = UcProfileSession(identity, driver, close_callback, False)

    assert UcProfileSession.__match_args__ == (
        "identity",
        "driver",
        "_close_callback",
        "_closed",
    )
    assert first == second
    assert repr(first) == repr(second)
