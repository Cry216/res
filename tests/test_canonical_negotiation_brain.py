from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.bot.deal_brief import format_1688_deal_brief
from app.bot.negotiation_1688 import format_check_1688_reply_result
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.domain.negotiation_memory import (
    NegotiationMemory,
    NegotiationRequirement,
    parse_negotiation_memory,
)
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    _conversation_supplier_candidates,
    _incoming_supplier_candidates,
    _message_hash,
    _trusted_supplier_snapshot_id,
)
from app.services.negotiation_brain_service import (
    CanonicalDraftQuestionSelection,
    CanonicalDraftWording,
    CanonicalNegotiationBrain,
    assemble_canonical_draft_wording,
    build_canonical_draft_guard_plan,
    build_negotiation_observation,
    validate_canonical_draft_contract,
)
from app.services.negotiation_reply_analyzer import (
    NegotiationReplyAnalysis,
    NegotiationReplyAnalyzer,
)
from app.services.supplier_chat.translation_service import TranslationResult, TranslationService


TASK8_SENT_ZH = (
    "您好，我对这个产品感兴趣，可以提供包装尺寸、毛重和每箱数量吗？"
    "另外发货时间和运费如何计算？谢谢。"
)

TASK9_SENT_ZH = (
    "您好，我对这个产品感兴趣，请问如果订购20个，价格是多少？\n"
    "可以提供包装尺寸、毛重和每箱数量、材质和可选颜色/尺寸吗？\n"
    "另外生产周期多久，发货时间和运费如何计算？谢谢。"
)
TASK9_ORIGINAL_REQUIREMENT = (
    "Нужна прямая доставка в Казахстан, отдельная коробка для каждой пары, "
    "таблица размеров и защитная упаковка для международной перевозки."
)
TASK9_SUPPLIER_1 = (
    "如果您采购20双，每双单价给您108元。 "
    "装箱后会给您提供包装箱尺寸和重量。 现货批发，24小时内发货"
)
TASK9_SUPPLIER_2 = "免运费到广东省或者浙江省"
TASK9_BROWSER_TRANSLATION_1 = (
    "Если вы приобретете 20 пар, цена за одну пару составит 108 юаней."
)
TASK9_BROWSER_TRANSLATION_2 = "Бесплатная доставка в провинции Гуандун или Чжэцзян."
TASK9_POLLUTION = (
    "￥",
    "满169可用",
    "有效期 2026-08-01 至 2026-08-31",
    "优惠券已自动领取，请尽快使用",
    "1件起批",
    "任意界面噪声XYZ",
)


def _observation(*, actor: str, origin: str, text: str, translation_ru: str | None = None):
    observation = build_negotiation_observation(
        actor=actor,
        origin=origin,
        raw_text=text,
        translation_ru=translation_ru,
        translation_source="test" if translation_ru else None,
        translation_status="accepted" if translation_ru else None,
    )
    assert observation is not None
    return observation


def _task8_state(*, original_requirement: str | None = None):
    translator = TranslationService()
    observations = [
        _observation(actor="buyer", origin="sent_buyer_question", text=TASK8_SENT_ZH),
        _observation(
            actor="supplier",
            origin="supplier_reply",
            text="48小时",
            translation_ru=translator.translate_supplier_message("48小时").translated_text,
        ),
        _observation(
            actor="supplier",
            origin="supplier_reply",
            text="一般当天发货的",
            translation_ru=translator.translate_supplier_message("一般当天发货的").translated_text,
        ),
    ]
    if original_requirement:
        observations.insert(
            0,
            _observation(
                actor="buyer",
                origin="original_buyer_requirement",
                text=original_requirement,
            ),
        )
    return CanonicalNegotiationBrain().ingest(
        task_id=8,
        previous_state=None,
        observations=observations,
    ).state


def _requirements(state):
    return {(item.origin, item.semantic_key): item for item in state.requirements}


def _facts(state):
    return {item.semantic_key: item for item in state.supplier_facts}


def _task9_revision3(state):
    pending_draft = state.pending_draft
    return replace(
        state,
        revision=3,
        pending_draft=(
            replace(pending_draft, based_on_state_revision=3)
            if pending_draft is not None
            else None
        ),
    )


def test_task8_dispatch_is_confirmed_once_and_not_reasked() -> None:
    state = _task8_state()
    facts = _facts(state)
    requirements = _requirements(state)

    assert facts["lead_time"].status == "confirmed"
    assert facts["lead_time"].normalized_value == {
        "usual_dispatch": "same_day",
        "maximum_hours": 48,
    }
    assert facts["lead_time"].raw_value == ["48小时", "一般当天发货的"]
    assert requirements[("sent_buyer_question", "lead_time")].status == "confirmed"
    assert not any(
        item.semantic_key == "lead_time" and item.status == "unresolved"
        for item in state.requirements
    )
    assert "发货时间" not in state.pending_draft.chinese


def test_task8_keeps_actual_unanswered_questions_and_does_not_invent_delivery_facts() -> None:
    state = _task8_state()
    requirements = _requirements(state)
    fact_keys = set(_facts(state))

    for semantic_key in (
        "box_dimensions",
        "carton_weight",
        "pieces_per_box",
        "freight_calculation",
    ):
        assert requirements[("sent_buyer_question", semantic_key)].status == "unresolved"
    assert "freight_calculation" not in fact_keys
    assert "direct_kazakhstan_shipping" not in fact_keys
    assert "shipping" not in fact_keys


def test_original_requirement_not_sent_is_not_asked_not_supplier_unanswered() -> None:
    state = _task8_state(
        original_requirement="Нужна прямая доставка в Казахстан и защитная упаковка."
    )
    requirements = _requirements(state)

    direct = requirements[("original_buyer_requirement", "direct_kazakhstan_shipping")]
    protective = requirements[("original_buyer_requirement", "protective_packaging")]
    assert direct.relevant is True and direct.asked_to_supplier is False
    assert protective.relevant is True and protective.asked_to_supplier is False
    assert direct.status == protective.status == "not_asked"


@pytest.mark.parametrize(
    ("actor", "origin", "text"),
    (
        ("buyer", "original_buyer_requirement", "Нужно 100 pieces."),
        ("system", "product_metadata", "Product quantity: 100 pieces."),
        ("system", "internal_default", "Default quantity: 100 pieces."),
    ),
)
def test_non_supplier_values_never_become_supplier_confirmed_facts(
    actor: str,
    origin: str,
    text: str,
) -> None:
    state = CanonicalNegotiationBrain().ingest(
        task_id=1,
        previous_state=None,
        observations=[_observation(actor=actor, origin=origin, text=text)],
    ).state

    assert state.supplier_facts == []
    assert state.quantity_context is None


def test_asked_question_without_answer_transitions_to_confirmed() -> None:
    brain = CanonicalNegotiationBrain()
    asked = _observation(actor="buyer", origin="sent_buyer_question", text="发货时间？")
    first = brain.ingest(task_id=3, previous_state=None, observations=[asked]).state
    assert _requirements(first)[("sent_buyer_question", "lead_time")].status == "unresolved"

    answer = _observation(actor="supplier", origin="supplier_reply", text="48小时")
    second = brain.ingest(task_id=3, previous_state=first, observations=[asked, answer]).state
    assert _requirements(second)[("sent_buyer_question", "lead_time")].status == "confirmed"
    assert second.revision == first.revision + 1


def test_vague_supplier_answer_is_partial() -> None:
    state = CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=None,
        observations=[
            _observation(actor="buyer", origin="sent_buyer_question", text="运费如何计算？"),
            _observation(actor="supplier", origin="supplier_reply", text="运费要看情况"),
        ],
    ).state

    requirement = _requirements(state)[("sent_buyer_question", "freight_calculation")]
    assert requirement.status == "partially_answered"
    assert _facts(state)["freight_calculation"].status == "partially_answered"


def test_conflicting_later_supplier_answer_is_preserved() -> None:
    brain = CanonicalNegotiationBrain()
    asked = _observation(actor="buyer", origin="sent_buyer_question", text="发货时间？")
    first_answer = _observation(actor="supplier", origin="supplier_reply", text="48小时")
    first = brain.ingest(
        task_id=5,
        previous_state=None,
        observations=[asked, first_answer],
    ).state
    later_answer = _observation(actor="supplier", origin="supplier_reply", text="72小时")
    second = brain.ingest(
        task_id=5,
        previous_state=first,
        observations=[asked, first_answer, later_answer],
    ).state

    assert _facts(second)["lead_time"].status == "contradicted"
    assert _requirements(second)[("sent_buyer_question", "lead_time")].status == "contradicted"
    assert second.state_conflicts[0].existing_value == {"maximum_hours": 48}
    assert second.state_conflicts[0].incoming_value == {"maximum_hours": 72}

    third = brain.ingest(
        task_id=5,
        previous_state=second,
        observations=[asked, first_answer, later_answer],
    ).state
    assert third.to_dict() == second.to_dict()
    assert third.revision == second.revision
    assert third.state_conflicts[0].evidence_ids == tuple(
        sorted(set(third.state_conflicts[0].evidence_ids))
    )


def test_opposite_shipping_answers_are_scoped_to_their_supplier_clauses() -> None:
    state = CanonicalNegotiationBrain().ingest(
        task_id=81,
        previous_state=None,
        observations=[
            _observation(
                actor="buyer",
                origin="original_buyer_requirement",
                text="Kazakhstan or China forwarder shipping",
            ),
            _observation(
                actor="supplier",
                origin="supplier_reply",
                text="不能直接发到哈萨克斯坦，可以发到你们中国货代仓库。",
            ),
        ],
    ).state

    facts = _facts(state)
    assert facts["direct_kazakhstan_shipping"].normalized_value is False
    assert facts["china_forwarder_shipping"].normalized_value is True


def test_same_observation_is_idempotent() -> None:
    brain = CanonicalNegotiationBrain()
    observations = [
        _observation(actor="buyer", origin="sent_buyer_question", text="发货时间？"),
        _observation(actor="supplier", origin="supplier_reply", text="48小时"),
    ]
    first = brain.ingest(task_id=6, previous_state=None, observations=observations).state
    second = brain.ingest(task_id=6, previous_state=first, observations=observations).state

    assert second.to_dict() == first.to_dict()
    assert second.revision == first.revision
    assert len(second.observations) == 2
    assert len(second.supplier_facts) == 1
    assert len(second.supplier_facts[0].evidence_ids) == 1


def test_task8_repeated_ingest_is_strictly_serialized_idempotent() -> None:
    brain = CanonicalNegotiationBrain()
    first = _task8_state(
        original_requirement="Нужна прямая доставка в Казахстан и защитная упаковка."
    )
    second = brain.ingest(
        task_id=8,
        previous_state=first,
        observations=first.observations,
    ).state

    assert second.to_dict() == first.to_dict()
    assert second.revision == first.revision
    assert second.pending_draft == first.pending_draft
    assert all(
        item.evidence_ids == tuple(sorted(set(item.evidence_ids)))
        for item in [*second.requirements, *second.supplier_facts, *second.state_conflicts]
    )
    confirmed = {item.requirement_id for item in second.requirements if item.status == "confirmed"}
    unresolved = {
        item.requirement_id
        for item in second.requirements
        if item.status in {"unresolved", "partially_answered"}
    }
    assert confirmed.isdisjoint(unresolved)


def test_repeated_supplier_observation_ingestion_keeps_one_observation() -> None:
    brain = CanonicalNegotiationBrain()
    supplier = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text="48小时",
        order=2,
        source_hash="supplier-message-hash",
    )
    assert supplier is not None

    first = brain.ingest(task_id=9, previous_state=None, observations=[supplier]).state
    second = brain.ingest(task_id=9, previous_state=first, observations=[supplier]).state

    assert [item.raw_text for item in second.observations].count("48小时") == 1
    assert second.to_dict() == first.to_dict()


def test_raw_chinese_and_translation_are_separate_observation_fields() -> None:
    state = _task8_state()
    supplier = [item for item in state.observations if item.actor == "supplier"]

    assert [item.raw_text for item in supplier].count("48小时") == 1
    assert [item.raw_text for item in supplier].count("一般当天发货的") == 1
    assert supplier[0].translation_ru == "48 часов."
    assert supplier[0].normalized_text == "48小时"
    assert "48 часов" not in _facts(state)["lead_time"].raw_value


def test_canonical_formatter_is_projection_and_omits_empty_risk_filler() -> None:
    state = _task8_state(
        original_requirement="Нужна прямая доставка в Казахстан и защитная упаковка."
    )
    text = format_1688_deal_brief(SimpleNamespace(task_id=8, canonical_state=state))

    assert text.count("🇨🇳 48小时") == 1
    assert "48 часов." in text
    assert "Срок отправки: обычно в день заказа, заявленный предел — до 48 часов." in text
    assert "Условия доставки" not in text
    assert "Срок производства/отправки" not in text.split("Что ещё нужно уточнить:", 1)[1].split("\n\n", 1)[0]
    assert "Ещё не спрашивали:" in text
    assert "Риски:" not in text
    assert "Явных рисков" not in text


def test_canonical_formatter_hides_browser_translation_fallback_by_provenance() -> None:
    browser_translation_1 = "Если купить 20 пар, цена — 108 юаней за пару."
    browser_translation_2 = "Бесплатная доставка в Гуандун или Чжэцзян."

    def supplier_observation(
        text: str,
        *,
        translation_ru: str,
        source_kind: str,
        order: int,
    ):
        observation = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=text,
            translation_ru=translation_ru,
            translation_source="test",
            translation_status="accepted",
            source_hash=_message_hash(text),
            source_kind=source_kind,
            order=order,
        )
        assert observation is not None
        return observation

    originals = [
        supplier_observation(
            TASK9_SUPPLIER_1,
            translation_ru="Перевод поставщика 1.",
            source_kind="browser_chat_reader",
            order=1,
        ),
        supplier_observation(
            TASK9_SUPPLIER_2,
            translation_ru="Перевод поставщика 2.",
            source_kind="browser_chat_reader",
            order=3,
        ),
    ]
    generic_fallbacks = [
        supplier_observation(
            browser_translation_1,
            translation_ru=browser_translation_1,
            source_kind="browser_chat_reader",
            order=2,
        ),
        supplier_observation(
            browser_translation_2,
            translation_ru=browser_translation_2,
            source_kind="browser_chat_reader",
            order=4,
        ),
    ]
    previous = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=[*originals, *generic_fallbacks],
    ).state
    fallback_with_provenance = [
        supplier_observation(
            browser_translation_1,
            translation_ru=browser_translation_1,
            source_kind="browser_translation_fallback",
            order=2,
        ),
        supplier_observation(
            browser_translation_2,
            translation_ru=browser_translation_2,
            source_kind="browser_translation_fallback",
            order=4,
        ),
    ]
    refreshed = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=[*originals, *fallback_with_provenance],
    )
    state = refreshed.state

    assert refreshed.semantic_changed is False
    assert state.revision == previous.revision
    assert all(
        item.source_kind == "browser_translation_fallback"
        for item in state.observations
        if item.raw_text in {browser_translation_1, browser_translation_2}
    )
    text = format_1688_deal_brief(SimpleNamespace(task_id=9, canonical_state=state))
    response_block, translation_block = text.split("Перевод:\n", 1)

    assert response_block.count(f"🇨🇳 {TASK9_SUPPLIER_1}") == 1
    assert response_block.count(f"🇨🇳 {TASK9_SUPPLIER_2}") == 1
    assert browser_translation_1 not in response_block
    assert browser_translation_2 not in response_block
    assert translation_block.count("🇷🇺 Перевод поставщика 1.") == 1
    assert translation_block.count("🇷🇺 Перевод поставщика 2.") == 1
    assert browser_translation_1 not in translation_block
    assert browser_translation_2 not in translation_block
    assert "Валюта: CNY." in text
    assert "Объём расчёта: 20 пар." in text
    assert "{'amount': 20" not in text


