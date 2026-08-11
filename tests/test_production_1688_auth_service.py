from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.production_1688_auth_service as production_auth
from app.browser.profile_identity import resolve_browser_profile_identity
from app.browser.uc_profile_session import UcProfileSession
from app.db.models import Base, User1688AuthStatus
from app.db.repositories import (
    PRODUCTION_UC_VERIFIED_MARKER,
    get_user_1688_session,
    mark_user_1688_connected,
    mark_user_1688_reauth_required,
)
from app.services.production_1688_auth_service import (
    ProductionAuthEvidence,
    ProductionAuthVerificationResult,
    UcProductionAuthVerifier,
    apply_production_auth_verification,
    classify_production_auth_evidence,
)


@pytest.fixture
def commercial_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_DIRECTORY", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))
    return resolve_browser_profile_identity(42)


def test_strong_fresh_uc_workspace_evidence_is_connected(commercial_identity) -> None:
    result = classify_production_auth_evidence(
        commercial_identity,
        ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
        ),
    )

    assert result.production_connected is True
    assert result.reason == "buyer_workspace_authenticated"


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (
            ProductionAuthEvidence(
                current_url="https://login.1688.com/member/signin.htm",
                body_text="\u5bc6\u7801\u767b\u5f55",
                challenge_categories=("login_form",),
            ),
            "login_required",
        ),
        (
            ProductionAuthEvidence(
                current_url="https://login.taobao.com/",
                body_text="\u626b\u7801\u767b\u5f55",
                challenge_categories=("qr_login",),
            ),
            "qr_login",
        ),
    ],
)
def test_definitive_fresh_uc_login_evidence_requires_reauth(
    commercial_identity,
    evidence: ProductionAuthEvidence,
    reason: str,
) -> None:
    result = classify_production_auth_evidence(commercial_identity, evidence)

    assert result.status == "reauth_required"
    assert result.definitive_auth_loss is True
    assert result.reason == reason


@pytest.mark.parametrize(
    "evidence",
    [
        ProductionAuthEvidence(current_url="", body_text=""),
        ProductionAuthEvidence(current_url="https://work.1688.com/home", body_text="network timeout"),
        ProductionAuthEvidence(
            current_url="https://work.1688.com/home",
            body_text="security check",
            challenge_categories=("captcha",),
        ),
    ],
)
def test_unknown_network_or_security_evidence_is_inconclusive_not_reauth(
    commercial_identity,
    evidence: ProductionAuthEvidence,
) -> None:
    result = classify_production_auth_evidence(commercial_identity, evidence)

    assert result.status == "inconclusive"
    assert result.definitive_auth_loss is False


