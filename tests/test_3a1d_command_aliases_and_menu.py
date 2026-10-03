"""Phase 3a-1d: short command aliases + programmatic client command menu.

Guarantees under test:
- each short alias is registered on the SAME handler as its long canonical
  command (one shared Command filter), so parsing and ownership/validity
  checks are identical by construction, and no other command claims the alias;
- calling a handler with the alias spelling reaches the same service flow
  with the same arguments as the long spelling;
- the startup menu payload is exactly the client journey list (short names
  only, Russian descriptions), and runner registers it on the bot before
  polling starts;
- menu registration failure never blocks bot startup.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import Command
from aiogram.types import BotCommand, Chat, Message, User

from app.bot import command_menu, negotiation_1688
from app.bot.command_menu import (
    CLIENT_COMMAND_MENU_SPEC,
    client_command_menu,
    register_client_command_menu,
)


ALIAS_PARITY = {
    # alias -> canonical long command (must live on the SAME handler)
    "check": "check_1688_reply",
    "reply": "send_1688_reply",
    "draft": "pending_1688_reply",
    "first": "send_1688_initial",
    "summary": "summary_1688",
    "list": "negotiation_list",
    "connect": "connect_1688",
    "unwatch": "unwatch_1688",
}

OPERATOR_COMMANDS = (
    "auto_1688_on",
    "auto_1688_off",
    "auto_1688_status",
    "negotiation_mode",
    "preflight_1688_reply",
    "diagnose_1688_chat",
    "repair_1688_chat_url",
    "revoke_1688_auth_link",
)


def _message(text: str, user_id: int = 777) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id, username="buyer"),
        chat=SimpleNamespace(id=user_id),
        answer=AsyncMock(),
    )


def _aiogram_message(text: str) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(),
        chat=Chat(id=777, type="private"),
        from_user=User(id=777, is_bot=False, first_name="Buyer", username="buyer"),
        text=text,
    )


def _handler_command_filters(handler) -> list[Command]:
    """Command filters of a router handler (aiogram wraps them in FilterObject)."""
    found: list[Command] = []
    for filter_obj in handler.filters or []:
        callback = getattr(filter_obj, "callback", filter_obj)
        if isinstance(callback, Command):
            found.append(callback)
    return found


def _router_command_registrations() -> dict[str, str]:
    """command name -> handler __name__ for every Command() filter in the router."""
    registrations: dict[str, str] = {}
    for handler in negotiation_1688.router.message.handlers:
        for command_filter in _handler_command_filters(handler):
            for name in command_filter.commands:
                assert name not in registrations, f"command {name} registered twice"
                registrations[name] = handler.callback.__name__
    return registrations


def test_alias_and_long_share_one_handler() -> None:
    registrations = _router_command_registrations()
    for alias, long_command in ALIAS_PARITY.items():
        assert long_command in registrations, long_command
        assert registrations[alias] == registrations[long_command], (
            f"/{alias} must route to the /{long_command} handler, "
            f"got {registrations.get(alias)!r} vs {registrations[long_command]!r}"
        )


def test_long_commands_still_registered_with_operator_commands() -> None:
    registrations = _router_command_registrations()
    for name in ALIAS_PARITY.values():
        assert name in registrations, name
    for operator_name in OPERATOR_COMMANDS:
        assert operator_name in registrations, operator_name


def test_existing_short_commands_untouched() -> None:
    registrations = _router_command_registrations()
    for name in ("new", "my", "watch", "data"):
        assert name in registrations, name


def test_no_other_bot_module_registers_alias_names() -> None:
    alias_names = set(ALIAS_PARITY)
    pattern = re.compile(r"Command\(\s*[\"']([a-z0-9_]+)[\"']")
    repo_root = Path(__file__).resolve().parents[1]
    offenders: list[str] = []
    for directory in ("app/bot", "src/handlers"):
        for path in sorted((repo_root / directory).glob("*.py")):
            if path.name == "negotiation_1688.py":
                continue
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                if match.group(1) in alias_names:
                    offenders.append(f"{path.name}: {match.group(1)}")
    assert offenders == []


def test_command_filter_accepts_alias_and_long_text() -> None:
    async def run() -> None:
        name_to_filter: dict[str, Command] = {}
        for handler in negotiation_1688.router.message.handlers:
            for command_filter in _handler_command_filters(handler):
                for name in command_filter.commands:
                    name_to_filter[name] = command_filter
        for alias, long_command in ALIAS_PARITY.items():
            for name in (alias, long_command):
                matched = await name_to_filter[name](_aiogram_message(f"/{name} 57"), bot=None)
                assert matched is not False, f"/{name} not matched by its Command filter"

    asyncio.run(run())


def test_check_alias_reaches_same_service_call(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_check_reply(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            final_result="no_new_reply",
            task_id=57,
            canonical_state=None,
            error=None,
            task=None,
            offer_id="903999985494",
            strict_chat_url_valid=True,
            translation_failed=False,
            suggested_reply_failed=False,
            matching_profile_process_count=0,
            browser_profile_busy=False,
            supplier_name=None,
            original_text=None,
            translation_ru=None,
        )

    async def fake_try_acquire(**kwargs):
        return SimpleNamespace(release=lambda: None)

    audit = AsyncMock()
    monkeypatch.setattr(
        negotiation_1688, "check_1688_reply_service", SimpleNamespace(check_reply=fake_check_reply)
    )
    monkeypatch.setattr(
        negotiation_1688, "chrome_heavy_job_guard", SimpleNamespace(try_acquire=fake_try_acquire)
    )
    monkeypatch.setattr(
        negotiation_1688, "local_owner_log_service", SimpleNamespace(log_audit_from_message=audit)
    )

    async def run() -> None:
        await negotiation_1688.check_1688_reply_handler(_message("/check_1688_reply 57"))
        await negotiation_1688.check_1688_reply_handler(_message("/check 57"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {
        "task_id": 57,
        "telegram_user_id": 777,
        "force_reanalyze": False,
    }
    assert audit.await_count == 2


def test_reply_alias_reaches_same_send_flow(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_core(*, task_id: int, telegram_user_id: int):
        calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id})
        outcome = SimpleNamespace(
            final_result="no_pending_reply",
            task_id=task_id,
            task=None,
            error=None,
            sent=False,
            send_clicked=False,
            send_verified_by=None,
            browser_profile_busy=False,
            message=None,
        )
        return outcome, None

    audit = AsyncMock()
    monkeypatch.setattr(negotiation_1688, "_send_latest_pending_reply_core", fake_core)
    monkeypatch.setattr(
        negotiation_1688, "local_owner_log_service", SimpleNamespace(log_audit_from_message=audit)
    )

    async def run() -> None:
        await negotiation_1688.send_1688_reply_handler(_message("/send_1688_reply 57"))
        await negotiation_1688.send_1688_reply_handler(_message("/reply 57"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {"task_id": 57, "telegram_user_id": 777}
    assert audit.await_count == 2


def test_draft_alias_reaches_same_pending_lookup(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_pending(**kwargs):
        calls.append(kwargs)
        return None, None

    monkeypatch.setattr(negotiation_1688, "get_valid_pending_1688_reply_suggestion", fake_pending)
    msg_long = _message("/pending_1688_reply 57")
    msg_alias = _message("/draft 57")

    async def run() -> None:
        await negotiation_1688.pending_1688_reply_handler(msg_long)
        await negotiation_1688.pending_1688_reply_handler(msg_alias)

    asyncio.run(run())
    assert calls[0] == calls[1] == {"task_id": 57, "telegram_user_id": 777}
    long_text = msg_long.answer.await_args.args[0]
    alias_text = msg_alias.answer.await_args.args[0]
    assert long_text == alias_text == "Заявка #57 не найдена."


def test_first_alias_reaches_same_send_flow(monkeypatch) -> None:
    approval_calls: list[dict] = []
    send_calls: list[dict] = []

    async def fake_approval(**kwargs):
        approval_calls.append(kwargs)
        return SimpleNamespace(approval_token="tok", draft_revision=1, draft_hash="hash")

    async def fake_send(**kwargs):
        send_calls.append(kwargs)
        return SimpleNamespace(
            final_result="no_pending_reply",
            task_id=kwargs["task_id"],
            task=None,
            error=None,
            sent=False,
            send_clicked=False,
            send_verified_by=None,
            browser_profile_busy=False,
            message=None,
        )

    async def fake_try_acquire(**kwargs):
        return SimpleNamespace(release=lambda: None)

    audit = AsyncMock()
    monkeypatch.setattr(
        negotiation_1688, "chrome_heavy_job_guard", SimpleNamespace(try_acquire=fake_try_acquire)
    )
    monkeypatch.setattr(negotiation_1688, "issue_pending_1688_send_approval", fake_approval)
    monkeypatch.setattr(
        negotiation_1688,
        "send_1688_reply_service",
        SimpleNamespace(send_latest_pending_reply=fake_send),
    )
    monkeypatch.setattr(
        negotiation_1688, "local_owner_log_service", SimpleNamespace(log_audit_from_message=audit)
    )

    async def run() -> None:
        await negotiation_1688.send_1688_initial_handler(_message("/send_1688_initial 57"))
        await negotiation_1688.send_1688_initial_handler(_message("/first 57"))

    asyncio.run(run())
    assert approval_calls[0] == approval_calls[1] == {"task_id": 57, "telegram_user_id": 777}
    assert send_calls[0] == send_calls[1]
    assert send_calls[0]["telegram_user_id"] == 777
    assert audit.await_count == 2


def test_summary_alias_reaches_same_summary_call(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_build_1688_summary(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(telegram_text="Сводка по заявке #57.")

    monkeypatch.setattr(
        negotiation_1688,
        "negotiation_summary_service",
        SimpleNamespace(build_1688_summary=fake_build_1688_summary),
    )

    async def run() -> None:
        await negotiation_1688.summary_1688_handler(_message("/summary_1688 57"))
        await negotiation_1688.summary_1688_handler(_message("/summary 57"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {"task_id": 57, "telegram_user_id": 777}


def test_list_alias_reaches_same_list_call(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_list(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(negotiation_1688, "list_negotiation_tasks_for_user", fake_list)

    async def run() -> None:
        await negotiation_1688.negotiation_list_handler(_message("/negotiation_list"))
        await negotiation_1688.negotiation_list_handler(_message("/list"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {"telegram_id": 777, "status_filter": None, "limit": 10}


def test_connect_alias_reaches_same_connect_flow(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_prepare(telegram_user_id: int):
        calls.append({"telegram_user_id": telegram_user_id})
        return SimpleNamespace(
            latest_auth_link=None,
            latest_auth_session_expires_at=None,
            latest_auth_session_status="",
            latest_auth_session_is_expired=False,
            last_auth_error=None,
            profile_dir="/p",
            auth_status="auth_link_pending",
        )

    monkeypatch.setattr(
        negotiation_1688, "require_public_1688_auth_base_url", lambda: "https://example.com/auth/1688"
    )
    monkeypatch.setattr(
        negotiation_1688, "user_1688_session_service", SimpleNamespace(prepare_connection=fake_prepare)
    )

    async def run() -> None:
        await negotiation_1688.connect_1688_handler(_message("/connect_1688"))
        await negotiation_1688.connect_1688_handler(_message("/connect"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {"telegram_user_id": 777}


def test_unwatch_alias_reaches_same_watch_flow(monkeypatch) -> None:
    calls: list[dict] = []

    async def fake_disable(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            status="watch_disabled",
            task_id=57,
            limit_decision=SimpleNamespace(active_count=0, max_allowed=3),
        )

    monkeypatch.setattr(
        negotiation_1688, "watch_1688_reply_service", SimpleNamespace(disable_watch=fake_disable)
    )

    async def run() -> None:
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch_1688 57"))
        await negotiation_1688.unwatch_1688_handler(_message("/unwatch 57"))

    asyncio.run(run())
    assert calls[0] == calls[1] == {"task_id": 57, "telegram_user_id": 777}


def test_client_menu_spec_exact_payload() -> None:
    assert CLIENT_COMMAND_MENU_SPEC == (
        ("new", "Новая сделка: пришли ссылку на товар 1688 и что узнать"),
        ("my", "Мои сделки: список, слежки, что делает бот"),
        ("check", "Проверить поставщика: свежие ответы и черновик"),
        ("reply", "Отправить черновик ответа поставщику"),
        ("draft", "Показать текущий черновик ответа"),
        ("data", "Записать данные в заявку (количество, сроки, условия)"),
        ("summary", "Сводка по сделке: что выяснили"),
        ("list", "Список сделок"),
        ("watch", "Включить слежку за заявкой"),
        ("unwatch", "Выключить слежку за заявкой"),
        ("connect", "Подключить аккаунт 1688"),
    )


def test_client_menu_builder_order_and_types() -> None:
    menu = client_command_menu()
    assert [item.command for item in menu] == [name for name, _ in CLIENT_COMMAND_MENU_SPEC]
    assert all(isinstance(item, BotCommand) for item in menu)
    assert all(item.description for item in menu)


def test_client_menu_skips_operator_commands() -> None:
    menu_names = {name for name, _ in CLIENT_COMMAND_MENU_SPEC}
    for operator_name in OPERATOR_COMMANDS + tuple(ALIAS_PARITY.values()) + ("watch_1688_status",):
        assert operator_name not in menu_names, operator_name


def test_register_client_command_menu_sends_exact_payload() -> None:
    async def run() -> None:
        bot = SimpleNamespace(set_my_commands=AsyncMock())
        assert await register_client_command_menu(bot) is True
        bot.set_my_commands.assert_awaited_once_with(client_command_menu())

    asyncio.run(run())


def test_register_client_command_menu_survives_telegram_failure() -> None:
    async def run() -> None:
        async def boom(commands):
            raise RuntimeError("telegram unreachable")

        bot = SimpleNamespace(set_my_commands=boom)
        assert await register_client_command_menu(bot) is False

    asyncio.run(run())


def test_runner_startup_registers_client_menu_before_polling(monkeypatch) -> None:
    from app.bot import runner as runner_module

    assert runner_module.register_client_command_menu is command_menu.register_client_command_menu

    registered: list[object] = []

    async def fake_register(bot):
        registered.append(bot)
        return True

    class StopPolling(Exception):
        pass

    class FakeBot:
        def __init__(self, token=None):
            self.token = token

        async def get_me(self):
            return SimpleNamespace(id=1, username="test_bot", first_name="Test")

        async def delete_webhook(self, drop_pending_updates=False):
            return True

    class FakeDispatcher:
        def __init__(self):
            self.included = []

        def include_router(self, router):
            self.included.append(router)

        async def start_polling(self, bot):
            raise StopPolling

    async def fake_run_forever(bot=None):
        await asyncio.sleep(3600)

    monkeypatch.setattr(runner_module, "register_client_command_menu", fake_register)
    monkeypatch.setattr(runner_module, "validate_bot_token", lambda token: token)
    monkeypatch.setattr(runner_module, "init_db", AsyncMock())
    monkeypatch.setattr(runner_module, "_log_instance_configuration", lambda: None)
    monkeypatch.setattr(runner_module, "Bot", FakeBot)
    monkeypatch.setattr(runner_module, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(runner_module.watch_1688_reply_service, "run_forever", fake_run_forever)

    with pytest.raises(StopPolling):
        asyncio.run(runner_module.main())

    assert len(registered) == 1
    assert isinstance(registered[0], FakeBot)