def test_draft_uses_only_canonical_remaining_requirements() -> None:
    state = _task8_state()
    draft = state.pending_draft
    assert draft is not None
    assert "包装/纸箱尺寸" in draft.chinese
    assert "每箱毛重" in draft.chinese
    assert "每箱数量" in draft.chinese
    assert "运费如何计算" in draft.chinese
    assert "发货时间" not in draft.chinese
    assert draft.based_on_state_revision == state.revision


def test_v1_memory_parses_without_promoting_own_message_quantity() -> None:
    v1 = parse_negotiation_memory(
        {
            "quantity_context": "100 pieces",
            "evidence": {
                "quantity_context": [
                    {
                        "value": "100 pieces",
                        "source": "own_message",
                        "text": "Need 100 pieces",
                        "confidence": 0.9,
                    }
                ]
            },
        }
    )
    assert v1.schema_version == 1
    assert v1.quantity_context == "100 pieces"
    assert v1.supplier_facts == []

    migrated = CanonicalNegotiationBrain().ingest(
        task_id=7,
        previous_state=v1,
        observations=[_observation(actor="buyer", origin="original_buyer_requirement", text="Need 100 pieces")],
    ).state
    assert migrated.schema_version == 2
    assert migrated.quantity_context is None
    assert migrated.supplier_facts == []


class _FakeBrowser:
    def __init__(self, result: BrowserChatReadResult) -> None:
        self.result = result

    async def read_chat_messages(self, **kwargs):
        del kwargs
        return self.result

    async def close_browser(self, **kwargs):
        del kwargs
        return True

    async def send_message(self, **kwargs):
        del kwargs
        raise AssertionError("reply check must never send a supplier message")


class _FakeTranslation:
    _translations = {
        "48小时": "48 часов.",
        "一般当天发货的": "Обычно отправляем в тот же день.",
        "48小时 一般当天发货的": "48 часов. Обычно отправляем в тот же день.",
    }

    async def translate_supplier_message_async(self, text: str) -> TranslationResult:
        return TranslationResult(self._translations.get(" ".join(text.split()), ""), "", [])

    def translate_supplier_message(self, text: str) -> TranslationResult:
        return TranslationResult(self._translations.get(" ".join(text.split()), ""), "", [])

    async def translate_chinese_draft_to_russian_async(self, text: str) -> TranslationResult:
        return TranslationResult(f"Russian preview: {text}", "", [])


def _structured_wording_for_slots(slots) -> CanonicalDraftWording:
    return CanonicalDraftWording(
        questions=tuple(
            CanonicalDraftQuestionSelection(
                requirement_id=slot.requirement_id,
                variant_id=next(
                    (
                        variant.variant_id
                        for variant in slot.variants
                        if variant.variant_id.endswith(":natural_1")
                    ),
                    slot.variants[0].variant_id,
                ),
            )
            for slot in slots
        )
    )


class _WrongShadowAnalyzer:
    def __init__(self) -> None:
        self.analyze_calls = 0
        self.rewrite_calls: list[dict] = []

    async def analyze(self, **kwargs) -> NegotiationReplyAnalysis:
        self.analyze_calls += 1
        del kwargs
        return NegotiationReplyAnalysis(
            supplier_reply_summary_ru="WRONG SHADOW SUMMARY",
            extracted_facts={"shipping": "一般当天发货的"},
            missing_info=["lead_time"],
            risk_notes=["WRONG SHADOW RISK"],
            deal_score=1,
            confidence=0.1,
            decision="bad",
            reasoning_summary="WRONG SHADOW REASON",
            recommended_next_step_ru="WRONG SHADOW RECOMMENDATION",
            chinese_draft_reply="请再次确认发货时间。",
        )

    async def rewrite_canonical_draft(self, **kwargs) -> CanonicalDraftWording:
        self.rewrite_calls.append(kwargs)
        return CanonicalDraftWording(
            questions=(
                CanonicalDraftQuestionSelection(
                    requirement_id="requirement:sent_buyer_question:lead_time",
                    variant_id="lead_time:canonical",
                ),
            ),
        )


class _Task9GuardedDraftAnalyzer:
    def __init__(self) -> None:
        self.analyze_calls = 0
        self.rewrite_calls: list[dict] = []

    async def analyze(self, **kwargs) -> NegotiationReplyAnalysis:
        self.analyze_calls += 1
        del kwargs
        return NegotiationReplyAnalysis(
            supplier_reply_summary_ru="AI summary must not replace canonical facts.",
            extracted_facts={"price": "1 CNY", "shipping": "unknown"},
            missing_info=["unit_price"],
            risk_notes=["AI-only risk"],
            deal_score=1,
            confidence=0.1,
            decision="BAD_DEAL",
            reasoning_summary="AI-only reasoning",
            recommended_next_step_ru="AI-only recommendation",
            chinese_draft_reply="legacy draft must never drive /check",
        )

    async def rewrite_canonical_draft(self, **kwargs) -> CanonicalDraftWording:
        self.rewrite_calls.append(kwargs)
        return _structured_wording_for_slots(kwargs["question_slots"])


class _SequentialTask9GuardedDraftAnalyzer(_Task9GuardedDraftAnalyzer):
    alternate_draft = "an alternative wording candidate that must not be used"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def rewrite_canonical_draft(self, **kwargs) -> CanonicalDraftWording:
        self.calls += 1
        return await super().rewrite_canonical_draft(**kwargs)


class _FailingDraftAnalyzer:
    async def rewrite_canonical_draft(self, **kwargs) -> CanonicalDraftWording:
        del kwargs
        raise RuntimeError("analyzer unavailable")


class _FallbackDraftAnalyzer:
    async def rewrite_canonical_draft(self, **kwargs) -> str | None:
        del kwargs
        return None


class _FreeFormDraftAnalyzer:
    async def rewrite_canonical_draft(self, **kwargs) -> object:
        del kwargs
        return {
            "questions": [],
            "free_form_text": "108元我们可以接受。",
        }


def _trusted_no_new_reply_fixture(*, task_id: int) -> tuple[SimpleNamespace, BrowserChatReadResult]:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        f"def_cbu_web_im/?offerId={task_id}&touid=Supplier{task_id}"
    )
    own = BrowserChatMessageCandidate(
        text="请问发货时间是多少？",
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
        owner_message_id="buyer-question",
        timestamp="2026-08-26T09:00:00+00:00",
        frame_role="conversation",
        owner_kind="conversational_message",
    )
    supplier = BrowserChatMessageCandidate(
        text="一般当天发货的",
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
        owner_message_id="supplier-answer",
        timestamp="2026-08-26T09:01:00+00:00",
        frame_role="conversation",
        owner_kind="conversational_message",
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, supplier],
        latest_supplier_messages=[supplier],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=task_id,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        product_url=f"https://detail.1688.com/offer/{task_id}.html",
        supplier_url=f"https://detail.1688.com/offer/{task_id}.html",
        conditions="需要确认发货时间。",
        sent_message_ru=None,
        sent_message_zh=own.text,
        negotiation_memory_json=None,
        last_check_result_json={"last_seen_supplier_message_hash": _message_hash(supplier.text)},
        last_supplier_messages_json=None,
    )
    return task, read_result


def _run_trusted_no_new_reply_check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    analyzer: object,
    task_id: int,
) -> tuple[object, list[dict], list[dict], list[dict]]:
    task, read_result = _trusted_no_new_reply_fixture(task_id=task_id)
    saved_checks: list[dict] = []
    saved_pending: list[dict] = []
    audit_payloads: list[dict] = []

    async def load_task(*, task_id: int):
        assert task_id == task.task_id
        return task

    async def save_state(**kwargs):
        return kwargs["memory"]

    async def save_check(**kwargs):
        saved_checks.append(kwargs["check_result"])
        return True

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return kwargs

    monkeypatch.setattr("app.services.check_1688_reply_service.get_negotiation_task", load_task)
    outcome = asyncio.run(
        Check1688ReplyService(
            browser_controller=_FakeBrowser(read_result),
            analyzer=analyzer,
            translation_service=_FakeTranslation(),
            negotiation_memory_saver=save_state,
            check_context_saver=save_check,
            suggested_reply_saver=save_pending,
            audit_writer=audit_payloads.append,
        ).check_reply(task_id=task.task_id, telegram_user_id=44)
    )
    return outcome, saved_checks, saved_pending, audit_payloads


def _canonical_observations_for_buyer_history(
    *,
    messages: list[BrowserChatMessageCandidate],
    sent_message_zh: str | None,
):
    service = Check1688ReplyService(
        translation_service=TranslationService(),
        audit_writer=lambda payload: None,
    )
    return service._canonical_observations(
        task=SimpleNamespace(
            conditions=None,
            sent_message_ru=None,
            sent_message_zh=sent_message_zh,
        ),
        read_result=BrowserChatReadResult(
            success=True,
            messages=messages,
            latest_supplier_messages=[],
        ),
        incoming_candidates=[],
        combined_translation_ru=None,
        translation_status="ok",
    )


def test_browser_translation_markers_are_excluded_from_supplier_candidates_and_snapshot_payload() -> None:
    original = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_1,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    browser_translation = BrowserChatMessageCandidate(
        text="Если купить 20 пар, цена — 108 юаней за пару.",
        sender_guess="supplier",
        sender_reason="incoming|browser_translation_fallback",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
    )
    genuine_russian = BrowserChatMessageCandidate(
        text="Спасибо, партия уже готова к отгрузке.",
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=3,
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[original, browser_translation, genuine_russian],
        latest_supplier_messages=[original, browser_translation, genuine_russian],
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    service = Check1688ReplyService(
        translation_service=TranslationService(),
        audit_writer=lambda payload: None,
    )
    incoming = _incoming_supplier_candidates(read_result)
    conversation = _conversation_supplier_candidates(read_result)

    assert [candidate.text for candidate in incoming] == [original.text, genuine_russian.text]
    assert [candidate.text for candidate in conversation] == [original.text, genuine_russian.text]
    assert browser_translation.text not in [candidate.text for candidate in conversation]
    snapshot_with_marker = _trusted_supplier_snapshot_id(
        read_result=read_result,
        supplier_candidates=conversation,
        source_scope="task:9:central_conversation",
    )
    clean_result = BrowserChatReadResult(
        success=True,
        messages=[original, genuine_russian],
        latest_supplier_messages=[original, genuine_russian],
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    snapshot_without_marker = _trusted_supplier_snapshot_id(
        read_result=clean_result,
        supplier_candidates=_conversation_supplier_candidates(clean_result),
        source_scope="task:9:central_conversation",
    )

    observations = service._canonical_observations(
        task=SimpleNamespace(task_id=9, conditions=None, sent_message_ru=None, sent_message_zh=None),
        read_result=read_result,
        incoming_candidates=incoming,
        combined_translation_ru=None,
        translation_status="not_run",
    )

    assert snapshot_with_marker == snapshot_without_marker, (
        [(candidate.text, candidate.dom_order, candidate.sender_reason) for candidate in conversation],
        [
            (candidate.text, candidate.dom_order, candidate.sender_reason)
            for candidate in _conversation_supplier_candidates(clean_result)
        ],
    )
    assert [item.raw_text for item in observations if item.actor == "supplier"] == [
        original.text,
        genuine_russian.text,
    ]
    assert not any(item.raw_text == browser_translation.text for item in observations)


def test_history_and_task_metadata_for_same_sent_message_become_one_observation() -> None:
    history = BrowserChatMessageCandidate(
        text=TASK8_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=7,
    )

    observations = _canonical_observations_for_buyer_history(
        messages=[history],
        sent_message_zh=TASK8_SENT_ZH,
    )
    sent = [item for item in observations if item.origin == "sent_buyer_question"]

    assert len(sent) == 1
    assert sent[0].raw_text == TASK8_SENT_ZH


def test_identical_buyer_messages_at_different_positions_remain_distinct() -> None:
    messages = [
        BrowserChatMessageCandidate(
            text=TASK8_SENT_ZH,
            sender_guess="user",
            candidate_zone="central_chat",
            message_type="message",
            timestamp="2026-08-24T10:00:00+00:00",
            dom_order=3,
        ),
        BrowserChatMessageCandidate(
            text=TASK8_SENT_ZH,
            sender_guess="user",
            candidate_zone="central_chat",
            message_type="message",
            timestamp="2026-08-24T10:05:00+00:00",
            dom_order=9,
        ),
    ]

    observations = _canonical_observations_for_buyer_history(
        messages=messages,
        sent_message_zh=TASK8_SENT_ZH,
    )
    sent = [item for item in observations if item.origin == "sent_buyer_question"]

    assert len(sent) == 2
    assert len({item.observation_id for item in sent}) == 2
    assert all(item.order is not None for item in sent)
    assert sent[0].order < sent[1].order


def test_cross_source_dedup_preserves_richer_history_provenance() -> None:
    history = BrowserChatMessageCandidate(
        text=TASK8_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        timestamp="2026-08-24T10:00:00+00:00",
        dom_order=7,
    )

    observations = _canonical_observations_for_buyer_history(
        messages=[history],
        sent_message_zh=TASK8_SENT_ZH,
    )
    sent = [item for item in observations if item.origin == "sent_buyer_question"]

    assert len(sent) == 1
    assert sent[0].observed_at is not None
    assert sent[0].observed_at.isoformat() == "2026-08-24T10:00:00+00:00"
    assert sent[0].order is not None


def test_primary_check_uses_canonical_state_and_keeps_pending_sender_shape(monkeypatch) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=789&touid=SupplierX"
    )
    own = BrowserChatMessageCandidate(
        text=TASK8_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    supplier_1 = BrowserChatMessageCandidate(
        text="48小时",
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
    )
    supplier_2 = BrowserChatMessageCandidate(
        text="一般当天发货的",
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=3,
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, supplier_1, supplier_2],
        latest_supplier_messages=[supplier_1, supplier_2],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=8,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        product_url="https://detail.1688.com/offer/789.html",
        supplier_url="https://detail.1688.com/offer/789.html",
        conditions="Нужна прямая доставка в Казахстан и защитная упаковка.",
        sent_message_ru=None,
        sent_message_zh=TASK8_SENT_ZH,
        negotiation_memory_json=None,
        last_check_result_json=None,
        last_supplier_messages_json=None,
    )

    async def load_task(*, task_id: int):
        assert task_id == 8
        return task

    saved_states = []
    saved_checks = []
    saved_pending = []

    async def save_state(**kwargs):
        saved_states.append(kwargs)
        task.negotiation_memory_json = kwargs["memory"].to_dict()
        return kwargs["memory"]

    async def save_check(**kwargs):
        saved_checks.append(kwargs)
        task.last_check_result_json = kwargs["check_result"]
        return True

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return {"suggested_reply_text": kwargs["suggested_reply_text"], "draft_revision": 1}

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task",
        load_task,
    )
    analyzer = _WrongShadowAnalyzer()
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(read_result),
        analyzer=analyzer,
        translation_service=_FakeTranslation(),
        negotiation_memory_saver=save_state,
        check_context_saver=save_check,
        suggested_reply_saver=save_pending,
        audit_writer=lambda payload: None,
    )

    outcome = asyncio.run(service.check_reply(task_id=8, telegram_user_id=44))

    assert outcome.final_result == "reply_found"
    assert outcome.canonical_state is not None
    assert outcome.canonical_state.schema_version == 2
    assert outcome.canonical_state.revision == 1
    raw_observations = [
        (item.actor, item.raw_text) for item in outcome.canonical_state.observations
    ]
    assert raw_observations.count(("buyer", TASK8_SENT_ZH)) == 1
    assert raw_observations.count(("supplier", "48小时")) == 1
    assert raw_observations.count(("supplier", "一般当天发货的")) == 1
    assert outcome.missing_fields == (
        "box_dimensions",
        "carton_weight",
        "pieces_per_box",
        "freight_calculation",
        "direct_kazakhstan_shipping",
        "protective_packaging",
    )
    assert "lead_time" not in outcome.missing_fields
    assert outcome.risk_notes == ()
    assert "WRONG SHADOW" not in (outcome.summary_ru or "")
    assert "发货时间" not in (outcome.suggested_reply_zh or "")
    assert outcome.suggested_reply_status == "canonical_contract_fallback"
    assert analyzer.analyze_calls == 0
    assert len(analyzer.rewrite_calls) == 1
    assert outcome.draft_preview_status == "available"
    formatted = format_check_1688_reply_result(outcome)
    assert formatted.startswith("Поставщик ответил — заявка #8")
    assert outcome.suggested_reply_zh in formatted
    assert outcome.draft_preview_ru in formatted

    assert len(saved_states) == 1
    assert len(saved_checks) == 1
    assert saved_checks[0]["check_result"]["canonical_schema_version"] == 2
    assert saved_checks[0]["check_result"]["canonical_state_revision"] == 1
    assert saved_checks[0]["check_result"]["missing_info"] == list(outcome.missing_fields)
    assert saved_checks[0]["check_result"]["canonical_shadow_comparison"]["canonical_contract_valid"] is False
    assert saved_checks[0]["check_result"]["chinese_draft_reply"] == outcome.suggested_reply_zh

    assert len(saved_pending) == 1
    pending_call = saved_pending[0]
    assert pending_call["task_id"] == 8
    assert pending_call["telegram_user_id"] == 44
    assert pending_call["suggested_reply_text"] == outcome.suggested_reply_zh
    assert pending_call["supplier_message_hash"] == outcome.newest_incoming_hash
    assert pending_call["supplier_reply_text"] == "48小时\n一般当天发货的"

    no_new = asyncio.run(service.check_reply(task_id=8, telegram_user_id=44))

    assert no_new.final_result == "no_new_reply"
    assert no_new.canonical_state is not None
    assert no_new.canonical_state.to_dict() == outcome.canonical_state.to_dict()
    assert "lead_time" not in no_new.missing_fields
    assert "发货时间" not in (no_new.suggested_reply_zh or "")
    rendered = format_check_1688_reply_result(no_new)
    assert rendered.startswith(
        "Новых ответов после последней проверки нет.\nПоказываю актуальный разбор переговоров."
    )
    assert "Поставщик ответил — заявка #8" not in rendered
    assert "48 часов." in rendered
    assert "обычно в день заказа, заявленный предел — до 48 часов" in rendered
    assert len(saved_states) == 2
    assert len(saved_checks) == 2
    assert len(saved_pending) == 1


