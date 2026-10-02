from __future__ import annotations

import asyncio
import hashlib
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.repositories as repositories_module
import app.services.send_1688_reply_service as send_service_module
from app.db.milestone_1a_migration import apply_milestone_1a_migration
from app.db.models import Base, NegotiationTask, NegotiationTaskStatus, User, User1688AuthStatus
from app.db.repositories import (
    Pending1688SendClaim,
    claim_approved_pending_1688_send,
    create_negotiation_task,
    get_effective_negotiation_autonomy_mode,
    get_pending_1688_reply_suggestion,
    issue_pending_1688_send_approval,
    list_unresolved_pending_1688_send_claims,
    mark_pending_1688_reply_sent,
    mark_user_1688_connected,
    save_pending_1688_reply_suggestion,
    set_task_negotiation_autonomy_mode_override,
    set_user_negotiation_autonomy_mode,
)
from app.services.negotiation_1688_first_message_service import NegotiationFirstMessageService
from app.services.negotiation_send_policy import evaluate_1688_send_policy, resolve_effective_autonomy_mode
from app.services.send_1688_reply_service import Send1688ReplyOutcome, Send1688ReplyService
from app.services.supplier_message_planner import parse_strict_1688_product_identity
from app.services.check_1688_reply_service import Check1688ReplyOutcome
from app.services.watch_1688_reply_service import Watch1688ReplyService
from src.services.negotiator_agent import SupplierNegotiatorAgent


ROOT = Path(__file__).resolve().parents[1]


def _run_async(test):
    @wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return wrapper


async def _test_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/policy.db")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await apply_milestone_1a_migration(engine)
    monkeypatch.setattr(repositories_module, "AsyncSessionLocal", session_factory)
    return engine


async def _set_canonical_state_revision(*, task_id: int, revision: int = 1) -> None:
    async with repositories_module.AsyncSessionLocal() as session:
        task = await session.get(NegotiationTask, task_id)
        assert task is not None
        task.negotiation_memory_json = {
            "schema_version": 2,
            "task_id": task_id,
            "revision": revision,
            "negotiation_status": "needs_clarification",
            "recommendation": "Canonical test follow-up.",
        }
        await session.commit()


@_run_async
async def test_modes_default_to_manual_and_task_override_is_deterministic(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=101,
            supplier_url="https://detail.1688.com/offer/123.html",
            conditions="100 pcs",
            status=NegotiationTaskStatus.NEEDS_REVIEW,
        )
        assert (await get_effective_negotiation_autonomy_mode(telegram_user_id=101)).mode == "manual"
        assert (await get_effective_negotiation_autonomy_mode(telegram_user_id=101, task_id=task.task_id)).mode == "manual"

        assert (await set_user_negotiation_autonomy_mode(telegram_user_id=101, mode="assisted")).mode == "assisted"
        assert (await get_effective_negotiation_autonomy_mode(telegram_user_id=101, task_id=task.task_id)).mode == "assisted"

        assert (
            await set_task_negotiation_autonomy_mode_override(
                task_id=task.task_id,
                telegram_user_id=101,
                mode="autopilot",
            )
        ).mode == "autopilot"
        assert (
            await set_task_negotiation_autonomy_mode_override(
                task_id=task.task_id,
                telegram_user_id=101,
                mode="not-a-mode",
            )
        ).mode == "manual"
    finally:
        await engine.dispose()


@_run_async
async def test_explicit_schema_migration_adds_manual_mode_and_send_claim_columns(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/legacy.db")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id BIGINT NOT NULL, username VARCHAR(255))"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE negotiation_tasks (task_id INTEGER PRIMARY KEY, telegram_user_id BIGINT NOT NULL, supplier_url TEXT NOT NULL, conditions TEXT NOT NULL, status VARCHAR(50) NOT NULL, auto_1688_enabled BOOLEAN DEFAULT 0)"
            )
        await apply_milestone_1a_migration(engine)
        async with engine.connect() as connection:
            user_columns = {column["name"] for column in await connection.run_sync(lambda conn: __import__("sqlalchemy").inspect(conn).get_columns("users"))}
            task_columns = {column["name"] for column in await connection.run_sync(lambda conn: __import__("sqlalchemy").inspect(conn).get_columns("negotiation_tasks"))}
        assert "negotiation_autonomy_mode" in user_columns
        assert {"autonomy_mode_override", "pending_draft_revision", "pending_approval_token_hash", "pending_send_claim_token"} <= task_columns
    finally:
        await engine.dispose()


