from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any, Awaitable, Callable, Literal

from app.browser.profile_identity import BrowserProfileIdentity, resolve_browser_profile_identity
from app.browser.uc_profile_session import ProductionUcProfileSessionFactory, UcProfileSession
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.interactive_display_lease import acquire_interactive_1688_display_lease
from app.services.production_1688_auth_service import (
    ProductionAuthVerificationResult,
    UcProductionAuthVerifier,
    classify_production_auth_evidence,
    inspect_uc_auth_evidence,
)


logger = logging.getLogger(__name__)

INTERACTIVE_CONNECT_LOCK_ORDER = (
    "interactive_display_lease",
    "browser_profile_lock",
)
_MAX_DISPLAY_WAIT_SECONDS = 30.0
_MAX_GRACEFUL_CLOSE_WAIT_SECONDS = 60.0

InteractiveConnectOutcomeStatus = Literal[
    "verified",
    "reauth_required",
    "inconclusive",
    "cancelled",
    "timeout",
]


@dataclass(frozen=True, slots=True)
class InteractiveConnectObservation:
    verification: ProductionAuthVerificationResult
    screenshot_png: bytes | None = None


@dataclass(frozen=True, slots=True)
class InteractiveConnectOutcome:
    identity: BrowserProfileIdentity
    status: InteractiveConnectOutcomeStatus
    reason: str
    verification: ProductionAuthVerificationResult | None = None
    warm_authenticated: bool = False
    browser_cleanup_succeeded: bool = False