def test_primary_check_uses_canonical_fallback_when_analyzer_fails(monkeypatch) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=790&touid=SupplierFallback"
    )
    own = BrowserChatMessageCandidate(
        text=TASK8_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    supplier = BrowserChatMessageCandidate(
        text="48小时",
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, supplier],
        latest_supplier_messages=[supplier],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=10,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        product_url="https://detail.1688.com/offer/790.html",
        supplier_url="https://detail.1688.com/offer/790.html",
        conditions="Нужна прямая доставка в Казахстан и защитная упаковка.",
        sent_message_ru=None,
        sent_message_zh=TASK8_SENT_ZH,
        negotiation_memory_json=None,
        last_check_result_json=None,
        last_supplier_messages_json=None,
    )

    async def load_task(*, task_id: int):
        assert task_id == 10
        return task

    saved_pending = []

    async def save_state(**kwargs):
        task.negotiation_memory_json = kwargs["memory"].to_dict()
        return kwargs["memory"]

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return {"suggested_reply_text": kwargs["suggested_reply_text"]}

    class SupplierOnlyTranslation:
        async def translate_supplier_message_async(self, text: str) -> TranslationResult:
            assert text == "48小时"
            return TranslationResult("48 часов.", "", [])

        def translate_supplier_message(self, text: str) -> TranslationResult:
            assert text == "48小时"
            return TranslationResult("48 часов.", "", [])

    class FailingAnalyzer:
        async def rewrite_canonical_draft(self, **kwargs) -> str:
            del kwargs
            raise RuntimeError("analyzer unavailable")

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task",
        load_task,
    )
    outcome = asyncio.run(
        Check1688ReplyService(
            browser_controller=_FakeBrowser(read_result),
            analyzer=FailingAnalyzer(),
            translation_service=SupplierOnlyTranslation(),
            negotiation_memory_saver=save_state,
            suggested_reply_saver=save_pending,
            audit_writer=lambda payload: None,
        ).check_reply(task_id=10, telegram_user_id=44)
    )

    assert outcome.final_result == "reply_found"
    assert outcome.canonical_state is not None
    assert outcome.suggested_reply_status == "wording_failed_canonical_fallback"
    assert outcome.suggested_reply_failed is True
    assert outcome.suggested_reply_zh == outcome.canonical_state.pending_draft.chinese
    assert outcome.draft_preview_status == "unavailable"
    assert outcome.draft_preview_ru is None
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh
    rendered = format_check_1688_reply_result(outcome)
    assert outcome.suggested_reply_zh in rendered
    assert "Русский предварительный перевод недоступен." in rendered


def _task9_fresh_observations(
    *,
    extra_supplier_text: str | None = None,
    authoritative: bool = True,
    include_browser_translations: bool = False,
):
    own = BrowserChatMessageCandidate(
        text=TASK9_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    supplier_messages = [
        BrowserChatMessageCandidate(
            text=TASK9_SUPPLIER_1,
            sender_guess="supplier",
            candidate_zone="central_chat",
            message_type="message",
            dom_order=2,
        ),
    ]
    if include_browser_translations:
        supplier_messages.append(
            BrowserChatMessageCandidate(
                text=TASK9_BROWSER_TRANSLATION_1,
                sender_guess="supplier",
                sender_reason="incoming|browser_translation_fallback",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=3,
            )
        )
    supplier_messages.append(
        BrowserChatMessageCandidate(
            text=TASK9_SUPPLIER_2,
            sender_guess="supplier",
            candidate_zone="central_chat",
            message_type="message",
            dom_order=4 if include_browser_translations else 3,
        )
    )
    if include_browser_translations:
        supplier_messages.append(
            BrowserChatMessageCandidate(
                text=TASK9_BROWSER_TRANSLATION_2,
                sender_guess="supplier",
                sender_reason="incoming|browser_translation_fallback",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=5,
            )
        )
    if extra_supplier_text:
        supplier_messages.append(
            BrowserChatMessageCandidate(
                text=extra_supplier_text,
                sender_guess="supplier",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=6 if include_browser_translations else 4,
            )
        )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, *supplier_messages],
        latest_supplier_messages=supplier_messages,
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=authoritative,
        central_message_area_found=True,
    )
    service = Check1688ReplyService(
        translation_service=TranslationService(),
        audit_writer=lambda payload: None,
    )
    observations = service._canonical_observations(
        task=SimpleNamespace(
            task_id=9,
            conditions=TASK9_ORIGINAL_REQUIREMENT,
            sent_message_ru=None,
            sent_message_zh=TASK9_SENT_ZH,
        ),
        read_result=read_result,
        incoming_candidates=supplier_messages,
        combined_translation_ru=None,
        translation_status="ok",
    )
    return observations


def _task9_polluted_state():
    observations = [
        _observation(
            actor="buyer",
            origin="original_buyer_requirement",
            text=TASK9_ORIGINAL_REQUIREMENT,
        ),
        _observation(actor="buyer", origin="sent_buyer_question", text=TASK9_SENT_ZH),
        *[
            _observation(actor="supplier", origin="supplier_reply", text=text)
            for text in TASK9_POLLUTION
        ],
    ]
    return CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=observations,
    ).state


def _task9_reconciled_state():
    previous = _task9_polluted_state()
    current = _task9_fresh_observations()
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    return previous, current, state


def _task9_pre_phase_browser_translation_state():
    read_result = _task9_production_shape_read_result()
    service = Check1688ReplyService(
        translation_service=TranslationService(),
        audit_writer=lambda payload: None,
    )
    originals = service._canonical_observations(
        task=SimpleNamespace(
            task_id=9,
            conditions=TASK9_ORIGINAL_REQUIREMENT,
            sent_message_ru=None,
            sent_message_zh=TASK9_SENT_ZH,
        ),
        read_result=read_result,
        incoming_candidates=list(read_result.latest_supplier_messages),
        combined_translation_ru=None,
        translation_status="ok",
    )
    supplier_parents = {
        item.raw_text: item
        for item in originals
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    }
    pre_phase = [
        replace(
            observation,
            source_snapshot_id="pre_phase_1_4_snapshot",
        )
        if observation.actor == "supplier"
        else observation
        for observation in originals
    ]
    trusted_fallbacks = []
    for parent_text, translation_text, order in (
        (TASK9_SUPPLIER_1, TASK9_BROWSER_TRANSLATION_1, 3),
        (TASK9_SUPPLIER_2, TASK9_BROWSER_TRANSLATION_2, 5),
    ):
        parent = supplier_parents[parent_text]
        legacy = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=translation_text,
            source_hash=_message_hash(translation_text),
            source_kind="browser_chat_reader",
            source_scope=parent.source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id="pre_phase_1_4_snapshot",
            order=order,
        )
        trusted = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=translation_text,
            source_hash=_message_hash(translation_text),
            source_kind="browser_translation_fallback",
            source_scope=parent.source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=parent.source_snapshot_id,
            order=None,
            translation_for_observation_id=parent.observation_id,
        )
        assert legacy is not None and trusted is not None
        pre_phase.append(legacy)
        trusted_fallbacks.append(trusted)
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=pre_phase,
    ).state
    return _task9_revision3(state), [*originals, *trusted_fallbacks]


def _task9_malformed_translation_reconciliation_shape(*, include_linked_dom_fallbacks: bool = False):
    current = _task9_fresh_observations()
    supplier_parents = {
        item.raw_text: item
        for item in current
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    }
    source_scope = supplier_parents[TASK9_SUPPLIER_1].source_scope
    source_snapshot_id = supplier_parents[TASK9_SUPPLIER_1].source_snapshot_id
    assert source_scope and source_snapshot_id

    historical = [
        replace(item, source_snapshot_id="pre_phase_1_5a_snapshot")
        if item.actor == "supplier"
        else item
        for item in current
    ]
    trusted_fallbacks = []
    for parent_text, translation_text, first_order in (
        (TASK9_SUPPLIER_1, TASK9_BROWSER_TRANSLATION_1, 30),
        (TASK9_SUPPLIER_2, TASK9_BROWSER_TRANSLATION_2, 40),
    ):
        parent = supplier_parents[parent_text]
        for source_kind, order in (
            ("browser_translation_fallback", first_order),
            ("browser_translation_fallback", first_order + 1),
            ("browser_chat_reader", first_order + 2),
        ):
            malformed = build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=translation_text,
                source_hash=_message_hash(translation_text),
                source_kind=source_kind,
                source_scope=source_scope,
                source_trust="owner_validated_conversation_snapshot",
                source_snapshot_id="pre_phase_1_5a_snapshot",
                order=order,
                translation_for_observation_id=None,
            )
            assert malformed is not None
            historical.append(malformed)

        if include_linked_dom_fallbacks:
            stale_linked_dom_fallback = build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=translation_text,
                source_hash=_message_hash(translation_text),
                source_kind="browser_translation_fallback",
                source_scope=source_scope,
                source_trust="owner_validated_conversation_snapshot",
                source_snapshot_id="pre_phase_1_5a_snapshot",
                order=first_order + 3,
                translation_for_observation_id=parent.observation_id,
            )
            assert stale_linked_dom_fallback is not None
            historical.append(stale_linked_dom_fallback)

        trusted = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=translation_text,
            source_hash=_message_hash(translation_text),
            source_kind="browser_translation_fallback",
            source_scope=source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=source_snapshot_id,
            order=None,
            translation_for_observation_id=parent.observation_id,
        )
        assert trusted is not None
        trusted_fallbacks.append(trusted)

    previous = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=historical,
    ).state
    return _task9_revision3(previous), [*current, *trusted_fallbacks]


def _task9_historical_translation_anchor_shape(
    *,
    duplicate_current_price_parent: bool = False,
    omit_current_price_parent: bool = False,
    ambiguous_historical_price_anchor: bool = False,
    include_current_genuine_price_translation: bool = False,
):
    current = _task9_fresh_observations()
    current_parents = {
        item.raw_text: item
        for item in current
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    }
    source_scope = current_parents[TASK9_SUPPLIER_1].source_scope
    current_snapshot_id = current_parents[TASK9_SUPPLIER_1].source_snapshot_id
    assert source_scope and current_snapshot_id
    historical_snapshot_id = "pre_phase_1_5c_snapshot"
    historical = [
        replace(item, source_snapshot_id=historical_snapshot_id)
        if item.actor == "supplier"
        else item
        for item in current
    ]
    historical_parents = {
        item.raw_text: item
        for item in historical
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    }

    alternate_parent = None
    if ambiguous_historical_price_anchor:
        alternate_parent = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text="同一译文的另一条中文供应商原话",
            source_hash=_message_hash("同一译文的另一条中文供应商原话"),
            source_kind="browser_chat_reader",
            source_scope=source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=current_snapshot_id,
            order=600,
        )
        assert alternate_parent is not None
        current.append(alternate_parent)
        historical.append(replace(alternate_parent, source_snapshot_id=historical_snapshot_id))

    anchors = []
    for parent_text, translation_text in (
        (TASK9_SUPPLIER_1, TASK9_BROWSER_TRANSLATION_1),
        (TASK9_SUPPLIER_2, TASK9_BROWSER_TRANSLATION_2),
    ):
        parent = historical_parents[parent_text]
        anchor = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=translation_text,
            source_hash=_message_hash(translation_text),
            source_kind="browser_translation_fallback",
            source_scope=source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=historical_snapshot_id,
            order=None,
            translation_for_observation_id=parent.observation_id,
        )
        assert anchor is not None
        historical.append(anchor)
        anchors.append(anchor)

    if alternate_parent is not None:
        alternate_anchor = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=TASK9_BROWSER_TRANSLATION_1,
            source_hash=_message_hash(TASK9_BROWSER_TRANSLATION_1),
            source_kind="browser_translation_fallback",
            source_scope=source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=historical_snapshot_id,
            observed_at="2026-08-25T01:00:00+00:00",
            order=None,
            translation_for_observation_id=replace(
                alternate_parent,
                source_snapshot_id=historical_snapshot_id,
            ).observation_id,
        )
        assert alternate_anchor is not None
        historical.append(alternate_anchor)
        anchors.append(alternate_anchor)

    stale = []
    price_reader_duplicate = None
    for translation_text, first_order, wrong_parent in (
        (TASK9_BROWSER_TRANSLATION_1, 420000, None),
        (TASK9_BROWSER_TRANSLATION_2, 500000, "price_reader"),
    ):
        for offset, source_kind in (
            (0, "browser_translation_fallback"),
            (10000, "browser_translation_fallback"),
            (70000, "browser_chat_reader"),
        ):
            link = None
            if wrong_parent == "price_reader" and source_kind == "browser_translation_fallback":
                assert price_reader_duplicate is not None
                link = price_reader_duplicate.observation_id
            duplicate = build_negotiation_observation(
                actor="supplier",
                origin="supplier_reply",
                raw_text=translation_text,
                source_hash=_message_hash(translation_text),
                source_kind=source_kind,
                source_scope=source_scope,
                source_trust="owner_validated_conversation_snapshot",
                source_snapshot_id=historical_snapshot_id,
                order=first_order + offset,
                translation_for_observation_id=link,
            )
            assert duplicate is not None
            historical.append(duplicate)
            stale.append(duplicate)
            if translation_text == TASK9_BROWSER_TRANSLATION_1 and source_kind == "browser_chat_reader":
                price_reader_duplicate = duplicate

    if duplicate_current_price_parent:
        current.append(
            replace(
                current_parents[TASK9_SUPPLIER_1],
                observed_at="2026-08-25T02:00:00+00:00",
            )
        )
    if omit_current_price_parent:
        current = [item for item in current if item.raw_text != TASK9_SUPPLIER_1]
    if include_current_genuine_price_translation:
        genuine = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=TASK9_BROWSER_TRANSLATION_1,
            source_hash=_message_hash(TASK9_BROWSER_TRANSLATION_1),
            source_kind="browser_chat_reader",
            source_scope=source_scope,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id=current_snapshot_id,
            order=700,
        )
        assert genuine is not None
        current.append(genuine)

    previous = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=historical,
    ).state
    return _task9_revision3(previous), current, anchors, stale


