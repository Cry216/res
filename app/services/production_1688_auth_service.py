from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import parse_qsl, urlparse

from app.browser.profile_identity import BrowserProfileIdentity, resolve_browser_profile_identity
from app.browser.uc_profile_session import (
    ProductionUcProfileSessionFactory,
    UcProfileSession,
    UcProfileSessionFactory,
    configured_uc_version_main,
)
from app.db.repositories import mark_user_1688_connected, mark_user_1688_reauth_required
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.user_1688_session_service import mark_auth_session_connected


logger = logging.getLogger(__name__)

ProductionAuthStatus = Literal["connected", "reauth_required", "inconclusive"]
ProductionAuthSource = Literal["uc", "raw_chrome"]
ProductionAuthObservabilityLogger = Callable[[str, dict[str, Any]], None]
ProductionAuthInspectionObserver = Callable[[dict[str, Any]], None]

_LOGIN_UI_MARKERS = (
    "\u5bc6\u7801\u767b\u5f55",
    "\u77ed\u4fe1\u767b\u5f55",
    "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7",
    "\u626b\u7801\u767b\u5f55",
    "\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55",
    "\u8bf7\u5148\u767b\u5f55",
    "\u7acb\u5373\u767b\u5f55",
)
_QR_LOGIN_MARKERS = (
    "\u626b\u7801\u767b\u5f55",
    "\u4e8c\u7ef4\u7801\u5df2\u5931\u6548",
    "\u5237\u65b0\u4e8c\u7ef4\u7801",
)
_BUYER_WORKSPACE_TITLE_MARKER = "\u4e70\u5bb6\u5de5\u4f5c\u53f0"
_BUYER_WORKSPACE_ADDITIONAL_MARKERS = (
    "\u9000\u51fa\u767b\u5f55",
    "\u6211\u76841688",
    "\u6211\u7684\u8ba2\u5355",
    "\u8ba2\u5355\u7ba1\u7406",
    "\u5df2\u4e70\u5230\u7684\u8d27\u54c1",
    "\u4e70\u5bb6\u4e2d\u5fc3",
    "\u6d88\u606f\u4e2d\u5fc3",
)

# Fresh-login cold verification reads the buyer workspace right after
# driver.get(); the workspace is an SPA that keeps rendering after the load
# event, so an immediate read often finds no connected evidence and stalls
# every fresh /connect at workspace_verification_pending (prod 20.10).
RENDER_WAIT_DEFAULT_SECONDS = 15.0
RENDER_WAIT_MAX_SECONDS = 60.0
RENDER_WAIT_POLL_SECONDS = 0.5


def _render_wait_seconds() -> float:
    """PRODUCTION_AUTH_RENDER_WAIT_SECONDS: bounded render wait (0 disables)."""

    raw = str(getenv("PRODUCTION_AUTH_RENDER_WAIT_SECONDS", "") or "").strip()
    if not raw:
        return RENDER_WAIT_DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return RENDER_WAIT_DEFAULT_SECONDS
    return max(0.0, min(RENDER_WAIT_MAX_SECONDS, value))


def wait_for_workspace_render(
    driver: Any,
    *,
    deadline_seconds: float,
    poll_seconds: float = RENDER_WAIT_POLL_SECONDS,
) -> dict[str, Any]:
    """Wait (strictly bounded) until the verification page settles.

    Settled = the URL held stable across two consecutive reads with
    document.readyState 'complete' and a non-empty body.  Drivers without
    execute_script (test doubles) settle immediately.  Never raises: on any
    driver failure or deadline the normal evidence path runs with whatever
    has rendered so far — the wait can only add information, never remove it.
    """

    diagnostics: dict[str, Any] = {
        "wait_requested_seconds": deadline_seconds,
        "wait_reads": 0,
        "wait_outcome": "deadline",
    }
    if deadline_seconds <= 0:
        diagnostics["wait_outcome"] = "disabled"
        return diagnostics
    execute_script = getattr(driver, "execute_script", None)
    if not callable(execute_script):
        diagnostics["wait_outcome"] = "unsupported_driver"
        return diagnostics

    deadline = time.monotonic() + deadline_seconds
    last_url = ""
    stable_reads = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return diagnostics
        diagnostics["wait_reads"] = int(diagnostics["wait_reads"]) + 1
        try:
            url = str(getattr(driver, "current_url", "") or "")
            ready_state = str(execute_script("return document.readyState") or "")
            body_text = ""
            try:
                body_text = str(driver.find_element("tag name", "body").text or "")
            except Exception:
                body_text = ""
        except Exception as exc:
            diagnostics["wait_outcome"] = "driver_error"
            diagnostics["wait_error"] = type(exc).__name__
            return diagnostics
        body_chars = len(body_text.strip())
        diagnostics.update(
            {
                "last_url_host": (urlparse(url).netloc or "")[:80],
                "last_ready_state": ready_state,
                "last_body_chars": body_chars,
            }
        )
        if url == last_url and ready_state == "complete" and body_chars > 0:
            stable_reads += 1
            if stable_reads >= 2:
                diagnostics["wait_outcome"] = "settled"
                return diagnostics
        else:
            stable_reads = 0
        last_url = url
        time.sleep(min(poll_seconds, max(0.05, remaining)))


