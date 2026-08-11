from __future__ import annotations

import asyncio
import logging
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from os import getenv
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlparse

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
    source: Literal["uc"] = "uc"

    @property
    def production_connected(self) -> bool:
        return self.status == "connected" and self.source == "uc"

    @property
    def definitive_auth_loss(self) -> bool:
        return self.status == "reauth_required" and self.source == "uc"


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
    ) -> ProductionAuthVerificationResult:
        identity = resolve_browser_profile_identity(telegram_user_id)
        lease = await self._profile_lock_acquirer(
            telegram_user_id=telegram_user_id,
            wait_seconds=wait_seconds,
        )
        if not lease.acquired:
            return _result(identity, "inconclusive", "browser_profile_busy", "ownership_unavailable")
        try:
            return await asyncio.to_thread(self._verify_sync, identity, headless)
        finally:
            lease.release()

    def _verify_sync(
        self,
        identity: BrowserProfileIdentity,
        headless: bool,
    ) -> ProductionAuthVerificationResult:
        session: UcProfileSession | None = None
        stage = "startup"
        try:
            session = self._session_factory.open(
                identity,
                headless=headless,
                version_main=configured_uc_version_main(),
            )
            if session.identity != identity:
                return _result(identity, "inconclusive", "profile_identity_mismatch", "identity_mismatch")
            stage = "navigation"
            session.driver.get(self._verify_url)
            stage = "inspection"
            evidence = inspect_uc_auth_evidence(session.driver)
            result = classify_production_auth_evidence(identity, evidence)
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


def classify_production_auth_evidence(
    identity: BrowserProfileIdentity,
    evidence: ProductionAuthEvidence,
) -> ProductionAuthVerificationResult:
    compact_body = _compact(evidence.body_text)
    challenges = {str(item or "").strip().casefold() for item in evidence.challenge_categories}
    parsed = urlparse(str(evidence.current_url or "").strip())
    host = (parsed.hostname or "").casefold()

    non_login_challenges = challenges.difference(
        {"qr", "qr_login", "login_form", "login_required"}
    )
    if non_login_challenges:
        return _result(identity, "inconclusive", "active_security_challenge", "security_challenge")
    if challenges.intersection({"qr", "qr_login"}) or any(
        marker in compact_body for marker in _QR_LOGIN_MARKERS
    ):
        return _result(identity, "reauth_required", "qr_login", "definitive_login_challenge")
    if (
        "login_form" in challenges
        or host in {"login.1688.com", "login.taobao.com"}
        or any(marker in compact_body for marker in _LOGIN_UI_MARKERS)
    ):
        return _result(identity, "reauth_required", "login_required", "definitive_login_challenge")
    if challenges:
        return _result(identity, "inconclusive", "active_security_challenge", "security_challenge")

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
        return _result(identity, "connected", "buyer_workspace_authenticated", "strong_buyer_workspace")
    return _result(identity, "inconclusive", "authenticated_state_unproven", "unknown_page")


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


def inspect_uc_auth_evidence(driver: Any) -> ProductionAuthEvidence:
    from app.browser.hello_1688 import _visible_1688_challenge_categories

    current_url = str(getattr(driver, "current_url", "") or "")
    page_title = str(getattr(driver, "title", "") or "")
    body_text = ""
    try:
        body = driver.find_element("tag name", "body")
        body_text = str(getattr(body, "text", "") or "")
    except Exception:
        body_text = ""
    return ProductionAuthEvidence(
        current_url=current_url,
        page_title=page_title,
        body_text=body_text,
        challenge_categories=tuple(_visible_1688_challenge_categories(driver)),
    )


def _result(
    identity: BrowserProfileIdentity,
    status: ProductionAuthStatus,
    reason: str,
    evidence_category: str,
) -> ProductionAuthVerificationResult:
    return ProductionAuthVerificationResult(
        identity=identity,
        status=status,
        reason=reason,
        evidence_category=evidence_category,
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
