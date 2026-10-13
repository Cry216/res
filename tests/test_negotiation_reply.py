from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.check_1688_reply_service as check_reply_module
import app.services.negotiation_summary_service as summary_status_module
import app.services.negotiation_reply_service as reply_service_module
import app.services.repair_1688_chat_url_service as repair_chat_url_module
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.bot.negotiation_1688 import (
    auto_1688_off_handler,
    auto_1688_on_handler,
    auto_1688_status_handler,
    check_1688_reply_handler,
    connect_1688_handler,
    disconnect_1688_handler,
    format_check_1688_reply_result,
    format_connect_1688_result,
    format_disconnect_1688_result,
    format_negotiation_first_message_result,
    format_negotiation_check_result,
    format_pending_1688_reply_result,
    format_repair_1688_chat_url_result,
    format_revoke_1688_auth_link_result,
    format_send_1688_reply_result,
    format_user_1688_status,
    _format_negotiation_reply_result,
    _parse_check_1688_reply_payload,
    _parse_reply_payload,
    negotiation_reply_handler,
    pending_1688_reply_handler,
    repair_1688_chat_url_handler,
    revoke_1688_auth_link_handler,
    send_1688_reply_handler,
    user_1688_status_handler,
)
from app.db.models import Base, NegotiationTaskStatus, User1688AuthStatus
from app.db.repositories import (
    claim_approved_pending_1688_send,
    create_negotiation_task,
    get_negotiation_task,
    get_pending_1688_reply_suggestion,
    issue_pending_1688_send_approval,
    list_auto_1688_tasks_for_user,
    mark_pending_1688_send_reconciliation_required,
    mark_pending_1688_reply_sent,
    release_pending_1688_send_claim,
    save_pending_1688_reply_suggestion,
    set_1688_auto_mode,
    set_1688_auto_pause,
)
from app.services.auto_1688_safety_service import Auto1688SafetyService
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    PLATFORM_WAIT_NOTICE_EXPLANATION_RU,
    PLATFORM_WAIT_NOTICE_NO_DETAILS_RU,
)
from app.services.negotiation_brain_service import (
    CanonicalDraftQuestionSelection,
    CanonicalDraftWording,
    CanonicalNegotiationBrain,
    build_negotiation_observation,
)
from app.services.heavy_job_guard import ChromeHeavyJobGuard
from app.services.negotiation_reply_analyzer import (
    NegotiationReplyAnalysis,
    NegotiationReplyAnalyzer,
    _build_analysis_prompt,
)
from app.services.negotiation_reply_service import (
    NegotiationReplyDraft,
    NegotiationReplyService,
)
from app.services.negotiation_summary_service import (
    NegotiationSummaryService,
    STATUS_NEEDS_MORE_INFO,
    STATUS_READY_FOR_USER_DECISION,
    STATUS_WAITING_SUPPLIER,
)
from app.services.send_1688_reply_service import Send1688ReplyOutcome, Send1688ReplyService
from app.services.repair_1688_chat_url_service import Repair1688ChatUrlService
from app.services.user_1688_session_service import User1688SessionView
import app.services.supplier_chat.negotiation_service as supplier_negotiation_module
from app.services.supplier_chat.negotiation_service import SupplierNegotiationService
from app.services.supplier_chat.translation_service import TranslationService

BROWSER_PROFILE_BUSY_MESSAGE = (
    "Профиль 1688 уже открыт в другом окне. Закройте окно Chrome профиля бота "
    "и попробуйте ещё раз. Ничего не отправлено."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _task(**overrides: Any) -> SimpleNamespace:
    values = {
        "task_id": 45,
        "telegram_user_id": 42,
        "product_url": "https://detail.1688.com/offer/789.html",
        "supplier_url": "https://detail.1688.com/offer/789.html",
        "supplier_chat_url": "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=cnalichnSupplierX",
        "sent_message_zh": "您好，请问100个价格是多少？",
        "conditions": "100 pcs, ask price, discount and packaging",
        "auto_1688_enabled": False,
        "auto_1688_paused_reason": None,
        "auto_1688_paused_at": None,
        "last_negotiation_status": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _canonical_summary_state(
    *,
    task_id: int,
    negotiation_status: str,
    recommendation: str,
    requirements: list[tuple[str, str]],
    facts: list[tuple[str, Any, str]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "task_id": task_id,
        "revision": 3,
        "requirements": [
            {
                "requirement_id": f"requirement:sent_buyer_question:{key}",
                "semantic_key": key,
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": status,
                "evidence_ids": [f"buyer-{key}"],
            }
            for key, status in requirements
        ],
        "supplier_facts": [
            {
                "semantic_key": key,
                "normalized_value": value,
                "raw_value": "canonical-test-evidence",
                "status": status,
                "evidence_ids": [f"supplier-{key}"],
            }
            for key, value, status in (facts or [])
        ],
        "negotiation_status": negotiation_status,
        "recommendation": recommendation,
        "recommendation_reason": "canonical test projection",
    }


class FakeMessage:
    """Minimal Message stub for testing handler dispatch logic."""

    def __init__(self, text: str, user_id: int = 42) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username="test_user")
        self.chat = SimpleNamespace(id=user_id)
        self.answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))


class FakeSender:
    def __init__(self, result: SimpleNamespace | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = result or SimpleNamespace(
            sent=True,
            supplier_chat_url="https://air.1688.com/chat?touid=cnalichnSupplierX",
            draft_filled=True,
            message_for_supplier=None,
            manual_required_reason=None,
            blocked_reason=None,
            browser_error=None,
            status=None,
        )

    async def send_message_for_url(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return self.result


class FakePendingReplySender:
    def __init__(self, result: SimpleNamespace) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return self.result


async def _approved_send_dependencies(*, session: Any, task_id: int, telegram_user_id: int):
    approval = await issue_pending_1688_send_approval(
        task_id=task_id,
        telegram_user_id=telegram_user_id,
        session=session,
    )
    assert approval is not None

    async def auth_loader(_telegram_user_id: int):
        return SimpleNamespace(
            auth_status=User1688AuthStatus.CONNECTED.value,
            production_uc_verified=True,
        )

    async def mode_loader(**kwargs: Any):
        return SimpleNamespace(mode="manual")

    async def send_claim(**kwargs: Any):
        return await claim_approved_pending_1688_send(**kwargs, session=session)

    async def claim_releaser(**kwargs: Any):
        return await release_pending_1688_send_claim(**kwargs, session=session)

    async def reconciliation_marker(**kwargs: Any):
        return await mark_pending_1688_send_reconciliation_required(**kwargs, session=session)

    async def profile_lock_acquirer(**kwargs: Any):
        lease = SimpleNamespace(acquired=True, profile_key="test-profile", released=False)
        lease.release = lambda: setattr(lease, "released", True)
        return lease

    return approval, {
        "auth_loader": auth_loader,
        "mode_loader": mode_loader,
        "send_claim": send_claim,
        "claim_releaser": claim_releaser,
        "reconciliation_marker": reconciliation_marker,
        "profile_lock_acquirer": profile_lock_acquirer,
    }


def _patch_handler_approval(monkeypatch: Any, bot_module: Any) -> None:
    async def issue_approval(**kwargs: Any):
        return SimpleNamespace(
            approval_token="test-approval-token",
            draft_revision=3,
            draft_hash="test-draft-hash",
        )

    monkeypatch.setattr(bot_module, "issue_pending_1688_send_approval", issue_approval)


class FakeReadOnlyBrowser:
    def __init__(self, read_result: BrowserChatReadResult | None = None) -> None:
        self.read_result = read_result
        self.read_calls: list[dict[str, Any]] = []
        self.close_calls: list[int] = []

    async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
        self.read_calls.append(kwargs)
        if self.read_result is None:
            raise AssertionError("read_chat_messages should not be called")
        return self.read_result

    async def close_browser(self, *, telegram_user_id: int) -> bool:
        self.close_calls.append(telegram_user_id)
        return True

    async def send_message(self, **kwargs: Any) -> None:
        raise AssertionError("reply check must never send messages")

    async def fill_message_draft(self, **kwargs: Any) -> None:
        raise AssertionError("reply check must never type into the composer")


class FakeRepairBrowser:
    def __init__(self, result: SimpleNamespace | BaseException | None = None) -> None:
        self.result = result
        self.open_calls: list[dict[str, Any]] = []

    async def open_supplier_chat(self, **kwargs: Any) -> SimpleNamespace:
        self.open_calls.append(kwargs)
        if self.result is None:
            raise AssertionError("open_supplier_chat should not be called")
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    async def send_message(self, **kwargs: Any) -> None:
        raise AssertionError("repair must never click send")

    async def fill_message_draft(self, **kwargs: Any) -> None:
        raise AssertionError("repair must never type into the composer")


class FakeTranslation:
    def __init__(self, translated_text: str = "translated to Russian") -> None:
        self.translated_text = translated_text
        self.calls: list[str] = []

    async def translate_supplier_message_async(self, text: str) -> SimpleNamespace:
        self.calls.append(text)
        return SimpleNamespace(translated_text=self.translated_text)


class FailingTranslation:
    async def translate_supplier_message_async(self, text: str) -> SimpleNamespace:
        raise RuntimeError("translation unavailable")


class FakeReplyAnalyzer:
    def __init__(self, *, draft: str = "\u60a8\u597d\uff0c\u8bf7\u95ee\u8fd0\u8d39\u662f\u591a\u5c11\uff1f") -> None:
        self.draft = draft
        self.calls: list[dict[str, Any]] = []

    async def analyze(self, **kwargs: Any) -> NegotiationReplyAnalysis:
        self.calls.append(kwargs)
        return NegotiationReplyAnalysis(
            supplier_reply_summary_ru="Supplier can continue and needs shipping details.",
            extracted_facts={
                "price": None,
                "currency": None,
                "moq": None,
                "discount": None,
                "packaging": None,
                "weight": None,
                "photos": None,
                "shipping": "address needed",
                "production_time": None,
            },
            missing_info=["shipping"],
            risk_notes=[],
            deal_score=50,
            confidence=0.8,
            decision="CONTINUE_NEGOTIATION",
            reasoning_summary="Supplier replied with a business clarification.",
            recommended_next_step_ru="Ask for shipping cost.",
            chinese_draft_reply=self.draft,
        )

    async def rewrite_canonical_draft(self, **kwargs: Any) -> CanonicalDraftWording:
        self.calls.append(kwargs)
        return CanonicalDraftWording(
            questions=tuple(
                CanonicalDraftQuestionSelection(
                    requirement_id=slot.requirement_id,
                    variant_id="not_application_owned",
                )
                for slot in kwargs["question_slots"]
            ),
        )


class FailingReplyAnalyzer:
    async def analyze(self, **kwargs: Any) -> NegotiationReplyAnalysis:
        raise RuntimeError("analyzer unavailable")


def test_structured_negotiation_summary_detects_overseas_refusal_without_pending_reply(monkeypatch):
    async def run() -> None:
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
            sent_message_zh="ж‚ЁеҐЅпјЊж€‘жѓіи®ўиґ­10дёЄпјЊиЇ·й—®е…·дЅ“еЌ•д»·гЂЃеЏ‘иґ§е€°е“€иђЁе…‹ж–Їеќ¦зљ„иїђиґ№е’ЊеЏ‘иґ§ж—¶й—ґжЇе¤ље°‘пјџи°ўи°ўгЂ‚",
            last_supplier_messages_json=[
                {"text": "ж€‘дёЌзџҐйЃ“е“Ћ"},
                {"text": "ж€‘д»¬жІЎжњ‰з›ґжЋҐеЏ‘е›Ѕе¤–зљ„"},
            ],
            last_check_result_json={},
            pending_suggested_reply_json=None,
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for china_forwarder_shipping.",
                requirements=[("china_forwarder_shipping", "unresolved")],
                facts=[("direct_kazakhstan_shipping", False, "confirmed")],
            ),
        )

        async def fake_get(*, task_id: int):
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_status_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_status_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_structured_summary(task_id=72, telegram_user_id=42)

        assert result.status == STATUS_NEEDS_MORE_INFO
        assert result.known_facts.direct_international_shipping_refused is True
        assert result.known_facts.risk_notes == []
        assert result.latest_pending_suggested_reply is None
        assert result.missing_fields.fields == ["china_forwarder_shipping"]
        assert result.recommended_next_step == "Canonical recommendation: ask only for china_forwarder_shipping."
        assert result.status != STATUS_READY_FOR_USER_DECISION

    asyncio.run(run())


def test_structured_negotiation_summary_includes_latest_pending_suggested_reply(monkeypatch):
    async def run() -> None:
        pending = {
            "suggested_reply_text": "可以发到中国国内仓库或货代吗？请确认单价、国内运费、发货时间和包装尺寸。",
            "supplier_message_hash": "reply-hash-72",
            "sent": False,
        }
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price and shipping",
            last_supplier_messages_json=[{"text": "ж€‘д»¬жІЎжњ‰з›ґжЋҐеЏ‘е›Ѕе¤–зљ„"}],
            last_check_result_json={},
            pending_suggested_reply_json=pending,
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for material.",
                requirements=[("material", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int):
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_status_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_status_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_structured_summary(task_id=72, telegram_user_id=42)

        assert result.latest_pending_suggested_reply is None
        assert "可以发到中国国内仓库或货代吗" not in result.telegram_text

    asyncio.run(run())


def test_structured_negotiation_summary_handles_partial_context_without_gemini_or_pending_reply(monkeypatch):
    async def run() -> None:
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price and logistics",
            last_supplier_messages_json=None,
            last_check_result_json=None,
            last_check_at=None,
            pending_suggested_reply_json=None,
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: wait for a supplier reply.",
                requirements=[("material", "unresolved")],
            ),
        )

        async def fake_get(*, task_id: int):
            return task

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(summary_status_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(summary_status_module, "list_negotiation_messages_for_task", fake_messages)

        result = await NegotiationSummaryService().build_structured_summary(task_id=72, telegram_user_id=42)

        assert result.status == STATUS_NEEDS_MORE_INFO
        assert result.known_facts.requested_quantity is None
        assert result.latest_pending_suggested_reply is None
        assert result.missing_fields.fields == ["material"]

    asyncio.run(run())


def test_structured_negotiation_summary_ready_only_with_price_shipping_cost_time_and_logistics(monkeypatch):
    async def run() -> None:
        base_task = _task(
            task_id=72,
            conditions="10 pcs, exact price and logistics",
            last_supplier_messages_json=[{"text": "can ship to Kazakhstan"}],
            pending_suggested_reply_json=None,
        )

        async def fake_messages(**_: Any) -> list[Any]:
            return []

        incomplete_task = _task(
            **base_task.__dict__,
            last_check_result_json={
                "extracted_facts": {
                    "price": "12 yuan",
                    "direct_international_shipping_available": True,
                    "shipping_cost": "80 yuan",
                    "production_time": "3 days",
                    "weight": "2 kg",
                }
            },
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for box_dimensions.",
                requirements=[("box_dimensions", "unresolved")],
                facts=[("unit_price", {"amount": 12, "currency": "CNY"}, "confirmed")],
            ),
        )

        async def fake_get_incomplete(*, task_id: int):
            return incomplete_task

        monkeypatch.setattr(summary_status_module, "get_negotiation_task", fake_get_incomplete)
        monkeypatch.setattr(summary_status_module, "list_negotiation_messages_for_task", fake_messages)

        incomplete = await NegotiationSummaryService().build_structured_summary(task_id=72, telegram_user_id=42)
        assert incomplete.status == STATUS_NEEDS_MORE_INFO
        assert incomplete.missing_fields.fields == ["box_dimensions"]

        ready_task = _task(
            **base_task.__dict__,
            last_check_result_json={
                "extracted_facts": {
                    "price": "12 yuan",
                    "direct_international_shipping_available": True,
                    "shipping_cost": "80 yuan",
                    "production_time": "3 days",
                    "weight": "2 kg",
                    "dimensions": "30x20x10 cm",
                }
            },
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="requirements_confirmed",
                recommendation="Canonical recommendation: review confirmed requirements.",
                requirements=[("unit_price", "confirmed")],
                facts=[("unit_price", {"amount": 12, "currency": "CNY"}, "confirmed")],
            ),
        )

        async def fake_get_ready(*, task_id: int):
            return ready_task

        monkeypatch.setattr(summary_status_module, "get_negotiation_task", fake_get_ready)
        ready = await NegotiationSummaryService().build_structured_summary(task_id=72, telegram_user_id=42)

        assert ready.status == STATUS_READY_FOR_USER_DECISION

    asyncio.run(run())


class Gemini503ReplyAnalysisLLM:
    async def analyze_reply_json(self, **kwargs: Any) -> dict[str, Any] | None:
        raise RuntimeError("Gemini 503 Service Unavailable")


class BadDirectKazakhstanReplyLLM:
    async def analyze_reply_json(self, **kwargs: Any) -> dict[str, Any] | None:
        return {
            "supplier_reply_summary_ru": "Поставщик что-то ответил.",
            "extracted_facts": {
                "price": None,
                "currency": None,
                "moq": None,
                "discount": None,
                "packaging": None,
                "weight": None,
                "photos": None,
                "shipping": None,
                "production_time": None,
            },
            "missing_info": ["price", "shipping_cost", "production_time"],
            "risk_notes": [],
            "deal_score": 20,
            "confidence": 0.5,
            "decision": "ASK_FOR_PRICE",
            "reasoning_summary": "Ask again.",
            "recommended_next_step_ru": "Ask shipping to Kazakhstan.",
            "chinese_draft_reply": "您好，请问订购10个的具体单价是多少？发货到哈萨克斯坦的运费是多少？发货时间大概多久？谢谢。",
        }


class DraftPayloadReplyLLM:
    def __init__(self, chinese_draft_reply: str | None) -> None:
        self.chinese_draft_reply = chinese_draft_reply

    async def analyze_reply_json(self, **kwargs: Any) -> dict[str, Any] | None:
        del kwargs
        return {
            "supplier_reply_summary_ru": "Поставщик ответил.",
            "extracted_facts": {},
            "missing_info": ["price"],
            "risk_notes": [],
            "deal_score": 50,
            "confidence": 0.5,
            "decision": "CONTINUE_NEGOTIATION",
            "reasoning_summary": "Continue.",
            "recommended_next_step_ru": "Ask only the remaining facts.",
            "chinese_draft_reply": self.chinese_draft_reply,
        }


def test_reply_analyzer_marks_missing_or_non_chinese_llm_draft_as_fallback() -> None:
    async def run() -> None:
        task = _task(task_id=76, conditions="10 pcs, exact price")
        for candidate in (None, "", "Please confirm the price."):
            analysis = await NegotiationReplyAnalyzer(
                llm_client=DraftPayloadReplyLLM(candidate),
                use_llm=True,
            ).analyze(
                task=task,
                last_sent_message_zh=task.sent_message_zh,
                chat_messages=[_chat_message("价格是108元。")],
                user_original_instruction=task.conditions,
            )

            assert analysis.draft_candidate_source == "fallback"
            assert analysis.chinese_draft_reply
            assert analysis.chinese_draft_reply != candidate

    asyncio.run(run())


def test_reply_analyzer_preserves_task72_price_delivery_goals():
    async def run() -> None:
        task = _task(
            task_id=72,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="я хочу купить 10 шт, узнай цену и доставку в Казахстан",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[
                _chat_message("亲，欢迎光临，请问有什么可以帮您的吗?"),
                _chat_message("最低价啊哈"),
            ],
            user_original_instruction=task.conditions,
        )

        assert analysis.missing_info == ["price", "shipping_cost", "production_time"]
        assert "точная цена за 10 шт." in analysis.supplier_reply_summary_ru
        assert "стоимость доставки в Казахстан" in analysis.supplier_reply_summary_ru
        assert "срок отправки" in analysis.supplier_reply_summary_ru
        assert analysis.chinese_draft_reply == (
            "您好，请问订购10个的具体单价是多少？"
            "发货到哈萨克斯坦的运费是多少？发货时间大概多久？谢谢。"
        )

    asyncio.run(run())


def test_reply_analyzer_switches_to_china_warehouse_when_supplier_refuses_direct_overseas_shipping():
    async def run() -> None:
        task = _task(
            task_id=72,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("我不知道哎"), _chat_message("我们没有直接发国外的")],
            user_original_instruction=task.conditions,
        )

        assert analysis.decision == "CONTINUE_NEGOTIATION"
        assert "china_warehouse_shipping" in analysis.missing_info
        assert "price" in analysis.missing_info
        assert "domestic_shipping_cost" in analysis.missing_info
        assert "production_time" in analysis.missing_info
        assert "weight" in analysis.missing_info
        assert "packaging" in analysis.missing_info
        assert "中国境内的转运仓/货代仓" in analysis.chinese_draft_reply
        assert "发到中国境内仓库的运费是多少？" in analysis.chinese_draft_reply
        assert "每箱重量和尺寸是多少？" in analysis.chinese_draft_reply
        assert "发货到哈萨克斯坦" not in analysis.chinese_draft_reply
        assert "哈萨克斯坦运费" not in analysis.chinese_draft_reply
        assert analysis.supplier_reply_summary_ru == (
            "Поставщик сообщил, что не отправляет напрямую за границу. Следующий шаг — уточнить, может ли он "
            "отправить товар на склад/форвардер внутри Китая, а также цену, внутреннюю доставку, срок отправки, "
            "вес и размеры."
        )

    asyncio.run(run())


def test_reply_analyzer_gemini_bad_direct_shipping_draft_falls_back_to_china_warehouse():
    async def run() -> None:
        task = _task(
            task_id=72,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        analyzer = NegotiationReplyAnalyzer(llm_client=BadDirectKazakhstanReplyLLM(), use_llm=True)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("我们没有直接发国外的")],
            user_original_instruction=task.conditions,
        )

        assert "中国境内的转运仓/货代仓" in analysis.chinese_draft_reply
        assert "发货到哈萨克斯坦" not in analysis.chinese_draft_reply
        assert analysis.supplier_reply_summary_ru.startswith("Поставщик сообщил, что не отправляет напрямую")

    asyncio.run(run())


def test_reply_analyzer_prompt_instructs_china_warehouse_when_international_delivery_refused():
    task = _task(
        task_id=72,
        sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
        conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
    )

    prompt = _build_analysis_prompt(
        task=task,
        last_sent_message_zh=task.sent_message_zh,
        supplier_reply_text="我们没有直接发国外的",
        user_original_instruction=task.conditions,
    )

    assert "Adapt to supplier context" in prompt
    assert "do not repeat an already answered or rejected delivery path" in prompt
    assert "If direct international delivery is rejected" in prompt
    assert "China domestic warehouse/freight forwarder" in prompt


def test_reply_analyzer_vague_i_do_not_know_is_not_price_shipping_or_time_answer():
    async def run() -> None:
        task = _task(
            task_id=72,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("我不知道哎")],
            user_original_instruction=task.conditions,
        )

        assert analysis.extracted_facts["price"] is None
        assert analysis.extracted_facts["shipping"] is None
        assert analysis.extracted_facts["production_time"] is None
        assert analysis.missing_info == ["price", "shipping_cost", "production_time"]
        assert "发货到哈萨克斯坦的运费是多少？" in analysis.chinese_draft_reply

    asyncio.run(run())


def test_reply_analyzer_does_not_ask_packaging_or_weight_when_not_requested():
    async def run() -> None:
        task = _task(
            task_id=72,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="я хочу купить 10 шт, узнай цену и доставку в Казахстан",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("最低价啊哈")],
            user_original_instruction=task.conditions,
        )

        assert "包装" not in analysis.chinese_draft_reply
        assert "毛重" not in analysis.chinese_draft_reply
        assert "重量" not in analysis.chinese_draft_reply
        assert "起订" not in analysis.chinese_draft_reply

    asyncio.run(run())


