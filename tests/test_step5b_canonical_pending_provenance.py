from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any

import app.db.repositories as repositories_module
import app.services.check_1688_reply_service as check_module
import app.services.negotiation_summary_service as summary_module
from app.bot.negotiation_1688 import format_pending_1688_reply_result
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.db.models import Base, NegotiationTaskStatus
from app.db.repositories import (
    claim_approved_pending_1688_send,
    create_negotiation_task,
    get_pending_1688_reply_suggestion,
    get_valid_pending_1688_reply_suggestion,
    issue_pending_1688_send_approval,
    save_pending_1688_reply_suggestion,
    validate_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import NegotiationMemory, parse_negotiation_memory
from app.services.check_1688_reply_service import Check1688ReplyOutcome, Check1688ReplyService
from app.services.negotiation_summary_service import NegotiationSummaryService
from app.services.send_1688_reply_service import Send1688ReplyService
from app.services.watch_1688_reply_service import format_watch_1688_needs_manual_review_notification
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


CANONICAL_CHINESE_A = "请确认这款产品的具体材质。"


def _canonical_memory(*, task_id: int, revision: int) -> NegotiationMemory:
    return parse_negotiation_memory(
        {
            "schema_version": 2,
            "task_id": task_id,
            "revision": revision,
            "requirements": [
                {
                    "requirement_id": "requirement:original_buyer_requirement:material",
                    "semantic_key": "material",
                    "origin": "original_buyer_requirement",
                    "relevant": True,
                    "asked_to_supplier": False,
                    "status": "not_asked",
                    "evidence_ids": ["buyer-material"],
                }
            ],
            "supplier_facts": [],
            "risks": [],
            "negotiation_status": "needs_clarification",
            "recommendation": "Ask the canonical material question.",
            "recommendation_reason": "Step 5B regression",
        }
    )


async def _new_task(*, session: Any, task_id_hint: int = 789):
    return await create_negotiation_task(
        telegram_id=42,
        product_url=f"https://detail.1688.com/offer/{task_id_hint}.html",
        supplier_url=f"https://detail.1688.com/offer/{task_id_hint}.html",
        supplier_chat_url=(
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
            f"?offerId={task_id_hint}&touid=SupplierX"
        ),
        conditions="canonical buyer requirements",
        sent_message_zh="您好。",
        status=NegotiationTaskStatus.SENT,
        session=session,
    )


def test_canonical_pending_provenance_controls_display_summary_and_reuse(monkeypatch, tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/step5b_display.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await _new_task(session=session)
            state_7 = _canonical_memory(task_id=task.task_id, revision=7)
            task.negotiation_memory_json = state_7.to_dict()
            task.last_check_result_json = {"checked_at": "2026-08-28T00:00:00+00:00"}
            task.last_supplier_messages_json = [{"text": "请问材质"}]
            await session.flush()
            pending = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text=CANONICAL_CHINESE_A,
                supplier_message_hash="supplier-revision-7",
                draft_kind="reply",
                canonical_state_revision=7,
                session=session,
            )
            assert pending is not None
            assert pending["canonical_state_revision"] == 7
            assert pending["draft_hash"] == hashlib.sha256(CANONICAL_CHINESE_A.encode("utf-8")).hexdigest()

            _, valid = await get_valid_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert valid is not None
            displayed = format_pending_1688_reply_result(task_id=task.task_id, task=task, pending=valid)
            assert CANONICAL_CHINESE_A in displayed
            assert f"/send_1688_reply {task.task_id}" in displayed

            async def load_task(*, task_id: int):
                assert task_id == task.task_id
                return task

            async def load_messages(**_: Any) -> list[Any]:
                return []

            monkeypatch.setattr(summary_module, "get_negotiation_task", load_task)
            monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", load_messages)
            matching_summary = await NegotiationSummaryService().build_1688_summary(
                task_id=task.task_id,
                telegram_user_id=42,
            )
            assert matching_summary.latest_pending_suggested_reply == pending

            approval = await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert approval is not None

            task.negotiation_memory_json = _canonical_memory(task_id=task.task_id, revision=8).to_dict()
            await session.flush()

            assert validate_pending_1688_reply_suggestion(
                task=task,
                pending=pending,
                task_id=task.task_id,
                telegram_user_id=42,
            ) is None
            _, stale = await get_valid_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert stale is None
            stale_display = format_pending_1688_reply_result(task_id=task.task_id, task=task, pending=pending)
            assert CANONICAL_CHINESE_A not in stale_display
            assert "/send_1688_reply" not in stale_display

            stale_summary = await NegotiationSummaryService().build_1688_summary(
                task_id=task.task_id,
                telegram_user_id=42,
            )
            assert stale_summary.latest_pending_suggested_reply is None
            stale_watch = format_watch_1688_needs_manual_review_notification(
                Check1688ReplyOutcome(task_id=task.task_id, final_result="reply_found"),
                summary=stale_summary,
            )
            assert CANONICAL_CHINESE_A not in stale_watch
            assert "/send_1688_reply" not in stale_watch
            assert await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            ) is None

            async def stale_loader(**_: Any):
                return task, pending

            no_reuse_service = Check1688ReplyService(
                pending_suggested_reply_loader=stale_loader,
                audit_writer=lambda _: None,
            )
            assert await no_reuse_service._load_valid_pending_suggested_reply_text(
                task=task,
                task_id=task.task_id,
                telegram_user_id=42,
            ) is None

            task.negotiation_memory_json = state_7.to_dict()
            await session.flush()
            old_without_provenance = dict(pending)
            old_without_provenance.pop("canonical_state_revision")
            assert validate_pending_1688_reply_suggestion(
                task=task,
                pending=old_without_provenance,
                task_id=task.task_id,
            ) is None

        await engine.dispose()

    asyncio.run(run())


