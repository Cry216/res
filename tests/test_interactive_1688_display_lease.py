from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.services.interactive_display_lease import (
    acquire_interactive_1688_display_lease,
    interactive_1688_display_coordination_file,
    is_interactive_1688_display_locked,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_CHILD_PROGRAM = r"""
import asyncio
import os
import sys

os.environ["SUPPLIER_1688_DISPLAY_LEASE_ROOT"] = sys.argv[1]
from app.services.interactive_display_lease import acquire_interactive_1688_display_lease

async def main():
    lease = await acquire_interactive_1688_display_lease(
        display=sys.argv[2],
        wait_seconds=float(sys.argv[3]),
    )
    print(f"acquired={int(lease.acquired)}", flush=True)
    if lease.acquired and sys.argv[4] == "hold":
        sys.stdin.read(1)
    lease.release()

asyncio.run(main())
"""


def _start_holder(root: Path, display: str = ":99") -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD_PROGRAM, str(root), display, "1", "hold"],
        cwd=_REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    first = process.stdout.readline().strip()
    if first != "acquired=1":
        process.terminate()
        _stdout, stderr = process.communicate(timeout=10)
        pytest.fail(f"display holder failed: {first!r}; stderr={stderr!r}")
    return process


def _run_child(root: Path, display: str = ":99", wait: str = "0") -> str:
    result = subprocess.run(
        [sys.executable, "-c", _CHILD_PROGRAM, str(root), display, wait, "release"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stdout


def test_display_lease_serializes_same_display_but_not_different_display(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_DISPLAY_LEASE_ROOT", str(tmp_path))

    async def scenario() -> None:
        first = await acquire_interactive_1688_display_lease(display=":99", wait_seconds=0)
        contender = await asyncio.create_task(
            acquire_interactive_1688_display_lease(display=":99", wait_seconds=0)
        )
        other_display = await acquire_interactive_1688_display_lease(
            display=":100", wait_seconds=0
        )
        try:
            assert first.acquired
            assert not contender.acquired
            assert other_display.acquired
            assert is_interactive_1688_display_locked(":99")
        finally:
            other_display.release()
            first.release()
        assert not is_interactive_1688_display_locked(":99")

    asyncio.run(scenario())


def test_display_lease_same_task_reentrancy_and_context_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_DISPLAY_LEASE_ROOT", str(tmp_path))

    async def scenario() -> None:
        async with await acquire_interactive_1688_display_lease(
            display=":99", wait_seconds=0
        ) as outer:
            inner = await acquire_interactive_1688_display_lease(
                display=":99", wait_seconds=0
            )
            assert outer.acquired and inner.acquired
            inner.release()
            assert is_interactive_1688_display_locked(":99")
        assert not is_interactive_1688_display_locked(":99")

    asyncio.run(scenario())


def test_cross_process_contention_and_crash_safe_stale_owner_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_DISPLAY_LEASE_ROOT", str(tmp_path))
    holder = _start_holder(tmp_path)
    coordination_file = interactive_1688_display_coordination_file(":99")
    try:
        assert "acquired=0" in _run_child(tmp_path, wait="0.15")
        holder.terminate()
        holder.communicate(timeout=10)
        assert "acquired=1" in _run_child(tmp_path, wait="1")
        metadata = coordination_file.read_text(encoding="ascii")
        assert "display=:99" in metadata
        assert "pid=" in metadata
        assert coordination_file.exists()
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.communicate(timeout=10)


def test_stale_metadata_is_overwritten_without_deleting_coordination_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_DISPLAY_LEASE_ROOT", str(tmp_path))
    coordination_file = interactive_1688_display_coordination_file(":99")
    coordination_file.parent.mkdir(parents=True, exist_ok=True)
    coordination_file.write_text("pid=dead\ndisplay=:99\n", encoding="ascii")

    async def scenario() -> None:
        lease = await acquire_interactive_1688_display_lease(display=":99", wait_seconds=0)
        assert lease.acquired
        lease.release()

    asyncio.run(scenario())
    metadata = coordination_file.read_text(encoding="ascii")
    assert f"pid={os.getpid()}" in metadata
    assert "pid=dead" not in metadata
    assert coordination_file.exists()
