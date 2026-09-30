from __future__ import annotations

from types import SimpleNamespace

from app.browser import controller_1688 as controller
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    _browser_translation_parent_observation_id,
    _candidate_logical_message_key,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    build_negotiation_observation,
    canonical_translation_values,
)


CORE_FRAME_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    "def_cbu_web_im_core/index.html"
)
SOURCE_SCOPE = "task:9001:central_conversation"
TASK9_MESSAGES = (
    "免运费到广东省或者浙江省",
    (
        "如果您采购20双，每双单价给您108元。 "
        "装箱后会给您提供包装箱尺寸和重量。 现货批发，24小时内发货"
    ),
    "您好",
    "您咨询的订单要下单吗？",
)
TASK9_TRANSLATIONS = (
    "Бесплатная доставка в провинции Гуандун или Чжэцзян.",
    (
        "Если вы приобретете 20 пар, цена за одну пару составит 108 юаней. "
        "Размер и вес коробки сообщат после упаковки. Товар в наличии, отправка в течение 24 часов."
    ),
    "Здравствуйте.",
    "Хотите ли вы разместить заказ?",
)


class _NoBrowser:
    pass


class _NoTranslation:
    def translate_supplier_message(self, _text: str) -> SimpleNamespace:
        return SimpleNamespace(translated_text="")


def _candidate(
    text: str,
    *,
    order: int,
    timestamp: str,
    owner_selector: str,
    owner_message_id: str | None = None,
    sender_reason: str = "test_supplier",
) -> BrowserChatMessageCandidate:
    return BrowserChatMessageCandidate(
        text=text,
        sender_guess="supplier",
        sender_reason=sender_reason,
        timestamp=timestamp,
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        selector=owner_selector + " > pre.edit",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=order,
        candidate_source="message_dom",
        frame_role="conversation",
        owner_kind="conversational_message",
        owner_selector=owner_selector,
        owner_class="message-item incoming",
        owner_message_id=owner_message_id,
    )


def _read_result(messages: list[BrowserChatMessageCandidate]) -> BrowserChatReadResult:
    return BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=messages,
        strict_chat_url_valid=True,
        chat_history_loaded=True,
        central_message_area_found=True,
        conversation_present=True,
    )


def _canonical_supplier_observations(
    messages: list[BrowserChatMessageCandidate],
) -> list:
    service = Check1688ReplyService(
        browser_controller=_NoBrowser(),
        translation_service=_NoTranslation(),
        audit_writer=lambda _payload: None,
    )
    observations = service._canonical_observations(
        task=SimpleNamespace(
            task_id=9001,
            conditions=None,
            sent_message_ru=None,
            sent_message_zh=None,
        ),
        read_result=_read_result(messages),
        incoming_candidates=messages,
        combined_translation_ru=None,
        translation_status="ok",
    )
    return [
        item
        for item in observations
        if item.actor == "supplier" and item.source_kind == "browser_chat_reader"
    ]


def test_reader_preserves_owner_local_identity_and_timestamp() -> None:
    raw = {
        "text": "您好",
        "sender_guess": "supplier",
        "timestamp": "2026-08-25 10:00:00",
        "owner_message_id": "data-msg-id:stable-1",
        "owner_kind": "conversational_message",
        "owner_selector": "div.message-item:nth-of-type(8)",
        "owner_class": "message-item incoming",
        "candidate_zone": "central_chat",
        "candidate_source": "message_dom",
        "message_type": "message",
    }

    candidate = controller._chat_message_candidate_from_raw(
        raw,
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
    )

    assert candidate is not None
    assert candidate.timestamp == "2026-08-25 10:00:00"
    assert candidate.owner_message_id == "data-msg-id:stable-1"
    assert "timestamp: owner.timestamp" in controller.CHAT_READER_MESSAGE_SCAN_JS
    assert "owner_message_id: owner.messageId" in controller.CHAT_READER_MESSAGE_SCAN_JS