@dataclass(frozen=True, slots=True)
class ProductionAuthEvidence:
    current_url: str
    page_title: str = ""
    body_text: str = ""
    challenge_categories: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProductionAuthVerificationResult:
    identity: BrowserProfileIdentity
    status: ProductionAuthStatus
    reason: str
    evidence_category: str
    source: ProductionAuthSource = "uc"

    @property
    def production_connected(self) -> bool:
        return self.status == "connected" and self.source in {"uc", "raw_chrome"}

    @property
    def definitive_auth_loss(self) -> bool:
        return self.status == "reauth_required" and self.source in {"uc", "raw_chrome"}


@dataclass(frozen=True, slots=True)
class ProductionAuthApplyResult:
    applied: bool
    status: ProductionAuthStatus
    reason: str


class UcProductionAuthVerifier:
    """Fresh UC verification for the exact production browser profile."""

    def __init__(
        self,
        *,
        session_factory: UcProfileSessionFactory | ProductionUcProfileSessionFactory | None = None,
        profile_lock_acquirer: Callable[..., Awaitable[Any]] = acquire_1688_browser_profile_lock,
        verify_url: str | None = None,
    ) -> None:
        self._session_factory = session_factory or ProductionUcProfileSessionFactory()
        self._profile_lock_acquirer = profile_lock_acquirer
        self._verify_url = str(
            verify_url
            or getenv("SUPPLIER_1688_AUTH_VERIFY_URL", "").strip()
            or "https://work.1688.com/home"
        )

    async def verify(
        self,
        *,
        telegram_user_id: int,
        headless: bool = True,
        wait_seconds: float | None = 0,
        observability_logger: ProductionAuthObservabilityLogger | None = None,
    ) -> ProductionAuthVerificationResult:
        identity = resolve_browser_profile_identity(telegram_user_id)
        lease = await self._profile_lock_acquirer(
            telegram_user_id=telegram_user_id,
            wait_seconds=wait_seconds,
        )
        if not lease.acquired:
            return _result(identity, "inconclusive", "browser_profile_busy", "ownership_unavailable")
        try:
            if observability_logger is None:
                return await asyncio.to_thread(self._verify_sync, identity, headless)
            return await asyncio.to_thread(
                self._verify_sync,
                identity,
                headless,
                observability_logger,
            )
        finally:
            lease.release()

    def _verify_sync(
        self,
        identity: BrowserProfileIdentity,
        headless: bool,
        observability_logger: ProductionAuthObservabilityLogger | None = None,
    ) -> ProductionAuthVerificationResult:
        session: UcProfileSession | None = None
        stage = "startup"
        pending_observability: list[tuple[str, dict[str, Any]]] = []
        observability_field_failure_event: str | None = None
        try:
            session_diagnostics: dict[str, dict[str, Any]] = {}
            if observability_logger is not None and isinstance(
                self._session_factory,
                ProductionUcProfileSessionFactory,
            ):
                session = self._session_factory.open(
                    identity,
                    headless=headless,
                    version_main=configured_uc_version_main(),
                    diagnostics_observer=(
                        lambda category, fields: session_diagnostics.__setitem__(
                            category,
                            dict(fields),
                        )
                    ),
                )
            else:
                session = self._session_factory.open(
                    identity,
                    headless=headless,
                    version_main=configured_uc_version_main(),
                )
            if observability_logger is not None:
                try:
                    startup = session_diagnostics.get("startup", {})
                    verify_metadata = _safe_production_url_categories(self._verify_url)
                    pending_observability.append(
                        (
                            "fresh_production_uc_verification_started",
                            {
                                "same_canonical_profile": bool(
                                    session.identity == identity
                                    and session.identity.user_data_dir
                                    == identity.user_data_dir
                                    and session.identity.profile_directory
                                    == identity.profile_directory
                                ),
                                "requested_mode": startup.get(
                                    "requested_mode",
                                    "unknown",
                                ),
                                "headed_headless": startup.get(
                                    "actual_mode",
                                    "unknown",
                                ),
                                "startup_attempt": (
                                    startup.get(
                                        "startup_attempt_category",
                                        "unknown",
                                    )
                                ),
                                "startup_attempt_count": (
                                    startup.get("startup_attempt_count", 0)
                                ),
                                "verification_host_category": (
                                    verify_metadata["host_category"]
                                ),
                                "verification_path_category": (
                                    verify_metadata["path_category"]
                                ),
                                "browser_profile_directory": (
                                    identity.profile_directory
                                ),
                                "browser_category": identity.browser_category,
                                "browser_major_category": (
                                    startup.get(
                                        "browser_major_category",
                                        "unknown",
                                    )
                                ),
                                "driver_major_category": (
                                    startup.get(
                                        "driver_major_category",
                                        "unknown",
                                    )
                                ),
                                "subprocess_mode": startup.get(
                                    "subprocess_mode",
                                    "unknown",
                                ),
                            },
                        )
                    )
                except Exception:
                    observability_field_failure_event = (
                        "fresh_production_uc_verification_started"
                    )
            if session.identity != identity:
                return _result(identity, "inconclusive", "profile_identity_mismatch", "identity_mismatch")
            stage = "navigation"
            session.driver.get(self._verify_url)
            stage = "inspection"
            inspection_diagnostics: dict[str, Any] = {}
            if observability_logger is None:
                evidence = inspect_uc_auth_evidence(session.driver)
            else:
                evidence = inspect_uc_auth_evidence(
                    session.driver,
                    diagnostics_observer=inspection_diagnostics.update,
                )
            result = classify_production_auth_evidence(identity, evidence)
            if result.status != "connected":
                # Fresh logins race the workspace SPA render: the first read
                # can land before the buyer workspace has drawn anything, and
                # an immediate "not connected" used to stall every fresh
                # /connect at workspace_verification_pending (prod 20.10).
                # Wait bounded, read the evidence a second time, and let a
                # connected second read win; anything else keeps the first
                # classification.  Connected first reads never wait, so
                # already-verified flows keep their exact call footprint.
                render_diagnostics = wait_for_workspace_render(
                    session.driver,
                    deadline_seconds=_render_wait_seconds(),
                )
                if observability_logger is not None:
                    pending_observability.append(
                        ("fresh_production_uc_render_wait", render_diagnostics)
                    )
                if render_diagnostics.get("wait_outcome") not in {
                    "disabled",
                    "driver_error",
                    "unsupported_driver",
                }:
                    second_evidence = inspect_uc_auth_evidence(
                        session.driver,
                        diagnostics_observer=(
                            inspection_diagnostics.update
                            if observability_logger is not None
                            else None
                        ),
                    )
                    second_result = classify_production_auth_evidence(
                        identity, second_evidence
                    )
                    if second_result.status == "connected":
                        evidence = second_evidence
                        result = second_result
            if observability_logger is not None:
                try:
                    evidence_fields = production_auth_observability_fields(
                        evidence,
                        inspection_diagnostics=inspection_diagnostics,
                    )
                    pending_observability.append(
                        (
                            "fresh_production_uc_evidence",
                            {
                                **evidence_fields,
                                "current_classifier_evidence_category": (
                                    result.evidence_category
                                ),
                                "classifier_reason": result.reason,
                            },
                        )
                    )
                    trigger_categories = definitive_login_trigger_categories(evidence)
                    if result.reason == "login_required" and not trigger_categories:
                        trigger_categories = ("other_definitive_login_condition",)
                    pending_observability.append(
                        (
                            "production_auth_classification",
                            {
                                "status": result.status,
                                "reason": result.reason,
                                "evidence_category": result.evidence_category,
                                "definitive_trigger_categories": trigger_categories,
                                "simultaneous_workspace_evidence": evidence_fields[
                                    "simultaneous_login_and_workspace_evidence"
                                ],
                            },
                        )
                    )
                except Exception:
                    observability_field_failure_event = (
                        "production_auth_classification"
                    )
            logger.info(
                "production_1688_auth_verified user_id=%s status=%s reason=%s evidence=%s browser=%s profile_directory=%s",
                identity.telegram_user_id,
                result.status,
                result.reason,
                result.evidence_category,
                identity.browser_category,
                identity.profile_directory,
            )
            return result
        except Exception as exc:
            logger.info(
                "production_1688_auth_verification_inconclusive user_id=%s stage=%s error_category=%s",
                identity.telegram_user_id,
                stage,
                exc.__class__.__name__,
            )
            return _result(identity, "inconclusive", f"{stage}_failed", "infrastructure_failure")
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    logger.info(
                        "production_1688_auth_cleanup_failed user_id=%s error_category=driver_quit_failed",
                        identity.telegram_user_id,
                    )
            if observability_field_failure_event is not None:
                logger.info(
                    "production_1688_auth_observability_failed event=%s error_category=field_collection_failure",
                    observability_field_failure_event,
                )
            for event, fields in pending_observability:
                _emit_auth_observability(
                    observability_logger,
                    event,
                    **fields,
                )


