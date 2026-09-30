from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.production_1688_auth_service as production_auth
from app.browser.profile_identity import resolve_browser_profile_identity
from app.browser.uc_profile_session import (
    ProductionUcProfileSessionFactory,
    UcProfileSession,
)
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


def test_manual_uc_connected_diagnostics_show_all_current_positive_gates(
    commercial_identity,
) -> None:
    evidence = ProductionAuthEvidence(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text=(
            "\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u9000\u51fa\u767b\u5f55 \u6211\u76841688 "
            "\u4e70\u5bb6\u4e2d\u5fc3 \u6d88\u606f\u4e2d\u5fc3 \u6211\u7684\u8ba2\u5355 "
            "\u8ba2\u5355\u7ba1\u7406 \u5df2\u4e70\u5230\u7684\u8d27\u54c1"
        ),
    )
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(
        evidence,
        verification,
        inspection_diagnostics={"top_level_body_available": True},
    )

    assert fields["scheme_category"] == "https"
    assert fields["host_category"] == "work_1688"
    assert fields["path_category"] == "workspace_home"
    assert fields["approved_workspace_route"] is True
    assert fields["route_rejection_category"] == "none"
    assert fields["query_key_count"] == 0
    assert fields["query_keys_allowed"] is True
    assert fields["query_key_names"] == []
    assert fields["query_key_names_truncated"] is False
    assert fields["workspace_heading_present"] is True
    assert fields["workspace_title_present"] is True
    assert fields["workspace_heading_or_title_gate"] is True
    assert fields["authenticated_account_control_marker_count"] == 1
    assert fields["authenticated_top_navigation_marker_count"] == 1
    assert fields["buyer_navigation_marker_count"] == 2
    assert fields["order_dashboard_marker_count"] == 3
    assert fields["additional_authenticated_marker_gate"] is True
    assert fields["strict_workspace_gate"] is True
    assert fields["failed_positive_gates"] == ()
    assert fields["classifier_status"] == "connected"
    assert fields["classifier_reason"] == "buyer_workspace_authenticated"
    assert fields["production_connected"] is True
    assert fields["winning_negative_category"] == "none"


@pytest.mark.parametrize(
    ("evidence", "failed_gate"),
    [
        (
            ProductionAuthEvidence(
                current_url="https://work.1688.com/unapproved",
                page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
                body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688",
            ),
            "workspace_route",
        ),
        (
            ProductionAuthEvidence(
                current_url="https://work.1688.com/home",
                page_title="1688",
                body_text="\u6211\u76841688 \u6211\u7684\u8ba2\u5355",
            ),
            "workspace_heading_or_title",
        ),
        (
            ProductionAuthEvidence(
                current_url="https://work.1688.com/home",
                page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
                body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            ),
            "additional_authenticated_marker",
        ),
    ],
)
def test_manual_uc_diagnostics_identify_each_failed_positive_gate(
    commercial_identity,
    evidence: ProductionAuthEvidence,
    failed_gate: str,
) -> None:
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)

    assert failed_gate in fields["failed_positive_gates"]
    assert fields["classifier_status"] == "inconclusive"
    assert fields["production_connected"] is False


@pytest.mark.parametrize(
    ("evidence", "winning_category", "definitive_login", "security_challenge"),
    [
        (
            ProductionAuthEvidence(
                current_url="https://login.1688.com/member/signin.htm",
                challenge_categories=("login_required",),
            ),
            "login",
            True,
            False,
        ),
        (
            ProductionAuthEvidence(
                current_url="https://login.taobao.com/",
                challenge_categories=("qr_login",),
            ),
            "qr",
            True,
            False,
        ),
        (
            ProductionAuthEvidence(
                current_url="https://work.1688.com/home",
                challenge_categories=("captcha",),
            ),
            "security_challenge",
            False,
            True,
        ),
    ],
)
def test_manual_uc_diagnostics_preserve_winning_negative_category(
    commercial_identity,
    evidence: ProductionAuthEvidence,
    winning_category: str,
    definitive_login: bool,
    security_challenge: bool,
) -> None:
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)

    assert fields["winning_negative_category"] == winning_category
    assert fields["definitive_login_gate"] is definitive_login
    assert fields["security_challenge_gate"] is security_challenge
    assert fields["challenge_categories"] == evidence.challenge_categories