def test_reply_analyzer_includes_packaging_weight_and_moq_when_requested():
    async def run() -> None:
        task = _task(
            task_id=73,
            sent_message_zh="您好，请问MOQ、包装和毛重是多少？",
            conditions="узнай MOQ, упаковку и вес",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("亲，在的")],
            user_original_instruction=task.conditions,
        )

        assert analysis.missing_info == ["moq", "packaging", "weight"]
        assert "最小起订量是多少？" in analysis.chinese_draft_reply
        assert "包装尺寸和每箱数量是多少？" in analysis.chinese_draft_reply
        assert "毛重是多少？" in analysis.chinese_draft_reply

    asyncio.run(run())


def test_reply_analyzer_price_answered_asks_only_shipping_and_time():
    async def run() -> None:
        task = _task(
            task_id=74,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="я хочу купить 10 шт, узнай цену и доставку в Казахстан",
        )
        analyzer = NegotiationReplyAnalyzer(use_llm=False)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("单价12元")],
            user_original_instruction=task.conditions,
        )

        assert analysis.missing_info == ["shipping_cost", "production_time"]
        assert analysis.extracted_facts["price"] == "12"
        assert analysis.chinese_draft_reply == "您好，发货到哈萨克斯坦的运费是多少？发货时间大概多久？谢谢。"
        assert "具体单价" not in analysis.chinese_draft_reply

    asyncio.run(run())


def test_reply_analyzer_gemini_fallback_preserves_original_task_goals():
    async def run() -> None:
        task = _task(
            task_id=75,
            sent_message_zh="您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。",
            conditions="я хочу купить 10 шт, узнай цену и доставку в Казахстан",
        )
        analyzer = NegotiationReplyAnalyzer(llm_client=Gemini503ReplyAnalysisLLM(), use_llm=True)

        analysis = await analyzer.analyze(
            task=task,
            last_sent_message_zh=task.sent_message_zh,
            chat_messages=[_chat_message("最低价啊哈")],
            user_original_instruction=task.conditions,
        )

        assert analysis.missing_info == ["price", "shipping_cost", "production_time"]
        assert analysis.chinese_draft_reply == (
            "您好，请问订购10个的具体单价是多少？"
            "发货到哈萨克斯坦的运费是多少？发货时间大概多久？谢谢。"
        )

    asyncio.run(run())


def _chat_message(
    text: str,
    *,
    sender: str = "supplier",
    message_type: str = "message",
    candidate_zone: str = "central_chat",
    timestamp: str | None = None,
    frame_role: str = "conversation",
    owner_kind: str | None = None,
) -> BrowserChatMessageCandidate:
    if owner_kind is None:
        owner_kind = "conversational_message" if message_type == "message" else "unknown"
    return BrowserChatMessageCandidate(
        text=text,
        sender_guess=sender,
        sender_reason="test",
        message_type=message_type,
        candidate_zone=candidate_zone,
        timestamp=timestamp,
        frame_role=frame_role,
        owner_kind=owner_kind,
    )


def _chat_read_result(
    *,
    messages: list[BrowserChatMessageCandidate],
    latest: list[BrowserChatMessageCandidate] | None = None,
    success: bool = True,
    chat_opened: bool = True,
    current_url: str = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789",
    error: str | None = None,
    manual_required: bool = False,
    raw_url_loaded: bool = False,
    navigation_started: bool = False,
    strict_chat_url_valid: bool = False,
    chat_iframe_found: bool = False,
    chat_ui_ready: bool = False,
    open_wait_duration_ms: int = 0,
    no_contact_visible: bool = False,
    loading_chat_visible: bool = False,
    reconnect_visible: bool = False,
    conversation_present: bool = True,
    current_contact_selected: bool = True,
    active_contact_text: str = "current supplier",
    chat_history_loaded: bool = True,
    central_message_area_found: bool = True,
    final_readiness_reason: str = "ready",
) -> BrowserChatReadResult:
    return BrowserChatReadResult(
        success=success,
        messages=messages,
        latest_supplier_messages=latest if latest is not None else messages,
        browser_started=True,
        chat_opened=chat_opened,
        supplier_chat_url=current_url,
        error=error,
        manual_required=manual_required,
        pages_count=1,
        frames_count=1,
        own_messages_count=sum(1 for message in messages if message.sender_guess == "user"),
        supplier_messages_count=sum(1 for message in messages if message.sender_guess == "supplier"),
        system_messages_count=sum(1 for message in messages if message.message_type == "system"),
        product_card_messages_count=sum(1 for message in messages if message.message_type == "product_card"),
        raw_url_loaded=raw_url_loaded,
        navigation_started=navigation_started,
        current_url_raw_for_validation=current_url,
        current_url_raw_host="air.1688.com" if "air.1688.com" in current_url else None,
        current_url_raw_path="/app/ocms-fusion-components-1688/def_cbu_web_im/" if "def_cbu_web_im" in current_url else None,
        strict_chat_url_valid=strict_chat_url_valid,
        chat_iframe_found=chat_iframe_found,
        chat_ui_ready=chat_ui_ready,
        open_wait_duration_ms=open_wait_duration_ms,
        no_contact_visible=no_contact_visible,
        loading_chat_visible=loading_chat_visible,
        reconnect_visible=reconnect_visible,
        conversation_present=conversation_present,
        current_contact_selected=current_contact_selected,
        active_contact_text=active_contact_text,
        chat_history_loaded=chat_history_loaded or bool(messages),
        central_message_area_found=central_message_area_found or bool(messages),
        final_readiness_reason=final_readiness_reason,
    )


def test_unknown_owner_left_candidate_is_not_admitted_as_canonical_supplier_evidence() -> None:
    unknown_left_candidate = BrowserChatMessageCandidate(
        text="Понял",
        sender_guess="supplier",
        sender_reason="left_bubble",
        candidate_zone="central_chat",
        message_type="message",
        frame_role="conversation",
        owner_kind="unknown",
        selector="div.guide-modal > div.guide-copy",
        bounding_box={"x": 340, "y": 300, "width": 220, "height": 48},
    )
    read_result = _chat_read_result(
        messages=[unknown_left_candidate],
        latest=[unknown_left_candidate],
    )

    selected = {
        "incoming": [
            message.text
            for message in check_reply_module._incoming_supplier_candidates(
                read_result,
                last_sent_message_zh=None,
            )
        ],
        "conversation": [
            message.text
            for message in check_reply_module._conversation_supplier_candidates(read_result)
        ],
    }

    assert selected == {"incoming": [], "conversation": []}



async def _fake_save_check_context(**kwargs: Any) -> bool:
    return True


@pytest.fixture(autouse=True)
def _no_real_negotiation_message_writes(monkeypatch):
    monkeypatch.setattr(
        reply_service_module,
        "save_negotiation_message",
        _fake_save_message,
        raising=False,
    )


# ---------------------------------------------------------------------------
# 1. /negotiation_reply is handled, not swallowed by product search
# ---------------------------------------------------------------------------

def test_negotiation_reply_is_registered_as_command():
    """The negotiation_reply_handler should be registered with Command('negotiation_reply')."""
    from aiogram.filters import Command

    source = inspect.getsource(negotiation_reply_handler)
    # Verify the handler exists and is decorated with the right command
    assert "negotiation_reply" in source


def test_negotiation_reply_handler_is_in_negotiation_router():
    """Verify the handler is in the negotiation_1688 router, which is included
    BEFORE the catch-all handlers.router in runner.py."""
    from app.bot.negotiation_1688 import router

    handler_names = []
    for observer in router.message.handlers:
        callback = getattr(observer, "callback", None)
        if callback:
            handler_names.append(callback.__name__)

    assert "negotiation_reply_handler" in handler_names
    # Verify it comes before negotiate_1688_handler
    reply_idx = handler_names.index("negotiation_reply_handler")
    negotiate_idx = handler_names.index("negotiate_1688_handler")
    assert reply_idx < negotiate_idx


def test_negotiation_reply_router_is_before_handlers_router():
    """In runner.py, negotiation_1688.router must be included BEFORE handlers.router."""
    import app.bot.runner as runner_module

    source = inspect.getsource(runner_module.main)
    neg_pos = source.find("negotiation_1688_router")
    handlers_pos = source.find('"app.bot.handlers.router"')
    assert neg_pos < handlers_pos, (
        "negotiation_1688_router must be registered before handlers.router to prevent "
        "the catch-all text handler from swallowing /negotiation_reply"
    )


# ---------------------------------------------------------------------------
# 2. Missing task_id returns friendly usage
# ---------------------------------------------------------------------------

def test_parse_reply_payload_missing_task_id():
    assert _parse_reply_payload("") is None
    assert _parse_reply_payload("  ") is None


def test_parse_reply_payload_accepts_task_id_without_instruction():
    assert _parse_reply_payload("45") == (45, "", False)


def test_retired_service_cannot_reach_legacy_generation_or_persistence(monkeypatch):
    async def run() -> None:
        calls: list[str] = []

        async def explode_ai(*args: Any, **kwargs: Any) -> None:
            calls.append("ai")
            raise AssertionError("retired service must not invoke AI")

        def explode_fallback(*args: Any, **kwargs: Any) -> None:
            calls.append("fallback")
            raise AssertionError("retired service must not invoke fallback generation")

        async def explode_persistence(*args: Any, **kwargs: Any) -> None:
            calls.append("persistence")
            raise AssertionError("retired service must not persist a draft")

        monkeypatch.setattr(reply_service_module, "_ai_complete", explode_ai, raising=False)
        monkeypatch.setattr(reply_service_module, "_deterministic_fallback", explode_fallback, raising=False)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", explode_persistence, raising=False)
        monkeypatch.setattr(
            reply_service_module,
            "save_pending_1688_reply_suggestion",
            explode_persistence,
            raising=False,
        )

        sender = FakeSender()
        result = await NegotiationReplyService(sender=sender).generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="спроси цену",
            send_requested=True,
        )

        assert result.status == "retired"
        assert result.draft_zh == ""
        assert result.summary_ru == ""
        assert result.send_requested is True
        assert result.message_sent is False
        assert sender.calls == []
        assert calls == []

    asyncio.run(run())


def test_retired_handler_redirects_legacy_text_and_inert_send(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        async def explode_approval(**kwargs: Any) -> None:
            raise AssertionError("legacy command must not issue approval")

        monkeypatch.setattr(bot_module, "negotiation_reply_service", NegotiationReplyService())
        monkeypatch.setattr(bot_module, "issue_pending_1688_send_approval", explode_approval)

        message = FakeMessage("/negotiation_reply 45 спроси MOQ --send")
        await negotiation_reply_handler(message)

        assert len(message.answers) == 1
        text = message.answers[0][0]
        assert "эта команда устарела" in text
        assert "/check 45" in text
        assert "/draft 45" in text
        assert "/reply 45" in text
        assert "Флаг --send больше не работает" in text
        assert "Draft reply prepared" not in text
        assert "Chinese draft:" not in text
        assert "/negotiation_reply 45 <instruction> --send" not in text

    asyncio.run(run())


def test_retired_command_cannot_change_existing_or_missing_pending_drafts(tmp_path, monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/retired_reply.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            existing_task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/chat?touid=SupplierX",
                conditions="canonical task",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            expected_pending = await save_pending_1688_reply_suggestion(
                task_id=existing_task.task_id,
                telegram_user_id=42,
                suggested_reply_text="canonical pending A",
                supplier_message_hash="canonical-hash-A",
                session=session,
            )
            empty_task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/790.html",
                supplier_url="https://detail.1688.com/offer/790.html",
                supplier_chat_url="https://air.1688.com/chat?touid=SupplierY",
                conditions="canonical task",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            assert expected_pending is not None

            monkeypatch.setattr(bot_module, "negotiation_reply_service", NegotiationReplyService())
            await negotiation_reply_handler(
                FakeMessage(f"/negotiation_reply {existing_task.task_id} спроси цену B --send")
            )
            await negotiation_reply_handler(FakeMessage(f"/negotiation_reply {empty_task.task_id}"))

            _, existing_pending = await get_pending_1688_reply_suggestion(
                task_id=existing_task.task_id,
                telegram_user_id=42,
                session=session,
            )
            _, empty_pending = await get_pending_1688_reply_suggestion(
                task_id=empty_task.task_id,
                telegram_user_id=42,
                session=session,
            )
            assert existing_pending == expected_pending
            assert empty_pending is None
            await session.commit()

        await engine.dispose()

    asyncio.run(run())


def test_handler_missing_task_id_returns_usage(monkeypatch):
    async def run():
        msg = FakeMessage("/negotiation_reply")
        await negotiation_reply_handler(msg)
        assert msg.answers
        assert "Формат:" in msg.answers[0][0]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Invalid task_id returns friendly error
# ---------------------------------------------------------------------------

def test_parse_reply_payload_non_numeric_task_id():
    assert _parse_reply_payload("abc some instruction") is None


def _retired_test_invalid_task_id_returns_error(monkeypatch):
    async def run():
        async def fake_get(*, task_id):
            return None

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        service = NegotiationReplyService()

        result = await service.generate_draft(
            task_id=999,
            telegram_user_id=42,
            instruction="уточни цену",
        )

        assert result.status == "not_found"
        assert result.error
        assert "999" in result.error

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Task from another user is rejected
# ---------------------------------------------------------------------------

def _retired_test_task_from_another_user_is_rejected(monkeypatch):
    async def run():
        async def fake_get(*, task_id):
            return _task(telegram_user_id=999)

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        service = NegotiationReplyService()

        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни цену",
        )

        assert result.status == "forbidden"
        assert result.error
        assert "another user" in result.error.lower()

    asyncio.run(run())


def _retired_test_forbidden_task_format():
    outcome = NegotiationReplyDraft(
        task_id=45,
        status="forbidden",
        draft_zh="",
        summary_ru="",
        send_requested=False,
        error="This task belongs to another user.",
    )
    text = _format_negotiation_reply_result(outcome)
    assert "forbidden" in text
    assert "another" in text.lower()


# ---------------------------------------------------------------------------
# 5. Draft is generated from instruction
# ---------------------------------------------------------------------------

def _retired_test_draft_generated_from_instruction(monkeypatch):
    async def run():
        task = _task()

        async def fake_get(*, task_id):
            return task

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)

        # Disable AI so we get deterministic fallback
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)

        service = NegotiationReplyService()
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни что значат 50, 60, 70 и спроси цену за 100 штук",
        )

        assert result.status == "draft_ready"
        assert result.draft_zh  # Must have Chinese content
        assert len(result.draft_zh) > 5
        # Verify it contains some Chinese characters
        assert any("\u4e00" <= ch <= "\u9fff" for ch in result.draft_zh)

    asyncio.run(run())


def _retired_test_draft_with_ai_response(monkeypatch):
    async def run():
        task = _task()

        async def fake_get(*, task_id):
            return task

        async def fake_ai(prompt):
            return '{"draft_zh": "您好，请问50、60、70分别是什么意思？", "summary_ru": "Уточняет числа."}'

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)

        service = NegotiationReplyService()
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни что значат 50, 60, 70",
        )

        assert result.status == "draft_ready"
        assert "50" in result.draft_zh
        assert "60" in result.draft_zh
        assert "70" in result.draft_zh
        assert result.summary_ru

    asyncio.run(run())


def _retired_test_reply_uses_saved_check_supplier_context(monkeypatch):
    async def run():
        task = _task(
            last_supplier_messages_json=[
                {"text": "50，60，70"},
                {"text": "装50"},
                {"text": "32公斤"},
            ],
            last_check_result_json={
                "checked_at": "2026-05-31T04:00:00+00:00",
                "supplier_reply_summary_ru": "Поставщик ответил числами 50, 60, 70, упаковкой装50 и весом 32公斤.",
                "extracted_facts": {
                    "price": None,
                    "currency": None,
                    "moq": None,
                    "discount": None,
                    "packaging": "装50",
                    "weight": "32公斤",
                    "photos": None,
                    "shipping": None,
                    "production_time": None,
                },
                "decision": "NEEDS_HUMAN_REVIEW",
                "recommended_next_step_ru": "Уточнить, что означают 50, 60, 70, и запросить цену за 100 штук.",
                "chinese_draft_reply": "您好，请问50、60、70分别是什么意思？如果订购100个，单价是多少？另外装50是每箱50个吗？32公斤是每箱毛重吗？",
            },
            last_check_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        )
        captured_prompt: dict[str, str] = {}

        async def fake_get(*, task_id):
            return task

        async def fake_ai(prompt):
            captured_prompt["value"] = prompt
            return '{"draft_zh": "您好，请问50、60、70分别是什么意思？如果订购100个，单价是多少？", "summary_ru": "Уточняет числа и цену."}'

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)

        service = NegotiationReplyService()
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни что значат 50, 60, 70 и спроси цену за 100 штук",
        )

        assert result.status == "draft_ready"
        assert result.loaded_check_context is True
        assert result.context_missing is False
        assert result.supplier_context_messages_count == 3
        assert "50，60，70" in captured_prompt["value"]
        assert "装50" in captured_prompt["value"]
        assert "32公斤" in captured_prompt["value"]
        assert result.draft_zh == (
            "您好，请问50、60、70分别是什么意思？是不同数量的单价吗？"
            "如果订购100个，单价是多少？另外装50是每箱50个吗？32公斤是每箱毛重吗？谢谢。"
        )
        assert "50/60/70" in result.summary_ru
        assert "`装50`" in result.summary_ru
        assert "`32公斤`" in result.summary_ru

    asyncio.run(run())


def _retired_test_missing_check_context_returns_warning(monkeypatch):
    async def run():
        task = _task()

        async def fake_get(*, task_id):
            return task

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)

        service = NegotiationReplyService()
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни цену за 100 штук",
        )

        assert result.status == "draft_ready"
        assert result.context_missing is True
        assert result.loaded_check_context is False
        assert result.warning_ru == "Нет сохранённого ответа поставщика. Сначала выполните /negotiation_check <task_id>."
        text = _format_negotiation_reply_result(result)
        assert "Draft reply prepared. Not sent." in text
        assert "Ничего не отправлено." in text

    asyncio.run(run())


def _retired_test_draft_format_includes_chinese_and_send_later_hint():
    outcome = NegotiationReplyDraft(
        task_id=45,
        status="draft_ready",
        draft_zh="您好，请问50、60、70分别是什么意思？",
        summary_ru="Черновик уточняет числа.",
        send_requested=False,
    )
    text = _format_negotiation_reply_result(outcome)
    assert "Task ID: 45" in text
    assert "Draft reply prepared" in text
    assert "Chinese draft:" in text
    assert "您好" in text
    assert "Ничего не отправлено." in text
    assert "/negotiation_reply 45 <instruction> --send" in text


# ---------------------------------------------------------------------------
# 6. --send sends exactly one safe follow-up
# ---------------------------------------------------------------------------

def test_send_flag_parsed():
    result = _parse_reply_payload("45 уточни цену --send")
    assert result is not None
    task_id, instruction, send_requested = result
    assert task_id == 45
    assert send_requested is True
    assert "--send" not in instruction


def test_send_flag_at_beginning():
    result = _parse_reply_payload("--send 45 уточни цену")
    assert result is not None
    _, _, send_requested = result
    assert send_requested is True


def _retired_test_send_requested_creates_approval_draft_without_supplier_send(monkeypatch):
    async def run():
        task = _task()
        sender = FakeSender()
        saved_rows: list[dict[str, Any]] = []
        pending_drafts: list[dict[str, Any]] = []

        async def fake_get(*, task_id):
            return task

        async def fake_duplicate_exists(**kwargs):
            return False

        async def fake_save(**kwargs):
            saved_rows.append(kwargs)

        async def fake_save_pending(**kwargs):
            pending_drafts.append(kwargs)
            return {"draft_revision": 1}

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", fake_save)
        monkeypatch.setattr(reply_service_module, "save_pending_1688_reply_suggestion", fake_save_pending)

        service = NegotiationReplyService(sender=sender)
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="уточни цену за 100 штук",
            send_requested=True,
        )

        assert result.status == "approval_required"
        assert result.send_requested is True
        assert result.message_sent is False
        assert sender.calls == []
        assert saved_rows == []
        assert len(pending_drafts) == 1
        assert pending_drafts[0]["suggested_reply_text"] == result.draft_zh

    asyncio.run(run())


def _retired_test_send_success_format():
    outcome = NegotiationReplyDraft(
        task_id=45,
        status="sent",
        draft_zh="您好",
        summary_ru="Тест",
        send_requested=True,
        message_sent=True,
    )
    text = _format_negotiation_reply_result(outcome)
    assert "сообщение отправлено поставщику" in text
    assert "Message sent to supplier:" in text
    assert "No extra message was sent." in text


def _retired_test_duplicate_followup_is_blocked(monkeypatch):
    async def run():
        sender = FakeSender()
        ai_called = False

        async def fake_get(*, task_id):
            return _task()

        async def fake_duplicate_exists(**kwargs):
            return True

        async def fake_ai(prompt):
            nonlocal ai_called
            ai_called = True
            return None

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", _fake_save_message)

        service = NegotiationReplyService(sender=sender)
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=True,
        )

        assert result.status == "duplicate_blocked"
        assert result.duplicate_blocked is True
        assert ai_called is False
        assert sender.calls == []
        text = _format_negotiation_reply_result(result)
        assert "Status: duplicate_blocked" in text
        assert "A follow-up message was already sent for this supplier reply context." in text
        assert "/negotiation_check 45" in text
        assert "Ничего не отправлено." in text

    asyncio.run(run())


def _retired_test_same_send_command_twice_blocks_second_before_ai_and_browser(monkeypatch):
    async def run():
        task = _task(
            last_supplier_messages_json=[{"text": "50пјЊ60пјЊ70"}, {"text": "32е…¬ж–¤"}],
            last_check_result_json={"supplier_reply_summary_ru": "same context"},
            last_check_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        )
        sender = FakeSender()
        saved_rows: list[dict[str, Any]] = []
        ai_calls = 0

        async def fake_get(*, task_id):
            return task

        async def fake_duplicate_exists(**kwargs):
            return any(
                row["status"] == "sent"
                and row.get("context_hash") == kwargs.get("context_hash")
                for row in saved_rows
            )

        async def fake_save(**kwargs):
            saved_rows.append(kwargs)

        async def fake_ai(prompt):
            nonlocal ai_calls
            ai_calls += 1
            return '{"draft_zh": "з¬¬дёЂж¬Ў", "summary_ru": "first"}'

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", fake_save)

        service = NegotiationReplyService(sender=sender)
        first = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=True,
        )
        second = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=True,
        )

        assert first.status == "sent"
        assert second.status == "duplicate_blocked"
        assert len(sender.calls) == 1
        assert ai_calls == 1

    asyncio.run(run())


def _retired_test_different_ai_text_is_blocked_by_context_guard(monkeypatch):
    async def run():
        task = _task(
            last_supplier_messages_json=[{"text": "50пјЊ60пјЊ70"}, {"text": "32е…¬ж–¤"}],
            last_check_result_json={"supplier_reply_summary_ru": "same context"},
            last_check_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        )
        sender = FakeSender()
        saved_rows: list[dict[str, Any]] = []
        ai_calls = 0

        async def fake_get(*, task_id):
            return task

        async def fake_duplicate_exists(**kwargs):
            return any(
                row["status"] == "sent"
                and row.get("context_hash") == kwargs.get("context_hash")
                for row in saved_rows
            )

        async def fake_save(**kwargs):
            saved_rows.append(kwargs)

        async def fake_ai(prompt):
            nonlocal ai_calls
            ai_calls += 1
            draft = "з¬¬дёЂз§ЌиЇґжі•" if ai_calls == 1 else "з¬¬дєЊз§ЌиЇґжі•"
            return f'{{"draft_zh": "{draft}", "summary_ru": "test"}}'

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", fake_save)

        service = NegotiationReplyService(sender=sender)
        first = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С‡С‚Рѕ Р·РЅР°С‡Р°С‚ 50, 60, 70",
            send_requested=True,
        )
        second = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С‡С‚Рѕ Р·РЅР°С‡Р°С‚ 50, 60, 70",
            send_requested=True,
        )

        assert first.status == "sent"
        assert second.status == "duplicate_blocked"
        assert len(sender.calls) == 1
        assert ai_calls == 1

    asyncio.run(run())


