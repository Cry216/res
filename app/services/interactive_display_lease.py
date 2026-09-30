from __future__ import annotations

import asyncio
import errno
import os
import re
import tempfile
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


_DISPLAY_PATTERN = re.compile(r"^:[0-9]+(?:\.[0-9]+)?$")
_locks: dict[str, asyncio.Lock] = {}
_held_displays: ContextVar[frozenset[str]] = ContextVar(
    "interactive_1688_display_held", default=frozenset()
)
_owners: dict[str, Interactive1688DisplayLease] = {}


@dataclass(slots=True)
class Interactive1688DisplayLease:
    display: str
    acquired: bool
    coordination_file: Path | None = None
    _lock: asyncio.Lock | None = None
    _handle: BinaryIO | None = None
    _task: asyncio.Task[object] | None = None
    _depth: int = 1
    _owner: Interactive1688DisplayLease | None = None
    _released: bool = False

    async def __aenter__(self) -> Interactive1688DisplayLease:
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback) -> None:
        self.release()

    def release(self) -> None:
        if not self.acquired or self._released:
            return
        self._released = True
        owner = self._owner or self
        owner._depth -= 1
        if owner._depth > 0:
            return
        _owners.pop(self.display, None)
        _held_displays.set(_held_displays.get() - {self.display})
        try:
            if owner._handle is not None:
                _os_file_lock(owner._handle, acquire=False)
        finally:
            if owner._lock is not None and owner._lock.locked():
                owner._lock.release()
            if owner._handle is not None:
                owner._handle.close()


async def acquire_interactive_1688_display_lease(
    *,
    display: str = ":99",
    wait_seconds: float | None,
) -> Interactive1688DisplayLease:
    normalized = normalize_interactive_1688_display(display)
    held = _held_displays.get()
    task = asyncio.current_task()
    owner = _owners.get(normalized)
    if normalized in held and owner is not None and owner._task is task:
        owner._depth += 1
        return Interactive1688DisplayLease(
            display=normalized,
            acquired=True,
            coordination_file=owner.coordination_file,
            _owner=owner,
        )

    lock = _locks.setdefault(normalized, asyncio.Lock())
    loop = asyncio.get_running_loop()
    deadline = None if wait_seconds is None else loop.time() + max(0.0, float(wait_seconds))
    if wait_seconds is not None and wait_seconds <= 0:
        if lock.locked():
            return Interactive1688DisplayLease(display=normalized, acquired=False)
        await lock.acquire()
    else:
        try:
            if wait_seconds is None:
                await lock.acquire()
            else:
                await asyncio.wait_for(lock.acquire(), timeout=max(0.0, float(wait_seconds)))
        except TimeoutError:
            return Interactive1688DisplayLease(display=normalized, acquired=False)

    coordination_file = interactive_1688_display_coordination_file(normalized)
    handle: BinaryIO | None = None
    os_locked = False
    lease: Interactive1688DisplayLease | None = None
    try:
        coordination_file.parent.mkdir(parents=True, exist_ok=True)
        coordination_file.touch(exist_ok=True)
        handle = coordination_file.open("r+b", buffering=0)
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
        while not (os_locked := _os_file_lock(handle, acquire=True)):
            remaining = float("inf") if deadline is None else deadline - loop.time()
            if remaining <= 0:
                return Interactive1688DisplayLease(
                    display=normalized,
                    acquired=False,
                    coordination_file=coordination_file,
                )
            await asyncio.sleep(min(0.05, remaining))
        handle.seek(0)
        handle.write(f"pid={os.getpid()}\ndisplay={normalized}\n".encode("ascii"))
        handle.truncate()
        lease = Interactive1688DisplayLease(
            display=normalized,
            acquired=True,
            coordination_file=coordination_file,
            _lock=lock,
            _handle=handle,
            _task=task,
        )
        _held_displays.set(held | {normalized})
        _owners[normalized] = lease
        return lease
    finally:
        if lease is None:
            if handle is not None:
                try:
                    if os_locked:
                        _os_file_lock(handle, acquire=False)
                finally:
                    handle.close()
            if lock.locked():
                lock.release()


def normalize_interactive_1688_display(display: str) -> str:
    normalized = str(display or "").strip()
    if _DISPLAY_PATTERN.fullmatch(normalized) is None:
        raise ValueError("interactive_1688_display_invalid")
    return normalized


def interactive_1688_display_coordination_file(display: str = ":99") -> Path:
    normalized = normalize_interactive_1688_display(display)
    configured_root = os.getenv("SUPPLIER_1688_DISPLAY_LEASE_ROOT", "").strip()
    root = (
        Path(configured_root).expanduser()
        if configured_root
        else Path(tempfile.gettempdir()) / "techno1688-display-leases"
    ).resolve(strict=False)
    safe_name = normalized.removeprefix(":").replace(".", "-")
    return root / f"interactive-display-{safe_name}.lock"


def is_interactive_1688_display_locked(display: str = ":99") -> bool:
    lock = _locks.get(normalize_interactive_1688_display(display))
    return bool(lock and lock.locked())


def _os_file_lock(handle: BinaryIO, *, acquire: bool) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(
                handle.fileno(),
                msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK,
                1,
            )
        else:
            import fcntl

            fcntl.flock(
                handle.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN,
            )
    except OSError as exc:
        if acquire and exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise
    return True