def test_manual_uc_diagnostics_never_expose_raw_auth_evidence(
    commercial_identity,
) -> None:
    query_secret = "token-value-do-not-log"
    body_secret = "cookie-value-do-not-log"
    account_identifier = "account-identifier-do-not-log"
    raw_url = f"https://work.1688.com/home?token={query_secret}"
    raw_body = (
        f"\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 {body_secret} {account_identifier}"
    )
    evidence = ProductionAuthEvidence(
        current_url=raw_url,
        page_title=f"1688-{account_identifier}",
        body_text=raw_body,
        challenge_categories=("anti_bot_risk_control",),
    )
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)
    serialized = json.dumps(fields, ensure_ascii=False)

    assert fields["query_keys_allowed"] is False
    assert fields["route_rejection_category"] == "query"
    assert fields["query_key_names"] == ["<sensitive_key>"]
    assert fields["query_key_names_truncated"] is False
    assert fields["surface_count_category"] == "unknown"
    assert fields["same_origin_frame_count_category"] == "unknown"
    assert fields["open_shadow_root_count_category"] == "unknown"
    assert query_secret not in serialized
    assert body_secret not in serialized
    assert account_identifier not in serialized
    assert raw_url not in serialized
    assert raw_body not in serialized
    assert "?token=" not in serialized


def test_manual_uc_query_key_names_are_sorted_and_value_free(
    commercial_identity,
) -> None:
    raw_query = "foo=1&bar=secret"
    raw_url = f"https://work.1688.com/home/page/index.htm?{raw_query}"
    evidence = ProductionAuthEvidence(current_url=raw_url)
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)
    query_diagnostic = {
        "query_key_names": fields["query_key_names"],
        "query_key_names_truncated": fields["query_key_names_truncated"],
    }
    serialized = json.dumps(query_diagnostic, ensure_ascii=False)

    assert fields["query_key_names"] == ["bar", "foo"]
    assert fields["query_key_names_truncated"] is False
    assert "1" not in serialized
    assert "secret" not in serialized
    assert "foo=1" not in serialized
    assert "bar=secret" not in serialized
    assert raw_query not in serialized
    assert raw_url not in serialized


def test_manual_uc_query_key_names_deduplicate_repeated_keys(
    commercial_identity,
) -> None:
    evidence = ProductionAuthEvidence(
        current_url="https://work.1688.com/home/page/index.htm?Foo=1&foo=2&BAR=3"
    )
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)

    assert fields["query_key_names"] == ["bar", "foo"]
    assert fields["query_key_names_truncated"] is False


def test_manual_uc_query_key_names_are_bounded_and_truncated(
    commercial_identity,
) -> None:
    query = "&".join(f"key{index:02d}=private-{index}" for index in range(12))
    evidence = ProductionAuthEvidence(
        current_url=f"https://work.1688.com/home/page/index.htm?{query}"
    )
    verification = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(evidence, verification)

    assert fields["query_key_names"] == [f"key{index:02d}" for index in range(10)]
    assert len(fields["query_key_names"]) == 10
    assert fields["query_key_names_truncated"] is True


def test_manual_uc_query_key_diagnostic_preserves_route_and_classifier_result(
    commercial_identity,
) -> None:
    evidence = ProductionAuthEvidence(
        current_url=(
            "https://work.1688.com/home/page/index.htm?foo=1&bar=secret"
        ),
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
    )
    classifier_before = classify_production_auth_evidence(commercial_identity, evidence)

    fields = production_auth.manual_uc_auth_evidence_fields(
        evidence,
        classifier_before,
    )
    classifier_after = classify_production_auth_evidence(commercial_identity, evidence)

    assert classifier_after == classifier_before
    assert classifier_after.status == "inconclusive"
    assert classifier_after.reason == "authenticated_state_unproven"
    assert fields["approved_workspace_route"] is False
    assert fields["route_rejection_category"] == "query"
    assert fields["query_keys_allowed"] is False
    assert fields["strict_workspace_gate"] is False


