from __future__ import annotations

import asyncio
import errno
import os
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.browser.profile_identity import resolve_browser_profile_identity

_locks: dict[str, asyncio.Lock] = {}
_held_keys: ContextVar[frozenset[str]] = ContextVar("browser_profile_lock_held_keys", default=frozenset())
_owners: dict[str, BrowserProfileLockLease] = {}


@dataclass(slots=True)
class BrowserProfileLockLease:
    profile_key: str
    acquired: bool
    _lock: asyncio.Lock | None = None
    _handle: BinaryIO | None = None
    _task: asyncio.Task[object] | None = None
    _depth: int = 1
    _owner: BrowserProfileLockLease | None = None
    _released: bool = False

    def release(self) -> None:
        if not self.acquired or self._released:
            return
        self._released = True
        owner = self._owner or self
        owner._depth -= 1
        if owner._depth > 0:
            return
        _owners.pop(self.profile_key, None)
        _held_keys.set(_held_keys.get() - {self.profile_key})
        try:
            if owner._handle is not None:
                _os_file_lock(owner._handle, acquire=False)
        finally:
            if owner._lock is not None and owner._lock.locked():
                owner._lock.release()
            if owner._handle is not None:
                owner._handle.close()


async def acquire_1688_browser_profile_lock(
    *,
    telegram_user_id: int,
    wait_seconds: float | None,
) -> BrowserProfileLockLease:
    profile_key = browser_profile_lock_key(telegram_user_id)
    held = _held_keys.get()
    task = asyncio.current_task()
    owner = _owners.get(profile_key)
    if profile_key in held and owner is not None and not owner._released and owner._task is task:
        owner._depth += 1
        return BrowserProfileLockLease(profile_key=profile_key, acquired=True, _owner=owner)

    lock = _locks.setdefault(profile_key, asyncio.Lock())
    loop = asyncio.get_running_loop()
    deadline = None if wait_seconds is None else loop.time() + max(0.0, float(wait_seconds))
    if wait_seconds is not None and wait_seconds <= 0:
        if lock.locked():
            return BrowserProfileLockLease(profile_key=profile_key, acquired=False)
        await lock.acquire()
    else:
        try:
            if wait_seconds is None:
                await lock.acquire()
            else:
                await asyncio.wait_for(lock.acquire(), timeout=wait_seconds)
        except TimeoutError:
            return BrowserProfileLockLease(profile_key=profile_key, acquired=False)

    handle: BinaryIO | None = None
    os_locked = False
    lease = None
    try:
        coordination_file = Path(profile_key).with_name(f".{Path(profile_key).name}.codex-1688-profile.lock")
        coordination_file.parent.mkdir(parents=True, exist_ok=True); coordination_file.touch(exist_ok=True)
        handle = coordination_file.open("r+b", buffering=0)
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
        while not (os_locked := _os_file_lock(handle, acquire=True)):
            remaining = float("inf") if deadline is None else deadline - loop.time()
            if remaining <= 0:
                return BrowserProfileLockLease(profile_key=profile_key, acquired=False)
            await asyncio.sleep(min(0.05, remaining))
        handle.seek(0); handle.write(f"pid={os.getpid()}\nprofile={profile_key}\n".encode()); handle.truncate()
        lease = BrowserProfileLockLease(profile_key=profile_key, acquired=True, _lock=lock, _handle=handle, _task=task)
        _held_keys.set(held | {profile_key})
        _owners[profile_key] = lease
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


def browser_profile_lock_key(telegram_user_id: int) -> str:
    return str(resolve_browser_profile_identity(telegram_user_id).user_data_dir)


def _os_file_lock(handle: BinaryIO, *, acquire: bool) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN)
    except OSError as exc:
        if acquire and exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise
    return True


def is_1688_browser_profile_locked(*, telegram_user_id: int) -> bool:
    lock = _locks.get(browser_profile_lock_key(telegram_user_id))
    return bool(lock and lock.locked())
