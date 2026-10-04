"""Phase burn-in-hf3 guardrail: human /summary + display-only seller nick.

Pins the burn-in-hf3 summary contract: template-only rendering from stored
canonical fields, the «что выяснили / чего ждём / что имеет смысл сделать
дальше» flow, supplier answers from stored observations with RU translations,
per-state recommendations, and the siteid-prefixed login collapsed to the bare
nick on every client surface.  No AI/browser calls: this is display only.
"""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any

import app.services.negotiation_summary_service as summary_module
from app.bot import negotiation_1688 as bot_module
from app.services.negotiation_summary_service import NegotiationSummaryService
from app.services.supplier_display import supplier_display_name
from app.services.watch_1688_reply_service import (
    _supplier_name_for_task as watch_supplier_name_for_task,
)


def _memory(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 2,
        "task_id": 7,
        "revision": 6,
        "negotiation_status": "needs_clarification",
        "recommendation": "Canonical recommendation: ask exact price.",
        "requirements": [
            {
                "requirement_id": "requirement:sent_buyer_question:unit_price",
                "semantic_key": "unit_price",
                "origin": "sent_buyer_question",
                "relevant": True,
                "asked_to_supplier": True,
                "status": "unresolved",
                "evidence_ids": ["buyer-unit-price"],
            }
        ],
        "supplier_facts": [
            {
                "semantic_key": "direct_kazakhstan_shipping",
                "normalized_value": False,
                "status": "confirmed",
                "evidence_ids": ["supplier-kz"],
            }
        ],
        "observations": [
            {
                "observation_id": "obs-hello",
                "actor": "supplier",
                "origin": "browser_chat_reader",
                "source_kind": "browser_chat_reader",
                "raw_text": "你好",
                "translation_ru": "Здравствуйте",
                "translation_status": "accepted",
            },
            {
                "observation_id": "obs-refusal",
                "actor": "supplier",
                "origin": "browser_chat_reader",
                "source_kind": "browser_chat_reader",
                "raw_text": "发不了",
                "translation_ru": "Не сможем отправить.",
                "translation_status": "accepted",
            },
        ],
    }
    payload.update(overrides)
    return payload