def test_all_modes_remain_approval_required_while_auto_feature_is_closed() -> None:
    for mode in ("manual", "assisted", "autopilot", "unknown"):
        resolution = resolve_effective_autonomy_mode(user_default_mode=mode, task_override_mode=None)
        decision = evaluate_1688_send_policy(
            user_default_mode=resolution.mode,
            task_override_mode=None,
            is_auto_send=True,
        )
        assert decision.status == "approval_required"
        assert decision.auto_authorized is False
        assert decision.approval_required is True


def test_invalid_null_and_unknown_modes_fail_closed_to_manual() -> None:
    for value in (None, "", "unknown", " automatic ", object()):
        resolution = resolve_effective_autonomy_mode(
            user_default_mode=value,
            task_override_mode=None,
        )
        assert resolution.mode == "manual"
        assert resolution.fell_back_to_manual is True


def test_exact_utf8_approval_hash_distinguishes_every_text_change() -> None:
    drafts = (
        "A B",
        "A  B",
        "A\nB",
        " A B",
        "A B ",
        "Ａ B",
        "A，B",
        "A,B",
    )
    hashes = {
        repositories_module._pending_draft_hash(task_id=1, revision=1, text=draft)
        for draft in drafts
    }
    assert len(hashes) == len(drafts)
    for draft in drafts:
        assert repositories_module._pending_draft_hash(
            task_id=999,
            revision=77,
            text=draft,
        ) == hashlib.sha256(draft.encode("utf-8")).hexdigest()


@_run_async
async def test_draft_replacement_invalidates_approval_and_atomic_claim_is_single_use(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=102,
            supplier_url="https://detail.1688.com/offer/456.html",
            conditions="100 pcs",
            supplier_chat_url="https://air.1688.com/def_cbu_web_im.htm?offerId=456",
            status=NegotiationTaskStatus.SENT,
        )
        await _set_canonical_state_revision(task_id=task.task_id)
        first = await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=102,
            suggested_reply_text="你好，请问价格是多少？",
            supplier_message_hash="supplier-1",
            canonical_state_revision=1,
        )
        approval = await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=102)
        assert approval is not None

        replaced = await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=102,
            suggested_reply_text="你好，请问100件的价格是多少？",
            supplier_message_hash="supplier-2",
            canonical_state_revision=1,
        )
        assert replaced["draft_revision"] > first["draft_revision"]
        assert (
            await claim_approved_pending_1688_send(
                task_id=task.task_id,
                telegram_user_id=102,
                draft_revision=approval.draft_revision,
                draft_hash=approval.draft_hash,
                approval_token=approval.approval_token,
            )
        ) is None

        fresh_approval = await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=102)
        assert fresh_approval is not None
        claims = await asyncio.gather(
            *[
                claim_approved_pending_1688_send(
                    task_id=task.task_id,
                    telegram_user_id=102,
                    draft_revision=fresh_approval.draft_revision,
                    draft_hash=fresh_approval.draft_hash,
                    approval_token=fresh_approval.approval_token,
                )
                for _ in range(2)
            ]
        )
        claim = next(item for item in claims if item is not None)
        assert sum(item is not None for item in claims) == 1
        assert await mark_pending_1688_reply_sent(
            task_id=task.task_id,
            telegram_user_id=102,
            outgoing_message_hash="outgoing-1",
            outgoing_message_text=replaced["suggested_reply_text"],
            claim_token=claim.claim_token,
        )
        _, pending = await get_pending_1688_reply_suggestion(task_id=task.task_id, telegram_user_id=102)
        assert pending["sent"] is True
    finally:
        await engine.dispose()


class _ExplodingFirstContactSender:
    async def send_first_contact_message_for_url(self, **kwargs):
        raise AssertionError("draft generation must not send, type, or open a browser")


