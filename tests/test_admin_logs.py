from __future__ import annotations

import asyncio

from app.bot import admin_logs
from app.core.config import parse_admin_telegram_ids


class FakeUser:
    id = 123
    username = "owner"
    first_name = "Owner"
    language_code = "ru"


class FakeChat:
    id = 123


class FakeMessage:
    def __init__(self) -> None:
        self.from_user = FakeUser()
        self.chat = FakeChat()
        self.answers: list[str] = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


class DenyAdminService:
    def is_admin(self, telegram_user_id: int | None) -> bool:
        return False


def test_parse_admin_telegram_ids_ignores_invalid_values() -> None:
    assert parse_admin_telegram_ids("123, bad, 456,123") == (123, 456)


def test_non_admin_cannot_access_admin_logs(monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setattr(admin_logs, "local_owner_log_service", DenyAdminService())
        message = FakeMessage()

        await admin_logs.admin_logs_handler(message)

        assert message.answers == ["Недостаточно прав."]

    asyncio.run(run())
