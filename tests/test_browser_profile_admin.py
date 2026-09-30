from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.bot import admin_logs
from app.browser import hello_1688 as hello_module
from app.browser import profile_1688_admin
from app.browser.profile_1688_admin import BrowserProfileAdminStatus


class FakeUser:
    id = 42


class FakeChat:
    id = 42


class FakeMessage:
    from_user = FakeUser()
    chat = FakeChat()

    def __init__(self) -> None:
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.answers.append(text)


class FakeAdminService:
    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed

    def is_admin(self, telegram_user_id: int | None) -> bool:
        return self.allowed


class FakeUser1688SessionService:
    def __init__(self, auth_status: str) -> None:
        self.auth_status = auth_status

    async def get_status(self, telegram_user_id: int):
        return SimpleNamespace(telegram_user_id=telegram_user_id, auth_status=self.auth_status)


def _process(
    process_id: int,
    profile_dir: Path,
    *,
    suffix: str = "",
) -> hello_module.BrowserProfileProcess:
    return hello_module.BrowserProfileProcess(
        process_id=process_id,
        name="chrome.exe",
        command_line=(
            '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" '
            f'--user-data-dir="{profile_dir}{suffix}"'
        ),
    )


def test_non_admin_cannot_use_browser_profile_commands(monkeypatch) -> None:
    monkeypatch.setattr(admin_logs, "local_owner_log_service", FakeAdminService(False))
    monkeypatch.setattr(
        admin_logs,
        "get_browser_profile_status_1688",
        lambda _user_id: (_ for _ in ()).throw(AssertionError("status must not run")),
    )
    monkeypatch.setattr(
        admin_logs,
        "cleanup_browser_profile_1688",
        lambda _user_id: (_ for _ in ()).throw(AssertionError("cleanup must not run")),
    )

    async def run() -> None:
        status_message = FakeMessage()
        cleanup_message = FakeMessage()
        await admin_logs.browser_status_1688_handler(status_message)
        await admin_logs.cleanup_1688_profile_handler(cleanup_message)
        assert status_message.answers == [admin_logs.ADMIN_ONLY_TEXT]
        assert cleanup_message.answers == [admin_logs.ADMIN_ONLY_TEXT]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("auth_status", "expected_login_status"),
    (
        ("connected", "DB connected; production UC verification required"),
        ("waiting_for_login", "waiting for login"),
        ("expired", "expired"),
        ("failed", "failed"),
        ("not_connected", "login required / not connected"),
    ),
)
def test_admin_can_get_status_without_launching_browser(
    auth_status: str,
    expected_login_status: str,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(admin_logs, "local_owner_log_service", FakeAdminService(True))
    monkeypatch.setattr(
        admin_logs,
        "user_1688_session_service",
        FakeUser1688SessionService(auth_status),
    )
    status = BrowserProfileAdminStatus(
        profile_root=str(tmp_path),
        profile_dir=str(tmp_path / "client_42"),
        profile_dir_exists=False,
        lock_files=(),
        matching_process_count=0,
        matching_process_ids=(),
        bot_would_consider_busy=False,
    )
    monkeypatch.setattr(admin_logs, "get_browser_profile_status_1688", lambda _user_id: status)
    monkeypatch.setattr(
        hello_module.uc,
        "Chrome",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("browser must not launch")),
    )

    async def run() -> None:
        message = FakeMessage()
        await admin_logs.browser_status_1688_handler(message)
        assert len(message.answers) == 1
        assert "current user id: 42" in message.answers[0]
        assert "admin allowed: yes" in message.answers[0]
        assert f"auth status from DB: {auth_status}" in message.answers[0]
        assert f"1688 login status: {expected_login_status}" in message.answers[0]
        assert "production UC verified: no" in message.answers[0]
        assert "auth runtime visibility: unavailable in Telegram process" in message.answers[0]
        assert "exact-profile browser running: no" in message.answers[0]
        assert "runtime/browser assessment: runtime_missing_no_browser" in message.answers[0]
        assert "bot would consider profile busy: no" in message.answers[0]
        assert admin_logs.NO_1688_ACTION_TEXT in message.answers[0]

    asyncio.run(run())