@_run_async
async def test_first_contact_is_saved_as_a_draft_without_using_sender(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        outcome = await NegotiationFirstMessageService(sender=_ExplodingFirstContactSender()).send_first_message(
            telegram_id=103,
            username="buyer",
            product_url="https://detail.1688.com/offer/789.html",
            instruction="100 pcs, price and delivery",
        )
        assert outcome.status == NegotiationTaskStatus.NEEDS_REVIEW.value
        assert outcome.last_error == "approval_required"
        _, pending = await get_pending_1688_reply_suggestion(task_id=outcome.task_id, telegram_user_id=103)
        assert pending["draft_kind"] == "initial_contact"
        assert pending["sent"] is False
    finally:
        await engine.dispose()


class _ExactSuccessSender:
    def __init__(self) -> None:
        self.calls = 0

    async def send_message(self, **kwargs):
        self.calls += 1
        text = kwargs["message_text"]
        return SimpleNamespace(
            success=True,
            message_sent=True,
            exact_outgoing_message_text=text,
            exact_outgoing_message_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            supplier_chat_url=kwargs["chat_url"],
            send_verified_by="new_outgoing_contains_planned_message",
        )


@_run_async
async def test_send_service_rejects_auto_without_calling_browser() -> None:
    sender = _ExactSuccessSender()
    task = SimpleNamespace(
        task_id=104,
        telegram_user_id=104,
        supplier_chat_url="https://air.1688.com/def_cbu_web_im.htm?offerId=104",
        product_url="https://detail.1688.com/offer/104.html",
    )
    pending = {
        "suggested_reply_text": "你好，请问价格是多少？",
        "draft_revision": 1,
        "draft_hash": "draft-104",
        "sent": False,
    }

    async def load_pending(**kwargs):
        return task, pending

    async def connected_auth(_telegram_user_id):
        return SimpleNamespace(
            auth_status=User1688AuthStatus.CONNECTED.value,
            production_uc_verified=True,
        )

    async def mode_loader(**kwargs):
        return SimpleNamespace(mode="autopilot")

    service = Send1688ReplyService(
        pending_loader=load_pending,
        sender=sender,
        auth_loader=connected_auth,
        mode_loader=mode_loader,
    )
    outcome = await service.send_latest_pending_reply(
        task_id=104,
        telegram_user_id=104,
        is_auto_send=True,
        from_watch_auto_path=True,
    )
    assert outcome.final_result == "approval_required"
    assert sender.calls == 0


@_run_async
async def test_commercial_legacy_connected_row_is_blocked_before_send(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "0")
    monkeypatch.setenv(
        "SUPPLIER_1688_PROFILE_ROOT",
        str(tmp_path / "browser_profiles_commercial"),
    )
    task = SimpleNamespace(
        task_id=204,
        telegram_user_id=204,
        supplier_chat_url="https://air.1688.com/def_cbu_web_im.htm?offerId=204",
        product_url="https://detail.1688.com/offer/204.html",
    )
    pending = {
        "suggested_reply_text": "synthetic approved reply",
        "draft_revision": 1,
        "draft_hash": "draft-204",
        "sent": False,
    }

    async def load_pending(**_kwargs):
        return task, pending

    async def legacy_connected(_telegram_user_id):
        return SimpleNamespace(
            auth_status=User1688AuthStatus.CONNECTED.value,
            last_auth_error=None,
        )

    async def forbidden(**_kwargs):
        raise AssertionError("send-side logic must not run for unverified legacy auth")

    service = Send1688ReplyService(
        pending_loader=load_pending,
        auth_loader=legacy_connected,
        mode_loader=forbidden,
        sender=_ExactSuccessSender(),
    )
    outcome = await service.send_latest_pending_reply(
        task_id=204,
        telegram_user_id=204,
    )

    assert outcome.final_result == "login_required"
    assert outcome.error == "auth_not_connected"


class _InitialSuccessSender:
    def __init__(self) -> None:
        self.calls = 0

    async def send_initial_message(self, **kwargs):
        self.calls += 1
        text = kwargs["message_text"]
        return SimpleNamespace(
            success=True,
            message_sent=True,
            exact_outgoing_message_text=text,
            exact_outgoing_message_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            supplier_chat_url="https://air.1688.com/def_cbu_web_im.htm?offerId=106",
            send_verified_by="new_outgoing_contains_planned_message",
        )


@_run_async
async def test_manual_send_requires_current_approval_then_consumes_it_once(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=106,
            supplier_url="https://detail.1688.com/offer/106.html",
            product_url="https://detail.1688.com/offer/106.html",
            conditions="100 pcs",
            status=NegotiationTaskStatus.NEEDS_REVIEW,
        )
        pending = await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=106,
            suggested_reply_text="你好，请问100件的价格是多少？",
            supplier_message_hash="initial-106",
            draft_kind="initial_contact",
            target_url="https://detail.1688.com/offer/106.html",
        )
        await mark_user_1688_connected(
            telegram_user_id=106,
            production_verified=True,
        )
        sender = _InitialSuccessSender()
        service = Send1688ReplyService(sender=sender)
        no_approval = await service.send_latest_pending_reply(task_id=task.task_id, telegram_user_id=106)
        assert no_approval.final_result == "approval_required"
        assert sender.calls == 0

        approval = await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=106)
        assert approval is not None
        sent = await service.send_latest_pending_reply(
            task_id=task.task_id,
            telegram_user_id=106,
            approval_token=approval.approval_token,
            approval_revision=approval.draft_revision,
            approval_draft_hash=approval.draft_hash,
        )
        assert sent.final_result == "sent"
        assert sender.calls == 1
        repeated = await service.send_latest_pending_reply(task_id=task.task_id, telegram_user_id=106)
        assert repeated.final_result == "already_sent"
        assert sender.calls == 1

        assert await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=999) is None
        assert pending["draft_revision"] == approval.draft_revision
    finally:
        await engine.dispose()