def _retired_test_different_instruction_same_context_is_blocked(monkeypatch):
    async def run():
        task = _task(
            last_supplier_messages_json=[{"text": "same supplier reply"}],
            last_check_result_json={"supplier_reply_summary_ru": "same context"},
            last_check_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        )
        sender = FakeSender()
        saved_rows: list[dict[str, Any]] = []
        ai_calls = 0

        async def fake_get(*, task_id):
            return task

        async def fake_duplicate_exists(**kwargs):
            return any(
                row["status"] == "sent"
                and row.get("context_hash") == kwargs.get("context_hash")
                for row in saved_rows
            )

        async def fake_save(**kwargs):
            saved_rows.append(kwargs)

        async def fake_ai(prompt):
            nonlocal ai_calls
            ai_calls += 1
            return '{"draft_zh": "ж‚ЁеҐЅпјЊиЇ·й—®д»·ж јгЂ‚", "summary_ru": "test"}'

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", fake_ai)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", fake_save)

        service = NegotiationReplyService(sender=sender)
        first = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СЃРїСЂРѕСЃРё С†РµРЅСѓ",
            send_requested=True,
        )
        second = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СЃРїСЂРѕСЃРё СѓРїР°РєРѕРІРєСѓ",
            send_requested=True,
        )

        assert first.status == "sent"
        assert second.status == "duplicate_blocked"
        assert len(sender.calls) == 1
        assert ai_calls == 1

    asyncio.run(run())


def _retired_test_new_supplier_check_context_allows_one_more_followup(monkeypatch):
    async def run():
        first_task = _task(
            last_supplier_messages_json=[{"text": "old supplier reply"}],
            last_check_result_json={"supplier_reply_summary_ru": "old context"},
            last_check_at=datetime(2026, 5, 31, 4, 0, tzinfo=timezone.utc),
        )
        second_task = _task(
            last_supplier_messages_json=[{"text": "new supplier reply"}],
            last_check_result_json={"supplier_reply_summary_ru": "new context"},
            last_check_at=datetime(2026, 5, 31, 5, 0, tzinfo=timezone.utc),
        )
        tasks = [first_task, second_task]
        sender = FakeSender()
        saved_rows: list[dict[str, Any]] = []

        async def fake_get(*, task_id):
            return tasks.pop(0)

        async def fake_duplicate_exists(**kwargs):
            return any(
                row["status"] == "sent"
                and row.get("context_hash") == kwargs.get("context_hash")
                for row in saved_rows
            )

        async def fake_save(**kwargs):
            saved_rows.append(kwargs)

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", fake_save)

        service = NegotiationReplyService(sender=sender)
        first = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СЃРїСЂРѕСЃРё С†РµРЅСѓ",
            send_requested=True,
        )
        second = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СЃРїСЂРѕСЃРё С†РµРЅСѓ",
            send_requested=True,
        )

        assert first.status == "sent"
        assert second.status == "sent"
        assert len(sender.calls) == 2
        assert saved_rows[0]["context_hash"] != saved_rows[1]["context_hash"]

    asyncio.run(run())


def _retired_test_missing_supplier_chat_url_returns_manual_required(monkeypatch):
    async def run():
        sender = FakeSender()

        async def fake_get(*, task_id):
            return _task(supplier_chat_url=None)

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", _fake_save_message)

        service = NegotiationReplyService(sender=sender)
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=True,
        )

        assert result.status == "manual_required"
        assert result.manual_required_reason == "supplier_chat_url is missing"
        assert sender.calls == []
        text = _format_negotiation_reply_result(result)
        assert "Copy-ready Chinese message:" in text
        assert "No duplicate message was sent." in text

    asyncio.run(run())


def _retired_test_send_failure_returns_manual_required_with_copy_ready_message(monkeypatch):
    async def run():
        sender = FakeSender(
            SimpleNamespace(
                sent=False,
                supplier_chat_url="https://air.1688.com/chat?touid=cnalichnSupplierX",
                draft_filled=True,
                message_for_supplier="ж‚ЁеҐЅ",
                manual_required_reason="send button not verified",
                blocked_reason=None,
                browser_error=None,
                status="manual_required",
                next_step="copy manually",
            )
        )

        async def fake_get(*, task_id):
            return _task()

        async def fake_duplicate_exists(**kwargs):
            return False

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)
        monkeypatch.setattr(reply_service_module, "sent_followup_message_exists", fake_duplicate_exists)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", _fake_save_message)

        service = NegotiationReplyService(sender=sender)
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=True,
        )

        assert result.status == "manual_required"
        assert result.inserted_verified is True
        assert result.message_sent is False
        text = _format_negotiation_reply_result(result)
        assert "Reason: send button not verified" in text
        assert "Copy-ready Chinese message:" in text

    asyncio.run(run())


def _retired_test_draft_only_does_not_call_sender(monkeypatch):
    async def run():
        sender = FakeSender()

        async def fake_get(*, task_id):
            return _task()

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)
        monkeypatch.setattr(reply_service_module, "save_negotiation_message", _fake_save_message)

        service = NegotiationReplyService(sender=sender)
        result = await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="СѓС‚РѕС‡РЅРё С†РµРЅСѓ Р·Р° 100 С€С‚СѓРє",
            send_requested=False,
        )

        assert result.status == "draft_ready"
        assert result.message_sent is False
        assert sender.calls == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Draft-only mode does not call browser send methods
# ---------------------------------------------------------------------------

def test_service_does_not_import_playwright():
    source = inspect.getsource(reply_service_module)
    assert "import playwright" not in source.lower()
    assert "from playwright" not in source.lower()
    # Verify no import of MessageComposer or Controller1688
    assert "import MessageComposer" not in source
    assert "from app.browser" not in source


def test_service_does_not_import_browser():
    """Verify the negotiation reply service module doesn't import browser modules."""
    source = inspect.getsource(reply_service_module)
    assert "from app.browser" not in source
    assert "import app.browser" not in source


def test_handler_does_not_import_browser():
    """Verify the handler function doesn't call browser for this command."""
    source = inspect.getsource(negotiation_reply_handler)
    assert "from app.browser" not in source
    assert "import playwright" not in source.lower()
    assert "Controller1688" not in source


# ---------------------------------------------------------------------------
# 8. Existing commands still pass (smoke tests)
# ---------------------------------------------------------------------------


class NoopOwnerLogService:
    async def log_supplier_conversation(self, **kwargs: Any) -> None:
        return None

    async def log_audit(self, **kwargs: Any) -> None:
        return None


def test_negotiate_1688_handler_still_exists():
    from app.bot.negotiation_1688 import negotiate_1688_handler
    assert callable(negotiate_1688_handler)


def test_negotiate_1688_handler_blocks_concurrent_browser_runs(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeFirstMessageService:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def send_first_message(self, **kwargs: Any) -> Any:
            self.calls += 1
            self.started.set()
            await self.release.wait()
            return SimpleNamespace(
                task_id=99,
                status="sent",
                supplier_chat_url="https://air.1688.com/chat",
                sent_message_zh="hello supplier",
                message_strategy="single_message",
                duplicate_risk=False,
                duplicate_blocked=False,
                last_error=None,
                duration_seconds=1.2,
                user_data_dir="",
                profile_dir_lock_files=(),
                matching_profile_process_count=0,
                browser_profile_busy=False,
            )

    class FakeOwnerLog:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            self.events.append(kwargs)

    async def run() -> None:
        service = FakeFirstMessageService()
        owner_log = FakeOwnerLog()
        monkeypatch.setattr(bot_module, "negotiation_first_message_service", service)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        if bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked():
            bot_module._NEGOTIATE_1688_BROWSER_LOCK.release()

        first = FakeMessage("/negotiate_1688 https://detail.1688.com/offer/123.html ask price")
        second = FakeMessage("/negotiate_1688 https://detail.1688.com/offer/456.html ask price")

        first_task = asyncio.create_task(bot_module.negotiate_1688_handler(first))
        await service.started.wait()
        await bot_module.negotiate_1688_handler(second)
        service.release.set()
        await first_task

        assert service.calls == 1
        assert second.answers
        assert "Сейчас уже выполняется другая заявка" in second.answers[0][0]
        assert any(event.get("safe_guard_result") == "negotiation_already_running" for event in owner_log.events)
        assert first.answers
        assert "Отправлено поставщику" in first.answers[0][0]

    asyncio.run(run())


def _retired_test_negotiate_1688_profile_busy_is_not_mapped_to_send_failed(monkeypatch):
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_send_1688_message_with_uc(**kwargs: Any) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                success=False,
                message_sent=False,
                error="browser_profile_busy",
                supplier_chat_url=None,
                browser_left_open=False,
                user_data_dir="browser_profiles\\client_42",
                profile_dir_lock_files=("browser_profiles\\client_42\\lockfile",),
                matching_profile_process_count=0,
                browser_profile_busy=True,
            )

        monkeypatch.setattr(
            supplier_negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=True,
                auto_send_1688_first_contact=True,
                visible_1688_automation=False,
                allow_unverified_1688_chat_send=True,
            ),
        )
        monkeypatch.setattr(supplier_negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(supplier_negotiation_module, "local_owner_log_service", NoopOwnerLogService())

        service = SupplierNegotiationService()
        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="owner",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask price",
            planned_message="hello supplier",
        )

        assert calls == [
            {
                "url": "https://detail.1688.com/offer/123.html",
                "user_id": 42,
                "message_text": "hello supplier",
                "allow_unverified_chat_send": True,
            }
        ]
        assert result.sent is False
        assert result.blocked_reason is None
        assert result.browser_error == "browser_profile_busy"
        assert result.browser_profile_busy is True
        assert result.user_data_dir == "browser_profiles\\client_42"
        assert result.profile_dir_lock_files == ("browser_profiles\\client_42\\lockfile",)

    asyncio.run(run())


