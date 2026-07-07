from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base, User1688AuthSession, User1688AuthSessionStatus, User1688AuthStatus
from app.db.repositories import get_user_1688_session
import app.services.user_1688_auth_browser_service as broker_module
import app.services.user_1688_session_service as session_module
from app.services.user_1688_auth_browser_service import (
    User1688AuthBrowserBroker,
    detect_1688_auth_page_state,
)
from app.services.user_1688_session_service import (
    consume_user_1688_auth_session_token,
    create_user_1688_auth_session,
)


class FakeBodyLocator:
    def __init__(self, text: str) -> None:
        self.text = text

    async def inner_text(self, **_kwargs) -> str:
        return self.text


class FakeQrButton:
    def __init__(self, page) -> None:
        self.page = page

    @property
    def first(self):
        return self

    async def is_visible(self, **_kwargs) -> bool:
        return True

    async def click(self, **_kwargs) -> None:
        self.page.actions.append("qr_click")


class FakeCookieContext:
    def __init__(self, cookies=None) -> None:
        self._cookies = list(cookies or [])

    async def cookies(self):
        return list(self._cookies)


class FakeAuthPage:
    def __init__(self, *, body_text: str = "", cookies=None) -> None:
        self.url = "about:blank"
        self.body_text = body_text
        self.context = FakeCookieContext(cookies)
        self.actions: list[str] = []

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url
        self.actions.append(f"goto:{url}")

    def get_by_text(self, _text: str, **_kwargs):
        return FakeQrButton(self)

    async def screenshot(self, **_kwargs) -> bytes:
        self.actions.append("screenshot")
        return b"fake-auth-png"

    def locator(self, selector: str):
        assert selector == "body"
        return FakeBodyLocator(self.body_text)


class FakeAuthContext:
    def __init__(self, page: FakeAuthPage) -> None:
        self.pages = [page]

    async def new_page(self) -> FakeAuthPage:
        return self.pages[0]


async def _make_db(tmp_path: Path, monkeypatch, filename: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{filename}")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(session_module, "AsyncSessionLocal", Session)
    return engine, Session


def test_auth_browser_uses_exact_commercial_profile_and_marks_connected(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_connected.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(1682256862, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        page = FakeAuthPage()
        opened_profiles: list[Path] = []
        context_closed = False

        @asynccontextmanager
        async def fake_context(profile_dir: Path):
            nonlocal context_closed
            opened_profiles.append(profile_dir)
            try:
                yield FakeAuthContext(page)
            finally:
                context_closed = True

        cleanup_calls: list[int] = []

        async def fake_cleanup(user_id: int):
            cleanup_calls.append(user_id)
            return SimpleNamespace(final_busy=False)

        states = iter(("waiting_for_scan", "connected"))

        async def fake_detect(_page):
            return next(states)

        async def no_delay(_seconds: float) -> None:
            return None

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "detect_1688_auth_page_state", fake_detect)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=no_delay)

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_status(consumed.session)

        expected_profile = (profile_root / "client_1682256862").resolve(strict=False)
        assert opened_profiles == [expected_profile]
        assert cleanup_calls == [1682256862, 1682256862]
        assert context_closed is True
        assert status.status == "connected"
        assert status.screenshot_available is True
        assert await broker.get_screenshot(consumed.session) == b"fake-auth-png"
        assert page.actions[0].startswith("goto:https://login.1688.com/")
        assert "qr_click" in page.actions
        assert not any("send" in action for action in page.actions)

        async with Session() as db_session:
            auth_record = (
                await db_session.execute(select(User1688AuthSession).where(User1688AuthSession.id == consumed.session.id))
            ).scalar_one()
            user_session = await get_user_1688_session(1682256862, session=db_session)
        assert auth_record.status == User1688AuthSessionStatus.CONNECTED.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.CONNECTED.value
        await engine.dispose()

    asyncio.run(run())


def test_login_ui_is_waiting_for_scan_not_connected() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 "
                "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7 \u626b\u7801\u767b\u5f55"
            ),
            cookies=[{"name": "cookie2", "value": "must-not-override-login-ui"}],
        )
        page.url = "https://login.1688.com/member/signin.htm"

        assert await detect_1688_auth_page_state(page) == "waiting_for_scan"

    asyncio.run(run())


def test_connected_detection_requires_authenticated_signal() -> None:
    async def run() -> None:
        public_product = FakeAuthPage(body_text="product price")
        public_product.url = "https://detail.1688.com/offer/123.html"
        connected_product = FakeAuthPage(
            body_text="product price",
            cookies=[{"name": "cookie2", "value": "authenticated"}],
        )
        connected_product.url = "https://detail.1688.com/offer/123.html"

        assert await detect_1688_auth_page_state(public_product) == "login_required"
        assert await detect_1688_auth_page_state(connected_product) == "connected"

    asyncio.run(run())


def test_auth_browser_timeout_closes_context_cleans_profile_and_marks_expired(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_timeout.db")
        base_time = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        async with Session() as db_session:
            created = await create_user_1688_auth_session(
                42,
                now=base_time,
                expires_in=timedelta(seconds=1),
                session=db_session,
            )
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token, now=base_time)
        assert consumed.session is not None

        page = FakeAuthPage()
        context_closed = False

        @asynccontextmanager
        async def fake_context(_profile_dir: Path):
            nonlocal context_closed
            try:
                yield FakeAuthContext(page)
            finally:
                context_closed = True

        cleanup_calls: list[int] = []

        async def fake_cleanup(user_id: int):
            cleanup_calls.append(user_id)
            return SimpleNamespace(final_busy=False)

        current_time = [base_time]

        def clock() -> datetime:
            return current_time[0]

        async def advance_time(_seconds: float) -> None:
            current_time[0] = base_time + timedelta(seconds=2)

        async def waiting_state(_page):
            return "waiting_for_scan"

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "detect_1688_auth_page_state", waiting_state)
        broker = User1688AuthBrowserBroker(
            poll_interval_seconds=0.05,
            clock=clock,
            sleep=advance_time,
        )

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        assert context_closed is True
        assert cleanup_calls == [42, 42]

        async with Session() as db_session:
            auth_record = (
                await db_session.execute(select(User1688AuthSession).where(User1688AuthSession.id == consumed.session.id))
            ).scalar_one()
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record.status == User1688AuthSessionStatus.EXPIRED.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.EXPIRED.value
        await engine.dispose()

    asyncio.run(run())