@_run_async
async def test_ambiguous_browser_result_is_not_marked_sent_and_requires_reconciliation(tmp_path, monkeypatch) -> None:
    class AmbiguousInitialSender:
        async def send_initial_message(self, **kwargs):
            return SimpleNamespace(success=False, message_sent=False, browser_started=True, error="send_verify_timeout")

    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=107,
            supplier_url="https://detail.1688.com/offer/107.html",
            product_url="https://detail.1688.com/offer/107.html",
            conditions="100 pcs",
            status=NegotiationTaskStatus.NEEDS_REVIEW,
        )
        await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=107,
            suggested_reply_text="你好，请问价格是多少？",
            supplier_message_hash="initial-107",
            draft_kind="initial_contact",
            target_url="https://detail.1688.com/offer/107.html",
        )
        await mark_user_1688_connected(
            telegram_user_id=107,
            production_verified=True,
        )
        approval = await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=107)
        service = Send1688ReplyService(sender=AmbiguousInitialSender())
        outcome = await service.send_latest_pending_reply(
            task_id=task.task_id,
            telegram_user_id=107,
            approval_token=approval.approval_token,
            approval_revision=approval.draft_revision,
            approval_draft_hash=approval.draft_hash,
        )
        assert outcome.final_result == "send_reconciliation_required"
        _, pending = await get_pending_1688_reply_suggestion(task_id=task.task_id, telegram_user_id=107)
        assert pending["sent"] is False
        assert await issue_pending_1688_send_approval(task_id=task.task_id, telegram_user_id=107) is None
    finally:
        await engine.dispose()


@_run_async
async def test_watcher_never_calls_send_service_even_when_legacy_auto_flag_is_set() -> None:
    class SummaryService:
        async def build_1688_summary(self, **kwargs):
            return SimpleNamespace(status="needs_more_info")

    class ExplodingSendService:
        async def send_latest_pending_reply(self, **kwargs):
            raise AssertionError("watcher must not send in milestone 1A")

    service = Watch1688ReplyService(
        summary_service=SummaryService(),
        send_reply_service=ExplodingSendService(),
    )
    for mode in ("manual", "assisted", "autopilot"):
        outcome = Check1688ReplyOutcome(
            task_id=105,
            final_result="reply_found",
            task=SimpleNamespace(
                auto_1688_enabled=True,
                negotiation_autonomy_mode=mode,
            ),
            supplier_name="supplier",
            offer_id="105",
            original_text="价格是多少？",
            suggested_reply_zh="你好，请问100件的价格是多少？",
            suggested_reply_saved=True,
        )
        text, status = await service._reply_found_notification(
            outcome=outcome,
            watch=SimpleNamespace(task=outcome.task),
            telegram_user_id=105,
        )
        assert status == "needs_approval"
        # 3a-1b: client-facing RU text replaced the English service wording.
        assert "Ничего не отправлено" in text