def _retired_test_first_contact_browser_start_failed_is_not_mapped_to_selector_error(monkeypatch):
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_send_1688_message_with_uc(**kwargs: Any) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                success=False,
                message_sent=False,
                needs_auth=False,
                error="browser_start_failed",
                supplier_chat_url=None,
                browser_left_open=False,
                browser_start_reason="SessionNotCreatedException",
                primary_startup_error="SessionNotCreatedException",
                fallback_startup_error="SessionNotCreatedException",
                cleanup_attempted=True,
                cleanup_killed_process_count=1,
                cleanup_killed_process_ids=(101,),
            )

        monkeypatch.setattr(
            supplier_negotiation_module,
            "settings",
            SimpleNamespace(
                auto_send_1688_messages=True,
                auto_send_1688_first_contact=True,
                visible_1688_automation=False,
                allow_unverified_1688_chat_send=True,
            ),
        )
        monkeypatch.setattr(supplier_negotiation_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        monkeypatch.setattr(supplier_negotiation_module, "local_owner_log_service", NoopOwnerLogService())

        service = SupplierNegotiationService()
        result = await service.send_first_contact_message_for_url(
            telegram_id=42,
            username="owner",
            supplier_url="https://detail.1688.com/offer/123.html",
            request_text="ask price",
            planned_message="hello supplier",
        )

        assert calls
        assert result.sent is False
        assert result.blocked_reason is None
        assert result.browser_error == "browser_start_failed"
        assert result.browser_start_reason == "SessionNotCreatedException"
        assert result.primary_startup_error == "SessionNotCreatedException"
        assert result.fallback_startup_error == "SessionNotCreatedException"
        assert result.cleanup_attempted is True
        assert result.cleanup_killed_process_count == 1
        assert result.cleanup_killed_process_ids == (101,)

    asyncio.run(run())


def _retired_test_first_message_browser_start_failed_status_and_telegram_text(monkeypatch):
    import app.services.negotiation_1688_first_message_service as first_message_module
    from app.services.negotiation_1688_first_message_service import NegotiationFirstMessageService

    class BrowserStartFailedSender:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_first_contact_message_for_url(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return SimpleNamespace(
                sent=False,
                status=None,
                blocked_reason=None,
                browser_error="browser_start_failed",
                supplier_chat_url=None,
                generated_reply="hello supplier",
                duration_seconds=3.4,
                user_data_dir="browser_profiles\\client_42",
                profile_dir_lock_files=(),
                matching_profile_process_count=0,
                browser_profile_busy=False,
                browser_start_reason="SessionNotCreatedException",
                primary_startup_error="SessionNotCreatedException",
                fallback_startup_error="SessionNotCreatedException",
                cleanup_attempted=True,
                cleanup_killed_process_count=1,
                cleanup_killed_process_ids=(101,),
            )

    async def run() -> None:
        updates: list[dict[str, Any]] = []
        sender = BrowserStartFailedSender()

        async def fake_find_duplicate(**kwargs: Any) -> None:
            return None

        async def fake_create_task(**kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(task_id=77)

        async def fake_update_task(**kwargs: Any) -> None:
            updates.append(kwargs)

        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)
        monkeypatch.setattr(first_message_module, "update_negotiation_task", fake_update_task)

        outcome = await NegotiationFirstMessageService(sender=sender).send_first_message(
            telegram_id=42,
            username="owner",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="ask price",
        )

        text = format_negotiation_first_message_result(outcome)
        assert sender.calls
        assert outcome.status == NegotiationTaskStatus.FAILED.value
        assert outcome.last_error == "browser_start_failed"
        assert outcome.browser_start_reason == "SessionNotCreatedException"
        assert outcome.cleanup_attempted is True
        assert updates[-1]["status"] == NegotiationTaskStatus.FAILED
        assert updates[-1]["last_error"] == "browser_start_failed"
        assert "Result: browser_start_failed" in text
        assert "Browser could not start. No message was sent." in text
        assert "Technical reason: Chrome not reachable / SessionNotCreatedException" in text
        assert "chat input/send selector is not verified" not in text

    asyncio.run(run())


def test_first_message_duplicate_guard_blocks_before_sender_launch(monkeypatch):
    import app.services.negotiation_1688_first_message_service as first_message_module
    from app.services.negotiation_1688_first_message_service import NegotiationFirstMessageService

    class ExplodingSender:
        async def send_first_contact_message_for_url(self, **kwargs: Any) -> Any:
            raise AssertionError("duplicate guard must block before browser sender launch")

    async def run() -> None:
        create_calls: list[dict[str, Any]] = []

        async def fake_find_duplicate(**kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                task_id=88,
                supplier_chat_url="https://air.1688.com/chat",
                sent_message_ru="ask price",
                sent_message_zh="hello supplier",
                status=NegotiationTaskStatus.SENT.value,
            )

        async def fake_create_task(**kwargs: Any) -> SimpleNamespace:
            create_calls.append(kwargs)
            raise AssertionError("duplicate guard must not create a new task")

        monkeypatch.setattr(first_message_module, "find_sent_negotiation_task_for_product", fake_find_duplicate)
        monkeypatch.setattr(first_message_module, "create_negotiation_task", fake_create_task)

        outcome = await NegotiationFirstMessageService(sender=ExplodingSender()).send_first_message(
            telegram_id=42,
            username="owner",
            product_url="https://detail.1688.com/offer/123.html",
            instruction="ask price",
        )

        assert outcome.duplicate_blocked is True
        assert outcome.task_id == 88
        assert outcome.message_strategy == "block_duplicate"
        assert create_calls == []

    asyncio.run(run())


def test_format_negotiation_first_message_profile_busy_exact_text():
    text = format_negotiation_first_message_result(
        SimpleNamespace(
            duplicate_blocked=False,
            status="failed",
            task_id=55,
            last_error="browser_profile_busy",
            duration_seconds=None,
            message_strategy="single_message",
            sent_message_zh="hello supplier",
        )
    )

    assert text == (
        "⚠️ Не получилось: Браузер сейчас занят другой задачей.\n"
        "\n"
        "Подожди минуту и повтори.\n"
        "\n"
        "Детали: заявка #55 · причина: browser_profile_busy"
    )


def test_negotiation_check_handler_still_exists():
    from app.bot.negotiation_1688 import negotiation_check_handler
    assert callable(negotiation_check_handler)


def test_negotiation_list_handler_still_exists():
    from app.bot.negotiation_1688 import negotiation_list_handler
    assert callable(negotiation_list_handler)


def test_negotiation_status_handler_still_exists():
    from app.bot.negotiation_1688 import negotiation_status_handler
    assert callable(negotiation_status_handler)


def test_format_negotiation_check_result_still_importable():
    from app.bot.negotiation_1688 import format_negotiation_check_result
    assert callable(format_negotiation_check_result)


# ---------------------------------------------------------------------------
# /repair_1688_chat_url read-only chat URL repair
# ---------------------------------------------------------------------------

def test_repair_1688_chat_url_missing_task_id_returns_usage():
    async def run() -> None:
        msg = FakeMessage("/repair_1688_chat_url")
        await repair_1688_chat_url_handler(msg)
        assert msg.answers
        assert "Формат: /repair_1688_chat_url <номер заявки>" in msg.answers[0][0]
        assert "Пример: /repair_1688_chat_url 55" in msg.answers[0][0]

    asyncio.run(run())


def test_repair_1688_chat_url_task_not_found(monkeypatch):
    async def run() -> None:
        async def fake_get(*, task_id: int):
            return None

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser()
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.repair_chat_url(task_id=404, telegram_user_id=42)

        assert outcome.final_result == "task_not_found"
        assert browser.open_calls == []
        assert audit_payloads[-1]["final_result"] == "task_not_found"
        assert audit_payloads[-1]["no_message_sent"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_already_valid_does_not_start_browser(monkeypatch):
    async def run() -> None:
        valid_chat_url = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789"

        async def fake_get(*, task_id: int):
            return _task(supplier_chat_url=valid_chat_url)

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser()
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.repair_chat_url(task_id=45, telegram_user_id=42)
        text = format_repair_1688_chat_url_result(outcome)

        assert outcome.final_result == "already_valid"
        assert outcome.strict_chat_url_valid is True
        assert browser.open_calls == []
        assert "Браузер не открывался, ничего не отправлено." in text
        assert audit_payloads[-1]["previous_supplier_chat_url"] == valid_chat_url
        assert audit_payloads[-1]["previous_url_type"] == "valid_air_chat_url"
        assert audit_payloads[-1]["product_opened"] is False
        assert audit_payloads[-1]["saved_to_db"] is False
        assert audit_payloads[-1]["no_message_sent"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_session_not_created_exception_is_browser_start_failed(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        task = _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)

        async def fake_get(*, task_id: int):
            return task

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser(repair_chat_url_module.SessionNotCreatedException("chrome not reachable"))
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)

        assert outcome.final_result == "browser_start_failed"
        assert outcome.reason == "SessionNotCreatedException"
        assert outcome.error == "SessionNotCreatedException"
        assert outcome.product_opened is False
        assert outcome.chat_button_found is False
        assert outcome.chat_opened is False
        assert outcome.saved_to_db is False
        assert outcome.cleanup_attempted is True
        assert outcome.cleanup_success is True
        assert audit_payloads[-1]["final_result"] == "browser_start_failed"
        assert audit_payloads[-1]["reason"] == "SessionNotCreatedException"
        assert audit_payloads[-1]["product_opened"] is False
        assert audit_payloads[-1]["chat_button_found"] is False
        assert audit_payloads[-1]["chat_opened"] is False
        assert audit_payloads[-1]["saved_to_db"] is False
        assert audit_payloads[-1]["no_message_sent"] is True
        assert audit_payloads[-1]["cleanup_attempted"] is True
        assert audit_payloads[-1]["cleanup_success"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_returned_session_not_created_is_browser_start_failed(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        task = _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)
        saved_urls: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(*, task_id: int, supplier_chat_url: str) -> bool:
            saved_urls.append({"task_id": task_id, "supplier_chat_url": supplier_chat_url})
            return True

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser(
            SimpleNamespace(
                success=False,
                message_sent=False,
                supplier_chat_url=None,
                error="SessionNotCreatedException",
            )
        )
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(
            browser_controller=browser,
            chat_url_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)

        assert outcome.final_result == "browser_start_failed"
        assert outcome.reason == "SessionNotCreatedException"
        assert outcome.product_opened is False
        assert outcome.cleanup_attempted is True
        assert saved_urls == []
        assert audit_payloads[-1]["final_result"] == "browser_start_failed"
        assert audit_payloads[-1]["product_opened"] is False
        assert audit_payloads[-1]["cleanup_attempted"] is True
        assert audit_payloads[-1]["cleanup_success"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_profile_busy_maps_exact_result_and_audit(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        task = _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)
        saved_urls: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(*, task_id: int, supplier_chat_url: str) -> bool:
            saved_urls.append({"task_id": task_id, "supplier_chat_url": supplier_chat_url})
            return True

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser(
            SimpleNamespace(
                success=False,
                message_sent=False,
                supplier_chat_url=None,
                error="browser_profile_busy",
                user_data_dir="browser_profiles\\client_42",
                profile_dir_lock_files=("browser_profiles\\client_42\\lockfile",),
                matching_profile_process_count=1,
                browser_profile_busy=True,
            )
        )
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(
            browser_controller=browser,
            chat_url_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)
        text = format_repair_1688_chat_url_result(outcome)

        assert outcome.final_result == "browser_profile_busy"
        assert outcome.reason == "profile_already_open"
        assert outcome.error == "browser_profile_busy"
        assert outcome.product_opened is False
        assert outcome.chat_button_found is False
        assert outcome.chat_opened is False
        assert outcome.saved_to_db is False
        assert outcome.cleanup_attempted is False
        assert outcome.cleanup_success is None
        assert outcome.user_data_dir == "browser_profiles\\client_42"
        assert outcome.profile_dir_lock_files == ("browser_profiles\\client_42\\lockfile",)
        assert outcome.matching_profile_process_count == 1
        assert outcome.browser_profile_busy is True
        assert saved_urls == []
        assert text == BROWSER_PROFILE_BUSY_MESSAGE
        assert audit_payloads[-1]["final_result"] == "browser_profile_busy"
        assert audit_payloads[-1]["reason"] == "profile_already_open"
        assert audit_payloads[-1]["no_message_sent"] is True
        assert audit_payloads[-1]["cleanup_attempted"] is False
        assert audit_payloads[-1]["user_data_dir"] == "browser_profiles\\client_42"
        assert audit_payloads[-1]["profile_dir_lock_files"] == ["browser_profiles\\client_42\\lockfile"]
        assert audit_payloads[-1]["matching_profile_process_count"] == 1
        assert audit_payloads[-1]["browser_profile_busy"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_product_url_opens_product_and_saves_valid_chat(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        repaired_chat_url = (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
            "?offerId=624940568962"
        )
        task = _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)
        saved_urls: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(*, task_id: int, supplier_chat_url: str) -> bool:
            saved_urls.append({"task_id": task_id, "supplier_chat_url": supplier_chat_url})
            return True

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser(
            SimpleNamespace(
                success=True,
                message_sent=False,
                supplier_chat_url=repaired_chat_url,
                error=None,
            )
        )
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(
            browser_controller=browser,
            chat_url_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)
        text = format_repair_1688_chat_url_result(outcome)

        assert outcome.final_result == "repaired"
        assert outcome.repaired_supplier_chat_url == repaired_chat_url
        assert outcome.strict_chat_url_valid is True
        assert browser.open_calls[0]["product_url"] == product_url
        assert browser.open_calls[0]["offer_id"] == "624940568962"
        assert saved_urls == [{"task_id": 55, "supplier_chat_url": repaired_chat_url}]
        assert text == (
            "Заявка #55: ссылку на чат поставщика восстановил. "
            "Теперь выполните /check 55. Ничего не отправлено."
        )
        assert audit_payloads[-1]["task_id"] == 55
        assert audit_payloads[-1]["offer_id"] == "624940568962"
        assert audit_payloads[-1]["product_url"] == product_url
        assert audit_payloads[-1]["previous_supplier_chat_url"] == product_url
        assert audit_payloads[-1]["previous_url_type"] == "product_url"
        assert audit_payloads[-1]["product_opened"] is True
        assert audit_payloads[-1]["chat_button_found"] is True
        assert audit_payloads[-1]["chat_opened"] is True
        assert audit_payloads[-1]["repaired_supplier_chat_url"] == repaired_chat_url
        assert audit_payloads[-1]["strict_chat_url_valid"] is True
        assert audit_payloads[-1]["saved_to_db"] is True
        assert audit_payloads[-1]["no_message_sent"] is True
        assert audit_payloads[-1]["final_result"] == "repaired"

    asyncio.run(run())


def test_repair_1688_chat_url_wrong_offer_id_is_rejected(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        wrong_chat_url = (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
            "?offerId=857795412573"
        )
        task = _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)
        saved_urls: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(*, task_id: int, supplier_chat_url: str) -> bool:
            saved_urls.append({"task_id": task_id, "supplier_chat_url": supplier_chat_url})
            return True

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeRepairBrowser(
            SimpleNamespace(
                success=True,
                message_sent=False,
                supplier_chat_url=wrong_chat_url,
                error=None,
            )
        )
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(
            browser_controller=browser,
            chat_url_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)

        assert outcome.final_result == "wrong_offer_id"
        assert outcome.strict_chat_url_valid is False
        assert outcome.repaired_supplier_chat_url == wrong_chat_url
        assert saved_urls == []
        assert audit_payloads[-1]["repaired_supplier_chat_url"] == wrong_chat_url
        assert audit_payloads[-1]["strict_chat_url_valid"] is False
        assert audit_payloads[-1]["saved_to_db"] is False
        assert audit_payloads[-1]["final_result"] == "wrong_offer_id"
        assert audit_payloads[-1]["no_message_sent"] is True

    asyncio.run(run())


def test_repair_1688_chat_url_never_types_into_composer_or_clicks_send(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"
        repaired_chat_url = (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/"
            "?offerId=624940568962"
        )

        async def fake_get(*, task_id: int):
            return _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=None)

        async def fake_save(*, task_id: int, supplier_chat_url: str) -> bool:
            return True

        browser = FakeRepairBrowser(
            SimpleNamespace(
                success=True,
                message_sent=False,
                supplier_chat_url=repaired_chat_url,
                error=None,
            )
        )
        monkeypatch.setattr(repair_chat_url_module, "get_negotiation_task", fake_get)
        service = Repair1688ChatUrlService(
            browser_controller=browser,
            chat_url_saver=fake_save,
            audit_writer=lambda payload: None,
        )

        outcome = await service.repair_chat_url(task_id=55, telegram_user_id=42)

        assert outcome.final_result == "repaired"
        assert browser.open_calls == [
            {
                "telegram_user_id": 42,
                "product_url": product_url,
                "offer_id": "624940568962",
                "task_id": 55,
            }
        ]

    asyncio.run(run())


def test_default_repair_browser_uses_no_send_chat_open_flag(monkeypatch):
    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_send_1688_message_with_uc(**kwargs: Any) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                success=True,
                message_sent=False,
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=55",
                error=None,
            )

        monkeypatch.setattr(repair_chat_url_module, "send_1688_message_with_uc", fake_send_1688_message_with_uc)
        browser = repair_chat_url_module.UcRepairChatUrlBrowser()

        result = await browser.open_supplier_chat(
            telegram_user_id=42,
            product_url="https://detail.1688.com/offer/55.html",
        )

        assert result.message_sent is False
        assert calls == [
            {
                "url": "https://detail.1688.com/offer/55.html",
                "user_id": 42,
                "message_text": "",
                "allow_unverified_chat_send": False,
            }
        ]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# /check_1688_reply read-only reply check
# ---------------------------------------------------------------------------

INVALID_SAVED_CHAT_URL_MESSAGE = (
    "У заявки нет рабочей ссылки на чат с поставщиком. "
    "Сначала выполните /repair_1688_chat_url <номер заявки>. Ничего не отправлено."
)


def test_check_1688_reply_handler_still_exists():
    assert callable(check_1688_reply_handler)


def test_check_1688_reply_missing_task_id_returns_usage():
    async def run() -> None:
        msg = FakeMessage("/check_1688_reply")
        await check_1688_reply_handler(msg)
        assert msg.answers
        # Phase 2C: usage hints name the deployed short alias.
        assert "Формат: /check <номер заявки> [force]" in msg.answers[0][0]
        assert "Пример: /check 57" in msg.answers[0][0]

    asyncio.run(run())


@pytest.mark.parametrize("payload", ["72 force", "72 --force"])
def test_parse_check_1688_reply_payload_accepts_force_modes(payload: str):
    assert _parse_check_1688_reply_payload(payload) == (72, True)


@pytest.mark.parametrize("command", ["/check_1688_reply 72 force", "/check_1688_reply 72 --force"])
def test_check_1688_reply_handler_passes_force_modes(monkeypatch, command: str):
    import app.bot.negotiation_1688 as bot_module

    class FakeCheckReplyService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def check_reply(self, **kwargs: Any) -> check_reply_module.Check1688ReplyOutcome:
            self.calls.append(kwargs)
            return check_reply_module.Check1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="no_new_reply",
                task=_task(task_id=kwargs["task_id"]),
                offer_id="789",
                strict_chat_url_valid=True,
                force_reanalyze=kwargs["force_reanalyze"],
            )

    class FakeOwnerLog:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            self.events.append(kwargs)

    async def run() -> None:
        service = FakeCheckReplyService()
        owner_log = FakeOwnerLog()
        monkeypatch.setattr(bot_module, "check_1688_reply_service", service)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        msg = FakeMessage(command)
        await bot_module.check_1688_reply_handler(msg)

        assert service.calls == [
            {
                "task_id": 72,
                "telegram_user_id": 42,
                "force_reanalyze": True,
            }
        ]
        assert msg.answers
        assert "переговоры по заявке #72 только начинаются" in msg.answers[0][0]
        assert owner_log.events[-1]["metadata"]["force_reanalyze"] is True
        assert owner_log.events[-1]["metadata"]["no_message_sent"] is True

    asyncio.run(run())


def test_check_1688_reply_handler_does_not_call_service_when_chrome_guard_is_busy(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeCheckReplyService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def check_reply(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        service = FakeCheckReplyService()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "check_1688_reply_service", service)
        held_lease = await guard.try_acquire(
            chrome_job_type="test_existing_1688_job",
            task_id=99,
            user_id=7,
        )
        assert held_lease is not None

        try:
            msg = FakeMessage("/check_1688_reply 72", user_id=42)
            await bot_module.check_1688_reply_handler(msg)

            assert service.calls == []
            assert msg.answers == [("Сейчас уже выполняется другая проверка 1688. Попробуйте чуть позже.", {})]
        finally:
            held_lease.release()

    asyncio.run(run())


def test_check_1688_reply_handler_releases_chrome_guard_after_success(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeCheckReplyService:
        async def check_reply(self, **kwargs: Any) -> check_reply_module.Check1688ReplyOutcome:
            return check_reply_module.Check1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="no_new_reply",
                task=_task(task_id=kwargs["task_id"]),
                offer_id="789",
                strict_chat_url_valid=True,
            )

    class FakeOwnerLog:
        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            return None

    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "check_1688_reply_service", FakeCheckReplyService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", FakeOwnerLog())

        await bot_module.check_1688_reply_handler(FakeMessage("/check_1688_reply 72"))

        next_lease = await guard.try_acquire(chrome_job_type="test_next_1688_job")
        assert next_lease is not None
        next_lease.release()

    asyncio.run(run())


def test_check_1688_reply_handler_releases_chrome_guard_after_error(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FailingCheckReplyService:
        async def check_reply(self, **kwargs: Any) -> None:
            raise RuntimeError("manual check failed")

    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "check_1688_reply_service", FailingCheckReplyService())

        with pytest.raises(RuntimeError, match="manual check failed"):
            await bot_module.check_1688_reply_handler(FakeMessage("/check_1688_reply 72"))

        next_lease = await guard.try_acquire(chrome_job_type="test_next_1688_job")
        assert next_lease is not None
        next_lease.release()

    asyncio.run(run())


def test_check_1688_reply_after_stop_remains_read_only_and_does_not_auto_send(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeCheckReplyService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def check_reply(self, **kwargs: Any) -> check_reply_module.Check1688ReplyOutcome:
            self.calls.append(kwargs)
            return check_reply_module.Check1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="reply_found",
                task=_task(task_id=kwargs["task_id"], auto_1688_enabled=False),
                supplier_name="SupplierX",
                offer_id="789",
                original_text="price is 12",
                translation_ru="Supplier says price is 12.",
                summary_ru="Supplier answered with price.",
                suggested_reply_zh="please confirm shipping",
                newest_incoming_hash="reply-hash-after-stop",
                suggested_reply_saved=True,
                strict_chat_url_valid=True,
            )

    class ExplodingSendService:
        async def send_latest_pending_reply(self, **kwargs: Any) -> None:
            raise AssertionError("/check_1688_reply after /stop must not auto-send")

    class FakeOwnerLog:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            self.events.append(kwargs)

    async def run() -> None:
        service = FakeCheckReplyService()
        owner_log = FakeOwnerLog()
        monkeypatch.setattr(bot_module, "check_1688_reply_service", service)
        monkeypatch.setattr(bot_module, "send_1688_reply_service", ExplodingSendService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)

        msg = FakeMessage("/check_1688_reply 72", user_id=42)
        await bot_module.check_1688_reply_handler(msg)

        assert service.calls == [{"task_id": 72, "telegram_user_id": 42, "force_reanalyze": False}]
        assert owner_log.events[-1]["safe_guard_result"] == "read_only_no_send"
        assert owner_log.events[-1]["metadata"]["no_message_sent"] is True
        text = msg.answers[0][0]
        assert "Поставщик ответил — заявка #72" in text
        assert "/reply 72" in text
        assert "auto_sent" not in text

    asyncio.run(run())


def test_check_1688_reply_saves_latest_suggested_reply(monkeypatch):
    async def run() -> None:
        task = _task(task_id=45)
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        supplier_reply = _chat_message("\u53ef\u4ee5\uff0c\u8fd0\u8d39\u9700\u8981\u770b\u5730\u5740\u3002")
        saved_suggestions: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save_suggestion(**kwargs: Any) -> dict[str, Any]:
            saved_suggestions.append(kwargs)
            return {"sent": False, **kwargs}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply])
            ),
            analyzer=FakeReplyAnalyzer(draft="\u60a8\u597d\uff0c\u8bf7\u95ee\u51c6\u786e\u5355\u4ef7\u662f\u591a\u5c11\uff1f\u8c22\u8c22\u3002"),
            translation_service=FakeTranslation("shipping depends on address"),
            check_context_saver=_fake_save_check_context,
            suggested_reply_saver=fake_save_suggestion,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "reply_found"
        assert outcome.suggested_reply_saved is True
        assert saved_suggestions
        saved = saved_suggestions[-1]
        assert saved["task_id"] == 45
        assert saved["telegram_user_id"] == 42
        assert outcome.canonical_state is not None
        assert outcome.canonical_state.pending_draft is not None
        assert saved["suggested_reply_text"] == outcome.canonical_state.pending_draft.chinese
        assert saved["suggested_reply_text"] == outcome.suggested_reply_zh
        assert outcome.suggested_reply_status == "canonical_contract_fallback"
        assert saved["supplier_message_hash"] == outcome.newest_incoming_hash
        assert saved["supplier_reply_text"] == supplier_reply.text
        assert saved["supplier_messages"][0]["text"] == supplier_reply.text
        assert saved["supplier_messages"][0]["message_hash"] == outcome.newest_incoming_hash

    asyncio.run(run())


def test_pending_1688_reply_handler_shows_latest_unsent_suggested_reply_without_browser_or_send(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class ExplodingCheckService:
        async def check_reply(self, **kwargs: Any) -> None:
            raise AssertionError("/pending_1688_reply must not open browser")

    class ExplodingReplyService:
        async def generate_draft(self, **kwargs: Any) -> None:
            raise AssertionError("/pending_1688_reply must not send supplier messages")

    async def run() -> None:
        calls: list[dict[str, int]] = []
        draft = "请确认产品材质。"
        draft_hash = hashlib.sha256(draft.encode("utf-8")).hexdigest()
        task = _task(
            task_id=72,
            supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
            negotiation_memory_json=_canonical_summary_state(
                task_id=72,
                negotiation_status="needs_clarification",
                recommendation="Canonical recommendation: ask only for material.",
                requirements=[("material", "unresolved")],
            ),
            pending_draft_revision=1,
            pending_draft_hash=draft_hash,
            pending_draft_sent_at=None,
            pending_send_claim_token=None,
            pending_send_claim_status=None,
        )
        pending = {
            "task_id": 72,
            "suggested_reply_text": draft,
            "draft_revision": 1,
            "draft_hash": draft_hash,
            "supplier_message_hash": "hash-1",
            "context_hash": "hash-1",
            "sent": False,
        }

        async def fake_get_valid_pending(*, task_id: int, telegram_user_id: int):
            calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id})
            return task, pending

        monkeypatch.setattr(bot_module, "get_valid_pending_1688_reply_suggestion", fake_get_valid_pending)
        monkeypatch.setattr(bot_module, "check_1688_reply_service", ExplodingCheckService())
        monkeypatch.setattr(bot_module, "negotiation_reply_service", ExplodingReplyService())

        msg = FakeMessage("/pending_1688_reply 72", user_id=42)
        await pending_1688_reply_handler(msg)

        assert calls == [{"task_id": 72, "telegram_user_id": 42}]
        assert msg.answers
        text = msg.answers[0][0]
        assert draft in text
        assert "/send_1688_reply 72" in text
        assert "Браузер не открывался. Сообщение поставщику не отправлялось." in text

    asyncio.run(run())


class Exploding1688SideEffectService:
    def __getattr__(self, name: str):
        raise AssertionError(f"new user 1688 session commands must not call browser/send service: {name}")


def _install_exploding_1688_side_effects(monkeypatch, bot_module) -> None:
    exploding = Exploding1688SideEffectService()
    for attr in (
        "check_1688_reply_service",
        "send_1688_reply_service",
        "negotiation_first_message_service",
        "negotiation_check_service",
        "repair_1688_chat_url_service",
        "watch_1688_reply_service",
    ):
        monkeypatch.setattr(bot_module, attr, exploding)


def test_connect_1688_handler_prepares_personal_session_without_browser_or_send(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        def __init__(self) -> None:
            self.calls: list[int] = []

        async def prepare_connection(self, telegram_user_id: int) -> User1688SessionView:
            self.calls.append(telegram_user_id)
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="auth_link_pending",
                latest_auth_session_status="created",
                latest_auth_session_expires_at=datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc),
                latest_auth_session_public_id="public-42",
                latest_auth_link="https://techno1688.duckdns.org/auth/1688/raw-token-42",
            )

    async def run() -> None:
        monkeypatch.setenv(
            "PUBLIC_1688_AUTH_BASE_URL",
            "https://techno1688.duckdns.org/auth/1688",
        )
        service = FakeUser1688SessionService()
        monkeypatch.setattr(bot_module, "user_1688_session_service", service)
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/connect_1688", user_id=1682256862)
        await connect_1688_handler(msg)

        assert service.calls == [1682256862]
        expected_text = format_connect_1688_result(
            User1688SessionView(
                telegram_user_id=1682256862,
                profile_dir="browser_profiles/client_1682256862",
                auth_status="auth_link_pending",
                latest_auth_session_status="created",
                latest_auth_session_expires_at=datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc),
                latest_auth_session_public_id="public-42",
                latest_auth_link="https://techno1688.duckdns.org/auth/1688/raw-token-42",
            )
        )
        text, kwargs = msg.answers[0]
        assert text == expected_text
        assert kwargs["disable_web_page_preview"] is True
        keyboard = kwargs["reply_markup"]
        assert keyboard.inline_keyboard[0][0].url == (
            "https://techno1688.duckdns.org/auth/1688/raw-token-42"
        )
        assert "Ваш личный профиль 1688 подготовлен." in text
        assert "Ссылка для входа:" in text
        assert "\nhttps://techno1688.duckdns.org/auth/1688/raw-token-42" in text
        # 10:15 UTC renders as 15:15 in the server-local (Asia/Almaty) clock
        assert "Действует до: 2026-06-21 15:15" in text
        assert "доступен адрес сервера (VPS/домен)" in text
        assert "Проверить статус: /browser_status_1688" in text
        assert "token_hash" not in text
        assert hashlib.sha256(b"raw-token-42").hexdigest() not in text

    asyncio.run(run())


def test_connect_1688_handler_attaches_keyboard_for_public_https_link(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        def __init__(self) -> None:
            self.calls: list[int] = []

        async def prepare_connection(self, telegram_user_id: int) -> User1688SessionView:
            self.calls.append(telegram_user_id)
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="auth_link_pending",
                latest_auth_session_status="created",
                latest_auth_session_expires_at=datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc),
                latest_auth_session_public_id="public-42",
                latest_auth_link="https://auth.example.com/auth/1688/raw-token-42",
            )

    async def run() -> None:
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        service = FakeUser1688SessionService()
        monkeypatch.setattr(bot_module, "user_1688_session_service", service)
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/connect_1688", user_id=42)
        await connect_1688_handler(msg)

        assert service.calls == [42]
        text, kwargs = msg.answers[0]
        assert "\nhttps://auth.example.com/auth/1688/raw-token-42" in text
        assert "Локальная ссылка не может быть кнопкой Telegram." not in text
        keyboard = kwargs["reply_markup"]
        button = keyboard.inline_keyboard[0][0]
        assert button.text == "🔐 Открыть вход 1688"
        assert button.url == "https://auth.example.com/auth/1688/raw-token-42"
        assert "token_hash" not in text

    asyncio.run(run())


def test_connect_1688_button_bad_request_falls_back_without_second_session(monkeypatch, caplog):
    import app.bot.negotiation_1688 as bot_module

    raw_token = "raw-token-42"
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    class FakeUser1688SessionService:
        def __init__(self) -> None:
            self.prepare_calls: list[int] = []
            self.revoke_calls: list[int] = []

        async def prepare_connection(self, telegram_user_id: int) -> User1688SessionView:
            self.prepare_calls.append(telegram_user_id)
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="auth_link_pending",
                latest_auth_session_status="created",
                latest_auth_session_expires_at=datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc),
                latest_auth_session_public_id="public-42",
                latest_auth_link=f"https://auth.example.com/auth/1688/{raw_token}",
            )

        async def revoke_auth_link(self, telegram_user_id: int) -> int:
            self.revoke_calls.append(telegram_user_id)
            return 0

    class BadUrlButtonMessage(FakeMessage):
        async def answer(self, text: str, **kwargs: Any) -> None:
            if kwargs.get("reply_markup") is not None:
                raise TelegramBadRequest(
                    method=SimpleNamespace(),
                    message=(
                        "inline keyboard button URL "
                        f"'https://auth.example.com/auth/1688/{raw_token}' is invalid: Wrong HTTP URL"
                    ),
                )
            await super().answer(text, **kwargs)

    async def run() -> None:
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        service = FakeUser1688SessionService()
        monkeypatch.setattr(bot_module, "user_1688_session_service", service)
        _install_exploding_1688_side_effects(monkeypatch, bot_module)
        caplog.set_level("WARNING", logger="app.bot.negotiation_1688")

        msg = BadUrlButtonMessage("/connect_1688", user_id=42)
        await connect_1688_handler(msg)

        assert service.prepare_calls == [42]
        assert service.revoke_calls == []
        assert len(msg.answers) == 1
        text, kwargs = msg.answers[0]
        assert kwargs["disable_web_page_preview"] is True
        assert "reply_markup" not in kwargs
        assert f"\nhttps://auth.example.com/auth/1688/{raw_token}" in text
        assert "token_hash" not in text
        assert raw_token not in caplog.text
        assert token_hash not in caplog.text
        assert "connect_1688_inline_keyboard_invalid_url_fallback host=auth.example.com" in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize(
    "configured_value",
    (
        None,
        "https://your-commercial-domain.example/auth/1688",
        "http://localhost:8000/auth/1688",
        "http://93.170.73.239:8000/auth/1688",
    ),
)
def test_connect_1688_rejects_missing_or_placeholder_public_auth_base(
    configured_value: str | None,
    monkeypatch,
) -> None:
    import app.bot.negotiation_1688 as bot_module

    class ExplodingSessionService:
        async def prepare_connection(self, telegram_user_id: int) -> User1688SessionView:
            raise AssertionError(f"auth session must not be created for {telegram_user_id}")

    async def run() -> None:
        if configured_value is None:
            monkeypatch.delenv("PUBLIC_1688_AUTH_BASE_URL", raising=False)
        else:
            monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", configured_value)
        monkeypatch.setattr(bot_module, "user_1688_session_service", ExplodingSessionService())

        msg = FakeMessage("/connect_1688", user_id=42)
        await connect_1688_handler(msg)

        assert msg.answers == [
            (
                "1688 auth link is not configured. Set PUBLIC_1688_AUTH_BASE_URL to the trusted HTTPS domain ending in /auth/1688.",
                {"disable_web_page_preview": True},
            )
        ]

    asyncio.run(run())


def test_1688_status_handler_shows_prepared_personal_profile_without_browser(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        async def get_status(self, telegram_user_id: int) -> User1688SessionView:
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="auth_link_pending",
                latest_auth_session_status="created",
                latest_auth_session_expires_at=datetime(2026, 6, 21, 10, 15, tzinfo=timezone.utc),
                latest_auth_session_public_id="public-42",
            )

    async def run() -> None:
        monkeypatch.delenv("PUBLIC_1688_AUTH_BASE_URL", raising=False)
        monkeypatch.setattr(bot_module, "user_1688_session_service", FakeUser1688SessionService())
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/1688_status", user_id=1682256862)
        await user_1688_status_handler(msg)

        text = msg.answers[0][0]
        assert "Статус 1688: профиль подготовлен, ожидается ссылка входа" in text
        assert "Режим профиля: только личный аккаунт." in text
        assert "Профиль: browser_profiles/client_1682256862" in text
        assert "Локальная ссылка работает только на компьютере с запущенным auth-server." in text

        # 10:15 UTC renders as 15:15 in the server-local (Asia/Almaty) clock
        assert "2026-06-21 15:15" in text

    asyncio.run(run())


def test_1688_status_handler_shows_not_connected_without_browser(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        async def get_status(self, telegram_user_id: int) -> User1688SessionView:
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="not_connected",
            )

    async def run() -> None:
        monkeypatch.setattr(bot_module, "user_1688_session_service", FakeUser1688SessionService())
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/1688_status", user_id=42)
        await user_1688_status_handler(msg)

        assert msg.answers[0][0] == (
            "Статус 1688: 1688 не подключен\n"
            "Режим профиля: только личный аккаунт.\n"
            "Профиль: browser_profiles/client_42"
        )
        assert msg.answers[0][1] == {"disable_web_page_preview": True}

    asyncio.run(run())


