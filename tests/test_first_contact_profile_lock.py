from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

import app.browser.hello_1688 as hello_module
from app.browser.hello_1688 import Hello1688Result
from app.services.browser_profile_lock import (
    browser_profile_lock_key,
    is_1688_browser_profile_locked,
)
from app.services.supplier_chat.negotiation_service import _first_contact_failure_reason


_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOLDER_PROGRAM = r"""
import asyncio
import os
import sys

root = sys.argv[1]
user_id = int(sys.argv[2])
os.environ["SUPPLIER_1688_PROFILE_ROOT"] = root
os.environ["SUPPLIER_1688_USER_DATA_DIR"] = os.path.join(root, f"client_{user_id}")
os.environ["SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE"] = "0"

from app.services.browser_profile_lock import acquire_1688_browser_profile_lock


async def main():
    lease = await acquire_1688_browser_profile_lock(
        telegram_user_id=user_id,
        wait_seconds=1,
    )
    print(f"acquired={int(lease.acquired)}", flush=True)
    if lease.acquired:
        sys.stdin.read(1)
        lease.release()


asyncio.run(main())
"""


@pytest.fixture
def profile_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "browser_profiles_commercial"
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")
    return root


def _start_holder(profile_root: Path, user_id: int) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_PROGRAM, str(profile_root), str(user_id)],
        cwd=_REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    first_line = process.stdout.readline().strip()
    if first_line != "acquired=1":
        process.terminate()
        _stdout, stderr = process.communicate(timeout=10)
        pytest.fail(f"profile-lock holder failed: {first_line!r}; stderr={stderr!r}")
    return process


def _release_holder(process: subprocess.Popen[str]) -> None:
    stdout, stderr = process.communicate(input="\n", timeout=10)
    assert process.returncode == 0, f"stdout={stdout!r}; stderr={stderr!r}"


def test_first_contact_uses_exact_profile_and_holds_lock_through_cleanup(
    profile_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 701
    expected_profile = (profile_root / f"client_{user_id}").resolve()
    lifecycle_observations: list[tuple[str, bool]] = []

    def fake_browser_lifecycle(_url: str, profile_path: str, _message: str, _allow: bool) -> Hello1688Result:
        assert Path(profile_path).resolve() == expected_profile
        assert Path(browser_profile_lock_key(user_id)) == expected_profile
        lifecycle_observations.append(
            ("startup", is_1688_browser_profile_locked(telegram_user_id=user_id))
        )
        lifecycle_observations.append(
            ("cleanup", is_1688_browser_profile_locked(telegram_user_id=user_id))
        )
        return Hello1688Result(success=True, message_sent=True)

    monkeypatch.setattr(hello_module, "_sync_run_hello_1688", fake_browser_lifecycle)

    result = asyncio.run(
        hello_module.send_1688_message_with_uc(
            url="https://detail.1688.com/offer/701.html",
            user_id=user_id,
            message_text="planned message",
            allow_unverified_chat_send=True,
        )
    )

    assert result.success is True
    assert lifecycle_observations == [("startup", True), ("cleanup", True)]
    assert not is_1688_browser_profile_locked(telegram_user_id=user_id)


def test_cross_process_busy_profile_blocks_browser_singleton_cleanup_and_send(
    profile_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 702
    profile = profile_root / f"client_{user_id}"
    cookies = profile / "Default" / "Cookies"
    singleton = profile / "SingletonLock"
    cookies.parent.mkdir(parents=True)
    cookies.write_bytes(b"cookie-sentinel")
    singleton.write_text("singleton-sentinel", encoding="utf-8")
    browser_calls: list[str] = []

    def forbidden_browser_lifecycle(*_args: object) -> Hello1688Result:
        browser_calls.append("startup_or_send")
        raise AssertionError("busy first contact must not enter browser lifecycle")

    monkeypatch.setattr(hello_module, "_sync_run_hello_1688", forbidden_browser_lifecycle)
    holder = _start_holder(profile_root, user_id)
    try:
        result = asyncio.run(
            hello_module.send_1688_message_with_uc(
                url="https://detail.1688.com/offer/702.html",
                user_id=user_id,
                message_text="must not be inserted or sent",
                allow_unverified_chat_send=True,
            )
        )
    finally:
        if holder.poll() is None:
            _release_holder(holder)

    assert browser_calls == []
    assert result.success is False
    assert result.error == "browser_profile_busy"
    assert result.browser_profile_busy is True
    assert result.final_result == "browser_profile_busy"
    assert _first_contact_failure_reason(result) == "browser_profile_busy"
    assert cookies.read_bytes() == b"cookie-sentinel"
    assert singleton.read_text(encoding="utf-8") == "singleton-sentinel"


def test_first_contact_exception_releases_profile_lock(
    profile_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 703

    def failing_browser_lifecycle(*_args: object) -> Hello1688Result:
        assert is_1688_browser_profile_locked(telegram_user_id=user_id)
        raise RuntimeError("synthetic browser failure")

    monkeypatch.setattr(hello_module, "_sync_run_hello_1688", failing_browser_lifecycle)

    with pytest.raises(RuntimeError, match="synthetic browser failure"):
        asyncio.run(
            hello_module.send_1688_message_with_uc(
                url="https://detail.1688.com/offer/703.html",
                user_id=user_id,
                message_text="planned message",
                allow_unverified_chat_send=True,
            )
        )

    assert not is_1688_browser_profile_locked(telegram_user_id=user_id)


def test_first_contact_cancellation_waits_for_cleanup_before_releasing_lock(
    profile_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 704
    browser_started = threading.Event()
    allow_cleanup = threading.Event()
    cleanup_lock_state: list[bool] = []

    def blocking_browser_lifecycle(*_args: object) -> Hello1688Result:
        browser_started.set()
        try:
            allow_cleanup.wait(timeout=5)
        finally:
            cleanup_lock_state.append(
                is_1688_browser_profile_locked(telegram_user_id=user_id)
            )
        return Hello1688Result(success=False, error="cancelled")

    monkeypatch.setattr(hello_module, "_sync_run_hello_1688", blocking_browser_lifecycle)

    async def scenario() -> None:
        task = asyncio.create_task(
            hello_module.send_1688_message_with_uc(
                url="https://detail.1688.com/offer/704.html",
                user_id=user_id,
                message_text="planned message",
                allow_unverified_chat_send=True,
            )
        )
        try:
            for _ in range(100):
                if browser_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert browser_started.is_set()
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
            assert is_1688_browser_profile_locked(telegram_user_id=user_id)
        finally:
            allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert cleanup_lock_state == [True]
    assert not is_1688_browser_profile_locked(telegram_user_id=user_id)