@_run_async
async def test_legacy_worker_agent_is_fenced_before_opening_a_chat() -> None:
    class ExplodingBrowser:
        async def open_chat_session(self, **kwargs):
            raise AssertionError("legacy worker must not open a chat in milestone 1A")

    agent = SupplierNegotiatorAgent(browser=ExplodingBrowser(), llm=SimpleNamespace())
    result = await agent.run(telegram_id=108, product_url="https://detail.1688.com/offer/108.html")
    assert result.status == "PENDING_HUMAN_REVIEW"
    assert result.error == "explicit_approval_required"


@_run_async
async def test_all_persisted_modes_create_initial_drafts_without_supplier_send(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        for index, mode in enumerate(("manual", "assisted", "autopilot"), start=201):
            await set_user_negotiation_autonomy_mode(
                telegram_user_id=index,
                mode=mode,
            )
            outcome = await NegotiationFirstMessageService(
                sender=_ExplodingFirstContactSender()
            ).send_first_message(
                telegram_id=index,
                username="buyer",
                product_url=f"https://detail.1688.com/offer/{index}.html",
                instruction="price for 100 pcs",
            )
            assert outcome.last_error == "approval_required"
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=outcome.task_id,
                telegram_user_id=index,
            )
            assert pending["sent"] is False
            assert (
                await get_effective_negotiation_autonomy_mode(
                    telegram_user_id=index,
                    task_id=outcome.task_id,
                )
            ).mode == mode
    finally:
        await engine.dispose()