def test_canonical_provenance_claim_update_is_atomic_and_initial_contact_remains_compatible(
    monkeypatch,
    tmp_path,
) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/step5b_claim.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await _new_task(session=session, task_id_hint=790)
            task.negotiation_memory_json = _canonical_memory(task_id=task.task_id, revision=7).to_dict()
            await session.flush()
            pending = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text=CANONICAL_CHINESE_A,
                supplier_message_hash="supplier-revision-7",
                draft_kind="reply",
                canonical_state_revision=7,
                session=session,
            )
            assert pending is not None
            approval = await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert approval is not None

            original_validator = repositories_module.validate_pending_1688_reply_suggestion
            validated_revisions: list[int] = []
            advanced_state = False

            def validate_then_advance_state(**kwargs: Any):
                nonlocal advanced_state

                validated = original_validator(**kwargs)
                loaded_task = kwargs.get("task")
                if (
                    validated is not None
                    and not advanced_state
                    and getattr(loaded_task, "task_id", None) == task.task_id
                ):
                    validated_revisions.append(
                        parse_negotiation_memory(loaded_task.negotiation_memory_json).revision
                    )
                    loaded_task.negotiation_memory_json = _canonical_memory(
                        task_id=task.task_id,
                        revision=8,
                    ).to_dict()
                    advanced_state = True
                return validated

            monkeypatch.setattr(
                repositories_module,
                "validate_pending_1688_reply_suggestion",
                validate_then_advance_state,
            )

            class Sender:
                calls = 0

                async def send_message(self, **_: Any) -> None:
                    self.calls += 1
                    raise AssertionError("a stale canonical pending draft must not reach the sender")

            sender = Sender()

            async def pending_loader(**_: Any):
                return await get_pending_1688_reply_suggestion(
                    task_id=task.task_id,
                    telegram_user_id=42,
                    session=session,
                )

            async def mode_loader(**_: Any) -> SimpleNamespace:
                return SimpleNamespace(mode="manual")

            async def claim(**kwargs: Any):
                return await claim_approved_pending_1688_send(**kwargs, session=session)

            async def profile_lock_acquirer(**_: Any) -> SimpleNamespace:
                lease = SimpleNamespace(acquired=True, profile_key="test", released=False)
                lease.release = lambda: setattr(lease, "released", True)
                return lease

            service = Send1688ReplyService(
                pending_loader=pending_loader,
                sender=sender,
                mode_loader=mode_loader,
                send_claim=claim,
                profile_lock_acquirer=profile_lock_acquirer,
            )

            async def connected(_: int) -> bool:
                return True

            service._has_connected_production_auth = connected  # type: ignore[method-assign]
            outcome = await service.send_latest_pending_reply(
                task_id=task.task_id,
                telegram_user_id=42,
                approval_token=approval.approval_token,
                approval_revision=approval.draft_revision,
                approval_draft_hash=approval.draft_hash,
            )
            assert outcome.final_result == "approval_stale_or_consumed"
            assert validated_revisions == [7]
            assert sender.calls == 0
            assert task.pending_draft_sent_at is None
            assert task.pending_suggested_reply_json["sent"] is False

            initial_task = await _new_task(session=session, task_id_hint=791)
            initial_pending = await save_pending_1688_reply_suggestion(
                task_id=initial_task.task_id,
                telegram_user_id=42,
                suggested_reply_text="您好，请问可以发货吗？",
                supplier_message_hash="initial:791",
                draft_kind="initial_contact",
                target_url="https://detail.1688.com/offer/791.html",
                session=session,
            )
            assert initial_pending is not None
            assert initial_pending["canonical_state_revision"] is None
            assert validate_pending_1688_reply_suggestion(
                task=initial_task,
                pending=initial_pending,
                task_id=initial_task.task_id,
                telegram_user_id=42,
            ) == initial_pending
            initial_approval = await issue_pending_1688_send_approval(
                task_id=initial_task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert initial_approval is not None
            assert await claim_approved_pending_1688_send(
                task_id=initial_task.task_id,
                telegram_user_id=42,
                draft_revision=initial_approval.draft_revision,
                draft_hash=initial_approval.draft_hash,
                approval_token=initial_approval.approval_token,
                session=session,
            ) is not None

        await engine.dispose()

    asyncio.run(run())


def test_canonical_provenance_approval_update_is_atomic(monkeypatch, tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/step5b_approval.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await _new_task(session=session, task_id_hint=793)
            task.negotiation_memory_json = _canonical_memory(task_id=task.task_id, revision=7).to_dict()
            await session.flush()
            pending = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text=CANONICAL_CHINESE_A,
                supplier_message_hash="supplier-revision-7",
                draft_kind="reply",
                canonical_state_revision=7,
                session=session,
            )
            assert pending is not None

            original_validator = repositories_module.validate_pending_1688_reply_suggestion
            validated_revisions: list[int] = []

            def validate_then_advance_state(**kwargs: Any):
                validated = original_validator(**kwargs)
                loaded_task = kwargs.get("task")
                if validated is not None and getattr(loaded_task, "task_id", None) == task.task_id:
                    validated_revisions.append(
                        parse_negotiation_memory(loaded_task.negotiation_memory_json).revision
                    )
                    loaded_task.negotiation_memory_json = _canonical_memory(
                        task_id=task.task_id,
                        revision=8,
                    ).to_dict()
                return validated

            monkeypatch.setattr(
                repositories_module,
                "validate_pending_1688_reply_suggestion",
                validate_then_advance_state,
            )

            assert await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            ) is None
            assert validated_revisions == [7]
            await session.refresh(task)
            assert parse_negotiation_memory(task.negotiation_memory_json).revision == 8
            assert task.pending_approval_token_hash is None

        await engine.dispose()

    asyncio.run(run())