def _task(task_id: int = 7, **overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "task_id": task_id,
        "telegram_user_id": 42,
        "product_url": "https://detail.1688.com/offer/857795412573.html",
        "supplier_url": "https://detail.1688.com/offer/857795412573.html",
        "supplier_chat_url": (
            "https://air.1688.com/chat?touid=cnalichn%E8%8B%A5%E4%BC%A6"
            "%E7%AE%B1%E5%8C%85%E5%B7%A5%E5%8E%82"
        ),
        "sent_message_ru": "Need 20 pcs with KZ delivery.",
        "sent_message_zh": "",
        "conditions": "20 рюкзаков, доставка в Казахстан",
        "status": "sent",
        "last_supplier_messages_json": [],
        "last_check_result_json": {"checked_at": "2026-10-04T15:54:09+00:00"},
        "last_check_at": None,
        "pending_suggested_reply_json": None,
        "negotiation_memory_json": _memory(task_id=task_id),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _install(task: SimpleNamespace, monkeypatch) -> None:
    async def fake_get(*, task_id: int) -> SimpleNamespace:
        return task

    async def fake_messages(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(summary_module, "get_negotiation_task", fake_get)
    monkeypatch.setattr(summary_module, "list_negotiation_messages_for_task", fake_messages)


def test_supplier_display_name_collapses_siteid_prefix_for_display() -> None:
    assert supplier_display_name("cnalichn若伦箱包工厂") == "若伦箱包工厂"
    assert supplier_display_name("若伦箱包工厂") == "若伦箱包工厂"
    assert supplier_display_name("CNALICHN若伦箱包工厂") == "若伦箱包工厂"
    assert supplier_display_name("cnalichn") == "cnalichn"
    assert supplier_display_name("") == ""
    assert supplier_display_name(None) == ""


def test_summary_1688_human_sections_and_bare_nick(monkeypatch) -> None:
    task = _task()
    _install(task, monkeypatch)

    result = asyncio.run(
        NegotiationSummaryService().build_1688_summary(task_id=7, telegram_user_id=42)
    )

    text = result.telegram_text
    assert "Поставщик: 若伦箱包工厂" in text
    assert "cnalichn" not in text
    assert "Что выяснили:" in text
    assert "- Прямая отправка в Казахстан: нет." in text
    assert "Поставщик ответил:" in text
    assert "— Здравствуйте" in text
    assert "— Не сможем отправить." in text
    assert "Чего ждём:" in text
    assert "- Цена за единицу — спросили у поставщика, ответа пока нет." in text
    assert "unit_price" not in text
    assert "Что имеет смысл сделать дальше:" in text
    assert "Дозапроси у поставщика: цена за единицу." in text
    assert "/check 7" in text
    assert text.endswith("Браузер не открывался, ничего не отправлено.")


def test_summary_1688_per_state_recommendation_lines(monkeypatch) -> None:
    base = _memory(task_id=72)
    cases = {
        "ready_for_user_decision": _memory(
            task_id=72,
            negotiation_status="requirements_confirmed",
        ),
        "needs_more_info": base,
        "waiting_supplier": _memory(
            task_id=72,
            requirements=[],
            supplier_facts=[
                {
                    "semantic_key": "box_dimensions",
                    "normalized_value": {
                        "state": "deferred",
                        "note": "supplier_will_provide_after_packing",
                    },
                    "status": "partially_answered",
                    "evidence_ids": ["supplier-box"],
                }
            ],
        ),
        "needs_manual_review": _memory(
            task_id=72,
            negotiation_status="needs_review",
            state_conflicts=[
                {
                    "semantic_key": "lead_time",
                    "existing_value": {"maximum_days": 3},
                    "incoming_value": {"maximum_days": 7},
                    "evidence_ids": ["conflict-lead"],
                }
            ],
        ),
    }
    expected = {
        "ready_for_user_decision": "Данных по всем вопросам достаточно",
        "needs_more_info": "Дозапроси у поставщика: цена за единицу.",
        "waiting_supplier": "Ждём ответа поставщика — новых данных пока нет.",
        "needs_manual_review": "Поставщик дал противоречивые данные по полю «срок производства/отправки»",
    }
    for negotiation_status, memory in cases.items():
        task = _task(task_id=72, negotiation_memory_json=memory)
        _install(task, monkeypatch)
        result = asyncio.run(
            NegotiationSummaryService().build_1688_summary(task_id=72, telegram_user_id=42)
        )
        assert result.status == negotiation_status, negotiation_status
        assert expected[negotiation_status] in result.telegram_text, negotiation_status


def test_summary_1688_pending_draft_recommends_reply_command(monkeypatch) -> None:
    pending_text = "请提供准确单价。"
    pending = {
        "task_id": 45,
        "suggested_reply_text": pending_text,
        "draft_revision": 3,
        "draft_hash": hashlib.sha256(pending_text.encode("utf-8")).hexdigest(),
        "draft_kind": "reply",
        "canonical_state_revision": 6,
        "sent": False,
    }
    task = _task(
        task_id=45,
        pending_suggested_reply_json=pending,
        pending_draft_revision=3,
        pending_draft_hash=pending["draft_hash"],
        pending_draft_sent_at=None,
        pending_send_claim_token=None,
        pending_send_claim_status=None,
    )
    _install(task, monkeypatch)

    result = asyncio.run(
        NegotiationSummaryService().build_1688_summary(task_id=45, telegram_user_id=42)
    )

    assert "Готов черновик ответа поставщику — проверь и отправь: /reply 45." in (
        result.telegram_text
    )


def test_client_supplier_renderers_strip_siteid_prefix() -> None:
    bare = "若伦箱包工厂"
    task = _task()
    assert bot_module._supplier_text(task) == bare
    assert watch_supplier_name_for_task(task) == bare
    named = _task(supplier_name="cnalichn若伦箱包工厂", supplier_chat_url="")
    assert bot_module._supplier_text(named) == bare
    assert watch_supplier_name_for_task(named) == bare
