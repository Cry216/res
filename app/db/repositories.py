from __future__ import annotations

import hashlib
import json
import logging
import secrets
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from sqlalchemy import and_, delete, desc, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import (
    get_max_active_1688_watch_per_user as _read_max_active_1688_watch_per_user,
)
from app.db.models import (
    Analysis,
    ApiUsage,
    Candidate,
    Feedback,
    NegotiationMessage,
    NegotiationTask,
    NegotiationTaskStatus,
    ProductSearchJob,
    ProductSearchResultRecord,
    SupplierChat,
    User,
    User1688AuthSession,
    User1688AuthSessionStatus,
    User1688AuthStatus,
    User1688Session,
    Watch1688PendingNotification,
    Watch1688ReplyTask,
)
from app.db.session import AsyncSessionLocal
from app.domain.models import ProductCandidate


PRODUCTION_UC_VERIFIED_MARKER = "production_uc_verified"
from app.domain.negotiation_memory import (
    CANONICAL_NEGOTIATION_SCHEMA_VERSION,
    NegotiationMemory,
    merge_negotiation_memory,
    parse_negotiation_memory,
)
from app.schemas.product import CandidateProduct
from app.services.negotiation_send_policy import (
    AutonomyModeResolution,
    normalize_autonomy_mode,
    resolve_effective_autonomy_mode,
)
from app.services.security.sanitizer import metadata_to_json

logger = logging.getLogger(__name__)
_UNSET = object()

WATCH_1688_LIMIT_ALLOWED = "allowed"
WATCH_1688_LIMIT_ALREADY_WATCHED = "already_watched"
WATCH_1688_LIMIT_REACHED = "watch_limit_reached"


@dataclass(frozen=True, slots=True)
class Watch1688LimitDecision:
    allowed: bool
    active_count: int
    max_allowed: int
    status: str


class Watch1688LimitReachedError(RuntimeError):
    def __init__(self, decision: Watch1688LimitDecision) -> None:
        super().__init__(WATCH_1688_LIMIT_REACHED)
        self.decision = decision


@dataclass(frozen=True, slots=True)
class Pending1688SendApproval:
    task_id: int
    telegram_user_id: int
    draft_revision: int
    draft_hash: str
    approval_token: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Pending1688SendClaim:
    task_id: int
    telegram_user_id: int
    draft_revision: int
    draft_hash: str
    claim_token: str


@dataclass(frozen=True, slots=True)
class Pending1688ReconciliationItem:
    task_id: int
    telegram_user_id: int
    draft_revision: int
    claim_status: str
    claimed_at: datetime | None


async def get_or_create_user(
    telegram_id: int,
    username: str | None,
    session: AsyncSession | None = None,
) -> User:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user = await _get_or_create_user(local_session, telegram_id, username)
            await local_session.commit()
            return user

    return await _get_or_create_user(session, telegram_id, username)


async def get_effective_negotiation_autonomy_mode(
    *,
    telegram_user_id: int,
    task_id: int | None = None,
    session: AsyncSession | None = None,
) -> AutonomyModeResolution | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_effective_negotiation_autonomy_mode(
                local_session,
                telegram_user_id=telegram_user_id,
                task_id=task_id,
            )
    return await _get_effective_negotiation_autonomy_mode(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
    )


async def set_user_negotiation_autonomy_mode(
    *,
    telegram_user_id: int,
    mode: object,
    username: str | None = None,
    session: AsyncSession | None = None,
) -> AutonomyModeResolution:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            resolution = await _set_user_negotiation_autonomy_mode(
                local_session,
                telegram_user_id=telegram_user_id,
                mode=mode,
                username=username,
            )
            await local_session.commit()
            return resolution
    return await _set_user_negotiation_autonomy_mode(
        session,
        telegram_user_id=telegram_user_id,
        mode=mode,
        username=username,
    )


async def set_task_negotiation_autonomy_mode_override(
    *,
    task_id: int,
    telegram_user_id: int,
    mode: object | None,
    session: AsyncSession | None = None,
) -> AutonomyModeResolution | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            resolution = await _set_task_negotiation_autonomy_mode_override(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                mode=mode,
            )
            await local_session.commit()
            return resolution
    return await _set_task_negotiation_autonomy_mode_override(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        mode=mode,
    )


def resolve_user_1688_profile_dir(telegram_user_id: int) -> str:
    from app.browser.profile_identity import resolve_browser_profile_identity

    return str(resolve_browser_profile_identity(telegram_user_id, managed_only=True).user_data_dir)