def test_task9_historical_trusted_orderless_anchors_clean_without_current_translation_fallbacks() -> None:
    previous, current, anchors, stale = _task9_historical_translation_anchor_shape()

    result = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    )
    state = result.state
    by_id = {item.observation_id: item for item in state.observations}

    assert all(
        by_id[item.observation_id].validity == "invalidated"
        and by_id[item.observation_id].invalidated_reason
        == "superseded_by_trusted_browser_translation_evidence"
        and by_id[item.observation_id].invalidated_by_snapshot_id
        == next(item.source_snapshot_id for item in current if item.actor == "supplier")
        for item in stale
    )
    assert all(by_id[item.observation_id] == item for item in anchors)
    assert not any(
        item.source_kind == "browser_translation_fallback"
        and item.order is None
        and item.source_snapshot_id == next(item.source_snapshot_id for item in current if item.actor == "supplier")
        for item in state.observations
    )
    facts = _facts(state)
    assert facts["unit_price"].normalized_value["amount"] == 108
    assert facts["lead_time"].normalized_value == {"maximum_hours": 24}
    assert facts["domestic_shipping_cost"].normalized_value["destinations"] == ["Guangdong", "Zhejiang"]
    assert _requirements(state)[("sent_buyer_question", "lead_time")].status == "confirmed"
    assert result.semantic_changed is False
    assert state.revision == previous.revision == 3
    assert state.pending_draft == previous.pending_draft
    repeated = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=state,
        observations=current,
    )
    assert repeated.semantic_changed is False
    assert repeated.state.to_dict() == state.to_dict()


def test_task9_historical_anchor_accepts_duplicate_current_parent_identity() -> None:
    previous, current, _anchors, stale = _task9_historical_translation_anchor_shape(
        duplicate_current_price_parent=True,
    )

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    by_id = {item.observation_id: item for item in state.observations}

    assert all(by_id[item.observation_id].validity == "invalidated" for item in stale)


def test_task9_historical_anchor_does_not_clean_when_parent_is_absent_from_current_snapshot() -> None:
    previous, current, _anchors, stale = _task9_historical_translation_anchor_shape(
        omit_current_price_parent=True,
    )

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    by_id = {item.observation_id: item for item in state.observations}
    price_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_1]
    shipping_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_2]

    assert all(by_id[item.observation_id].validity == "active" for item in price_stale)
    assert all(by_id[item.observation_id].validity == "invalidated" for item in shipping_stale)


def test_task9_historical_anchor_fails_closed_for_different_validated_parent_identities() -> None:
    previous, current, anchors, stale = _task9_historical_translation_anchor_shape(
        ambiguous_historical_price_anchor=True,
    )

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    by_id = {item.observation_id: item for item in state.observations}
    price_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_1]
    shipping_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_2]

    assert len([item for item in anchors if item.raw_text == TASK9_BROWSER_TRANSLATION_1]) == 2
    assert all(by_id[item.observation_id].validity == "active" for item in price_stale)
    assert all(by_id[item.observation_id].validity == "invalidated" for item in shipping_stale)


def test_task9_historical_anchor_wrong_stale_parent_link_does_not_block_cleanup() -> None:
    previous, current, _anchors, stale = _task9_historical_translation_anchor_shape()
    price_reader_duplicate = next(
        item
        for item in stale
        if item.raw_text == TASK9_BROWSER_TRANSLATION_1
        and item.source_kind == "browser_chat_reader"
    )
    wrong_linked_shipping = [
        item
        for item in stale
        if item.raw_text == TASK9_BROWSER_TRANSLATION_2
        and item.source_kind == "browser_translation_fallback"
    ]

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    by_id = {item.observation_id: item for item in state.observations}

    assert wrong_linked_shipping
    assert all(item.translation_for_observation_id == price_reader_duplicate.observation_id for item in wrong_linked_shipping)
    assert all(by_id[item.observation_id].validity == "invalidated" for item in wrong_linked_shipping)


def test_task9_historical_anchor_protects_genuine_current_russian_supplier_original() -> None:
    previous, current, _anchors, stale = _task9_historical_translation_anchor_shape(
        include_current_genuine_price_translation=True,
    )

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state
    by_id = {item.observation_id: item for item in state.observations}
    price_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_1]
    shipping_stale = [item for item in stale if item.raw_text == TASK9_BROWSER_TRANSLATION_2]

    assert all(by_id[item.observation_id].validity == "active" for item in price_stale)
    assert all(by_id[item.observation_id].validity == "invalidated" for item in shipping_stale)


def test_task9_historical_anchor_does_not_clean_untrusted_current_snapshot() -> None:
    previous, current, _anchors, stale = _task9_historical_translation_anchor_shape()
    untrusted = [
        replace(item, source_trust="reader_candidate", source_snapshot_id=None)
        if item.actor == "supplier"
        else item
        for item in current
    ]

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=untrusted,
    ).state
    by_id = {item.observation_id: item for item in state.observations}

    assert all(by_id[item.observation_id].validity == "active" for item in stale)


def test_task9_malformed_historical_translation_rows_are_replaced_by_unique_trusted_evidence() -> None:
    previous, current = _task9_malformed_translation_reconciliation_shape()

    result = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    )
    state = result.state
    active_originals = [
        item.raw_text
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind != "browser_translation_fallback"
    ]
    active_translations = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind == "browser_translation_fallback"
    ]
    historical_duplicates = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.raw_text in {TASK9_BROWSER_TRANSLATION_1, TASK9_BROWSER_TRANSLATION_2}
        and item.order is not None
    ]

    assert active_originals == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert {item.raw_text for item in active_translations} == {
        TASK9_BROWSER_TRANSLATION_1,
        TASK9_BROWSER_TRANSLATION_2,
    }
    assert all(
        item.validity == "invalidated"
        for item in historical_duplicates
        if item.source_kind == "browser_chat_reader"
    )
    assert len(active_translations) == 2
    assert all(item.translation_for_observation_id for item in active_translations)
    assert all(item.validity == "invalidated" for item in historical_duplicates)
    assert all(
        item.invalidated_reason == "superseded_by_trusted_browser_translation_evidence"
        and item.invalidated_by_snapshot_id
        for item in historical_duplicates
    )
    facts = _facts(state)
    assert facts["unit_price"].normalized_value["amount"] == 108
    assert facts["unit_price"].normalized_value["currency"] == "CNY"
    assert facts["unit_price"].normalized_value["unit"] == "pair"
    assert facts["unit_price"].normalized_value["quantity_context"] == {"amount": 20, "unit": "pair"}
    assert facts["lead_time"].normalized_value == {"maximum_hours": 24}
    assert facts["domestic_shipping_cost"].normalized_value["destinations"] == ["Guangdong", "Zhejiang"]
    assert facts["box_dimensions"].normalized_value["state"] == "deferred"
    assert facts["carton_weight"].normalized_value["state"] == "deferred"
    requirements = _requirements(state)
    assert requirements[("sent_buyer_question", "unit_price")].status == "confirmed"
    assert requirements[("sent_buyer_question", "lead_time")].status == "confirmed"
    assert requirements[("sent_buyer_question", "pieces_per_box")].status == "unresolved"
    assert result.semantic_changed is False
    assert state.revision == previous.revision
    assert state.pending_draft == previous.pending_draft
    repeated = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=state,
        observations=current,
    )
    assert repeated.semantic_changed is False
    assert repeated.state.revision == state.revision
    assert repeated.state.pending_draft == state.pending_draft
    assert repeated.state.to_dict() == state.to_dict()


def test_task9_linked_stale_dom_translation_rows_are_superseded_by_unique_trusted_evidence() -> None:
    previous, current = _task9_malformed_translation_reconciliation_shape(
        include_linked_dom_fallbacks=True,
    )

    result = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    )
    state = result.state
    stale_linked = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.source_kind == "browser_translation_fallback"
        and item.order in {33, 43}
    ]
    active_translations = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind == "browser_translation_fallback"
    ]

    assert len(stale_linked) == 2
    assert all(item.translation_for_observation_id for item in stale_linked)
    assert all(
        item.validity == "invalidated"
        and item.invalidated_reason == "superseded_by_trusted_browser_translation_evidence"
        and item.invalidated_by_snapshot_id
        for item in stale_linked
    )
    assert len(active_translations) == 2
    assert all(item.order is None and item.translation_for_observation_id for item in active_translations)
    assert result.semantic_changed is False
    assert state.revision == previous.revision
    assert state.pending_draft == previous.pending_draft


def test_task9_ambiguous_current_translation_fallbacks_leave_linked_dom_history_unchanged() -> None:
    previous, current = _task9_malformed_translation_reconciliation_shape(
        include_linked_dom_fallbacks=True,
    )
    first_current_fallback = next(
        item
        for item in current
        if item.raw_text == TASK9_BROWSER_TRANSLATION_1
        and item.source_kind == "browser_translation_fallback"
    )
    ambiguous_current_fallback = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text=first_current_fallback.raw_text,
        source_hash=first_current_fallback.source_message_hash,
        source_kind="browser_translation_fallback",
        source_scope=first_current_fallback.source_scope,
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=first_current_fallback.source_snapshot_id,
        observed_at="2026-08-25T00:00:00+00:00",
        order=None,
        translation_for_observation_id=first_current_fallback.translation_for_observation_id,
    )
    assert ambiguous_current_fallback is not None

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=[*current, ambiguous_current_fallback],
    ).state
    stale_linked = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.source_kind == "browser_translation_fallback"
        and item.order in {33, 43}
    ]

    assert len(stale_linked) == 2
    by_order = {item.order: item for item in stale_linked}
    assert by_order[33].validity == "active"
    assert by_order[43].validity == "invalidated"


def test_task9_malformed_historical_translation_rows_are_unchanged_without_trusted_snapshot() -> None:
    previous, current = _task9_malformed_translation_reconciliation_shape()
    incomplete = [
        replace(item, source_trust="reader_candidate", source_snapshot_id=None)
        if item.actor == "supplier"
        else item
        for item in current
    ]

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=incomplete,
    ).state
    historical_duplicates = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.raw_text in {TASK9_BROWSER_TRANSLATION_1, TASK9_BROWSER_TRANSLATION_2}
        and item.order is not None
    ]

    assert historical_duplicates
    assert all(item.validity == "active" for item in historical_duplicates)


def test_task9_malformed_translation_cleanup_keeps_distinct_genuine_russian_supplier_message() -> None:
    previous, current = _task9_malformed_translation_reconciliation_shape()
    parent = next(item for item in current if item.raw_text == TASK9_SUPPLIER_1)
    genuine_russian = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text="Спасибо, партия уже готова к отгрузке.",
        source_hash=_message_hash("Спасибо, партия уже готова к отгрузке."),
        source_kind="browser_chat_reader",
        source_scope=parent.source_scope,
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=parent.source_snapshot_id,
        order=50,
    )
    assert genuine_russian is not None

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=[*current, genuine_russian],
    ).state

    genuine = next(item for item in state.observations if item.observation_id == genuine_russian.observation_id)
    assert genuine.validity == "active"
    assert genuine.source_kind == "browser_chat_reader"


def _write_task9_rejected_translation_diagnostic(
    tmp_path,
    *,
    include_genuine_russian: bool = False,
) -> None:
    pairs = [
        (TASK9_SUPPLIER_1, TASK9_BROWSER_TRANSLATION_1),
        (TASK9_SUPPLIER_2, TASK9_BROWSER_TRANSLATION_2),
    ]
    candidates = [
        {
            "candidate_source": "message_element",
            "sender_guess": "supplier",
            "candidate_zone": "central_chat",
            "frame_role": "conversation",
            "owner_kind": "conversational_message",
            "frame_url": None,
            "accepted": True,
            "line_decisions": [
                {"text": original, "accepted": True, "reason": "accepted_by_current_reader"},
                {"text": translated, "accepted": False, "reason": "browser_translation_duplicate"},
            ],
        }
        for original, translated in pairs
    ]
    if include_genuine_russian:
        candidates.append(
            {
                "candidate_source": "message_element",
                "sender_guess": "supplier",
                "candidate_zone": "central_chat",
                "frame_role": "conversation",
                "owner_kind": "conversational_message",
                "frame_url": None,
                "accepted": True,
                "line_decisions": [
                    {
                        "text": "Спасибо, партия уже готова к отгрузке.",
                        "accepted": True,
                        "reason": "accepted_by_current_reader",
                    }
                ],
            }
        )
    diagnostics_path = tmp_path / "data" / "diagnostics" / "1688_read_only_chat_candidates_task_9.json"
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    diagnostics_path.write_text(
        json.dumps({"task_id": 9, "candidates": candidates}, ensure_ascii=False),
        encoding="utf-8",
    )


def _task9_production_shape_read_result(
    *,
    complete: bool = True,
    genuine_russian: bool = False,
    browser_translation_markers: bool = False,
):
    own = BrowserChatMessageCandidate(
        text=TASK9_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    suppliers = [
        BrowserChatMessageCandidate(
            text=TASK9_SUPPLIER_1,
            sender_guess="supplier",
            candidate_zone="central_chat",
            message_type="message",
            dom_order=2,
        ),
    ]
    if browser_translation_markers:
        suppliers.append(
            BrowserChatMessageCandidate(
                text=TASK9_BROWSER_TRANSLATION_1,
                sender_guess="supplier",
                sender_reason="incoming|browser_translation_fallback",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=3,
            )
        )
    suppliers.append(
        BrowserChatMessageCandidate(
            text=TASK9_SUPPLIER_2,
            sender_guess="supplier",
            candidate_zone="central_chat",
            message_type="message",
            # The rejected Russian line remains absent from the public result,
            # but its DOM position is not renumbered by the reader.
            dom_order=4,
        )
    )
    if browser_translation_markers:
        suppliers.append(
            BrowserChatMessageCandidate(
                text=TASK9_BROWSER_TRANSLATION_2,
                sender_guess="supplier",
                sender_reason="incoming|browser_translation_fallback",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=5,
            )
        )
    if genuine_russian:
        suppliers.append(
            BrowserChatMessageCandidate(
                text="Спасибо, партия уже готова к отгрузке.",
                sender_guess="supplier",
                candidate_zone="central_chat",
                message_type="message",
                dom_order=6,
            )
        )
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=999&touid=SupplierNine"
    )
    return BrowserChatReadResult(
        success=True,
        messages=[own, *suppliers],
        latest_supplier_messages=suppliers,
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=complete,
        central_message_area_found=True,
    )


