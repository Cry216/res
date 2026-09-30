from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from urllib.parse import quote

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import require_public_1688_auth_base_url
from app.db.models import User1688AuthSession, User1688AuthSessionStatus, User1688AuthStatus, User1688Session
from app.db.repositories import (
    PRODUCTION_UC_VERIFIED_MARKER,
    cleanup_expired_user_1688_auth_session_records,
    create_user_1688_auth_session_record,
    get_latest_user_1688_auth_session,
    get_or_create_user_1688_session,
    get_user_1688_auth_session_by_token_hash,
    get_user_1688_session,
    mark_user_1688_connected,
    mark_user_1688_disconnected,
    mark_user_1688_failed,
    resolve_user_1688_profile_dir,
    revoke_user_1688_auth_session_records,
    set_user_1688_auth_session_status,
    set_user_1688_auth_status,
)
from app.db.session import AsyncSessionLocal


DEFAULT_USER_1688_AUTH_SESSION_TTL = timedelta(minutes=15)
_AUTH_TOKEN_BYTES = 32
_AUTH_PUBLIC_ID_BYTES = 8


@dataclass(frozen=True, slots=True)
class User1688SessionView:
    telegram_user_id: int
    profile_dir: str
    auth_status: str
    auth_started_at: datetime | None = None
    auth_completed_at: datetime | None = None
    last_check_at: datetime | None = None
    last_auth_error: str | None = None
    latest_auth_session_status: str | None = None
    latest_auth_session_expires_at: datetime | None = None
    latest_auth_session_is_expired: bool = False
    latest_auth_session_public_id: str | None = None
    latest_auth_link: str | None = None
    production_uc_verified: bool = False


@dataclass(frozen=True, slots=True)
class User1688AuthSessionView:
    id: int
    telegram_user_id: int
    public_id: str
    profile_dir: str
    status: str
    expires_at: datetime | None
    created_at: datetime | None = None
    used_at: datetime | None = None
    revoked_at: datetime | None = None
    completed_at: datetime | None = None
    last_error: str | None = None
    is_expired: bool = False


@dataclass(frozen=True, slots=True)
class User1688AuthSessionCreateResult:
    session: User1688AuthSessionView
    raw_token: str
    auth_link: str
@dataclass(frozen=True, slots=True)
class User1688AuthSessionTransitionResult:
    applied: bool; session: User1688AuthSessionView | None = None
class User1688AuthSessionConsumeStatus(str, Enum):
    VALID = "valid"
    INVALID = "invalid"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ALREADY_USED = "already_used"


@dataclass(frozen=True, slots=True)
class User1688AuthSessionConsumeResult:
    status: User1688AuthSessionConsumeStatus
    session: User1688AuthSessionView | None = None


class User1688SessionService:
    async def prepare_connection(self, telegram_user_id: int) -> User1688SessionView:
        require_public_1688_auth_base_url()
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db_session:
            await get_or_create_user_1688_session(telegram_user_id, session=db_session)
            await revoke_user_1688_auth_sessions(
                telegram_user_id,
                revoked_at=now,
                now=now,
                session=db_session,
            )
            created = await create_user_1688_auth_session(
                telegram_user_id,
                now=now,
                session=db_session,
            )
            user_session = await set_user_1688_auth_status(
                telegram_user_id=telegram_user_id,
                auth_status=User1688AuthStatus.WAITING_FOR_LOGIN,
                auth_started_at=now,
                last_auth_error=None,
                session=db_session,
            )
            await db_session.commit()
            return _session_view(
                user_session,
                latest_auth_session=created.session,
                latest_auth_link=created.auth_link,
                now=now,
            )

    async def get_status(self, telegram_user_id: int, *, now: datetime | None = None) -> User1688SessionView:
        check_now = now or datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db_session:
            user_session = await get_user_1688_session(telegram_user_id, session=db_session)
            latest_auth_session = await get_latest_user_1688_auth_session(telegram_user_id, session=db_session)
            if user_session is None:
                return User1688SessionView(
                    telegram_user_id=int(telegram_user_id),
                    profile_dir=resolve_user_1688_profile_dir(telegram_user_id),
                    auth_status=User1688AuthStatus.NOT_CONNECTED.value,
                    latest_auth_session_status=latest_auth_session.status if latest_auth_session else None,
                    latest_auth_session_expires_at=latest_auth_session.expires_at if latest_auth_session else None,
                    latest_auth_session_is_expired=_auth_session_is_expired(latest_auth_session, now=check_now),
                    latest_auth_session_public_id=latest_auth_session.public_id if latest_auth_session else None,
                )
            return _session_view(user_session, latest_auth_session=latest_auth_session, now=check_now)

    async def disconnect(self, telegram_user_id: int) -> User1688SessionView:
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db_session:
            user_session = await mark_user_1688_disconnected(
                telegram_user_id=telegram_user_id,
                disconnected_at=now,
                session=db_session,
            )
            await revoke_user_1688_auth_sessions(
                telegram_user_id,
                revoked_at=now,
                now=now,
                session=db_session,
            )
            latest_auth_session = await get_latest_user_1688_auth_session(telegram_user_id, session=db_session)
            await db_session.commit()
            return _session_view(user_session, latest_auth_session=latest_auth_session, now=now)

    async def revoke_auth_link(self, telegram_user_id: int, *, now: datetime | None = None) -> int:
        return await revoke_user_1688_auth_sessions(telegram_user_id, now=now)