def test_query_key_helper_failure_preserves_existing_diagnostics_and_classifier(
    monkeypatch: pytest.MonkeyPatch,
    commercial_identity,
) -> None:
    evidence = ProductionAuthEvidence(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
    )
    classifier_before = classify_production_auth_evidence(commercial_identity, evidence)
    monkeypatch.setattr(
        production_auth,
        "_manual_uc_query_key_name_fields",
        lambda _value: (_ for _ in ()).throw(
            RuntimeError("synthetic query-key diagnostic failure")
        ),
    )

    fields = production_auth.manual_uc_auth_evidence_fields(
        evidence,
        classifier_before,
    )
    classifier_after = classify_production_auth_evidence(commercial_identity, evidence)

    assert classifier_after == classifier_before
    assert classifier_after.production_connected is True
    assert fields["approved_workspace_route"] is True
    assert fields["query_keys_allowed"] is True
    assert "query_key_names" not in fields
    assert "query_key_names_truncated" not in fields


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


class _ObservableDriver:
    def __init__(
        self,
        *,
        current_url: str,
        body_text: str = "",
        page_title: str = "",
        ready_state: str = "complete",
        display_error: bool = False,
    ) -> None:
        self.current_url = current_url
        self.title = page_title
        self.body_text = body_text
        self.ready_state = ready_state
        self.display_error = display_error
        self.display_calls = 0
        self.script_calls = 0

    def get(self, _url: str) -> None:
        return None

    def find_element(self, _by: str, _value: str):
        def is_displayed() -> bool:
            self.display_calls += 1
            if self.display_error:
                raise RuntimeError("synthetic visibility failure")
            return True

        return SimpleNamespace(text=self.body_text, is_displayed=is_displayed)

    def find_elements(self, _by: str, _value: str):
        return []

    def execute_script(self, _script: str):
        self.script_calls += 1
        return self.ready_state

    def quit(self) -> None:
        return None


def _run_observable_verifier(
    commercial_identity,
    driver: _ObservableDriver,
    *,
    actual_mode: str = "headless",
    observability_logger=None,
):
    events: list[tuple[str, dict[str, object]]] = []

    class Factory(ProductionUcProfileSessionFactory):
        def open(self, identity, **kwargs):
            diagnostics_observer = kwargs.get("diagnostics_observer")
            if diagnostics_observer is not None:
                diagnostics_observer(
                    "startup",
                    {
                        "requested_mode": "headless",
                        "actual_mode": actual_mode,
                        "startup_attempt_category": (
                            "primary_bot_options"
                            if actual_mode == "headless"
                            else "smoke_style_profile_fallback"
                        ),
                        "startup_attempt_count": (
                            1 if actual_mode == "headless" else 2
                        ),
                        "browser_major_category": "major_149",
                        "driver_major_category": "major_149",
                        "subprocess_mode": "subprocess",
                    },
                )
            return UcProfileSession(
                identity=identity,
                driver=driver,
            )

    class Lease:
        acquired = True

        def release(self) -> None:
            return None

    async def acquire(**_kwargs):
        return Lease()

    verifier = UcProductionAuthVerifier(
        session_factory=Factory(),  # type: ignore[arg-type]
        profile_lock_acquirer=acquire,
    )
    result = asyncio.run(
        verifier.verify(
            telegram_user_id=commercial_identity.telegram_user_id,
            observability_logger=(
                observability_logger
                or (lambda event, fields: events.append((event, fields)))
            ),
        )
    )
    return result, events


def test_fresh_verifier_logs_actual_fallback_headed_attempt(
    commercial_identity,
) -> None:
    result, events = _run_observable_verifier(
        commercial_identity,
        _ObservableDriver(
            current_url="https://work.1688.com/home",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
        ),
        actual_mode="headed",
    )

    started = dict(events)["fresh_production_uc_verification_started"]
    assert result.status == "connected"
    assert started["requested_mode"] == "headless"
    assert started["headed_headless"] == "headed"
    assert started["startup_attempt"] == "smoke_style_profile_fallback"
    assert started["same_canonical_profile"] is True


def test_observability_field_failure_does_not_change_auth_result(
    commercial_identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        production_auth,
        "production_auth_observability_fields",
        lambda _evidence: (_ for _ in ()).throw(RuntimeError("synthetic diagnostics failure")),
    )

    result, _events = _run_observable_verifier(
        commercial_identity,
        _ObservableDriver(
            current_url="https://work.1688.com/home",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
        ),
    )

    assert result.status == "connected"
    assert result.reason == "buyer_workspace_authenticated"