def test_task9_production_shape_rejected_translation_diagnostics_reconcile_no_new_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    previous, _current = _task9_pre_phase_browser_translation_state()
    read_result = _task9_production_shape_read_result(browser_translation_markers=True)
    _write_task9_rejected_translation_diagnostic(tmp_path)
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    task = SimpleNamespace(
        task_id=9,
        telegram_user_id=44,
        supplier_chat_url=read_result.supplier_chat_url,
        product_url="https://detail.1688.com/offer/999.html",
        supplier_url="https://detail.1688.com/offer/999.html",
        conditions=TASK9_ORIGINAL_REQUIREMENT,
        sent_message_ru=None,
        sent_message_zh=TASK9_SENT_ZH,
        negotiation_memory_json=previous.to_dict(),
        last_check_result_json={"last_seen_supplier_message_hash": _message_hash(TASK9_SUPPLIER_2)},
        last_supplier_messages_json=None,
    )
    saved_states = []
    saved_pending = []

    async def load_task(*, task_id: int):
        assert task_id == 9
        return task

    async def save_state(**kwargs):
        memory = kwargs["memory"]
        saved_states.append(memory)
        task.negotiation_memory_json = memory.to_dict()
        return memory

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return kwargs

    monkeypatch.setattr("app.services.check_1688_reply_service.get_negotiation_task", load_task)
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(read_result),
        translation_service=TranslationService(),
        negotiation_memory_saver=save_state,
        check_context_saver=lambda **kwargs: asyncio.sleep(0, result=True),
        suggested_reply_saver=save_pending,
        audit_writer=lambda payload: None,
    )

    first = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))
    second = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))

    assert first.final_result == second.final_result == "no_new_reply"
    assert first.canonical_state is not None
    assert second.canonical_state is not None
    assert first.canonical_state.revision == previous.revision == second.canonical_state.revision == 3
    assert first.canonical_state.pending_draft == previous.pending_draft == second.canonical_state.pending_draft
    active_originals = [
        item.raw_text
        for item in first.canonical_state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind != "browser_translation_fallback"
    ]
    translation_evidence = [
        item
        for item in first.canonical_state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind == "browser_translation_fallback"
    ]
    assert active_originals == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert {item.raw_text for item in translation_evidence} == {
        TASK9_BROWSER_TRANSLATION_1,
        TASK9_BROWSER_TRANSLATION_2,
    }
    assert all(item.translation_for_observation_id for item in translation_evidence)
    assert all(
        item.validity == "invalidated"
        for item in first.canonical_state.observations
        if item.raw_text in {TASK9_BROWSER_TRANSLATION_1, TASK9_BROWSER_TRANSLATION_2}
        and item.source_kind == "browser_chat_reader"
    )
    brief = format_1688_deal_brief(SimpleNamespace(task_id=9, canonical_state=first.canonical_state))
    raw_block, remainder = brief.split("Перевод:\n", 1)
    translation_block = remainder.split("Что удалось узнать:", 1)[0]
    assert raw_block.count("🇨🇳") == 2
    assert translation_block.count("🇷🇺") == 2
    assert len(saved_states) == 2
    assert saved_pending == []


def test_task9_rejected_translation_diagnostic_never_reclassifies_incomplete_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    previous, _current = _task9_pre_phase_browser_translation_state()
    _write_task9_rejected_translation_diagnostic(tmp_path)
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    service = Check1688ReplyService(translation_service=TranslationService(), audit_writer=lambda payload: None)
    observations = service._canonical_observations(
        task=SimpleNamespace(
            task_id=9,
            conditions=TASK9_ORIGINAL_REQUIREMENT,
            sent_message_ru=None,
            sent_message_zh=TASK9_SENT_ZH,
        ),
        read_result=_task9_production_shape_read_result(complete=False),
        incoming_candidates=[],
        combined_translation_ru=None,
        translation_status="not_run",
    )

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=observations,
    ).state

    assert not any(item.source_kind == "browser_translation_fallback" for item in observations)
    assert all(
        item.source_kind == "browser_chat_reader"
        for item in state.observations
        if item.raw_text in {TASK9_BROWSER_TRANSLATION_1, TASK9_BROWSER_TRANSLATION_2}
    )


def test_task9_rejected_translation_diagnostic_keeps_genuine_russian_supplier_bubble(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    previous, _current = _task9_pre_phase_browser_translation_state()
    _write_task9_rejected_translation_diagnostic(tmp_path, include_genuine_russian=True)
    monkeypatch.setattr("app.services.check_1688_reply_service.ROOT_DIR", tmp_path)
    read_result = _task9_production_shape_read_result(genuine_russian=True)
    service = Check1688ReplyService(translation_service=TranslationService(), audit_writer=lambda payload: None)
    observations = service._canonical_observations(
        task=SimpleNamespace(
            task_id=9,
            conditions=TASK9_ORIGINAL_REQUIREMENT,
            sent_message_ru=None,
            sent_message_zh=TASK9_SENT_ZH,
        ),
        read_result=read_result,
        incoming_candidates=list(read_result.latest_supplier_messages),
        combined_translation_ru=None,
        translation_status="not_run",
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=observations,
    ).state

    genuine = next(item for item in state.observations if item.raw_text == "Спасибо, партия уже готова к отгрузке.")
    assert genuine.validity == "active"
    assert genuine.source_kind == "browser_chat_reader"


def test_task9_reclassifies_pre_phase_browser_translations_as_linked_evidence() -> None:
    previous, current = _task9_pre_phase_browser_translation_state()
    refreshed = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    )
    state = refreshed.state

    active_originals = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind != "browser_translation_fallback"
    ]
    translation_evidence = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.validity == "active"
        and item.source_kind == "browser_translation_fallback"
    ]

    assert [item.raw_text for item in active_originals] == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert {item.raw_text for item in translation_evidence} == {
        TASK9_BROWSER_TRANSLATION_1,
        TASK9_BROWSER_TRANSLATION_2,
    }
    assert {
        item.translation_for_observation_id for item in translation_evidence
    } == {item.observation_id for item in active_originals}
    assert all(
        item.source_trust == "owner_validated_conversation_snapshot"
        and item.source_snapshot_id
        for item in translation_evidence
    )
    assert refreshed.semantic_changed is False
    assert state.revision == previous.revision
    assert state.pending_draft == previous.pending_draft

    fallback_ids = {item.observation_id for item in translation_evidence}
    assert all(
        fallback_ids.isdisjoint(fact.evidence_ids)
        for fact in state.supplier_facts
    )
    assert {
        key: (fact.normalized_value, fact.status)
        for key, fact in _facts(state).items()
    } == {
        key: (fact.normalized_value, fact.status)
        for key, fact in _facts(previous).items()
    }

    rendered = format_1688_deal_brief(SimpleNamespace(task_id=9, canonical_state=state))
    raw_block, remainder = rendered.split("Перевод:\n", 1)
    translation_block = remainder.split("Что удалось узнать:", 1)[0]
    assert raw_block.count(f"🇨🇳 {TASK9_SUPPLIER_1}") == 1
    assert raw_block.count(f"🇨🇳 {TASK9_SUPPLIER_2}") == 1
    assert TASK9_BROWSER_TRANSLATION_1 not in raw_block
    assert TASK9_BROWSER_TRANSLATION_2 not in raw_block
    assert translation_block.count("🇷🇺") == 2
    assert TASK9_BROWSER_TRANSLATION_1 not in translation_block
    assert TASK9_BROWSER_TRANSLATION_2 not in translation_block

    repeated = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=state,
        observations=current,
    ).state
    assert repeated.to_dict() == state.to_dict()
    assert repeated.revision == state.revision
    assert repeated.pending_draft == state.pending_draft


def test_task9_incomplete_snapshot_does_not_reclassify_legacy_browser_translation() -> None:
    previous, current = _task9_pre_phase_browser_translation_state()
    incomplete = [
        replace(
            item,
            source_trust="reader_candidate",
            source_snapshot_id=None,
        )
        if item.actor == "supplier"
        else item
        for item in current
    ]

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=incomplete,
    ).state

    historical_browser_rows = [
        item
        for item in state.observations
        if item.raw_text in {TASK9_BROWSER_TRANSLATION_1, TASK9_BROWSER_TRANSLATION_2}
        and item.source_snapshot_id == "pre_phase_1_4_snapshot"
    ]
    assert len(historical_browser_rows) == 2
    assert all(item.validity == "active" for item in historical_browser_rows)
    assert all(item.source_kind == "browser_chat_reader" for item in historical_browser_rows)
    assert all(item.translation_for_observation_id is None for item in historical_browser_rows)


def test_legitimate_russian_supplier_bubble_remains_an_original() -> None:
    previous, current = _task9_pre_phase_browser_translation_state()
    original = next(item for item in current if item.raw_text == TASK9_SUPPLIER_1)
    genuine_russian = build_negotiation_observation(
        actor="supplier",
        origin="supplier_reply",
        raw_text="Спасибо, партия уже готова к отгрузке.",
        observed_at=original.observed_at,
        order=6,
        source_hash=_message_hash("Спасибо, партия уже готова к отгрузке."),
        source_kind="browser_chat_reader",
        source_scope=original.source_scope,
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=original.source_snapshot_id,
    )
    assert genuine_russian is not None

    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=[*current, genuine_russian],
    ).state

    genuine = next(item for item in state.observations if item.raw_text == genuine_russian.raw_text)
    assert genuine.validity == "active"
    assert genuine.source_kind == "browser_chat_reader"
    assert genuine.translation_for_observation_id is None
    assert genuine_russian.raw_text in format_1688_deal_brief(
        SimpleNamespace(task_id=9, canonical_state=state)
    )


def test_task9_trusted_snapshot_invalidates_legacy_pollution_and_hides_it() -> None:
    _previous, _current, state = _task9_reconciled_state()
    active_supplier = [
        item.raw_text
        for item in state.observations
        if item.actor == "supplier" and item.validity == "active"
    ]
    invalidated = [
        item
        for item in state.observations
        if item.actor == "supplier" and item.validity == "invalidated"
    ]

    assert active_supplier == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert {item.raw_text for item in invalidated} == set(TASK9_POLLUTION)
    assert all(
        item.invalidated_reason == "superseded_by_owner_validated_conversation_snapshot"
        and item.invalidated_by_snapshot_id
        for item in invalidated
    )
    brief = format_1688_deal_brief(SimpleNamespace(task_id=9, canonical_state=state))
    assert TASK9_SUPPLIER_1 in brief
    assert TASK9_SUPPLIER_2 in brief
    assert all(text not in brief for text in TASK9_POLLUTION)


def test_task9_cleanup_is_provenance_based_and_keeps_genuine_supplier_bubble() -> None:
    previous = _task9_polluted_state()
    current = _task9_fresh_observations(extra_supplier_text="1件起批")
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state

    genuine = [
        item
        for item in state.observations
        if item.actor == "supplier"
        and item.raw_text == "1件起批"
        and item.validity == "active"
    ]
    assert len(genuine) == 1
    assert genuine[0].source_trust == "owner_validated_conversation_snapshot"
    assert any(
        item.raw_text == "任意界面噪声XYZ" and item.validity == "invalidated"
        for item in state.observations
    )


def test_incomplete_viewport_does_not_invalidate_absent_historical_supplier_evidence() -> None:
    previous = _task9_polluted_state()
    current = _task9_fresh_observations(authoritative=False)
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=previous,
        observations=current,
    ).state

    assert all(
        item.validity == "active"
        for item in state.observations
        if item.raw_text in TASK9_POLLUTION
    )
    assert all(
        item.source_trust == "reader_candidate"
        for item in current
        if item.actor == "supplier"
    )


def test_task9_extracts_scoped_commercial_facts_and_deferred_packaging() -> None:
    _previous, _current, state = _task9_reconciled_state()
    facts = _facts(state)

    assert facts["unit_price"].status == "confirmed"
    assert facts["unit_price"].normalized_value == {
        "amount": 108,
        "currency": "CNY",
        "unit": "pair",
        "supplier_confirmed": True,
        "quantity_context": {"amount": 20, "unit": "pair"},
    }
    assert facts["quantity_context"].normalized_value == {
        "amount": 20,
        "unit": "pair",
        "supplier_confirmed": True,
    }
    assert "piece" not in str(facts["quantity_context"].normalized_value).casefold()
    assert facts["lead_time"].normalized_value == {"maximum_hours": 24}
    assert facts["stock_status"].normalized_value == "in_stock"
    assert facts["domestic_shipping_cost"].normalized_value == {
        "cost": "free",
        "destinations": ["Guangdong", "Zhejiang"],
        "scope": "china_domestic",
    }
    assert "direct_kazakhstan_shipping" not in facts
    assert "international_shipping_cost" not in facts
    assert facts["freight_calculation"].status == "partially_answered"
    for key in ("box_dimensions", "carton_weight"):
        assert facts[key].status == "partially_answered"
        assert facts[key].normalized_value == {
            "state": "deferred",
            "note": "supplier_will_provide_after_packing",
        }


def test_task9_requirement_resolution_and_draft_use_canonical_status_once() -> None:
    _previous, _current, state = _task9_reconciled_state()
    requirements = _requirements(state)

    for key in ("unit_price", "lead_time"):
        assert requirements[("sent_buyer_question", key)].status == "confirmed"
    for key in ("box_dimensions", "carton_weight", "freight_calculation"):
        assert requirements[("sent_buyer_question", key)].status == "partially_answered"
    for key in (
        "pieces_per_box",
        "material",
        "available_sizes",
        "available_colors",
        "production_cycle",
    ):
        assert requirements[("sent_buyer_question", key)].status == "unresolved"
    for key in (
        "direct_kazakhstan_shipping",
        "individual_pair_box",
        "size_chart",
        "protective_packaging",
    ):
        requirement = requirements[("original_buyer_requirement", key)]
        assert requirement.asked_to_supplier is False
        assert requirement.status == "not_asked"

    draft = state.pending_draft
    assert draft is not None
    assert "准确单价" not in draft.chinese
    assert "发货时间" not in draft.chinese
    assert "请提供包装/纸箱尺寸" not in draft.chinese
    assert "请提供每箱毛重" not in draft.chinese
    assert "等待装箱后提供" in draft.chinese
    assert "每箱数量" in draft.chinese
    assert "产品材质" in draft.chinese
    assert "可选尺寸" in draft.chinese
    assert "可选颜色" in draft.chinese
    assert "生产周期" in draft.chinese
    assert "运费如何计算" in draft.chinese
    assert "не повторяя подтверждённые или обещанные данные" in state.recommendation


def test_task9_reconciliation_and_pending_draft_are_strictly_idempotent() -> None:
    _previous, current, first = _task9_reconciled_state()
    second = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=first,
        observations=current,
    ).state

    assert second.to_dict() == first.to_dict()
    assert second.revision == first.revision
    assert second.pending_draft == first.pending_draft


