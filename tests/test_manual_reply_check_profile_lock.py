from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import app.services.check_1688_reply_service as reply_service
from app.browser.controller_1688 import BrowserChatReadResult
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.check_1688_reply_service import UcReadOnly1688Browser


_CHAT_URL = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123"


def test_manual_reply_check_acquires_and_releases_cross_process_profile_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    class Lease:
        acquired = True
        profile_key = "profile-42"

        def release(self) -> None:
            calls.append(("release", None))

    async def acquire(**kwargs):
        calls.append(("acquire", kwargs))
        return Lease()

    async def read(**kwargs):
        calls.append(("read", kwargs))
        return BrowserChatReadResult(True, [], [], browser_started=True, chat_opened=True)

    monkeypatch.setattr(reply_service, "acquire_1688_browser_profile_lock", acquire)
    monkeypatch.setattr(reply_service, "read_1688_chat_messages_with_uc", read)

    result = asyncio.run(
        UcReadOnly1688Browser().read_chat_messages(
            telegram_user_id=42,
            chat_url=_CHAT_URL,
        )
    )

    assert result.success is True
    assert [name for name, _ in calls] == ["acquire", "read", "release"]
    assert calls[0][1] == {"telegram_user_id": 42, "wait_seconds": 0}


def test_same_user_manual_reply_check_is_rejected_while_other_user_isolated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "browser_profiles_commercial"
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))
    browser_calls: list[int] = []

    async def read(**kwargs):
        browser_calls.append(int(kwargs["user_id"]))
        return BrowserChatReadResult(True, [], [], browser_started=True, chat_opened=True)

    monkeypatch.setattr(reply_service, "read_1688_chat_messages_with_uc", read)

    async def scenario() -> None:
        connect_owner = await acquire_1688_browser_profile_lock(
            telegram_user_id=42,
            wait_seconds=0,
        )
        assert connect_owner.acquired
        try:
            same_user = await asyncio.create_task(
                UcReadOnly1688Browser().read_chat_messages(
                    telegram_user_id=42,
                    chat_url=_CHAT_URL,
                )
            )
            different_user = await asyncio.create_task(
                UcReadOnly1688Browser().read_chat_messages(
                    telegram_user_id=77,
                    chat_url=_CHAT_URL,
                )
            )
        finally:
            connect_owner.release()

        assert same_user.success is False
        assert same_user.error == "browser_profile_busy"
        assert same_user.browser_profile_busy is True
        assert different_user.success is True
        assert browser_calls == [77]

    asyncio.run(scenario())