def test_uc_verifier_never_reads_playwright_storage_state(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    storage_path = commercial_identity.user_data_dir / "playwright_storage_state.json"
    storage_reads: list[Path] = []
    original_read_text = Path.read_text

    def guarded_read_text(path: Path, *args, **kwargs):
        if path == storage_path:
            storage_reads.append(path)
            raise AssertionError("UC verification must not read Playwright storage state")
        return original_read_text(path, *args, **kwargs)

    class FakeDriver:
        current_url = "https://work.1688.com/home"
        title = "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0"

        def get(self, _url: str) -> None:
            return None

        def find_element(self, _by: str, _value: str):
            return SimpleNamespace(text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355")

        def find_elements(self, _by: str, _value: str):
            return []

        def quit(self) -> None:
            return None

    class FakeFactory:
        def open(self, identity, **_kwargs):
            return UcProfileSession(identity=identity, driver=FakeDriver())

    class FakeLease:
        acquired = True

        def release(self) -> None:
            return None

    async def acquire(**_kwargs):
        return FakeLease()

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    verifier = UcProductionAuthVerifier(
        session_factory=FakeFactory(),  # type: ignore[arg-type]
        profile_lock_acquirer=acquire,
    )

    result = asyncio.run(verifier.verify(telegram_user_id=42))

    assert result.production_connected is True
    assert storage_reads == []


def test_playwright_only_result_cannot_promote_production_connected(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    writes: list[str] = []

    async def connected(**_kwargs):
        writes.append("connected")

    monkeypatch.setattr(production_auth, "mark_user_1688_connected", connected)
    untrusted = ProductionAuthVerificationResult(
        identity=commercial_identity,
        status="connected",
        reason="playwright_cold_success",
        evidence_category="playwright_storage_state",
        source="playwright",  # type: ignore[arg-type]
    )

    applied = asyncio.run(
        apply_production_auth_verification(
            telegram_user_id=42,
            verification=untrusted,
        )
    )

    assert applied.applied is False
    assert applied.status == "inconclusive"
    assert writes == []


def test_fresh_uc_result_promotes_connected(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    writes: list[tuple[int, object, bool]] = []

    async def connected(
        *,
        telegram_user_id: int,
        connected_at,
        production_verified: bool = False,
        session=None,
    ):
        writes.append((telegram_user_id, session, production_verified))

    monkeypatch.setattr(production_auth, "mark_user_1688_connected", connected)
    verification = ProductionAuthVerificationResult(
        identity=commercial_identity,
        status="connected",
        reason="buyer_workspace_authenticated",
        evidence_category="strong_buyer_workspace",
    )

    applied = asyncio.run(
        apply_production_auth_verification(
            telegram_user_id=42,
            verification=verification,
        )
    )

    assert applied.applied is True
    assert applied.status == "connected"
    assert writes == [(42, None, True)]


@pytest.mark.parametrize("reason", ["login_required", "qr_login"])
def test_definitive_uc_login_result_demotes_to_reauth_required(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
    reason: str,
) -> None:
    writes: list[str] = []

    async def reauth(**kwargs):
        writes.append(kwargs["reason"])

    monkeypatch.setattr(production_auth, "mark_user_1688_reauth_required", reauth)
    verification = ProductionAuthVerificationResult(
        identity=commercial_identity,
        status="reauth_required",
        reason=reason,
        evidence_category="definitive_login_challenge",
    )

    applied = asyncio.run(
        apply_production_auth_verification(
            telegram_user_id=42,
            verification=verification,
        )
    )

    assert applied.applied is True
    assert applied.status == "reauth_required"
    assert writes == [reason]


def test_infrastructure_failure_does_not_demote_connected(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    writes: list[str] = []

    async def forbidden(**_kwargs):
        writes.append("unexpected")

    monkeypatch.setattr(production_auth, "mark_user_1688_connected", forbidden)
    monkeypatch.setattr(production_auth, "mark_user_1688_reauth_required", forbidden)
    verification = ProductionAuthVerificationResult(
        identity=commercial_identity,
        status="inconclusive",
        reason="startup_failed",
        evidence_category="infrastructure_failure",
    )

    applied = asyncio.run(
        apply_production_auth_verification(
            telegram_user_id=42,
            verification=verification,
        )
    )

    assert applied.applied is False
    assert writes == []


def test_reauth_required_is_stored_without_schema_migration(
    commercial_identity,
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reauth.db'}")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with Session() as session:
            await mark_user_1688_connected(telegram_user_id=42, session=session)
            await mark_user_1688_reauth_required(
                telegram_user_id=42,
                reason="login_required",
                session=session,
            )
            await session.commit()
        async with Session() as session:
            stored = await get_user_1688_session(42, session=session)
        assert stored is not None
        assert stored.auth_status == User1688AuthStatus.REAUTH_REQUIRED.value
        assert stored.auth_completed_at is None
        assert stored.last_auth_error == "login_required"
        await engine.dispose()

    asyncio.run(scenario())


def test_production_uc_connected_marker_distinguishes_legacy_connected_row(
    commercial_identity,
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'verified.db'}")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with Session() as session:
            legacy = await mark_user_1688_connected(
                telegram_user_id=41,
                session=session,
            )
            verified = await mark_user_1688_connected(
                telegram_user_id=42,
                production_verified=True,
                session=session,
            )
            await session.commit()
        assert legacy.last_auth_error is None
        assert verified.last_auth_error == PRODUCTION_UC_VERIFIED_MARKER
        await engine.dispose()

    asyncio.run(scenario())


def test_auth_verifier_logs_only_categories_not_storage_secrets(
    commercial_identity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=production_auth.__name__)
    secret = "cookie=do-not-log token=also-secret"
    result = classify_production_auth_evidence(
        commercial_identity,
        ProductionAuthEvidence(
            current_url="https://work.1688.com/home?token=do-not-log",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text=f"\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355 {secret}",
        ),
    )
    production_auth.logger.info(
        "production_1688_auth_test status=%s reason=%s evidence=%s",
        result.status,
        result.reason,
        result.evidence_category,
    )

    assert "do-not-log" not in caplog.text
    assert "also-secret" not in caplog.text
