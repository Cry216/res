from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.check_1688_reply_service as check_reply_module
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.db.models import Base, NegotiationTaskStatus
from app.db.repositories import (
    create_negotiation_task,
    get_pending_1688_reply_suggestion,
    issue_pending_1688_send_approval,
    save_pending_1688_reply_suggestion,
)
from app.domain.negotiation_memory import NegotiationMemory
from app.services.check_1688_reply_service import Check1688ReplyService
from app.services.send_1688_reply_service import _message_hash as send_pending_draft_hash


class _ReadOnlyBrowser:
    def __init__(self, result: BrowserChatReadResult) -> None:
        self._result = result

    async def read_chat_messages(self, **_: Any) -> BrowserChatReadResult:
        return self._result


class _Translation:
    async def translate_supplier_message_async(self, text: str) -> SimpleNamespace:
        return SimpleNamespace(translated_text=f"RU: {text}")


@dataclass
class _SemanticsUnchangedBrain:
    state: NegotiationMemory

    def ingest(self, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(state=self.state, semantic_changed=False)


def test_check_reuses_only_the_repository_and_send_pending_draft_contract(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/pending_draft_contract.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url=(
                    "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
                    "?offerId=789&touid=SupplierX"
                ),
                conditions="ask shipping",
                sent_message_zh="您好，请问运费是多少？",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            canonical_state = NegotiationMemory(
                schema_version=2,
                task_id=task.task_id,
                revision=1,
                negotiation_status="needs_clarification",
                recommendation="Ask the canonical follow-up.",
            )
            task.negotiation_memory_json = canonical_state.to_dict()
            saved_chinese = "您好，请问发往哈萨克斯坦的运费是多少？谢谢。"
            pending = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text=saved_chinese,
                supplier_message_hash="supplier-hash-1",
                supplier_reply_text="可以发货。",
                supplier_messages=[{"text": "可以发货。", "message_hash": "supplier-hash-1"}],
                canonical_state_revision=canonical_state.revision,
                session=session,
            )
            assert pending is not None

            supplier_message = BrowserChatMessageCandidate(
                text="可以发货。",
                sender_guess="supplier",
                candidate_zone="central_chat",
            )
            task.last_check_result_json = {
                "last_seen_supplier_message_hash": check_reply_module._message_hash(
                    supplier_message.text
                )
            }
            await session.flush()

            async def load_task(*, task_id: int):
                assert task_id == task.task_id
                return task

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def save_context(**_: Any) -> bool:
                return True

            monkeypatch.setattr(check_reply_module, "get_negotiation_task", load_task)
            service = Check1688ReplyService(
                browser_controller=_ReadOnlyBrowser(
                    BrowserChatReadResult(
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
                    )
                ),
                translation_service=_Translation(),
                check_context_saver=save_context,
                pending_suggested_reply_loader=load_pending,
                brain=_SemanticsUnchangedBrain(
                    canonical_state
                ),
                audit_writer=lambda _: None,
            )

            outcome = await service.check_reply(task_id=task.task_id, telegram_user_id=42)

            assert outcome.final_result == "no_new_reply"
            assert outcome.suggested_reply_status == "pending_reused"
            assert outcome.suggested_reply_zh == pending["suggested_reply_text"] == saved_chinese
            assert task.pending_draft_revision == pending["draft_revision"]
            assert task.pending_draft_hash == pending["draft_hash"]
            assert pending["draft_hash"] == send_pending_draft_hash(saved_chinese)

            approval = await issue_pending_1688_send_approval(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert approval is not None
            assert approval.draft_revision == pending["draft_revision"]
            assert approval.draft_hash == pending["draft_hash"]

            loaded_pending = {"value": pending}

            async def invalid_loader(*, task_id: int, telegram_user_id: int):
                assert task_id == task.task_id
                assert telegram_user_id == 42
                return task, loaded_pending["value"]

            invalid_service = Check1688ReplyService(
                pending_suggested_reply_loader=invalid_loader,
                audit_writer=lambda _: None,
            )
            for invalid_pending in (
                {**pending, "suggested_reply_text": "被篡改的中文草稿"},
                {**pending, "draft_hash": "tampered-hash"},
                {**pending, "draft_revision": pending["draft_revision"] + 1},
                {**pending, "sent": True},
            ):
                loaded_pending["value"] = invalid_pending
                assert await invalid_service._load_valid_pending_suggested_reply_text(
                    task=task,
                    task_id=task.task_id,
                    telegram_user_id=42,
            ) is None

            task.pending_send_claim_token = "claimed"
            loaded_pending["value"] = pending
            assert await invalid_service._load_valid_pending_suggested_reply_text(
                task=task,
                task_id=task.task_id,
                telegram_user_id=42,
            ) is None

        await engine.dispose()

    asyncio.run(run())