class UcInteractiveConnectOwner:
    """Own one headed manual UC session, then run a fresh UC verifier.

    Lock order is global display first, then the exact per-user profile. The
    display is released after the manual browser has closed, while the profile
    lock stays held across the fresh verifier to prevent an ownership race.
    """

    def __init__(
        self,
        *,
        session_factory: Any | None = None,
        verifier: Any | None = None,
        display_lease_acquirer: Callable[..., Awaitable[Any]] = acquire_interactive_1688_display_lease,
        profile_lock_acquirer: Callable[..., Awaitable[Any]] = acquire_1688_browser_profile_lock,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory or ProductionUcProfileSessionFactory(
            startup_context="production_auth_connect"
        )
        self._verifier = verifier or UcProductionAuthVerifier()
        self._display_lease_acquirer = display_lease_acquirer
        self._profile_lock_acquirer = profile_lock_acquirer
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def run(
        self,
        *,
        telegram_user_id: int,
        expires_at: datetime,
        login_url: str,
        cleanup_profile: Callable[[str], Awaitable[Any]],
        profile_process_ids: Callable[[int], Awaitable[tuple[int, ...]]],
        observe: Callable[[InteractiveConnectObservation], Awaitable[None]],
        set_interactive_access: Callable[[bool], Awaitable[None]],
        should_continue: Callable[[], Awaitable[bool]],
        poll_interval_seconds: float,
        display: str | None = None,
        display_wait_seconds: float | None = None,
        graceful_close_wait_seconds: float | None = None,
    ) -> InteractiveConnectOutcome:
        identity = resolve_browser_profile_identity(telegram_user_id)
        target_display = str(display or configured_interactive_1688_display())
        now = _as_utc(self._clock())
        expiry = _as_utc(expires_at)
        if now >= expiry:
            return _outcome(identity, "timeout", "auth_session_expired")
        configured_display_wait = (
            configured_interactive_1688_display_wait_seconds()
            if display_wait_seconds is None
            else display_wait_seconds
        )
        display_wait = min(
            _bounded_seconds(configured_display_wait, maximum=_MAX_DISPLAY_WAIT_SECONDS),
            max(0.0, (expiry - now).total_seconds()),
        )
        close_wait = _bounded_seconds(
            configured_interactive_1688_close_wait_seconds()
            if graceful_close_wait_seconds is None
            else graceful_close_wait_seconds,
            maximum=_MAX_GRACEFUL_CLOSE_WAIT_SECONDS,
        )
        display_lease = await self._display_lease_acquirer(
            display=target_display,
            wait_seconds=display_wait,
        )
        if not display_lease.acquired:
            return _outcome(identity, "inconclusive", "interactive_display_busy")

        profile_lease = None
        session: UcProfileSession | None = None
        manual_browser_closed = False
        warm_authenticated = False
        interactive_access_enabled = False
        try:
            if _as_utc(self._clock()) >= expiry:
                return _outcome(identity, "timeout", "auth_session_expired")
            profile_lease = await self._profile_lock_acquirer(
                telegram_user_id=telegram_user_id,
                wait_seconds=0,
            )
            if not profile_lease.acquired:
                return _outcome(identity, "inconclusive", "browser_profile_busy")

            try:
                await cleanup_profile(str(identity.user_data_dir))
            except Exception:
                logger.info(
                    "interactive_1688_connect_cleanup_inconclusive user_id=%s stage=pre_start",
                    identity.telegram_user_id,
                )
                return _outcome(identity, "inconclusive", "profile_cleanup_failed")

            try:
                session = await asyncio.to_thread(
                    self._session_factory.open,
                    identity,
                    headless=False,
                )
                if session.identity != identity:
                    return _outcome(identity, "inconclusive", "profile_identity_mismatch")
                await asyncio.to_thread(session.driver.get, login_url)
                # Set the local guard before the callback so cancellation at
                # any point inside authorization still triggers revocation.
                interactive_access_enabled = True
                await set_interactive_access(True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info(
                    "interactive_1688_connect_startup_inconclusive user_id=%s error_category=%s",
                    identity.telegram_user_id,
                    exc.__class__.__name__,
                )
                return _outcome(identity, "inconclusive", "manual_browser_startup_failed")

            while True:
                if not await should_continue():
                    return _outcome(identity, "cancelled", "auth_session_no_longer_current")
                if _as_utc(self._clock()) >= expiry:
                    return _outcome(identity, "timeout", "auth_session_expired")
                try:
                    evidence = await asyncio.to_thread(
                        inspect_uc_auth_evidence,
                        session.driver,
                    )
                    verification = classify_production_auth_evidence(identity, evidence)
                    screenshot = await asyncio.to_thread(
                        _capture_uc_screenshot,
                        session.driver,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.info(
                        "interactive_1688_connect_observation_inconclusive user_id=%s error_category=%s",
                        identity.telegram_user_id,
                        exc.__class__.__name__,
                    )
                    return _outcome(identity, "inconclusive", "manual_browser_unavailable")
                await observe(
                    InteractiveConnectObservation(
                        verification=verification,
                        screenshot_png=screenshot,
                    )
                )
                if verification.production_connected:
                    warm_authenticated = True
                    break
                await self._sleep(max(0.05, float(poll_interval_seconds)))

            await set_interactive_access(False)
            interactive_access_enabled = False
            try:
                await asyncio.to_thread(session.close)
                session = None
                manual_browser_closed = True
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info(
                    "interactive_1688_connect_cleanup_inconclusive user_id=%s stage=graceful_close",
                    identity.telegram_user_id,
                )
                return _outcome(
                    identity,
                    "inconclusive",
                    "manual_browser_shutdown_failed",
                    warm_authenticated=True,
                )

            try:
                remaining = await profile_process_ids(telegram_user_id)
                close_deadline = asyncio.get_running_loop().time() + close_wait
                while remaining and asyncio.get_running_loop().time() < close_deadline:
                    await self._sleep(
                        min(0.1, max(0.0, close_deadline - asyncio.get_running_loop().time()))
                    )
                    remaining = await profile_process_ids(telegram_user_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info(
                    "interactive_1688_connect_cleanup_inconclusive user_id=%s stage=process_check",
                    identity.telegram_user_id,
                )
                return _outcome(
                    identity,
                    "inconclusive",
                    "exact_profile_process_check_failed",
                    warm_authenticated=True,
                )
            if remaining:
                try:
                    await cleanup_profile(str(identity.user_data_dir))
                except Exception:
                    pass
                try:
                    remaining = await profile_process_ids(telegram_user_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return _outcome(
                        identity,
                        "inconclusive",
                        "exact_profile_process_check_failed",
                        warm_authenticated=True,
                    )
            if remaining:
                return _outcome(
                    identity,
                    "inconclusive",
                    "exact_profile_browser_still_running",
                    warm_authenticated=True,
                )

            # The interactive display is no longer needed by the fresh headless
            # verifier. Keep the profile lease to exclude all competing owners.
            display_lease.release()
            verification = await self._verifier.verify(
                telegram_user_id=telegram_user_id,
                headless=True,
                wait_seconds=0,
            )
            if verification.identity != identity:
                return _outcome(
                    identity,
                    "inconclusive",
                    "fresh_verifier_identity_mismatch",
                    verification=verification,
                    warm_authenticated=True,
                    browser_cleanup_succeeded=True,
                )
            if verification.production_connected:
                return _outcome(
                    identity,
                    "verified",
                    verification.reason,
                    verification=verification,
                    warm_authenticated=True,
                    browser_cleanup_succeeded=True,
                )
            if verification.definitive_auth_loss:
                return _outcome(
                    identity,
                    "reauth_required",
                    verification.reason,
                    verification=verification,
                    warm_authenticated=True,
                    browser_cleanup_succeeded=True,
                )
            return _outcome(
                identity,
                "inconclusive",
                verification.reason,
                verification=verification,
                warm_authenticated=True,
                browser_cleanup_succeeded=True,
            )
        finally:
            if interactive_access_enabled:
                try:
                    await set_interactive_access(False)
                except Exception:
                    logger.info(
                        "interactive_1688_connect_access_revoke_failed user_id=%s",
                        identity.telegram_user_id,
                    )
            if session is not None:
                try:
                    await asyncio.to_thread(session.close)
                    manual_browser_closed = True
                except Exception:
                    logger.info(
                        "interactive_1688_connect_cleanup_inconclusive user_id=%s stage=final_close",
                        identity.telegram_user_id,
                    )
            if profile_lease is not None:
                profile_lease.release()
            display_lease.release()
            logger.info(
                "interactive_1688_connect_released user_id=%s display=%s warm_authenticated=%s browser_closed=%s",
                identity.telegram_user_id,
                target_display,
                warm_authenticated,
                manual_browser_closed,
            )


def configured_interactive_1688_display() -> str:
    return getenv("SUPPLIER_1688_INTERACTIVE_DISPLAY", "").strip() or getenv(
        "DISPLAY", ""
    ).strip() or ":99"


def configured_interactive_1688_display_wait_seconds() -> float:
    raw = getenv("SUPPLIER_1688_INTERACTIVE_DISPLAY_WAIT_SECONDS", "").strip()
    if not raw:
        return 0.0
    try:
        return _bounded_seconds(float(raw), maximum=_MAX_DISPLAY_WAIT_SECONDS)
    except ValueError:
        return 0.0


def configured_interactive_1688_close_wait_seconds() -> float:
    raw = getenv("SUPPLIER_1688_INTERACTIVE_CLOSE_WAIT_SECONDS", "").strip()
    if not raw:
        return 10.0
    try:
        return _bounded_seconds(
            float(raw),
            maximum=_MAX_GRACEFUL_CLOSE_WAIT_SECONDS,
        )
    except ValueError:
        return 10.0


def _capture_uc_screenshot(driver: Any) -> bytes | None:
    capture = getattr(driver, "get_screenshot_as_png", None)
    if not callable(capture):
        return None
    value = capture()
    return bytes(value) if value else None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _bounded_seconds(value: float, *, maximum: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        return 0.0
    return min(maximum, max(0.0, parsed))


def _outcome(
    identity: BrowserProfileIdentity,
    status: InteractiveConnectOutcomeStatus,
    reason: str,
    *,
    verification: ProductionAuthVerificationResult | None = None,
    warm_authenticated: bool = False,
    browser_cleanup_succeeded: bool = False,
) -> InteractiveConnectOutcome:
    return InteractiveConnectOutcome(
        identity=identity,
        status=status,
        reason=str(reason),
        verification=verification,
        warm_authenticated=warm_authenticated,
        browser_cleanup_succeeded=browser_cleanup_succeeded,
    )
