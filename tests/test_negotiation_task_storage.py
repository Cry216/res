from __future__ import annotations

import asyncio
import builtins
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.main import app as api_app
from app.api.routes import auth_1688 as auth_1688_route
from app.db.models import Base, NegotiationTaskStatus, User1688AuthSession, User1688AuthSessionStatus, User1688AuthStatus
from app.db.repositories import (
    create_negotiation_task,
    find_sent_negotiation_task_for_product,
    get_negotiation_memory,
    get_negotiation_task,
    get_or_create_user_1688_session,
    get_user_1688_session,
    mark_user_1688_connected,
    mark_user_1688_disconnected,
    mark_user_1688_failed,
    resolve_user_1688_profile_dir,
    save_negotiation_check_context,
    save_negotiation_memory,
    save_negotiation_message,
    sent_followup_message_exists,
    set_user_1688_auth_status,
    update_negotiation_task,
)
import app.services.user_1688_session_service as user_1688_session_module
from app.services.user_1688_auth_browser_service import AuthBrowserStatusView
from app.services.user_1688_session_service import (
    User1688SessionService,
    build_auth_link,
    create_user_1688_auth_session,
    get_accessible_auth_session_by_token,
    get_auth_session_by_token,
    get_valid_auth_session_by_token,
    revoke_user_1688_auth_sessions,
)


@pytest.fixture(autouse=True)
def _configured_public_1688_auth_base_url(monkeypatch) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")


class FakeAuthBrowserBroker:
    def __init__(self) -> None:
        self.start_calls = []
        self.refresh_calls = []
        self.restart_calls = []
        self.email_code_request_calls = []
        self.email_code_submit_calls = []
        self.statuses: dict[int, str] = {}
        self.screenshots: dict[int, bytes] = {}
        self.last_errors: dict[int, str] = {}

    async def start(self, session):
        self.start_calls.append(session)
        status = self.statuses.get(session.id, "browser_starting")
        return AuthBrowserStatusView(
            auth_session_id=session.id,
            status=status,
            screenshot_available=session.id in self.screenshots,
            runtime_active=status not in {"connected", "failed"},
            last_error=self.last_errors.get(session.id),
        )

    async def get_status(self, session):
        return AuthBrowserStatusView(
            auth_session_id=session.id,
            status=self.statuses.get(session.id, "waiting_for_scan"),
            screenshot_available=session.id in self.screenshots,
            runtime_active=self.statuses.get(session.id, "waiting_for_scan") not in {"connected", "failed"},
            last_error=self.last_errors.get(session.id),
        )

    async def get_runtime_state(self, session):
        return await self.get_status(session)

    async def get_screenshot(self, session):
        return self.screenshots.get(session.id)

    async def refresh_qr_for_session(self, session):
        self.refresh_calls.append(session)
        return AuthBrowserStatusView(
            auth_session_id=session.id,
            status=self.statuses.get(session.id, "waiting_for_scan"),
            screenshot_available=session.id in self.screenshots,
            qr_expired=False,
            runtime_active=True,
        )

    async def refresh_qr(self, session):
        return await self.refresh_qr_for_session(session)

    async def restart_runtime_for_session(self, session):
        self.restart_calls.append(session)
        return AuthBrowserStatusView(session.id, "browser_starting", False, runtime_active=True)

    async def request_email_verification_code_for_session(self, session):
        self.email_code_request_calls.append(session)
        return AuthBrowserStatusView(
            session.id,
            "email_verification_required",
            False,
            runtime_active=True,
            security_challenge_detected=True,
            email_challenge_detected=True,
            masked_email="b***r@example.com",
            email_code_request_cooldown_seconds=60,
        )

    async def submit_email_verification_code_for_session(self, session, code):
        self.email_code_submit_calls.append((session, len(code)))
        return AuthBrowserStatusView(
            session.id,
            "email_verification_required",
            False,
            runtime_active=True,
            security_challenge_detected=True,
            email_challenge_detected=True,
            masked_email="b***r@example.com",
        )


@pytest.fixture
def fake_auth_browser_broker(monkeypatch) -> FakeAuthBrowserBroker:
    broker = FakeAuthBrowserBroker()
    monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", broker)
    return broker


async def _make_user_1688_auth_test_db(tmp_path, monkeypatch, filename: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{filename}")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(user_1688_session_module, "AsyncSessionLocal", Session)
    return engine, Session


async def _open_auth_1688_page(raw_token: str, *, expected_status: int = 200) -> str:
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"/auth/1688/{quote(raw_token, safe='')}")
    assert response.status_code == expected_status
    assert "text/html; charset=utf-8" in response.headers["content-type"].lower()
    assert '<meta charset="utf-8">' in response.text
    return response.text


def _assert_auth_1688_page_hides_secrets(
    html: str,
    *,
    raw_token: str | None = None,
    auth_session: User1688AuthSession | None = None,
) -> None:
    assert "token_hash" not in html
    if raw_token is not None:
        assert raw_token not in html
    if auth_session is not None:
        assert auth_session.token_hash not in html
        assert auth_session.profile_dir not in html
        assert auth_session.public_id not in html