def classify_production_auth_evidence(
    identity: BrowserProfileIdentity,
    evidence: ProductionAuthEvidence,
    *,
    source: ProductionAuthSource = "uc",
) -> ProductionAuthVerificationResult:
    compact_body = _compact(evidence.body_text)
    challenges = {str(item or "").strip().casefold() for item in evidence.challenge_categories}
    parsed = urlparse(str(evidence.current_url or "").strip())
    host = (parsed.hostname or "").casefold()

    non_login_challenges = challenges.difference(
        {"qr", "qr_login", "login_form", "login_required"}
    )
    if non_login_challenges:
        return _result(identity, "inconclusive", "active_security_challenge", "security_challenge", source=source)
    if challenges.intersection({"qr", "qr_login"}) or any(
        marker in compact_body for marker in _QR_LOGIN_MARKERS
    ):
        return _result(identity, "reauth_required", "qr_login", "definitive_login_challenge", source=source)
    if (
        "login_form" in challenges
        or host in {"login.1688.com", "login.taobao.com"}
        or any(marker in compact_body for marker in _LOGIN_UI_MARKERS)
    ):
        return _result(identity, "reauth_required", "login_required", "definitive_login_challenge", source=source)
    if challenges:
        return _result(identity, "inconclusive", "active_security_challenge", "security_challenge", source=source)

    heading_or_title = (
        _BUYER_WORKSPACE_TITLE_MARKER in compact_body
        or _is_strict_buyer_workspace_title(evidence.page_title)
    )
    additional_evidence = any(marker in compact_body for marker in _BUYER_WORKSPACE_ADDITIONAL_MARKERS)
    strict_workspace = bool(
        _is_approved_buyer_workspace_url(evidence.current_url)
        and heading_or_title
        and additional_evidence
    )
    if strict_workspace:
        return _result(identity, "connected", "buyer_workspace_authenticated", "strong_buyer_workspace", source=source)
    return _result(identity, "inconclusive", "authenticated_state_unproven", "unknown_page", source=source)