@pytest.mark.parametrize(
    ("url", "expected_trigger"),
    [
        ("https://login.1688.com/member/signin.htm", "top_level_login_1688_host"),
        ("https://login.taobao.com/member/login.jhtml", "top_level_login_taobao_host"),
    ],
)
def test_fresh_login_host_classification_logs_exact_categorical_trigger(
    commercial_identity,
    url: str,
    expected_trigger: str,
) -> None:
    result, events = _run_observable_verifier(
        commercial_identity,
        _ObservableDriver(current_url=url),
    )

    classification = dict(events)["production_auth_classification"]
    assert result.status == "reauth_required"
    assert result.reason == "login_required"
    assert expected_trigger in classification["definitive_trigger_categories"]


def test_body_login_trigger_and_simultaneous_workspace_evidence_are_safe(
    commercial_identity,
) -> None:
    secret_cookie = "cookie-value-do-not-log"
    secret_token = "token-value-do-not-log"
    raw_body = (
        "\u5bc6\u7801\u767b\u5f55 \u4e70\u5bb6\u5de5\u4f5c\u53f0 "
        f"\u6211\u76841688 \u6211\u7684\u8ba2\u5355 {secret_cookie}"
    )
    result, events = _run_observable_verifier(
        commercial_identity,
        _ObservableDriver(
            current_url=f"https://work.1688.com/home?token={secret_token}",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text=raw_body,
        ),
    )

    payloads = dict(events)
    classification = payloads["production_auth_classification"]
    evidence = payloads["fresh_production_uc_evidence"]
    serialized = json.dumps(events, ensure_ascii=False)
    assert result.status == "reauth_required"
    assert "login_ui_body_marker" in classification["definitive_trigger_categories"]
    assert classification["simultaneous_workspace_evidence"] is True
    assert evidence["document_ready_state"] == "unknown"
    assert evidence["content_completeness_category"] == "unknown"
    assert secret_cookie not in serialized
    assert secret_token not in serialized
    assert raw_body not in serialized
    assert "?token=" not in serialized


def test_body_visibility_failure_preserves_head_classifier_input(
    commercial_identity,
) -> None:
    body_text = "\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355"
    head_driver = _ObservableDriver(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text=body_text,
        display_error=True,
    )
    head_evidence = production_auth.inspect_uc_auth_evidence(head_driver)
    head_result = classify_production_auth_evidence(
        commercial_identity,
        head_evidence,
    )
    driver = _ObservableDriver(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text=body_text,
        display_error=True,
    )

    result, events = _run_observable_verifier(commercial_identity, driver)

    evidence = dict(events)["fresh_production_uc_evidence"]
    assert head_evidence.body_text == body_text
    assert head_driver.display_calls == 0
    assert result == head_result
    assert evidence["visible_content_category"] == "unknown"
    assert driver.display_calls == 1


def test_observability_logger_failure_does_not_change_auth_result(
    commercial_identity,
) -> None:
    def raise_from_logger(_event, _fields) -> None:
        raise RuntimeError("synthetic logger failure")

    result, _events = _run_observable_verifier(
        commercial_identity,
        _ObservableDriver(
            current_url="https://work.1688.com/home",
            page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
        ),
        observability_logger=raise_from_logger,
    )

    assert result.status == "connected"
    assert result.reason == "buyer_workspace_authenticated"


def test_no_observability_logger_keeps_head_inspection_calls(
    commercial_identity,
) -> None:
    driver = _ObservableDriver(
        current_url="https://work.1688.com/home",
        page_title="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        body_text="\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355",
    )

    class Factory:
        def open(self, identity, *, headless, version_main=None):
            del headless, version_main
            return UcProfileSession(identity=identity, driver=driver)

    class Lease:
        acquired = True

        def release(self) -> None:
            return None

    async def acquire(**_kwargs):
        return Lease()

    result = asyncio.run(
        UcProductionAuthVerifier(
            session_factory=Factory(),  # type: ignore[arg-type]
            profile_lock_acquirer=acquire,
        ).verify(telegram_user_id=commercial_identity.telegram_user_id)
    )

    assert result.status == "connected"
    assert driver.display_calls == 0
    assert driver.script_calls == 0
