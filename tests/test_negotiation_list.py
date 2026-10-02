from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.negotiation_1688 import format_negotiation_list
from app.db.models import Base, NegotiationTaskStatus
from app.db.repositories import create_negotiation_task, list_negotiation_tasks_for_user


def test_negotiation_list_returns_only_current_user_tasks(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            own_task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/111.html",
                conditions="ask price",
                sent_message_zh="您好，请问价格是多少？",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await create_negotiation_task(
                telegram_id=7,
                product_url="https://detail.1688.com/offer/222.html",
                conditions="other user",
                sent_message_zh="您好，请问价格是多少？",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            rows = await list_negotiation_tasks_for_user(telegram_id=42, session=session)

        assert [row.task_id for row in rows] == [own_task.task_id]
        await engine.dispose()

    asyncio.run(run())


def test_negotiation_list_sorted_by_newest_first(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            older = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/111.html",
                conditions="older",
                sent_message_zh="older",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            newer = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/333.html",
                conditions="newer",
                sent_message_zh="newer",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            older.updated_at = datetime(2026, 5, 29, 4, 34, tzinfo=timezone.utc)
            newer.updated_at = datetime(2026, 5, 29, 4, 57, tzinfo=timezone.utc)
            await session.commit()

        async with Session() as session:
            rows = await list_negotiation_tasks_for_user(telegram_id=42, session=session)

        assert [row.task_id for row in rows] == [newer.task_id, older.task_id]
        await engine.dispose()

    asyncio.run(run())


def test_negotiation_list_empty_returns_friendly_message() -> None:
    assert format_negotiation_list([]) == "Сохранённых переговоров пока нет."


def test_negotiation_list_shortens_long_messages_and_urls() -> None:
    long_url = "https://detail.1688.com/offer/903999985494.html?" + "spm=" + ("a" * 120)
    long_message = "您好，我对这个产品感兴趣，" + ("请确认价格和包装。" * 20)
    task = SimpleNamespace(
        task_id=46,
        status="sent",
        product_url=long_url,
        supplier_url=long_url,
        supplier_chat_url="https://air.1688.com/chat",
        sent_message_zh=long_message,
        updated_at=datetime(2026, 5, 29, 4, 57, tzinfo=timezone.utc),
    )

    text = format_negotiation_list([task])

    assert "Товар 1688: 903999985494" in text
    assert "Чат сохранён: да" in text
    assert long_url not in text
    assert long_message not in text
    assert any(line.startswith("Ссылка: ") and line.endswith("...") for line in text.splitlines())
    assert any(line.startswith("Сообщение: ") and line.endswith("...") for line in text.splitlines())
    assert "/negotiation_status 46" in text
    assert "/negotiation_check 46" in text


def test_negotiation_list_status_filter_works(tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/tasks.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            sent_task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/111.html",
                conditions="sent",
                sent_message_zh="sent",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/222.html",
                conditions="failed",
                sent_message_zh="failed",
                status=NegotiationTaskStatus.FAILED,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            rows = await list_negotiation_tasks_for_user(
                telegram_id=42,
                status_filter="sent",
                session=session,
            )

        assert [row.task_id for row in rows] == [sent_task.task_id]
        await engine.dispose()

    asyncio.run(run())