async def get_user_1688_session(
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> User1688Session | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user_session = await _get_user_1688_session(local_session, telegram_user_id)
            if user_session is not None:
                await local_session.commit()
            return user_session

    return await _get_user_1688_session(session, telegram_user_id)


async def get_or_create_user_1688_session(
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> User1688Session:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user_session = await _get_or_create_user_1688_session(local_session, telegram_user_id)
            await local_session.commit()
            return user_session

    return await _get_or_create_user_1688_session(session, telegram_user_id)


async def set_user_1688_auth_status(
    *,
    telegram_user_id: int,
    auth_status: User1688AuthStatus | str,
    auth_started_at: datetime | None | object = _UNSET,
    auth_completed_at: datetime | None | object = _UNSET,
    last_check_at: datetime | None | object = _UNSET,
    last_auth_error: str | None | object = _UNSET,
    session: AsyncSession | None = None,
) -> User1688Session:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user_session = await _set_user_1688_auth_status(
                local_session,
                telegram_user_id=telegram_user_id,
                auth_status=auth_status,
                auth_started_at=auth_started_at,
                auth_completed_at=auth_completed_at,
                last_check_at=last_check_at,
                last_auth_error=last_auth_error,
            )
            await local_session.commit()
            return user_session

    return await _set_user_1688_auth_status(
        session,
        telegram_user_id=telegram_user_id,
        auth_status=auth_status,
        auth_started_at=auth_started_at,
        auth_completed_at=auth_completed_at,
        last_check_at=last_check_at,
        last_auth_error=last_auth_error,
    )


async def mark_user_1688_connected(
    *,
    telegram_user_id: int,
    connected_at: datetime | None = None,
    production_verified: bool = False,
    session: AsyncSession | None = None,
) -> User1688Session:
    now = connected_at or datetime.now(timezone.utc)
    return await set_user_1688_auth_status(
        telegram_user_id=telegram_user_id,
        auth_status=User1688AuthStatus.CONNECTED,
        auth_completed_at=now,
        last_check_at=now,
        # Transitional categorical marker: it distinguishes fresh UC truth
        # from legacy Playwright-era connected rows without a destructive DB
        # migration. It never contains browser or account data.
        last_auth_error=(PRODUCTION_UC_VERIFIED_MARKER if production_verified else None),
        session=session,
    )


async def mark_user_1688_reauth_required(
    *,
    telegram_user_id: int,
    reason: str,
    detected_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688Session:
    now = detected_at or datetime.now(timezone.utc)
    return await set_user_1688_auth_status(
        telegram_user_id=telegram_user_id,
        auth_status=User1688AuthStatus.REAUTH_REQUIRED,
        auth_completed_at=None,
        last_check_at=now,
        last_auth_error=str(reason or "production_reauthentication_required"),
        session=session,
    )


async def mark_user_1688_disconnected(
    *,
    telegram_user_id: int,
    disconnected_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688Session:
    now = disconnected_at or datetime.now(timezone.utc)
    return await set_user_1688_auth_status(
        telegram_user_id=telegram_user_id,
        auth_status=User1688AuthStatus.DISCONNECTED,
        last_check_at=now,
        last_auth_error=None,
        session=session,
    )


async def mark_user_1688_failed(
    *,
    telegram_user_id: int,
    error: str | None,
    failed_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688Session:
    now = failed_at or datetime.now(timezone.utc)
    return await set_user_1688_auth_status(
        telegram_user_id=telegram_user_id,
        auth_status=User1688AuthStatus.FAILED,
        last_check_at=now,
        last_auth_error=str(error or "unknown"),
        session=session,
    )


async def create_user_1688_auth_session_record(
    *,
    telegram_user_id: int,
    token_hash: str,
    public_id: str,
    expires_at: datetime,
    created_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> User1688AuthSession:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            auth_session = await _create_user_1688_auth_session_record(
                local_session,
                telegram_user_id=telegram_user_id,
                token_hash=token_hash,
                public_id=public_id,
                expires_at=expires_at,
                created_at=created_at,
            )
            await local_session.commit()
            return auth_session

    return await _create_user_1688_auth_session_record(
        session,
        telegram_user_id=telegram_user_id,
        token_hash=token_hash,
        public_id=public_id,
        expires_at=expires_at,
        created_at=created_at,
    )


async def get_user_1688_auth_session_by_token_hash(
    token_hash: str,
    session: AsyncSession | None = None,
) -> User1688AuthSession | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_user_1688_auth_session_by_token_hash(local_session, token_hash)

    return await _get_user_1688_auth_session_by_token_hash(session, token_hash)


async def get_latest_user_1688_auth_session(
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> User1688AuthSession | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_latest_user_1688_auth_session(local_session, telegram_user_id)

    return await _get_latest_user_1688_auth_session(session, telegram_user_id)


async def set_user_1688_auth_session_status(
    *,
    auth_session_id: int,
    status: User1688AuthSessionStatus | str,
    used_at: datetime | None | object = _UNSET,
    revoked_at: datetime | None | object = _UNSET,
    completed_at: datetime | None | object = _UNSET,
    last_error: str | None | object = _UNSET,
    session: AsyncSession | None = None,
) -> User1688AuthSession | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            auth_session = await _set_user_1688_auth_session_status(
                local_session,
                auth_session_id=auth_session_id,
                status=status,
                used_at=used_at,
                revoked_at=revoked_at,
                completed_at=completed_at,
                last_error=last_error,
            )
            await local_session.commit()
            return auth_session

    return await _set_user_1688_auth_session_status(
        session,
        auth_session_id=auth_session_id,
        status=status,
        used_at=used_at,
        revoked_at=revoked_at,
        completed_at=completed_at,
        last_error=last_error,
    )


async def revoke_user_1688_auth_session_records(
    telegram_user_id: int,
    *,
    revoked_at: datetime | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            count = await _revoke_user_1688_auth_session_records(
                local_session,
                telegram_user_id=telegram_user_id,
                revoked_at=revoked_at,
                now=now,
            )
            await local_session.commit()
            return count

    return await _revoke_user_1688_auth_session_records(
        session,
        telegram_user_id=telegram_user_id,
        revoked_at=revoked_at,
        now=now,
    )


async def cleanup_expired_user_1688_auth_session_records(
    *,
    expires_before: datetime | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    cutoff = now if now is not None else expires_before
    if session is None:
        async with AsyncSessionLocal() as local_session:
            count = await _cleanup_expired_user_1688_auth_session_records(
                local_session,
                expires_before=cutoff,
            )
            await local_session.commit()
            return count

    return await _cleanup_expired_user_1688_auth_session_records(
        session,
        expires_before=cutoff,
    )


async def create_analysis(
    *,
    user_id: int,
    kaspi_url: str,
    kaspi_title: str | None,
    kaspi_price_kzt: int | None,
    kaspi_image_url: str | None,
    category: str | None,
    availability: str | None,
    status: str,
    verdict: str | None,
    margin_summary: str | None,
    session: AsyncSession | None = None,
) -> Analysis:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            analysis = await _create_analysis(
                session=local_session,
                user_id=user_id,
                kaspi_url=kaspi_url,
                kaspi_title=kaspi_title,
                kaspi_price_kzt=kaspi_price_kzt,
                kaspi_image_url=kaspi_image_url,
                category=category,
                availability=availability,
                status=status,
                verdict=verdict,
                margin_summary=margin_summary,
            )
            await local_session.commit()
            return analysis

    return await _create_analysis(
        session=session,
        user_id=user_id,
        kaspi_url=kaspi_url,
        kaspi_title=kaspi_title,
        kaspi_price_kzt=kaspi_price_kzt,
        kaspi_image_url=kaspi_image_url,
        category=category,
        availability=availability,
        status=status,
        verdict=verdict,
        margin_summary=margin_summary,
    )


async def create_candidates(
    analysis_id: int,
    candidates: Sequence[CandidateProduct],
    session: AsyncSession | None = None,
) -> list[Candidate]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            db_candidates = await _create_candidates(local_session, analysis_id, candidates)
            await local_session.commit()
            return db_candidates

    return await _create_candidates(session, analysis_id, candidates)


async def get_last_analyses_by_telegram_id(
    telegram_id: int,
    limit: int = 5,
    session: AsyncSession | None = None,
) -> list[Analysis]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_last_analyses_by_telegram_id(local_session, telegram_id, limit)

    return await _get_last_analyses_by_telegram_id(session, telegram_id, limit)


async def create_product_search_job(
    *,
    telegram_id: int,
    username: str | None,
    input_type: str,
    input_value: str,
    status: str = "pending",
    session: AsyncSession | None = None,
) -> ProductSearchJob:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user = await _get_or_create_user(local_session, telegram_id, username)
            job = ProductSearchJob(
                user_id=user.id,
                input_type=input_type,
                input_value=input_value,
                status=status,
            )
            local_session.add(job)
            await local_session.flush()
            await local_session.commit()
            return job

    user = await _get_or_create_user(session, telegram_id, username)
    job = ProductSearchJob(
        user_id=user.id,
        input_type=input_type,
        input_value=input_value,
        status=status,
    )
    session.add(job)
    await session.flush()
    return job


async def update_product_search_job(
    *,
    job_id: int,
    status: str,
    finished_at: datetime | None = None,
    error_message: str | None = None,
    duration_ms: int | None = None,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _update_product_search_job(
                local_session,
                job_id=job_id,
                status=status,
                finished_at=finished_at,
                error_message=error_message,
                duration_ms=duration_ms,
            )
            await local_session.commit()
            return

    await _update_product_search_job(
        session,
        job_id=job_id,
        status=status,
        finished_at=finished_at,
        error_message=error_message,
        duration_ms=duration_ms,
    )


async def save_product_search_results(
    *,
    job_id: int,
    candidates: Sequence[ProductCandidate],
    top_candidates: Sequence[ProductCandidate],
    session: AsyncSession | None = None,
) -> list[ProductSearchResultRecord]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            records = await _save_product_search_results(
                local_session,
                job_id=job_id,
                candidates=candidates,
                top_candidates=top_candidates,
            )
            await local_session.commit()
            return records

    return await _save_product_search_results(
        session,
        job_id=job_id,
        candidates=candidates,
        top_candidates=top_candidates,
    )


async def record_api_usage(
    *,
    telegram_id: int,
    username: str | None,
    job_id: int | None,
    provider_name: str,
    operation: str,
    status: str,
    call_count: int = 1,
    duration_ms: int | None = None,
    error_message: str | None = None,
    session: AsyncSession | None = None,
) -> ApiUsage:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            usage = await _record_api_usage(
                session=local_session,
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                provider_name=provider_name,
                operation=operation,
                status=status,
                call_count=call_count,
                duration_ms=duration_ms,
                error_message=error_message,
            )
            await local_session.commit()
            return usage

    return await _record_api_usage(
        session=session,
        telegram_id=telegram_id,
        username=username,
        job_id=job_id,
        provider_name=provider_name,
        operation=operation,
        status=status,
        call_count=call_count,
        duration_ms=duration_ms,
        error_message=error_message,
    )


async def count_product_search_jobs_since(
    *,
    telegram_id: int,
    since: datetime,
    session: AsyncSession | None = None,
) -> int:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _count_product_search_jobs_since(local_session, telegram_id=telegram_id, since=since)

    return await _count_product_search_jobs_since(session, telegram_id=telegram_id, since=since)


async def create_feedback(
    *,
    telegram_id: int,
    username: str | None,
    job_id: int | None,
    product_url: str,
    feedback_type: str,
    session: AsyncSession | None = None,
) -> Feedback:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            feedback = await _create_feedback(
                session=local_session,
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                product_url=product_url,
                feedback_type=feedback_type,
            )
            await local_session.commit()
            return feedback

    return await _create_feedback(
        session=session,
        telegram_id=telegram_id,
        username=username,
        job_id=job_id,
        product_url=product_url,
        feedback_type=feedback_type,
    )


async def _get_or_create_user(session: AsyncSession, telegram_id: int, username: str | None) -> User:
    result = await session.execute(select(User).where(User.telegram_id == telegram_id))
    user = result.scalar_one_or_none()

    if user:
        if username and user.username != username:
            user.username = username
            await session.flush()
        return user

    user = User(telegram_id=telegram_id, username=username)
    session.add(user)
    await session.flush()
    return user


async def _get_effective_negotiation_autonomy_mode(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    task_id: int | None,
) -> AutonomyModeResolution | None:
    task = None
    if task_id is not None:
        task = await session.get(NegotiationTask, task_id)
        if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
            return None
    result = await session.execute(select(User).where(User.telegram_id == telegram_user_id).limit(1))
    user = result.scalar_one_or_none()
    return resolve_effective_autonomy_mode(
        user_default_mode=getattr(user, "negotiation_autonomy_mode", None),
        task_override_mode=getattr(task, "autonomy_mode_override", None),
    )


async def _set_user_negotiation_autonomy_mode(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    mode: object,
    username: str | None,
) -> AutonomyModeResolution:
    user = await _get_or_create_user(session, telegram_user_id, username)
    user.negotiation_autonomy_mode = normalize_autonomy_mode(mode)
    await session.flush()
    return resolve_effective_autonomy_mode(
        user_default_mode=user.negotiation_autonomy_mode,
        task_override_mode=None,
    )


async def _set_task_negotiation_autonomy_mode_override(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    mode: object | None,
) -> AutonomyModeResolution | None:
    task = await session.get(NegotiationTask, task_id)
    if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None
    task.autonomy_mode_override = normalize_autonomy_mode(mode) if mode is not None else None
    await session.flush()
    return await _get_effective_negotiation_autonomy_mode(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
    )


async def _get_user_1688_session(session: AsyncSession, telegram_user_id: int) -> User1688Session | None:
    normalized_id = _normalize_telegram_user_id(telegram_user_id)
    result = await session.execute(
        select(User1688Session).where(User1688Session.telegram_user_id == normalized_id).limit(1)
    )
    user_session = result.scalar_one_or_none()
    if user_session is not None:
        await _ensure_user_1688_session_profile_dir(session, user_session, normalized_id)
    return user_session


async def _get_or_create_user_1688_session(session: AsyncSession, telegram_user_id: int) -> User1688Session:
    normalized_id = _normalize_telegram_user_id(telegram_user_id)
    user_session = await _get_user_1688_session(session, normalized_id)
    if user_session is not None:
        return user_session

    user_session = User1688Session(
        telegram_user_id=normalized_id,
        profile_dir=resolve_user_1688_profile_dir(normalized_id),
        auth_status=User1688AuthStatus.NOT_CONNECTED.value,
    )
    session.add(user_session)
    await session.flush()
    return user_session


async def _set_user_1688_auth_status(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    auth_status: User1688AuthStatus | str,
    auth_started_at: datetime | None | object,
    auth_completed_at: datetime | None | object,
    last_check_at: datetime | None | object,
    last_auth_error: str | None | object,
) -> User1688Session:
    status_value = _user_1688_auth_status_value(auth_status)
    user_session = await _get_or_create_user_1688_session(session, telegram_user_id)
    user_session.auth_status = status_value
    await _ensure_user_1688_session_profile_dir(session, user_session, telegram_user_id)

    now = datetime.now(timezone.utc)
    if auth_started_at is not _UNSET:
        user_session.auth_started_at = auth_started_at  # type: ignore[assignment]
    elif status_value in {
        User1688AuthStatus.AUTH_LINK_PENDING.value,
        User1688AuthStatus.WAITING_FOR_LOGIN.value,
    } and user_session.auth_started_at is None:
        user_session.auth_started_at = now

    if auth_completed_at is not _UNSET:
        user_session.auth_completed_at = auth_completed_at  # type: ignore[assignment]
    elif status_value == User1688AuthStatus.CONNECTED.value:
        user_session.auth_completed_at = now

    if last_check_at is not _UNSET:
        user_session.last_check_at = last_check_at  # type: ignore[assignment]

    if last_auth_error is not _UNSET:
        user_session.last_auth_error = last_auth_error  # type: ignore[assignment]

    await session.flush()
    logger.info(
        "[USER_1688_SESSION] telegram_user_id=%s auth_status=%s profile_dir=%s",
        user_session.telegram_user_id,
        user_session.auth_status,
        user_session.profile_dir,
    )
    return user_session


async def _ensure_user_1688_session_profile_dir(
    session: AsyncSession,
    user_session: User1688Session,
    telegram_user_id: int,
) -> None:
    expected_profile_dir = resolve_user_1688_profile_dir(telegram_user_id)
    if user_session.profile_dir != expected_profile_dir:
        user_session.profile_dir = expected_profile_dir
        await session.flush()


async def _create_user_1688_auth_session_record(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    token_hash: str,
    public_id: str,
    expires_at: datetime,
    created_at: datetime | None,
) -> User1688AuthSession:
    normalized_id = _normalize_telegram_user_id(telegram_user_id)
    user_session = await _get_or_create_user_1688_session(session, normalized_id)
    await _ensure_user_1688_session_profile_dir(session, user_session, normalized_id)

    auth_session = User1688AuthSession(
        telegram_user_id=normalized_id,
        token_hash=str(token_hash),
        public_id=str(public_id),
        profile_dir=user_session.profile_dir,
        status=User1688AuthSessionStatus.CREATED.value,
        expires_at=expires_at,
        created_at=created_at or datetime.now(timezone.utc),
    )
    session.add(auth_session)
    await session.flush()
    logger.info(
        "[USER_1688_AUTH_SESSION] created telegram_user_id=%s public_id=%s profile_dir=%s expires_at=%s",
        auth_session.telegram_user_id,
        auth_session.public_id,
        auth_session.profile_dir,
        auth_session.expires_at,
    )
    return auth_session


async def _get_user_1688_auth_session_by_token_hash(
    session: AsyncSession,
    token_hash: str,
) -> User1688AuthSession | None:
    result = await session.execute(
        select(User1688AuthSession).where(User1688AuthSession.token_hash == str(token_hash)).limit(1)
    )
    return result.scalar_one_or_none()


async def _get_latest_user_1688_auth_session(
    session: AsyncSession,
    telegram_user_id: int,
) -> User1688AuthSession | None:
    normalized_id = _normalize_telegram_user_id(telegram_user_id)
    result = await session.execute(
        select(User1688AuthSession)
        .where(User1688AuthSession.telegram_user_id == normalized_id)
        .order_by(desc(User1688AuthSession.created_at), desc(User1688AuthSession.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _set_user_1688_auth_session_status(
    session: AsyncSession,
    *,
    auth_session_id: int,
    status: User1688AuthSessionStatus | str,
    used_at: datetime | None | object,
    revoked_at: datetime | None | object,
    completed_at: datetime | None | object,
    last_error: str | None | object,
) -> User1688AuthSession | None:
    status_value = _user_1688_auth_session_status_value(status)
    auth_session = await session.get(User1688AuthSession, int(auth_session_id))
    if auth_session is None:
        return None

    now = session.info.pop("user_1688_auth_transition_now", None) or (used_at if status_value == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value and used_at is not _UNSET else None) or datetime.now(timezone.utc)
    guarded = status_value in {User1688AuthSessionStatus.WAITING_FOR_LOGIN.value, User1688AuthSessionStatus.CONNECTED.value, User1688AuthSessionStatus.EXPIRED.value, User1688AuthSessionStatus.FAILED.value}
    if guarded:
        extra_allowed = User1688AuthSessionStatus.FAILED.value if status_value in {User1688AuthSessionStatus.WAITING_FOR_LOGIN.value, User1688AuthSessionStatus.FAILED.value} else User1688AuthSessionStatus.CONNECTED.value if status_value == User1688AuthSessionStatus.CONNECTED.value else None
        allowed = (User1688AuthSessionStatus.CREATED.value, User1688AuthSessionStatus.WAITING_FOR_LOGIN.value) + ((extra_allowed,) if extra_allowed else ())
        newer = User1688AuthSession.__table__.alias()
        unexpired = status_value == User1688AuthSessionStatus.EXPIRED.value or session.info.pop("user_1688_auth_transition_allow_elapsed", False) or User1688AuthSession.expires_at > now
        no_newer = ~exists(select(1).where(newer.c.telegram_user_id == auth_session.telegram_user_id, newer.c.profile_dir == auth_session.profile_dir, or_(newer.c.created_at > auth_session.created_at, and_(newer.c.created_at == auth_session.created_at, newer.c.id > auth_session.id))))
        result = await session.execute(update(User1688AuthSession).where(User1688AuthSession.id == auth_session.id, User1688AuthSession.telegram_user_id == auth_session.telegram_user_id, User1688AuthSession.profile_dir == resolve_user_1688_profile_dir(auth_session.telegram_user_id), User1688AuthSession.status.in_(allowed), unexpired, no_newer).values(status=status_value).execution_options(synchronize_session="fetch"))
        if result.rowcount != 1: return None
    else:
        auth_session.status = status_value
    if used_at is not _UNSET:
        auth_session.used_at = used_at  # type: ignore[assignment]
    elif status_value == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value and auth_session.used_at is None:
        auth_session.used_at = now

    if revoked_at is not _UNSET:
        auth_session.revoked_at = revoked_at  # type: ignore[assignment]
    elif status_value == User1688AuthSessionStatus.REVOKED.value and auth_session.revoked_at is None:
        auth_session.revoked_at = now

    if completed_at is not _UNSET:
        auth_session.completed_at = completed_at  # type: ignore[assignment]
    elif status_value == User1688AuthSessionStatus.CONNECTED.value and auth_session.completed_at is None:
        auth_session.completed_at = now

    if last_error is not _UNSET:
        auth_session.last_error = last_error  # type: ignore[assignment]

    await session.flush()
    logger.info(
        "[USER_1688_AUTH_SESSION] status public_id=%s telegram_user_id=%s status=%s profile_dir=%s",
        auth_session.public_id,
        auth_session.telegram_user_id,
        auth_session.status,
        auth_session.profile_dir,
    )
    return auth_session


async def _revoke_user_1688_auth_session_records(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    revoked_at: datetime | None,
    now: datetime | None,
) -> int:
    normalized_id = _normalize_telegram_user_id(telegram_user_id)
    check_now = now or revoked_at or datetime.now(timezone.utc)
    revocation_time = revoked_at or check_now
    result = await session.execute(
        select(User1688AuthSession).where(
            User1688AuthSession.telegram_user_id == normalized_id,
            User1688AuthSession.status.in_(_ACTIVE_USER_1688_AUTH_SESSION_STATUSES),
            User1688AuthSession.expires_at > check_now,
        )
    )
    records = list(result.scalars().all())
    for record in records:
        record.status = User1688AuthSessionStatus.REVOKED.value
        record.revoked_at = revocation_time
    if records:
        await session.flush()
    logger.info(
        "[USER_1688_AUTH_SESSION] revoked telegram_user_id=%s count=%s",
        normalized_id,
        len(records),
    )
    return len(records)


async def _cleanup_expired_user_1688_auth_session_records(
    session: AsyncSession,
    *,
    expires_before: datetime | None,
) -> int:
    now = expires_before or datetime.now(timezone.utc)
    result = await session.execute(
        select(User1688AuthSession).where(
            User1688AuthSession.status.in_(_ACTIVE_USER_1688_AUTH_SESSION_STATUSES),
            User1688AuthSession.expires_at <= now,
        )
    )
    records = list(result.scalars().all())
    for record in records:
        record.status = User1688AuthSessionStatus.EXPIRED.value
    if records:
        await session.flush()
    logger.info("[USER_1688_AUTH_SESSION] cleanup_expired count=%s", len(records))
    return len(records)


async def _create_analysis(
    *,
    session: AsyncSession,
    user_id: int,
    kaspi_url: str,
    kaspi_title: str | None,
    kaspi_price_kzt: int | None,
    kaspi_image_url: str | None,
    category: str | None,
    availability: str | None,
    status: str,
    verdict: str | None,
    margin_summary: str | None,
) -> Analysis:
    analysis = Analysis(
        user_id=user_id,
        kaspi_url=kaspi_url,
        kaspi_title=kaspi_title,
        kaspi_price_kzt=kaspi_price_kzt,
        kaspi_image_url=kaspi_image_url,
        category=category,
        availability=availability,
        status=status,
        verdict=verdict,
        margin_summary=margin_summary,
    )
    session.add(analysis)
    await session.flush()
    return analysis


async def _create_candidates(
    session: AsyncSession,
    analysis_id: int,
    candidates: Sequence[CandidateProduct],
) -> list[Candidate]:
    db_candidates = [
        Candidate(
            analysis_id=analysis_id,
            marketplace=candidate.marketplace,
            title=candidate.title,
            price=candidate.price,
            product_url=candidate.product_url or "",
            image_url=candidate.image_url,
            similarity_score=candidate.similarity_score,
            reason=candidate.reason,
        )
        for candidate in candidates
    ]
    session.add_all(db_candidates)
    await session.flush()
    return db_candidates


async def _get_last_analyses_by_telegram_id(
    session: AsyncSession,
    telegram_id: int,
    limit: int,
) -> list[Analysis]:
    result = await session.execute(
        select(Analysis)
        .options(selectinload(Analysis.candidates))
        .join(User)
        .where(User.telegram_id == telegram_id)
        .order_by(desc(Analysis.created_at))
        .limit(limit)
    )
    return list(result.scalars().all())


async def _update_product_search_job(
    session: AsyncSession,
    *,
    job_id: int,
    status: str,
    finished_at: datetime | None,
    error_message: str | None,
    duration_ms: int | None,
) -> None:
    job = await session.get(ProductSearchJob, job_id)
    if not job:
        return

    job.status = status
    if finished_at is not None:
        job.finished_at = finished_at
    if duration_ms is not None:
        job.duration_ms = duration_ms
    job.error_message = error_message
    await session.flush()


async def _save_product_search_results(
    session: AsyncSession,
    *,
    job_id: int,
    candidates: Sequence[ProductCandidate],
    top_candidates: Sequence[ProductCandidate],
) -> list[ProductSearchResultRecord]:
    top_count = len(top_candidates)
    records = [
        ProductSearchResultRecord(
            job_id=job_id,
            rank=index,
            is_top=1 if index <= top_count else 0,
            source=candidate.source,
            title=candidate.title,
            product_url=candidate.url,
            image_url=candidate.image_url,
            price=candidate.price,
            currency=candidate.currency,
            similarity_score=candidate.similarity_score,
            business_score=candidate.business_score,
            risk_flags=list(candidate.risk_flags),
            candidate_json=candidate.to_dict(),
        )
        for index, candidate in enumerate(candidates, start=1)
    ]
    session.add_all(records)
    await session.flush()
    return records


async def _record_api_usage(
    *,
    session: AsyncSession,
    telegram_id: int,
    username: str | None,
    job_id: int | None,
    provider_name: str,
    operation: str,
    status: str,
    call_count: int,
    duration_ms: int | None,
    error_message: str | None,
) -> ApiUsage:
    user = await _get_or_create_user(session, telegram_id, username)
    usage = ApiUsage(
        user_id=user.id,
        job_id=job_id,
        provider_name=provider_name,
        operation=operation,
        status=status,
        call_count=call_count,
        duration_ms=duration_ms,
        error_message=error_message,
    )
    session.add(usage)
    await session.flush()
    return usage


async def _count_product_search_jobs_since(
    session: AsyncSession,
    *,
    telegram_id: int,
    since: datetime,
) -> int:
    result = await session.execute(
        select(func.count(ProductSearchJob.id))
        .join(User)
        .where(
            User.telegram_id == telegram_id,
            ProductSearchJob.created_at >= since,
        )
    )
    return int(result.scalar_one() or 0)


async def _create_feedback(
    *,
    session: AsyncSession,
    telegram_id: int,
    username: str | None,
    job_id: int | None,
    product_url: str,
    feedback_type: str,
) -> Feedback:
    user = await _get_or_create_user(session, telegram_id, username)
    feedback = Feedback(
        user_id=user.id,
        job_id=job_id,
        product_url=product_url,
        feedback_type=feedback_type,
    )
    session.add(feedback)
    await session.flush()
    return feedback


# ---------------------------------------------------------------------------
# SupplierChat (hello_1688 tasks)
# ---------------------------------------------------------------------------

async def create_supplier_chat(
    *,
    telegram_id: int,
    username: str | None,
    url: str,
    status: str = "IN_PROGRESS",
    session: AsyncSession | None = None,
) -> SupplierChat:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            user = await _get_or_create_user(local_session, telegram_id, username)
            chat = SupplierChat(
                user_id=user.id,
                telegram_user_id=telegram_id,
                url=url,
                status=status,
            )
            local_session.add(chat)
            await local_session.flush()
            await local_session.commit()
            return chat

    user = await _get_or_create_user(session, telegram_id, username)
    chat = SupplierChat(
        user_id=user.id,
        telegram_user_id=telegram_id,
        url=url,
        status=status,
    )
    session.add(chat)
    await session.flush()
    return chat


async def update_supplier_chat_status(
    *,
    chat_id: int,
    status: str,
    error_message: str | None = None,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            chat = await local_session.get(SupplierChat, chat_id)
            if chat:
                chat.status = status
                chat.error_message = error_message
                await local_session.flush()
                await local_session.commit()
            return

    chat = await session.get(SupplierChat, chat_id)
    if chat:
        chat.status = status
        chat.error_message = error_message
        await session.flush()


async def get_latest_supplier_chat(
    *,
    telegram_id: int,
    session: AsyncSession | None = None,
) -> SupplierChat | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_latest_supplier_chat(local_session, telegram_id)

    return await _get_latest_supplier_chat(session, telegram_id)


async def _get_latest_supplier_chat(
    session: AsyncSession,
    telegram_id: int,
) -> SupplierChat | None:
    result = await session.execute(
        select(SupplierChat)
        .where(SupplierChat.telegram_user_id == telegram_id)
        .order_by(desc(SupplierChat.created_at))
        .limit(1)
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# NegotiationTask (/negotiate_1688 autonomous evaluator-negotiator tasks)
# ---------------------------------------------------------------------------

async def create_negotiation_task(
    *,
    telegram_id: int,
    supplier_url: str | None = None,
    conditions: str | None = None,
    product_url: str | None = None,
    sent_message_ru: str | None = None,
    sent_message_zh: str | None = None,
    supplier_chat_url: str | None = None,
    last_error: str | None = None,
    status: NegotiationTaskStatus | str = NegotiationTaskStatus.QUEUED,
    session: AsyncSession | None = None,
) -> NegotiationTask:
    task_product_url = product_url or supplier_url or ""
    task_conditions = conditions if conditions is not None else (sent_message_ru or "")
    task_sent_message_ru = sent_message_ru if sent_message_ru is not None else task_conditions
    task_status = _negotiation_task_status_value(status)
    if session is None:
        async with AsyncSessionLocal() as local_session:
            task = NegotiationTask(
                telegram_user_id=telegram_id,
                supplier_url=supplier_url or task_product_url,
                conditions=task_conditions,
                product_url=task_product_url,
                supplier_chat_url=supplier_chat_url,
                sent_message_ru=task_sent_message_ru,
                sent_message_zh=sent_message_zh,
                status=task_status,
                last_error=last_error,
            )
            local_session.add(task)
            await local_session.flush()
            await local_session.commit()
            logger.info("[NEGOTIATION_TASK] created task_id=%s", task.task_id)
            return task

    task = NegotiationTask(
        telegram_user_id=telegram_id,
        supplier_url=supplier_url or task_product_url,
        conditions=task_conditions,
        product_url=task_product_url,
        supplier_chat_url=supplier_chat_url,
        sent_message_ru=task_sent_message_ru,
        sent_message_zh=sent_message_zh,
        status=task_status,
        last_error=last_error,
    )
    session.add(task)
    await session.flush()
    logger.info("[NEGOTIATION_TASK] created task_id=%s", task.task_id)
    return task


async def get_negotiation_task(
    *,
    task_id: int,
    session: AsyncSession | None = None,
) -> NegotiationTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await local_session.get(NegotiationTask, task_id)

    return await session.get(NegotiationTask, task_id)


async def get_negotiation_memory(
    *,
    task_id: int,
    session: AsyncSession | None = None,
) -> NegotiationMemory | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_negotiation_memory(local_session, task_id=task_id)

    return await _get_negotiation_memory(session, task_id=task_id)


async def _get_negotiation_memory(
    session: AsyncSession,
    *,
    task_id: int,
) -> NegotiationMemory | None:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return None
    return parse_negotiation_memory(task.negotiation_memory_json)


async def save_negotiation_memory(
    *,
    task_id: int,
    memory: NegotiationMemory | dict[str, Any] | str,
    updated_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> NegotiationMemory | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            saved = await _save_negotiation_memory(
                local_session,
                task_id=task_id,
                memory=memory,
                updated_at=updated_at,
            )
            await local_session.commit()
            return saved

    return await _save_negotiation_memory(
        session,
        task_id=task_id,
        memory=memory,
        updated_at=updated_at,
    )


async def _save_negotiation_memory(
    session: AsyncSession,
    *,
    task_id: int,
    memory: NegotiationMemory | dict[str, Any] | str,
    updated_at: datetime | None,
) -> NegotiationMemory | None:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return None

    merged_at = updated_at or datetime.now(timezone.utc)
    merged = merge_negotiation_memory(
        task.negotiation_memory_json,
        memory,
        merged_at=merged_at,
    )
    task.negotiation_memory_json = merged.to_dict()
    await session.flush()
    logger.info("[NEGOTIATION_TASK] saved_memory task_id=%s", task.task_id)
    return merged


async def save_negotiation_check_context(
    *,
    task_id: int,
    supplier_messages: list[dict[str, Any]],
    check_result: dict[str, Any],
    checked_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            saved = await _save_negotiation_check_context(
                local_session,
                task_id=task_id,
                supplier_messages=supplier_messages,
                check_result=check_result,
                checked_at=checked_at,
            )
            await local_session.commit()
            return saved

    return await _save_negotiation_check_context(
        session,
        task_id=task_id,
        supplier_messages=supplier_messages,
        check_result=check_result,
        checked_at=checked_at,
    )


async def _save_negotiation_check_context(
    session: AsyncSession,
    *,
    task_id: int,
    supplier_messages: list[dict[str, Any]],
    check_result: dict[str, Any],
    checked_at: datetime | None,
) -> bool:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return False

    task.last_supplier_messages_json = supplier_messages
    task.last_check_result_json = check_result
    task.last_check_at = checked_at or datetime.now(timezone.utc)
    await session.flush()
    logger.info("[NEGOTIATION_TASK] saved_check_context task_id=%s", task.task_id)
    return True


async def save_pending_1688_reply_suggestion(
    *,
    task_id: int,
    telegram_user_id: int,
    suggested_reply_text: str,
    supplier_message_hash: str | None,
    supplier_reply_text: str | None = None,
    supplier_messages: list[dict[str, Any]] | None = None,
    draft_kind: str = "reply",
    target_url: str | None = None,
    source_provenance: dict[str, Any] | None = None,
    canonical_state_revision: int | None = None,
    created_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> dict[str, Any] | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            payload = await _save_pending_1688_reply_suggestion(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                suggested_reply_text=suggested_reply_text,
                supplier_message_hash=supplier_message_hash,
                supplier_reply_text=supplier_reply_text,
                supplier_messages=supplier_messages,
                draft_kind=draft_kind,
                target_url=target_url,
                source_provenance=source_provenance,
                canonical_state_revision=canonical_state_revision,
                created_at=created_at,
            )
            await local_session.commit()
            return payload

    return await _save_pending_1688_reply_suggestion(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        suggested_reply_text=suggested_reply_text,
        supplier_message_hash=supplier_message_hash,
        supplier_reply_text=supplier_reply_text,
        supplier_messages=supplier_messages,
        draft_kind=draft_kind,
        target_url=target_url,
        source_provenance=source_provenance,
        canonical_state_revision=canonical_state_revision,
        created_at=created_at,
    )


async def _save_pending_1688_reply_suggestion(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    suggested_reply_text: str,
    supplier_message_hash: str | None,
    supplier_reply_text: str | None,
    supplier_messages: list[dict[str, Any]] | None,
    draft_kind: str,
    target_url: str | None,
    source_provenance: dict[str, Any] | None,
    canonical_state_revision: int | None,
    created_at: datetime | None,
) -> dict[str, Any] | None:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return None
    if int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None

    now = created_at or datetime.now(timezone.utc)
    existing = _coerce_json_object(task.pending_suggested_reply_json)
    existing_hash = str(existing.get("supplier_message_hash") or existing.get("context_hash") or "")
    new_hash = str(supplier_message_hash or "")
    if existing.get("sent") is True and existing_hash and existing_hash == new_hash:
        return existing

    suggested_reply_text = str(suggested_reply_text or "")
    normalized_kind = str(draft_kind or "reply").strip() or "reply"
    normalized_target_url = str(target_url or "").strip() or None
    normalized_canonical_state_revision = _positive_json_int(canonical_state_revision)
    existing_revision = _positive_int(getattr(task, "pending_draft_revision", None)) or _positive_int(existing.get("draft_revision"))
    same_unsent_context = (
        bool(existing)
        and existing.get("sent") is not True
        and existing_hash == new_hash
        and str(existing.get("suggested_reply_text") or "") == suggested_reply_text
        and str(existing.get("draft_kind") or "reply").strip() == normalized_kind
        and (str(existing.get("target_url") or "").strip() or None) == normalized_target_url
        and existing.get("canonical_state_revision") == normalized_canonical_state_revision
    )
    draft_revision = existing_revision if same_unsent_context and existing_revision else existing_revision + 1
    draft_hash = _pending_draft_hash(task_id=task.task_id, revision=draft_revision, text=suggested_reply_text)
    payload_created_at = existing.get("created_at") if same_unsent_context else now.isoformat()
    payload = {
        "task_id": task.task_id,
        "suggested_reply_text": suggested_reply_text,
        "draft_revision": draft_revision,
        "draft_hash": draft_hash,
        "draft_kind": normalized_kind,
        "canonical_state_revision": normalized_canonical_state_revision,
        "target_url": normalized_target_url,
        "supplier_message_hash": supplier_message_hash,
        "context_hash": supplier_message_hash,
        "supplier_reply_text": str(supplier_reply_text or "").strip() or None,
        "supplier_messages": list(supplier_messages or []),
        "sent": False,
        "created_at": payload_created_at,
        "updated_at": now.isoformat(),
    }
    if source_provenance:
        payload["source_provenance"] = dict(source_provenance)
    task.pending_suggested_reply_json = payload
    task.pending_draft_revision = draft_revision
    task.pending_draft_hash = draft_hash
    task.pending_draft_sent_at = None
    if not same_unsent_context:
        task.pending_approval_token_hash = None
        task.pending_approval_revision = None
        task.pending_approval_expires_at = None
        task.pending_approval_consumed_at = None
        task.pending_send_claim_token = None
        task.pending_send_claimed_at = None
        task.pending_send_claim_status = None
    await session.flush()
    logger.info("[NEGOTIATION_TASK] saved_pending_1688_reply task_id=%s", task.task_id)
    return payload


async def get_pending_1688_reply_suggestion(
    *,
    task_id: int,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> tuple[NegotiationTask | None, dict[str, Any] | None]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_pending_1688_reply_suggestion(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )

    return await _get_pending_1688_reply_suggestion(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )


async def get_valid_pending_1688_reply_suggestion(
    *,
    task_id: int,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> tuple[NegotiationTask | None, dict[str, Any] | None]:
    """Load only the exact unsent, unclaimed pending draft the sender can approve.

    This is read-only.  Canonical reply drafts additionally require provenance
    from the exact current canonical negotiation-state revision.
    """

    task, pending = await get_pending_1688_reply_suggestion(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        session=session,
    )
    return task, validate_pending_1688_reply_suggestion(
        task=task,
        pending=pending,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )


def validate_pending_1688_reply_suggestion(
    *,
    task: Any | None,
    pending: Mapping[str, Any] | dict[str, Any] | None,
    task_id: int,
    telegram_user_id: int | None = None,
) -> dict[str, Any] | None:
    """Return an integrity-valid pending reply without mutating repository state.

    The sender/approval contract stores revision and hash both on the task and
    inside the pending JSON.  A display surface must use the same exact text,
    and must not advertise a draft that was sent, claimed, or held for
    reconciliation.
    """

    if task is None:
        return None
    if telegram_user_id is not None:
        try:
            if int(getattr(task, "telegram_user_id", 0) or 0) != int(telegram_user_id):
                return None
        except (TypeError, ValueError):
            return None

    payload = _coerce_json_object(pending)
    if not payload or payload.get("sent") is not False:
        return None
    if getattr(task, "pending_draft_sent_at", None) is not None:
        return None
    if getattr(task, "pending_send_claim_token", None):
        return None
    if str(getattr(task, "pending_send_claim_status", None) or "") in {
        "claimed",
        "reconciliation_required",
    }:
        return None

    text = payload.get("suggested_reply_text")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        payload_task_id = int(payload.get("task_id") or 0)
        payload_revision = int(payload.get("draft_revision") or 0)
        task_revision = int(getattr(task, "pending_draft_revision", 0) or 0)
        loaded_task_id = int(getattr(task, "task_id", task_id) or 0)
    except (TypeError, ValueError):
        return None
    if payload_task_id != task_id or loaded_task_id != task_id or payload_revision <= 0:
        return None
    if task_revision != payload_revision:
        return None

    expected_hash = _pending_draft_hash(
        task_id=task_id,
        revision=payload_revision,
        text=text,
    )
    payload_hash = str(payload.get("draft_hash") or "").strip()
    task_hash = str(getattr(task, "pending_draft_hash", None) or "").strip()
    if not payload_hash or payload_hash != expected_hash or task_hash != expected_hash:
        return None

    if _pending_requires_canonical_state_provenance(payload):
        pending_state_revision = _positive_json_int(payload.get("canonical_state_revision"))
        canonical_state = parse_negotiation_memory(getattr(task, "negotiation_memory_json", None))
        if (
            pending_state_revision is None
            or canonical_state.schema_version != CANONICAL_NEGOTIATION_SCHEMA_VERSION
            or canonical_state.task_id != task_id
            or canonical_state.revision <= 0
            or canonical_state.negotiation_status
            not in {"needs_clarification", "needs_review", "requirements_confirmed"}
            or not canonical_state.recommendation
            or canonical_state.revision != pending_state_revision
        ):
            return None
    return payload


async def _get_pending_1688_reply_suggestion(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
) -> tuple[NegotiationTask | None, dict[str, Any] | None]:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return None, None
    if int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None, None
    pending = _coerce_json_object(task.pending_suggested_reply_json)
    return task, pending or None


async def issue_pending_1688_send_approval(
    *,
    task_id: int,
    telegram_user_id: int,
    expires_in_seconds: int = 600,
    session: AsyncSession | None = None,
) -> Pending1688SendApproval | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            approval = await _issue_pending_1688_send_approval(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                expires_in_seconds=expires_in_seconds,
            )
            await local_session.commit()
            return approval
    return await _issue_pending_1688_send_approval(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        expires_in_seconds=expires_in_seconds,
    )


async def _issue_pending_1688_send_approval(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    expires_in_seconds: int,
) -> Pending1688SendApproval | None:
    result = await session.execute(
        select(NegotiationTask)
        .where(
            NegotiationTask.task_id == task_id,
            NegotiationTask.telegram_user_id == telegram_user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    task = result.scalar_one_or_none()
    pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None)) if task else {}
    validated_pending = validate_pending_1688_reply_suggestion(
        task=task,
        pending=pending,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )
    if validated_pending is None:
        return None
    draft_revision = _positive_int(validated_pending.get("draft_revision"))
    draft_hash = str(getattr(task, "pending_draft_hash", None) or "").strip()
    if not draft_revision or not draft_hash:
        return None
    canonical_state_revision = _validated_pending_canonical_state_revision_for_atomic_update(
        validated_pending
    )
    if _pending_requires_canonical_state_provenance(validated_pending) and not canonical_state_revision:
        return None

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=max(1, min(int(expires_in_seconds), 3600)))
    token = secrets.token_urlsafe(24)
    token_hash = _token_hash(token)
    approval_where = (
        NegotiationTask.task_id == task_id,
        NegotiationTask.telegram_user_id == telegram_user_id,
        NegotiationTask.pending_draft_revision == draft_revision,
        NegotiationTask.pending_draft_hash == draft_hash,
        NegotiationTask.pending_draft_sent_at.is_(None),
        NegotiationTask.pending_send_claim_token.is_(None),
    )
    if canonical_state_revision:
        approval_where += (
            NegotiationTask.negotiation_memory_json["revision"].as_integer()
            == canonical_state_revision,
        )
    result = await session.execute(
        update(NegotiationTask)
        .where(*approval_where)
        .values(
            pending_approval_token_hash=token_hash,
            pending_approval_revision=draft_revision,
            pending_approval_expires_at=expires_at,
            pending_approval_consumed_at=None,
        )
    )
    if int(result.rowcount or 0) != 1:
        return None
    await session.flush()
    return Pending1688SendApproval(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        draft_revision=draft_revision,
        draft_hash=draft_hash,
        approval_token=token,
        expires_at=expires_at,
    )


async def claim_approved_pending_1688_send(
    *,
    task_id: int,
    telegram_user_id: int,
    draft_revision: int,
    draft_hash: str,
    approval_token: str,
    session: AsyncSession | None = None,
) -> Pending1688SendClaim | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            claim = await _claim_approved_pending_1688_send(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                draft_revision=draft_revision,
                draft_hash=draft_hash,
                approval_token=approval_token,
            )
            await local_session.commit()
            return claim
    return await _claim_approved_pending_1688_send(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        draft_revision=draft_revision,
        draft_hash=draft_hash,
        approval_token=approval_token,
    )


async def _claim_approved_pending_1688_send(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    draft_revision: int,
    draft_hash: str,
    approval_token: str,
) -> Pending1688SendClaim | None:
    loaded = await session.execute(
        select(NegotiationTask)
        .where(
            NegotiationTask.task_id == task_id,
            NegotiationTask.telegram_user_id == telegram_user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    task = loaded.scalar_one_or_none()
    pending = _coerce_json_object(getattr(task, "pending_suggested_reply_json", None)) if task else {}
    validated_pending = validate_pending_1688_reply_suggestion(
        task=task,
        pending=pending,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )
    requested_revision = _positive_int(draft_revision)
    requested_hash = str(draft_hash or "").strip()
    if (
        validated_pending is None
        or not requested_revision
        or not requested_hash
        or _positive_int(validated_pending.get("draft_revision")) != requested_revision
        or str(validated_pending.get("draft_hash") or "").strip() != requested_hash
    ):
        return None
    canonical_state_revision = _validated_pending_canonical_state_revision_for_atomic_update(
        validated_pending
    )
    if _pending_requires_canonical_state_provenance(validated_pending) and not canonical_state_revision:
        return None

    now = datetime.now(timezone.utc)
    claim_token = secrets.token_urlsafe(24)
    claim_where = (
        NegotiationTask.task_id == task_id,
        NegotiationTask.telegram_user_id == telegram_user_id,
        NegotiationTask.pending_draft_revision == requested_revision,
        NegotiationTask.pending_draft_hash == requested_hash,
        NegotiationTask.pending_draft_sent_at.is_(None),
        NegotiationTask.pending_approval_token_hash == _token_hash(approval_token),
        NegotiationTask.pending_approval_revision == int(draft_revision),
        NegotiationTask.pending_approval_expires_at.is_not(None),
        NegotiationTask.pending_approval_expires_at >= now,
        NegotiationTask.pending_approval_consumed_at.is_(None),
        NegotiationTask.pending_send_claim_token.is_(None),
    )
    if canonical_state_revision:
        claim_where += (
            NegotiationTask.negotiation_memory_json["revision"].as_integer()
            == canonical_state_revision,
        )
    result = await session.execute(
        update(NegotiationTask)
        .where(*claim_where)
        .values(
            pending_send_claim_token=claim_token,
            pending_send_claimed_at=now,
            pending_send_claim_status="claimed",
        )
        # The row was loaded above to validate canonical provenance.  SQLite
        # returns naive timestamps for that identity-map object, so SQLAlchemy
        # cannot safely evaluate the aware expiry predicate in Python.
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:
        return None
    await session.flush()
    return Pending1688SendClaim(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        draft_revision=requested_revision,
        draft_hash=requested_hash,
        claim_token=claim_token,
    )


async def mark_pending_1688_send_reconciliation_required(
    *,
    task_id: int,
    telegram_user_id: int,
    claim_token: str,
    session: AsyncSession | None = None,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            marked = await _mark_pending_1688_send_reconciliation_required(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                claim_token=claim_token,
            )
            await local_session.commit()
            return marked
    return await _mark_pending_1688_send_reconciliation_required(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        claim_token=claim_token,
    )


async def release_pending_1688_send_claim(
    *,
    task_id: int,
    telegram_user_id: int,
    claim_token: str,
    session: AsyncSession | None = None,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            released = await _release_pending_1688_send_claim(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                claim_token=claim_token,
            )
            await local_session.commit()
            return released
    return await _release_pending_1688_send_claim(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        claim_token=claim_token,
    )


async def _release_pending_1688_send_claim(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    claim_token: str,
) -> bool:
    result = await session.execute(
        update(NegotiationTask)
        .where(
            NegotiationTask.task_id == task_id,
            NegotiationTask.telegram_user_id == telegram_user_id,
            NegotiationTask.pending_send_claim_token == claim_token,
            NegotiationTask.pending_send_claim_status == "claimed",
            NegotiationTask.pending_draft_sent_at.is_(None),
        )
        .values(
            pending_send_claim_token=None,
            pending_send_claimed_at=None,
            pending_send_claim_status="retryable",
        )
    )
    await session.flush()
    return bool(result.rowcount)


async def list_unresolved_pending_1688_send_claims(
    *,
    telegram_user_id: int | None = None,
    limit: int = 100,
    session: AsyncSession | None = None,
) -> list[Pending1688ReconciliationItem]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_unresolved_pending_1688_send_claims(
                local_session,
                telegram_user_id=telegram_user_id,
                limit=limit,
            )
    return await _list_unresolved_pending_1688_send_claims(
        session,
        telegram_user_id=telegram_user_id,
        limit=limit,
    )


async def _list_unresolved_pending_1688_send_claims(
    session: AsyncSession,
    *,
    telegram_user_id: int | None,
    limit: int,
) -> list[Pending1688ReconciliationItem]:
    statement = (
        select(NegotiationTask)
        .where(
            NegotiationTask.pending_draft_sent_at.is_(None),
            NegotiationTask.pending_send_claim_token.is_not(None),
            NegotiationTask.pending_send_claim_status.in_(("claimed", "reconciliation_required")),
        )
        .order_by(NegotiationTask.pending_send_claimed_at.asc(), NegotiationTask.task_id.asc())
        .limit(max(1, min(int(limit), 500)))
    )
    if telegram_user_id is not None:
        statement = statement.where(NegotiationTask.telegram_user_id == int(telegram_user_id))
    tasks = (await session.execute(statement)).scalars().all()
    return [
        Pending1688ReconciliationItem(
            task_id=int(task.task_id),
            telegram_user_id=int(task.telegram_user_id),
            draft_revision=int(task.pending_draft_revision or 0),
            claim_status=str(task.pending_send_claim_status or "claimed"),
            claimed_at=task.pending_send_claimed_at,
        )
        for task in tasks
    ]


async def _mark_pending_1688_send_reconciliation_required(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    claim_token: str,
) -> bool:
    result = await session.execute(
        update(NegotiationTask)
        .where(
            NegotiationTask.task_id == task_id,
            NegotiationTask.telegram_user_id == telegram_user_id,
            NegotiationTask.pending_send_claim_token == claim_token,
            NegotiationTask.pending_draft_sent_at.is_(None),
        )
        .values(pending_send_claim_status="reconciliation_required")
    )
    await session.flush()
    return bool(result.rowcount)


async def mark_pending_1688_reply_sent(
    *,
    task_id: int,
    telegram_user_id: int,
    outgoing_message_hash: str,
    outgoing_message_text: str,
    claim_token: str,
    supplier_chat_url: str | None = None,
    sent_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> dict[str, Any] | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            payload = await _mark_pending_1688_reply_sent(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                outgoing_message_hash=outgoing_message_hash,
                outgoing_message_text=outgoing_message_text,
                claim_token=claim_token,
                supplier_chat_url=supplier_chat_url,
                sent_at=sent_at,
            )
            await local_session.commit()
            return payload

    return await _mark_pending_1688_reply_sent(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        outgoing_message_hash=outgoing_message_hash,
        outgoing_message_text=outgoing_message_text,
        claim_token=claim_token,
        supplier_chat_url=supplier_chat_url,
        sent_at=sent_at,
    )


async def _mark_pending_1688_reply_sent(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    outgoing_message_hash: str,
    outgoing_message_text: str,
    claim_token: str,
    supplier_chat_url: str | None,
    sent_at: datetime | None,
) -> dict[str, Any] | None:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return None
    if int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None
    if str(getattr(task, "pending_send_claim_token", None) or "") != str(claim_token or ""):
        return None

    pending = _coerce_json_object(task.pending_suggested_reply_json)
    if not pending or pending.get("sent") is True:
        return None
    suggested_reply_text = str(pending.get("suggested_reply_text") or "")
    if not suggested_reply_text:
        return None

    now = sent_at or datetime.now(timezone.utc)
    sent_at_text = now.isoformat()
    normalized_outgoing_text = str(
        suggested_reply_text if outgoing_message_text is None else outgoing_message_text
    )
    normalized_outgoing_hash = str(outgoing_message_hash or "").strip()
    supplier_context_hash = str(pending.get("supplier_message_hash") or pending.get("context_hash") or "").strip()

    payload = dict(pending)
    payload.update(
        {
            "sent": True,
            "sent_at": sent_at_text,
            "outgoing_message_hash": normalized_outgoing_hash,
            "outgoing_message_text": normalized_outgoing_text,
            "updated_at": sent_at_text,
        }
    )
    task.pending_suggested_reply_json = payload
    task.pending_draft_sent_at = now
    task.pending_approval_consumed_at = now
    task.pending_send_claim_token = None
    task.pending_send_claimed_at = None
    task.pending_send_claim_status = "sent"
    if supplier_chat_url:
        task.supplier_chat_url = str(supplier_chat_url).strip()
    if str(pending.get("draft_kind") or "") == "initial_contact":
        task.status = NegotiationTaskStatus.SENT.value
    if normalized_outgoing_text:
        task.sent_message_zh = normalized_outgoing_text

    supplier_messages = pending.get("supplier_messages")
    if isinstance(supplier_messages, list):
        task.last_supplier_messages_json = [dict(item) for item in supplier_messages if isinstance(item, dict)]

    check_context = _coerce_json_object(task.last_check_result_json)
    if supplier_context_hash:
        check_context["last_seen_supplier_message_hash"] = supplier_context_hash
        check_context.setdefault("newest_incoming_hash", supplier_context_hash)
    check_context.update(
        {
            "last_approved_reply_sent_at": sent_at_text,
            "last_outgoing_message_at": sent_at_text,
            "last_outgoing_message_hash": normalized_outgoing_hash,
            "last_outgoing_message_text": normalized_outgoing_text,
            "waiting_for_supplier_reply_after_outgoing_hash": normalized_outgoing_hash,
            "pending_suggested_reply_sent": True,
        }
    )
    task.last_check_result_json = check_context
    task.last_check_at = now
    await session.flush()
    logger.info("[NEGOTIATION_TASK] marked_pending_1688_reply_sent task_id=%s", task.task_id)
    return payload


async def save_negotiation_message(
    *,
    task_id: int,
    telegram_user_id: int,
    direction: str,
    message_type: str,
    message_zh: str | None = None,
    message_ru: str | None = None,
    instruction: str | None = None,
    instruction_normalized: str | None = None,
    idempotency_key: str | None = None,
    context_hash: str | None = None,
    check_context_at: datetime | None = None,
    status: str,
    sent_at: datetime | None = None,
    metadata: Any = None,
    session: AsyncSession | None = None,
) -> NegotiationMessage:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            row = await _save_negotiation_message(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                direction=direction,
                message_type=message_type,
                message_zh=message_zh,
                message_ru=message_ru,
                instruction=instruction,
                instruction_normalized=instruction_normalized,
                idempotency_key=idempotency_key,
                context_hash=context_hash,
                check_context_at=check_context_at,
                status=status,
                sent_at=sent_at,
                metadata=metadata,
            )
            await local_session.commit()
            return row

    return await _save_negotiation_message(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        direction=direction,
        message_type=message_type,
        message_zh=message_zh,
        message_ru=message_ru,
        instruction=instruction,
        instruction_normalized=instruction_normalized,
        idempotency_key=idempotency_key,
        context_hash=context_hash,
        check_context_at=check_context_at,
        status=status,
        sent_at=sent_at,
        metadata=metadata,
    )


async def _save_negotiation_message(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    direction: str,
    message_type: str,
    message_zh: str | None,
    message_ru: str | None,
    instruction: str | None,
    instruction_normalized: str | None,
    idempotency_key: str | None,
    context_hash: str | None,
    check_context_at: datetime | None,
    status: str,
    sent_at: datetime | None,
    metadata: Any,
) -> NegotiationMessage:
    row = NegotiationMessage(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        direction=direction,
        message_type=message_type,
        message_zh=message_zh,
        message_ru=message_ru,
        instruction=instruction,
        instruction_normalized=instruction_normalized,
        idempotency_key=idempotency_key,
        context_hash=context_hash,
        check_context_at=check_context_at,
        status=status,
        sent_at=sent_at,
        metadata_json=metadata_to_json(metadata),
    )
    session.add(row)
    await session.flush()
    logger.info("[NEGOTIATION_MESSAGE] saved id=%s task_id=%s status=%s", row.id, task_id, status)
    return row


async def list_negotiation_messages_for_task(
    *,
    task_id: int,
    telegram_user_id: int | None = None,
    direction: str | None = None,
    message_type: str | None = None,
    limit: int = 50,
    session: AsyncSession | None = None,
) -> list[NegotiationMessage]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_negotiation_messages_for_task(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                direction=direction,
                message_type=message_type,
                limit=limit,
            )

    return await _list_negotiation_messages_for_task(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        direction=direction,
        message_type=message_type,
        limit=limit,
    )


async def _list_negotiation_messages_for_task(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int | None,
    direction: str | None,
    message_type: str | None,
    limit: int,
) -> list[NegotiationMessage]:
    query = select(NegotiationMessage).where(NegotiationMessage.task_id == task_id)
    if telegram_user_id is not None:
        query = query.where(NegotiationMessage.telegram_user_id == telegram_user_id)
    if direction:
        query = query.where(NegotiationMessage.direction == direction)
    if message_type:
        query = query.where(NegotiationMessage.message_type == message_type)

    query = query.order_by(desc(NegotiationMessage.created_at), desc(NegotiationMessage.id)).limit(max(1, limit))
    result = await session.execute(query)
    return list(result.scalars().all())


async def sent_followup_message_exists(
    *,
    task_id: int,
    telegram_user_id: int,
    message_zh: str | None = None,
    idempotency_key: str | None = None,
    context_hash: str | None = None,
    check_context_at: datetime | None = None,
    has_check_context: bool = True,
    session: AsyncSession | None = None,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _sent_followup_message_exists(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                message_zh=message_zh,
                idempotency_key=idempotency_key,
                context_hash=context_hash,
                check_context_at=check_context_at,
                has_check_context=has_check_context,
            )

    return await _sent_followup_message_exists(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        message_zh=message_zh,
        idempotency_key=idempotency_key,
        context_hash=context_hash,
        check_context_at=check_context_at,
        has_check_context=has_check_context,
    )


async def _sent_followup_message_exists(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    message_zh: str | None,
    idempotency_key: str | None,
    context_hash: str | None,
    check_context_at: datetime | None,
    has_check_context: bool,
) -> bool:
    base_conditions = [
        NegotiationMessage.task_id == task_id,
        NegotiationMessage.telegram_user_id == telegram_user_id,
        NegotiationMessage.direction == "outgoing",
        NegotiationMessage.message_type == "follow_up",
        NegotiationMessage.status == "sent",
    ]
    duplicate_conditions = []
    if idempotency_key:
        duplicate_conditions.append(NegotiationMessage.idempotency_key == idempotency_key)
    if context_hash:
        duplicate_conditions.append(NegotiationMessage.context_hash == context_hash)
    if has_check_context and check_context_at is not None:
        duplicate_conditions.append(NegotiationMessage.check_context_at == check_context_at)
        duplicate_conditions.append(NegotiationMessage.sent_at >= check_context_at)
    if message_zh:
        duplicate_conditions.append(NegotiationMessage.message_zh == message_zh)

    conditions = list(base_conditions)
    if has_check_context and duplicate_conditions:
        conditions.append(or_(*duplicate_conditions))

    result = await session.execute(
        select(func.count(NegotiationMessage.id)).where(
            *conditions,
        )
    )
    return bool(result.scalar_one() or 0)


async def list_negotiation_tasks_for_user(
    *,
    telegram_id: int,
    status_filter: NegotiationTaskStatus | str | None = None,
    limit: int = 10,
    session: AsyncSession | None = None,
) -> list[NegotiationTask]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_negotiation_tasks_for_user(
                local_session,
                telegram_id=telegram_id,
                status_filter=status_filter,
                limit=limit,
            )

    return await _list_negotiation_tasks_for_user(
        session,
        telegram_id=telegram_id,
        status_filter=status_filter,
        limit=limit,
    )


async def _list_negotiation_tasks_for_user(
    session: AsyncSession,
    *,
    telegram_id: int,
    status_filter: NegotiationTaskStatus | str | None,
    limit: int,
) -> list[NegotiationTask]:
    query = select(NegotiationTask).where(NegotiationTask.telegram_user_id == telegram_id)
    if status_filter:
        query = query.where(NegotiationTask.status.in_(_negotiation_status_filter_values(status_filter)))

    query = query.order_by(desc(NegotiationTask.updated_at), desc(NegotiationTask.task_id)).limit(max(1, limit))
    result = await session.execute(query)
    return list(result.scalars().all())


async def set_1688_auto_mode(
    *,
    task_id: int,
    telegram_user_id: int,
    enabled: bool,
    session: AsyncSession | None = None,
) -> NegotiationTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            task = await _set_1688_auto_mode(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                enabled=enabled,
            )
            await local_session.commit()
            return task

    return await _set_1688_auto_mode(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        enabled=enabled,
    )


async def _set_1688_auto_mode(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    enabled: bool,
) -> NegotiationTask | None:
    task = await session.get(NegotiationTask, task_id)
    if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None

    task.auto_1688_enabled = False
    if enabled:
        task.auto_1688_paused_reason = "automatic_sending_disabled"
        task.auto_1688_paused_at = datetime.now(timezone.utc)
        task.last_negotiation_status = "approval_required"
    await session.flush()
    logger.info(
        "[NEGOTIATION_TASK] auto_1688_mode task_id=%s telegram_user_id=%s enabled=%s",
        task.task_id,
        telegram_user_id,
        str(bool(enabled)).lower(),
    )
    return task


async def set_1688_auto_pause(
    *,
    task_id: int,
    telegram_user_id: int,
    reason: str,
    negotiation_status: str,
    paused_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> NegotiationTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            task = await _set_1688_auto_pause(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                reason=reason,
                negotiation_status=negotiation_status,
                paused_at=paused_at,
            )
            await local_session.commit()
            return task

    return await _set_1688_auto_pause(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        reason=reason,
        negotiation_status=negotiation_status,
        paused_at=paused_at,
    )


async def _set_1688_auto_pause(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    reason: str,
    negotiation_status: str,
    paused_at: datetime | None,
) -> NegotiationTask | None:
    task = await session.get(NegotiationTask, task_id)
    if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None

    task.auto_1688_paused_reason = str(reason or "").strip() or "auto_pause"
    task.auto_1688_paused_at = paused_at or datetime.now(timezone.utc)
    task.last_negotiation_status = str(negotiation_status or "").strip() or None
    await session.flush()
    logger.info(
        "[NEGOTIATION_TASK] auto_1688_paused task_id=%s telegram_user_id=%s reason=%s status=%s",
        task.task_id,
        telegram_user_id,
        task.auto_1688_paused_reason,
        task.last_negotiation_status,
    )
    return task


async def list_auto_1688_tasks_for_user(
    *,
    telegram_user_id: int,
    limit: int = 100,
    session: AsyncSession | None = None,
) -> list[NegotiationTask]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_auto_1688_tasks_for_user(
                local_session,
                telegram_user_id=telegram_user_id,
                limit=limit,
            )

    return await _list_auto_1688_tasks_for_user(
        session,
        telegram_user_id=telegram_user_id,
        limit=limit,
    )


async def _list_auto_1688_tasks_for_user(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    limit: int,
) -> list[NegotiationTask]:
    query = (
        select(NegotiationTask)
        .where(
            NegotiationTask.telegram_user_id == telegram_user_id,
            NegotiationTask.auto_1688_enabled.is_(True),
        )
        .order_by(desc(NegotiationTask.updated_at), desc(NegotiationTask.task_id))
        .limit(max(1, limit))
    )
    result = await session.execute(query)
    return list(result.scalars().all())


def get_max_active_1688_watch_per_user() -> int:
    return _read_max_active_1688_watch_per_user()


async def count_active_1688_watches_for_user(
    *,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> int:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _count_active_1688_watches_for_user(
                local_session,
                telegram_user_id=telegram_user_id,
            )

    return await _count_active_1688_watches_for_user(
        session,
        telegram_user_id=telegram_user_id,
    )


async def _count_active_1688_watches_for_user(
    session: AsyncSession,
    *,
    telegram_user_id: int,
) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(Watch1688ReplyTask)
        .where(
            Watch1688ReplyTask.telegram_user_id == telegram_user_id,
            Watch1688ReplyTask.enabled.is_(True),
        )
    )
    return int(result.scalar_one() or 0)


async def can_enable_1688_watch(
    *,
    telegram_user_id: int,
    task_id: int | None = None,
    max_allowed: int | None = None,
    session: AsyncSession | None = None,
) -> Watch1688LimitDecision:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _can_enable_1688_watch(
                local_session,
                telegram_user_id=telegram_user_id,
                task_id=task_id,
                max_allowed=max_allowed,
            )

    return await _can_enable_1688_watch(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
        max_allowed=max_allowed,
    )


async def _can_enable_1688_watch(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    task_id: int | None,
    max_allowed: int | None,
) -> Watch1688LimitDecision:
    raw_limit = get_max_active_1688_watch_per_user() if max_allowed is None else max_allowed
    limit = max(1, int(raw_limit))
    active_count = await _count_active_1688_watches_for_user(
        session,
        telegram_user_id=telegram_user_id,
    )
    if task_id is not None:
        task = await session.get(NegotiationTask, task_id)
        if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
            return Watch1688LimitDecision(
                allowed=True,
                active_count=active_count,
                max_allowed=limit,
                status=WATCH_1688_LIMIT_ALLOWED,
            )

    if active_count < limit:
        return Watch1688LimitDecision(
            allowed=True,
            active_count=active_count,
            max_allowed=limit,
            status=WATCH_1688_LIMIT_ALLOWED,
        )

    if task_id is not None and await _active_1688_watch_exists_for_user_task(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
    ):
        return Watch1688LimitDecision(
            allowed=True,
            active_count=active_count,
            max_allowed=limit,
            status=WATCH_1688_LIMIT_ALREADY_WATCHED,
        )

    return Watch1688LimitDecision(
        allowed=False,
        active_count=active_count,
        max_allowed=limit,
        status=WATCH_1688_LIMIT_REACHED,
    )


async def _active_1688_watch_exists_for_user_task(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    task_id: int,
) -> bool:
    result = await session.execute(
        select(Watch1688ReplyTask.id).where(
            Watch1688ReplyTask.telegram_user_id == telegram_user_id,
            Watch1688ReplyTask.task_id == task_id,
            Watch1688ReplyTask.enabled.is_(True),
        )
    )
    return result.scalar_one_or_none() is not None


async def enable_1688_reply_watch(
    *,
    task_id: int,
    telegram_user_id: int,
    notify_empty_every: int | None = None,
    session: AsyncSession | None = None,
) -> Watch1688ReplyTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            watch = await _enable_1688_reply_watch(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
                notify_empty_every=notify_empty_every,
            )
            await local_session.commit()
            return watch

    return await _enable_1688_reply_watch(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        notify_empty_every=notify_empty_every,
    )


async def _enable_1688_reply_watch(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
    notify_empty_every: int | None,
) -> Watch1688ReplyTask | None:
    task = await session.get(NegotiationTask, task_id)
    if task is None or int(task.telegram_user_id or 0) != int(telegram_user_id):
        return None

    decision = await _can_enable_1688_watch(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
        max_allowed=None,
    )
    if not decision.allowed:
        raise Watch1688LimitReachedError(decision)

    notify_empty_every = _normalize_notify_empty_every(notify_empty_every)
    result = await session.execute(
        select(Watch1688ReplyTask).where(
            Watch1688ReplyTask.telegram_user_id == telegram_user_id,
            Watch1688ReplyTask.task_id == task_id,
        )
    )
    watch = result.scalar_one_or_none()
    if watch is None:
        watch = Watch1688ReplyTask(
            telegram_user_id=telegram_user_id,
            task_id=task_id,
            enabled=True,
            notify_empty_every=notify_empty_every,
            consecutive_empty_checks=0,
        )
        session.add(watch)
    else:
        watch.enabled = True
        watch.notify_empty_every = notify_empty_every
        watch.consecutive_empty_checks = 0
        watch.last_error_key = None
        watch.last_error_notified_at = None
    await session.flush()
    watch.task = task
    return watch


async def disable_1688_reply_watch(
    *,
    task_id: int,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> bool:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            disabled = await _disable_1688_reply_watch(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )
            await local_session.commit()
            return disabled

    return await _disable_1688_reply_watch(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )


async def _disable_1688_reply_watch(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
) -> bool:
    result = await session.execute(
        select(Watch1688ReplyTask).where(
            Watch1688ReplyTask.telegram_user_id == telegram_user_id,
            Watch1688ReplyTask.task_id == task_id,
            Watch1688ReplyTask.enabled.is_(True),
        )
    )
    watch = result.scalar_one_or_none()
    if watch is None:
        return False

    watch.enabled = False
    await session.flush()
    return True


async def get_1688_reply_watch(
    *,
    task_id: int,
    telegram_user_id: int,
    session: AsyncSession | None = None,
) -> Watch1688ReplyTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _get_1688_reply_watch(
                local_session,
                task_id=task_id,
                telegram_user_id=telegram_user_id,
            )

    return await _get_1688_reply_watch(
        session,
        task_id=task_id,
        telegram_user_id=telegram_user_id,
    )


async def _get_1688_reply_watch(
    session: AsyncSession,
    *,
    task_id: int,
    telegram_user_id: int,
) -> Watch1688ReplyTask | None:
    result = await session.execute(
        select(Watch1688ReplyTask)
        .where(
            Watch1688ReplyTask.telegram_user_id == telegram_user_id,
            Watch1688ReplyTask.task_id == task_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def list_active_1688_reply_watches(
    *,
    telegram_user_id: int | None = None,
    limit: int = 100,
    session: AsyncSession | None = None,
) -> list[Watch1688ReplyTask]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_active_1688_reply_watches(
                local_session,
                telegram_user_id=telegram_user_id,
                limit=limit,
            )

    return await _list_active_1688_reply_watches(
        session,
        telegram_user_id=telegram_user_id,
        limit=limit,
    )


async def _list_active_1688_reply_watches(
    session: AsyncSession,
    *,
    telegram_user_id: int | None,
    limit: int,
) -> list[Watch1688ReplyTask]:
    query = (
        select(Watch1688ReplyTask)
        .options(selectinload(Watch1688ReplyTask.task))
        .where(Watch1688ReplyTask.enabled.is_(True))
    )
    if telegram_user_id is not None:
        query = query.where(Watch1688ReplyTask.telegram_user_id == telegram_user_id)

    query = query.order_by(desc(Watch1688ReplyTask.updated_at), desc(Watch1688ReplyTask.id)).limit(max(1, limit))
    result = await session.execute(query)
    return list(result.scalars().all())


async def mark_1688_reply_watch_checked(
    *,
    watch_id: int,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _mark_1688_reply_watch_checked(local_session, watch_id=watch_id)
            await local_session.commit()
            return

    await _mark_1688_reply_watch_checked(session, watch_id=watch_id)


async def _mark_1688_reply_watch_checked(session: AsyncSession, *, watch_id: int) -> None:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return
    watch.last_checked_at = datetime.now(timezone.utc)
    await session.flush()


async def mark_1688_reply_watch_notified(
    *,
    watch_id: int,
    supplier_message_hash: str,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _mark_1688_reply_watch_notified(
                local_session,
                watch_id=watch_id,
                supplier_message_hash=supplier_message_hash,
            )
            await local_session.commit()
            return

    await _mark_1688_reply_watch_notified(
        session,
        watch_id=watch_id,
        supplier_message_hash=supplier_message_hash,
    )


async def _mark_1688_reply_watch_notified(
    session: AsyncSession,
    *,
    watch_id: int,
    supplier_message_hash: str,
) -> None:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return

    now = datetime.now(timezone.utc)
    watch.last_notified_supplier_message_hash = supplier_message_hash
    watch.last_error_key = None
    watch.last_error_notified_at = None
    watch.consecutive_empty_checks = 0
    watch.last_checked_at = now
    await session.flush()


async def mark_1688_reply_watch_empty_check(
    *,
    watch_id: int,
    session: AsyncSession | None = None,
) -> int:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            empty_count = await _mark_1688_reply_watch_empty_check(local_session, watch_id=watch_id)
            await local_session.commit()
            return empty_count

    return await _mark_1688_reply_watch_empty_check(session, watch_id=watch_id)


async def _mark_1688_reply_watch_empty_check(session: AsyncSession, *, watch_id: int) -> int:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return 0

    now = datetime.now(timezone.utc)
    current_count = max(0, int(watch.consecutive_empty_checks or 0))
    watch.consecutive_empty_checks = current_count + 1
    watch.last_error_key = None
    watch.last_error_notified_at = None
    watch.last_checked_at = now
    await session.flush()
    return int(watch.consecutive_empty_checks or 0)


async def reset_1688_reply_watch_empty_count(
    *,
    watch_id: int,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _reset_1688_reply_watch_empty_count(local_session, watch_id=watch_id)
            await local_session.commit()
            return

    await _reset_1688_reply_watch_empty_count(session, watch_id=watch_id)


async def _reset_1688_reply_watch_empty_count(session: AsyncSession, *, watch_id: int) -> None:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return

    now = datetime.now(timezone.utc)
    watch.consecutive_empty_checks = 0
    watch.last_error_key = None
    watch.last_error_notified_at = None
    watch.last_checked_at = now
    await session.flush()


async def queue_1688_pending_notification(
    *,
    telegram_user_id: int,
    task_id: int,
    notification_hash: str | None,
    notification_text: str,
    notification_metadata_json: str | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Persist one quiet-hours notification event (burnin-hf4).

    Returns False when an identical event is already queued for the same
    (user, task, hash), so night re-detections can never duplicate a digest
    block.  Events with an empty hash are always queued.
    """

    if session is None:
        async with AsyncSessionLocal() as local_session:
            queued = await _queue_1688_pending_notification(
                local_session,
                telegram_user_id=telegram_user_id,
                task_id=task_id,
                notification_hash=notification_hash,
                notification_text=notification_text,
                notification_metadata_json=notification_metadata_json,
            )
            await local_session.commit()
            return queued

    return await _queue_1688_pending_notification(
        session,
        telegram_user_id=telegram_user_id,
        task_id=task_id,
        notification_hash=notification_hash,
        notification_text=notification_text,
        notification_metadata_json=notification_metadata_json,
    )


async def _queue_1688_pending_notification(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    task_id: int,
    notification_hash: str | None,
    notification_text: str,
    notification_metadata_json: str | None,
) -> bool:
    hash_value = (notification_hash or "").strip()
    if hash_value:
        existing = await session.execute(
            select(Watch1688PendingNotification.id).where(
                Watch1688PendingNotification.telegram_user_id == telegram_user_id,
                Watch1688PendingNotification.task_id == task_id,
                Watch1688PendingNotification.notification_hash == hash_value,
            )
        )
        if existing.scalar_one_or_none() is not None:
            return False

    session.add(
        Watch1688PendingNotification(
            telegram_user_id=telegram_user_id,
            task_id=task_id,
            notification_hash=hash_value or None,
            notification_text=notification_text,
            notification_metadata_json=notification_metadata_json,
        )
    )
    await session.flush()
    return True


async def list_1688_pending_notifications(
    *,
    telegram_user_id: int | None = None,
    limit: int = 1000,
    session: AsyncSession | None = None,
) -> list[Watch1688PendingNotification]:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _list_1688_pending_notifications(
                local_session,
                telegram_user_id=telegram_user_id,
                limit=limit,
            )

    return await _list_1688_pending_notifications(
        session,
        telegram_user_id=telegram_user_id,
        limit=limit,
    )


async def _list_1688_pending_notifications(
    session: AsyncSession,
    *,
    telegram_user_id: int | None,
    limit: int,
) -> list[Watch1688PendingNotification]:
    query = select(Watch1688PendingNotification)
    if telegram_user_id is not None:
        query = query.where(Watch1688PendingNotification.telegram_user_id == telegram_user_id)
    query = query.order_by(Watch1688PendingNotification.id.asc()).limit(max(1, limit))
    result = await session.execute(query)
    return list(result.scalars().all())


async def delete_1688_pending_notifications(
    *,
    ids: Sequence[int],
    session: AsyncSession | None = None,
) -> int:
    if not ids:
        return 0
    if session is None:
        async with AsyncSessionLocal() as local_session:
            deleted = await _delete_1688_pending_notifications(local_session, ids=ids)
            await local_session.commit()
            return deleted

    return await _delete_1688_pending_notifications(session, ids=ids)


async def _delete_1688_pending_notifications(session: AsyncSession, *, ids: Sequence[int]) -> int:
    result = await session.execute(
        delete(Watch1688PendingNotification).where(Watch1688PendingNotification.id.in_(list(ids)))
    )
    await session.flush()
    return int(result.rowcount or 0)


async def mark_1688_reply_watch_error(
    *,
    watch_id: int,
    error_key: str,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _mark_1688_reply_watch_error(local_session, watch_id=watch_id, error_key=error_key)
            await local_session.commit()
            return

    await _mark_1688_reply_watch_error(session, watch_id=watch_id, error_key=error_key)


async def _mark_1688_reply_watch_error(session: AsyncSession, *, watch_id: int, error_key: str) -> None:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return

    now = datetime.now(timezone.utc)
    watch.last_error_key = error_key
    watch.last_error_notified_at = now
    watch.last_checked_at = now
    await session.flush()


async def clear_1688_reply_watch_error(
    *,
    watch_id: int,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _clear_1688_reply_watch_error(local_session, watch_id=watch_id)
            await local_session.commit()
            return

    await _clear_1688_reply_watch_error(session, watch_id=watch_id)


async def _clear_1688_reply_watch_error(session: AsyncSession, *, watch_id: int) -> None:
    watch = await session.get(Watch1688ReplyTask, watch_id)
    if watch is None:
        return

    watch.last_error_key = None
    watch.last_error_notified_at = None
    watch.last_checked_at = datetime.now(timezone.utc)
    await session.flush()


def _negotiation_status_filter_values(status_filter: NegotiationTaskStatus | str) -> list[str]:
    canonical = _negotiation_task_status_value(status_filter)
    values = {
        canonical,
        canonical.upper(),
    }
    if canonical == NegotiationTaskStatus.SENT.value:
        values.update({"SENT", "PERFECT_MATCH", NegotiationTaskStatus.PERFECT_MATCH.value})
    return list(values)


def _normalize_notify_empty_every(value: int | None) -> int | None:
    if value is None:
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return None
    return normalized if normalized > 0 else None


async def find_sent_negotiation_task_for_product(
    *,
    telegram_id: int,
    product_url: str,
    offer_id: str | None = None,
    session: AsyncSession | None = None,
) -> NegotiationTask | None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            return await _find_sent_negotiation_task_for_product(
                local_session,
                telegram_id=telegram_id,
                product_url=product_url,
                offer_id=offer_id,
            )

    return await _find_sent_negotiation_task_for_product(
        session,
        telegram_id=telegram_id,
        product_url=product_url,
        offer_id=offer_id,
    )


async def _find_sent_negotiation_task_for_product(
    session: AsyncSession,
    *,
    telegram_id: int,
    product_url: str,
    offer_id: str | None,
) -> NegotiationTask | None:
    result = await session.execute(
        select(NegotiationTask)
        .where(
            NegotiationTask.telegram_user_id == telegram_id,
            NegotiationTask.status.in_(
                [
                    NegotiationTaskStatus.SENT.value,
                    "SENT",
                    NegotiationTaskStatus.PERFECT_MATCH.value,
                    "PERFECT_MATCH",
                ]
            ),
            NegotiationTask.sent_message_zh.is_not(None),
        )
        .order_by(desc(NegotiationTask.created_at))
        .limit(100)
    )
    normalized_product_url = _normalize_duplicate_url(product_url)
    for task in result.scalars().all():
        task_urls = (task.product_url, task.supplier_url)
        if any(_normalize_duplicate_url(url) == normalized_product_url for url in task_urls if url):
            return task
        if offer_id and any(_extract_offer_id_from_url(url) == offer_id for url in task_urls if url):
            return task

    return None


async def update_negotiation_task_status(
    *,
    task_id: int,
    status: NegotiationTaskStatus | str,
    session: AsyncSession | None = None,
) -> None:
    await update_negotiation_task(task_id=task_id, status=status, session=session)


async def update_negotiation_task(
    *,
    task_id: int,
    status: NegotiationTaskStatus | str | None = None,
    product_url: str | None = None,
    supplier_chat_url: str | None | object = _UNSET,
    sent_message_ru: str | None = None,
    sent_message_zh: str | None = None,
    last_error: str | None | object = _UNSET,
    session: AsyncSession | None = None,
) -> None:
    if session is None:
        async with AsyncSessionLocal() as local_session:
            await _update_negotiation_task(
                local_session,
                task_id=task_id,
                status=status,
                product_url=product_url,
                supplier_chat_url=supplier_chat_url,
                sent_message_ru=sent_message_ru,
                sent_message_zh=sent_message_zh,
                last_error=last_error,
            )
            await local_session.commit()
            return

    await _update_negotiation_task(
        session,
        task_id=task_id,
        status=status,
        product_url=product_url,
        supplier_chat_url=supplier_chat_url,
        sent_message_ru=sent_message_ru,
        sent_message_zh=sent_message_zh,
        last_error=last_error,
    )


async def _update_negotiation_task(
    session: AsyncSession,
    *,
    task_id: int,
    status: NegotiationTaskStatus | str | None,
    product_url: str | None,
    supplier_chat_url: str | None | object,
    sent_message_ru: str | None,
    sent_message_zh: str | None,
    last_error: str | None | object,
) -> None:
    task = await session.get(NegotiationTask, task_id)
    if not task:
        return

    if status is not None:
        task.status = _negotiation_task_status_value(status)
    if product_url is not None:
        task.product_url = product_url
        task.supplier_url = product_url
    if supplier_chat_url is not _UNSET:
        task.supplier_chat_url = supplier_chat_url  # type: ignore[assignment]
    if sent_message_ru is not None:
        task.sent_message_ru = sent_message_ru
        task.conditions = sent_message_ru
    if sent_message_zh is not None:
        task.sent_message_zh = sent_message_zh
    if last_error is not _UNSET:
        task.last_error = last_error  # type: ignore[assignment]
    await session.flush()
    logger.info("[NEGOTIATION_TASK] updated task_id=%s status=%s", task.task_id, task.status)
    logger.info(
        "[NEGOTIATION_TASK] supplier_chat_url_saved=%s",
        str(bool(task.supplier_chat_url)).lower(),
    )


def _negotiation_task_status_value(status: NegotiationTaskStatus | str) -> str:
    if isinstance(status, NegotiationTaskStatus):
        return _CANONICAL_NEGOTIATION_STATUS_VALUES.get(status.value, status.value)

    normalized = str(status).strip()
    return _CANONICAL_NEGOTIATION_STATUS_VALUES.get(normalized, normalized)


def _normalize_duplicate_url(raw_url: str | None) -> str:
    url = (raw_url or "").strip().rstrip(").,]")
    offer_id = _extract_offer_id_from_url(url)
    if offer_id:
        return f"1688_offer:{offer_id}"
    return url.lower()


def _extract_offer_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None

    parsed = urlparse(raw_url)
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        return path_match.group(1)

    params = parse_qs(parsed.query)
    for key in ("offerId", "offer_id", "itemId", "item_id"):
        values = params.get(key)
        if values and values[0].isdigit():
            return values[0]

    return None


def _coerce_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(loaded) if isinstance(loaded, dict) else {}
    return {}


def _positive_int(value: object) -> int:
    try:
        normalized = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return normalized if normalized > 0 else 0


def _positive_json_int(value: object) -> int | None:
    """Accept only a persisted JSON integer; booleans and coercions fail closed."""

    return value if type(value) is int and value > 0 else None


def _pending_requires_canonical_state_provenance(payload: Mapping[str, Any]) -> bool:
    """Only explicit initial-contact drafts are outside the canonical reply contract."""

    return (str(payload.get("draft_kind") or "reply").strip() or "reply") != "initial_contact"


def _validated_pending_canonical_state_revision_for_atomic_update(
    payload: Mapping[str, Any],
) -> int | None:
    """Return the shared-validator-established revision used only to bind an UPDATE."""

    if not _pending_requires_canonical_state_provenance(payload):
        return None
    return _positive_json_int(payload.get("canonical_state_revision"))


def _pending_draft_hash(*, task_id: int, revision: int, text: str) -> str:
    del task_id, revision
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _normalize_telegram_user_id(value: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("telegram_user_id must be a positive integer") from exc
    if normalized <= 0:
        raise ValueError("telegram_user_id must be a positive integer")
    return normalized


def _user_1688_auth_status_value(status: User1688AuthStatus | str) -> str:
    normalized = str(getattr(status, "value", status) or "").strip()
    allowed = {item.value for item in User1688AuthStatus}
    if normalized not in allowed:
        raise ValueError(f"unsupported 1688 auth status: {normalized}")
    return normalized


def _user_1688_auth_session_status_value(status: User1688AuthSessionStatus | str) -> str:
    normalized = str(getattr(status, "value", status) or "").strip()
    allowed = {item.value for item in User1688AuthSessionStatus}
    if normalized not in allowed:
        raise ValueError(f"unsupported 1688 auth session status: {normalized}")
    return normalized


_ACTIVE_USER_1688_AUTH_SESSION_STATUSES = (
    User1688AuthSessionStatus.CREATED.value,
    User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
)


_CANONICAL_NEGOTIATION_STATUS_VALUES = {
    NegotiationTaskStatus.QUEUED.value: NegotiationTaskStatus.QUEUED.value,
    NegotiationTaskStatus.RUNNING.value: NegotiationTaskStatus.RUNNING.value,
    NegotiationTaskStatus.SENT.value: NegotiationTaskStatus.SENT.value,
    NegotiationTaskStatus.FAILED.value: NegotiationTaskStatus.FAILED.value,
    NegotiationTaskStatus.NEEDS_REVIEW.value: NegotiationTaskStatus.NEEDS_REVIEW.value,
    NegotiationTaskStatus.IN_PROGRESS.value: NegotiationTaskStatus.RUNNING.value,
    NegotiationTaskStatus.PERFECT_MATCH.value: NegotiationTaskStatus.SENT.value,
    "IN_PROGRESS": NegotiationTaskStatus.RUNNING.value,
    "RUNNING": NegotiationTaskStatus.RUNNING.value,
    "PERFECT_MATCH": NegotiationTaskStatus.SENT.value,
    "SENT": NegotiationTaskStatus.SENT.value,
    "FAILED": NegotiationTaskStatus.FAILED.value,
    "NEEDS_REVIEW": NegotiationTaskStatus.NEEDS_REVIEW.value,
    "QUEUED": NegotiationTaskStatus.QUEUED.value,
}