def test_fresh_canonical_check_persists_the_saved_state_revision(monkeypatch, tmp_path) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/step5b_fresh_check.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await _new_task(session=session, task_id_hint=792)
            task.negotiation_memory_json = _canonical_memory(task_id=task.task_id, revision=7).to_dict()
            await session.flush()
            state_8 = _canonical_memory(task_id=task.task_id, revision=8)
            saved_payloads: list[dict[str, Any]] = []

            async def load_task(*, task_id: int):
                assert task_id == task.task_id
                return task

            async def save_state(**kwargs: Any):
                memory = kwargs["memory"]
                task.negotiation_memory_json = memory.to_dict()
                await session.flush()
                return memory

            async def save_pending(**kwargs: Any):
                saved_payloads.append(kwargs)
                return await save_pending_1688_reply_suggestion(**kwargs, session=session)

            async def save_context(**_: Any) -> bool:
                return True

            monkeypatch.setattr(check_module, "get_negotiation_task", load_task)
            supplier_message = BrowserChatMessageCandidate(
                text="请提供材质信息。",
                sender_guess="supplier",
                candidate_zone="central_chat",
            )
            service = Check1688ReplyService(
                browser_controller=SimpleNamespace(
                    read_chat_messages=lambda **_: asyncio.sleep(
                        0,
                        result=BrowserChatReadResult(
                            success=True,
                            messages=[supplier_message],
                            latest_supplier_messages=[supplier_message],
                            chat_opened=True,
                            supplier_chat_url=task.supplier_chat_url,
                            strict_chat_url_valid=True,
                            conversation_present=True,
                            current_contact_selected=True,
                            chat_history_loaded=True,
                            central_message_area_found=True,
                        ),
                    )
                ),
                analyzer=SimpleNamespace(rewrite_canonical_draft=lambda **_: asyncio.sleep(0, result=None)),
                translation_service=SimpleNamespace(
                    translate_supplier_message_async=lambda text: asyncio.sleep(
                        0, result=SimpleNamespace(translated_text=f"RU: {text}")
                    )
                ),
                negotiation_memory_saver=save_state,
                suggested_reply_saver=save_pending,
                check_context_saver=save_context,
                brain=SimpleNamespace(
                    ingest=lambda **_: SimpleNamespace(state=state_8, semantic_changed=True)
                ),
                audit_writer=lambda _: None,
            )

            outcome = await service.check_reply(task_id=task.task_id, telegram_user_id=42)
            assert outcome.suggested_reply_zh
            assert len(saved_payloads) == 1
            assert saved_payloads[0]["canonical_state_revision"] == 8
            _, pending = await get_valid_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert pending is not None
            assert pending["canonical_state_revision"] == 8
            assert pending["suggested_reply_text"] == outcome.suggested_reply_zh
            assert pending["draft_hash"] == hashlib.sha256(outcome.suggested_reply_zh.encode("utf-8")).hexdigest()
            assert await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            ) is not None
            fresh_approval = await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert fresh_approval is not None
            assert await claim_approved_pending_1688_send(
                task_id=task.task_id,
                telegram_user_id=42,
                draft_revision=fresh_approval.draft_revision,
                draft_hash=fresh_approval.draft_hash,
                approval_token=fresh_approval.approval_token,
                session=session,
            ) is not None

        await engine.dispose()

    asyncio.run(run())