async def create_user_1688_auth_session(
    telegram_user_id: int,
    *,
    expires_in: timedelta | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionCreateResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _create_user_1688_auth_session(
                local_session,
                telegram_user_id=telegram_user_id,
                expires_in=expires_in,
                now=now,
            )
            await local_session.commit()
            return result

    return await _create_user_1688_auth_session(
        session,
        telegram_user_id=telegram_user_id,
        expires_in=expires_in,
        now=now,
    )


async def get_valid_auth_session_by_token(
    raw_token: str,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionView | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _get_valid_auth_session_by_token(local_session, raw_token, now=now)
            await local_session.commit()
            return result

    return await _get_valid_auth_session_by_token(session, raw_token, now=now)


async def consume_user_1688_auth_session_token(
    raw_token: str,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionConsumeResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _consume_user_1688_auth_session_token(local_session, raw_token, now=now)
            await local_session.commit()
            return result

    return await _consume_user_1688_auth_session_token(session, raw_token, now=now)


async def get_auth_session_by_token(
    raw_token: str,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionView | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_auth_session_by_token(local_session, raw_token, now=now)

    return await _get_auth_session_by_token(session, raw_token, now=now)


async def get_accessible_auth_session_by_token(
    raw_token: str,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionView | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _get_accessible_auth_session_by_token(local_session, raw_token, now=now)
            await local_session.commit()
            return result

    return await _get_accessible_auth_session_by_token(session, raw_token, now=now)


async def mark_auth_session_waiting_for_login(
    auth_session_id: int,
    *,
    used_at: datetime | None = None,
    last_error: str | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionTransitionResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _mark_auth_session_waiting_for_login(
                local_session,
                auth_session_id=auth_session_id,
                used_at=used_at,
                last_error=last_error,
            )
            await local_session.commit()
            return result

    return await _mark_auth_session_waiting_for_login(
        session,
        auth_session_id=auth_session_id,
        used_at=used_at,
        last_error=last_error,
    )


async def mark_auth_session_connected(
    auth_session_id: int,
    *,
    completed_at: datetime | None = None,
    production_verified: bool = False,
    session: AsyncSession | None = None,
) -> User1688AuthSessionTransitionResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _mark_auth_session_connected(
                local_session,
                auth_session_id=auth_session_id,
                completed_at=completed_at,
                production_verified=production_verified,
            )
            await local_session.commit()
            return result

    return await _mark_auth_session_connected(
        session,
        auth_session_id=auth_session_id,
        completed_at=completed_at,
        production_verified=production_verified,
    )


async def mark_auth_session_expired(
    auth_session_id: int,
    *,
    expired_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionTransitionResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _mark_auth_session_expired(
                local_session,
                auth_session_id=auth_session_id,
                expired_at=expired_at,
            )
            await local_session.commit()
            return result

    return await _mark_auth_session_expired(session, auth_session_id=auth_session_id, expired_at=expired_at)


async def mark_auth_session_failed(
    auth_session_id: int,
    *,
    error: str,
    failed_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSessionTransitionResult:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            result = await _mark_auth_session_failed(
                local_session,
                auth_session_id=auth_session_id,
                error=error,
                failed_at=failed_at,
            )
            await local_session.commit()
            return result

    return await _mark_auth_session_failed(
        session,
        auth_session_id=auth_session_id,
        error=error,
        failed_at=failed_at,
    )


async def revoke_user_1688_auth_sessions(
    telegram_user_id: int,
    *,
    revoked_at: datetime | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            count = await revoke_user_1688_auth_session_records(
                telegram_user_id,
                revoked_at=revoked_at,
                now=now,
                session=local_session,
            )
            await local_session.commit()
            return count

    return await revoke_user_1688_auth_session_records(
        telegram_user_id,
        revoked_at=revoked_at,
        now=now,
        session=session,
    )


async def cleanup_expired_auth_sessions(
    *,
    expires_before: datetime | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    cutoff = now if now is not None else expires_before
    if session is None:
        async with AsyncSessionLocal() as local_session:
            count = await cleanup_expired_user_1688_auth_session_records(
                expires_before=cutoff,
                session=local_session,
            )
            await local_session.commit()
            return count

    return await cleanup_expired_user_1688_auth_session_records(
        expires_before=cutoff,
        session=session,
    )


def build_auth_link(raw_token: str) -> str:
    base_url = require_public_1688_auth_base_url()
    return f"{base_url}/{quote(str(raw_token), safe='')}"


async def _create_user_1688_auth_session(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    expires_in: timedelta | None,
    now: datetime | None,
) -> User1688AuthSessionCreateResult:
    created_at = now or datetime.now(timezone.utc)
    expires_at = created_at + (expires_in or DEFAULT_USER_1688_AUTH_SESSION_TTL)
    raw_token = secrets.token_urlsafe(_AUTH_TOKEN_BYTES)
    auth_session = await create_user_1688_auth_session_record(
        telegram_user_id=telegram_user_id,
        token_hash=_hash_auth_token(raw_token),
        public_id=secrets.token_urlsafe(_AUTH_PUBLIC_ID_BYTES),
        expires_at=expires_at,
        created_at=created_at,
        session=session,
    )
    return User1688AuthSessionCreateResult(
        session=_auth_session_view(auth_session, now=created_at),
        raw_token=raw_token,
        auth_link=build_auth_link(raw_token),
    )


async def _get_valid_auth_session_by_token(
    session: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None,
) -> User1688AuthSessionView | None:
    token = str(raw_token or "").strip()
    if not token:
        return None
    check_now = now or datetime.now(timezone.utc)

    auth_session = await get_user_1688_auth_session_by_token_hash(_hash_auth_token(token), session=session)
    if auth_session is None:
        return None

    if _auth_session_is_expired(auth_session, now=check_now):
        await _mark_auth_session_expired(session, auth_session_id=auth_session.id, expired_at=check_now)
        return None

    if auth_session.status != User1688AuthSessionStatus.CREATED.value:
        return None

    return _auth_session_view(auth_session, now=check_now)


async def _consume_user_1688_auth_session_token(
    session: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None,
) -> User1688AuthSessionConsumeResult:
    token = str(raw_token or "").strip()
    if not token:
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.INVALID)

    check_now = now or datetime.now(timezone.utc)
    auth_session = await get_user_1688_auth_session_by_token_hash(_hash_auth_token(token), session=session)
    if auth_session is None:
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.INVALID)

    status = str(auth_session.status)
    if status == User1688AuthSessionStatus.REVOKED.value:
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.REVOKED)
    if status == User1688AuthSessionStatus.EXPIRED.value:
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.EXPIRED)
    if status != User1688AuthSessionStatus.CREATED.value:
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.ALREADY_USED)

    if _auth_session_is_expired(auth_session, now=check_now):
        await _mark_auth_session_expired(session, auth_session_id=auth_session.id, expired_at=check_now)
        return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.EXPIRED)

    waiting = await _mark_auth_session_waiting_for_login(
        session,
        auth_session_id=auth_session.id,
        used_at=check_now,
    )
    if not waiting.applied: return User1688AuthSessionConsumeResult(status=User1688AuthSessionConsumeStatus.ALREADY_USED)
    return User1688AuthSessionConsumeResult(
        status=User1688AuthSessionConsumeStatus.VALID,
        session=waiting.session,
    )


async def _get_auth_session_by_token(
    session: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None,
) -> User1688AuthSessionView | None:
    token = str(raw_token or "").strip()
    if not token:
        return None
    auth_session = await get_user_1688_auth_session_by_token_hash(_hash_auth_token(token), session=session)
    if auth_session is None:
        return None
    return _auth_session_view(auth_session, now=now)


async def _get_accessible_auth_session_by_token(
    session: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None,
) -> User1688AuthSessionView | None:
    token = str(raw_token or "").strip()
    if not token:
        return None
    check_now = now or datetime.now(timezone.utc)
    auth_session = await get_user_1688_auth_session_by_token_hash(_hash_auth_token(token), session=session)
    if auth_session is None:
        return None
    if _auth_session_is_expired(auth_session, now=check_now):
        if str(auth_session.status) in {
            User1688AuthSessionStatus.CREATED.value,
            User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
        }:
            await _mark_auth_session_expired(session, auth_session_id=auth_session.id, expired_at=check_now)
        return None
    if str(auth_session.status) in {
        User1688AuthSessionStatus.REVOKED.value,
        User1688AuthSessionStatus.EXPIRED.value,
    }:
        return None
    return _auth_session_view(auth_session, now=check_now)


async def _mark_auth_session_waiting_for_login(
    session: AsyncSession,
    *,
    auth_session_id: int,
    used_at: datetime | None,
    last_error: str | None = None,
) -> User1688AuthSessionTransitionResult:
    status_kwargs: dict[str, object] = {}
    if last_error is not None:
        status_kwargs["last_error"] = str(last_error)
    auth_session = await set_user_1688_auth_session_status(
        auth_session_id=auth_session_id,
        status=User1688AuthSessionStatus.WAITING_FOR_LOGIN,
        used_at=used_at or datetime.now(timezone.utc),
        session=session,
        **status_kwargs,
    )
    if auth_session is None: return User1688AuthSessionTransitionResult(applied=False)
    await set_user_1688_auth_status(
        telegram_user_id=auth_session.telegram_user_id,
        auth_status=User1688AuthStatus.WAITING_FOR_LOGIN,
        auth_started_at=auth_session.used_at,
        last_auth_error=str(last_error) if last_error is not None else None,
        session=session,
    )
    return User1688AuthSessionTransitionResult(applied=True, session=_auth_session_view(auth_session))


async def _mark_auth_session_connected(
    session: AsyncSession,
    *,
    auth_session_id: int,
    completed_at: datetime | None,
    production_verified: bool = False,
) -> User1688AuthSessionTransitionResult:
    auth_session = await set_user_1688_auth_session_status(
        auth_session_id=auth_session_id,
        status=User1688AuthSessionStatus.CONNECTED,
        completed_at=completed_at or datetime.now(timezone.utc),
        last_error=None,
        session=session,
    )
    if auth_session is None: return User1688AuthSessionTransitionResult(applied=False)
    await mark_user_1688_connected(
        telegram_user_id=auth_session.telegram_user_id,
        connected_at=auth_session.completed_at,
        production_verified=production_verified,
        session=session,
    )
    return User1688AuthSessionTransitionResult(applied=True, session=_auth_session_view(auth_session))


async def _mark_auth_session_expired(
    session: AsyncSession,
    *,
    auth_session_id: int,
    expired_at: datetime | None = None,
) -> User1688AuthSessionTransitionResult:
    auth_session = await set_user_1688_auth_session_status(
        auth_session_id=auth_session_id,
        status=User1688AuthSessionStatus.EXPIRED,
        last_error="auth_session_expired",
        session=session,
    )
    if auth_session is None: return User1688AuthSessionTransitionResult(applied=False)
    await set_user_1688_auth_status(
        telegram_user_id=auth_session.telegram_user_id,
        auth_status=User1688AuthStatus.EXPIRED,
        last_check_at=expired_at or datetime.now(timezone.utc),
        last_auth_error="auth_session_expired",
        session=session,
    )
    return User1688AuthSessionTransitionResult(applied=True, session=_auth_session_view(auth_session))


async def _mark_auth_session_failed(
    session: AsyncSession,
    *,
    auth_session_id: int,
    error: str,
    failed_at: datetime | None,
) -> User1688AuthSessionTransitionResult:
    failure_time = failed_at or datetime.now(timezone.utc)
    auth_session = await set_user_1688_auth_session_status(
        auth_session_id=auth_session_id,
        status=User1688AuthSessionStatus.FAILED,
        last_error=str(error or "auth_browser_failed"),
        session=session,
    )
    if auth_session is None: return User1688AuthSessionTransitionResult(applied=False)
    await mark_user_1688_failed(
        telegram_user_id=auth_session.telegram_user_id,
        error=str(error or "auth_browser_failed"),
        failed_at=failure_time,
        session=session,
    )
    return User1688AuthSessionTransitionResult(applied=True, session=_auth_session_view(auth_session))


def _session_view(
    session: User1688Session,
    *,
    latest_auth_session: User1688AuthSession | User1688AuthSessionView | None = None,
    latest_auth_link: str | None = None,
    now: datetime | None = None,
) -> User1688SessionView:
    latest = _coerce_auth_session_view(latest_auth_session, now=now)
    return User1688SessionView(
        telegram_user_id=int(session.telegram_user_id),
        profile_dir=str(session.profile_dir),
        auth_status=str(session.auth_status),
        auth_started_at=session.auth_started_at,
        auth_completed_at=session.auth_completed_at,
        last_check_at=session.last_check_at,
        last_auth_error=session.last_auth_error,
        latest_auth_session_status=latest.status if latest else None,
        latest_auth_session_expires_at=latest.expires_at if latest else None,
        latest_auth_session_is_expired=latest.is_expired if latest else False,
        latest_auth_session_public_id=latest.public_id if latest else None,
        latest_auth_link=latest_auth_link,
        production_uc_verified=(
            str(session.auth_status) == User1688AuthStatus.CONNECTED.value
            and str(session.last_auth_error or "") == PRODUCTION_UC_VERIFIED_MARKER
        ),
    )


def is_production_uc_verified(session: User1688SessionView | object) -> bool:
    return bool(
        str(getattr(session, "auth_status", "") or "")
        == User1688AuthStatus.CONNECTED.value
        and (
            bool(getattr(session, "production_uc_verified", False))
            or str(getattr(session, "last_auth_error", "") or "")
            == PRODUCTION_UC_VERIFIED_MARKER
        )
    )


def _auth_session_view(session: User1688AuthSession, *, now: datetime | None = None) -> User1688AuthSessionView:
    return User1688AuthSessionView(
        id=int(session.id),
        telegram_user_id=int(session.telegram_user_id),
        public_id=str(session.public_id),
        profile_dir=str(session.profile_dir),
        status=str(session.status),
        expires_at=session.expires_at,
        created_at=session.created_at,
        used_at=session.used_at,
        revoked_at=session.revoked_at,
        completed_at=session.completed_at,
        last_error=session.last_error,
        is_expired=_auth_session_is_expired(session, now=now),
    )


def _coerce_auth_session_view(
    session: User1688AuthSession | User1688AuthSessionView | None,
    *,
    now: datetime | None = None,
) -> User1688AuthSessionView | None:
    if session is None:
        return None
    if isinstance(session, User1688AuthSessionView):
        return User1688AuthSessionView(
            id=session.id,
            telegram_user_id=session.telegram_user_id,
            public_id=session.public_id,
            profile_dir=session.profile_dir,
            status=session.status,
            expires_at=session.expires_at,
            created_at=session.created_at,
            used_at=session.used_at,
            revoked_at=session.revoked_at,
            completed_at=session.completed_at,
            last_error=session.last_error,
            is_expired=_auth_session_is_expired(session, now=now),
        )
    return _auth_session_view(session, now=now)


def _auth_session_is_expired(
    session: User1688AuthSession | User1688AuthSessionView | None,
    *,
    now: datetime | None = None,
) -> bool:
    if session is None:
        return False
    if str(session.status) == User1688AuthSessionStatus.EXPIRED.value:
        return True
    expires_at = _as_utc(session.expires_at)
    check_now = _as_utc(now) or datetime.now(timezone.utc)
    return bool(expires_at and expires_at <= check_now)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _hash_auth_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


user_1688_session_service = User1688SessionService()