def test_disconnect_1688_handler_marks_disconnected_without_browser_or_profile_delete(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        def __init__(self) -> None:
            self.calls: list[int] = []

        async def disconnect(self, telegram_user_id: int) -> User1688SessionView:
            self.calls.append(telegram_user_id)
            return User1688SessionView(
                telegram_user_id=telegram_user_id,
                profile_dir=f"browser_profiles/client_{telegram_user_id}",
                auth_status="disconnected",
            )

    async def run() -> None:
        service = FakeUser1688SessionService()
        monkeypatch.setattr(bot_module, "user_1688_session_service", service)
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/disconnect_1688", user_id=42)
        await disconnect_1688_handler(msg)

        assert service.calls == [42]
        assert msg.answers == [
            (
                format_disconnect_1688_result(
                    User1688SessionView(
                        telegram_user_id=42,
                        profile_dir="browser_profiles/client_42",
                        auth_status="disconnected",
                    )
                ),
                {"disable_web_page_preview": True},
            )
        ]
        assert "1688 отключен." in msg.answers[0][0]

    asyncio.run(run())


def test_revoke_1688_auth_link_handler_revokes_without_browser_or_disconnect(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeUser1688SessionService:
        def __init__(self) -> None:
            self.calls: list[int] = []

        async def revoke_auth_link(self, telegram_user_id: int) -> int:
            self.calls.append(telegram_user_id)
            return 2

    async def run() -> None:
        service = FakeUser1688SessionService()
        monkeypatch.setattr(bot_module, "user_1688_session_service", service)
        _install_exploding_1688_side_effects(monkeypatch, bot_module)

        msg = FakeMessage("/revoke_1688_auth_link", user_id=42)
        await revoke_1688_auth_link_handler(msg)

        assert service.calls == [42]
        assert msg.answers == [
            (
                format_revoke_1688_auth_link_result(2),
                {"disable_web_page_preview": True},
            )
        ]

    asyncio.run(run())


def test_user_1688_status_formatter_maps_all_public_statuses() -> None:
    expected = {
        "not_connected": "1688 не подключен",
        "auth_link_pending": "профиль подготовлен, ожидается ссылка входа",
        "waiting_for_login": "ожидаем вход в 1688",
        "connected": "1688 подключен",
        "expired": "сессия истекла, нужно войти заново",
        "failed": "ошибка подключения",
        "disconnected": "1688 отключен",
    }
    for status, label in expected.items():
        text = format_user_1688_status(
            User1688SessionView(
                telegram_user_id=42,
                profile_dir="browser_profiles/client_42",
                auth_status=status,
                last_auth_error="bad auth" if status == "failed" else None,
            )
        )
        assert f"Статус 1688: {label}" in text
        assert "Режим профиля: только личный аккаунт." in text
        assert "Профиль: browser_profiles/client_42" in text
    assert "Ошибка: bad auth" in format_user_1688_status(
        User1688SessionView(
            telegram_user_id=42,
            profile_dir="browser_profiles/client_42",
            auth_status="failed",
            last_auth_error="bad auth",
        )
    )


def _retired_test_auto_1688_on_enables_auto_mode(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool):
            calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return _task(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)

        msg = FakeMessage("/auto_1688_on 72", user_id=42)
        await auto_1688_on_handler(msg)

        assert calls == [{"task_id": 72, "telegram_user_id": 42, "enabled": True}]
        assert msg.answers[0][0] == (
            "Task ID: 72\n"
            "Status: auto_enabled\n"
            "Auto mode is enabled with safety gates. Pause state was cleared."
        )

    asyncio.run(run())


def test_auto_1688_off_disables_auto_mode(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_set_auto_mode(*, task_id: int, telegram_user_id: int, enabled: bool):
            calls.append({"task_id": task_id, "telegram_user_id": telegram_user_id, "enabled": enabled})
            return _task(task_id=task_id, auto_1688_enabled=enabled)

        monkeypatch.setattr(bot_module, "set_1688_auto_mode", fake_set_auto_mode)

        msg = FakeMessage("/auto_1688_off 72", user_id=42)
        await auto_1688_off_handler(msg)

        assert calls == [{"task_id": 72, "telegram_user_id": 42, "enabled": False}]
        assert msg.answers[0][0] == "Заявка #72: автоотправка выключена."

    asyncio.run(run())


def test_auto_1688_status_lists_enabled_tasks(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        async def fake_list_auto_tasks(*, telegram_user_id: int, limit: int):
            assert telegram_user_id == 42
            assert limit == 100
            return [
                _task(
                    task_id=72,
                    supplier_chat_url=(
                        "https://air.1688.com/app/ocms-fusion-components-1688/"
                        "def_cbu_web_im/?offerId=789&touid=SupplierX"
                    ),
                    auto_1688_enabled=True,
                )
            ]

        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100):
            assert telegram_user_id == 42
            assert limit == 1000
            return [SimpleNamespace(task_id=72)]

        monkeypatch.setattr(bot_module, "list_auto_1688_tasks_for_user", fake_list_auto_tasks)
        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)

        msg = FakeMessage("/auto_1688_status", user_id=42)
        await auto_1688_status_handler(msg)

        assert msg.answers[0][0] == (
            "Заявки с автоотправкой:\n"
            "\n"
            "Заявка #72\n"
            "Поставщик: SupplierX\n"
            "Товар 1688: 789\n"
            "Слежение: включено\n"
            "Автоотправка: включена"
        )

    asyncio.run(run())


def test_auto_1688_status_shows_paused_task_state(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        async def fake_list_auto_tasks(*, telegram_user_id: int, limit: int):
            assert telegram_user_id == 42
            assert limit == 100
            return [
                _task(
                    task_id=72,
                    supplier_chat_url=(
                        "https://air.1688.com/app/ocms-fusion-components-1688/"
                        "def_cbu_web_im/?offerId=789&touid=SupplierX"
                    ),
                    auto_1688_enabled=True,
                    auto_1688_paused_reason="summary.status=ready_for_user_decision",
                    last_negotiation_status="ready_for_user_decision",
                )
            ]

        async def fake_list_watches(*, telegram_user_id: int | None = None, limit: int = 100):
            assert telegram_user_id == 42
            assert limit == 1000
            return [SimpleNamespace(task_id=72)]

        monkeypatch.setattr(bot_module, "list_auto_1688_tasks_for_user", fake_list_auto_tasks)
        monkeypatch.setattr(bot_module, "list_active_1688_reply_watches", fake_list_watches)

        msg = FakeMessage("/auto_1688_status", user_id=42)
        await auto_1688_status_handler(msg)

        assert msg.answers[0][0] == (
            "Заявки с автоотправкой:\n"
            "\n"
            "Заявка #72\n"
            "Поставщик: SupplierX\n"
            "Товар 1688: 789\n"
            "Слежение: включено\n"
            "Автоотправка: на паузе\n"
            "Причина паузы: summary.status=ready_for_user_decision\n"
            "Статус переговоров: ответ получен, нужно решение"
        )

    asyncio.run(run())


def _retired_test_auto_1688_mode_defaults_disabled_and_rejects_other_user(tmp_path):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/auto_mode.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789",
                conditions="ask price and shipping",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            stored = await get_negotiation_task(task_id=task.task_id, session=session)
            other_user_result = await set_1688_auto_mode(
                task_id=task.task_id,
                telegram_user_id=99,
                enabled=True,
                session=session,
            )
            await session.commit()

        async with Session() as session:
            after_other_user = await get_negotiation_task(task_id=task.task_id, session=session)
            own_result = await set_1688_auto_mode(
                task_id=task.task_id,
                telegram_user_id=42,
                enabled=True,
                session=session,
            )
            own_enabled = bool(own_result and own_result.auto_1688_enabled)
            own_tasks = await list_auto_1688_tasks_for_user(telegram_user_id=42, session=session)
            other_tasks = await list_auto_1688_tasks_for_user(telegram_user_id=99, session=session)
            await set_1688_auto_mode(
                task_id=task.task_id,
                telegram_user_id=42,
                enabled=False,
                session=session,
            )
            after_disable = await list_auto_1688_tasks_for_user(telegram_user_id=42, session=session)
            await session.commit()

        assert stored is not None
        assert stored.auto_1688_enabled is False
        assert other_user_result is None
        assert after_other_user is not None
        assert after_other_user.auto_1688_enabled is False
        assert own_result is not None
        assert own_enabled is True
        assert [item.task_id for item in own_tasks] == [task.task_id]
        assert other_tasks == []
        assert after_disable == []
        await engine.dispose()

    asyncio.run(run())


def _retired_test_auto_1688_on_clears_pause_state_and_off_disables_auto_mode(tmp_path):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/auto_pause_clear.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789",
                conditions="ask price and shipping",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await set_1688_auto_mode(task_id=task.task_id, telegram_user_id=42, enabled=True, session=session)
            await set_1688_auto_pause(
                task_id=task.task_id,
                telegram_user_id=42,
                reason="summary.status=needs_manual_review",
                negotiation_status="needs_manual_review",
                session=session,
            )
            paused = await get_negotiation_task(task_id=task.task_id, session=session)
            paused_reason = paused.auto_1688_paused_reason if paused is not None else None
            paused_status = paused.last_negotiation_status if paused is not None else None

            reenabled = await set_1688_auto_mode(
                task_id=task.task_id,
                telegram_user_id=42,
                enabled=True,
                session=session,
            )
            reenabled_enabled = bool(reenabled and reenabled.auto_1688_enabled)
            reenabled_pause_reason = reenabled.auto_1688_paused_reason if reenabled is not None else None
            reenabled_status = reenabled.last_negotiation_status if reenabled is not None else None
            await set_1688_auto_pause(
                task_id=task.task_id,
                telegram_user_id=42,
                reason="summary.status=blocked_by_supplier",
                negotiation_status="blocked_by_supplier",
                session=session,
            )
            disabled = await set_1688_auto_mode(
                task_id=task.task_id,
                telegram_user_id=42,
                enabled=False,
                session=session,
            )
            await session.commit()

        assert paused is not None
        assert paused_reason == "summary.status=needs_manual_review"
        assert paused_status == "needs_manual_review"
        assert reenabled_enabled is True
        assert reenabled_pause_reason is None
        assert reenabled_status is None
        assert disabled is not None
        assert disabled.auto_1688_enabled is False
        assert disabled.auto_1688_paused_reason == "summary.status=blocked_by_supplier"
        assert disabled.last_negotiation_status == "blocked_by_supplier"
        await engine.dispose()

    asyncio.run(run())


def test_auto_1688_safety_allows_clarification_question_about_price_shipping_time():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Could you confirm the unit price, shipping cost, and shipping time?"
    )

    assert decision.safe is True
    assert decision.reason == "clarification question within allowed procurement details"


def test_auto_1688_safety_blocks_payment_order_confirmation():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Please send the invoice and confirm order. I will buy."
    )

    assert decision.safe is False
    assert decision.reason in {
        "reply mentions invoice",
        "reply confirms an order",
        "reply agrees to buy",
    }


def test_auto_1688_safety_blocks_address_personal_data():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Can you confirm shipping cost and send to this address: 123 Main St?"
    )

    assert decision.safe is False
    assert decision.reason == "reply contains address or personal data"


def test_auto_1688_safety_blocks_empty_reply():
    decision = Auto1688SafetyService().evaluate_suggested_reply("   ")

    assert decision.safe is False
    assert decision.reason == "suggested reply is empty"


def test_auto_1688_safety_blocks_repeated_previous_outgoing_message():
    previous = "Could you confirm the unit price and shipping cost?"

    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Could you confirm the unit price and shipping cost?",
        previous_outgoing_message=previous,
    )

    assert decision.safe is False
    assert decision.reason == "suggested reply repeats previous outgoing message"


def test_auto_1688_safety_blocks_direct_kazakhstan_shipping_after_overseas_refusal():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Could you confirm direct shipping cost to Kazakhstan?",
        supplier_reply_text="We do not ship directly abroad.",
        previous_outgoing_message="Could you confirm shipping cost to Kazakhstan?",
    )

    assert decision.safe is False
    assert decision.reason == "Suggested reply repeats rejected direct international shipping path."


def test_auto_1688_safety_allows_china_warehouse_after_overseas_refusal():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Could you confirm domestic delivery cost to our China warehouse or freight forwarder?",
        supplier_reply_text="We do not ship directly abroad.",
        previous_outgoing_message="Could you confirm shipping cost to Kazakhstan?",
    )

    assert decision.safe is True
    assert decision.reason == (
        "Safe clarification question. It asks about China domestic warehouse/freight-forwarder "
        "instead of rejected direct overseas shipping."
    )


def test_auto_1688_safety_blocks_generic_low_quality_reply():
    decision = Auto1688SafetyService().evaluate_suggested_reply(
        "Please advise?",
        supplier_reply_text="price is 12",
    )

    assert decision.safe is False
    assert decision.reason == "suggested reply is generic and not useful"


def test_pending_1688_reply_handler_fails_clearly_without_suggested_reply(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    async def run() -> None:
        async def fake_get_valid_pending(*, task_id: int, telegram_user_id: int):
            return _task(task_id=task_id), None

        monkeypatch.setattr(bot_module, "get_valid_pending_1688_reply_suggestion", fake_get_valid_pending)

        msg = FakeMessage("/pending_1688_reply 72", user_id=42)
        await pending_1688_reply_handler(msg)

        assert msg.answers
        text = msg.answers[0][0]
        assert "Заявка #72" in text
        assert "свежего черновика для отправки нет" in text
        assert "/reply" not in text
        assert "/check 72" in text
        assert "Браузер не открывался, ничего не отправлено." in text

    asyncio.run(run())


def test_send_1688_reply_sends_saved_unsent_suggestion_and_updates_context(tmp_path):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/send_pending_reply.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="approved saved draft",
                supplier_message_hash="supplier-hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "supplier-hash-1"}],
                session=session,
            )
            exact_outgoing_hash = hashlib.sha256(b"approved saved draft").hexdigest()
            diagnostic_outgoing_text = "conversation wrapper approved saved draft ui chrome"
            diagnostic_outgoing_hash = hashlib.sha256(
                diagnostic_outgoing_text.encode("utf-8")
            ).hexdigest()
            approval, send_dependencies = await _approved_send_dependencies(
                session=session,
                task_id=task.task_id,
                telegram_user_id=42,
            )

            sender = FakePendingReplySender(
                SimpleNamespace(
                    success=True,
                    message_sent=True,
                    supplier_chat_url=task.supplier_chat_url,
                    inserted_text="approved saved draft",
                    composer_text_after_insert="approved saved draft",
                    send_clicked=True,
                    send_verified_by="new_outgoing_contains_planned_message",
                    outgoing_message_text=diagnostic_outgoing_text,
                    outgoing_message_hash=diagnostic_outgoing_hash,
                    exact_outgoing_message_text="approved saved draft",
                    exact_outgoing_message_sha256=exact_outgoing_hash,
                    error=None,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def mark_sent(**kwargs: Any):
                return await mark_pending_1688_reply_sent(**kwargs, session=session)

            service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=sender,
                sent_marker=mark_sent,
                **send_dependencies,
            )

            outcome = await service.send_latest_pending_reply(
                task_id=task.task_id,
                telegram_user_id=42,
                approval_token=approval.approval_token,
                approval_revision=approval.draft_revision,
                approval_draft_hash=approval.draft_hash,
            )
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert sender.calls == [
            {
                "telegram_user_id": 42,
                "chat_url": task.supplier_chat_url,
                "message_text": "approved saved draft",
                "requested_offer_id": "789",
                "pending_reply_hash": outcome.pending_reply_hash,
                "close_browser_after_send": False,
            }
        ]
        assert outcome.final_result == "sent"
        assert outcome.sent is True
        assert outcome.message == "approved saved draft"
        assert outcome.outgoing_message_hash == exact_outgoing_hash
        assert outcome.outgoing_message_text == "approved saved draft"
        assert outcome.send_verified_by == "new_outgoing_contains_planned_message"
        assert pending is not None
        assert pending["sent"] is True
        assert pending["outgoing_message_hash"] == exact_outgoing_hash
        assert pending["outgoing_message_text"] == "approved saved draft"
        assert task.sent_message_zh == "approved saved draft"
        assert task.last_check_result_json["last_seen_supplier_message_hash"] == "supplier-hash-1"
        assert task.last_check_result_json["waiting_for_supplier_reply_after_outgoing_hash"] == exact_outgoing_hash
        pending_text = format_pending_1688_reply_result(task_id=task.task_id, task=task, pending=pending)
        assert "свежего черновика для отправки нет" in pending_text
        assert "approved saved draft" not in pending_text
        assert "/send_1688_reply" not in pending_text
        telegram_text = format_send_1688_reply_result(outcome)
        assert "Заявка #1" in telegram_text
        assert "сообщение отправлено поставщику" in telegram_text
        assert "Поставщик: SupplierX" in telegram_text
        assert "Товар 1688: 789" in telegram_text
        assert "Отправленный текст:\napproved saved draft" in telegram_text
        assert "Отправлено после вашего подтверждения." in telegram_text
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("exact_outgoing_text", "reported_exact_hash", "send_verified_by"),
    [
        ("", "", "new_outgoing_contains_planned_message"),
        (
            "different outgoing message",
            hashlib.sha256(b"different outgoing message").hexdigest(),
            "new_outgoing_contains_planned_message",
        ),
        ("approved saved draft", "inconsistent-exact-hash", "new_outgoing_contains_planned_message"),
        (
            "approved saved draft",
            hashlib.sha256(b"approved saved draft").hexdigest(),
            "unexpected_verification_method",
        ),
    ],
)
def test_send_1688_reply_requires_exact_outgoing_proof_and_holds_reconciliation_claim(
    tmp_path,
    exact_outgoing_text: str,
    reported_exact_hash: str,
    send_verified_by: str,
):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/exact_proof.db")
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
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="approved saved draft",
                supplier_message_hash="supplier-hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "supplier-hash-1"}],
                session=session,
            )
            approval, send_dependencies = await _approved_send_dependencies(
                session=session,
                task_id=task.task_id,
                telegram_user_id=42,
            )
            diagnostic_container_text = "history container approved saved draft ui chrome"
            sender = FakePendingReplySender(
                SimpleNamespace(
                    success=True,
                    message_sent=True,
                    supplier_chat_url=task.supplier_chat_url,
                    send_clicked=True,
                    send_verified_by=send_verified_by,
                    outgoing_message_text=diagnostic_container_text,
                    outgoing_message_hash=hashlib.sha256(
                        diagnostic_container_text.encode("utf-8")
                    ).hexdigest(),
                    exact_outgoing_message_text=exact_outgoing_text,
                    exact_outgoing_message_sha256=reported_exact_hash,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=sender,
                **send_dependencies,
            )
            outcome = await service.send_latest_pending_reply(
                task_id=task.task_id,
                telegram_user_id=42,
                approval_token=approval.approval_token,
                approval_revision=approval.draft_revision,
                approval_draft_hash=approval.draft_hash,
            )
            await session.refresh(task)

            assert outcome.final_result == "send_reconciliation_required"
            assert outcome.error == "outgoing_text_mismatch"
            assert task.pending_draft_sent_at is None
            assert task.pending_send_claim_token
            assert task.pending_send_claim_status == "reconciliation_required"
            session.expunge(task)
            retry_claim = await claim_approved_pending_1688_send(
                task_id=task.task_id,
                telegram_user_id=42,
                draft_revision=approval.draft_revision,
                draft_hash=approval.draft_hash,
                approval_token=approval.approval_token,
                session=session,
            )
            assert retry_claim is None
            assert len(sender.calls) == 1

        await engine.dispose()

    asyncio.run(run())


def test_send_1688_reply_fails_clearly_if_no_saved_suggestion_exists():
    class ExplodingSender:
        async def send_message(self, **kwargs: Any) -> None:
            raise AssertionError("send must not be called without pending reply")

    async def run() -> None:
        async def load_pending(*, task_id: int, telegram_user_id: int):
            return _task(task_id=task_id), None

        service = Send1688ReplyService(pending_loader=load_pending, sender=ExplodingSender())
        outcome = await service.send_latest_pending_reply(task_id=72, telegram_user_id=42)
        text = format_send_1688_reply_result(outcome)

        assert outcome.final_result == "no_pending_reply"
        assert "заявке #72" in text
        assert "свежего черновика" in text
        assert "Собери черновик: /check 72" in text
        assert "Пока ничего не отправлено" in text

    asyncio.run(run())


def test_send_1688_reply_fails_clearly_if_suggestion_is_already_sent():
    class ExplodingSender:
        async def send_message(self, **kwargs: Any) -> None:
            raise AssertionError("send must not be called for already sent pending reply")

    async def run() -> None:
        async def load_pending(*, task_id: int, telegram_user_id: int):
            return _task(task_id=task_id), {
                "task_id": task_id,
                "suggested_reply_text": "approved saved draft",
                "supplier_message_hash": "supplier-hash-1",
                "sent": True,
                "sent_at": "2026-06-19T08:10:00+00:00",
                "outgoing_message_hash": "outgoing-hash-1",
                "outgoing_message_text": "approved saved draft",
            }

        service = Send1688ReplyService(pending_loader=load_pending, sender=ExplodingSender())
        outcome = await service.send_latest_pending_reply(task_id=72, telegram_user_id=42)
        text = format_send_1688_reply_result(outcome)

        assert outcome.final_result == "already_sent"
        assert outcome.sent_at == "2026-06-19T08:10:00+00:00"
        assert "Этот текст по заявке #72 уже отправлен" in text
        assert "повтор не делал" in text
        assert "Пока ничего нового не отправлено." in text

    asyncio.run(run())


def test_send_1688_reply_fails_clearly_if_suggestion_is_empty():
    class ExplodingSender:
        async def send_message(self, **kwargs: Any) -> None:
            raise AssertionError("send must not be called for empty pending reply")

    async def run() -> None:
        async def load_pending(*, task_id: int, telegram_user_id: int):
            return _task(task_id=task_id), {
                "task_id": task_id,
                "suggested_reply_text": "",
                "supplier_message_hash": "supplier-hash-1",
                "sent": False,
            }

        service = Send1688ReplyService(pending_loader=load_pending, sender=ExplodingSender())
        outcome = await service.send_latest_pending_reply(task_id=72, telegram_user_id=42)
        text = format_send_1688_reply_result(outcome)

        assert outcome.final_result == "empty_pending_reply"
        assert "сохранился пустым" in text
        assert "сохранился пустым" in text
        assert "Собери черновик заново: /check 72" in text

    asyncio.run(run())


@pytest.mark.parametrize(
    ("browser_error", "expected_result"),
    [
        ("browser_profile_busy", "browser_profile_busy"),
        ("login_required", "login_required"),
        ("chat_open_failed", "chat_open_failed"),
        ("input_not_found", "input_not_found"),
        ("chat_not_ready", "chat_not_loaded_retry_later"),
        ("send_failed", "send_failed"),
        ("send_verify_timeout", "send_reconciliation_required"),
    ],
)
def test_send_1688_reply_browser_errors_do_not_mark_pending_sent(
    tmp_path,
    browser_error: str,
    expected_result: str,
):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{browser_error}.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="first contact",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="approved saved draft",
                supplier_message_hash="supplier-hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "supplier-hash-1"}],
                session=session,
            )
            approval, send_dependencies = await _approved_send_dependencies(
                session=session,
                task_id=task.task_id,
                telegram_user_id=42,
            )

            sender = FakePendingReplySender(
                SimpleNamespace(
                    success=False,
                    message_sent=False,
                    error=browser_error,
                    final_result=browser_error,
                    needs_auth=browser_error == "login_required",
                    browser_profile_busy=browser_error == "browser_profile_busy",
                    inserted_text="approved saved draft" if browser_error in {"send_failed", "send_verify_timeout"} else "",
                    composer_text_after_insert=(
                        "approved saved draft" if browser_error in {"send_failed", "send_verify_timeout"} else ""
                    ),
                    send_clicked=browser_error == "send_verify_timeout",
                    send_verified_by="none",
                    supplier_chat_url=task.supplier_chat_url,
                )
            )

            async def load_pending(*, task_id: int, telegram_user_id: int):
                return await get_pending_1688_reply_suggestion(
                    task_id=task_id,
                    telegram_user_id=telegram_user_id,
                    session=session,
                )

            async def mark_sent(**kwargs: Any):
                return await mark_pending_1688_reply_sent(**kwargs, session=session)

            service = Send1688ReplyService(
                pending_loader=load_pending,
                sender=sender,
                sent_marker=mark_sent,
                **send_dependencies,
            )
            outcome = await service.send_latest_pending_reply(
                task_id=task.task_id,
                telegram_user_id=42,
                approval_token=approval.approval_token,
                approval_revision=approval.draft_revision,
                approval_draft_hash=approval.draft_hash,
            )
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert outcome.final_result == expected_result
        assert pending is not None
        assert pending["sent"] is False
        assert "outgoing_message_hash" not in pending
        assert sender.calls[0]["message_text"] == "approved saved draft"
        if expected_result == "chat_not_loaded_retry_later":
            text = format_send_1688_reply_result(outcome)
            assert "Status: chat_not_loaded_retry_later" in text
            assert "переписка ещё не догрузилась" in text
            assert "попробуйте ещё раз через минуту" in text
        await engine.dispose()

    asyncio.run(run())