def test_negotiation_task_stores_planned_message_and_chat_url(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                supplier_url="https://detail.1688.com/offer/123.html",
                conditions="спроси цену",
                sent_message_ru="спроси цену",
                sent_message_zh="您好，请问价格是多少？谢谢。",
                status=NegotiationTaskStatus.QUEUED,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            await update_negotiation_task(
                task_id=task.task_id,
                status=NegotiationTaskStatus.SENT,
                supplier_chat_url="https://air.1688.com/chat",
                last_error=None,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            stored = await get_negotiation_task(task_id=task.task_id, session=session)

        assert stored is not None
        assert stored.status == NegotiationTaskStatus.SENT.value
        assert stored.sent_message_zh == "您好，请问价格是多少？谢谢。"
        assert stored.supplier_chat_url == "https://air.1688.com/chat"
        await engine.dispose()

    asyncio.run(run())


def test_negotiation_task_saves_latest_check_context(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                conditions="100 pcs, ask price",
                sent_message_zh="您好，请问100个价格是多少？",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            saved = await save_negotiation_check_context(
                task_id=task.task_id,
                supplier_messages=[
                    {"text": "50，60，70"},
                    {"text": "装50"},
                    {"text": "32公斤"},
                ],
                check_result={
                    "extracted_facts": {"packaging": "装50", "weight": "32公斤"},
                    "decision": "NEEDS_HUMAN_REVIEW",
                    "supplier_reply_summary_ru": "Поставщик ответил числами.",
                    "recommended_next_step_ru": "Уточнить числа.",
                    "chinese_draft_reply": "您好，请问50、60、70分别是什么意思？",
                },
                session=session,
            )
            await session.commit()

        async with Session() as session:
            stored = await get_negotiation_task(task_id=task.task_id, session=session)

        assert saved is True
        assert stored is not None
        assert stored.last_supplier_messages_json is not None
        assert [item["text"] for item in stored.last_supplier_messages_json] == ["50，60，70", "装50", "32公斤"]
        assert stored.last_check_result_json is not None
        assert stored.last_check_result_json["extracted_facts"]["packaging"] == "装50"
        assert stored.last_check_result_json["extracted_facts"]["weight"] == "32公斤"
        assert stored.last_check_at is not None
        await engine.dispose()

    asyncio.run(run())


def test_negotiation_task_stores_merge_safe_structured_memory(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/task_memory.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                conditions="100 pcs, ask price and shipping",
                sent_message_zh="请问100个的价格和运费是多少？",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            first = await save_negotiation_memory(
                task_id=task.task_id,
                memory={
                    "unit_price": 5.2,
                    "currency": "CNY",
                    "lead_time": None,
                    "unanswered_fields": ["lead_time", "international_shipping_cost"],
                    "confidence": {"unit_price": 0.94, "currency": 0.94},
                    "evidence": {
                        "unit_price": [
                            {
                                "value": 5.2,
                                "source": "supplier_message",
                                "text": "100个单价5.2元",
                                "confidence": 0.94,
                            }
                        ]
                    },
                },
                updated_at=datetime(2026, 6, 27, 9, 0, tzinfo=timezone.utc),
                session=session,
            )
            second = await save_negotiation_memory(
                task_id=task.task_id,
                memory={
                    "unit_price": 5.8,
                    "lead_time": "7 days",
                    "confidence": {"unit_price": 0.97, "lead_time": 0.9},
                    "evidence": {
                        "unit_price": [
                            {
                                "value": 5.8,
                                "source": "supplier_message",
                                "text": "含包装单价5.8元",
                                "confidence": 0.97,
                            }
                        ]
                    },
                },
                updated_at=datetime(2026, 6, 27, 10, 0, tzinfo=timezone.utc),
                session=session,
            )
            await session.commit()

        assert first is not None
        assert second is not None
        assert second.unit_price == 5.2
        assert second.lead_time == "7 days"
        assert second.unanswered_fields == ["international_shipping_cost"]
        assert len(second.conflicts["unit_price"]) == 1

        async with Session() as session:
            stored_task = await get_negotiation_task(task_id=task.task_id, session=session)
            stored_memory = await get_negotiation_memory(task_id=task.task_id, session=session)

        assert stored_task is not None
        assert stored_task.negotiation_memory_json is not None
        assert stored_task.negotiation_memory_json["unit_price"] == 5.2
        assert stored_task.negotiation_memory_json["lead_time"] == "7 days"
        assert stored_memory is not None
        assert stored_memory.to_dict() == stored_task.negotiation_memory_json
        await engine.dispose()

    asyncio.run(run())


def test_negotiation_messages_support_followup_duplicate_guard(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                conditions="100 pcs, ask price",
                sent_message_zh="ж‚ЁеҐЅпјЊиЇ·й—®100дёЄд»·ж јжЇе¤ље°‘пјџ",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            await save_negotiation_message(
                task_id=task.task_id,
                telegram_user_id=42,
                direction="outgoing",
                message_type="follow_up",
                message_zh="ж‚ЁеҐЅ",
                message_ru="test",
                instruction="test",
                instruction_normalized="test",
                idempotency_key="follow_up:test",
                context_hash="ctx:test",
                check_context_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
                status="sent",
                sent_at=datetime(2026, 5, 31, 4, 1, tzinfo=timezone.utc),
                metadata={"source": "test"},
                session=session,
            )
            await session.commit()

        async with Session() as session:
            duplicate = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                message_zh="ж‚ЁеҐЅ",
                session=session,
            )
            other_text = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                message_zh="дёЌдёЂж ·",
                session=session,
            )
            same_context = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                context_hash="ctx:test",
                check_context_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
                session=session,
            )
            same_idempotency = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                idempotency_key="follow_up:test",
                context_hash="ctx:other",
                session=session,
            )
            new_context = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                context_hash="ctx:new",
                check_context_at=datetime(2026, 5, 31, 5, 0, tzinfo=timezone.utc),
                session=session,
            )

        assert duplicate is True
        assert other_text is False
        assert same_context is True
        assert same_idempotency is True
        assert new_context is False
        await engine.dispose()

    asyncio.run(run())


