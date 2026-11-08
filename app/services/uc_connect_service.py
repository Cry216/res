from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any, Awaitable, Callable, Literal

from app.browser.chrome_process_session import (
    ChromeProcessSessionFactory,
    RawChromeOwnedSession,
)
from app.browser.profile_1688_admin import cleanup_stale_chrome_singleton_artifacts
from app.browser.profile_identity import BrowserProfileIdentity, resolve_browser_profile_identity
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.interactive_connect_access import PROTECTED_1688_NOVNC_DISPLAY
from app.services.interactive_display_lease import acquire_interactive_1688_display_lease
from app.services.production_1688_auth_service import (
    ProductionAuthVerificationResult,
    UcProductionAuthVerifier,
    classify_production_auth_evidence,
    inspect_playwright_auth_evidence,
    manual_uc_auth_evidence_fields as manual_interactive_auth_evidence_fields,
    production_auth_observability_fields,
)


logger = logging.getLogger(__name__)

INTERACTIVE_CONNECT_LOCK_ORDER = (
    "interactive_display_lease",
    "browser_profile_lock",
)
_MAX_DISPLAY_WAIT_SECONDS = 30.0
_MAX_PROFILE_LOCK_WAIT_SECONDS = 30.0
_MAX_GRACEFUL_CLOSE_WAIT_SECONDS = 60.0
_DEFERRED_CONTROLLER_TIMEOUT_SECONDS = 180.0
_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS = 1.0
_QUARANTINE_RETAIN_REASON_CATEGORIES = frozenset(
    {
        "startup_residual_profile_owner",
        "startup_process_zero_unproven",
        "interactive_access_viewer_drain_failed",
        "manual_browser_shutdown_failed",
        "owned_process_tree_still_running",
        "exact_profile_browser_still_running",
        "exact_profile_process_zero_unproven",
        "stale_singleton_cleanup_failed",
    }
)
_STALE_SINGLETON_CLEANUP_FAILURE_REASONS = frozenset(
    {
        "pre_cleanup_processes_present",
        "pre_cleanup_process_check_failed",
        "post_cleanup_processes_present",
        "post_cleanup_process_check_failed",
        "profile_path_invalid",
        "singleton_artifact_check_failed",
        "singleton_artifact_unlink_failed",
        "cleanup_helper_failed",
    }
)

InteractiveConnectOutcomeStatus = Literal[
    "verified",
    "reauth_required",
    "inconclusive",
    "cancelled",
    "timeout",
]
InteractiveConnectObservabilityLogger = Callable[[str, dict[str, Any]], None]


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


@dataclass(slots=True)
class _QuarantinedInteractiveOwnership:
    identity: BrowserProfileIdentity
    display: str
    display_lease: Any
    profile_lease: Any
    session: RawChromeOwnedSession | None
    reason: str
    set_interactive_access: Callable[[bool], Awaitable[None]]
    profile_process_ids: Callable[[int], Awaitable[tuple[int, ...]]]
    recovery_task: asyncio.Task[_QuarantineRecheckResult] | None = None
    lease_release_attempted: bool = False


@dataclass(frozen=True, slots=True)
class _QuarantineRecheckResult:
    reclaimed: bool
    category: str


_QUARANTINED_INTERACTIVE_OWNERSHIPS: dict[str, _QuarantinedInteractiveOwnership] = {}