def test_same_logical_message_survives_snapshot_order_and_selector_drift() -> None:
    text = "现货批发，24小时内发货"
    first_candidate = _candidate(
        text,
        order=20,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(2)",
        owner_message_id="data-msg-id:supplier-24h",
    )
    later_candidate = _candidate(
        text,
        order=90,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(9)",
        owner_message_id="data-msg-id:supplier-24h",
    )
    first = _canonical_supplier_observations([first_candidate])[0]
    later = _canonical_supplier_observations([later_candidate])[0]

    assert first.observation_id == later.observation_id
    first_state = CanonicalNegotiationBrain().ingest(
        task_id=9001,
        previous_state=None,
        observations=[first],
    ).state
    later_result = CanonicalNegotiationBrain().ingest(
        task_id=9001,
        previous_state=first_state,
        observations=[later],
    )
    later_state = later_result.state

    active = [item for item in later_state.observations if item.validity == "active"]
    lead_time = next(item for item in later_state.supplier_facts if item.semantic_key == "lead_time")
    assert [item.observation_id for item in active] == [first.observation_id]
    assert lead_time.evidence_ids == (first.observation_id,)
    assert later_result.semantic_changed is False
    assert later_state.revision == first_state.revision
    assert later_state.to_dict() == first_state.to_dict()


def test_structural_owner_is_stable_but_repeated_identical_messages_remain_distinct() -> None:
    first = _candidate(
        "您好",
        order=10,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(2)",
    )
    same_later_snapshot = _candidate(
        "您好",
        order=80,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(2)",
    )
    repeated_later = _candidate(
        "您好",
        order=90,
        timestamp="2026-08-25 10:05:00",
        owner_selector="div.message-item:nth-of-type(9)",
    )

    assert _candidate_logical_message_key(first, source_scope=SOURCE_SCOPE) == (
        _candidate_logical_message_key(same_later_snapshot, source_scope=SOURCE_SCOPE)
    )
    observations = _canonical_supplier_observations([first, repeated_later])
    assert len({item.observation_id for item in observations}) == 2


def test_translation_parent_uses_same_owner_not_nearest_supplier_message() -> None:
    hello = _candidate(
        "您好",
        order=10,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(2)",
    )
    question = _candidate(
        "您咨询的订单要下单吗？",
        order=20,
        timestamp="2026-08-25 10:01:00",
        owner_selector="div.message-item:nth-of-type(3)",
    )
    hello_observation, question_observation = _canonical_supplier_observations([hello, question])
    hello_translation = _candidate(
        "Здравствуйте.",
        order=30,
        timestamp="2026-08-25 10:00:00",
        owner_selector=hello.owner_selector or "",
        sender_reason="test_supplier|browser_translation_fallback",
    )
    question_translation = _candidate(
        "Хотите ли вы разместить заказ?",
        order=31,
        timestamp="2026-08-25 10:01:00",
        owner_selector=question.owner_selector or "",
        sender_reason="test_supplier|browser_translation_fallback",
    )
    preceding = [(hello, hello_observation), (question, question_observation)]

    assert _browser_translation_parent_observation_id(hello_translation, preceding) == (
        hello_observation.observation_id
    )
    assert _browser_translation_parent_observation_id(question_translation, preceding) == (
        question_observation.observation_id
    )