def test_login_status_requires_production_uc_marker() -> None:
    assert admin_logs._login_status_text("connected") == (
        "DB connected; production UC verification required"
    )
    assert admin_logs._login_status_text(
        "connected",
        production_uc_verified=True,
    ) == "connected (fresh production UC verified)"


def test_browser_status_reports_api_or_stale_runtime_without_using_bot_local_broker(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(admin_logs, "local_owner_log_service", FakeAdminService(True))
    status = BrowserProfileAdminStatus(
        profile_root=str(tmp_path),
        profile_dir=str(tmp_path / "client_42"),
        profile_dir_exists=True,
        lock_files=(str(tmp_path / "client_42" / "SingletonLock"),),
        matching_process_count=1,
        matching_process_ids=(701,),
        bot_would_consider_busy=True,
    )
    monkeypatch.setattr(admin_logs, "get_browser_profile_status_1688", lambda _user_id: status)

    class WaitingSessionService:
        async def get_status(self, telegram_user_id: int):
            return SimpleNamespace(telegram_user_id=telegram_user_id, auth_status="waiting_for_login")

        async def get_latest_auth_session(self, telegram_user_id: int):
            return SimpleNamespace(id=9, telegram_user_id=telegram_user_id, status="waiting_for_login")

    monkeypatch.setattr(admin_logs, "user_1688_session_service", WaitingSessionService())

    async def run() -> None:
        message = FakeMessage()
        await admin_logs.browser_status_1688_handler(message)

        assert len(message.answers) == 1
        assert "auth status from DB: waiting_for_login" in message.answers[0]
        assert "1688 login status: waiting for login" in message.answers[0]
        assert "latest auth session status: waiting_for_login" in message.answers[0]
        assert "auth runtime visibility: unavailable in Telegram process" in message.answers[0]
        assert "exact-profile browser running: yes" in message.answers[0]
        assert "runtime/browser assessment: possible API runtime or stale auth browser" in message.answers[0]
        assert "active auth runtime: no" not in message.answers[0]
        assert "bot would consider profile busy: yes" in message.answers[0]

    asyncio.run(run())


def test_process_matching_requires_exact_commercial_profile_dir(monkeypatch, tmp_path: Path) -> None:
    profile_root = tmp_path / "browser_profiles_commercial"
    profile_dir = profile_root / "client_42"
    monkeypatch.setattr(profile_1688_admin, "browser_profile_root", lambda: profile_root)
    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (
            _process(101, profile_dir),
            _process(102, profile_dir, suffix="0"),
            hello_module.BrowserProfileProcess(
                process_id=103,
                name="chrome.exe",
                command_line=f'chrome.exe --note="{profile_dir}"',
            ),
        ),
    )

    status = profile_1688_admin.get_browser_profile_status_1688(42)

    assert status.profile_dir == str(profile_dir.resolve(strict=False))
    assert status.matching_process_count == 1
    assert status.matching_process_ids == (101,)
    assert status.bot_would_consider_busy is True


def test_cleanup_does_not_target_unrelated_chrome(monkeypatch, tmp_path: Path) -> None:
    profile_root = tmp_path / "browser_profiles_commercial"
    profile_dir = profile_root / "client_42"
    other_profile_dir = profile_root / "client_420"
    stopped = False
    targeted_ids: list[int] = []

    def process_records():
        records = [_process(202, other_profile_dir)]
        if not stopped:
            records.insert(0, _process(201, profile_dir))
        return tuple(records)

    def terminate(processes):
        nonlocal stopped
        targeted_ids.extend(process.process_id for process in processes)
        stopped = True
        return tuple(targeted_ids)

    monkeypatch.setattr(profile_1688_admin, "browser_profile_root", lambda: profile_root)
    monkeypatch.setattr(hello_module, "_browser_process_records", process_records)
    monkeypatch.setattr(hello_module, "_terminate_browser_profile_processes", terminate)

    result = profile_1688_admin.cleanup_browser_profile_1688(42)

    assert result.matched_process_count == 1
    assert result.killed_process_ids == (201,)
    assert targeted_ids == [201]
    assert result.final_busy is False