@_run_async
async def test_approval_expiry_wrong_owner_and_exact_text_mismatch_block_claim(tmp_path, monkeypatch) -> None:
    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=202,
            product_url="https://detail.1688.com/offer/202.html",
            supplier_url="https://detail.1688.com/offer/202.html",
            supplier_chat_url="https://air.1688.com/chat?offerId=202",
            conditions="terms",
            status=NegotiationTaskStatus.SENT,
        )
        await _set_canonical_state_revision(task_id=task.task_id)
        pending = await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=202,
            suggested_reply_text=" exact\ntext ",
            supplier_message_hash="context-202",
            canonical_state_revision=1,
        )
        approval = await issue_pending_1688_send_approval(
            task_id=task.task_id,
            telegram_user_id=202,
        )
        assert approval is not None
        assert approval.draft_hash == hashlib.sha256(" exact\ntext ".encode("utf-8")).hexdigest()
        assert (
            await claim_approved_pending_1688_send(
                task_id=task.task_id,
                telegram_user_id=999,
                draft_revision=approval.draft_revision,
                draft_hash=approval.draft_hash,
                approval_token=approval.approval_token,
            )
        ) is None

        async with repositories_module.AsyncSessionLocal() as session:
            await session.execute(
                update(NegotiationTask)
                .where(NegotiationTask.task_id == task.task_id)
                .values(pending_approval_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
            )
            await session.commit()
        assert (
            await claim_approved_pending_1688_send(
                task_id=task.task_id,
                telegram_user_id=202,
                draft_revision=approval.draft_revision,
                draft_hash=approval.draft_hash,
                approval_token=approval.approval_token,
            )
        ) is None

        fresh = await issue_pending_1688_send_approval(
            task_id=task.task_id,
            telegram_user_id=202,
        )
        assert fresh is not None
        async with repositories_module.AsyncSessionLocal() as session:
            stored = await session.get(NegotiationTask, task.task_id)
            changed = dict(stored.pending_suggested_reply_json)
            changed["suggested_reply_text"] = " exact  text "
            stored.pending_suggested_reply_json = changed
            await session.commit()
        await mark_user_1688_connected(
            telegram_user_id=202,
            production_verified=True,
        )

        class ExplodingSender:
            async def send_message(self, **kwargs):
                raise AssertionError("exact mismatch must stop before sender")

        mismatch = await Send1688ReplyService(sender=ExplodingSender()).send_latest_pending_reply(
            task_id=task.task_id,
            telegram_user_id=202,
            approval_token=fresh.approval_token,
            approval_revision=fresh.draft_revision,
            approval_draft_hash=fresh.draft_hash,
        )
        assert mismatch.final_result == "approval_stale_or_consumed"
        assert mismatch.error == "approval_exact_draft_mismatch"
        assert pending["suggested_reply_text"] == " exact\ntext "
    finally:
        await engine.dispose()


def test_strict_initial_target_rejects_deception_ports_fragments_and_ambiguity() -> None:
    accepted = parse_strict_1688_product_identity(
        "https://detail.1688.com/offer/123456.html"
    )
    assert accepted is not None and accepted.offer_id == "123456"
    rejected = (
        "http://detail.1688.com/offer/123456.html",
        "https://1688.com.evil.example/offer/123456.html",
        "https://detail.1688.com@evil.example/offer/123456.html",
        "https://buyer@detail.1688.com/offer/123456.html",
        "https://detail.1688.com:443/offer/123456.html",
        "https://detail.1688.com/offer/123456.html#other",
        "https://detail.1688.com/offer/123456.html?offerId=999",
        "https://detail.1688.com/offer/not-numeric.html",
        "https://detail.1688.com/offer/123456.html/extra",
    )
    assert all(parse_strict_1688_product_identity(url) is None for url in rejected)


@_run_async
async def test_initial_target_offer_mismatch_stops_before_auth_or_sender() -> None:
    text = "approved exact draft"
    exact_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    task = SimpleNamespace(
        task_id=203,
        telegram_user_id=203,
        product_url="https://detail.1688.com/offer/203.html",
        supplier_url="https://detail.1688.com/offer/203.html",
    )
    pending = {
        "suggested_reply_text": text,
        "draft_revision": 1,
        "draft_hash": exact_hash,
        "draft_kind": "initial_contact",
        "target_url": "https://detail.1688.com/offer/999.html",
        "sent": False,
    }

    async def load_pending(**kwargs):
        return task, pending

    async def explode(*args, **kwargs):
        raise AssertionError("target mismatch must stop before auth, claim, or sender")

    outcome = await Send1688ReplyService(
        pending_loader=load_pending,
        auth_loader=explode,
        send_claim=explode,
        sender=SimpleNamespace(send_initial_message=explode),
    ).send_latest_pending_reply(
        task_id=203,
        telegram_user_id=203,
        approval_token="token",
        approval_revision=1,
        approval_draft_hash=exact_hash,
    )
    assert outcome.error == "initial_target_invalid_or_mismatched"


@_run_async
async def test_post_claim_states_and_profile_lock_release_for_every_outcome(monkeypatch) -> None:
    text = "approved exact reply"
    exact_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    task = SimpleNamespace(
        task_id=204,
        telegram_user_id=204,
        supplier_chat_url="https://air.1688.com/chat?offerId=204",
        product_url="https://detail.1688.com/offer/204.html",
    )
    pending = {
        "suggested_reply_text": text,
        "draft_revision": 1,
        "draft_hash": exact_hash,
        "draft_kind": "reply",
        "sent": False,
    }
    releases: list[str] = []
    reconciliation: list[str] = []
    leases: list[SimpleNamespace] = []

    async def load_pending(**kwargs):
        return task, dict(pending)

    async def connected_auth(*args, **kwargs):
        return SimpleNamespace(
            auth_status=User1688AuthStatus.CONNECTED.value,
            production_uc_verified=True,
        )

    async def manual_mode(**kwargs):
        return SimpleNamespace(mode="manual")

    async def claim(**kwargs):
        return Pending1688SendClaim(204, 204, 1, exact_hash, "claim-204")

    async def release(**kwargs):
        releases.append(kwargs["claim_token"])
        return True

    async def reconcile(**kwargs):
        reconciliation.append(kwargs["claim_token"])
        return True

    async def marked(**kwargs):
        return {**pending, "sent": True, "sent_at": datetime.now(timezone.utc).isoformat()}

    async def acquire_lock(**kwargs):
        lease = SimpleNamespace(
            acquired=True,
            profile_key="private-profile",
            released=False,
        )

        def release_lock():
            lease.released = True

        lease.release = release_lock
        leases.append(lease)
        return lease

    monkeypatch.setattr(send_service_module, "acquire_1688_browser_profile_lock", acquire_lock)

    class Sender:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        async def send_message(self, **kwargs):
            if self.kind == "exception":
                raise RuntimeError("sender exploded")
            if self.kind == "cancel":
                raise asyncio.CancelledError
            if self.kind == "success":
                return SimpleNamespace(
                    success=True,
                    message_sent=True,
                    exact_outgoing_message_text=text,
                    exact_outgoing_message_sha256=exact_hash,
                    send_verified_by="new_outgoing_contains_planned_message",
                    supplier_chat_url=kwargs["chat_url"],
                )
            if self.kind == "ambiguous":
                return SimpleNamespace(
                    success=False,
                    message_sent=False,
                    send_clicked=True,
                    error="send_verify_timeout",
                )
            return SimpleNamespace(
                success=False,
                message_sent=False,
                send_clicked=False,
                error="input_not_found",
            )

    def service(kind: str) -> Send1688ReplyService:
        return Send1688ReplyService(
            pending_loader=load_pending,
            sender=Sender(kind),
            sent_marker=marked,
            auth_loader=connected_auth,
            mode_loader=manual_mode,
            send_claim=claim,
            claim_releaser=release,
            reconciliation_marker=reconcile,
        )

    common = {
        "task_id": 204,
        "telegram_user_id": 204,
        "approval_token": "approval",
        "approval_revision": 1,
        "approval_draft_hash": exact_hash,
    }
    assert (await service("success").send_latest_pending_reply(**common)).final_result == "sent"
    assert (await service("deterministic").send_latest_pending_reply(**common)).final_result == "input_not_found"
    assert (
        await service("ambiguous").send_latest_pending_reply(**common)
    ).final_result == "send_reconciliation_required"
    with pytest.raises(RuntimeError, match="sender exploded"):
        await service("exception").send_latest_pending_reply(**common)
    with pytest.raises(asyncio.CancelledError):
        await service("cancel").send_latest_pending_reply(**common)

    assert releases == ["claim-204"]
    assert reconciliation == ["claim-204", "claim-204", "claim-204"]
    assert len(leases) == 5
    assert all(lease.released for lease in leases)


@_run_async
async def test_reconciliation_query_surfaces_claim_without_secret_and_blocks_retry(tmp_path, monkeypatch) -> None:
    class AmbiguousSender:
        def __init__(self) -> None:
            self.calls = 0

        async def send_initial_message(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(
                success=False,
                message_sent=False,
                send_clicked=True,
                error="send_verify_timeout",
            )

    engine = await _test_db(tmp_path, monkeypatch)
    try:
        task = await create_negotiation_task(
            telegram_id=205,
            supplier_url="https://detail.1688.com/offer/205.html",
            product_url="https://detail.1688.com/offer/205.html",
            conditions="terms",
            status=NegotiationTaskStatus.NEEDS_REVIEW,
        )
        await save_pending_1688_reply_suggestion(
            task_id=task.task_id,
            telegram_user_id=205,
            suggested_reply_text="exact initial",
            supplier_message_hash="initial-205",
            draft_kind="initial_contact",
            target_url="https://detail.1688.com/offer/205.html",
        )
        await mark_user_1688_connected(
            telegram_user_id=205,
            production_verified=True,
        )
        approval = await issue_pending_1688_send_approval(
            task_id=task.task_id,
            telegram_user_id=205,
        )
        sender = AmbiguousSender()
        service = Send1688ReplyService(sender=sender)
        first = await service.send_latest_pending_reply(
            task_id=task.task_id,
            telegram_user_id=205,
            approval_token=approval.approval_token,
            approval_revision=approval.draft_revision,
            approval_draft_hash=approval.draft_hash,
        )
        second = await service.send_latest_pending_reply(
            task_id=task.task_id,
            telegram_user_id=205,
            approval_token=approval.approval_token,
            approval_revision=approval.draft_revision,
            approval_draft_hash=approval.draft_hash,
        )
        unresolved = await list_unresolved_pending_1688_send_claims(telegram_user_id=205)

        assert first.final_result == "send_reconciliation_required"
        assert second.final_result == "approval_stale_or_consumed"
        assert sender.calls == 1
        assert len(unresolved) == 1
        assert unresolved[0].claim_status == "reconciliation_required"
        assert set(unresolved[0].__dataclass_fields__) == {
            "task_id",
            "telegram_user_id",
            "draft_revision",
            "claim_status",
            "claimed_at",
        }
    finally:
        await engine.dispose()


@_run_async
async def test_verified_initial_send_handler_uses_real_outcome_without_private_audit_fields(monkeypatch) -> None:
    import app.bot.negotiation_1688 as bot_module

    audit_calls: list[dict] = []
    answers: list[str] = []
    lease = SimpleNamespace(released=False)
    lease.release = lambda: setattr(lease, "released", True)

    class FakeChromeGuard:
        async def try_acquire(self, **kwargs):
            return lease

    class FakeSendService:
        async def send_latest_pending_reply(self, **kwargs):
            task = SimpleNamespace(
                task_id=kwargs["task_id"],
                product_url="https://detail.1688.com/offer/206.html",
                supplier_url="https://detail.1688.com/offer/206.html",
                supplier_chat_url="https://air.1688.com/private-chat?offerId=206",
            )
            return Send1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="sent",
                task=task,
                sent=True,
                message="exact initial",
                pending_reply_hash="internal-draft-hash",
                outgoing_message_hash="internal-outgoing-hash",
                outgoing_message_text="exact initial",
                supplier_chat_url=task.supplier_chat_url,
                user_data_dir="C:/private/profile",
                profile_dir_lock_files=("SingletonLock",),
            )

    class FakeOwnerLog:
        async def log_audit_from_message(self, message, **kwargs):
            audit_calls.append(kwargs)

    class FakeMessage:
        text = "/send_1688_initial 206"
        from_user = SimpleNamespace(id=206, username="buyer")
        chat = SimpleNamespace(id=206)

        async def answer(self, text: str, **kwargs):
            answers.append(text)

    async def approval(**kwargs):
        return SimpleNamespace(
            approval_token="secret-token",
            draft_revision=1,
            draft_hash="internal-draft-hash",
        )

    monkeypatch.setattr(bot_module, "_NEGOTIATE_1688_BROWSER_LOCK", asyncio.Lock())
    monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", FakeChromeGuard())
    monkeypatch.setattr(bot_module, "issue_pending_1688_send_approval", approval)
    monkeypatch.setattr(bot_module, "send_1688_reply_service", FakeSendService())
    monkeypatch.setattr(bot_module, "local_owner_log_service", FakeOwnerLog())

    await bot_module.send_1688_initial_handler(FakeMessage())  # type: ignore[arg-type]

    assert lease.released is True
    assert answers and "сообщение отправлено поставщику" in answers[-1]
    assert "private-chat" not in answers[-1]
    audit_text = repr(audit_calls[-1])
    for secret in (
        "secret-token",
        "internal-draft-hash",
        "internal-outgoing-hash",
        "private-chat",
        "C:/private/profile",
        "SingletonLock",
    ):
        assert secret not in audit_text


def test_milestone_send_surfaces_do_not_log_profile_paths() -> None:
    runner_source = (ROOT / "app" / "bot" / "runner.py").read_text(encoding="utf-8")
    watcher_source = (ROOT / "app" / "services" / "watch_1688_reply_service.py").read_text(
        encoding="utf-8"
    )

    assert "supplier_1688_profile_root=%s" not in runner_source
    assert "profile_key=%s" not in watcher_source