class InteractiveChromeConnectOwner:
    """Own one raw headed Chrome session, then preserve the current verifier.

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
        self._session_factory = session_factory or ChromeProcessSessionFactory()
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
        cleanup_profile: Callable[[str], Awaitable[Any]] | None = None,
        profile_process_ids: Callable[[int], Awaitable[tuple[int, ...]]],
        observe: Callable[[InteractiveConnectObservation], Awaitable[None]],
        set_interactive_access: Callable[[bool], Awaitable[None]],
        should_continue: Callable[[], Awaitable[bool]],
        controller_retry_requested: Callable[[], Awaitable[bool]] | None = None,
        poll_interval_seconds: float,
        display: str | None = None,
        display_wait_seconds: float | None = None,
        profile_lock_wait_seconds: float | None = None,
        graceful_close_wait_seconds: float | None = None,
        observability_logger: InteractiveConnectObservabilityLogger | None = None,
        set_controlled_page: Callable[[Any | None], Awaitable[None]] | None = None,
    ) -> InteractiveConnectOutcome:
        identity = resolve_browser_profile_identity(telegram_user_id)
        target_display = (
            configured_interactive_1688_display()
            if display is None
            else str(display)
        )
        if target_display != PROTECTED_1688_NOVNC_DISPLAY:
            return _outcome(identity, "inconclusive", "interactive_display_mismatch")
        now = _as_utc(self._clock())
        expiry = _as_utc(expires_at)
        if now >= expiry:
            return _outcome(identity, "timeout", "auth_session_expired")
        reclaimed, interrupted = await _recover_quarantined_interactive_ownership(
            target_display=target_display,
            observability_logger=observability_logger,
        )
        if interrupted:
            raise asyncio.CancelledError
        if not reclaimed:
            return _outcome(identity, "inconclusive", "interactive_display_busy")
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
        session: RawChromeOwnedSession | None = None
        manual_browser_closed = False
        warm_authenticated = False
        interactive_access_enabled = False
        browser_launch_attempted = False
        retain_ownership_reason: str | None = None
        deferred_cancellation = False
        warm_observability_fields: dict[str, Any] | None = None
        last_manual_auth_evidence_fields: dict[str, Any] | None = None
        controller_task: asyncio.Task[None] | None = None
        controller_deadline: float | None = None
        controller_timeout_reported = False
        controller_attempted = False
        controller_retry_allowed = True
        owned_session_shutdown_proven = False
        published_controlled_page: Any | None = None
        controlled_page_published = False

        def controlled_page_is_live(page: Any | None) -> bool:
            if page is None:
                return False
            is_closed = getattr(page, "is_closed", None)
            if not callable(is_closed):
                return True
            try:
                return not bool(is_closed())
            except Exception:
                return False

        async def publish_controlled_page(
            page: Any | None,
            *,
            reason: str,
        ) -> None:
            nonlocal published_controlled_page, controlled_page_published
            if set_controlled_page is None:
                return
            previously_published = controlled_page_published
            same_object_as_previous = (
                controlled_page_published and page is published_controlled_page
            )
            if not previously_published and page is None:
                return
            if same_object_as_previous:
                return
            _emit_observability(
                observability_logger,
                "controlled_page_bridge_update",
                action="publish" if page is not None else "clear",
                reason=reason,
                page_present=page is not None,
                previously_published=previously_published,
                same_object_as_previous=same_object_as_previous,
            )
            try:
                await set_controlled_page(page)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info(
                    "interactive_1688_controlled_page_publication_failed user_id=%s page_present=%s",
                    identity.telegram_user_id,
                    page is not None,
                )
                return
            published_controlled_page = page
            controlled_page_published = True
        try:
            now = _as_utc(self._clock())
            if now >= expiry:
                return _outcome(identity, "timeout", "auth_session_expired")
            configured_lock_wait = (
                configured_interactive_1688_profile_lock_wait_seconds()
                if profile_lock_wait_seconds is None
                else profile_lock_wait_seconds
            )
            lock_wait_seconds = min(
                _bounded_seconds(configured_lock_wait, maximum=_MAX_PROFILE_LOCK_WAIT_SECONDS),
                max(0.0, (expiry - now).total_seconds()),
            )
            profile_lease = await self._profile_lock_acquirer(
                telegram_user_id=telegram_user_id,
                wait_seconds=lock_wait_seconds,
            )
            if not profile_lease.acquired:
                return _outcome(identity, "inconclusive", "browser_profile_busy")

            try:
                existing_processes = await profile_process_ids(telegram_user_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info(
                    "interactive_1688_connect_process_check_inconclusive user_id=%s stage=pre_start",
                    identity.telegram_user_id,
                )
                return _outcome(
                    identity,
                    "inconclusive",
                    "exact_profile_process_check_failed",
                )
            if existing_processes:
                return _outcome(identity, "inconclusive", "browser_profile_busy")

            startup_stage = "raw_chrome_startup"
            startup_failure_observed = False

            def observe_raw_chrome_startup(
                event: str,
                fields: dict[str, str],
            ) -> None:
                nonlocal startup_failure_observed
                if event == "raw_chrome_start_failed":
                    startup_failure_observed = True
                _emit_observability(observability_logger, event, **fields)

            try:
                browser_launch_attempted = True
                open_kwargs: dict[str, Any] = {
                    "display": target_display,
                    "landing_url": login_url,
                }
                if type(self._session_factory) is ChromeProcessSessionFactory:
                    open_kwargs["observability_logger"] = observe_raw_chrome_startup
                    open_kwargs["human_verification_only"] = True
                session = await self._session_factory.open(identity, **open_kwargs)
                if observability_logger is not None:
                    try:
                        canonical_profile_match = bool(
                            session.identity == identity
                            and session.identity.user_data_dir
                            == identity.user_data_dir
                            and session.identity.profile_directory
                            == identity.profile_directory
                        )
                        _emit_observability(
                            observability_logger,
                            "manual_chrome_started",
                            profile_path_category=(
                                "canonical_commercial_user_profile"
                                if canonical_profile_match and identity.commercial
                                else "canonical_user_profile"
                                if canonical_profile_match
                                else "profile_mismatch"
                            ),
                            canonical_profile_match=canonical_profile_match,
                            browser_profile_directory=identity.profile_directory,
                            browser_category="google_chrome",
                            browser_major_category="unknown",
                            driver_major_category="not_applicable",
                            headed_headless="headed",
                            requested_mode="headed",
                            startup_attempt=(
                                "external_chrome_human"
                                if bool(
                                    getattr(
                                        session,
                                        "human_verification_only",
                                        False,
                                    )
                                )
                                else "external_chrome_cdp"
                            ),
                            startup_attempt_count=1,
                            subprocess_mode="external_subprocess",
                            devtools_transport=(
                                "disabled_for_human_verification"
                                if bool(
                                    getattr(
                                        session,
                                        "human_verification_only",
                                        False,
                                    )
                                )
                                else "loopback_dynamic_port"
                            ),
                        )
                    except Exception:
                        logger.info(
                            "interactive_1688_connect_observability_failed event=manual_chrome_started error_category=field_collection_failure"
                        )
                if session.identity != identity:
                    return _outcome(identity, "inconclusive", "profile_identity_mismatch")
                # Set the local guard before the callback so cancellation at
                # any point inside authorization still triggers revocation.
                startup_stage = "novnc_authorization"
                interactive_access_enabled = True
                await set_interactive_access(True)
                _emit_observability(observability_logger, "novnc_authorized")

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not startup_failure_observed:
                    _emit_observability(
                        observability_logger,
                        "raw_chrome_start_failed",
                        stage=startup_stage,
                        exception_type=_safe_exception_type_name(exc),
                        sanitized_reason=(
                            "raw_chrome_novnc_authorization_failure"
                            if startup_stage == "novnc_authorization"
                            else "raw_chrome_startup_failure"
                        ),
                        cleanup_result="owner_cleanup_pending",
                    )
                logger.info(
                    "interactive_1688_connect_startup_inconclusive error_category=%s",
                    _safe_exception_type_name(exc),
                )
                try:
                    remaining, interrupted = await _await_cancellation_safe(
                        profile_process_ids(telegram_user_id)
                    )
                    deferred_cancellation = deferred_cancellation or interrupted
                    if remaining:
                        retain_ownership_reason = "startup_residual_profile_owner"
                except Exception:
                    retain_ownership_reason = "startup_process_zero_unproven"
                return _outcome(identity, "inconclusive", "manual_browser_startup_failed")

            # The protected viewer already targets the validated raw session.
            # Playwright is an optional observer: its task and any retries reuse
            # this owner and cannot decide the human browser's lifetime.
            human_verification_only = bool(
                getattr(session, "human_verification_only", False)
            )
            attach_controller = (
                None
                if human_verification_only
                else getattr(
                    self._session_factory,
                    "attach_controller",
                    None,
                )
            )
            attach_kwargs: dict[str, Any] = {}
            if type(self._session_factory) is ChromeProcessSessionFactory:
                attach_kwargs["observability_logger"] = observe_raw_chrome_startup

            async def preserve_after_controller_failure(
                exc: BaseException,
                *,
                allow_retry: bool = True,
                emit_log: bool = True,
                active_attempt_pending: bool = False,
            ) -> bool:
                nonlocal controller_retry_allowed, deferred_cancellation
                detach_controller = getattr(
                    session,
                    "detach_controller",
                    None,
                )
                if callable(detach_controller):
                    try:
                        detached, interrupted = await _await_cancellation_safe(
                            detach_controller()
                        )
                        deferred_cancellation = deferred_cancellation or interrupted
                        controller_retry_allowed = bool(detached and allow_retry)
                    except BaseException:
                        controller_retry_allowed = False
                else:
                    controller_retry_allowed = False
                await publish_controlled_page(None, reason="controller_failure")
                if emit_log:
                    retry_state = (
                        "retryable"
                        if controller_retry_allowed
                        else "blocked_active_attempt"
                        if active_attempt_pending
                        else "non_retryable"
                    )
                    logger.info(
                        "interactive_1688_deferred_controller_unavailable user_id=%s error_category=%s retry_state=%s",
                        identity.telegram_user_id,
                        _safe_exception_type_name(exc),
                        retry_state,
                    )
                if deferred_cancellation:
                    raise asyncio.CancelledError
                return controller_retry_allowed

            while True:
                if not await should_continue():
                    return _outcome(identity, "cancelled", "auth_session_no_longer_current")
                if _as_utc(self._clock()) >= expiry:
                    return _outcome(identity, "timeout", "auth_session_expired")

                if human_verification_only:
                    handoff_requested = False
                    if controller_retry_requested is not None:
                        try:
                            handoff_requested = await controller_retry_requested()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            handoff_requested = False
                    if handoff_requested:
                        _emit_observability(
                            observability_logger,
                            "manual_verification_handoff_requested",
                            controller_attached=False,
                            browser_replaced_during_verification=False,
                        )
                        break
                    await self._sleep(max(0.05, float(poll_interval_seconds)))
                    continue

                if session.page is None:
                    await publish_controlled_page(None, reason="session_page_missing")
                if (
                    (callable(attach_controller) and session.page is None)
                    or controller_task is not None
                ):
                    if controller_task is None:
                        retry_requested = not controller_attempted
                        if (
                            controller_attempted
                            and controller_retry_allowed
                            and controller_retry_requested is not None
                        ):
                            try:
                                retry_requested = await controller_retry_requested()
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                retry_requested = False
                        if retry_requested:
                            controller_attempted = True
                            controller_task = asyncio.create_task(
                                attach_controller(session, **attach_kwargs)
                            )
                            controller_deadline = (
                                asyncio.get_running_loop().time()
                                + _DEFERRED_CONTROLLER_TIMEOUT_SECONDS
                            )
                            controller_timeout_reported = False
                            await asyncio.sleep(0)
                        else:
                            await self._sleep(
                                max(0.05, float(poll_interval_seconds))
                            )
                            continue

                    if not controller_task.done():
                        remaining_to_deadline = (
                            None
                            if controller_deadline is None
                            else controller_deadline
                            - asyncio.get_running_loop().time()
                        )
                        if (
                            not controller_timeout_reported
                            and remaining_to_deadline is not None
                            and remaining_to_deadline <= 0
                        ):
                            completed, interrupted = await _cancel_and_wait(
                                controller_task,
                                wait_seconds=_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS,
                            )
                            deferred_cancellation = (
                                deferred_cancellation or interrupted
                            )
                            controller_timeout_reported = True
                            timeout_error = TimeoutError(
                                "deferred controller deadline expired"
                            )
                            detached = await preserve_after_controller_failure(
                                timeout_error,
                                emit_log=False,
                                active_attempt_pending=not completed,
                            )
                            if not completed and detached:
                                completed, interrupted = (
                                    await _force_close_cancelled_task(
                                        controller_task,
                                        wait_seconds=(
                                            _DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS
                                        ),
                                    )
                                )
                                deferred_cancellation = (
                                    deferred_cancellation or interrupted
                                )
                            controller_retry_allowed = bool(detached and completed)
                            logger.info(
                                "interactive_1688_deferred_controller_unavailable user_id=%s error_category=%s retry_state=%s",
                                identity.telegram_user_id,
                                _safe_exception_type_name(timeout_error),
                                (
                                    "retryable"
                                    if controller_retry_allowed
                                    else "blocked_active_attempt"
                                    if not completed
                                    else "non_retryable"
                                ),
                            )
                            if completed:
                                controller_task = None
                                controller_deadline = None
                                controller_timeout_reported = False
                            if deferred_cancellation:
                                raise asyncio.CancelledError
                            await self._sleep(
                                max(0.05, float(poll_interval_seconds))
                            )
                            continue
                        await asyncio.sleep(0)
                        poll_delay = max(0.05, float(poll_interval_seconds))
                        if (
                            not controller_timeout_reported
                            and remaining_to_deadline is not None
                        ):
                            poll_delay = min(
                                poll_delay,
                                max(0.0, remaining_to_deadline),
                            )
                        await self._sleep(poll_delay)
                        continue

                    completed_controller_task = controller_task
                    controller_task = None
                    controller_deadline = None
                    if controller_timeout_reported:
                        controller_timeout_reported = False
                        _consume_task_result(completed_controller_task)
                        await preserve_after_controller_failure(
                            TimeoutError("deferred controller deadline expired"),
                            emit_log=False,
                        )
                        await self._sleep(max(0.05, float(poll_interval_seconds)))
                        continue
                    try:
                        await completed_controller_task
                    except BaseException as exc:
                        await preserve_after_controller_failure(exc)
                        await self._sleep(max(0.05, float(poll_interval_seconds)))
                        continue
                    else:
                        if controlled_page_is_live(session.page):
                            await publish_controlled_page(
                                session.page,
                                reason="controller_attached",
                            )
                        else:
                            await publish_controlled_page(
                                None,
                                reason="controller_attached_page_not_live",
                            )
                        if controller_retry_requested is not None:
                            try:
                                await controller_retry_requested()
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass

                try:
                    inspection_diagnostics: dict[str, Any] = {}
                    if observability_logger is None:
                        evidence = await inspect_playwright_auth_evidence(
                            session.page,
                        )
                    else:
                        evidence = await inspect_playwright_auth_evidence(
                            session.page,
                            diagnostics_observer=inspection_diagnostics.update,
                        )
                    verification = classify_production_auth_evidence(
                        identity,
                        evidence,
                        source="raw_chrome",
                    )
                    screenshot = await session.screenshot()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if callable(attach_controller):
                        await preserve_after_controller_failure(exc)
                        await self._sleep(max(0.05, float(poll_interval_seconds)))
                        continue
                    logger.info(
                        "interactive_1688_connect_observation_inconclusive user_id=%s error_category=%s",
                        identity.telegram_user_id,
                        exc.__class__.__name__,
                    )
                    return _outcome(identity, "inconclusive", "manual_browser_unavailable")
                if observability_logger is not None:
                    last_manual_auth_evidence_fields = (
                        _emit_manual_chrome_auth_evidence_if_changed(
                            observability_logger,
                            evidence=evidence,
                            verification=verification,
                            inspection_diagnostics=inspection_diagnostics,
                            previous_fields=last_manual_auth_evidence_fields,
                        )
                    )
                await observe(
                    InteractiveConnectObservation(
                        verification=verification,
                        screenshot_png=screenshot,
                    )
                )
                if verification.production_connected:
                    warm_authenticated = True
                    if observability_logger is not None:
                        try:
                            evidence_fields = production_auth_observability_fields(
                                evidence,
                                inspection_diagnostics=inspection_diagnostics,
                            )
                            warm_observability_fields = {
                                "host_category": evidence_fields.pop(
                                    "final_host_category"
                                ),
                                "path_category": evidence_fields.pop(
                                    "final_path_category"
                                ),
                                **evidence_fields,
                                "current_classifier_evidence_category": (
                                    verification.evidence_category
                                ),
                                "classifier_reason": verification.reason,
                                "selected_evidence_strategy": (
                                    verification.evidence_category
                                ),
                            }
                        except Exception:
                            logger.info(
                                "interactive_1688_connect_observability_failed event=manual_chrome_warm_authenticated error_category=field_collection_failure"
                            )
                    break
                await self._sleep(max(0.05, float(poll_interval_seconds)))

            drained, interrupted = await _revoke_and_drain_interactive_access(
                set_interactive_access
            )
            deferred_cancellation = deferred_cancellation or interrupted
            if not drained:
                retain_ownership_reason = "interactive_access_viewer_drain_failed"
                return _outcome(
                    identity,
                    "inconclusive",
                    "interactive_access_viewer_drain_failed",
                    warm_authenticated=True,
                )
            interactive_access_enabled = False
            await publish_controlled_page(
                None,
                reason="warm_authenticated_cleanup",
            )
            if deferred_cancellation:
                raise asyncio.CancelledError
            cleanup_diagnostics: dict[str, Any] = {}
            try:
                shutdown_result, interrupted = await _await_cancellation_safe(
                    session.close()
                )
                deferred_cancellation = deferred_cancellation or interrupted
                cleanup_diagnostics = shutdown_result.as_diagnostics()
                manual_browser_closed = shutdown_result.cleanup_succeeded
            except asyncio.CancelledError:
                raise
            except Exception:
                retain_ownership_reason = "manual_browser_shutdown_failed"
                _emit_manual_shutdown_observability(
                    observability_logger,
                    cleanup=cleanup_diagnostics,
                    exact_profile_processes_after_graceful_wait=None,
                    elapsed_seconds=None,
                    cleanup_result_category="browser_close_raised",
                )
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
            if not shutdown_result.cleanup_succeeded:
                retain_ownership_reason = "owned_process_tree_still_running"
                _emit_manual_shutdown_observability(
                    observability_logger,
                    cleanup=cleanup_diagnostics,
                    exact_profile_processes_after_graceful_wait=None,
                    elapsed_seconds=None,
                    cleanup_result_category="owned_process_tree_still_running",
                )
                return _outcome(
                    identity,
                    "inconclusive",
                    "manual_browser_shutdown_failed",
                    warm_authenticated=True,
                )
            if deferred_cancellation:
                raise asyncio.CancelledError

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
                _emit_manual_shutdown_observability(
                    observability_logger,
                    cleanup=cleanup_diagnostics,
                    exact_profile_processes_after_graceful_wait=None,
                    elapsed_seconds=None,
                    cleanup_result_category="process_check_failed",
                )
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
                retain_ownership_reason = "exact_profile_browser_still_running"
                _emit_manual_shutdown_observability(
                    observability_logger,
                    cleanup=cleanup_diagnostics,
                    exact_profile_processes_after_graceful_wait=len(remaining),
                    elapsed_seconds=None,
                    cleanup_result_category="exact_profile_browser_still_running",
                )
                return _outcome(
                    identity,
                    "inconclusive",
                    "exact_profile_browser_still_running",
                    warm_authenticated=True,
                )

            session = None
            # The interactive display is no longer needed by the fresh headless
            # verifier. Keep the profile lease to exclude all competing owners.
            display_lease.release()
            if observability_logger is None:
                verification = await self._verifier.verify(
                    telegram_user_id=telegram_user_id,
                    headless=True,
                    wait_seconds=0,
                )
            else:
                verification_kwargs: dict[str, Any] = {
                    "telegram_user_id": telegram_user_id,
                    "headless": True,
                    "wait_seconds": 0,
                }
                if type(self._verifier) is UcProductionAuthVerifier:
                    verification_kwargs["observability_logger"] = observability_logger
                verification = await self._verifier.verify(**verification_kwargs)
            _emit_manual_shutdown_observability(
                observability_logger,
                cleanup=cleanup_diagnostics,
                exact_profile_processes_after_graceful_wait=0,
                elapsed_seconds=None,
                cleanup_result_category=None,
            )
            if warm_observability_fields is not None:
                _emit_observability(
                    observability_logger,
                    "manual_chrome_warm_authenticated",
                    **warm_observability_fields,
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
                    warm_authenticated=warm_authenticated,
                    browser_cleanup_succeeded=True,
                )
            if verification.definitive_auth_loss:
                return _outcome(
                    identity,
                    "reauth_required",
                    verification.reason,
                    verification=verification,
                    warm_authenticated=warm_authenticated,
                    browser_cleanup_succeeded=True,
                )
            return _outcome(
                identity,
                "inconclusive",
                verification.reason,
                verification=verification,
                warm_authenticated=warm_authenticated,
                browser_cleanup_succeeded=True,
            )
        finally:
            try:
                _published, interrupted = await _await_cancellation_safe(
                    publish_controlled_page(None, reason="owner_finally")
                )
                deferred_cancellation = deferred_cancellation or interrupted
            except BaseException:
                pass
            if controller_task is not None:
                controller_completed, interrupted = await _cancel_and_wait(
                    controller_task,
                    wait_seconds=_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS,
                )
                deferred_cancellation = deferred_cancellation or interrupted
                if not controller_completed:
                    detach_controller = getattr(
                        session,
                        "detach_controller",
                        None,
                    )
                    if callable(detach_controller):
                        try:
                            _detached, interrupted = await _await_cancellation_safe(
                                detach_controller()
                            )
                            deferred_cancellation = (
                                deferred_cancellation or interrupted
                            )
                        except BaseException:
                            pass
                    controller_completed, interrupted = (
                        await _force_close_cancelled_task(
                            controller_task,
                            wait_seconds=_DEFERRED_CONTROLLER_CANCEL_GRACE_SECONDS,
                        )
                    )
                    deferred_cancellation = deferred_cancellation or interrupted
                if controller_completed:
                    controller_task = None
            if (
                interactive_access_enabled
                and retain_ownership_reason
                != "interactive_access_viewer_drain_failed"
            ):
                drained, interrupted = await _revoke_and_drain_interactive_access(
                    set_interactive_access
                )
                deferred_cancellation = deferred_cancellation or interrupted
                if drained:
                    interactive_access_enabled = False
                else:
                    retain_ownership_reason = (
                        retain_ownership_reason
                        or "interactive_access_viewer_drain_failed"
                    )
                    logger.info(
                        "interactive_1688_connect_access_revoke_failed user_id=%s",
                        identity.telegram_user_id,
                    )
            if session is not None and retain_ownership_reason is None:
                try:
                    shutdown_result, interrupted = await _await_cancellation_safe(
                        session.close()
                    )
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="session_close_returned",
                        cleanup_succeeded=bool(shutdown_result.cleanup_succeeded),
                        root_process_reaped=bool(
                            getattr(shutdown_result, "root_process_reaped", False)
                        ),
                        remaining_owned_process_count=len(
                            tuple(
                                getattr(
                                    shutdown_result,
                                    "remaining_owned_process_ids",
                                    (),
                                )
                                or ()
                            )
                        ),
                        interrupted=interrupted,
                    )
                    deferred_cancellation = deferred_cancellation or interrupted
                    manual_browser_closed = shutdown_result.cleanup_succeeded
                    owned_session_shutdown_proven = bool(
                        shutdown_result.cleanup_succeeded
                        and getattr(shutdown_result, "root_process_reaped", False)
                        and not tuple(
                            getattr(
                                shutdown_result,
                                "remaining_owned_process_ids",
                                (),
                            )
                            or ()
                        )
                    )
                    if not shutdown_result.cleanup_succeeded:
                        retain_ownership_reason = "owned_process_tree_still_running"
                except Exception:
                    retain_ownership_reason = "manual_browser_shutdown_failed"
                    logger.info(
                        "interactive_1688_connect_cleanup_inconclusive user_id=%s stage=final_close",
                        identity.telegram_user_id,
                    )
            if (
                browser_launch_attempted
                and profile_lease is not None
                and getattr(profile_lease, "acquired", False)
                and retain_ownership_reason is None
            ):
                try:
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="profile_process_check_begin",
                    )
                    remaining, interrupted = await _await_cancellation_safe(
                        profile_process_ids(telegram_user_id)
                    )
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="profile_process_check_end",
                        remaining_count=len(remaining),
                        interrupted=interrupted,
                    )
                    deferred_cancellation = deferred_cancellation or interrupted
                    if remaining:
                        retain_ownership_reason = "exact_profile_browser_still_running"
                except Exception:
                    retain_ownership_reason = "exact_profile_process_zero_unproven"
            if (
                browser_launch_attempted
                and profile_lease is not None
                and getattr(profile_lease, "acquired", False)
                and owned_session_shutdown_proven
                and retain_ownership_reason is None
            ):
                singleton_cleanup_succeeded, singleton_cleanup_reason, interrupted = (
                    await _cleanup_stale_singletons_after_zero_process_proof(
                        identity=identity,
                        profile_process_ids=profile_process_ids,
                        observability_logger=observability_logger,
                        cancellation_safe=True,
                    )
                )
                deferred_cancellation = deferred_cancellation or interrupted
                if not singleton_cleanup_succeeded:
                    retain_ownership_reason = _singleton_cleanup_ownership_reason(
                        singleton_cleanup_reason
                    )
            if retain_ownership_reason is not None:
                _retain_quarantined_interactive_ownership(
                    identity=identity,
                    display=target_display,
                    display_lease=display_lease,
                    profile_lease=profile_lease,
                    session=session,
                    reason=retain_ownership_reason,
                    set_interactive_access=set_interactive_access,
                    profile_process_ids=profile_process_ids,
                    observability_logger=observability_logger,
                )
            else:
                session = None
                if profile_lease is not None:
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="profile_lease_release_begin",
                    )
                    try:
                        profile_lease.release()
                    except BaseException as exc:
                        _emit_observability(
                            observability_logger,
                            "interactive_1688_connect_finalizer_stage",
                            stage="profile_lease_release_failed",
                            exception_type=_safe_exception_type_name(exc),
                        )
                        raise
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="profile_lease_release_end",
                    )
                _emit_observability(
                    observability_logger,
                    "interactive_1688_connect_finalizer_stage",
                    stage="display_lease_release_begin",
                )
                try:
                    display_lease.release()
                except BaseException as exc:
                    _emit_observability(
                        observability_logger,
                        "interactive_1688_connect_finalizer_stage",
                        stage="display_lease_release_failed",
                        exception_type=_safe_exception_type_name(exc),
                    )
                    raise
                _emit_observability(
                    observability_logger,
                    "interactive_1688_connect_finalizer_stage",
                    stage="display_lease_release_end",
                )
            _emit_observability(
                observability_logger,
                "interactive_1688_connect_finalizer_stage",
                stage="final_release_log_reached",
            )
            logger.info(
                "interactive_1688_connect_released user_id=%s display=%s warm_authenticated=%s browser_closed=%s ownership_quarantined=%s",
                identity.telegram_user_id,
                target_display,
                warm_authenticated,
                manual_browser_closed,
                retain_ownership_reason is not None,
            )
            if deferred_cancellation:
                raise asyncio.CancelledError


# Import compatibility only. The commercial broker constructs
# InteractiveChromeConnectOwner and the alias does not select a UC implementation.
UcInteractiveConnectOwner = InteractiveChromeConnectOwner


async def _await_cancellation_safe(awaitable: Awaitable[Any]) -> tuple[Any, bool]:
    task = asyncio.create_task(awaitable)
    interrupted = False
    while True:
        try:
            return await asyncio.shield(task), interrupted
        except asyncio.CancelledError:
            if task.done():
                if task.cancelled():
                    raise
                return task.result(), True
            interrupted = True
            continue


async def _cleanup_stale_singletons_after_zero_process_proof(
    *,
    identity: BrowserProfileIdentity,
    profile_process_ids: Callable[[int], Awaitable[tuple[int, ...]]],
    observability_logger: InteractiveConnectObservabilityLogger | None,
    cancellation_safe: bool,
) -> tuple[bool, str | None, bool]:
    """Remove only stale Singleton artifacts between two exact-process proofs."""
    _emit_observability(
        observability_logger,
        "stale_singleton_cleanup_begin",
    )

    async def strict_process_check() -> tuple[tuple[int, ...], bool]:
        if cancellation_safe:
            remaining, interrupted = await _await_cancellation_safe(
                profile_process_ids(identity.telegram_user_id)
            )
            return tuple(remaining), interrupted
        return tuple(await profile_process_ids(identity.telegram_user_id)), False

    try:
        remaining_before, interrupted_before = await strict_process_check()
    except asyncio.CancelledError:
        raise
    except Exception:
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason="pre_cleanup_process_check_failed",
        )
        return False, "pre_cleanup_process_check_failed", False
    if remaining_before:
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason="pre_cleanup_processes_present",
        )
        return False, "pre_cleanup_processes_present", interrupted_before

    cleanup_interrupted = False
    try:
        cleanup_awaitable = asyncio.to_thread(
            cleanup_stale_chrome_singleton_artifacts,
            identity.user_data_dir,
            profile_directory=identity.profile_directory,
        )
        if cancellation_safe:
            cleanup_result, cleanup_interrupted = await _await_cancellation_safe(
                cleanup_awaitable
            )
        else:
            cleanup_result = await cleanup_awaitable
    except asyncio.CancelledError:
        raise
    except Exception:
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason="cleanup_helper_failed",
        )
        return False, "cleanup_helper_failed", (
            interrupted_before or cleanup_interrupted
        )

    if not bool(getattr(cleanup_result, "succeeded", False)):
        reason = str(
            getattr(cleanup_result, "failure_reason", "cleanup_helper_failed")
        )
        if reason not in _STALE_SINGLETON_CLEANUP_FAILURE_REASONS:
            reason = "cleanup_helper_failed"
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason=reason,
        )
        return False, reason, interrupted_before or cleanup_interrupted

    try:
        remaining_after, interrupted_after = await strict_process_check()
    except asyncio.CancelledError:
        raise
    except Exception:
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason="post_cleanup_process_check_failed",
        )
        return False, "post_cleanup_process_check_failed", (
            interrupted_before or cleanup_interrupted
        )
    interrupted = interrupted_before or cleanup_interrupted or interrupted_after
    if remaining_after:
        _emit_observability(
            observability_logger,
            "stale_singleton_cleanup_failed",
            reason="post_cleanup_processes_present",
        )
        return False, "post_cleanup_processes_present", interrupted

    _emit_observability(
        observability_logger,
        "stale_singleton_cleanup_end",
        removed_count=max(0, int(getattr(cleanup_result, "removed_count", 0))),
    )
    return True, None, interrupted


def _singleton_cleanup_ownership_reason(reason: str | None) -> str:
    if reason in {
        "pre_cleanup_processes_present",
        "post_cleanup_processes_present",
    }:
        return "exact_profile_browser_still_running"
    if reason in {
        "pre_cleanup_process_check_failed",
        "post_cleanup_process_check_failed",
    }:
        return "exact_profile_process_zero_unproven"
    return "stale_singleton_cleanup_failed"


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if not task.done():
        return
    try:
        task.result()
    except BaseException:
        pass


async def _cancel_and_wait(
    task: asyncio.Task[Any],
    *,
    wait_seconds: float,
) -> tuple[bool, bool]:
    """Request cancellation, but never make owner cleanup depend on it."""

    return await _cancel_tasks_and_wait({task}, wait_seconds=wait_seconds)


async def _force_close_cancelled_task(
    task: asyncio.Task[Any],
    *,
    wait_seconds: float,
) -> tuple[bool, bool]:
    """Finalize a detached task before admitting another controller attempt."""

    if task.done():
        _consume_task_result(task)
        return True, False
    try:
        task.get_coro().close()
    except BaseException:
        pass
    return await _cancel_and_wait(task, wait_seconds=wait_seconds)


async def _cancel_tasks_and_wait(
    tasks: set[asyncio.Task[Any]],
    *,
    wait_seconds: float,
) -> tuple[bool, bool]:
    """Bound cancellation of the current controller task."""

    if not tasks:
        return True, False
    for task in tasks:
        task.cancel()
    interrupted = False
    try:
        await asyncio.wait(
            tasks,
            timeout=max(0.0, float(wait_seconds)),
        )
    except asyncio.CancelledError:
        interrupted = True
    for task in tasks:
        if task.done():
            _consume_task_result(task)
        else:
            task.add_done_callback(_consume_task_result)
    return all(task.done() for task in tasks), interrupted


async def _revoke_and_drain_interactive_access(
    set_interactive_access: Callable[[bool], Awaitable[None]],
) -> tuple[bool, bool]:
    interrupted = False
    # One bounded retry is limited to the exact previous runtime callback.
    for _attempt in range(2):
        try:
            _result, was_interrupted = await _await_cancellation_safe(
                set_interactive_access(False)
            )
            interrupted = interrupted or was_interrupted
            return True, interrupted
        except Exception:
            continue
    return False, interrupted


async def _recover_quarantined_interactive_ownership(
    *,
    target_display: str,
    observability_logger: InteractiveConnectObservabilityLogger | None,
) -> tuple[bool, bool]:
    matching_ownerships = [
        (key, ownership)
        for key, ownership in _QUARANTINED_INTERACTIVE_OWNERSHIPS.items()
        if ownership.display == target_display
    ]
    if not matching_ownerships:
        return True, False
    if len(matching_ownerships) != 1:
        # Multiple retained owners for one global display is contradictory
        # ownership state. Do not choose one based on age or process evidence.
        return False, False
    key, ownership = matching_ownerships[0]
    retain_reason_category = _quarantine_retain_reason_category(ownership.reason)
    _emit_observability(
        observability_logger,
        "interactive_ownership_quarantine_recheck_started",
        retain_reason_category=retain_reason_category,
    )
    task = ownership.recovery_task
    if task is None or task.done():
        task = asyncio.create_task(
            _recheck_quarantined_interactive_ownership(
                key=key,
                ownership=ownership,
            )
        )
        ownership.recovery_task = task
    result, interrupted = await _await_task_cancellation_safe(task)
    if result.reclaimed:
        _emit_observability(
            observability_logger,
            "interactive_ownership_quarantine_safely_reclaimed",
            retain_reason_category=retain_reason_category,
        )
        return True, interrupted
    _emit_observability(
        observability_logger,
        "interactive_ownership_quarantine_still_retained",
        retain_reason_category=retain_reason_category,
        recheck_result_category=result.category,
    )
    return False, interrupted


async def _await_task_cancellation_safe(
    task: asyncio.Task[_QuarantineRecheckResult],
) -> tuple[_QuarantineRecheckResult, bool]:
    interrupted = False
    while True:
        try:
            return await asyncio.shield(task), interrupted
        except asyncio.CancelledError:
            if task.done():
                if task.cancelled():
                    raise
                return task.result(), True
            interrupted = True
            continue


async def _recheck_quarantined_interactive_ownership(
    *,
    key: str,
    ownership: _QuarantinedInteractiveOwnership,
) -> _QuarantineRecheckResult:
    if _QUARANTINED_INTERACTIVE_OWNERSHIPS.get(key) is not ownership:
        return _QuarantineRecheckResult(False, "ownership_changed")
    if ownership.lease_release_attempted:
        return _QuarantineRecheckResult(False, "lease_release_failed")

    drained, _interrupted = await _revoke_and_drain_interactive_access(
        ownership.set_interactive_access
    )
    if not drained:
        return _QuarantineRecheckResult(False, "viewer_drain_unproven")

    session = ownership.session
    if session is None:
        return _QuarantineRecheckResult(False, "session_cleanup_unproven")
    try:
        shutdown_result = await session.close()
    except BaseException:
        return _QuarantineRecheckResult(False, "session_cleanup_unproven")
    if not bool(getattr(shutdown_result, "root_process_reaped", False)):
        return _QuarantineRecheckResult(False, "root_popen_reap_unproven")
    if tuple(getattr(shutdown_result, "remaining_owned_process_ids", ()) or ()):
        return _QuarantineRecheckResult(False, "owned_process_tree_remains")
    if not shutdown_result.cleanup_succeeded:
        return _QuarantineRecheckResult(False, "session_cleanup_unproven")

    try:
        remaining = await ownership.profile_process_ids(
            ownership.identity.telegram_user_id
        )
    except BaseException:
        return _QuarantineRecheckResult(False, "profile_process_zero_unproven")
    if remaining:
        return _QuarantineRecheckResult(False, "profile_processes_remain")
    try:
        singleton_cleanup = await asyncio.to_thread(
            cleanup_stale_chrome_singleton_artifacts,
            ownership.identity.user_data_dir,
            profile_directory=ownership.identity.profile_directory,
        )
    except BaseException:
        return _QuarantineRecheckResult(False, "stale_singleton_cleanup_unproven")
    if not bool(getattr(singleton_cleanup, "succeeded", False)):
        return _QuarantineRecheckResult(False, "stale_singleton_cleanup_unproven")
    try:
        remaining_after_singleton_cleanup = await ownership.profile_process_ids(
            ownership.identity.telegram_user_id
        )
    except BaseException:
        return _QuarantineRecheckResult(False, "profile_process_zero_unproven")
    if remaining_after_singleton_cleanup:
        return _QuarantineRecheckResult(False, "profile_processes_remain")
    if _QUARANTINED_INTERACTIVE_OWNERSHIPS.get(key) is not ownership:
        return _QuarantineRecheckResult(False, "ownership_changed")

    # A release that raises has an inconclusive side effect. Never call either
    # stored lease a second time; retain the quarantine and fail closed.
    ownership.lease_release_attempted = True
    try:
        if ownership.profile_lease is not None:
            ownership.profile_lease.release()
        ownership.display_lease.release()
    except BaseException:
        return _QuarantineRecheckResult(False, "lease_release_failed")
    if _QUARANTINED_INTERACTIVE_OWNERSHIPS.get(key) is ownership:
        _QUARANTINED_INTERACTIVE_OWNERSHIPS.pop(key, None)
    return _QuarantineRecheckResult(True, "safely_reclaimed")


def _retain_quarantined_interactive_ownership(
    *,
    identity: BrowserProfileIdentity,
    display: str,
    display_lease: Any,
    profile_lease: Any,
    session: RawChromeOwnedSession | None,
    reason: str,
    set_interactive_access: Callable[[bool], Awaitable[None]],
    profile_process_ids: Callable[[int], Awaitable[tuple[int, ...]]],
    observability_logger: InteractiveConnectObservabilityLogger | None,
) -> None:
    key = str(identity.user_data_dir.expanduser().resolve(strict=False))
    _QUARANTINED_INTERACTIVE_OWNERSHIPS[key] = _QuarantinedInteractiveOwnership(
        identity=identity,
        display=str(display),
        display_lease=display_lease,
        profile_lease=profile_lease,
        session=session,
        reason=str(reason),
        set_interactive_access=set_interactive_access,
        profile_process_ids=profile_process_ids,
    )
    _emit_observability(
        observability_logger,
        "interactive_ownership_quarantined",
        retain_reason_category=_quarantine_retain_reason_category(reason),
    )


def _quarantine_retain_reason_category(reason: str) -> str:
    candidate = str(reason)
    if candidate in _QUARANTINE_RETAIN_REASON_CATEGORIES:
        return candidate
    return "unknown"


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


def configured_interactive_1688_profile_lock_wait_seconds() -> float:
    raw = getenv("SUPPLIER_1688_INTERACTIVE_PROFILE_LOCK_WAIT_SECONDS", "").strip()
    if not raw:
        return 0.0
    try:
        return _bounded_seconds(float(raw), maximum=_MAX_PROFILE_LOCK_WAIT_SECONDS)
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


def _emit_observability(
    observability_logger: InteractiveConnectObservabilityLogger | None,
    event: str,
    **fields: Any,
) -> None:
    if observability_logger is None:
        return
    try:
        observability_logger(str(event), dict(fields))
    except Exception:
        logger.info(
            "interactive_1688_connect_observability_failed event=%s error_category=logger_failure",
            event,
        )


def _safe_exception_type_name(error: BaseException) -> str:
    name = error.__class__.__name__
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
        return name
    return "Exception"


def _emit_manual_chrome_auth_evidence_if_changed(
    observability_logger: InteractiveConnectObservabilityLogger | None,
    *,
    evidence: Any,
    verification: ProductionAuthVerificationResult,
    inspection_diagnostics: dict[str, Any],
    previous_fields: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if observability_logger is None:
        return previous_fields
    try:
        fields = manual_interactive_auth_evidence_fields(
            evidence,
            verification,
            inspection_diagnostics=inspection_diagnostics,
        )
        if fields == previous_fields:
            return previous_fields
        _emit_observability(
            observability_logger,
            "manual_chrome_auth_evidence",
            **fields,
        )
        return fields
    except Exception:
        try:
            logger.info(
                "interactive_1688_connect_observability_failed event=manual_chrome_auth_evidence error_category=field_collection_failure"
            )
        except Exception:
            pass
        return previous_fields


def _emit_manual_shutdown_observability(
    observability_logger: InteractiveConnectObservabilityLogger | None,
    *,
    cleanup: dict[str, Any],
    exact_profile_processes_after_graceful_wait: int | None,
    elapsed_seconds: float | None,
    cleanup_result_category: str | None,
    fallback_cleanup: Any | None = None,
) -> None:
    if observability_logger is None:
        return
    try:
        if cleanup_result_category is None:
            forced_termination_used = bool(
                cleanup.get("forced_termination_used", False)
                or tuple(getattr(fallback_cleanup, "killed_process_ids", ()) or ())
            )
            cleanup_result_category = (
                "forced_cleanup"
                if forced_termination_used
                else str(cleanup.get("cleanup_result_category", "unknown"))
                if cleanup.get("cleanup_result_category", "unknown") != "unknown"
                else "graceful_cleanup"
            )
        fields = _manual_shutdown_fields(
            cleanup,
            exact_profile_processes_after_graceful_wait=(
                exact_profile_processes_after_graceful_wait
            ),
            elapsed_seconds=elapsed_seconds,
            cleanup_result_category=cleanup_result_category,
            fallback_cleanup=fallback_cleanup,
        )
    except Exception:
        logger.info(
            "interactive_1688_connect_observability_failed event=manual_chrome_shutdown_finished error_category=field_collection_failure"
        )
        return
    _emit_observability(
        observability_logger,
        "manual_chrome_shutdown_finished",
        **fields,
    )


def _manual_shutdown_fields(
    cleanup: dict[str, Any],
    *,
    exact_profile_processes_after_graceful_wait: int | None,
    elapsed_seconds: float | None,
    cleanup_result_category: str,
    fallback_cleanup: Any | None = None,
) -> dict[str, Any]:
    fallback_killed = tuple(
        getattr(fallback_cleanup, "killed_process_ids", ()) or ()
    )
    fallback_removed = tuple(
        getattr(fallback_cleanup, "removed_lock_files", ()) or ()
    )
    forced_count = int(
        cleanup.get("forced_terminated_process_count", 0) or 0
    ) + len(fallback_killed)
    after_graceful_quit = cleanup.get(
        "exact_profile_processes_after_graceful_quit"
    )
    driver_quit_succeeded = cleanup.get("driver_quit_succeeded")
    graceful_exit_observed = bool(
        driver_quit_succeeded is True
        and after_graceful_quit == 0
        and not forced_count
    )
    return {
        "driver_quit_succeeded": (
            driver_quit_succeeded
            if driver_quit_succeeded is not None
            else "unknown"
        ),
        "graceful_exit_observed": graceful_exit_observed,
        "exact_profile_processes_before": (
            cleanup.get("exact_profile_processes_before")
            if cleanup.get("exact_profile_processes_before") is not None
            else "unknown"
        ),
        "exact_profile_processes_after_graceful_quit": (
            after_graceful_quit
            if after_graceful_quit is not None
            else "unknown"
        ),
        "exact_profile_processes_after_graceful_wait": (
            exact_profile_processes_after_graceful_wait
            if exact_profile_processes_after_graceful_wait is not None
            else "unknown"
        ),
        "forced_termination_used": bool(forced_count),
        "forced_terminated_process_count": forced_count,
        "forced_terminated_process_count_category": _count_category(forced_count),
        "kill_escalation_used": (
            cleanup.get("kill_escalation_used")
            if cleanup.get("kill_escalation_used") is not None
            else "unknown"
        ),
        "lock_files_removed": int(
            cleanup.get("lock_files_removed", 0) or 0
        ) + len(fallback_removed),
        "elapsed_time_bucket": _elapsed_time_bucket(elapsed_seconds),
        "cleanup_result_category": cleanup_result_category,
    }


def _elapsed_time_bucket(value: float | None) -> str:
    if value is None:
        return "unknown"
    elapsed = max(0.0, float(value))
    if elapsed < 1.0:
        return "under_1s"
    if elapsed < 5.0:
        return "1_to_5s"
    if elapsed < 15.0:
        return "5_to_15s"
    return "15s_or_more"


def _count_category(value: int) -> str:
    count = max(0, int(value))
    if count == 0:
        return "zero"
    if count == 1:
        return "one"
    return "multiple"