def test_task9_deterministic_translation_preserves_real_supplier_meaning() -> None:
    translator = TranslationService()
    first = translator.translate_supplier_message(TASK9_SUPPLIER_1).translated_text
    second = translator.translate_supplier_message(TASK9_SUPPLIER_2).translated_text

    assert "20 пар" in first
    assert "108" in first and "за пару" in first
    assert "После упаковки" in first
    assert "в наличии" in first
    assert "24" in first
    assert "Бесплатная доставка по Китаю" in second
    assert "Гуандун" in second and "Чжэцзян" in second


def test_task9_primary_check_reconciles_persisted_pollution_before_projection(monkeypatch) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=999&touid=SupplierNine"
    )
    previous = _task9_polluted_state()
    own = BrowserChatMessageCandidate(
        text=TASK9_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    supplier_1 = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_1,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
    )
    supplier_2 = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_2,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=3,
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, supplier_1, supplier_2],
        latest_supplier_messages=[supplier_1, supplier_2],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=9,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        product_url="https://detail.1688.com/offer/999.html",
        supplier_url="https://detail.1688.com/offer/999.html",
        conditions=TASK9_ORIGINAL_REQUIREMENT,
        sent_message_ru=None,
        sent_message_zh=TASK9_SENT_ZH,
        negotiation_memory_json=previous.to_dict(),
        last_check_result_json=None,
        last_supplier_messages_json=None,
    )

    async def load_task(*, task_id: int):
        assert task_id == 9
        return task

    saved_states = []
    saved_pending = []

    async def save_state(**kwargs):
        saved_states.append(kwargs["memory"])
        return kwargs["memory"]

    async def save_check(**kwargs):
        return bool(kwargs)

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return {
            "suggested_reply_text": kwargs["suggested_reply_text"],
            "draft_revision": kwargs.get("draft_revision", 1),
        }

    class OfflineTranslation:
        def __init__(self) -> None:
            self.service = TranslationService()

        async def translate_supplier_message_async(self, text: str) -> TranslationResult:
            return self.service.translate_supplier_message(text)

        def translate_supplier_message(self, text: str) -> TranslationResult:
            return self.service.translate_supplier_message(text)

        async def translate_chinese_draft_to_russian_async(self, text: str) -> TranslationResult:
            return TranslationResult(f"Exact Russian preview: {text}", "", [])

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task",
        load_task,
    )
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(read_result),
        analyzer=_Task9GuardedDraftAnalyzer(),
        translation_service=OfflineTranslation(),
        negotiation_memory_saver=save_state,
        check_context_saver=save_check,
        suggested_reply_saver=save_pending,
        audit_writer=lambda payload: None,
    )

    outcome = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))

    assert outcome.final_result == "reply_found"
    assert outcome.canonical_state is not None
    active_supplier = [
        item.raw_text
        for item in outcome.canonical_state.observations
        if item.actor == "supplier" and item.validity == "active"
    ]
    assert active_supplier == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert all(text not in (outcome.summary_ru or "") for text in TASK9_POLLUTION)
    assert outcome.known_facts["unit_price"]["unit"] == "pair"
    assert outcome.known_facts["unit_price"]["amount"] == 108
    assert outcome.known_facts["domestic_shipping_cost"]["scope"] == "china_domestic"
    assert "lead_time" not in outcome.missing_fields
    assert "direct_kazakhstan_shipping" in outcome.missing_fields
    assert outcome.suggested_reply_status == "ai_guarded"
    assert outcome.suggested_reply_zh.startswith("感谢您的回复。")
    assert "请问每箱装多少双？" in outcome.suggested_reply_zh
    assert outcome.draft_preview_ru == f"Exact Russian preview: {outcome.suggested_reply_zh}"
    assert outcome.canonical_state.pending_draft is not None
    assert outcome.canonical_state.pending_draft.chinese != outcome.suggested_reply_zh
    formatted = format_check_1688_reply_result(outcome)
    assert outcome.suggested_reply_zh in formatted
    assert outcome.draft_preview_ru in formatted
    assert outcome.canonical_state.pending_draft.chinese not in formatted
    assert "单价" not in outcome.suggested_reply_zh
    assert "发货时间" not in outcome.suggested_reply_zh
    assert "广东" not in outcome.suggested_reply_zh
    assert "外箱尺寸" not in outcome.suggested_reply_zh
    assert "毛重" not in outcome.suggested_reply_zh
    assert len(saved_states) == 1
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh
    assert any(item.validity == "invalidated" for item in saved_states[0].observations)


def test_task9_no_new_reply_reconciles_current_snapshot_and_keeps_draft_stable(monkeypatch) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=999&touid=SupplierNine"
    )
    previous = _task9_polluted_state()
    own = BrowserChatMessageCandidate(
        text=TASK9_SENT_ZH,
        sender_guess="user",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    supplier_1 = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_1,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=2,
    )
    supplier_2 = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_2,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=3,
    )
    read_result = BrowserChatReadResult(
        success=True,
        messages=[own, supplier_1, supplier_2],
        latest_supplier_messages=[supplier_1, supplier_2],
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        chat_ui_ready=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=9,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        product_url="https://detail.1688.com/offer/999.html",
        supplier_url="https://detail.1688.com/offer/999.html",
        conditions=TASK9_ORIGINAL_REQUIREMENT,
        sent_message_ru=None,
        sent_message_zh=TASK9_SENT_ZH,
        negotiation_memory_json=previous.to_dict(),
        last_check_result_json={
            "last_seen_supplier_message_hash": _message_hash(TASK9_SUPPLIER_2),
            "ai_summary": "LEGACY POLLUTED SAVED ANALYSIS",
            "chinese_draft_reply": "请再次确认发货时间。",
        },
        last_supplier_messages_json=None,
        pending_draft_revision=0,
        pending_draft_hash=None,
        pending_draft_sent_at=None,
        pending_send_claim_token=None,
    )

    async def load_task(*, task_id: int):
        assert task_id == 9
        return task

    saved_states = []
    saved_checks = []
    saved_pending = []
    pending_payload = None

    async def save_state(**kwargs):
        memory = kwargs["memory"]
        saved_states.append(memory)
        task.negotiation_memory_json = memory.to_dict()
        return memory

    async def save_check(**kwargs):
        saved_checks.append(kwargs["check_result"])
        task.last_check_result_json = kwargs["check_result"]
        return True

    async def save_pending(**kwargs):
        nonlocal pending_payload
        saved_pending.append(kwargs)
        text = kwargs["suggested_reply_text"]
        draft_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        pending_payload = {
            "task_id": 9,
            "suggested_reply_text": kwargs["suggested_reply_text"],
            "draft_revision": 1,
            "draft_hash": draft_hash,
            "draft_kind": "reply",
            "canonical_state_revision": kwargs["canonical_state_revision"],
            "sent": False,
        }
        task.pending_draft_revision = 1
        task.pending_draft_hash = draft_hash
        return pending_payload

    async def load_pending(**kwargs):
        assert kwargs == {"task_id": 9, "telegram_user_id": 44}
        return task, pending_payload

    class OfflineTranslation:
        def __init__(self) -> None:
            self.service = TranslationService()

        async def translate_supplier_message_async(self, text: str) -> TranslationResult:
            return self.service.translate_supplier_message(text)

        def translate_supplier_message(self, text: str) -> TranslationResult:
            return self.service.translate_supplier_message(text)

        async def translate_chinese_draft_to_russian_async(self, text: str) -> TranslationResult:
            return TranslationResult(f"Exact Russian preview: {text}", "", [])

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task",
        load_task,
    )
    analyzer = _SequentialTask9GuardedDraftAnalyzer()
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(read_result),
        analyzer=analyzer,
        translation_service=OfflineTranslation(),
        negotiation_memory_saver=save_state,
        check_context_saver=save_check,
        suggested_reply_saver=save_pending,
        pending_suggested_reply_loader=load_pending,
        audit_writer=lambda payload: None,
    )

    first = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))
    second = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))

    assert first.final_result == second.final_result == "no_new_reply"
    assert first.canonical_state is not None
    assert second.canonical_state is not None
    assert first.canonical_state.to_dict() == second.canonical_state.to_dict()
    assert first.canonical_state.revision == second.canonical_state.revision
    active_supplier = [
        item.raw_text
        for item in first.canonical_state.observations
        if item.actor == "supplier" and item.validity == "active"
    ]
    assert active_supplier == [TASK9_SUPPLIER_1, TASK9_SUPPLIER_2]
    assert all(
        item.validity == "invalidated"
        for item in first.canonical_state.observations
        if item.raw_text in TASK9_POLLUTION
    )
    assert first.known_facts["unit_price"]["unit"] == "pair"
    assert first.known_facts["domestic_shipping_cost"]["scope"] == "china_domestic"
    assert "lead_time" not in first.missing_fields
    assert "direct_kazakhstan_shipping" in first.missing_fields
    assert first.suggested_reply_status == "ai_guarded"
    assert first.suggested_reply_zh.startswith("感谢您的回复。")
    assert "请问每箱装多少双？" in first.suggested_reply_zh
    assert first.draft_preview_status == "available"
    assert first.draft_preview_ru == f"Exact Russian preview: {first.suggested_reply_zh}"
    assert "发货时间" not in first.suggested_reply_zh
    assert "单价" not in first.suggested_reply_zh
    assert "广东" not in first.suggested_reply_zh
    assert "外箱尺寸" not in first.suggested_reply_zh
    assert "毛重" not in first.suggested_reply_zh
    assert "цен" not in (first.draft_explanation_ru or "").casefold()
    assert "срок" not in (first.draft_explanation_ru or "").casefold()
    facts = _facts(first.canonical_state)
    assert facts["unit_price"].normalized_value["amount"] == 108
    assert facts["unit_price"].normalized_value["quantity_context"] == {"amount": 20, "unit": "pair"}
    assert facts["lead_time"].normalized_value == {"maximum_hours": 24}
    assert facts["stock_status"].normalized_value == "in_stock"
    assert facts["domestic_shipping_cost"].normalized_value["scope"] == "china_domestic"
    assert facts["domestic_shipping_cost"].normalized_value["destinations"] == ["Guangdong", "Zhejiang"]
    assert facts["box_dimensions"].normalized_value["state"] == "deferred"
    assert facts["carton_weight"].normalized_value["state"] == "deferred"
    requirements = _requirements(first.canonical_state)
    assert requirements[("sent_buyer_question", "lead_time")].status == "confirmed"
    assert requirements[("sent_buyer_question", "unit_price")].status == "confirmed"
    assert requirements[("sent_buyer_question", "pieces_per_box")].status == "unresolved"

    assert len(saved_states) == 2
    assert saved_states[0].to_dict() == saved_states[1].to_dict()
    assert len(saved_pending) == 1
    assert first.suggested_reply_saved is True
    assert second.suggested_reply_saved is False
    assert second.suggested_reply_status == "pending_reused"
    assert second.suggested_reply_zh == first.suggested_reply_zh
    assert second.draft_preview_ru == f"Exact Russian preview: {first.suggested_reply_zh}"
    assert pending_payload is not None
    assert pending_payload["suggested_reply_text"] == first.suggested_reply_zh
    assert analyzer.calls == 1
    assert analyzer.alternate_draft != first.suggested_reply_zh
    assert saved_checks[0]["canonical_schema_version"] == 2
    assert saved_checks[0]["canonical_state_revision"] == first.canonical_state.revision
    assert "LEGACY POLLUTED SAVED ANALYSIS" not in saved_checks[0]["ai_summary"]
    assert saved_checks[0]["suggested_reply_status"] == "ai_guarded"
    assert saved_checks[0]["chinese_draft_reply"] == first.suggested_reply_zh
    assert saved_checks[0]["draft_preview_ru"] == first.draft_preview_ru
    assert saved_pending[0]["suggested_reply_text"] == first.suggested_reply_zh

    rendered = format_check_1688_reply_result(first)
    assert rendered.startswith(
        "Новых ответов после последней проверки нет.\nПоказываю актуальный разбор переговоров."
    )
    assert "Поставщик ответил — заявка #9" not in rendered
    assert "108" in rendered
    assert "20" in rendered
    assert "24" in rendered
    assert "Гуандун" in rendered and "Чжэцзян" in rendered
    assert "после упаковки" in rendered
    assert all(text not in rendered for text in TASK9_POLLUTION)
    assert "LEGACY POLLUTED SAVED ANALYSIS" not in rendered
    assert first.suggested_reply_zh in rendered
    assert first.draft_preview_ru in rendered
    assert "Сообщение поставщику не отправлялось." in rendered


def test_trusted_no_new_reply_without_valid_pending_does_not_expose_unsaved_ai_draft(monkeypatch) -> None:
    task, read_result = _trusted_no_new_reply_fixture(task_id=94)
    saved_pending: list[dict] = []

    async def load_task(*, task_id: int):
        assert task_id == task.task_id
        return task

    async def save_state(**kwargs):
        memory = kwargs["memory"]
        task.negotiation_memory_json = memory.to_dict()
        return memory

    async def save_pending(**kwargs):
        saved_pending.append(kwargs)
        return None

    async def load_pending(**kwargs):
        assert kwargs == {"task_id": 94, "telegram_user_id": 44}
        return task, None

    monkeypatch.setattr("app.services.check_1688_reply_service.get_negotiation_task", load_task)
    analyzer = _SequentialTask9GuardedDraftAnalyzer()
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(read_result),
        analyzer=analyzer,
        translation_service=_FakeTranslation(),
        negotiation_memory_saver=save_state,
        suggested_reply_saver=save_pending,
        pending_suggested_reply_loader=load_pending,
        audit_writer=lambda payload: None,
    )

    first = asyncio.run(service.check_reply(task_id=94, telegram_user_id=44))
    second = asyncio.run(service.check_reply(task_id=94, telegram_user_id=44))

    assert first.suggested_reply_status == "no_valid_pending"
    assert first.suggested_reply_zh is None
    assert first.suggested_reply_saved is False
    assert second.final_result == "no_new_reply"
    assert second.suggested_reply_status == "no_valid_pending"
    assert second.suggested_reply_zh is None
    assert second.draft_preview_ru is None
    assert second.draft_preview_status == "not_run"
    assert second.suggested_reply_saved is False
    assert analyzer.calls == 1
    assert len(saved_pending) == 1
    rendered = format_check_1688_reply_result(second)
    assert second.canonical_state is not None
    assert second.canonical_state.pending_draft.chinese not in rendered
    assert "Нет целостного сохранённого черновика" in rendered
    assert "/send_1688_reply" not in rendered