def test_identical_supplier_messages_keep_distinct_translations_and_stable_revision() -> None:
    first_candidate = _candidate(
        "您好",
        order=10,
        timestamp="2026-08-25 10:00:00",
        owner_selector="div.message-item:nth-of-type(2)",
        owner_message_id="A",
    )
    second_candidate = _candidate(
        "您好",
        order=20,
        timestamp="2026-08-25 10:01:00",
        owner_selector="div.message-item:nth-of-type(3)",
        owner_message_id="B",
    )
    originals = _canonical_supplier_observations([first_candidate, second_candidate])
    assert len(originals) == 2
    assert len({item.observation_id for item in originals}) == 2

    preceding = list(zip([first_candidate, second_candidate], originals, strict=True))
    translation_candidates = [
        _candidate(
            "Здравствуйте",
            order=11,
            timestamp="2026-08-25 10:00:00",
            owner_selector=first_candidate.owner_selector or "",
            owner_message_id="A",
            sender_reason="test_supplier|browser_translation_fallback",
        ),
        _candidate(
            "你好",
            order=21,
            timestamp="2026-08-25 10:01:00",
            owner_selector=second_candidate.owner_selector or "",
            owner_message_id="B",
            sender_reason="test_supplier|browser_translation_fallback",
        ),
    ]
    translation_parents = [
        _browser_translation_parent_observation_id(candidate, preceding)
        for candidate in translation_candidates
    ]
    assert translation_parents == [item.observation_id for item in originals]

    translations = []
    for index, (candidate, parent_id) in enumerate(
        zip(translation_candidates, translation_parents, strict=True),
        start=1,
    ):
        observation = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=candidate.text,
            observed_at=candidate.timestamp,
            order=candidate.dom_order,
            source_hash=f"same-text-translation-{index}",
            source_kind="browser_translation_fallback",
            source_scope=SOURCE_SCOPE,
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id="same-text-two-owners",
            translation_for_observation_id=parent_id,
            logical_message_key=parent_id,
        )
        assert observation is not None
        translations.append(observation)

    result = CanonicalNegotiationBrain().ingest(
        task_id=9001,
        previous_state=None,
        observations=[*originals, *translations],
    )
    state = result.state
    active_originals = [
        item
        for item in state.observations
        if item.validity == "active" and item.source_kind == "browser_chat_reader"
    ]
    active_translations = [
        item
        for item in state.observations
        if item.validity == "active" and item.source_kind == "browser_translation_fallback"
    ]

    assert [item.observation_id for item in active_originals] == [
        item.observation_id for item in originals
    ]
    assert {
        item.translation_for_observation_id: item.raw_text for item in active_translations
    } == {
        originals[0].observation_id: "Здравствуйте",
        originals[1].observation_id: "你好",
    }
    assert len(active_translations) == 2
    assert len({item.observation_id for item in state.observations}) == 4
    assert canonical_translation_values(state) == ["Здравствуйте", "你好"]

    repeated = CanonicalNegotiationBrain().ingest(
        task_id=9001,
        previous_state=state,
        observations=[*originals, *translations],
    )
    assert repeated.semantic_changed is False
    assert repeated.state.revision == state.revision
    assert repeated.state.to_dict() == state.to_dict()


def test_task9_four_translation_pairs_do_not_shift_or_become_supplier_facts() -> None:
    originals = []
    translations = []
    for index, (raw_text, translated_text) in enumerate(
        zip(TASK9_MESSAGES, TASK9_TRANSLATIONS, strict=True),
        start=1,
    ):
        original = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=raw_text,
            translation_status="unavailable",
            order=index * 10,
            source_hash=f"original-{index}",
            source_kind="browser_chat_reader",
            source_scope="task:9:central_conversation",
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id="task9-current",
            logical_message_key=f"task9-owner-{index}",
        )
        assert original is not None
        fallback = build_negotiation_observation(
            actor="supplier",
            origin="supplier_reply",
            raw_text=translated_text,
            order=None,
            source_hash=f"translation-{index}",
            source_kind="browser_translation_fallback",
            source_scope="task:9:central_conversation",
            source_trust="owner_validated_conversation_snapshot",
            source_snapshot_id="task9-current",
            translation_for_observation_id=original.observation_id,
            logical_message_key=original.observation_id,
        )
        assert fallback is not None
        originals.append(original)
        translations.append(fallback)

    without_translations = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=originals,
    ).state
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=[*originals, *translations],
    ).state
    pairs = {
        item.translation_for_observation_id: item.raw_text
        for item in state.observations
        if item.source_kind == "browser_translation_fallback" and item.validity == "active"
    }

    assert pairs == {
        original.observation_id: translated
        for original, translated in zip(originals, TASK9_TRANSLATIONS, strict=True)
    }
    assert canonical_translation_values(state) == list(TASK9_TRANSLATIONS)
    assert state.supplier_facts == without_translations.supplier_facts
    assert state.requirements == without_translations.requirements
    assert state.state_conflicts == without_translations.state_conflicts
    assert all(
        evidence_id in {item.observation_id for item in originals}
        for fact in state.supplier_facts
        for evidence_id in fact.evidence_ids
    )
