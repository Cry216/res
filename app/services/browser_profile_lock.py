from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass

from app.browser.browser_session import browser_profile_dir

_locks: dict[str, asyncio.Lock] = {}
_held_keys: ContextVar[frozenset[str]] = ContextVar("browser_profile_lock_held_keys", default=frozenset())


@dataclass(slots=True)
class BrowserProfileLockLease:
    profile_key: str
    acquired: bool
    _lock: asyncio.Lock | None = None
    _token: object | None = None

    def release(self) -> None:
        if not self.acquired:
            return
        if self._token is not None:
            _held_keys.reset(self._token)
            self._token = None
        if self._lock is not None and self._lock.locked():
            self._lock.release()
            self._lock = None


async def acquire_1688_browser_profile_lock(
    *,
    telegram_user_id: int,
    wait_seconds: float | None,
) -> BrowserProfileLockLease:
    profile_key = browser_profile_lock_key(telegram_user_id)
    held = _held_keys.get()
    if profile_key in held:
        return BrowserProfileLockLease(profile_key=profile_key, acquired=True)

    lock = _locks.setdefault(profile_key, asyncio.Lock())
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

    token = _held_keys.set(held | {profile_key})
    return BrowserProfileLockLease(profile_key=profile_key, acquired=True, _lock=lock, _token=token)


def browser_profile_lock_key(telegram_user_id: int) -> str:
    return str(browser_profile_dir(telegram_user_id).expanduser().resolve(strict=False))


def is_1688_browser_profile_locked(*, telegram_user_id: int) -> bool:
    lock = _locks.get(browser_profile_lock_key(telegram_user_id))
    return bool(lock and lock.locked())
