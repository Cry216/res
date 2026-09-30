from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass


logger = logging.getLogger(__name__)


@dataclass
class ChromeHeavyJobLease:
    _guard: "ChromeHeavyJobGuard"
    chrome_job_type: str
    task_id: int | None
    user_id: int | None
    _released: bool = False

    def release(self) -> None:
        if self._released:
            return
        self._guard.release(self)
        self._released = True


class ChromeHeavyJobGuard:
    """One non-blocking 1688 Chrome job slot for the current bot process."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active_lease: ChromeHeavyJobLease | None = None

    async def try_acquire(
        self,
        *,
        chrome_job_type: str,
        task_id: int | None = None,
        user_id: int | None = None,
    ) -> ChromeHeavyJobLease | None:
        if self._lock.locked():
            logger.info(
                "heavy_job_chrome_busy chrome_job_type=%s task_id=%s user_id=%s",
                chrome_job_type,
                task_id,
                user_id,
            )
            return None

        # An unlocked asyncio.Lock acquires without yielding, so the check and
        # reservation are atomic within the bot's single event loop.
        await self._lock.acquire()
        lease = ChromeHeavyJobLease(
            _guard=self,
            chrome_job_type=chrome_job_type,
            task_id=task_id,
            user_id=user_id,
        )
        self._active_lease = lease
        logger.info(
            "heavy_job_chrome_acquired chrome_job_type=%s task_id=%s user_id=%s",
            chrome_job_type,
            task_id,
            user_id,
        )
        return lease

    def release(self, lease: ChromeHeavyJobLease) -> None:
        if self._active_lease is not lease:
            return

        self._active_lease = None
        self._lock.release()
        logger.info(
            "heavy_job_chrome_released chrome_job_type=%s task_id=%s user_id=%s",
            lease.chrome_job_type,
            lease.task_id,
            lease.user_id,
        )


chrome_heavy_job_guard = ChromeHeavyJobGuard()
