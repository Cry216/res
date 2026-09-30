from __future__ import annotations

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SupplierConversationMessage, User
from app.db.repositories import get_or_create_user
from app.db.session import AsyncSessionLocal


async def save_supplier_conversation_message(
    *,
    telegram_id: int,
    username: str | None,
    supplier_url: str | None,
    supplier_id: str | None,
    direction: str,
    original_text: str | None = None,
    translated_text: str | None = None,
    generated_reply: str | None = None,
    risk_level: str | None = None,
    risk_notes: list[str] | None = None,
    state: str | None = None,
    session: AsyncSession | None = None,
) -> SupplierConversationMessage:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            row = await _save_supplier_conversation_message(
                session=local_session,
                telegram_id=telegram_id,
                username=username,
                supplier_url=supplier_url,
                supplier_id=supplier_id,
                direction=direction,
                original_text=original_text,
                translated_text=translated_text,
                generated_reply=generated_reply,
                risk_level=risk_level,
                risk_notes=risk_notes,
                state=state,
            )
            await local_session.commit()
            return row

    return await _save_supplier_conversation_message(
        session=session,
        telegram_id=telegram_id,
        username=username,
        supplier_url=supplier_url,
        supplier_id=supplier_id,
        direction=direction,
        original_text=original_text,
        translated_text=translated_text,
        generated_reply=generated_reply,
        risk_level=risk_level,
        risk_notes=risk_notes,
        state=state,
    )


async def get_recent_supplier_conversation(
    *,
    telegram_id: int,
    supplier_url: str | None = None,
    limit: int = 20,
    session: AsyncSession | None = None,
) -> list[SupplierConversationMessage]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_recent_supplier_conversation(
                session=local_session,
                telegram_id=telegram_id,
                supplier_url=supplier_url,
                limit=limit,
            )

    return await _get_recent_supplier_conversation(
        session=session,
        telegram_id=telegram_id,
        supplier_url=supplier_url,
        limit=limit,
    )


async def _save_supplier_conversation_message(
    *,
    session: AsyncSession,
    telegram_id: int,
    username: str | None,
    supplier_url: str | None,
    supplier_id: str | None,
    direction: str,
    original_text: str | None,
    translated_text: str | None,
    generated_reply: str | None,
    risk_level: str | None,
    risk_notes: list[str] | None,
    state: str | None,
) -> SupplierConversationMessage:
    user = await get_or_create_user(telegram_id=telegram_id, username=username, session=session)
    row = SupplierConversationMessage(
        user_id=user.id,
        supplier_url=supplier_url,
        supplier_id=supplier_id,
        direction=direction,
        original_text=original_text,
        translated_text=translated_text,
        generated_reply=generated_reply,
        risk_level=risk_level,
        risk_notes=list(risk_notes or []),
        state=state,
    )
    session.add(row)
    await session.flush()
    return row


async def _get_recent_supplier_conversation(
    *,
    session: AsyncSession,
    telegram_id: int,
    supplier_url: str | None,
    limit: int,
) -> list[SupplierConversationMessage]:
    query = (
        select(SupplierConversationMessage)
        .join(User)
        .where(User.telegram_id == telegram_id)
        .order_by(desc(SupplierConversationMessage.created_at))
        .limit(limit)
    )

    if supplier_url:
        query = query.where(SupplierConversationMessage.supplier_url == supplier_url)

    result = await session.execute(query)
    return list(result.scalars().all())