def test_followup_duplicate_guard_without_check_context_blocks_any_sent_followup(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                conditions="100 pcs, ask price",
                sent_message_zh="first",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await save_negotiation_message(
                task_id=task.task_id,
                telegram_user_id=42,
                direction="outgoing",
                message_type="follow_up",
                message_zh="first",
                message_ru="test",
                instruction="first",
                status="sent",
                session=session,
            )
            await session.commit()

        async with Session() as session:
            duplicate = await sent_followup_message_exists(
                task_id=task.task_id,
                telegram_user_id=42,
                idempotency_key="follow_up:second",
                context_hash="no_check_context",
                has_check_context=False,
                session=session,
            )

        assert duplicate is True
        await engine.dispose()

    asyncio.run(run())


def test_find_sent_negotiation_task_matches_normalized_offer_id(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            sent_task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html?spm=a",
                supplier_url="https://detail.1688.com/offer/123.html?spm=a",
                conditions="спроси цену",
                sent_message_ru="спроси цену",
                sent_message_zh="您好，请问价格是多少？谢谢。",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await create_negotiation_task(
                telegram_id=7,
                product_url="https://detail.1688.com/offer/123.html",
                supplier_url="https://detail.1688.com/offer/123.html",
                conditions="other user",
                sent_message_ru="other user",
                sent_message_zh="您好，请问价格是多少？谢谢。",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            duplicate = await find_sent_negotiation_task_for_product(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                offer_id="123",
                session=session,
            )

        assert duplicate is not None
        assert duplicate.task_id == sent_task.task_id
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_session_creates_personal_profile_for_telegram_user(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            user_session = await get_or_create_user_1688_session(1682256862, session=session)
            await session.commit()

        expected_profile_dir = str(profile_root / "client_1682256862")
        assert user_session.telegram_user_id == 1682256862
        assert user_session.profile_dir == expected_profile_dir
        assert user_session.auth_status == User1688AuthStatus.NOT_CONNECTED.value

        async with Session() as session:
            stored = await get_user_1688_session(1682256862, session=session)

        assert stored is not None
        assert stored.profile_dir == expected_profile_dir
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_session_uses_distinct_personal_profile_per_telegram_user(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_distinct.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            first = await get_or_create_user_1688_session(42, session=session)
            second = await get_or_create_user_1688_session(77, session=session)
            await session.commit()

        assert resolve_user_1688_profile_dir(42) == str(profile_root / "client_42")
        assert resolve_user_1688_profile_dir(77) == str(profile_root / "client_77")
        assert first.profile_dir == str(profile_root / "client_42")
        assert second.profile_dir == str(profile_root / "client_77")
        assert first.profile_dir != second.profile_dir
        assert "shared" not in first.profile_dir.lower()
        assert "service" not in first.profile_dir.lower()
        assert "shared" not in second.profile_dir.lower()
        assert "service" not in second.profile_dir.lower()
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_session_status_helpers_update_auth_state(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_status.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        auth_started_at = datetime(2026, 6, 21, 10, 0, tzinfo=timezone.utc)
        connected_at = datetime(2026, 6, 21, 10, 5, tzinfo=timezone.utc)
        failed_at = datetime(2026, 6, 21, 10, 10, tzinfo=timezone.utc)
        disconnected_at = datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc)

        async with Session() as session:
            prepared = await set_user_1688_auth_status(
                telegram_user_id=42,
                auth_status=User1688AuthStatus.AUTH_LINK_PENDING,
                auth_started_at=auth_started_at,
                last_auth_error=None,
                session=session,
            )
            connected = await mark_user_1688_connected(
                telegram_user_id=42,
                connected_at=connected_at,
                session=session,
            )
            connected_auth_completed_at = connected.auth_completed_at
            failed = await mark_user_1688_failed(
                telegram_user_id=42,
                error="login_expired",
                failed_at=failed_at,
                session=session,
            )
            failed_last_auth_error = failed.last_auth_error
            disconnected = await mark_user_1688_disconnected(
                telegram_user_id=42,
                disconnected_at=disconnected_at,
                session=session,
            )
            await session.commit()

        assert prepared.profile_dir == str(profile_root / "client_42")
        assert connected_auth_completed_at == connected_at
        assert failed_last_auth_error == "login_expired"
        assert disconnected.auth_status == User1688AuthStatus.DISCONNECTED.value
        assert disconnected.last_check_at == disconnected_at
        assert disconnected.last_auth_error is None
        await engine.dispose()

    asyncio.run(run())


def test_mark_user_1688_disconnected_does_not_delete_profile_files(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_disconnect.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        profile_path = tmp_path / "browser_profiles" / "client_42"
        profile_path.mkdir(parents=True)
        preferences = profile_path / "Preferences"
        preferences.write_text("{}", encoding="utf-8")

        async with Session() as session:
            await get_or_create_user_1688_session(42, session=session)
            disconnected = await mark_user_1688_disconnected(telegram_user_id=42, session=session)
            await session.commit()

        assert disconnected.auth_status == User1688AuthStatus.DISCONNECTED.value
        assert preferences.exists()
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_auth_session_creates_hashed_personal_token_and_link(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_auth.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        now = datetime(2026, 6, 21, 10, 0, tzinfo=timezone.utc)
        async with Session() as session:
            created = await create_user_1688_auth_session(1682256862, now=now, session=session)
            await session.commit()

        assert created.raw_token
        assert created.raw_token in created.auth_link
        assert created.auth_link.startswith("https://auth.example.com/auth/1688/")
        assert created.auth_link == build_auth_link(created.raw_token)
        assert created.session.telegram_user_id == 1682256862
        expected_profile_dir = str(profile_root / "client_1682256862")
        assert created.session.profile_dir == expected_profile_dir
        assert created.session.expires_at == now + timedelta(minutes=15)

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession))
            stored = result.scalar_one()
            valid = await get_valid_auth_session_by_token(created.raw_token, now=now, session=session)
            invalid = await get_valid_auth_session_by_token("wrong-token", now=now, session=session)

        assert stored.token_hash != created.raw_token
        assert created.raw_token not in stored.token_hash
        assert not hasattr(stored, "raw_token")
        assert len(stored.token_hash) == 64
        assert stored.status == User1688AuthSessionStatus.CREATED.value
        assert stored.profile_dir == expected_profile_dir
        assert valid is not None
        assert valid.telegram_user_id == 1682256862
        assert valid.profile_dir == expected_profile_dir
        assert invalid is None
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_auth_session_rejects_expired_and_revoked_tokens(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_auth_reject.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        now = datetime(2026, 6, 21, 10, 0, tzinfo=timezone.utc)
        async with Session() as session:
            expired = await create_user_1688_auth_session(
                42,
                now=now - timedelta(minutes=20),
                expires_in=timedelta(minutes=15),
                session=session,
            )
            active = await create_user_1688_auth_session(42, now=now, session=session)
            await session.commit()

        async with Session() as session:
            expired_result = await get_valid_auth_session_by_token(expired.raw_token, now=now, session=session)
            revoked_count = await revoke_user_1688_auth_sessions(42, revoked_at=now, now=now, session=session)
            revoked_result = await get_valid_auth_session_by_token(active.raw_token, now=now, session=session)
            await session.commit()

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession).order_by(User1688AuthSession.id))
            records = list(result.scalars().all())

        assert expired_result is None
        assert revoked_result is None
        assert revoked_count == 1
        assert records[0].status == User1688AuthSessionStatus.EXPIRED.value
        assert records[1].status == User1688AuthSessionStatus.REVOKED.value
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_auth_session_raw_lookup_preserves_all_states(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_auth_raw.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        now = datetime(2026, 6, 21, 10, 0, tzinfo=timezone.utc)
        async with Session() as session:
            active = await create_user_1688_auth_session(42, now=now, session=session)
            expired = await create_user_1688_auth_session(
                77,
                now=now - timedelta(minutes=20),
                expires_in=timedelta(minutes=15),
                session=session,
            )
            revoked = await create_user_1688_auth_session(88, now=now, session=session)
            await revoke_user_1688_auth_sessions(88, revoked_at=now, now=now, session=session)
            await session.commit()

        async with Session() as session:
            raw_active = await get_auth_session_by_token(active.raw_token, now=now, session=session)
            raw_expired = await get_auth_session_by_token(expired.raw_token, now=now, session=session)
            raw_revoked = await get_auth_session_by_token(revoked.raw_token, now=now, session=session)
            raw_unknown = await get_auth_session_by_token("wrong-token", now=now, session=session)
            records = list((await session.execute(select(User1688AuthSession).order_by(User1688AuthSession.id))).scalars())

        assert raw_active is not None and raw_active.status == User1688AuthSessionStatus.CREATED.value
        assert raw_active.is_expired is False
        assert raw_expired is not None and raw_expired.status == User1688AuthSessionStatus.CREATED.value
        assert raw_expired.is_expired is True
        assert raw_revoked is not None and raw_revoked.status == User1688AuthSessionStatus.REVOKED.value
        assert raw_unknown is None
        assert [record.status for record in records] == [
            User1688AuthSessionStatus.CREATED.value,
            User1688AuthSessionStatus.CREATED.value,
            User1688AuthSessionStatus.REVOKED.value,
        ]

        async with Session() as session:
            accessible_active = await get_accessible_auth_session_by_token(active.raw_token, now=now, session=session)
            accessible_expired = await get_accessible_auth_session_by_token(expired.raw_token, now=now, session=session)
            accessible_revoked = await get_accessible_auth_session_by_token(revoked.raw_token, now=now, session=session)

        assert accessible_active is not None
        assert accessible_expired is None
        assert accessible_revoked is None
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "transition_name",
    ["waiting_for_login", "connected", "expired", "failed"],
)
def test_superseded_auth_session_transition_is_skipped_without_user_status_write(
    transition_name, tmp_path, monkeypatch
) -> None:
    async def run() -> None:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/guard_{transition_name}.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(timezone.utc)
        async with Session() as session:
            await set_user_1688_auth_status(telegram_user_id=42, auth_status=User1688AuthStatus.WAITING_FOR_LOGIN, session=session)
            old = await create_user_1688_auth_session(42, now=now, session=session)
            await create_user_1688_auth_session(42, now=now + timedelta(seconds=1), session=session)
            transition = getattr(user_1688_session_module, f"mark_auth_session_{transition_name}")
            kwargs = {"error": "stale runtime"} if transition_name == "failed" else {}
            result = await transition(old.session.id, session=session, **kwargs)
            old_record = await session.get(User1688AuthSession, old.session.id)
            user_record = await get_user_1688_session(42, session=session)
        assert result.applied is False
        assert old_record.status == User1688AuthSessionStatus.CREATED.value
        assert user_record.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert user_record.last_auth_error is None
        await engine.dispose()

    asyncio.run(run())


def test_latest_auth_session_transitions_normally(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/guard_latest.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with Session() as session:
            created = await create_user_1688_auth_session(42, session=session)
            waiting = await user_1688_session_module.mark_auth_session_waiting_for_login(created.session.id, session=session)
            connected = await user_1688_session_module.mark_auth_session_connected(created.session.id, session=session)
            user_record = await get_user_1688_session(42, session=session)
        assert waiting.applied and waiting.session.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert connected.applied and connected.session.status == User1688AuthSessionStatus.CONNECTED.value
        assert user_record.auth_status == User1688AuthStatus.CONNECTED.value
        await engine.dispose()

    asyncio.run(run())


def test_conditional_transition_rejects_newer_session_committed_after_stale_read(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/guard_race.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(timezone.utc)
        async with Session() as writer:
            old = await create_user_1688_auth_session(42, now=now, session=writer)
            await writer.commit()
        async with Session() as stale_reader:
            await stale_reader.get(User1688AuthSession, old.session.id)
            async with Session() as writer:
                await create_user_1688_auth_session(42, now=now + timedelta(seconds=1), session=writer)
                await writer.commit()
            result = await user_1688_session_module.mark_auth_session_waiting_for_login(old.session.id, session=stale_reader)
            old_record = await stale_reader.get(User1688AuthSession, old.session.id)
        assert result.applied is False
        assert old_record.status == User1688AuthSessionStatus.CREATED.value
        await engine.dispose()

    asyncio.run(run())


def test_missing_auth_session_transition_is_skipped_without_other_writes(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "profiles"))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/guard_missing.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with Session() as session:
            await set_user_1688_auth_status(telegram_user_id=42, auth_status=User1688AuthStatus.WAITING_FOR_LOGIN, session=session)
            existing = await create_user_1688_auth_session(42, session=session)
            result = await user_1688_session_module.mark_auth_session_failed(999999, error="missing runtime", session=session)
            existing_record = await session.get(User1688AuthSession, existing.session.id)
            user_record = await get_user_1688_session(42, session=session)
        assert result.applied is False and result.session is None
        assert existing_record.status == User1688AuthSessionStatus.CREATED.value
        assert user_record.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert user_record.last_auth_error is None
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_auth_sessions_bind_to_distinct_users_and_profiles(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_auth_distinct.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            first = await create_user_1688_auth_session(42, session=session)
            second = await create_user_1688_auth_session(77, session=session)
            first_valid = await get_valid_auth_session_by_token(first.raw_token, session=session)
            second_valid = await get_valid_auth_session_by_token(second.raw_token, session=session)
            await session.commit()

        assert first.raw_token != second.raw_token
        assert first_valid is not None
        assert second_valid is not None
        assert first_valid.telegram_user_id == 42
        assert second_valid.telegram_user_id == 77
        assert first_valid.profile_dir == str(profile_root / "client_42")
        assert second_valid.profile_dir == str(profile_root / "client_77")
        assert first_valid.profile_dir != second_valid.profile_dir
        assert "shared" not in first_valid.profile_dir.lower()
        assert "service" not in first_valid.profile_dir.lower()
        assert first_valid.telegram_user_id != second_valid.telegram_user_id
        await engine.dispose()

    asyncio.run(run())


def test_user_1688_session_service_prepare_and_disconnect_manage_auth_sessions(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/user_1688_service_auth.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        monkeypatch.setattr(user_1688_session_module, "AsyncSessionLocal", Session)
        cleanup_calls = []

        async def fake_cleanup_existing_auth_runtime(*, previous_session, profile_dir):
            cleanup_calls.append((previous_session, profile_dir))

        monkeypatch.setattr(
            user_1688_session_module,
            "_cleanup_existing_auth_runtime",
            fake_cleanup_existing_auth_runtime,
        )
        service = User1688SessionService()

        first = await service.prepare_connection(42)
        second = await service.prepare_connection(42)
        disconnected = await service.disconnect(42)

        async with Session() as session:
            stored_session = await get_user_1688_session(42, session=session)
            result = await session.execute(select(User1688AuthSession).order_by(User1688AuthSession.id))
            auth_sessions = list(result.scalars().all())

        assert first.latest_auth_link is not None
        assert second.latest_auth_link is not None
        assert first.latest_auth_link != second.latest_auth_link
        assert second.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        expected_profile_dir = str(profile_root / "client_42")
        assert first.profile_dir == expected_profile_dir
        assert second.profile_dir == expected_profile_dir
        assert stored_session is not None
        assert stored_session.profile_dir == expected_profile_dir
        assert stored_session.auth_status == User1688AuthStatus.DISCONNECTED.value
        assert disconnected.auth_status == User1688AuthStatus.DISCONNECTED.value
        assert [auth.status for auth in auth_sessions] == [
            User1688AuthSessionStatus.REVOKED.value,
            User1688AuthSessionStatus.REVOKED.value,
        ]
        assert all(auth.profile_dir == expected_profile_dir for auth in auth_sessions)
        assert cleanup_calls[0] == (None, expected_profile_dir)
        assert cleanup_calls[1][0] is not None
        assert cleanup_calls[1][0].id == auth_sessions[0].id
        assert cleanup_calls[1][1] == expected_profile_dir
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_endpoint_consumes_valid_token_once(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_endpoint_valid.db",
        )

        async with Session() as session:
            created = await create_user_1688_auth_session(1682256862, session=session)
            await session.commit()

        success_html = await _open_auth_1688_page(created.raw_token)
        used_html = await _open_auth_1688_page(created.raw_token)

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession))
            stored = result.scalar_one()
            user_session = await get_user_1688_session(1682256862, session=session)

        for text in (
            "Подключение 1688",
            "Отсканируй QR-код приложением 1688 или Taobao на телефоне.",
            "Никому не передавай эту ссылку.",
            "Обновить",
            "Обновить QR-код",
            "Открыть на весь экран",
            "browser_starting",
        ):
            assert text in success_html
        assert "Подключение 1688" in used_html
        assert len(fake_auth_browser_broker.start_calls) == 2
        assert stored.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert stored.used_at is not None
        expected_profile = resolve_user_1688_profile_dir(1682256862)
        assert stored.profile_dir == expected_profile
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert user_session.profile_dir == expected_profile
        assert stored.token_hash != created.raw_token
        assert created.raw_token not in stored.token_hash
        for html in (success_html, used_html):
            _assert_auth_1688_page_hides_secrets(html, raw_token=created.raw_token, auth_session=stored)
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_endpoint_returns_failure_pages_and_hides_secrets(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_endpoint_failures.db",
        )

        now = datetime.now(timezone.utc)
        async with Session() as session:
            expired = await create_user_1688_auth_session(
                42,
                now=now - timedelta(minutes=20),
                expires_in=timedelta(minutes=15),
                session=session,
            )
            revoked = await create_user_1688_auth_session(77, now=now, session=session)
            await session.commit()

        async with Session() as session:
            revoked_count = await revoke_user_1688_auth_sessions(77, revoked_at=now, now=now, session=session)
            await session.commit()

        expired_html = await _open_auth_1688_page(expired.raw_token, expected_status=410)
        revoked_html = await _open_auth_1688_page(revoked.raw_token, expected_status=403)
        invalid_html = await _open_auth_1688_page("wrong-token", expected_status=404)

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession).order_by(User1688AuthSession.id))
            expired_record, revoked_record = list(result.scalars().all())

        assert revoked_count == 1
        assert expired_record.status == User1688AuthSessionStatus.EXPIRED.value
        assert revoked_record.status == User1688AuthSessionStatus.REVOKED.value
        assert "Ссылка истекла." in expired_html
        assert "Ссылка отозвана." in revoked_html
        assert "Ссылка недействительна." in invalid_html
        assert "Вернитесь в Telegram" in expired_html
        assert "Вернитесь в Telegram" in revoked_html
        assert "Вернитесь в Telegram" in invalid_html
        for html in (expired_html, revoked_html, invalid_html):
            assert "Срок действия ссылки входа истёк. Вернись в Telegram и открой /connect ещё раз." in html
            assert "setInterval" not in html
        for html, raw_token, record in (
            (expired_html, expired.raw_token, expired_record),
            (revoked_html, revoked.raw_token, revoked_record),
        ):
            _assert_auth_1688_page_hides_secrets(html, raw_token=raw_token, auth_session=record)
        _assert_auth_1688_page_hides_secrets(invalid_html, raw_token="wrong-token")
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_endpoint_keeps_distinct_personal_sessions(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_endpoint_distinct.db",
        )

        async with Session() as session:
            first = await create_user_1688_auth_session(42, session=session)
            second = await create_user_1688_auth_session(77, session=session)
            await session.commit()

        first_html = await _open_auth_1688_page(first.raw_token)
        second_html = await _open_auth_1688_page(second.raw_token)

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession).order_by(User1688AuthSession.telegram_user_id))
            records = list(result.scalars().all())
            first_session = await get_user_1688_session(42, session=session)
            second_session = await get_user_1688_session(77, session=session)

        assert "Подключение 1688" in first_html
        assert "Подключение 1688" in second_html
        assert [record.telegram_user_id for record in records] == [42, 77]
        expected_profiles = [resolve_user_1688_profile_dir(42), resolve_user_1688_profile_dir(77)]
        assert [record.profile_dir for record in records] == expected_profiles
        assert all(record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value for record in records)
        assert first_session is not None
        assert second_session is not None
        assert first_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert second_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert first_session.profile_dir == expected_profiles[0]
        assert second_session.profile_dir == expected_profiles[1]
        assert first.raw_token != second.raw_token
        assert records[0].token_hash != records[1].token_hash
        for html, raw_token, record in (
            (first_html, first.raw_token, records[0]),
            (second_html, second.raw_token, records[1]),
        ):
            _assert_auth_1688_page_hides_secrets(html, raw_token=raw_token, auth_session=record)
        assert "shared" not in records[0].profile_dir.lower()
        assert "service" not in records[1].profile_dir.lower()
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_endpoint_does_not_import_browser_automation(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_endpoint_no_browser.db",
        )

        async with Session() as session:
            created = await create_user_1688_auth_session(42, session=session)
            await session.commit()

        blocked_imports: list[str] = []
        real_import = builtins.__import__

        def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name.startswith("app.browser") or name.startswith("selenium") or name == "undetected_chromedriver":
                blocked_imports.append(name)
                raise AssertionError(f"browser automation import blocked: {name}")
            return real_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", guarded_import)
        html = await _open_auth_1688_page(created.raw_token)

        async with Session() as session:
            result = await session.execute(select(User1688AuthSession))
            stored = result.scalar_one()

        assert "Подключение 1688" in html
        _assert_auth_1688_page_hides_secrets(html, raw_token=created.raw_token, auth_session=stored)
        assert blocked_imports == []
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_status_and_screenshot_routes_are_token_bound(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_token_bound_routes.db",
        )
        async with Session() as session:
            first = await create_user_1688_auth_session(42, session=session)
            second = await create_user_1688_auth_session(77, session=session)
            await session.commit()

        await _open_auth_1688_page(first.raw_token)
        await _open_auth_1688_page(second.raw_token)
        first_id = fake_auth_browser_broker.start_calls[0].id
        second_id = fake_auth_browser_broker.start_calls[1].id
        fake_auth_browser_broker.statuses[first_id] = "waiting_for_scan"
        fake_auth_browser_broker.statuses[second_id] = "connected"
        fake_auth_browser_broker.screenshots[first_id] = b"first-png"
        fake_auth_browser_broker.screenshots[second_id] = b"second-png"

        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first_status = await client.get(f"/auth/1688/{quote(first.raw_token, safe='')}/status")
            second_status = await client.get(f"/auth/1688/{quote(second.raw_token, safe='')}/status")
            first_refresh = await client.post(
                f"/auth/1688/{quote(first.raw_token, safe='')}/refresh-qr"
            )
            first_shot = await client.get(f"/auth/1688/{quote(first.raw_token, safe='')}/screenshot")
            second_shot = await client.get(f"/auth/1688/{quote(second.raw_token, safe='')}/screenshot")

        assert first_status.json() == {
            "status": "waiting_for_scan",
            "screenshot_available": True,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert second_status.json() == {
            "status": "connected",
            "screenshot_available": True,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert first_refresh.json() == {
            "ok": True,
            "status": "waiting_for_scan",
            "screenshot_available": True,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert [session.id for session in fake_auth_browser_broker.refresh_calls] == [first_id]
        assert first_shot.content == b"first-png"
        assert second_shot.content == b"second-png"
        assert first_shot.headers["content-type"] == "image/png"
        assert first_shot.headers["cache-control"] == "no-store, max-age=0"
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_email_otp_routes_are_token_csrf_and_session_bound(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_email_otp_routes.db",
        )
        now = datetime.now(timezone.utc)
        async with Session() as session:
            active = await create_user_1688_auth_session(42, now=now, session=session)
            expired = await create_user_1688_auth_session(
                77,
                now=now - timedelta(minutes=20),
                expires_in=timedelta(minutes=15),
                session=session,
            )
            revoked = await create_user_1688_auth_session(88, now=now, session=session)
            await revoke_user_1688_auth_sessions(88, revoked_at=now, now=now, session=session)
            await session.commit()

        await _open_auth_1688_page(active.raw_token)
        active_id = fake_auth_browser_broker.start_calls[0].id
        fake_auth_browser_broker.statuses[active_id] = "email_verification_required"
        fake_auth_browser_broker.screenshots[active_id] = b"must-not-be-served-during-challenge"
        action_headers = {
            "X-1688-Auth-Action": "email-otp",
            "Sec-Fetch-Site": "same-origin",
            "Origin": "http://testserver",
        }
        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            request_code = await client.post(
                f"/auth/1688/{quote(active.raw_token, safe='')}/email-verification/request-code",
                headers=action_headers,
            )
            submit_code = await client.post(
                f"/auth/1688/{quote(active.raw_token, safe='')}/email-verification/submit-code",
                headers=action_headers,
                json={"code": "739104"},
            )
            challenge_screenshot = await client.get(
                f"/auth/1688/{quote(active.raw_token, safe='')}/screenshot"
            )
            missing_csrf = await client.post(
                f"/auth/1688/{quote(active.raw_token, safe='')}/email-verification/request-code"
            )
            wrong = await client.post(
                "/auth/1688/wrong-token/email-verification/request-code",
                headers=action_headers,
            )
            expired_response = await client.post(
                f"/auth/1688/{quote(expired.raw_token, safe='')}/email-verification/request-code",
                headers=action_headers,
            )
            revoked_response = await client.post(
                f"/auth/1688/{quote(revoked.raw_token, safe='')}/email-verification/request-code",
                headers=action_headers,
            )

        assert request_code.status_code == 200
        assert request_code.json()["masked_email"] == "b***r@example.com"
        assert request_code.json()["retry_after_seconds"] == 60
        assert submit_code.status_code == 200
        assert "739104" not in submit_code.text
        assert challenge_screenshot.status_code == 409
        assert b"must-not-be-served-during-challenge" not in challenge_screenshot.content
        assert challenge_screenshot.json()["error"] == "screenshot_unavailable_during_verification"
        assert missing_csrf.status_code == 403
        assert wrong.status_code == 404
        assert expired_response.status_code == 410
        assert revoked_response.status_code == 403
        assert [item.id for item in fake_auth_browser_broker.email_code_request_calls] == [active_id]
        assert [
            (item.id, code_length)
            for item, code_length in fake_auth_browser_broker.email_code_submit_calls
        ] == [(active_id, 6)]
        await engine.dispose()

    asyncio.run(run())


def test_auth_1688_screenshot_rejects_invalid_expired_and_ignores_file_paths(
    tmp_path,
    monkeypatch,
    fake_auth_browser_broker,
) -> None:
    async def run() -> None:
        engine, Session = await _make_user_1688_auth_test_db(
            tmp_path,
            monkeypatch,
            "auth_1688_screenshot_security.db",
        )
        now = datetime.now(timezone.utc)
        async with Session() as session:
            active = await create_user_1688_auth_session(42, now=now, session=session)
            expired = await create_user_1688_auth_session(
                77,
                now=now - timedelta(minutes=20),
                expires_in=timedelta(minutes=15),
                session=session,
            )
            await session.commit()

        await _open_auth_1688_page(active.raw_token)
        active_id = fake_auth_browser_broker.start_calls[0].id
        fake_auth_browser_broker.screenshots[active_id] = b"safe-memory-png"
        secret_file = tmp_path / "must-not-be-served.txt"
        secret_file.write_bytes(b"arbitrary-file-content")

        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            invalid = await client.get("/auth/1688/wrong-token/screenshot")
            expired_response = await client.get(
                f"/auth/1688/{quote(expired.raw_token, safe='')}/screenshot"
            )
            active_response = await client.get(
                f"/auth/1688/{quote(active.raw_token, safe='')}/screenshot",
                params={"path": str(secret_file)},
            )

        assert invalid.status_code == 404
        assert expired_response.status_code == 410
        assert expired_response.json()["detail"]["code"] == "auth_token_expired"
        assert active_response.status_code == 200
        assert active_response.content == b"safe-memory-png"
        assert active_response.content != secret_file.read_bytes()
        await engine.dispose()

    asyncio.run(run())