async def apply_production_auth_verification(
    *,
    telegram_user_id: int,
    verification: ProductionAuthVerificationResult,
    auth_session_id: int | None = None,
    session: Any | None = None,
    verified_at: datetime | None = None,
) -> ProductionAuthApplyResult:
    expected_identity = resolve_browser_profile_identity(telegram_user_id)
    if verification.source != "uc" or verification.identity != expected_identity:
        return ProductionAuthApplyResult(False, "inconclusive", "production_identity_mismatch")
    now = verified_at or datetime.now(timezone.utc)
    if verification.production_connected:
        if auth_session_id is not None:
            transition = await mark_auth_session_connected(
                auth_session_id=auth_session_id,
                completed_at=now,
                production_verified=True,
                session=session,
            )
            applied = bool(transition.applied)
        else:
            await mark_user_1688_connected(
                telegram_user_id=telegram_user_id,
                connected_at=now,
                production_verified=True,
                session=session,
            )
            applied = True
        return ProductionAuthApplyResult(applied, "connected", verification.reason)
    if verification.definitive_auth_loss:
        await mark_user_1688_reauth_required(
            telegram_user_id=telegram_user_id,
            reason=verification.reason,
            detected_at=now,
            session=session,
        )
        return ProductionAuthApplyResult(True, "reauth_required", verification.reason)
    return ProductionAuthApplyResult(False, "inconclusive", verification.reason)


def inspect_uc_auth_evidence(
    driver: Any,
    *,
    diagnostics_observer: ProductionAuthInspectionObserver | None = None,
) -> ProductionAuthEvidence:
    from app.browser.hello_1688 import _visible_1688_challenge_categories

    current_url = str(getattr(driver, "current_url", "") or "")
    page_title = str(getattr(driver, "title", "") or "")
    body_text = ""
    body: Any | None = None
    try:
        body = driver.find_element("tag name", "body")
        body_text = str(getattr(body, "text", "") or "")
    except Exception:
        body_text = ""
    challenge_categories = tuple(_visible_1688_challenge_categories(driver))
    evidence = ProductionAuthEvidence(
        current_url=current_url,
        page_title=page_title,
        body_text=body_text,
        challenge_categories=challenge_categories,
    )
    if diagnostics_observer is not None:
        visible_content_category = "body_unavailable" if body is None else "unknown"
        if body is not None:
            try:
                displayed = getattr(body, "is_displayed", None)
                body_visible = bool(displayed()) if callable(displayed) else None
                if body_visible is False:
                    visible_content_category = "body_hidden"
                elif body_visible is True and body_text.strip():
                    visible_content_category = "body_visible_nonempty"
                elif body_visible is True:
                    visible_content_category = "body_visible_empty"
            except Exception:
                visible_content_category = "unknown"
        try:
            diagnostics_observer(
                {
                    "document_ready_state": "unknown",
                    "top_level_body_available": body is not None,
                    "visible_content_category": visible_content_category,
                }
            )
        except Exception:
            logger.info(
                "production_1688_auth_observability_failed event=production_auth_inspection error_category=observer_failure"
            )
    return evidence