def test_canonical_draft_guard_uses_full_actionable_requirements_and_respects_deferred_facts() -> None:
    _, current, state = _task9_reconciled_state()
    plan = build_canonical_draft_guard_plan(state)

    assert {
        "pieces_per_box",
        "material",
        "available_sizes",
        "available_colors",
        "freight_calculation",
        "direct_kazakhstan_shipping",
        "individual_pair_box",
    } <= set(plan.actionable_fields)
    assert set(plan.deferred_fields) == {"box_dimensions", "carton_weight"}
    assert "请提供每箱数量。" in plan.fallback_draft_zh
    assert "请确认产品材质。" in plan.fallback_draft_zh
    assert "请提供可选尺寸。" in plan.fallback_draft_zh
    assert "请提供可选颜色。" in plan.fallback_draft_zh
    assert "请说明运费如何计算。" in plan.fallback_draft_zh
    assert "请问可以直接发货到哈萨克斯坦吗？" in plan.fallback_draft_zh
    assert "请确认是否每双单独装盒。" in plan.fallback_draft_zh
    assert "请提供包装/纸箱尺寸" not in plan.fallback_draft_zh
    assert "请提供每箱毛重" not in plan.fallback_draft_zh
    assert "包装箱尺寸和重量我们会按您所说等待装箱后提供。" in plan.fallback_draft_zh
    assert all(
        slot.variants
        and slot.variants[0].variant_id == f"{slot.semantic_key}:canonical"
        and slot.variants[0].chinese == slot.canonical_question_zh
        for slot in plan.actionable_question_slots
    )

    valid = validate_canonical_draft_contract(
        _structured_wording_for_slots(plan.actionable_question_slots),
        plan=plan,
    )
    assert valid.is_valid

    malformed = validate_canonical_draft_contract(None, plan=plan)
    assert malformed.is_valid is False
    assert malformed.malformed_structure is True
    assert malformed.missing_requirement_ids == plan.actionable_requirement_ids

    material_state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=state,
        observations=[
            *current,
            _observation(actor="supplier", origin="supplier_reply", text="产品材质是EVA。"),
        ],
    ).state
    material_plan = build_canonical_draft_guard_plan(material_state)
    material_reasked = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=(
                CanonicalDraftQuestionSelection(
                    requirement_id="requirement:sent_buyer_question:material",
                    variant_id="material:canonical",
                ),
            ),
        ),
        plan=material_plan,
    )

    assert material_reasked.extra_requirement_ids == ("requirement:sent_buyer_question:material",)
    assert material_reasked.missing_requirement_ids == material_plan.actionable_requirement_ids


def test_task9_wording_contract_uses_only_canonical_actionable_requirements() -> None:
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=[
            _observation(
                actor="buyer",
                origin="original_buyer_requirement",
                text="Нужна прямая доставка в Казахстан и отдельная коробка для каждой пары.",
            ),
            _observation(
                actor="buyer",
                origin="sent_buyer_question",
                text=(
                    "您好，请问采购20双时每双单价是多少？现在有现货吗？是否能在24小时内发货？"
                    "广东或浙江省内的国内运费是否免费？每箱装多少双？产品材质是什么？"
                    "可选尺寸和可选颜色有哪些？包装箱尺寸和每箱毛重是多少？"
                ),
            ),
            _observation(actor="buyer", origin="sent_buyer_question", text="运费如何计算？"),
            _observation(actor="supplier", origin="supplier_reply", text=TASK9_SUPPLIER_1),
            _observation(actor="supplier", origin="supplier_reply", text=TASK9_SUPPLIER_2),
        ],
    ).state
    plan = build_canonical_draft_guard_plan(state)

    assert set(plan.actionable_fields) == {
        "pieces_per_box",
        "material",
        "available_sizes",
        "available_colors",
        "freight_calculation",
        "direct_kazakhstan_shipping",
        "individual_pair_box",
    }
    assert set(plan.deferred_fields) == {"box_dimensions", "carton_weight"}
    facts = _facts(state)
    assert facts["unit_price"].normalized_value["amount"] == 108
    assert facts["unit_price"].normalized_value["quantity_context"] == {"amount": 20, "unit": "pair"}
    assert facts["stock_status"].normalized_value == "in_stock"
    assert facts["lead_time"].normalized_value == {"maximum_hours": 24}
    assert facts["domestic_shipping_cost"].normalized_value == {
        "cost": "free",
        "destinations": ["Guangdong", "Zhejiang"],
        "scope": "china_domestic",
    }
    assert plan.known_requirement_ids
    assert {"box_dimensions", "carton_weight"} == {
        item.semantic_key
        for item in state.requirements
        if item.requirement_id in plan.deferred_requirement_ids
    }

    natural_rewrite = _structured_wording_for_slots(plan.actionable_question_slots)
    accepted = validate_canonical_draft_contract(natural_rewrite, plan=plan)
    assert accepted.is_valid
    assembled = assemble_canonical_draft_wording(natural_rewrite, plan=plan)
    assert assembled.startswith("感谢您的回复。")
    assert assembled.endswith("谢谢。")
    assert "包装箱尺寸和重量我们会按您所说等待装箱后提供。" in assembled
    assert "请问每箱装多少双？" in assembled
    expected_assembled = (
        "感谢您的回复。"
        + "".join(
            next(
                variant.chinese
                for variant in slot.variants
                if variant.variant_id
                == next(
                    question.variant_id
                    for question in natural_rewrite.questions
                    if question.requirement_id == slot.requirement_id
                )
            )
            for slot in plan.actionable_question_slots
        )
        + "包装箱尺寸和重量我们会按您所说等待装箱后提供。"
        + "谢谢。"
    )
    assert assembled == expected_assembled

    omitted = validate_canonical_draft_contract(
        CanonicalDraftWording(questions=natural_rewrite.questions[:-1]),
        plan=plan,
    )
    assert omitted.is_valid is False
    assert omitted.missing_requirement_ids == (natural_rewrite.questions[-1].requirement_id,)

    known_requirement = next(
        requirement
        for requirement in state.requirements
        if requirement.requirement_id == plan.known_requirement_ids[0]
    )
    known_reasked = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=natural_rewrite.questions
            + (
                CanonicalDraftQuestionSelection(
                    requirement_id=known_requirement.requirement_id,
                    variant_id=f"{known_requirement.semantic_key}:canonical",
                ),
            ),
        ),
        plan=plan,
    )
    assert known_reasked.is_valid is False
    assert known_reasked.extra_requirement_ids == (known_requirement.requirement_id,)

    deferred_requirement = next(
        requirement
        for requirement in state.requirements
        if requirement.requirement_id == plan.deferred_requirement_ids[0]
    )
    deferred_reasked = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=natural_rewrite.questions
            + (
                CanonicalDraftQuestionSelection(
                    requirement_id=deferred_requirement.requirement_id,
                    variant_id=f"{deferred_requirement.semantic_key}:canonical",
                ),
            ),
        ),
        plan=plan,
    )
    assert deferred_reasked.is_valid is False
    assert deferred_reasked.extra_requirement_ids == (deferred_requirement.requirement_id,)

    material_slot = next(slot for slot in plan.actionable_question_slots if slot.semantic_key == "material")
    foreign_variant = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=tuple(
                CanonicalDraftQuestionSelection(
                    requirement_id=question.requirement_id,
                    variant_id=(
                        "pieces_per_box:canonical"
                        if question.requirement_id == material_slot.requirement_id
                        else question.variant_id
                    ),
                )
                for question in natural_rewrite.questions
            ),
        ),
        plan=plan,
    )
    assert foreign_variant.is_valid is False
    assert material_slot.requirement_id in foreign_variant.foreign_variant_requirement_ids

    unknown_variant = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=tuple(
                CanonicalDraftQuestionSelection(
                    requirement_id=question.requirement_id,
                    variant_id=(
                        "material:not_application_owned"
                        if question.requirement_id == material_slot.requirement_id
                        else question.variant_id
                    ),
                )
                for question in natural_rewrite.questions
            ),
        ),
        plan=plan,
    )
    assert unknown_variant.is_valid is False
    assert material_slot.requirement_id in unknown_variant.unknown_variant_requirement_ids

    duplicate_contract = validate_canonical_draft_contract(
        CanonicalDraftWording(
            questions=natural_rewrite.questions + (natural_rewrite.questions[0],),
        ),
        plan=plan,
    )
    assert duplicate_contract.is_valid is False
    assert duplicate_contract.duplicate_requirement_ids == (natural_rewrite.questions[0].requirement_id,)


def test_wording_parser_and_check_reject_unowned_text_or_variant_ids(monkeypatch) -> None:
    _, _, state = _task9_reconciled_state()
    plan = build_canonical_draft_guard_plan(state)

    natural_rewrite = _structured_wording_for_slots(plan.actionable_question_slots)
    valid_payload = {
        "questions": [
            {
                "requirement_id": question.requirement_id,
                "variant_id": question.variant_id,
            }
            for question in natural_rewrite.questions
        ],
    }

    class PayloadLLM:
        def __init__(self, payload) -> None:
            self.payload = payload

        async def rewrite_canonical_draft_json(self, **kwargs):
            assert kwargs["canonical_question_variants"]
            return self.payload

    def parse(payload):
        return asyncio.run(
            NegotiationReplyAnalyzer(llm_client=PayloadLLM(payload), use_llm=True).rewrite_canonical_draft(
                canonical_draft_zh=plan.fallback_draft_zh,
                question_slots=plan.actionable_question_slots,
                known_requirement_ids=plan.known_requirement_ids,
                deferred_requirement_ids=plan.deferred_requirement_ids,
                supplier_messages=[],
            )
        )

    assert parse(valid_payload) == natural_rewrite
    assert parse({"questions": valid_payload["questions"][:-1]}) is None
    assert parse(
        {"questions": valid_payload["questions"] + [valid_payload["questions"][0]]}
    ) is None
    assert parse(
        {
            "questions": valid_payload["questions"]
            + [
                {
                    "requirement_id": plan.known_requirement_ids[0],
                    "variant_id": "unit_price:canonical",
                },
            ],
        }
    ) is None
    material_payload = next(
        item for item in valid_payload["questions"] if item["variant_id"].startswith("material:")
    )
    foreign_payload = {
        "questions": [
            (
                {**item, "variant_id": "pieces_per_box:canonical"}
                if item is material_payload
                else item
            )
            for item in valid_payload["questions"]
        ],
    }
    assert parse(foreign_payload) is None
    unknown_payload = {
        "questions": [
            (
                {**item, "variant_id": "material:not_application_owned"}
                if item is material_payload
                else item
            )
            for item in valid_payload["questions"]
        ],
    }
    assert parse(unknown_payload) is None
    assert parse(
        {
            "questions": valid_payload["questions"],
            "text": "请问产品材质和最小起订量是多少？",
        }
    ) is None
    assert parse(
        {
            "questions": [
                (
                    {
                        **item,
                        "text": "请问产品材质和最小起订量是多少？",
                    }
                    if item is material_payload
                    else item
                )
                for item in valid_payload["questions"]
            ],
        }
    ) is None
    assert parse(
        {
            "questions": valid_payload["questions"],
            "free_form_text": "108元我们可以接受。",
        }
    ) is None
    assert parse(
        {
            "questions": valid_payload["questions"]
            + [
                {
                    "requirement_id": plan.deferred_requirement_ids[0],
                    "variant_id": "box_dimensions:canonical",
                },
            ],
        }
    ) is None

    outcome, _, saved_pending, _ = _run_trusted_no_new_reply_check(
        monkeypatch,
        analyzer=_FreeFormDraftAnalyzer(),
        task_id=96,
    )
    assert outcome.suggested_reply_status == "wording_unavailable_canonical_fallback"
    assert "108元我们可以接受" not in (outcome.suggested_reply_zh or "")
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh


def test_trusted_no_new_reply_reasked_known_fact_uses_canonical_contract_fallback(monkeypatch) -> None:
    outcome, saved_checks, saved_pending, audit_payloads = _run_trusted_no_new_reply_check(
        monkeypatch,
        analyzer=_WrongShadowAnalyzer(),
        task_id=92,
    )

    assert outcome.final_result == "no_new_reply"
    assert outcome.canonical_state is not None
    assert outcome.suggested_reply_status == "canonical_contract_fallback"
    assert outcome.suggested_reply_zh
    assert outcome.suggested_reply_zh != "请再次确认发货时间。"
    assert "发货时间" not in outcome.suggested_reply_zh
    assert outcome.draft_preview_status == "available"
    assert outcome.draft_preview_ru == f"Russian preview: {outcome.suggested_reply_zh}"
    assert "lead_time" in outcome.known_facts
    assert "lead_time" not in outcome.missing_fields
    assert saved_checks[0]["chinese_draft_reply"] == outcome.suggested_reply_zh
    assert saved_checks[0]["suggested_reply_status"] == "canonical_contract_fallback"
    assert saved_checks[0]["draft_preview_ru"] == outcome.draft_preview_ru
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh
    assert audit_payloads[-1]["suggested_reply_status"] == "canonical_contract_fallback"
    assert audit_payloads[-1]["chinese_draft_reply"] == outcome.suggested_reply_zh
    assert audit_payloads[-1]["draft_preview_ru"] == outcome.draft_preview_ru
    assert audit_payloads[-1]["draft_preview_status"] == "available"


def test_trusted_no_new_reply_wording_failure_uses_canonical_fallback(monkeypatch) -> None:
    outcome, saved_checks, saved_pending, audit_payloads = _run_trusted_no_new_reply_check(
        monkeypatch,
        analyzer=_FailingDraftAnalyzer(),
        task_id=93,
    )

    assert outcome.final_result == "no_new_reply"
    assert outcome.canonical_state is not None
    assert outcome.suggested_reply_status == "wording_failed_canonical_fallback"
    assert outcome.suggested_reply_failed is True
    assert outcome.canonical_state.pending_draft is not None
    assert outcome.suggested_reply_zh == outcome.canonical_state.pending_draft.chinese
    assert outcome.draft_preview_status == "available"
    assert outcome.draft_preview_ru == f"Russian preview: {outcome.suggested_reply_zh}"
    assert saved_checks[0]["chinese_draft_reply"] == outcome.suggested_reply_zh
    assert saved_checks[0]["suggested_reply_status"] == "wording_failed_canonical_fallback"
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh
    assert audit_payloads[-1]["suggested_reply_status"] == "wording_failed_canonical_fallback"
    assert audit_payloads[-1]["chinese_draft_reply"] == outcome.suggested_reply_zh
    assert audit_payloads[-1]["draft_preview_ru"] == outcome.draft_preview_ru


def test_trusted_no_new_reply_unavailable_wording_uses_canonical_fallback(monkeypatch) -> None:
    outcome, _, saved_pending, _ = _run_trusted_no_new_reply_check(
        monkeypatch,
        analyzer=_FallbackDraftAnalyzer(),
        task_id=95,
    )

    assert outcome.final_result == "no_new_reply"
    assert outcome.suggested_reply_status == "wording_unavailable_canonical_fallback"
    assert outcome.suggested_reply_zh == outcome.canonical_state.pending_draft.chinese
    assert saved_pending[0]["suggested_reply_text"] == outcome.suggested_reply_zh


def test_task9_no_new_reply_with_incomplete_snapshot_preserves_existing_evidence(monkeypatch) -> None:
    chat_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        "def_cbu_web_im/?offerId=999&touid=SupplierNine"
    )
    previous = _task9_polluted_state()
    supplier = BrowserChatMessageCandidate(
        text=TASK9_SUPPLIER_2,
        sender_guess="supplier",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=1,
    )
    incomplete_read = BrowserChatReadResult(
        success=True,
        messages=[supplier],
        latest_supplier_messages=[supplier],
        supplier_chat_url=chat_url,
        raw_url_loaded=True,
        current_url_raw_for_validation=chat_url,
        strict_chat_url_valid=True,
        chat_iframe_found=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=False,
        central_message_area_found=True,
    )
    task = SimpleNamespace(
        task_id=9,
        telegram_user_id=44,
        supplier_chat_url=chat_url,
        conditions=TASK9_ORIGINAL_REQUIREMENT,
        sent_message_ru=None,
        sent_message_zh=TASK9_SENT_ZH,
        negotiation_memory_json=previous.to_dict(),
        last_check_result_json={"last_seen_supplier_message_hash": _message_hash(TASK9_SUPPLIER_2)},
        last_supplier_messages_json=None,
    )

    async def load_task(*, task_id: int):
        assert task_id == 9
        return task

    saved_states = []

    async def save_state(**kwargs):
        saved_states.append(kwargs["memory"])
        return kwargs["memory"]

    monkeypatch.setattr(
        "app.services.check_1688_reply_service.get_negotiation_task",
        load_task,
    )
    service = Check1688ReplyService(
        browser_controller=_FakeBrowser(incomplete_read),
        negotiation_memory_saver=save_state,
        check_context_saver=lambda **kwargs: asyncio.sleep(0, result=True),
        audit_writer=lambda payload: None,
    )

    outcome = asyncio.run(service.check_reply(task_id=9, telegram_user_id=44))

    assert outcome.final_result == "no_new_reply"
    assert outcome.canonical_state is None
    assert saved_states == []
    assert all(
        item.validity == "active"
        for item in previous.observations
        if item.raw_text in TASK9_POLLUTION
    )


