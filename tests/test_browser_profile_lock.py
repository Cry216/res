from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from app.services.browser_profile_lock import (
    acquire_1688_browser_profile_lock,
    browser_profile_lock_key,
    is_1688_browser_profile_locked,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_CHILD_PROGRAM = r"""
import asyncio
import os
import sys

profile = os.path.join(sys.argv[1], f"client_{sys.argv[2]}")
os.environ["SUPPLIER_1688_PROFILE_ROOT"] = sys.argv[1]
os.environ["SUPPLIER_1688_USER_DATA_DIR"] = profile
os.environ["SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE"] = "0"

from app.services.browser_profile_lock import acquire_1688_browser_profile_lock


async def main():
    wait_seconds = None if sys.argv[3] == "none" else float(sys.argv[3])
    lease = await acquire_1688_browser_profile_lock(
        telegram_user_id=int(sys.argv[2]),
        wait_seconds=wait_seconds,
    )
    print(f"acquired={int(lease.acquired)}", flush=True)
    if not lease.acquired:
        return
    if sys.argv[4] == "hold":
        sys.stdin.read(1)
    lease.release()
    print("released=1", flush=True)


asyncio.run(main())
"""


@pytest.fixture(autouse=True)
def _use_managed_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")


def _coordination_file(profile_root: Path, telegram_user_id: int) -> Path:
    profile = (profile_root / f"client_{telegram_user_id}").resolve()
    return profile.with_name(f".{profile.name}.codex-1688-profile.lock")


def _child_args(profile_root: Path, telegram_user_id: int, wait: str, action: str) -> list[str]:
    return [
        sys.executable,
        "-c",
        _CHILD_PROGRAM,
        str(profile_root),
        str(telegram_user_id),
        wait,
        action,
    ]


def _start_holder(profile_root: Path, telegram_user_id: int) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        _child_args(profile_root, telegram_user_id, "1", "hold"),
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
        pytest.fail(f"holder failed: {first_line!r}; stderr={stderr!r}")
    return process


def _run_child(profile_root: Path, telegram_user_id: int, wait: str = "0") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _child_args(profile_root, telegram_user_id, wait, "release"),
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )


def _release_holder(process: subprocess.Popen[str]) -> None:
    stdout, stderr = process.communicate(input="\n", timeout=10)
    assert process.returncode == 0, stderr
    assert "released=1" in stdout


def test_process_contention_timeout_normal_release_and_file_persists(tmp_path: Path) -> None:
    user_id = 101
    holder = _start_holder(tmp_path, user_id)
    coordination_file = _coordination_file(tmp_path, user_id)
    try:
        contender = _run_child(tmp_path, user_id, "0.15")
        assert "acquired=0" in contender.stdout
        assert coordination_file.exists()
        _release_holder(holder)
        assert "acquired=1" in _run_child(tmp_path, user_id, "0.5").stdout
        assert coordination_file.exists()
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.communicate(timeout=10)


def test_lock_becomes_available_after_owner_process_termination(tmp_path: Path) -> None:
    user_id = 102
    holder = _start_holder(tmp_path, user_id)
    holder.terminate()
    holder.communicate(timeout=10)

    contender = _run_child(tmp_path, user_id, "1")

    assert "acquired=1" in contender.stdout
    assert _coordination_file(tmp_path, user_id).exists()


def test_stale_metadata_is_overwritten_and_different_profiles_do_not_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path))
    stale_file = _coordination_file(tmp_path, 103)
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_text("pid=dead\nprofile=stale\n", encoding="utf-8")

    async def scenario() -> None:
        first = await acquire_1688_browser_profile_lock(telegram_user_id=103, wait_seconds=0)
        second = await acquire_1688_browser_profile_lock(telegram_user_id=104, wait_seconds=0)
        try:
            assert first.acquired
            assert second.acquired
        finally:
            second.release()
            first.release()
        metadata = stale_file.read_text(encoding="utf-8")
        assert f"pid={os.getpid()}" in metadata
        assert metadata.rstrip().endswith(browser_profile_lock_key(103))
        assert "pid=dead" not in metadata

    asyncio.run(scenario())
    assert stale_file.exists()
    assert _coordination_file(tmp_path, 104).exists()


def test_same_task_reentrancy_but_child_task_must_contend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path))

    async def scenario() -> None:
        outer = await acquire_1688_browser_profile_lock(telegram_user_id=105, wait_seconds=0)
        inner = await acquire_1688_browser_profile_lock(telegram_user_id=105, wait_seconds=0)
        assert outer.acquired and inner.acquired

        inherited = await asyncio.create_task(
            acquire_1688_browser_profile_lock(telegram_user_id=105, wait_seconds=0)
        )
        assert not inherited.acquired
        inherited.release()

        inner.release()
        assert is_1688_browser_profile_locked(telegram_user_id=105)
        outer.release()
        assert not is_1688_browser_profile_locked(telegram_user_id=105)

        after_release = await asyncio.create_task(
            acquire_1688_browser_profile_lock(telegram_user_id=105, wait_seconds=0)
        )
        assert after_release.acquired
        after_release.release()

    asyncio.run(scenario())


def test_cancellation_releases_partial_local_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 106
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path))
    holder = _start_holder(tmp_path, user_id)

    async def scenario() -> None:
        waiting = asyncio.create_task(
            acquire_1688_browser_profile_lock(telegram_user_id=user_id, wait_seconds=None)
        )
        for _ in range(100):
            if is_1688_browser_profile_locked(telegram_user_id=user_id):
                break
            await asyncio.sleep(0.01)
        assert is_1688_browser_profile_locked(telegram_user_id=user_id)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not is_1688_browser_profile_locked(telegram_user_id=user_id)

    try:
        asyncio.run(scenario())
        holder.terminate()
        holder.communicate(timeout=10)
        assert "acquired=1" in _run_child(tmp_path, user_id, "1").stdout
        assert _coordination_file(tmp_path, user_id).exists()
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.communicate(timeout=10)


def test_wait_seconds_zero_timeout_and_none_remain_compatible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path))

    async def scenario() -> None:
        owner_ready = asyncio.Event()
        release_owner = asyncio.Event()

        async def own_profile() -> None:
            lease = await acquire_1688_browser_profile_lock(telegram_user_id=107, wait_seconds=None)
            assert lease.acquired
            owner_ready.set()
            await release_owner.wait()
            lease.release()

        owner = asyncio.create_task(own_profile())
        await owner_ready.wait()

        immediate = await acquire_1688_browser_profile_lock(telegram_user_id=107, wait_seconds=0)
        assert not immediate.acquired
        started = time.monotonic()
        timed = await acquire_1688_browser_profile_lock(telegram_user_id=107, wait_seconds=0.05)
        assert not timed.acquired
        assert time.monotonic() - started >= 0.03

        indefinite = asyncio.create_task(
            acquire_1688_browser_profile_lock(telegram_user_id=107, wait_seconds=None)
        )
        await asyncio.sleep(0.02)
        assert not indefinite.done()
        release_owner.set()
        await owner
        acquired = await asyncio.wait_for(indefinite, timeout=1)
        assert acquired.acquired
        acquired.release()

    asyncio.run(scenario())