async def inspect_playwright_auth_evidence(
    page: Any,
    *,
    diagnostics_observer: ProductionAuthInspectionObserver | None = None,
) -> ProductionAuthEvidence:
    """Read the existing manual-auth evidence from a CDP-attached page."""

    from app.browser.hello_1688 import (
        _VISIBLE_1688_CHALLENGE_LOCATORS,
        _VISIBLE_1688_CHALLENGE_PRIORITY,
        _VISIBLE_1688_CHALLENGE_TRAVERSAL_SCRIPT,
        _looks_like_auth_url,
    )

    current_url = str(getattr(page, "url", "") or "")
    try:
        page_title = str(await page.title() or "")
    except Exception:
        page_title = ""

    body_text = ""
    body_available = False
    body_visible: bool | None = None
    try:
        body = page.locator("body")
        body_available = bool(await body.count())
        if body_available:
            body_text = str(await body.inner_text(timeout=2_000) or "")
            body_visible = bool(await body.is_visible())
    except Exception:
        body_text = ""

    if _looks_like_auth_url(current_url.casefold()):
        challenge_categories = ("login_required",)
    else:
        specs = [
            (category, [selector for _by, selector in locators])
            for category, locators in _VISIBLE_1688_CHALLENGE_LOCATORS
        ]
        wrapped_script = (
            "(payload) => (function() {"
            + _VISIBLE_1688_CHALLENGE_TRAVERSAL_SCRIPT
            + "}).apply(null, payload)"
        )
        try:
            raw = await page.evaluate(wrapped_script, [specs, False])
            observed = set(raw.get("categories") or ()) if isinstance(raw, dict) else set()
        except Exception:
            observed = set()
        challenge_categories = tuple(
            category
            for category in _VISIBLE_1688_CHALLENGE_PRIORITY
            if category in observed
        )

    if diagnostics_observer is not None:
        try:
            ready_state = str(
                await page.evaluate("() => document.readyState") or "unknown"
            ).casefold()
        except Exception:
            ready_state = "unknown"
        visible_content_category = (
            "body_unavailable"
            if not body_available
            else "body_hidden"
            if body_visible is False
            else "body_visible_nonempty"
            if body_visible is True and body_text.strip()
            else "body_visible_empty"
            if body_visible is True
            else "unknown"
        )
        try:
            diagnostics_observer(
                {
                    "document_ready_state": ready_state,
                    "top_level_body_available": body_available,
                    "visible_content_category": visible_content_category,
                }
            )
        except Exception:
            logger.info(
                "production_1688_auth_observability_failed event=production_auth_inspection error_category=observer_failure"
            )

    return ProductionAuthEvidence(
        current_url=current_url,
        page_title=page_title,
        body_text=body_text,
        challenge_categories=challenge_categories,
    )


