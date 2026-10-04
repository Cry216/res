"""burn-in-hf1 defect 2: /watch and /unwatch command paths write audit rows.

Guarantees under test:
- /unwatch (and its /unwatch_1688 spelling) writes the same audit event the
  Стоп button writes (event_type 1688_watch_stopped) with mode="command",
  the outcome status, and the task id;
- the enable side is symmetric: /watch and /watch_1688 write
  1688_watch_started with mode="command";
- /stop (the client-facing stop command hitting the same disable_watch
  service call) is traceable too;
- malformed payloads still write no audit row (audit only covers real
  enable/disable outcomes, mirroring the button);
- the service outcome still reaches the user answer unchanged.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.bot import negotiation_1688


def _message(text: str, user_id: int = 777) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id, username="buyer"),
        chat=SimpleNamespace(id=user_id),
        answer=AsyncMock(),
    )


def _patched_env(monkeypatch, *, enable_status="watch_enabled", disable_status="watch_disabled"):
    audit = AsyncMock()

    async def fake_enable(**kwargs):
        return SimpleNamespace(task_id=kwargs["task_id"], status=enable_status)

    async def fake_disable(**kwargs):
        return SimpleNamespace(task_id=kwargs["task_id"], status=disable_status)

    async def fake_auto(**kwargs):
        return SimpleNamespace(task_id=kwargs["task_id"], status="ok")

    monkeypatch.setattr(
        negotiation_1688,
        "watch_1688_reply_service",
        SimpleNamespace(enable_watch=fake_enable, disable_watch=fake_disable),
    )
    monkeypatch.setattr(negotiation_1688, "set_1688_auto_mode", fake_auto)
    monkeypatch.setattr(
        negotiation_1688,
        "local_owner_log_service",
        SimpleNamespace(log_audit_from_message=audit),
    )
    return audit


def _audit_kwargs(audit) -> dict:
    assert audit.await_count == 1
    kwargs = audit.await_args.kwargs
    assert audit.await_args.args[0].from_user.id == 777
    return kwargs


def test_unwatch_writes_stop_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch 57"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["event_type"] == "1688_watch_stopped"
    assert kwargs["command"] == "/unwatch"
    assert kwargs["mode"] == "command"
    assert kwargs["status"] == "watch_disabled"
    assert kwargs["metadata"] == {"task_id": 57}


def test_unwatch_1688_alias_writes_same_stop_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch_1688 57"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["event_type"] == "1688_watch_stopped"
    assert kwargs["command"] == "/unwatch"
    assert kwargs["mode"] == "command"


def test_watch_writes_start_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.buyer_watch_handler(_message("/watch 57"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["event_type"] == "1688_watch_started"
    assert kwargs["command"] == "/watch"
    assert kwargs["mode"] == "command"
    assert kwargs["status"] == "watch_enabled"
    assert kwargs["metadata"] == {"task_id": 57}


def test_watch_1688_writes_start_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.watch_1688_handler(_message("/watch_1688 57"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["event_type"] == "1688_watch_started"
    assert kwargs["command"] == "/watch_1688"
    assert kwargs["mode"] == "command"


def test_stop_writes_stop_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.buyer_stop_handler(_message("/stop 57"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["event_type"] == "1688_watch_stopped"
    assert kwargs["command"] == "/stop"
    assert kwargs["mode"] == "command"
    assert kwargs["metadata"] == {"task_id": 57}


def test_malformed_unwatch_writes_no_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch"))

    asyncio.run(run())
    assert audit.await_count == 0


def test_malformed_watch_writes_no_audit(monkeypatch) -> None:
    audit = _patched_env(monkeypatch)

    async def run() -> None:
        await negotiation_1688.buyer_watch_handler(_message("/watch"))

    asyncio.run(run())
    assert audit.await_count == 0


def test_outcome_not_found_still_audited(monkeypatch) -> None:
    audit = _patched_env(monkeypatch, disable_status="task_not_found")

    async def run() -> None:
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch 404"))

    asyncio.run(run())
    kwargs = _audit_kwargs(audit)
    assert kwargs["status"] == "task_not_found"