def test_send_1688_reply_handler_uses_saved_reply_without_generation_or_force(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class ExplodingCheckService:
        async def check_reply(self, **kwargs: Any) -> None:
            raise AssertionError("/send_1688_reply must not call /check_1688_reply")

    class ExplodingReplyService:
        async def generate_draft(self, **kwargs: Any) -> None:
            raise AssertionError("/send_1688_reply must not generate an AI reply")

    class FakeSendService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
            self.calls.append(kwargs)
            return Send1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="sent",
                task=_task(task_id=kwargs["task_id"]),
                sent=True,
                message="approved saved draft",
                pending_reply_text="approved saved draft",
                pending_reply_hash="pending-hash-1",
                inserted_text="approved saved draft",
                composer_text_after_insert="approved saved draft",
                send_clicked=True,
                send_verified_by="new_outgoing_contains_planned_message",
                outgoing_message_hash="outgoing-hash-1",
                outgoing_message_text="approved saved draft",
            )

    class FakeOwnerLog:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            self.events.append(kwargs)

    async def run() -> None:
        send_service = FakeSendService()
        owner_log = FakeOwnerLog()
        monkeypatch.setattr(bot_module, "send_1688_reply_service", send_service)
        monkeypatch.setattr(bot_module, "check_1688_reply_service", ExplodingCheckService())
        monkeypatch.setattr(bot_module, "negotiation_reply_service", ExplodingReplyService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        _patch_handler_approval(monkeypatch, bot_module)

        msg = FakeMessage("/send_1688_reply 72", user_id=42)
        await send_1688_reply_handler(msg)

        assert send_service.calls == [
            {
                "task_id": 72,
                "telegram_user_id": 42,
                "approval_token": "test-approval-token",
                "approval_revision": 3,
                "approval_draft_hash": "test-draft-hash",
            }
        ]
        assert "force_reanalyze" not in send_service.calls[0]
        assert msg.answers
        text = msg.answers[0][0]
        assert "Заявка #72" in text
        assert "Отправлено поставщику" in text
        assert "💬 Сообщение (кит.):\napproved saved draft" in text
        assert owner_log.events[-1]["metadata"]["send_clicked"] is True
        assert owner_log.events[-1]["metadata"]["send_verified_by"] == "new_outgoing_contains_planned_message"
        assert owner_log.events[-1]["metadata"]["final_result"] == "sent"
        assert "pending_reply_hash" not in owner_log.events[-1]["metadata"]
        assert "outgoing_message_hash" not in owner_log.events[-1]["metadata"]

    asyncio.run(run())


def test_send_1688_reply_handler_does_not_call_service_when_chrome_guard_is_busy(monkeypatch, caplog):
    import app.bot.negotiation_1688 as bot_module

    class FakeSendService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_latest_pending_reply(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.heavy_job_guard")
        guard = ChromeHeavyJobGuard()
        send_service = FakeSendService()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "send_1688_reply_service", send_service)
        held_lease = await guard.try_acquire(
            chrome_job_type="test_existing_1688_job",
            task_id=99,
            user_id=7,
        )
        assert held_lease is not None

        try:
            msg = FakeMessage("/send_1688_reply 72", user_id=42)
            await bot_module.send_1688_reply_handler(msg)

            assert send_service.calls == []
            assert msg.answers == [("Сейчас уже выполняется другая операция 1688. Попробуйте чуть позже.", {})]
            assert bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked() is False
            assert (
                "heavy_job_chrome_busy chrome_job_type=manual_send_1688_reply task_id=72 user_id=42"
                in caplog.text
            )
        finally:
            held_lease.release()

    asyncio.run(run())


def test_send_1688_reply_handler_releases_chrome_guard_after_success(monkeypatch, caplog):
    import app.bot.negotiation_1688 as bot_module

    class FakeSendService:
        async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
            return Send1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="sent",
                task=_task(task_id=kwargs["task_id"]),
                sent=True,
                message="approved saved draft",
            )

    class FakeOwnerLog:
        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            return None

    async def run() -> None:
        caplog.set_level(logging.INFO, logger="app.services.heavy_job_guard")
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "send_1688_reply_service", FakeSendService())
        monkeypatch.setattr(bot_module, "local_owner_log_service", FakeOwnerLog())
        _patch_handler_approval(monkeypatch, bot_module)

        await bot_module.send_1688_reply_handler(FakeMessage("/send_1688_reply 72", user_id=42))

        next_lease = await guard.try_acquire(chrome_job_type="test_next_1688_job")
        assert next_lease is not None
        next_lease.release()
        assert "heavy_job_chrome_acquired chrome_job_type=manual_send_1688_reply task_id=72 user_id=42" in caplog.text
        assert "heavy_job_chrome_released chrome_job_type=manual_send_1688_reply task_id=72 user_id=42" in caplog.text

    asyncio.run(run())


def test_send_1688_reply_handler_releases_chrome_guard_after_error(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FailingSendService:
        async def send_latest_pending_reply(self, **kwargs: Any) -> None:
            raise RuntimeError("manual send failed")

    async def run() -> None:
        guard = ChromeHeavyJobGuard()
        monkeypatch.setattr(bot_module, "chrome_heavy_job_guard", guard)
        monkeypatch.setattr(bot_module, "send_1688_reply_service", FailingSendService())
        _patch_handler_approval(monkeypatch, bot_module)

        with pytest.raises(RuntimeError, match="manual send failed"):
            await bot_module.send_1688_reply_handler(FakeMessage("/send_1688_reply 72", user_id=42))

        assert bot_module._NEGOTIATE_1688_BROWSER_LOCK.locked() is False
        next_lease = await guard.try_acquire(chrome_job_type="test_next_1688_job")
        assert next_lease is not None
        next_lease.release()

    asyncio.run(run())


def test_send_1688_reply_handler_allows_manual_send_while_auto_paused(monkeypatch):
    import app.bot.negotiation_1688 as bot_module

    class FakeSendService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_latest_pending_reply(self, **kwargs: Any) -> Send1688ReplyOutcome:
            self.calls.append(kwargs)
            return Send1688ReplyOutcome(
                task_id=kwargs["task_id"],
                final_result="sent",
                task=_task(
                    task_id=kwargs["task_id"],
                    auto_1688_enabled=True,
                    auto_1688_paused_reason="summary.status=ready_for_user_decision",
                    last_negotiation_status="ready_for_user_decision",
                ),
                sent=True,
                message="manual approved draft",
                pending_reply_text="manual approved draft",
                pending_reply_hash="pending-hash-paused",
                inserted_text="manual approved draft",
                composer_text_after_insert="manual approved draft",
                send_clicked=True,
                send_verified_by="new_outgoing_contains_planned_message",
                outgoing_message_hash="outgoing-hash-paused",
                outgoing_message_text="manual approved draft",
            )

    class FakeOwnerLog:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        async def log_audit_from_message(self, message: Any, **kwargs: Any) -> None:
            self.events.append(kwargs)

    async def run() -> None:
        send_service = FakeSendService()
        owner_log = FakeOwnerLog()
        monkeypatch.setattr(bot_module, "send_1688_reply_service", send_service)
        monkeypatch.setattr(bot_module, "local_owner_log_service", owner_log)
        _patch_handler_approval(monkeypatch, bot_module)

        msg = FakeMessage("/send_1688_reply 72", user_id=42)
        await send_1688_reply_handler(msg)

        assert send_service.calls == [
            {
                "task_id": 72,
                "telegram_user_id": 42,
                "approval_token": "test-approval-token",
                "approval_revision": 3,
                "approval_draft_hash": "test-draft-hash",
            }
        ]
        assert msg.answers
        text = msg.answers[0][0]
        assert "Заявка #72" in text
        assert "Отправлено поставщику" in text
        assert "💬 Сообщение (кит.):\nmanual approved draft" in text
        assert owner_log.events[-1]["safe_guard_result"] == "human_approved_send"

    asyncio.run(run())


def test_check_1688_reply_force_updates_latest_unsent_suggested_reply(tmp_path):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/pending_reply.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        checked_at = datetime(2026, 6, 19, 8, 0, tzinfo=timezone.utc)
        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            first = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="first draft",
                supplier_message_hash="hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "hash-1"}],
                created_at=checked_at,
                session=session,
            )
            second = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="updated draft",
                supplier_message_hash="hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "hash-1"}],
                created_at=datetime(2026, 6, 19, 8, 5, tzinfo=timezone.utc),
                session=session,
            )
            _, pending = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert first is not None
        assert second is not None
        assert pending is not None
        assert pending["suggested_reply_text"] == "updated draft"
        assert pending["supplier_message_hash"] == "hash-1"
        assert pending["context_hash"] == "hash-1"
        assert pending["supplier_messages"][0]["message_hash"] == "hash-1"
        assert pending["sent"] is False
        assert pending["created_at"] == second["created_at"]
        assert pending["updated_at"] == second["updated_at"]
        assert second["draft_revision"] == first["draft_revision"] + 1
        assert second["draft_hash"] != first["draft_hash"]
        await engine.dispose()

    asyncio.run(run())


def test_sent_suggested_reply_is_not_overwritten_by_same_supplier_context(tmp_path):
    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/sent_pending_reply.db")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with Session() as session:
            task = await create_negotiation_task(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/789.html",
                supplier_url="https://detail.1688.com/offer/789.html",
                supplier_chat_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=789&touid=SupplierX",
                conditions="ask shipping",
                sent_message_zh="hello",
                status=NegotiationTaskStatus.SENT,
                session=session,
            )
            first = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="sent draft",
                supplier_message_hash="hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "hash-1"}],
                session=session,
            )
            assert first is not None
            task.pending_suggested_reply_json = {**first, "sent": True, "sent_at": "2026-06-19T08:10:00+00:00"}

            same_context = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="should not replace",
                supplier_message_hash="hash-1",
                supplier_reply_text="supplier reply",
                supplier_messages=[{"text": "supplier reply", "message_hash": "hash-1"}],
                session=session,
            )
            _, pending_same = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            new_context = await save_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                suggested_reply_text="new context draft",
                supplier_message_hash="hash-2",
                supplier_reply_text="new supplier reply",
                supplier_messages=[{"text": "new supplier reply", "message_hash": "hash-2"}],
                session=session,
            )
            _, pending_new = await get_pending_1688_reply_suggestion(
                task_id=task.task_id,
                telegram_user_id=42,
                session=session,
            )
            await session.commit()

        assert same_context is not None
        assert pending_same is not None
        assert same_context["suggested_reply_text"] == "sent draft"
        assert same_context["sent"] is True
        assert pending_same["suggested_reply_text"] == "sent draft"
        assert pending_same["sent"] is True
        assert new_context is not None
        assert pending_new is not None
        assert pending_new["suggested_reply_text"] == "new context draft"
        assert pending_new["supplier_message_hash"] == "hash-2"
        assert pending_new["sent"] is False
        await engine.dispose()

    asyncio.run(run())


def test_check_1688_reply_task_not_found(monkeypatch):
    async def run() -> None:
        async def fake_get(*, task_id: int):
            return None

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser()
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.check_reply(task_id=404, telegram_user_id=42)

        assert outcome.final_result == "task_not_found"
        assert browser.read_calls == []
        assert audit_payloads[-1]["final_result"] == "task_not_found"

    asyncio.run(run())


def test_check_1688_reply_missing_supplier_chat_url(monkeypatch):
    async def run() -> None:
        async def fake_get(*, task_id: int):
            return _task(supplier_chat_url=None)

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser()
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "supplier_chat_url_missing"
        assert browser.read_calls == []
        assert text == (
            "⚠️ Не получилось: У этой заявки ещё нет чата с поставщиком.\n"
            "\n"
            "Сначала отправь первое сообщение: /send_1688_initial <id>\n"
            "\n"
            "Детали: заявка #45 · причина: supplier_chat_url_missing"
        )
        assert audit_payloads[-1]["supplier_chat_url"] is None
        assert audit_payloads[-1]["supplier_chat_url_raw_for_navigation"] is None
        assert audit_payloads[-1]["current_url_raw_host"] is None
        assert audit_payloads[-1]["current_url_raw_path"] is None
        assert audit_payloads[-1]["final_result"] == "supplier_chat_url_missing"
        assert audit_payloads[-1]["navigation_started"] is False
        assert audit_payloads[-1]["raw_url_loaded"] is False
        assert audit_payloads[-1]["browser_started"] is False
        assert audit_payloads[-1]["no_message_sent"] is True

    asyncio.run(run())


def test_check_1688_reply_product_supplier_chat_url_is_rejected_before_browser(monkeypatch):
    async def run() -> None:
        product_url = "https://detail.1688.com/offer/624940568962.html"

        async def fake_get(*, task_id: int):
            return _task(task_id=55, product_url=product_url, supplier_url=product_url, supplier_chat_url=product_url)

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser()
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.check_reply(task_id=55, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "supplier_chat_url_invalid"
        assert outcome.error == "product_url"
        assert browser.read_calls == []
        assert text == (
            "⚠️ Не получилось: Ссылка на чат с поставщиком не работает.\n"
            "\n"
            "Запусти восстановление ссылки: /repair_1688_chat_url <id>\n"
            "\n"
            "Детали: заявка #55 · причина: supplier_chat_url_invalid"
        )
        assert audit_payloads[-1]["supplier_chat_url"] == product_url
        assert audit_payloads[-1]["supplier_chat_url_raw_for_navigation"] == product_url
        assert audit_payloads[-1]["current_url_raw_host"] == "detail.1688.com"
        assert audit_payloads[-1]["current_url_raw_path"] == "/offer/624940568962.html"
        assert audit_payloads[-1]["final_result"] == "supplier_chat_url_invalid"
        assert audit_payloads[-1]["reason"] == "product_url"
        assert audit_payloads[-1]["navigation_started"] is False
        assert audit_payloads[-1]["raw_url_loaded"] is False
        assert audit_payloads[-1]["browser_started"] is False
        assert audit_payloads[-1]["no_message_sent"] is True

    asyncio.run(run())


def test_check_1688_reply_profile_busy_maps_exact_result_and_audit(monkeypatch):
    async def run() -> None:
        task = _task()
        read_result = BrowserChatReadResult(
            success=False,
            messages=[],
            latest_supplier_messages=[],
            browser_started=False,
            chat_opened=False,
            supplier_chat_url=task.supplier_chat_url,
            error="browser_profile_busy",
            manual_required=True,
            user_data_dir="browser_profiles\\client_42",
            profile_dir_lock_files=("browser_profiles\\client_42\\lockfile",),
            matching_profile_process_count=1,
            browser_profile_busy=True,
        )

        async def fake_get(*, task_id: int):
            return task

        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser(read_result)
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(browser_controller=browser, audit_writer=audit_payloads.append)

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "browser_profile_busy"
        assert outcome.error == "browser_profile_busy"
        assert outcome.user_data_dir == "browser_profiles\\client_42"
        assert outcome.profile_dir_lock_files == ("browser_profiles\\client_42\\lockfile",)
        assert outcome.matching_profile_process_count == 1
        assert outcome.browser_profile_busy is True
        assert text == (
            "⚠️ Не получилось: Браузер сейчас занят другой задачей.\n"
            "\n"
            "Подожди минуту и повтори.\n"
            "\n"
            "Детали: заявка #45 · причина: browser_profile_busy"
        )
        assert len(browser.read_calls) == 1
        assert audit_payloads[-1]["final_result"] == "browser_profile_busy"
        assert audit_payloads[-1]["reason"] == "profile_already_open"
        assert audit_payloads[-1]["no_message_sent"] is True
        assert audit_payloads[-1]["browser_started"] is False
        assert audit_payloads[-1]["user_data_dir"] == "browser_profiles\\client_42"
        assert audit_payloads[-1]["profile_dir_lock_files"] == ["browser_profiles\\client_42\\lockfile"]
        assert audit_payloads[-1]["matching_profile_process_count"] == 1
        assert audit_payloads[-1]["browser_profile_busy"] is True

    asyncio.run(run())


def test_check_1688_reply_uses_raw_supplier_chat_url_for_navigation(monkeypatch):
    async def run() -> None:
        raw_chat_url = (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
            "?sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%2C%22offerId%22%3A%22624940568962%22%7D"
        )
        task = _task(
            product_url="https://detail.1688.com/offer/624940568962.html",
            supplier_url="https://detail.1688.com/offer/624940568962.html",
            supplier_chat_url=raw_chat_url,
        )
        browser = FakeReadOnlyBrowser(
            _chat_read_result(
                messages=[],
                latest=[],
                current_url=raw_chat_url,
                raw_url_loaded=True,
                navigation_started=True,
                strict_chat_url_valid=True,
                chat_iframe_found=True,
                open_wait_duration_ms=1200,
            )
        )
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=browser,
            check_context_saver=_fake_save_check_context,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=57, telegram_user_id=42)

        assert outcome.final_result == "no_new_reply"
        assert browser.read_calls[0]["chat_url"] == raw_chat_url
        assert "REDACTED" not in browser.read_calls[0]["chat_url"]
        assert audit_payloads[-1]["supplier_chat_url_raw_for_navigation"] == raw_chat_url
        assert audit_payloads[-1]["current_url_raw_for_validation"] == raw_chat_url
        assert audit_payloads[-1]["raw_url_loaded"] is True
        assert audit_payloads[-1]["navigation_started"] is True
        assert audit_payloads[-1]["browser_started"] is True
        assert audit_payloads[-1]["no_message_sent"] is True
        assert audit_payloads[-1]["strict_chat_url_valid"] is True
        assert audit_payloads[-1]["chat_iframe_found"] is True
        assert audit_payloads[-1]["open_wait_duration_ms"] == 1200

    asyncio.run(run())


def test_check_1688_reply_valid_shell_without_contact_is_chat_not_loaded(monkeypatch):
    async def run() -> None:
        task = _task()
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            raw_url_loaded=True,
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            no_contact_visible=True,
            reconnect_visible=True,
            conversation_present=False,
            current_contact_selected=False,
            active_contact_text="",
            chat_history_loaded=False,
            central_message_area_found=False,
            final_readiness_reason="no_contact_visible",
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "chat_not_loaded"
        assert "Чат не открылся с первого раза." in text
        assert "Попробуй ещё раз через пару минут." in text
        assert "причина: chat_not_loaded" in text
        assert audit_payloads[-1]["final_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["read_only_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["strict_chat_url_valid"] is True
        assert audit_payloads[-1]["chat_iframe_found"] is True
        assert audit_payloads[-1]["no_contact_visible"] is True
        assert audit_payloads[-1]["conversation_present"] is False
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["central_message_area_found"] is False
        assert audit_payloads[-1]["chat_history_loaded"] is False
        assert audit_payloads[-1]["final_readiness_reason"] == "reconnect_visible"
        assert audit_payloads[-1]["read_only_loaded_by_central_history"] is False
        assert audit_payloads[-1]["read_only_loaded_override_no_contact"] is False
        assert saved_payloads == []

    asyncio.run(run())


def test_check_1688_reply_current_contact_not_selected_is_chat_not_loaded_without_saving_context(monkeypatch):
    async def run() -> None:
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": "previous-hash"})
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            no_contact_visible=False,
            conversation_present=True,
            current_contact_selected=False,
            active_contact_text="",
            chat_history_loaded=True,
            central_message_area_found=True,
            final_readiness_reason="ready",
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "chat_not_loaded"
        assert outcome.error == "current_contact_not_selected"
        assert "переписка ещё не догрузилась" in text
        assert "Status: no_new_reply" not in text
        assert saved_payloads == []
        assert audit_payloads[-1]["final_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["read_only_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["final_readiness_reason"] == "current_contact_not_selected"
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["read_only_loaded_by_central_history"] is True
        assert audit_payloads[-1]["read_only_loaded_override_no_contact"] is False

    asyncio.run(run())


def test_check_1688_reply_rejects_invalid_reply_candidate_without_selected_contact(monkeypatch):
    async def run() -> None:
        invalid_no_contact_text = "\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba"
        invalid_candidate = _chat_message(invalid_no_contact_text)
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": "previous-hash"})
        read_result = _chat_read_result(
            messages=[invalid_candidate],
            latest=[invalid_candidate],
            no_contact_visible=True,
            loading_chat_visible=True,
            reconnect_visible=True,
            conversation_present=False,
            current_contact_selected=False,
            active_contact_text="",
            final_readiness_reason="reconnect_visible",
        )
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation()
        saved_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "chat_not_loaded"
        assert outcome.error == "current_contact_not_selected"
        assert outcome.original_text is None
        assert "переписка ещё не догрузилась" in text
        assert "попробуйте ещё раз через минуту" in text
        assert "Supplier replied" not in text
        assert analyzer.calls == []
        assert translation.calls == []
        assert saved_payloads == []
        assert pending_payloads == []
        assert audit_payloads[-1]["incoming_candidates_count"] == 1
        assert audit_payloads[-1]["newest_incoming_text"] == invalid_no_contact_text
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["no_contact_visible"] is True
        assert audit_payloads[-1]["final_readiness_reason"] == "current_contact_not_selected"
        assert audit_payloads[-1]["reason"] == "current_contact_not_selected"
        assert audit_payloads[-1]["final_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["suggested_reply_status"] == "not_run"
        assert audit_payloads[-1]["suggested_reply_saved"] is False

    asyncio.run(run())


def test_check_1688_reply_rejects_reply_candidate_when_no_contact_is_visible(monkeypatch):
    async def run() -> None:
        invalid_candidate = _chat_message("\u60a8\u5c1a\u672a\u9009\u62e9\u8054\u7cfb\u4eba")
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": "previous-hash"})
        read_result = _chat_read_result(
            messages=[invalid_candidate],
            latest=[invalid_candidate],
            no_contact_visible=True,
            conversation_present=True,
            current_contact_selected=True,
            active_contact_text="current supplier",
            final_readiness_reason="ready",
        )
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation()
        saved_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_not_loaded"
        assert outcome.error == "no_contact_visible"
        assert analyzer.calls == []
        assert translation.calls == []
        assert saved_payloads == []
        assert pending_payloads == []

    asyncio.run(run())


def test_check_1688_reply_loading_chat_visible_is_chat_not_loaded(monkeypatch):
    async def run() -> None:
        task = _task()
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            loading_chat_visible=True,
            conversation_present=True,
            current_contact_selected=True,
            chat_history_loaded=False,
            central_message_area_found=True,
            final_readiness_reason="loading_chat_visible",
        )
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_not_loaded"
        assert audit_payloads[-1]["loading_chat_visible"] is True
        assert audit_payloads[-1]["final_readiness_reason"] == "loading_chat_visible"
        assert audit_payloads[-1]["final_result"] == "chat_not_loaded"

    asyncio.run(run())


def test_check_1688_reply_reconnect_without_conversation_is_chat_not_loaded(monkeypatch):
    async def run() -> None:
        task = _task()
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            reconnect_visible=True,
            conversation_present=False,
            current_contact_selected=False,
            active_contact_text="",
            chat_history_loaded=False,
            central_message_area_found=False,
            final_readiness_reason="reconnect_visible",
        )
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_not_loaded"
        assert audit_payloads[-1]["reconnect_visible"] is True
        assert audit_payloads[-1]["conversation_present"] is False
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["final_readiness_reason"] == "reconnect_visible"

    asyncio.run(run())


def test_check_1688_reply_loaded_conversation_with_stale_no_contact_is_chat_not_loaded(monkeypatch):
    async def run() -> None:
        task = _task()
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            no_contact_visible=True,
            conversation_present=True,
            current_contact_selected=False,
            active_contact_text="SupplierA",
            chat_history_loaded=True,
            central_message_area_found=True,
            final_readiness_reason="ready",
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_not_loaded"
        assert outcome.error == "current_contact_not_selected"
        text = format_check_1688_reply_result(outcome)
        assert "переписка ещё не догрузилась" in text
        assert "Status: no_new_reply" not in text
        assert saved_payloads == []
        assert audit_payloads[-1]["no_contact_visible"] is True
        assert audit_payloads[-1]["conversation_present"] is True
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["central_message_area_found"] is True
        assert audit_payloads[-1]["chat_history_loaded"] is True
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["final_readiness_reason"] == "current_contact_not_selected"
        assert audit_payloads[-1]["final_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["read_only_result"] == "chat_not_loaded"
        assert audit_payloads[-1]["read_only_loaded_by_central_history"] is True
        # Central history was visible, but no real conversation message
        # overrode the missing selected-contact safety signal.
        assert audit_payloads[-1]["read_only_loaded_override_no_contact"] is False

    asyncio.run(run())


def test_check_1688_reply_real_supplier_message_overrides_stale_no_contact(monkeypatch):
    async def run() -> None:
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": "previous-hash"})
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        supplier_reply = _chat_message("\u041e\u043a\u043e\u043b\u043e 300 \u0433 \u0437\u0430 \u0448\u0442\u0443\u043a\u0443.")
        read_result = _chat_read_result(
            messages=[outgoing, supplier_reply],
            latest=[supplier_reply],
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
            no_contact_visible=True,
            conversation_present=True,
            current_contact_selected=False,
            active_contact_text="SupplierA",
            chat_history_loaded=True,
            central_message_area_found=True,
            final_readiness_reason="ready",
        )
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation()
        saved_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "reply_found"
        assert outcome.error is None
        assert outcome.original_text == supplier_reply.text
        assert len(analyzer.calls) == 1
        assert translation.calls == [supplier_reply.text]
        assert saved_payloads[-1]["check_result"]["final_result"] == "reply_found"
        assert pending_payloads[-1]["supplier_reply_text"] == supplier_reply.text
        assert audit_payloads[-1]["no_contact_visible"] is True
        assert audit_payloads[-1]["current_contact_selected"] is False
        assert audit_payloads[-1]["final_readiness_reason"] == "ready"
        assert audit_payloads[-1]["final_result"] == "reply_found"

    asyncio.run(run())


def test_check_1688_reply_chat_open_failed(monkeypatch):
    async def run() -> None:
        async def fake_get(*, task_id: int):
            return _task()

        read_result = _chat_read_result(
            messages=[],
            latest=[],
            success=False,
            chat_opened=False,
            error="chat_open_timeout",
            manual_required=True,
        )
        audit_payloads: list[dict[str, Any]] = []
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_open_failed"
        assert outcome.error == "chat_open_timeout"
        assert audit_payloads[-1]["final_result"] == "chat_open_failed"

    asyncio.run(run())


def test_check_1688_reply_rejects_non_air_current_url(monkeypatch):
    async def run() -> None:
        async def fake_get(*, task_id: int):
            return _task()

        supplier_reply = _chat_message("\u53ef\u4ee5")
        read_result = _chat_read_result(
            messages=[supplier_reply],
            latest=[supplier_reply],
            current_url="https://detail.1688.com/offer/789.html",
        )
        audit_payloads: list[dict[str, Any]] = []
        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_open_failed"
        assert outcome.strict_chat_url_valid is False
        assert audit_payloads[-1]["strict_chat_url_valid"] is False

    asyncio.run(run())


def test_check_1688_reply_no_new_supplier_reply(monkeypatch):
    async def run() -> None:
        supplier_reply = _chat_message("\u53ef\u4ee5")
        previous_hash = check_reply_module._message_hash(supplier_reply.text)
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": previous_hash})
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply])
            ),
            translation_service=FailingTranslation(),
            analyzer=FailingReplyAnalyzer(),
            check_context_saver=fake_save,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "no_new_reply"
        assert outcome.newest_incoming_hash == previous_hash
        assert "переговоры только начинаются" in text
        assert "/send_1688_reply" not in text
        assert saved_payloads
        assert saved_payloads[-1]["check_result"]["last_seen_supplier_message_hash"] == previous_hash
        assert saved_payloads[-1]["check_result"]["last_reply_check_at"]

    asyncio.run(run())


