from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


@dataclass(slots=True)
class _InteractiveAccessState:
    authorized: bool = False
    revoked: asyncio.Event = field(default_factory=asyncio.Event)
    drained: asyncio.Event = field(default_factory=asyncio.Event)
    connection_count: int = 0

    def __post_init__(self) -> None:
        self.revoked.set()
        self.drained.set()


@dataclass(slots=True)
class InteractiveAccessConnectionLease:
    auth_session_id: int
    revoked: asyncio.Event
    _registry: InteractiveConnectAccessRegistry
    _released: bool = False

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._registry._release_connection(self.auth_session_id)


class InteractiveConnectAccessRegistry:
    """Revocable viewer ownership for the single interactive display."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._states: dict[int, _InteractiveAccessState] = {}

    async def authorize(self, auth_session_id: int) -> bool:
        key = int(auth_session_id)
        async with self._lock:
            state = self._states.setdefault(key, _InteractiveAccessState())
            if state.connection_count:
                return False
            state.authorized = True
            state.revoked = asyncio.Event()
            state.drained.set()
            return True

    async def register_connection(
        self,
        auth_session_id: int,
    ) -> InteractiveAccessConnectionLease | None:
        key = int(auth_session_id)
        async with self._lock:
            state = self._states.setdefault(key, _InteractiveAccessState())
            if not state.authorized or state.revoked.is_set():
                return None
            state.connection_count += 1
            state.drained.clear()
            return InteractiveAccessConnectionLease(
                auth_session_id=key,
                revoked=state.revoked,
                _registry=self,
            )

    async def revoke_and_wait(
        self,
        auth_session_id: int,
        *,
        wait_seconds: float = 3.0,
    ) -> bool:
        key = int(auth_session_id)
        async with self._lock:
            state = self._states.setdefault(key, _InteractiveAccessState())
            state.authorized = False
            state.revoked.set()
            drained = state.drained
            if state.connection_count == 0:
                drained.set()
                return True
        try:
            await asyncio.wait_for(
                drained.wait(),
                timeout=max(0.0, float(wait_seconds)),
            )
            return True
        except TimeoutError:
            return False

    async def _release_connection(self, auth_session_id: int) -> None:
        key = int(auth_session_id)
        async with self._lock:
            state = self._states.get(key)
            if state is None or state.connection_count <= 0:
                return
            state.connection_count -= 1
            if state.connection_count == 0:
                state.drained.set()


interactive_connect_access_registry = InteractiveConnectAccessRegistry()