# Task 4 semantic contracts. These use only in-memory canonical observations;
# no browser, repository, or send path is exercised.
TASK4_BUYER_QUESTION = (
    "您好，我对这个产品感兴趣。请问可以发货到哈萨克斯坦吗？"
    "如果可以，通常使用什么运输方式？大概需要多长时间，运费是多少？"
    "另外，请问产品通常使用什么包装，运输过程中防护怎么样，是否容易损坏？谢谢。"
)
TASK4_WAREHOUSE_REPLY = "我们这边负责发到集运仓"
TASK4_ROUTE_KEY = "supplier_to_consolidation_warehouse"
TASK4_UNRESOLVED_KEYS = {
    "transit_time",
    "shipping_method",
    "freight_calculation",
    "direct_kazakhstan_shipping",
    "packaging_details",
    "protective_packaging",
}


def _task4_conversation_observation(
    *, actor: str, text: str, order: int | None, capture_id: str | None = None
):
    observation = build_negotiation_observation(
        actor=actor,
        origin="sent_buyer_question" if actor == "buyer" else "supplier_reply",
        raw_text=text,
        observed_at="2026-09-17T12:00:00Z" if order is not None else None,
        order=order,
        source_kind="browser_chat_reader",
        source_scope="task:4:central_conversation",
        source_trust="owner_validated_conversation_snapshot",
        source_snapshot_id=capture_id,
    )
    assert observation is not None
    return observation


def _task4_semantic_state(*observations, existing_six_requirements: bool = False):
    previous_state = None
    if existing_six_requirements:
        assert observations and observations[0].actor == "buyer"
        buyer = observations[0]
        previous_state = NegotiationMemory(
            schema_version=2,
            task_id=4,
            revision=3,
            observations=[buyer],
            requirements=[
                NegotiationRequirement(
                    requirement_id=f"requirement:sent_buyer_question:{key}",
                    semantic_key=key,
                    origin="sent_buyer_question",
                    relevant=True,
                    asked_to_supplier=True,
                    status="unresolved",
                    evidence_ids=(buyer.observation_id,),
                )
                for key in sorted(TASK4_UNRESOLVED_KEYS)
            ],
        )
    return CanonicalNegotiationBrain().ingest(
        task_id=4,
        previous_state=previous_state,
        observations=observations,
    ).state


def test_task4_warehouse_reply_creates_one_scoped_route_fact_with_original_evidence() -> None:
    buyer = _task4_conversation_observation(
        actor="buyer", text=TASK4_BUYER_QUESTION, order=1
    )
    seller = _task4_conversation_observation(
        actor="supplier", text=TASK4_WAREHOUSE_REPLY, order=2
    )
    state = _task4_semantic_state(buyer, seller)

    assert len(state.supplier_facts) == 1
    fact = state.supplier_facts[0]
    assert fact.semantic_key == TASK4_ROUTE_KEY
    assert fact.status == "confirmed"
    assert fact.normalized_value not in (None, False)
    assert fact.raw_value == TASK4_WAREHOUSE_REPLY
    assert fact.evidence_ids == (seller.observation_id,)
    assert not state.state_conflicts


def test_task4_warehouse_reply_does_not_infer_direct_or_other_terms() -> None:
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        _task4_conversation_observation(
            actor="supplier", text=TASK4_WAREHOUSE_REPLY, order=2
        ),
        existing_six_requirements=True,
    )
    facts = _facts(state)

    assert "direct_kazakhstan_shipping" not in facts  # neither true nor false
    assert "china_forwarder_shipping" not in facts  # warehouse country is unknown
    assert not TASK4_UNRESOLVED_KEYS.intersection(facts)


@pytest.mark.parametrize("semantic_key", sorted(TASK4_UNRESOLVED_KEYS))
def test_task4_warehouse_reply_leaves_each_buyer_requirement_unresolved(
    semantic_key: str,
) -> None:
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        _task4_conversation_observation(
            actor="supplier", text=TASK4_WAREHOUSE_REPLY, order=2
        ),
        existing_six_requirements=True,
    )

    assert _requirements(state)[("sent_buyer_question", semantic_key)].status == "unresolved"


@pytest.mark.parametrize(
    ("buyer_text", "affirmative", "target_key"),
    (
        ("可以发货到哈萨克斯坦吗？", "可以的", "direct_kazakhstan_shipping"),
        ("可以加固包装吗？", "亲 可以的", "protective_packaging"),
        ("可以加固包装吗？", "可以", "protective_packaging"),
        ("可以加固包装吗？", "可以的", "protective_packaging"),
    ),
    ids=("kazakhstan-can-ship", "dear-can-reinforce", "can-reinforce", "can-do-reinforce"),
)
def test_task4_single_yes_no_affirmative_resolves_only_proven_question(
    buyer_text: str, affirmative: str, target_key: str
) -> None:
    buyer = _task4_conversation_observation(
        actor="buyer", text=buyer_text, order=1, capture_id="same-proven-capture"
    )
    seller = _task4_conversation_observation(
        actor="supplier", text=affirmative, order=2, capture_id="same-proven-capture"
    )
    state = _task4_semantic_state(buyer, seller)

    assert set(_facts(state)) == {target_key}
    fact = _facts(state)[target_key]
    assert fact.status == "confirmed"
    assert fact.normalized_value is True
    assert fact.evidence_ids == (seller.observation_id,)
    assert _requirements(state)[("sent_buyer_question", target_key)].status == "confirmed"


def test_task4_multi_question_affirmative_does_not_guess_or_mass_resolve() -> None:
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        _task4_conversation_observation(actor="supplier", text="亲 可以的", order=2),
        existing_six_requirements=True,
    )

    assert state.supplier_facts == []
    for key in TASK4_UNRESOLVED_KEYS:
        assert _requirements(state)[("sent_buyer_question", key)].status == "unresolved"


@pytest.mark.parametrize(
    ("intervening_actor", "intervening_text"),
    (
        (None, None),  # No timestamp or DOM order proves the buyer/seller sequence.
        ("buyer", "您好"),
        ("supplier", "请稍等"),
    ),
    ids=("chronology-unproven", "intervening-buyer", "intervening-supplier"),
)
def test_task4_contextual_affirmative_requires_proven_adjacent_chronology(
    intervening_actor: str | None, intervening_text: str | None
) -> None:
    unproven = intervening_actor is None
    observations = [
        _task4_conversation_observation(
            actor="buyer", text="可以加固包装吗？", order=None if unproven else 1
        )
    ]
    if intervening_actor is not None and intervening_text is not None:
        observations.append(
            _task4_conversation_observation(
                actor=intervening_actor, text=intervening_text, order=2
            )
        )
    observations.append(
        _task4_conversation_observation(
            actor="supplier", text="可以的", order=None if unproven else 3
        )
    )
    state = _task4_semantic_state(*observations)

    assert "protective_packaging" not in _facts(state)
    assert _requirements(state)[
        ("sent_buyer_question", "protective_packaging")
    ].status == "unresolved"


def test_task4_standalone_affirmative_does_not_invent_a_target() -> None:
    state = _task4_semantic_state(
        _task4_conversation_observation(actor="supplier", text="可以的", order=1)
    )

    assert state.supplier_facts == []
    assert state.requirements == []


@pytest.mark.parametrize(
    ("supplier_text", "expected"),
    (
        ("我们可以直接发货到哈萨克斯坦。", True),
        ("我们不能直接发货到哈萨克斯坦。", False),
    ),
    ids=("explicit-direct-confirmation", "explicit-direct-refusal"),
)
def test_task4_explicit_direct_shipping_has_its_own_fact(
    supplier_text: str, expected: bool
) -> None:
    seller = _task4_conversation_observation(actor="supplier", text=supplier_text, order=2)
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        seller,
    )

    fact = _facts(state)["direct_kazakhstan_shipping"]
    assert fact.normalized_value is expected
    assert fact.evidence_ids == (seller.observation_id,)
    assert TASK4_ROUTE_KEY not in _facts(state)


def test_task4_warehouse_then_explicit_direct_confirmation_keeps_both_facts() -> None:
    warehouse = _task4_conversation_observation(
        actor="supplier", text=TASK4_WAREHOUSE_REPLY, order=2
    )
    direct = _task4_conversation_observation(
        actor="supplier", text="我们也可以直接发货到哈萨克斯坦。", order=3
    )
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        warehouse,
        direct,
    )

    facts = _facts(state)
    assert facts[TASK4_ROUTE_KEY].evidence_ids == (warehouse.observation_id,)
    assert facts["direct_kazakhstan_shipping"].normalized_value is True
    assert facts["direct_kazakhstan_shipping"].evidence_ids == (direct.observation_id,)
    assert not state.state_conflicts


def test_task4_forwarder_international_leg_is_not_seller_direct_shipping() -> None:
    seller = _task4_conversation_observation(
        actor="supplier", text="我们发到集运仓，然后货代发到哈萨克斯坦", order=2
    )
    state = _task4_semantic_state(
        _task4_conversation_observation(
            actor="buyer", text=TASK4_BUYER_QUESTION, order=1
        ),
        seller,
    )

    facts = _facts(state)
    assert "direct_kazakhstan_shipping" not in facts
    assert facts[TASK4_ROUTE_KEY].evidence_ids == (seller.observation_id,)
    assert _requirements(state)[
        ("sent_buyer_question", "direct_kazakhstan_shipping")
    ].status == "unresolved"


@pytest.mark.parametrize(
    "seller_text",
    (
        "我们这边不负责发到集运仓",
        "我们这边只负责包装，货代发到集运仓",
        "我们这边只负责包装货代发到集运仓",
        "“我们负责发到集运仓吗”",
        "货代说我们负责发到集运仓",
    ),
    ids=(
        "negated-responsibility",
        "forwarder-with-comma",
        "forwarder-without-comma",
        "quoted-warehouse-question",
        "forwarder-quoted-we",
    ),
)
def test_task4_safety_warehouse_requires_seller_responsibility(seller_text: str) -> None:
    seller = _task4_conversation_observation(actor="supplier", text=seller_text, order=2)
    state = _task4_semantic_state(seller)

    assert TASK4_ROUTE_KEY not in _facts(state)


@pytest.mark.parametrize(
    "seller_text",
    ("We won't ship directly to Kazakhstan", "We can't directly ship to Kazakhstan"),
    ids=("wont-ship-directly", "cant-directly-ship"),
)
def test_task4_safety_english_direct_refusal_is_false(seller_text: str) -> None:
    seller = _task4_conversation_observation(
        actor="supplier", text=seller_text, order=2
    )
    state = _task4_semantic_state(seller)

    fact = _facts(state)["direct_kazakhstan_shipping"]
    assert fact.normalized_value is False
    assert fact.evidence_ids == (seller.observation_id,)


@pytest.mark.parametrize(
    "seller_text",
    (
        "We use a forwarder to ship to Kazakhstan",
        "We can ship directly to Kazakhstan, using a forwarder",
        "我们可以直接发到哈萨克斯坦，货代负责国际段",
    ),
    ids=("forwarder-route", "separate-english-clause", "separate-chinese-clause"),
)
def test_task4_safety_forwarder_route_is_not_seller_direct(seller_text: str) -> None:
    seller = _task4_conversation_observation(
        actor="supplier", text=seller_text, order=2
    )
    state = _task4_semantic_state(seller)

    assert "direct_kazakhstan_shipping" not in _facts(state)


@pytest.mark.parametrize(
    "seller_text",
    ("我们不直接发到哈萨克斯坦", "我们不负责发到哈萨克斯坦", "我们不会直接发到哈萨克斯坦"),
    ids=("not-direct", "not-responsible", "will-not-directly"),
)
def test_task4_safety_chinese_explicit_direct_refusal_is_false(seller_text: str) -> None:
    seller = _task4_conversation_observation(actor="supplier", text=seller_text, order=2)
    state = _task4_semantic_state(seller)

    fact = _facts(state)["direct_kazakhstan_shipping"]
    assert fact.normalized_value is False
    assert fact.evidence_ids == (seller.observation_id,)


def test_task4_safety_quoted_buyer_question_is_not_seller_direct_confirmation() -> None:
    seller = _task4_conversation_observation(
        actor="supplier",
        text="“可以直接发到哈萨克斯坦吗？”\n我们这边只负责发到集运仓",
        order=2,
    )
    state = _task4_semantic_state(seller)

    assert "direct_kazakhstan_shipping" not in _facts(state)
    assert _facts(state)[TASK4_ROUTE_KEY].evidence_ids == (seller.observation_id,)


def test_task4_safety_quoted_buyer_question_without_question_mark_is_not_a_fact() -> None:
    seller = _task4_conversation_observation(
        actor="supplier", text='"可以直接发到哈萨克斯坦吗"', order=2
    )
    state = _task4_semantic_state(seller)

    assert "direct_kazakhstan_shipping" not in _facts(state)


@pytest.mark.parametrize(
    "buyer_text",
    (
        "可以发货到哈萨克斯坦，发货前能拍照吗？",
        "可以发货到哈萨克斯坦发货前能拍照吗？",
    ),
    ids=("with-comma", "without-comma"),
)
def test_task4_safety_short_yes_does_not_answer_an_unmodeled_question(
    buyer_text: str,
) -> None:
    buyer = replace(
        _task4_conversation_observation(
            actor="buyer", text=buyer_text, order=1
        ),
        source_snapshot_id="same-proven-capture",
    )
    seller = replace(
        _task4_conversation_observation(actor="supplier", text="可以的", order=2),
        source_snapshot_id="same-proven-capture",
    )
    state = _task4_semantic_state(buyer, seller)

    assert "direct_kazakhstan_shipping" not in _facts(state)
    assert _requirements(state)[
        ("sent_buyer_question", "direct_kazakhstan_shipping")
    ].status == "unresolved"


# Phase 2C: the different-captures case moved to the new contract — a bare
# yes/no closes a topic whose question is the unique trusted sent_buyer_question
# text in history, even across snapshots (test_history_path_closes_unique_topic_
# across_snapshots in test_2c_robustness_and_recognition.py).  Snapshot-less
# shapes stay fail-closed here.
@pytest.mark.parametrize(
    ("buyer_snapshot", "seller_snapshot"),
    ((None, None), (None, "later-capture")),
    ids=("both-missing", "buyer-missing"),
)
def test_task4_safety_short_yes_needs_same_capture_proof(
    buyer_snapshot: str | None, seller_snapshot: str | None
) -> None:
    buyer = replace(
        _task4_conversation_observation(
            actor="buyer", text="可以发货到哈萨克斯坦吗？", order=1
        ),
        source_snapshot_id=buyer_snapshot,
    )
    seller = replace(
        _task4_conversation_observation(actor="supplier", text="可以", order=2),
        source_snapshot_id=seller_snapshot,
    )
    state = _task4_semantic_state(buyer, seller)

    assert "direct_kazakhstan_shipping" not in _facts(state)
    assert _requirements(state)[
        ("sent_buyer_question", "direct_kazakhstan_shipping")
    ].status == "unresolved"