def test_cleanup_keeps_lock_files_when_matching_process_remains(monkeypatch, tmp_path: Path) -> None:
    profile_root = tmp_path / "browser_profiles_commercial"
    profile_dir = profile_root / "client_42"
    profile_dir.mkdir(parents=True)
    lock_file = profile_dir / "SingletonLock"
    lock_file.write_text("", encoding="utf-8")
    matching_process = _process(301, profile_dir)
    monkeypatch.setattr(profile_1688_admin, "browser_profile_root", lambda: profile_root)
    monkeypatch.setattr(
        hello_module,
        "_browser_process_records",
        lambda: (matching_process,),
    )
    monkeypatch.setattr(
        hello_module,
        "_terminate_browser_profile_processes",
        lambda _processes: (),
    )

    result = profile_1688_admin.cleanup_browser_profile_1688(42)

    assert lock_file.exists()
    assert result.lock_files_removed == ()
    assert result.errors == ("matching profile processes still running: 301",)
    assert result.final_busy is True


def test_lock_file_cleanup_is_safe_and_idempotent(monkeypatch, tmp_path: Path) -> None:
    profile_root = tmp_path / "browser_profiles_commercial"
    profile_dir = profile_root / "client_42"
    profile_dir.mkdir(parents=True)
    lock_file = profile_dir / "SingletonLock"
    lock_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(profile_1688_admin, "browser_profile_root", lambda: profile_root)
    monkeypatch.setattr(hello_module, "_browser_process_records", lambda: ())

    first = profile_1688_admin.cleanup_browser_profile_1688(42)
    second = profile_1688_admin.cleanup_browser_profile_1688(42)

    assert first.matched_process_count == 0
    assert first.lock_files_removed == (str(lock_file),)
    assert first.errors == ()
    assert first.final_busy is False
    assert second.matched_process_count == 0
    assert second.lock_files_removed == ()
    assert second.errors == ()
    assert second.final_busy is False


def test_stale_singleton_cleanup_removes_only_approved_root_and_nested_artifacts(
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "client_42"
    nested_profile_dir = profile_dir / "Default"
    nested_profile_dir.mkdir(parents=True)
    singleton_names = (
        "SingletonLock",
        "SingletonCookie",
        "SingletonSocket",
    )
    for directory in (profile_dir, nested_profile_dir):
        for name in singleton_names:
            (directory / name).write_text("stale", encoding="utf-8")
    protected_files = (
        profile_dir / "Cookies",
        profile_dir / "Preferences",
        profile_dir / "LOCK",
        nested_profile_dir / "Local Storage" / "sentinel",
    )
    protected_files[-1].parent.mkdir()
    for path in protected_files:
        path.write_text("preserve", encoding="utf-8")

    result = profile_1688_admin.cleanup_stale_chrome_singleton_artifacts(
        profile_dir,
        profile_directory="Default",
    )

    assert result.succeeded is True
    assert result.removed_count == 6
    assert result.failure_reason is None
    assert all(
        not (directory / name).exists()
        for directory in (profile_dir, nested_profile_dir)
        for name in singleton_names
    )
    assert all(path.exists() for path in protected_files)


def test_stale_singleton_cleanup_without_artifacts_is_a_noop(tmp_path: Path) -> None:
    result = profile_1688_admin.cleanup_stale_chrome_singleton_artifacts(
        tmp_path / "client_42",
        profile_directory="Default",
    )

    assert result.succeeded is True
    assert result.removed_count == 0
    assert result.failure_reason is None


def test_stale_singleton_cleanup_unlink_failure_preserves_other_profile_data(
    monkeypatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "client_42"
    profile_dir.mkdir()
    singleton_lock = profile_dir / "SingletonLock"
    singleton_lock.write_text("stale", encoding="utf-8")
    cookies = profile_dir / "Cookies"
    cookies.write_text("preserve", encoding="utf-8")
    original_unlink = Path.unlink

    def failing_unlink(path: Path, *args, **kwargs) -> None:
        if path == singleton_lock:
            raise PermissionError("synthetic unlink failure")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    result = profile_1688_admin.cleanup_stale_chrome_singleton_artifacts(profile_dir)

    assert result.succeeded is False
    assert result.removed_count == 0
    assert result.failure_reason == "singleton_artifact_unlink_failed"
    assert singleton_lock.exists()
    assert cookies.exists()