def test_check_1688_reply_force_reanalyzes_already_processed_supplier_reply(monkeypatch):
    async def run() -> None:
        supplier_reply = _chat_message("\u53ef\u4ee5")
        previous_hash = check_reply_module._message_hash(supplier_reply.text)
        task = _task(task_id=72, last_check_result_json={"last_seen_supplier_message_hash": previous_hash})
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        saved_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser(
            _chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply])
        )
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation("translated old reply")

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=browser,
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42, force_reanalyze=True)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "reply_found"
        assert outcome.force_reanalyze is True
        assert outcome.newest_incoming_hash == previous_hash
        assert outcome.previous_supplier_message_hash == previous_hash
        assert outcome.original_text == supplier_reply.text
        assert browser.read_calls[0]["chat_url"] == task.supplier_chat_url
        assert len(analyzer.calls) == 1
        assert translation.calls == [supplier_reply.text]
        assert saved_payloads[-1]["check_result"]["final_result"] == "reply_found"
        assert saved_payloads[-1]["check_result"]["last_seen_supplier_message_hash"] == previous_hash
        assert saved_payloads[-1]["check_result"]["force_reanalyze"] is True
        assert audit_payloads[-1]["force_reanalyze"] is True
        assert audit_payloads[-1]["is_new_reply"] is True
        assert "Поставщик ответил — заявка #72" in text
        assert "/send_1688_reply 72" not in text
        assert "Нет целостного сохранённого черновика" in text

    asyncio.run(run())


def test_check_1688_reply_force_still_respects_chat_open_errors(monkeypatch):
    async def run() -> None:
        task = _task(task_id=72)
        read_result = _chat_read_result(
            messages=[],
            latest=[],
            success=False,
            chat_opened=False,
            error="chat_open_timeout",
            manual_required=True,
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser(read_result)
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation()

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=browser,
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42, force_reanalyze=True)

        assert outcome.final_result == "chat_open_failed"
        assert outcome.error == "chat_open_timeout"
        assert browser.read_calls[0]["chat_url"] == task.supplier_chat_url
        assert analyzer.calls == []
        assert translation.calls == []
        assert saved_payloads == []
        assert audit_payloads[-1]["force_reanalyze"] is True
        assert audit_payloads[-1]["final_result"] == "chat_open_failed"

    asyncio.run(run())


def test_check_1688_reply_new_supplier_reply_detected(monkeypatch):
    async def run() -> None:
        task = _task(
            product_url="https://detail.1688.com/offer/789.html",
            supplier_chat_url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?touid=SupplierA&"
                "sourceValue=%7B%22targetLoginId%22%3A%22SupplierA%22%2C%22offerId%22%3A%22789%22%7D"
            ),
        )
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        supplier_reply = _chat_message("\u53ef\u4ee5\uff0c9\u4ef6\u53ef\u4ee5\u53d1\uff0c\u8fd0\u8d39\u9700\u8981\u770b\u5730\u5740\u3002")
        saved_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []
        browser = FakeReadOnlyBrowser(_chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply]))
        analyzer = FakeReplyAnalyzer()
        translated_text = (
            "\u0414\u0430, 9 \u0448\u0442\u0443\u043a \u043c\u043e\u0436\u043d\u043e "
            "\u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c. "
            "\u0414\u043e\u0441\u0442\u0430\u0432\u043a\u0430 \u0437\u0430\u0432\u0438\u0441\u0438\u0442 "
            "\u043e\u0442 \u0430\u0434\u0440\u0435\u0441\u0430."
        )
        translation = FakeTranslation(translated_text)

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=browser,
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "reply_found"
        assert outcome.offer_id == "789"
        assert outcome.supplier_name == "SupplierA"
        assert outcome.original_text == supplier_reply.text
        assert outcome.translation_ru == translated_text
        assert outcome.suggested_reply_zh
        assert outcome.suggested_reply_saved is True
        assert "Поставщик ответил — заявка #45" in text
        assert "Ответ поставщика:" in text
        assert "Перевод:" in text
        assert "Что удалось узнать:" in text
        assert "Что ещё нужно уточнить:" in text
        assert "Моя рекомендация:" in text
        assert "Следующее сообщение на русском:" in text
        assert "Следующее сообщение на китайском:" in text
        assert "/send_1688_reply 45" in text
        assert browser.read_calls[0]["chat_url"] == task.supplier_chat_url
        assert len(analyzer.calls) == 1
        assert translation.calls == [supplier_reply.text]
        assert saved_payloads[-1]["check_result"]["last_seen_supplier_message_hash"] == outcome.newest_incoming_hash
        assert pending_payloads[-1]["suggested_reply_text"] == outcome.suggested_reply_zh
        assert pending_payloads[-1]["supplier_message_hash"] == outcome.newest_incoming_hash
        assert audit_payloads[-1]["incoming_candidates_count"] == 1
        assert audit_payloads[-1]["platform_wait_notice_detected"] is False
        assert audit_payloads[-1]["outgoing_candidates_count"] == 1
        assert audit_payloads[-1]["read_only_supplier_message_count"] == 1
        assert audit_payloads[-1]["read_only_own_message_count"] == 1
        assert audit_payloads[-1]["conversation_present"] is True
        assert audit_payloads[-1]["chat_history_loaded"] is True
        assert audit_payloads[-1]["central_message_area_found"] is True
        assert audit_payloads[-1]["final_readiness_reason"] == "ready"
        assert audit_payloads[-1]["final_result"] == "reply_found"

    asyncio.run(run())


@pytest.mark.parametrize(
    "notice_text",
    [
        "\u5546\u5bb6\u957f\u65f6\u95f4\u6ca1\u6709\u56de\u590d",
        "\u5e73\u53f0\u5df2\u901a\u77e5\u5546\u5bb6",
        "\u8bf7\u8010\u5fc3\u7b49\u5f85",
        (
            "\u5546\u5bb6\u957f\u65f6\u95f4\u6ca1\u6709\u56de\u590d\uff0c"
            "\u5e73\u53f0\u5df2\u901a\u77e5\u5546\u5bb6\uff0c"
            "\u8bf7\u8010\u5fc3\u7b49\u5f85"
        ),
    ],
)
def test_check_1688_reply_platform_wait_notice_is_not_supplier_reply(monkeypatch, notice_text: str):
    async def run() -> None:
        task = _task(
            task_id=72,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
            sent_message_zh=(
                "\u60a8\u597d\uff0c\u8bf7\u95ee10\u4e2a\u7684\u4ef7\u683c\u548c"
                "\u53d1\u8d27\u5230\u54c8\u8428\u514b\u65af\u5766\u7684\u8fd0\u8d39\u662f\u591a\u5c11\uff1f"
            ),
            last_supplier_messages_json=None,
            last_check_result_json=None,
            pending_suggested_reply_json=None,
        )
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        platform_notice = _chat_message(notice_text, sender="supplier")
        translated_notice = (
            "\u041f\u0440\u043e\u0434\u0430\u0432\u0435\u0446 \u0434\u043e\u043b\u0433\u043e "
            "\u043d\u0435 \u043e\u0442\u0432\u0435\u0447\u0430\u043b; "
            "\u043f\u043b\u0430\u0442\u0444\u043e\u0440\u043c\u0430 1688 "
            "\u0443\u0432\u0435\u0434\u043e\u043c\u0438\u043b\u0430 "
            "\u043f\u0440\u043e\u0434\u0430\u0432\u0446\u0430, \u043d\u0443\u0436\u043d\u043e "
            "\u043f\u043e\u0434\u043e\u0436\u0434\u0430\u0442\u044c."
        )
        saved_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation(translated_notice)

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            raise AssertionError("platform wait notice must not save a suggested reply")

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, platform_notice],
                    latest=[platform_notice],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            analyzer=analyzer,
            translation_service=translation,
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "platform_wait_notice"
        assert outcome.original_text == notice_text
        assert outcome.translation_ru == translated_notice
        assert outcome.summary_ru == f"{PLATFORM_WAIT_NOTICE_EXPLANATION_RU} {PLATFORM_WAIT_NOTICE_NO_DETAILS_RU}"
        assert outcome.suggested_reply_zh is None
        assert outcome.suggested_reply_saved is False
        assert outcome.newest_incoming_hash is None
        assert "Platform notice detected." in text
        assert "Supplier replied" not in text
        assert notice_text in text
        assert translated_notice in text
        assert PLATFORM_WAIT_NOTICE_EXPLANATION_RU in text
        assert PLATFORM_WAIT_NOTICE_NO_DETAILS_RU in text
        assert analyzer.calls == []
        assert translation.calls == [notice_text]
        assert pending_payloads == []
        assert saved_payloads[-1]["supplier_messages"] == []
        check_result = saved_payloads[-1]["check_result"]
        assert check_result["final_result"] == "platform_wait_notice"
        assert check_result["last_seen_supplier_message_hash"] is None
        assert check_result["newest_incoming_hash"] is None
        assert check_result["platform_wait_notice_text"] == notice_text
        assert check_result["platform_wait_notice_translation_ru"] == translated_notice
        assert check_result["useful_supplier_details_received"] is False
        assert audit_payloads[-1]["final_result"] == "platform_wait_notice"
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["read_only_real_supplier_message_count"] == 0
        assert audit_payloads[-1]["read_only_platform_wait_notice_count"] == 1
        assert audit_payloads[-1]["suggested_reply_saved"] is False
        assert audit_payloads[-1]["useful_supplier_details_received"] is False

    asyncio.run(run())


def test_check_1688_reply_ignores_own_outgoing_message(monkeypatch):
    async def run() -> None:
        task = _task()
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(_chat_read_result(messages=[outgoing], latest=[])),
            check_context_saver=_fake_save_check_context,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "no_new_reply"
        assert outcome.original_text is None
        assert audit_payloads[-1]["read_only_supplier_message_count"] == 0
        assert audit_payloads[-1]["read_only_own_message_count"] == 1
        assert audit_payloads[-1]["read_only_result"] == "no_new_reply"

    asyncio.run(run())


@pytest.mark.parametrize(
    "marker",
    [
        "\u041f\u0440\u043e\u043a\u0440\u0443\u0442\u0438\u0442\u0435 \u0432\u043d\u0438\u0437 \u0438\u043b\u0438 \u043d\u0430\u0436\u043c\u0438\u0442\u0435 \u0437\u0434\u0435\u0441\u044c, \u0447\u0442\u043e\u0431\u044b \u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u0431\u043e\u043b\u044c\u0448\u0435",
        "Scroll down or click here to load more",
        "\u67e5\u770b\u66f4\u591a",
        "\u52a0\u8f7d\u66f4\u591a",
    ],
)
def test_check_1688_reply_ignores_history_load_more_marker_candidates(monkeypatch, marker: str):
    async def run() -> None:
        own_message_text = "\u60a8\u597d\uff0c\u6211\u5bf9\u8fd9\u4e2a\u4ea7\u54c1\u611f\u5174\u8da3\uff0c\u8bf7\u95ee\u5982\u679c\u8ba2\u8d2d10\u4e2a\uff0c\u4ef7\u683c\u662f\u591a\u5c11\uff1f\u53e6\u5916\u53d1\u8d27\u65f6\u95f4\u548c\u8fd0\u8d39\u5982\u4f55\u8ba1\u7b97\uff1f\u8c22\u8c22\u3002"
        task = _task(task_id=72, sent_message_zh=own_message_text)
        outgoing = _chat_message(own_message_text, sender="user")
        marker_message = _chat_message(marker, sender="supplier")
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, marker_message],
                    latest=[marker_message],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            check_context_saver=_fake_save_check_context,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "no_new_reply"
        assert outcome.original_text is None
        assert "переговоры только начинаются" in text
        assert "Ничего не отправлено." in text
        assert marker not in text
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["outgoing_candidates_count"] == 1
        assert audit_payloads[-1]["ignored_system_candidates_count"] == 1
        assert audit_payloads[-1]["read_only_supplier_message_count"] == 0
        assert audit_payloads[-1]["read_only_own_message_count"] == 1
        assert audit_payloads[-1]["read_only_result"] == "no_new_reply"

    asyncio.run(run())


def test_check_1688_reply_uses_real_supplier_messages_not_feedback_widget(monkeypatch):
    async def run() -> None:
        own_message_text = "您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。"
        task = _task(
            task_id=72,
            sent_message_zh=own_message_text,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        outgoing = _chat_message(own_message_text, sender="user")
        welcome = _chat_message("亲，欢迎光临，请问有什么可以帮您的吗?")
        lowest = _chat_message("最低价啊哈")
        feedback = _chat_message("期待您的真实反馈 很不满 不满 一般 满意 很满意")
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, welcome, lowest, feedback],
                    latest=[feedback],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            analyzer=NegotiationReplyAnalyzer(use_llm=False),
            translation_service=TranslationService(),
            check_context_saver=fake_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)
        expected_original = f"{welcome.text}\n{lowest.text}"
        assert outcome.final_result == "reply_found"
        assert outcome.original_text == expected_original
        assert outcome.translation_ru == (
            "Здравствуйте, добро пожаловать. Чем могу помочь?\n"
            "Самая низкая цена, ха-ха."
        )
        assert outcome.summary_ru == ""
        assert outcome.canonical_state is not None
        assert outcome.canonical_state.pending_draft is not None
        expected_reply = outcome.canonical_state.pending_draft.chinese
        assert outcome.suggested_reply_zh == expected_reply
        assert "包装" not in outcome.suggested_reply_zh
        assert "毛重" not in outcome.suggested_reply_zh
        assert text.count(f"🇨🇳 {welcome.text}") == 1
        assert text.count(f"🇨🇳 {lowest.text}") == 1
        assert expected_reply in text
        assert "期待您的真实反馈" not in text
        assert "很不满" not in text
        assert audit_payloads[-1]["incoming_candidates_count"] == 2
        assert audit_payloads[-1]["read_only_real_supplier_message_count"] == 2
        assert audit_payloads[-1]["read_only_ignored_feedback_marker_count"] == 1
        assert audit_payloads[-1]["latest_supplier_messages"] == [welcome.text, lowest.text]
        assert [item["text"] for item in saved_payloads[-1]["supplier_messages"]] == [welcome.text, lowest.text]
        assert "期待您的真实反馈" not in saved_payloads[-1]["check_result"].get("newest_incoming_text", "")

    asyncio.run(run())


def test_check_1688_reply_task72_polluted_candidate_cleans_to_real_supplier_messages(monkeypatch):
    async def run() -> None:
        own_message_text = "您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。"
        task = _task(
            task_id=72,
            sent_message_zh=own_message_text,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        outgoing = _chat_message(own_message_text, sender="user")
        welcome = "亲，欢迎光临，请问有什么可以帮您的吗?"
        lowest = "最低价啊哈"
        polluted = _chat_message(
            "\n".join(
                [
                    "瑞安男鞋实力商家 2026-06-19 05:29:28",
                    "瑞安男鞋实力商家",
                    welcome,
                    "Здравствуйте, добро пожаловать. Чем могу помочь?",
                    f"{lowest} Самая низкая цена, ха-ха!",
                    "2",
                    "1",
                ]
            )
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, polluted],
                    latest=[polluted],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            analyzer=NegotiationReplyAnalyzer(use_llm=False),
            translation_service=TranslationService(),
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)
        expected_original = f"{welcome}\n{lowest}"

        assert outcome.final_result == "reply_found"
        assert outcome.original_text == expected_original
        assert "瑞安男鞋实力商家" not in outcome.original_text
        assert "2026-06-19 05:29:28" not in outcome.original_text
        assert "Самая низкая цена" not in outcome.original_text
        assert "\n2" not in outcome.original_text
        assert "\n1" not in outcome.original_text
        assert text.count(f"🇨🇳 {welcome}") == 1
        assert text.count(f"🇨🇳 {lowest}") == 1
        assert "瑞安男鞋实力商家" not in text
        assert "2026-06-19 05:29:28" not in text
        assert audit_payloads[-1]["latest_supplier_messages"] == [welcome, lowest]
        assert audit_payloads[-1]["read_only_clean_supplier_message_count"] == 2
        assert audit_payloads[-1]["read_only_real_supplier_message_count"] == 2
        assert [item["text"] for item in saved_payloads[-1]["supplier_messages"]] == [welcome, lowest]
        assert saved_payloads[-1]["check_result"]["newest_incoming_text"] == lowest

    asyncio.run(run())


def test_check_1688_reply_gemini_503_fallback_uses_clean_supplier_messages(monkeypatch):
    async def run() -> None:
        own_message_text = "您好，我想订购10个，请问具体单价、发货到哈萨克斯坦的运费和发货时间是多少？谢谢。"
        task = _task(
            task_id=72,
            sent_message_zh=own_message_text,
            conditions="10 pcs, exact price, shipping cost to Kazakhstan, shipping time",
        )
        welcome = "亲，欢迎光临，请问有什么可以帮您的吗?"
        lowest = "最低价啊哈"
        outgoing = _chat_message(own_message_text, sender="user")
        polluted = _chat_message(
            "\n".join(
                [
                    "瑞安男鞋实力商家 2026-06-19 05:29:28",
                    "瑞安男鞋实力商家",
                    welcome,
                    "Здравствуйте, добро пожаловать. Чем могу помочь?",
                    f"{lowest} Самая низкая цена, ха-ха!",
                    "2",
                    "1",
                ]
            )
        )
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, polluted],
                    latest=[polluted],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            analyzer=NegotiationReplyAnalyzer(llm_client=Gemini503ReplyAnalysisLLM(), use_llm=True),
            translation_service=TranslationService(),
            check_context_saver=_fake_save_check_context,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "reply_found"
        assert outcome.original_text == f"{welcome}\n{lowest}"
        assert outcome.translation_ru == (
            "Здравствуйте, добро пожаловать. Чем могу помочь?\n"
            "Самая низкая цена, ха-ха."
        )
        assert outcome.summary_ru == ""
        assert outcome.canonical_state is not None
        assert outcome.canonical_state.pending_draft is not None
        assert outcome.suggested_reply_zh == outcome.canonical_state.pending_draft.chinese
        assert "包装" not in outcome.suggested_reply_zh
        assert "毛重" not in outcome.suggested_reply_zh
        assert "瑞安男鞋实力商家" not in text
        assert "2026-06-19 05:29:28" not in text
        assert "Самая низкая цена, ха-ха!\n2\n1" not in text
        assert audit_payloads[-1]["latest_supplier_messages"] == [welcome, lowest]
        assert audit_payloads[-1]["read_only_clean_supplier_message_count"] == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "marker",
    [
        "期待您的真实反馈",
        "真实反馈",
        "很不满",
        "不满",
        "一般",
        "满意",
        "很满意",
        "期待您的真实反馈 很不满 不满 一般 满意 很满意",
    ],
)
def test_check_1688_reply_feedback_rating_widget_alone_is_no_new_reply(monkeypatch, marker: str):
    async def run() -> None:
        own_message_text = "您好，我想订购10个，请问具体单价、运费和发货时间是多少？谢谢。"
        task = _task(task_id=72, sent_message_zh=own_message_text)
        outgoing = _chat_message(own_message_text, sender="user")
        feedback = _chat_message(marker, sender="supplier")
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, feedback],
                    latest=[feedback],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            check_context_saver=_fake_save_check_context,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=72, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "no_new_reply"
        assert outcome.original_text is None
        assert "переговоры по заявке #" in text
        assert "только начинаются" in text
        assert marker not in text
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["read_only_real_supplier_message_count"] == 0
        assert audit_payloads[-1]["read_only_ignored_feedback_marker_count"] == 1
        assert audit_payloads[-1]["latest_supplier_messages"] == []

    asyncio.run(run())


