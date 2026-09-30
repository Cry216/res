from __future__ import annotations

import asyncio

from app.services.interactive_connect_access import InteractiveConnectAccessRegistry


def test_access_registry_revokes_and_drains_existing_viewer() -> None:
    async def scenario() -> None:
        registry = InteractiveConnectAccessRegistry()
        assert await registry.authorize(501) is True
        lease = await registry.register_connection(501)
        assert lease is not None

        revoke = asyncio.create_task(registry.revoke_and_wait(501, wait_seconds=1))
        await asyncio.wait_for(lease.revoked.wait(), timeout=1)
        assert await registry.register_connection(501) is None
        assert revoke.done() is False
        await lease.release()
        assert await revoke is True

    asyncio.run(scenario())


def test_access_registry_is_session_isolated_and_reauthorization_is_fail_closed() -> None:
    async def scenario() -> None:
        registry = InteractiveConnectAccessRegistry()
        assert await registry.authorize(501) is True
        first = await registry.register_connection(501)
        assert first is not None
        assert await registry.authorize(501) is False

        # The viewer is bound to one protected display. A live connection for
        # the old exact auth session blocks a different runtime until drain.
        assert await registry.authorize(502) is False
        assert await registry.register_connection(502) is None
        await first.release()
        assert await registry.revoke_and_wait(501, wait_seconds=0) is True

        assert await registry.authorize(502) is True
        second = await registry.register_connection(502)
        assert second is not None
        assert second.revoked is not first.revoked

        await second.release()
        assert await registry.revoke_and_wait(502, wait_seconds=0) is True

    asyncio.run(scenario())