def production_auth_observability_fields(
    evidence: ProductionAuthEvidence,
    *,
    inspection_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    diagnostics = dict(inspection_diagnostics or {})
    compact_body = _compact(evidence.body_text)
    compact_title = _compact(evidence.page_title)
    challenges = _safe_challenge_categories(evidence.challenge_categories)
    metadata = _safe_production_url_categories(evidence.current_url)
    login_body_marker_count = sum(
        1 for marker in _LOGIN_UI_MARKERS if marker in compact_body
    )
    qr_body_marker_count = sum(
        1 for marker in _QR_LOGIN_MARKERS if marker in compact_body
    )
    heading_count = int(_BUYER_WORKSPACE_TITLE_MARKER in compact_body) + int(
        _BUYER_WORKSPACE_TITLE_MARKER in compact_title
    )
    authenticated_navigation_marker_count = sum(
        1
        for marker in (
            "\u6211\u76841688",
            "\u4e70\u5bb6\u4e2d\u5fc3",
            "\u6d88\u606f\u4e2d\u5fc3",
        )
        if marker in compact_body
    )
    authenticated_account_control_marker_count = int(
        "\u9000\u51fa\u767b\u5f55" in compact_body
    )
    order_dashboard_marker_count = sum(
        1
        for marker in (
            "\u6211\u7684\u8ba2\u5355",
            "\u8ba2\u5355\u7ba1\u7406",
            "\u5df2\u4e70\u5230\u7684\u8d27\u54c1",
        )
        if marker in compact_body
    )
    workspace_authenticated_marker_count = (
        authenticated_navigation_marker_count
        + authenticated_account_control_marker_count
        + order_dashboard_marker_count
    )
    workspace_evidence_present = bool(
        heading_count and workspace_authenticated_marker_count
    )
    trigger_categories = definitive_login_trigger_categories(evidence)
    login_evidence_present = bool(
        trigger_categories
        or qr_body_marker_count
        or set(challenges).intersection({"qr", "qr_login"})
    )
    ready_state = str(
        diagnostics.get("document_ready_state") or "unknown"
    ).casefold()
    if ready_state not in {"loading", "interactive", "complete"}:
        ready_state = "unknown"
    visible_category = str(
        diagnostics.get("visible_content_category") or "unknown"
    ).casefold()
    if visible_category not in {
        "body_hidden",
        "body_visible_nonempty",
        "body_visible_empty",
        "body_unavailable",
    }:
        visible_category = "unknown"
    if ready_state == "complete" and visible_category == "body_visible_nonempty":
        completeness_category = "complete_visible_content"
    elif ready_state in {"loading", "interactive"}:
        completeness_category = "transient_document"
    elif visible_category in {"body_visible_empty", "body_unavailable"}:
        completeness_category = "incomplete_content"
    else:
        completeness_category = "unknown"
    login_marker_categories = tuple(
        category
        for category, present in (
            ("login_form_challenge", "login_form" in challenges),
            ("qr_login_challenge", bool(set(challenges).intersection({"qr", "qr_login"}))),
            ("login_ui_body_marker", login_body_marker_count > 0),
            ("qr_login_body_marker", qr_body_marker_count > 0),
        )
        if present
    )
    workspace_marker_categories = tuple(
        category
        for category, present in (
            ("workspace_title_or_heading", heading_count > 0),
            ("authenticated_navigation", authenticated_navigation_marker_count > 0),
            ("authenticated_account_control", authenticated_account_control_marker_count > 0),
            ("order_dashboard", order_dashboard_marker_count > 0),
        )
        if present
    )
    return {
        "final_host_category": metadata["host_category"],
        "final_path_category": metadata["path_category"],
        "title_category": _production_title_category(evidence.page_title),
        "document_ready_state": ready_state,
        "visible_content_category": visible_category,
        "content_completeness_category": completeness_category,
        "challenge_categories": challenges,
        "login_marker_categories": login_marker_categories,
        "login_marker_count": len(login_marker_categories),
        "login_marker_count_category": _count_category(len(login_marker_categories)),
        "workspace_title_heading_marker_count": heading_count,
        "workspace_title_heading_marker_count_category": _count_category(heading_count),
        "workspace_marker_categories": workspace_marker_categories,
        "authenticated_navigation_marker_count": authenticated_navigation_marker_count,
        "authenticated_navigation_marker_count_category": _count_category(
            authenticated_navigation_marker_count
        ),
        "authenticated_account_control_marker_count": (
            authenticated_account_control_marker_count
        ),
        "authenticated_account_control_marker_count_category": _count_category(
            authenticated_account_control_marker_count
        ),
        "order_dashboard_marker_count": order_dashboard_marker_count,
        "order_dashboard_marker_count_category": _count_category(
            order_dashboard_marker_count
        ),
        "simultaneous_login_and_workspace_evidence": bool(
            login_evidence_present and workspace_evidence_present
        ),
    }


def manual_uc_auth_evidence_fields(
    evidence: ProductionAuthEvidence,
    verification: ProductionAuthVerificationResult,
    *,
    inspection_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project current classifier evidence into privacy-safe diagnostic gates.

    The supplied ``verification`` remains the authoritative classifier decision.
    This helper performs no browser reads and does not reclassify or mutate the
    evidence used by the auth flow.
    """

    diagnostics = dict(inspection_diagnostics or {})
    compact_body = _compact(evidence.body_text)
    route_fields = _manual_uc_route_diagnostic_fields(evidence.current_url)

    workspace_heading_present = _BUYER_WORKSPACE_TITLE_MARKER in compact_body
    workspace_title_present = _is_strict_buyer_workspace_title(evidence.page_title)
    workspace_heading_or_title_gate = bool(
        workspace_heading_present or workspace_title_present
    )
    authenticated_account_control_marker_count = int(
        "\u9000\u51fa\u767b\u5f55" in compact_body
    )
    authenticated_top_navigation_marker_count = int(
        "\u6211\u76841688" in compact_body
    )
    buyer_navigation_marker_count = sum(
        1
        for marker in (
            "\u4e70\u5bb6\u4e2d\u5fc3",
            "\u6d88\u606f\u4e2d\u5fc3",
        )
        if marker in compact_body
    )
    order_dashboard_marker_count = sum(
        1
        for marker in (
            "\u6211\u7684\u8ba2\u5355",
            "\u8ba2\u5355\u7ba1\u7406",
            "\u5df2\u4e70\u5230\u7684\u8d27\u54c1",
        )
        if marker in compact_body
    )
    additional_authenticated_marker_gate = any(
        marker in compact_body for marker in _BUYER_WORKSPACE_ADDITIONAL_MARKERS
    )
    approved_workspace_route = route_fields["approved_workspace_route"]
    strict_workspace_gate = bool(
        approved_workspace_route is True
        and workspace_heading_or_title_gate
        and additional_authenticated_marker_gate
    )
    failed_positive_gates = tuple(
        name
        for name, passed in (
            ("workspace_route", approved_workspace_route),
            ("workspace_heading_or_title", workspace_heading_or_title_gate),
            (
                "additional_authenticated_marker",
                additional_authenticated_marker_gate,
            ),
        )
        if passed is False
    )

    ready_state = str(
        diagnostics.get("document_ready_state") or "unknown"
    ).casefold()
    if ready_state not in {"loading", "interactive", "complete"}:
        ready_state = "unknown"
    body_available_value = diagnostics.get("top_level_body_available")
    if isinstance(body_available_value, bool):
        top_level_body_available: bool | str = body_available_value
    elif evidence.body_text:
        top_level_body_available = True
    else:
        top_level_body_available = "unknown"
    if top_level_body_available is False or (
        top_level_body_available == "unknown" and not evidence.body_text
    ):
        body_length_category = "unknown"
    else:
        body_length_category = _manual_uc_body_length_category(evidence.body_text)

    return {
        **route_fields,
        "document_ready_category": ready_state,
        "top_level_body_available": top_level_body_available,
        "top_level_body_length_category": body_length_category,
        "workspace_heading_present": workspace_heading_present,
        "workspace_title_present": workspace_title_present,
        "workspace_heading_or_title_gate": workspace_heading_or_title_gate,
        "authenticated_account_control_marker_count": (
            authenticated_account_control_marker_count
        ),
        "authenticated_top_navigation_marker_count": (
            authenticated_top_navigation_marker_count
        ),
        "buyer_navigation_marker_count": buyer_navigation_marker_count,
        "order_dashboard_marker_count": order_dashboard_marker_count,
        "additional_authenticated_marker_gate": (
            additional_authenticated_marker_gate
        ),
        "strict_workspace_gate": strict_workspace_gate,
        "challenge_categories": _safe_challenge_categories(
            evidence.challenge_categories
        ),
        "definitive_login_gate": verification.definitive_auth_loss,
        "security_challenge_gate": bool(
            verification.reason == "active_security_challenge"
            or verification.evidence_category == "security_challenge"
        ),
        "classifier_status": verification.status,
        "classifier_reason": verification.reason,
        "production_connected": verification.production_connected,
        "failed_positive_gates": failed_positive_gates,
        "winning_negative_category": _manual_uc_winning_negative_category(
            verification
        ),
        "surface_count_category": "unknown",
        "same_origin_frame_count_category": "unknown",
        "open_shadow_root_count_category": "unknown",
        "positive_marker_surface_categories": ("unknown",),
    }


def definitive_login_trigger_categories(
    evidence: ProductionAuthEvidence,
) -> tuple[str, ...]:
    compact_body = _compact(evidence.body_text)
    challenges = {
        str(item or "").strip().casefold() for item in evidence.challenge_categories
    }
    host = (urlparse(str(evidence.current_url or "").strip()).hostname or "").casefold()
    categories: list[str] = []
    if host == "login.1688.com":
        categories.append("top_level_login_1688_host")
    if host == "login.taobao.com":
        categories.append("top_level_login_taobao_host")
    if "login_form" in challenges:
        categories.append("login_form_challenge")
    if any(marker in compact_body for marker in _LOGIN_UI_MARKERS):
        categories.append("login_ui_body_marker")
    return tuple(categories)


def _emit_auth_observability(
    observability_logger: ProductionAuthObservabilityLogger | None,
    event: str,
    **fields: Any,
) -> None:
    if observability_logger is None:
        return
    try:
        observability_logger(str(event), dict(fields))
    except Exception:
        logger.info(
            "production_1688_auth_observability_failed event=%s error_category=logger_failure",
            event,
        )


def _safe_challenge_categories(values: tuple[str, ...]) -> tuple[str, ...]:
    allowed = {
        "account_restriction",
        "anti_bot_risk_control",
        "captcha",
        "identity_verification",
        "login_form",
        "login_required",
        "phone_sms_confirmation",
        "qr",
        "qr_login",
        "security_verification",
        "slider",
    }
    normalized = {
        str(item or "").strip().casefold() for item in values if str(item or "").strip()
    }
    categories = {item if item in allowed else "other_challenge" for item in normalized}
    return tuple(sorted(categories))


def _manual_uc_route_diagnostic_fields(value: str) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "scheme_category": "unknown",
        "host_category": "unknown",
        "path_category": "unknown",
        "approved_workspace_route": "unknown",
        "route_rejection_category": "unknown",
        "query_key_count": "unknown",
        "query_keys_allowed": "unknown",
    }
    try:
        fields.update(_manual_uc_query_key_name_fields(value))
    except Exception:
        pass
    try:
        from app.services.user_1688_auth_browser_service import (
            _work_1688_buyer_workspace_route_rule,
        )

        raw_url = str(value or "").strip()
        parsed = urlparse(raw_url)
        scheme = str(parsed.scheme or "").casefold()
        host = (parsed.hostname or "").casefold()
        fields["scheme_category"] = (
            "https" if scheme == "https" else "other" if scheme else "unknown"
        )
        if host == "work.1688.com":
            fields["host_category"] = "work_1688"
        elif host == "login.1688.com":
            fields["host_category"] = "login_1688"
        elif host == "login.taobao.com":
            fields["host_category"] = "login_taobao"
        elif host == "1688.com" or host.endswith(".1688.com"):
            fields["host_category"] = "other_1688"
        elif host:
            fields["host_category"] = "other"

        route_rule = _work_1688_buyer_workspace_route_rule(raw_url)
        canonical_path = str(route_rule.canonical_path or "").casefold()
        fields["path_category"] = {
            "/": "workspace_root",
            "/home": "workspace_home",
            "/home/index.htm": "workspace_home_index",
            "/home/page/index.htm": "workspace_page_index",
        }.get(canonical_path, "other" if raw_url else "unknown")
        fields["approved_workspace_route"] = bool(route_rule.accepted)
        rejection_category = _manual_uc_route_rejection_category(
            str(route_rule.rejection_category or "")
        )
        fields["route_rejection_category"] = rejection_category
        if route_rule.accepted:
            fields["query_key_count"] = max(
                0,
                int(route_rule.query_parameter_count),
            )
            fields["query_keys_allowed"] = True
        elif rejection_category == "query":
            malformed_query = str(route_rule.rejection_category or "") in {
                "rejected_malformed_query",
            }
            fields["query_key_count"] = (
                "unknown"
                if malformed_query
                else max(0, int(route_rule.query_parameter_count))
            )
            fields["query_keys_allowed"] = False
    except Exception:
        return fields
    return fields


def _manual_uc_query_key_name_fields(value: str) -> dict[str, Any]:
    """Return bounded query-key names without retaining or inspecting values."""

    from app.services.security.sanitizer import sanitize_text
    from app.services.user_1688_auth_browser_service import (
        _SENSITIVE_URL_KEY_PARTS,
    )

    parsed = urlparse(str(value or "").strip())
    normalized_keys = sorted(
        {
            str(raw_key or "").casefold()
            for raw_key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        }
    )
    query_key_names: list[str] = []
    for key in normalized_keys:
        sanitized_key = sanitize_text(key, max_length=None)
        emitted_key = (
            "<sensitive_key>"
            if any(part in key for part in _SENSITIVE_URL_KEY_PARTS)
            or sanitized_key != key
            else key
        )
        if emitted_key not in query_key_names:
            query_key_names.append(emitted_key)
    return {
        "query_key_names": sorted(query_key_names)[:10],
        "query_key_names_truncated": len(normalized_keys) > 10,
    }


def _manual_uc_route_rejection_category(value: str) -> str:
    category = str(value or "").casefold()
    if category == "accepted":
        return "none"
    if category == "rejected_non_https":
        return "scheme"
    if category in {
        "rejected_credentials_or_port",
        "rejected_invalid_port",
        "rejected_unapproved_host",
    }:
        return "host"
    if category == "rejected_unapproved_path":
        return "path"
    if category.startswith("rejected_") and (
        "query" in category or category == "rejected_fragment_or_params"
    ):
        return "query"
    return "unknown"


def _manual_uc_body_length_category(value: str) -> str:
    length = len(str(value or ""))
    if length == 0:
        return "empty"
    if length <= 64:
        return "tiny"
    if length <= 512:
        return "small"
    if length <= 4096:
        return "medium"
    return "large"


def _manual_uc_winning_negative_category(
    verification: ProductionAuthVerificationResult,
) -> str:
    if verification.reason == "qr_login":
        return "qr"
    if verification.reason == "login_required":
        return "login"
    if (
        verification.reason == "active_security_challenge"
        or verification.evidence_category == "security_challenge"
    ):
        return "security_challenge"
    if verification.status == "reauth_required":
        return "unknown"
    return "none"


def _safe_production_url_categories(value: str) -> dict[str, str]:
    parsed = urlparse(str(value or "").strip())
    host = (parsed.hostname or "").casefold()
    path = str(parsed.path or "/").casefold()
    if host == "work.1688.com":
        host_category = "work_1688"
        path_category = "buyer_workspace" if _is_approved_buyer_workspace_url(value) else "other_workspace_route"
    elif host == "login.1688.com":
        host_category = "login_1688"
        path_category = "login_entry"
    elif host == "login.taobao.com":
        host_category = "login_taobao"
        path_category = "login_entry"
    elif host.endswith(".1688.com") or host == "1688.com":
        host_category = "other_1688"
        path_category = "root" if path in {"", "/"} else "other_1688_route"
    elif not host:
        host_category = "missing"
        path_category = "missing"
    else:
        host_category = "external"
        path_category = "external"
    return {"host_category": host_category, "path_category": path_category}


def _production_title_category(value: str) -> str:
    compact = _compact(value)
    if not compact:
        return "empty"
    if _BUYER_WORKSPACE_TITLE_MARKER in compact:
        return "buyer_workspace"
    if any(marker in compact for marker in _LOGIN_UI_MARKERS):
        return "login_ui"
    return "other_nonempty"


def _count_category(value: int) -> str:
    count = max(0, int(value))
    if count == 0:
        return "zero"
    if count == 1:
        return "one"
    return "multiple"


def _result(
    identity: BrowserProfileIdentity,
    status: ProductionAuthStatus,
    reason: str,
    evidence_category: str,
    *,
    source: ProductionAuthSource = "uc",
) -> ProductionAuthVerificationResult:
    return ProductionAuthVerificationResult(
        identity=identity,
        status=status,
        reason=reason,
        evidence_category=evidence_category,
        source=source,
    )


def _compact(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()


def _is_approved_buyer_workspace_url(value: str) -> bool:
    from app.services.user_1688_auth_browser_service import (
        _work_1688_buyer_workspace_route_rule,
    )

    return bool(_work_1688_buyer_workspace_route_rule(value).accepted)


def _is_strict_buyer_workspace_title(value: str) -> bool:
    from app.services.user_1688_auth_browser_service import _is_buyer_workspace_title

    return bool(_is_buyer_workspace_title(value))