def test_check_1688_reply_ignores_hidden_no_contact_placeholder_when_history_loaded(monkeypatch):
    async def run() -> None:
        task = _task()
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        stale_placeholder = _chat_message(
            "\u0412\u044b \u0435\u0449\u0435 \u043d\u0435 \u0432\u044b\u0431\u0440\u0430\u043b\u0438 \u043a\u043e\u043d\u0442\u0430\u043a\u0442",
            sender="supplier",
            candidate_zone="header",
        )
        read_result = _chat_read_result(
            messages=[stale_placeholder, outgoing],
            latest=[stale_placeholder],
            raw_url_loaded=True,
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=False,
            no_contact_visible=True,
            reconnect_visible=True,
            conversation_present=True,
            current_contact_selected=False,
            chat_history_loaded=True,
            central_message_area_found=True,
            final_readiness_reason="reconnect_visible",
        )
        audit_payloads: list[dict[str, Any]] = []
        saved_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_save(**kwargs: Any) -> bool:
            saved_payloads.append(kwargs)
            return True

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            check_context_saver=fake_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "no_new_reply"
        assert outcome.error is None
        assert outcome.original_text is None
        assert saved_payloads[-1]["check_result"]["final_result"] == "no_new_reply"
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["read_only_supplier_message_count"] == 0
        assert audit_payloads[-1]["read_only_own_message_count"] == 1
        assert audit_payloads[-1]["final_result"] == "no_new_reply"
        assert audit_payloads[-1]["read_only_result"] == "no_new_reply"
        assert audit_payloads[-1]["final_readiness_reason"] == "ready"
        assert audit_payloads[-1]["read_only_loaded_by_central_history"] is True
        assert audit_payloads[-1]["read_only_loaded_override_no_contact"] is True

    asyncio.run(run())


def test_check_1688_reply_ignores_system_product_unread_and_ai_candidates(monkeypatch):
    async def run() -> None:
        task = _task()
        messages = [
            _chat_message("Unread messages", message_type="message"),
            _chat_message("system notice", message_type="system"),
            _chat_message("product card", message_type="product_card"),
            _chat_message("AI assistant panel", message_type="message"),
        ]
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(_chat_read_result(messages=messages, latest=messages)),
            check_context_saver=_fake_save_check_context,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "no_new_reply"
        assert audit_payloads[-1]["incoming_candidates_count"] == 0
        assert audit_payloads[-1]["ignored_system_candidates_count"] == 4

    asyncio.run(run())


def test_check_1688_reply_translation_failure_does_not_crash(monkeypatch):
    async def run() -> None:
        task = _task()
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        supplier_reply = _chat_message("\u53ef\u4ee5")

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply])
            ),
            analyzer=FakeReplyAnalyzer(),
            translation_service=FailingTranslation(),
            check_context_saver=_fake_save_check_context,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)
        text = format_check_1688_reply_result(outcome)

        assert outcome.final_result == "reply_found"
        assert outcome.translation_failed is True
        assert outcome.original_text == supplier_reply.text
        assert "1. 🇷🇺 [перевод недоступен]" in text

    asyncio.run(run())


def test_check_1688_reply_read_only_never_clicks_send_or_types(monkeypatch):
    async def run() -> None:
        task = _task()
        outgoing = _chat_message(task.sent_message_zh, sender="user")
        supplier_reply = _chat_message("\u53ef\u4ee5")
        browser = FakeReadOnlyBrowser(
            _chat_read_result(messages=[outgoing, supplier_reply], latest=[supplier_reply])
        )

        async def fake_get(*, task_id: int):
            return task

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=browser,
            analyzer=FakeReplyAnalyzer(),
            translation_service=FakeTranslation(),
            check_context_saver=_fake_save_check_context,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "reply_found"
        assert len(browser.read_calls) == 1
        assert browser.read_calls[0]["chat_url"] == task.supplier_chat_url
        assert browser.read_calls[0]["product_url"] == task.product_url

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Payload parsing edge cases
# ---------------------------------------------------------------------------

def test_parse_reply_payload_normal():
    result = _parse_reply_payload("45 уточни цену за 100 штук")
    assert result is not None
    task_id, instruction, send_requested = result
    assert task_id == 45
    assert instruction == "уточни цену за 100 штук"
    assert send_requested is False


def test_parse_reply_payload_with_send_in_middle():
    result = _parse_reply_payload("45 уточни --send цену")
    assert result is not None
    task_id, instruction, send_requested = result
    assert task_id == 45
    assert send_requested is True
    assert "--send" not in instruction


def test_parse_reply_payload_negative_is_not_digit():
    assert _parse_reply_payload("-1 test") is None


# ---------------------------------------------------------------------------
# Log output format tests
# ---------------------------------------------------------------------------

def _retired_test_draft_logs_required_fields(monkeypatch, capsys):
    async def run():
        async def fake_get(*, task_id):
            return _task()

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        monkeypatch.setattr(reply_service_module, "_ai_complete", _fake_ai_none)

        service = NegotiationReplyService()
        await service.generate_draft(
            task_id=45,
            telegram_user_id=42,
            instruction="test instruction",
        )

    asyncio.run(run())
    captured = capsys.readouterr().out
    assert "[NEGOTIATION_REPLY] handler_reached=true" in captured
    assert "[NEGOTIATION_REPLY] task_id=45" in captured
    assert "[NEGOTIATION_REPLY] task_loaded=true" in captured
    assert "[NEGOTIATION_REPLY] loaded_check_context=false" in captured
    assert "[NEGOTIATION_REPLY] supplier_context_messages_count=0" in captured
    assert "[NEGOTIATION_REPLY] draft_only=true" in captured
    assert "[NEGOTIATION_REPLY] send_requested=false" in captured
    assert "[NEGOTIATION_REPLY] message_sent=false" in captured


def _retired_test_not_found_logs(monkeypatch, capsys):
    async def run():
        async def fake_get(*, task_id):
            return None

        monkeypatch.setattr(reply_service_module, "get_negotiation_task", fake_get)
        service = NegotiationReplyService()
        await service.generate_draft(
            task_id=999,
            telegram_user_id=42,
            instruction="test",
        )

    asyncio.run(run())
    captured = capsys.readouterr().out
    assert "[NEGOTIATION_REPLY] task_loaded=false" in captured
    assert "[NEGOTIATION_REPLY] message_sent=false" in captured


# ---------------------------------------------------------------------------
# Catch-all command guard tests (handlers.py)
# ---------------------------------------------------------------------------

def test_catch_all_handler_has_slash_guard():
    """handlers.py kaspi_link_handler must skip text starting with '/'."""
    from app.bot.handlers import kaspi_link_handler

    source = inspect.getsource(kaspi_link_handler)
    assert 'startswith("/")' in source, (
        "kaspi_link_handler must contain a guard: if text.strip().startswith('/')"
    )
    assert "[PRODUCT_SEARCH] skipped_command_text=true" in source


def test_catch_all_skips_negotiation_reply_command(capsys):
    """Sending /negotiation_reply ... to kaspi_link_handler must be a no-op."""
    from app.bot.handlers import kaspi_link_handler

    async def run():
        msg = FakeMessage("/negotiation_reply 45 уточни цену за 100 штук")
        await kaspi_link_handler(msg)
        # Must NOT answer with product search
        assert msg.answers == [], (
            f"kaspi_link_handler must skip /negotiation_reply but replied: {msg.answers}"
        )

    asyncio.run(run())
    captured = capsys.readouterr().out
    assert "[PRODUCT_SEARCH] skipped_command_text=true" in captured
    assert "/negotiation_reply" in captured


def test_catch_all_skips_any_unknown_slash_command(capsys):
    """Any unknown /command must be skipped, not treated as product search."""
    from app.bot.handlers import kaspi_link_handler

    async def run():
        msg = FakeMessage("/some_unknown_command test")
        await kaspi_link_handler(msg)
        assert msg.answers == [], "Unknown slash commands must not trigger product search"

    asyncio.run(run())
    captured = capsys.readouterr().out
    assert "[PRODUCT_SEARCH] skipped_command_text=true" in captured


def test_catch_all_still_processes_normal_text(monkeypatch):
    """Normal product search text (no slash) must still be processed."""
    from app.bot.handlers import kaspi_link_handler

    async def run():
        msg = FakeMessage("wireless headphones bulk price")
        # We expect it to call _send_product_text_search, which will answer
        await kaspi_link_handler(msg)
        # Should have at least one answer (product search response)
        assert len(msg.answers) > 0, "Normal text should trigger product search"

    asyncio.run(run())


def test_catch_all_skips_negotiate_1688_command():
    """Even /negotiate_1688 must not trigger product search if it reaches catch-all."""
    from app.bot.handlers import kaspi_link_handler

    async def run():
        msg = FakeMessage("/negotiate_1688 https://1688.com/offer/123.html test")
        await kaspi_link_handler(msg)
        assert msg.answers == [], "/negotiate_1688 must not trigger product search"

    asyncio.run(run())


def test_reply_analyzer_prompt_includes_memory_missing_fields_and_anti_repeat_rules():
    task = _task(task_id=81, conditions="20 pieces and remaining logistics details")

    prompt = _build_analysis_prompt(
        task=task,
        last_sent_message_zh=task.sent_message_zh,
        supplier_reply_text="I already answered above.",
        user_original_instruction=task.conditions,
        negotiation_memory_context={
            "known_facts": {"unit_price": 43, "currency": "CNY", "lead_time": "3-5 days"},
            "conflicts": {},
        },
        missing_fields=["box_dimensions", "pieces_per_box", "domestic_shipping_cost"],
    )

    assert "Treat deterministic negotiation memory as authoritative" in prompt
    assert "Do not ask for any known fact" in prompt
    assert "ask only unresolved missing_fields" in prompt
    assert '"unit_price": 43' in prompt
    assert 'missing_fields: ["box_dimensions", "pieces_per_box", "domestic_shipping_cost"]' in prompt


def test_check_1688_reply_task81_updates_memory_and_replaces_repeated_questions(monkeypatch):
    async def run() -> None:
        task = _task(
            task_id=81,
            conditions=(
                "20 pieces; exact unit price; Kazakhstan or China forwarder shipping; "
                "lead time; unit weight; carton dimensions; pieces per carton; domestic shipping cost"
            ),
            sent_message_zh="您好，我们需要20个。",
            negotiation_memory_json=None,
        )
        own = _chat_message("您好，我们需要20个。", sender="user")
        supplier_messages = [
            _chat_message("20个单价43元。"),
            _chat_message("不能直接发到哈萨克斯坦，可以发到你们中国货代仓库。"),
            _chat_message("20个，3-5天左右，单个重量大约300克。"),
        ]
        read_result = _chat_read_result(
            messages=[own, *supplier_messages],
            latest=supplier_messages,
        )
        analyzer = FakeReplyAnalyzer(
            draft=(
                "您好，请问20个的单价是多少？可以直接发到哈萨克斯坦吗？"
                "20个多久发货？单件重量是多少？"
            )
        )
        memory_payloads: list[dict[str, Any]] = []
        check_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_memory_save(**kwargs: Any):
            memory_payloads.append(kwargs)
            return kwargs["memory"]

        async def fake_check_save(**kwargs: Any) -> bool:
            check_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            analyzer=analyzer,
            translation_service=FakeTranslation(""),
            check_context_saver=fake_check_save,
            negotiation_memory_saver=fake_memory_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=81, telegram_user_id=42)

        assert outcome.final_result == "reply_found"
        assert outcome.suggested_reply_saved is True
        saved_memory = memory_payloads[-1]["memory"]
        assert saved_memory.unit_price == 43
        assert saved_memory.currency == "CNY"
        assert saved_memory.quantity_context is None
        assert "quantity_context" not in {
            fact.semantic_key for fact in saved_memory.supplier_facts
        }
        assert saved_memory.lead_time == {"minimum_days": 3, "maximum_days": 5}
        assert saved_memory.unit_weight == "300 克"
        assert saved_memory.direct_kazakhstan_shipping is False
        assert saved_memory.china_forwarder_shipping is True

        wording_context = analyzer.calls[-1]
        assert set(wording_context) == {
            "canonical_draft_zh",
            "question_slots",
            "known_requirement_ids",
            "deferred_requirement_ids",
            "supplier_messages",
        }
        assert "negotiation_memory_context" not in wording_context
        assert "missing_fields" not in wording_context
        assert all(
            slot.semantic_key != "unit_price"
            for slot in wording_context["question_slots"]
        )
        not_asked = {
            requirement.semantic_key
            for requirement in saved_memory.requirements
            if requirement.status == "not_asked"
        }
        assert {
            "box_dimensions",
            "pieces_per_box",
            "domestic_shipping_cost",
        }.issubset(not_asked)

        draft = outcome.suggested_reply_zh or ""
        assert "包装/纸箱尺寸" in draft
        assert "每箱数量" in draft
        assert "中国境内运费" in draft
        assert "单价" not in draft
        assert "哈萨克斯坦" not in draft
        assert "多久发货" not in draft
        assert "单件重量" not in draft
        assert pending_payloads[-1]["suggested_reply_text"] == draft
        assert check_payloads[-1]["check_result"]["negotiation_memory_fallback_used"] is True
        assert check_payloads[-1]["check_result"]["negotiation_memory_repeated_fields"] == []
        assert audit_payloads[-1]["negotiation_memory_saved"] is True
        assert audit_payloads[-1]["negotiation_memory_missing_fields"] == [
            "box_dimensions",
            "pieces_per_box",
            "domestic_shipping_cost",
        ]
        assert audit_payloads[-1]["negotiation_memory_fallback_used"] is True

    asyncio.run(run())


def test_check_1688_reply_task4_acknowledgement_keeps_all_six_original_requirements_unresolved(
    monkeypatch,
):
    async def run() -> None:
        contamination = (
            "Понимание требований: на основе Ваших предпочтений, предлагаем товары с высокой степенью соответствия. "
            "Передайте запрос одним нажатием и мгновенно получите информацию о наличии, спецификации и цене. "
            "Поддержка принятия решений: интеллектуальное сравнение, ясные различия, более взвешенные решения"
        )
        original_request = (
            "shipment to Kazakhstan; shipping method; transit time; shipping cost; "
            "packaging; protection / damage risk"
        )
        approved_request_zh = (
            "请确认是否可以发货到哈萨克斯坦、运输方式、运输时效、运费、包装方式，"
            "以及如何防止运输损坏。"
        )
        task = _task(
            task_id=4,
            conditions=original_request,
            sent_message_zh=approved_request_zh,
            negotiation_memory_json=None,
        )
        outgoing = _chat_message(approved_request_zh, sender="user")
        assistant_ui = BrowserChatMessageCandidate(
            text=contamination,
            sender_guess="supplier",
            sender_reason="central_geometry_left_bubble",
            candidate_zone="central_chat",
            message_type="message",
            frame_role="conversation",
            owner_kind="assistant_ui",
            owner_selector="div.message-item-line div.intelligent-recommendation",
            owner_class="intelligent-recommendation assistant-panel",
            owner_message_id="ui-recommendation-4",
        )
        acknowledgement = BrowserChatMessageCandidate(
            text="明白了",
            sender_guess="supplier",
            sender_reason="data_sender_counterparty",
            timestamp="2026-09-13 10:14:00",
            candidate_zone="central_chat",
            message_type="message",
            frame_role="conversation",
            owner_kind="conversational_message",
            owner_selector="div.message-item-line.incoming[data-message-id='supplier-message-4']",
            owner_class="message-item-line incoming",
            owner_message_id="data-message-id:supplier-message-4",
        )
        analyzer = FakeReplyAnalyzer()
        memory_payloads: list[dict[str, Any]] = []
        check_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []
        audit_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_memory_save(**kwargs: Any):
            memory_payloads.append(kwargs)
            return kwargs["memory"]

        async def fake_check_save(**kwargs: Any) -> bool:
            check_payloads.append(kwargs)
            return True

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(
                _chat_read_result(
                    messages=[outgoing, assistant_ui, acknowledgement],
                    latest=[assistant_ui, acknowledgement],
                    strict_chat_url_valid=True,
                    chat_iframe_found=True,
                    chat_ui_ready=True,
                )
            ),
            analyzer=analyzer,
            translation_service=FakeTranslation("Понял"),
            check_context_saver=fake_check_save,
            negotiation_memory_saver=fake_memory_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=audit_payloads.append,
        )

        outcome = await service.check_reply(task_id=4, telegram_user_id=42)

        expected_fields = {
            "direct_kazakhstan_shipping",
            "shipping_method",
            "transit_time",
            "freight_calculation",
            "packaging_details",
            "protective_packaging",
        }
        state = memory_payloads[-1]["memory"]
        relevant_requirements = [
            requirement
            for requirement in state.requirements
            if requirement.relevant and requirement.semantic_key in expected_fields
        ]
        original_requirements = [
            requirement
            for requirement in relevant_requirements
            if requirement.origin == "original_buyer_requirement"
        ]
        requirement_by_id = {
            requirement.requirement_id: requirement
            for requirement in state.requirements
        }
        addressed_fields = {
            requirement_by_id[requirement_id].semantic_key
            for requirement_id in state.pending_draft.addresses_requirement_ids
        }

        assert outcome.final_result == "reply_found"
        assert outcome.original_text == "明白了"
        assert outcome.translation_ru == "Понял"
        assert contamination not in (outcome.original_text or "")
        assert state.negotiation_status == "needs_clarification"
        assert {requirement.semantic_key for requirement in relevant_requirements} == expected_fields
        assert len(original_requirements) == 6
        assert {requirement.semantic_key for requirement in original_requirements} == expected_fields
        assert all(requirement.status == "unresolved" for requirement in original_requirements)
        assert all(requirement.asked_to_supplier for requirement in relevant_requirements)
        assert all(requirement.status == "unresolved" for requirement in relevant_requirements)
        assert not (expected_fields & {fact.semantic_key for fact in state.supplier_facts})
        assert addressed_fields == expected_fields
        assert "发货到哈萨克斯坦" in outcome.suggested_reply_zh
        assert "运输方式" in outcome.suggested_reply_zh
        assert "运输时效" in outcome.suggested_reply_zh
        assert "运费" in outcome.suggested_reply_zh
        assert "包装方式" in outcome.suggested_reply_zh
        assert "防止损坏" in outcome.suggested_reply_zh
        assert contamination not in outcome.suggested_reply_zh
        assert [message.text for message in analyzer.calls[-1]["supplier_messages"]] == ["明白了"]
        assert [item["text"] for item in pending_payloads[-1]["supplier_messages"]] == ["明白了"]
        assert [item["text"] for item in check_payloads[-1]["supplier_messages"]] == ["明白了"]
        assert audit_payloads[-1]["latest_supplier_messages"] == ["明白了"]
        assert audit_payloads[-1]["read_only_real_supplier_message_count"] == 1

    asyncio.run(run())


def test_check_1688_reply_ui_only_no_contact_skips_memory_analyzer_and_pending(monkeypatch):
    async def run() -> None:
        task = _task(last_check_result_json={"last_seen_supplier_message_hash": "previous-hash"})
        ui_text = "您尚未选择联系人"
        candidate = _chat_message(ui_text)
        read_result = _chat_read_result(
            messages=[candidate],
            latest=[candidate],
            no_contact_visible=True,
            conversation_present=False,
            current_contact_selected=False,
            final_readiness_reason="current_contact_not_selected",
        )
        analyzer = FakeReplyAnalyzer()
        translation = FakeTranslation()
        memory_payloads: list[dict[str, Any]] = []
        pending_payloads: list[dict[str, Any]] = []

        async def fake_get(*, task_id: int):
            return task

        async def fake_memory_save(**kwargs: Any):
            memory_payloads.append(kwargs)
            return kwargs["memory"]

        async def fake_pending_save(**kwargs: Any) -> dict[str, Any]:
            pending_payloads.append(kwargs)
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", fake_get)
        service = Check1688ReplyService(
            browser_controller=FakeReadOnlyBrowser(read_result),
            analyzer=analyzer,
            translation_service=translation,
            negotiation_memory_saver=fake_memory_save,
            suggested_reply_saver=fake_pending_save,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=45, telegram_user_id=42)

        assert outcome.final_result == "chat_not_loaded"
        assert memory_payloads == []
        assert analyzer.calls == []
        assert translation.calls == []
        assert pending_payloads == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# AI fallback helper
# ---------------------------------------------------------------------------


def test_task4_warehouse_route_renders_known_leg_and_targeted_follow_up() -> None:
    buyer = build_negotiation_observation(
        actor="buyer",
        origin="sent_buyer_question",
        raw_text=(
            "您好，我对这个产品感兴趣。请问可以发货到哈萨克斯坦吗？"
            "如果可以，通常使用什么运输方式？大概需要多长时间，运费是多少？"
            "另外，请问产品通常使用什么包装，运输过程中防护怎么样，是否容易损坏？谢谢。"
        ),
        observed_at="2026-09-17T12:00:00Z",
        order=1,
        source_kind="browser_chat_reader",
        source_trust="owner_validated_conversation_snapshot",
    )
    warehouse = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text="我们这边负责发到集运仓",
        observed_at="2026-09-17T12:00:00Z",
        order=2,
        source_kind="browser_chat_reader",
        source_trust="owner_validated_conversation_snapshot",
    )
    assert buyer is not None and warehouse is not None
    # Task 4 already has six canonical requirements. Seed their existing state
    # so this test isolates supplier interpretation and follow-up wording.
    previous_state = {
        "schema_version": 2,
        "task_id": 4,
        "revision": 3,
        "observations": [buyer.to_dict()],
        "requirements": [
            {
                "requirement_id": f"requirement:sent_buyer_question:{key}",
                "semantic_key": key,
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": "unresolved",
                "evidence_ids": [buyer.observation_id],
            }
            for key in (
                "transit_time",
                "shipping_method",
                "freight_calculation",
                "direct_kazakhstan_shipping",
                "packaging_details",
                "protective_packaging",
            )
        ],
    }
    state = CanonicalNegotiationBrain().ingest(
        task_id=4, previous_state=previous_state, observations=[buyer, warehouse]
    ).state
    assert state.pending_draft is not None

    rendered = format_check_1688_reply_result(
        SimpleNamespace(
            task_id=4,
            final_result="reply_found",
            canonical_state=state,
            suggested_reply_zh=state.pending_draft.chinese,
            draft_preview_ru=state.pending_draft.russian,
        )
    )
    known = rendered.split("Что удалось узнать:", 1)[1].split(
        "Что ещё нужно уточнить:", 1
    )[0].casefold()
    follow_up = state.pending_draft.chinese

    assert any(term in known for term in ("склад", "консолидац", "экспедитор"))
    assert "кита" not in known  # The warehouse's country was not supplied.
    assert "集运仓" in follow_up
    assert any(term in follow_up for term in ("在哪里", "位置", "地址", "哪个城市"))
    assert "哈萨克斯坦" in follow_up
    assert any(term in follow_up for term in ("谁", "哪方", "贵方还是", "贵司还是"))
    assert any(term in follow_up for term in ("运输方式", "物流方式", "运输渠道"))
    assert any(term in follow_up for term in ("时效", "多久", "运输时间"))
    assert any(term in follow_up for term in ("运费", "运输费用"))
    assert "包装" in follow_up
    assert any(term in follow_up for term in ("防护", "加固", "保护", "损坏"))
    assert "可以发货到集运仓吗" not in follow_up
    assert "可以发货到中国境内的货代仓库吗" not in follow_up


async def _fake_ai_none(prompt: str) -> str | None:
    return None


async def _fake_save_message(**kwargs: Any) -> None:
    return None
