from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest

import app.services.check_1688_reply_service as check_reply_module
import app.services.send_1688_reply_service as send_reply_module
from app.browser.controller_1688 import BrowserChatMessageCandidate, BrowserChatReadResult
from app.services.check_1688_reply_service import (
    Check1688ReplyService,
    _conversation_supplier_candidates,
)
from app.services.negotiation_brain_service import (
    CanonicalNegotiationBrain,
    build_negotiation_observation,
)


TASK9_BUYER_QUESTION = "您好，我对这个产品感兴趣。请问可以发货到哈萨克斯坦吗？谢谢。"
TASK9_AFFIRMATIVE = "可以的"
TASK9_SUPPLIER_QUESTION = "个人使用吗？"
SOURCE_SCOPE = "task:9:central_conversation"
SNAPSHOT_ID = "task9-trusted-conversation-snapshot"
TARGET_CHAT_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    "def_cbu_web_im/?offerId=999&touid=SupplierNine"
)
TARGET_FRAME_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    "def_cbu_web_im_core/?offerId=999&touid=SupplierNine"
)
LIVE_OFFER_ID = "1069408891304"
LIVE_SITE_ID = "cnalichn"
LIVE_SELLER_ID = "沃吉特批发"
LIVE_TOUID = LIVE_SITE_ID + LIVE_SELLER_ID


def _namespace_query(
    *,
    touid: str = LIVE_TOUID,
    siteid: str | None = LIVE_SITE_ID,
    source_payload: str | None = None,
    trace_payload: str | None = None,
    extra_parts: tuple[str, ...] = (),
) -> str:
    if source_payload is None:
        source_payload = json.dumps(
            {"targetLoginId": LIVE_SELLER_ID, "offerId": LIVE_OFFER_ID},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if trace_payload is None:
        trace_payload = json.dumps(
            {"targetLoginId": LIVE_SELLER_ID},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    parts = [f"offerId={LIVE_OFFER_ID}", f"touid={quote(touid)}"]
    if siteid is not None:
        parts.append(f"siteid={quote(siteid)}")
    parts.extend(
        (
            f"sourceValue={quote(source_payload)}",
            f"traceParams={quote(trace_payload)}",
            *extra_parts,
        )
    )
    return "&".join(parts)


def _chat_urls_from_query(query: str) -> tuple[str, str]:
    prefix = "https://air.1688.com/app/ocms-fusion-components-1688/"
    return (
        f"{prefix}def_cbu_web_im/?{query}",
        f"{prefix}def_cbu_web_im_core/?{query}",
    )


LIVE_CHAT_URL, LIVE_FRAME_URL = _chat_urls_from_query(_namespace_query())


def _candidate(
    *,
    actor: str,
    text: str,
    owner_message_id: str,
    dom_order: int,
    timestamp: str,
    trusted: bool = True,
    page_url: str | None = TARGET_CHAT_URL,
    frame_url: str | None = TARGET_FRAME_URL,
) -> BrowserChatMessageCandidate:
    return BrowserChatMessageCandidate(
        text=text,
        sender_guess="user" if actor == "buyer" else "supplier",
        timestamp=timestamp,
        frame_url=frame_url,
        page_url=page_url,
        candidate_zone="central_chat",
        message_type="message",
        dom_order=dom_order,
        candidate_source="message_dom" if trusted else "text_node",
        frame_role="conversation",
        owner_kind="conversational_message",
        owner_selector=f"[data-message-id='{owner_message_id}']",
        owner_message_id=owner_message_id,
    )


def _read_result(
    messages: list[BrowserChatMessageCandidate],
    *,
    chat_url: str = TARGET_CHAT_URL,
    pages_count: int = 1,
) -> BrowserChatReadResult:
    suppliers = [message for message in messages if message.sender_guess == "supplier"]
    return BrowserChatReadResult(
        success=True,
        messages=messages,
        latest_supplier_messages=suppliers,
        browser_started=True,
        chat_opened=True,
        supplier_chat_url=chat_url,
        pages_count=pages_count,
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


def _canonical_state_from_reader(
    messages: list[BrowserChatMessageCandidate],
    *,
    chat_url: str = TARGET_CHAT_URL,
    pages_count: int = 1,
):
    read_result = _read_result(messages, chat_url=chat_url, pages_count=pages_count)
    task = SimpleNamespace(
        task_id=9,
        product_url="https://detail.1688.com/offer/999.html",
        supplier_url="https://detail.1688.com/offer/999.html",
        supplier_chat_url=chat_url,
        conditions=None,
        sent_message_ru=None,
        sent_message_zh=None,
    )
    service = Check1688ReplyService(audit_writer=lambda payload: None)
    observations = service._canonical_observations(
        task=task,
        read_result=read_result,
        incoming_candidates=_conversation_supplier_candidates(read_result),
        combined_translation_ru=None,
        translation_status="unavailable",
    )
    state = CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=observations,
    ).state
    return observations, state


def _observation(
    *,
    actor: str,
    text: str,
    order: int | None,
    snapshot_id: str | None = SNAPSHOT_ID,
    source_trust: str = "owner_validated_conversation_snapshot",
    logical_message_key: str | None = None,
):
    observation = build_negotiation_observation(
        actor=actor,
        origin="sent_buyer_question" if actor == "buyer" else "supplier_reply",
        raw_text=text,
        observed_at=(
            "2026-09-20T10:00:00Z"
            if actor == "buyer"
            else "2026-09-20T10:00:01Z"
        ),
        order=order,
        source_hash=f"hash:{actor}:{logical_message_key or text}",
        source_kind="browser_chat_reader",
        source_scope=SOURCE_SCOPE,
        source_trust=source_trust,
        source_snapshot_id=snapshot_id,
        logical_message_key=logical_message_key,
    )
    assert observation is not None
    return observation


def _state(*observations):
    return CanonicalNegotiationBrain().ingest(
        task_id=9,
        previous_state=None,
        observations=observations,
    ).state


def _facts(state):
    return {fact.semantic_key: fact for fact in state.supplier_facts}


def _assert_no_shipping_fact(state) -> None:
    assert "direct_kazakhstan_shipping" not in _facts(state)


def test_task9_production_shape_uses_one_shared_snapshot_and_distinct_sequence() -> None:
    buyer_first = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-task9-question",
        dom_order=310000,
        timestamp="2026-09-20T10:00:00Z",
    )
    buyer_duplicate = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-task9-question",
        dom_order=310010,
        timestamp="2026-09-20T10:00:00Z",
    )
    affirmative = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-task9-affirmative",
        dom_order=40000,
        timestamp="2026-09-20T10:00:01Z",
    )
    supplier_question = _candidate(
        actor="supplier",
        text=TASK9_SUPPLIER_QUESTION,
        owner_message_id="supplier-task9-personal-use",
        dom_order=50000,
        timestamp="2026-09-20T10:00:02Z",
    )

    observations, state = _canonical_state_from_reader(
        [buyer_first, buyer_duplicate, affirmative, supplier_question]
    )
    conversation = [
        item
        for item in observations
        if item.source_kind == "browser_chat_reader"
    ]
    buyers = [item for item in conversation if item.actor == "buyer"]
    suppliers = [item for item in conversation if item.actor == "supplier"]

    assert len(buyers) == 1
    assert [item.raw_text for item in suppliers] == [
        TASK9_AFFIRMATIVE,
        TASK9_SUPPLIER_QUESTION,
    ]
    snapshot_ids = {item.source_snapshot_id for item in conversation}
    assert len(snapshot_ids) == 1
    assert next(iter(snapshot_ids))
    assert [item.order for item in conversation] == [1, 2, 3]

    shipping = _facts(state)["direct_kazakhstan_shipping"]
    affirmative_observation = next(
        item for item in suppliers if item.raw_text == TASK9_AFFIRMATIVE
    )
    assert shipping.status == "confirmed"
    assert shipping.normalized_value is True
    assert shipping.evidence_ids == (affirmative_observation.observation_id,)
    assert "direct_kazakhstan_shipping" not in state.unanswered_fields
    assert state.pending_draft is None or "哈萨克斯坦" not in state.pending_draft.chinese
    assert any(item.raw_text == TASK9_SUPPLIER_QUESTION for item in state.observations)
    assert all(fact.raw_value != TASK9_SUPPLIER_QUESTION for fact in state.supplier_facts)


def test_task9_live_namespace_shape_resolves_one_trusted_seller_and_context() -> None:
    messages = [
        _candidate(
            actor="buyer",
            text=TASK9_BUYER_QUESTION,
            owner_message_id="live-namespace-buyer",
            dom_order=10,
            timestamp="2026-09-20T10:00:00Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_AFFIRMATIVE,
            owner_message_id="live-namespace-affirmative",
            dom_order=20,
            timestamp="2026-09-20T10:00:01Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_SUPPLIER_QUESTION,
            owner_message_id="live-namespace-question",
            dom_order=30,
            timestamp="2026-09-20T10:00:02Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
    ]

    observations, state = _canonical_state_from_reader(
        messages,
        chat_url=LIVE_CHAT_URL,
    )
    conversation = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]

    assert check_reply_module._seller_identity_from_chat_url(LIVE_CHAT_URL) == LIVE_SELLER_ID
    assert check_reply_module._trusted_candidate_conversation_boundary(
        messages[0],
        target_chat_url=LIVE_CHAT_URL,
    )
    assert len({item.source_snapshot_id for item in conversation}) == 1
    assert conversation[0].source_snapshot_id
    assert [item.order for item in conversation] == [1, 2, 3]
    assert _facts(state)["direct_kazakhstan_shipping"].normalized_value is True


def test_task9_blank_chrome_tab_does_not_block_the_live_target_sequence() -> None:
    messages = [
        _candidate(
            actor="buyer",
            text=TASK9_BUYER_QUESTION,
            owner_message_id="blank-tab-buyer",
            dom_order=10,
            timestamp="2026-09-20T10:00:00Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_AFFIRMATIVE,
            owner_message_id="blank-tab-affirmative",
            dom_order=20,
            timestamp="2026-09-20T10:00:01Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_SUPPLIER_QUESTION,
            owner_message_id="blank-tab-question",
            dom_order=30,
            timestamp="2026-09-20T10:00:02Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
    ]

    observations, state = _canonical_state_from_reader(
        messages,
        chat_url=LIVE_CHAT_URL,
        pages_count=2,
    )
    conversation = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]

    assert [item.order for item in conversation] == [1, 2, 3]
    assert len({item.source_snapshot_id for item in conversation}) == 1
    assert conversation[0].source_snapshot_id
    assert _facts(state)["direct_kazakhstan_shipping"].normalized_value is True


@pytest.mark.parametrize("affirmative", ("可以的", "可以", "是的", "好的", "没问题"))
def test_task9_supported_short_affirmatives_require_and_use_exact_context(
    affirmative: str,
) -> None:
    buyer = _observation(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        order=10,
        logical_message_key="buyer-question",
    )
    supplier = _observation(
        actor="supplier",
        text=affirmative,
        order=900,
        logical_message_key="supplier-affirmative",
    )

    fact = _facts(_state(buyer, supplier))["direct_kazakhstan_shipping"]
    assert fact.normalized_value is True
    assert fact.evidence_ids == (supplier.observation_id,)


def test_task9_no_previous_buyer_question_fails_closed() -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=20,
                logical_message_key="supplier-affirmative",
            )
        )
    )


@pytest.mark.parametrize(
    ("buyer_snapshot", "supplier_snapshot"),
    (
        (None, SNAPSHOT_ID),
        (SNAPSHOT_ID, None),
        ("older-snapshot", "newer-snapshot"),
    ),
    ids=("buyer-snapshot-missing", "supplier-snapshot-missing", "snapshots-differ"),
)
def test_task9_snapshot_proof_is_required(
    buyer_snapshot: str | None,
    supplier_snapshot: str | None,
) -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="buyer",
                text=TASK9_BUYER_QUESTION,
                order=10,
                snapshot_id=buyer_snapshot,
                logical_message_key="buyer-question",
            ),
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=20,
                snapshot_id=supplier_snapshot,
                logical_message_key="supplier-affirmative",
            ),
        )
    )


def test_task9_missing_structural_order_fails_closed() -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="buyer",
                text=TASK9_BUYER_QUESTION,
                order=None,
                logical_message_key="buyer-question",
            ),
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=None,
                logical_message_key="supplier-affirmative",
            ),
        )
    )


def test_task9_ambiguous_equal_structural_order_fails_closed() -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="buyer",
                text=TASK9_BUYER_QUESTION,
                order=10,
                logical_message_key="buyer-question",
            ),
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=10,
                logical_message_key="supplier-affirmative",
            ),
        )
    )


@pytest.mark.parametrize("intervening_actor", ("buyer", "supplier"))
def test_task9_intervening_distinct_message_blocks_resolution(
    intervening_actor: str,
) -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="buyer",
                text=TASK9_BUYER_QUESTION,
                order=10,
                logical_message_key="buyer-question",
            ),
            _observation(
                actor=intervening_actor,
                text="请稍等" if intervening_actor == "supplier" else "好的",
                order=20,
                logical_message_key="intervening",
            ),
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=30,
                logical_message_key="supplier-affirmative",
            ),
        )
    )


@pytest.mark.parametrize(
    "buyer_text",
    (
        "请问可以发货到哈萨克斯坦吗？可以加固包装吗？",
        "请问可以发货到哈萨克斯坦还是发到集运仓吗？",
        "请问怎么发货到哈萨克斯坦？",
        "请问可以提供发票吗？",
        "您好，我对这个产品感兴趣。请问可以发货到哈萨克斯坦并且可以加固包装吗？谢谢。",
    ),
    ids=(
        "multiple-questions",
        "disjunctive-question",
        "open-ended-question",
        "unsupported-subject",
        "wrapper-with-multiple-semantic-asks",
    ),
)
def test_task9_ambiguous_or_unsupported_question_fails_closed(buyer_text: str) -> None:
    _assert_no_shipping_fact(
        _state(
            _observation(
                actor="buyer",
                text=buyer_text,
                order=10,
                logical_message_key="buyer-question",
            ),
            _observation(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                order=20,
                logical_message_key="supplier-affirmative",
            ),
        )
    )


def test_task9_two_genuine_equal_text_buyer_messages_remain_distinct_and_ambiguous() -> None:
    first = _observation(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        order=10,
        logical_message_key="buyer-question-first-physical-message",
    )
    second = _observation(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        order=20,
        logical_message_key="buyer-question-second-physical-message",
    )
    supplier = _observation(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        order=30,
        logical_message_key="supplier-affirmative",
    )

    state = _state(first, second, supplier)

    assert first.observation_id != second.observation_id
    assert len(
        [
            item
            for item in state.observations
            if item.actor == "buyer" and item.raw_text == TASK9_BUYER_QUESTION
        ]
    ) == 2
    _assert_no_shipping_fact(state)


def test_task9_untrusted_equal_text_candidate_cannot_supply_context() -> None:
    buyer = _observation(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        order=10,
        source_trust="reader_candidate",
        logical_message_key="untrusted-buyer-question",
    )
    supplier = _observation(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        order=20,
        logical_message_key="supplier-affirmative",
    )

    _assert_no_shipping_fact(_state(buyer, supplier))


def test_task9_cross_page_structural_candidates_do_not_share_context() -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-page-a",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=TARGET_CHAT_URL + "&pageInstance=A",
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-page-b",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=TARGET_CHAT_URL + "&pageInstance=B",
    )

    observations, state = _canonical_state_from_reader(
        [buyer, supplier],
        pages_count=2,
    )

    _assert_no_shipping_fact(state)
    contextual = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]
    assert len(contextual) == 2
    assert (
        not contextual[0].source_snapshot_id
        or contextual[0].source_snapshot_id != contextual[1].source_snapshot_id
    )


def test_task9_foreign_candidate_bearing_chat_page_blocks_target_context() -> None:
    target_buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-target-page",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
    )
    foreign_supplier = _candidate(
        actor="supplier",
        text="请稍等",
        owner_message_id="supplier-foreign-page",
        dom_order=20,
        timestamp="2026-09-20T10:00:00.500000Z",
        page_url=(
            "https://air.1688.com/app/ocms-fusion-components-1688/"
            "def_cbu_web_im/?offerId=123&touid=ForeignSeller"
        ),
        frame_url=(
            "https://air.1688.com/app/ocms-fusion-components-1688/"
            "def_cbu_web_im_core/?offerId=123&touid=ForeignSeller"
        ),
    )
    target_supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-target-page",
        dom_order=30,
        timestamp="2026-09-20T10:00:01Z",
    )

    observations, state = _canonical_state_from_reader(
        [target_buyer, foreign_supplier, target_supplier],
        pages_count=2,
    )

    target_affirmative = next(
        item
        for item in observations
        if item.raw_text == TASK9_AFFIRMATIVE and item.actor == "supplier"
    )
    foreign = next(item for item in observations if item.raw_text == "请稍等")
    _assert_no_shipping_fact(state)
    assert target_affirmative.source_snapshot_id is None
    assert foreign.source_snapshot_id is None


@pytest.mark.parametrize(
    ("page_url", "frame_url"),
    (
        (
            TARGET_CHAT_URL.replace("offerId=999", "offerId=999&offerId=123"),
            TARGET_FRAME_URL.replace("offerId=999", "offerId=999&offerId=123"),
        ),
        (
            TARGET_CHAT_URL.replace("offerId=999", "offerId=999&itemId=123"),
            TARGET_FRAME_URL.replace("offerId=999", "offerId=999&itemId=123"),
        ),
        (
            TARGET_CHAT_URL.replace(
                "touid=SupplierNine",
                "touid=SupplierNine&touid=ForeignSeller",
            ),
            TARGET_FRAME_URL.replace(
                "touid=SupplierNine",
                "touid=SupplierNine&touid=ForeignSeller",
            ),
        ),
    ),
    ids=(
        "conflicting-duplicate-offer",
        "conflicting-offer-aliases",
        "conflicting-duplicate-seller",
    ),
)
def test_task9_conflicting_url_identities_fail_closed(
    page_url: str,
    frame_url: str,
) -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-conflicting-url-identity",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-conflicting-url-identity",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    observations, state = _canonical_state_from_reader([buyer, supplier])

    _assert_no_shipping_fact(state)
    contextual = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]
    assert len(contextual) == 2
    assert all(item.source_snapshot_id is None for item in contextual)


@pytest.mark.parametrize(
    ("page_url", "frame_url"),
    (
        (
            TARGET_CHAT_URL.replace("offerId=999", "offerId=999&offerId=999"),
            TARGET_FRAME_URL.replace("offerId=999", "offerId=999&offerId=999"),
        ),
        (
            TARGET_CHAT_URL.replace(
                "touid=SupplierNine",
                "touid=SupplierNine&touid=SupplierNine",
            ),
            TARGET_FRAME_URL.replace(
                "touid=SupplierNine",
                "touid=SupplierNine&touid=SupplierNine",
            ),
        ),
    ),
    ids=("duplicate-equal-offer", "duplicate-equal-seller"),
)
def test_task9_duplicate_equal_url_identities_remain_usable(
    page_url: str,
    frame_url: str,
) -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-equal-url-identity",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-equal-url-identity",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    _observations, state = _canonical_state_from_reader([buyer, supplier])

    assert _facts(state)["direct_kazakhstan_shipping"].normalized_value is True


def test_task9_six_digit_offer_identity_remains_usable() -> None:
    chat_url = TARGET_CHAT_URL.replace("offerId=999", "offerId=123456")
    frame_url = TARGET_FRAME_URL.replace("offerId=999", "offerId=123456")
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-six-digit-offer",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=chat_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-six-digit-offer",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=chat_url,
        frame_url=frame_url,
    )

    _observations, state = _canonical_state_from_reader(
        [buyer, supplier],
        chat_url=chat_url,
    )

    assert _facts(state)["direct_kazakhstan_shipping"].normalized_value is True


@pytest.mark.parametrize(
    ("direct_query", "source_value"),
    (
        (
            "offerId=999&touid=SupplierNine",
            {"offerId": "123", "targetLoginId": "SupplierNine"},
        ),
        (
            "offerId=999&touid=ForeignSeller",
            {"offerId": "999", "targetLoginId": "SupplierNine"},
        ),
    ),
    ids=("direct-vs-source-value-offer", "direct-vs-source-value-seller"),
)
def test_task9_direct_and_source_value_identity_conflicts_fail_closed(
    direct_query: str,
    source_value: dict[str, str],
) -> None:
    encoded = quote(json.dumps(source_value, separators=(",", ":")))
    page_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        f"def_cbu_web_im/?{direct_query}&sourceValue={encoded}"
    )
    frame_url = (
        "https://air.1688.com/app/ocms-fusion-components-1688/"
        f"def_cbu_web_im_core/?{direct_query}&sourceValue={encoded}"
    )
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-source-value-conflict",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-source-value-conflict",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    observations, state = _canonical_state_from_reader([buyer, supplier])

    _assert_no_shipping_fact(state)
    contextual = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]
    assert len(contextual) == 2
    assert all(item.source_snapshot_id is None for item in contextual)


def test_task9_agreeing_direct_and_source_value_identities_remain_usable() -> None:
    encoded = quote(
        json.dumps(
            {"offerId": "999", "targetLoginId": "SupplierNine"},
            separators=(",", ":"),
        )
    )
    page_url = TARGET_CHAT_URL + f"&sourceValue={encoded}"
    frame_url = TARGET_FRAME_URL + f"&sourceValue={encoded}"
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-agreeing-source-value",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-agreeing-source-value",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    _observations, state = _canonical_state_from_reader([buyer, supplier])

    assert _facts(state)["direct_kazakhstan_shipping"].normalized_value is True


@pytest.mark.parametrize(
    "query",
    (
        _namespace_query(touid="OTHER" + LIVE_SELLER_ID),
        _namespace_query(touid=LIVE_SITE_ID + "DifferentSeller"),
        _namespace_query(siteid=None),
        _namespace_query(siteid=""),
        _namespace_query(
            source_payload=(
                '{"targetLoginId":"沃吉特批发",'
                '"targetLoginId":"OtherSeller","offerId":"1069408891304"}'
            )
        ),
        _namespace_query(
            trace_payload='{"targetLoginId":"OtherSeller"}',
        ),
        _namespace_query(touid="wrong-prefix" + LIVE_SELLER_ID),
        _namespace_query(touid=LIVE_SITE_ID + "-" + LIVE_SELLER_ID),
        _namespace_query(touid=LIVE_TOUID + "extra"),
        _namespace_query(touid=LIVE_SITE_ID + LIVE_SELLER_ID + "\x01"),
        _namespace_query(trace_payload="not-json"),
        _namespace_query(extra_parts=("sellerNick=OtherSeller",)),
    ),
    ids=(
        "different-prefix",
        "different-seller",
        "siteid-missing",
        "siteid-blank",
        "conflicting-embedded-targets",
        "source-value-vs-trace-params",
        "suffix-only-with-wrong-prefix",
        "separator-not-guessed",
        "extra-suffix-bytes",
        "control-character",
        "malformed-trace-params",
        "two-genuine-sellers",
    ),
)
def test_task9_invalid_seller_namespace_forms_fail_closed(query: str) -> None:
    page_url, frame_url = _chat_urls_from_query(query)
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-invalid-namespace",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-invalid-namespace",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    observations, state = _canonical_state_from_reader(
        [buyer, supplier],
        chat_url=page_url,
    )
    contextual = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]

    assert check_reply_module._chat_conversation_identity(page_url) is None
    assert all(item.source_snapshot_id is None for item in contextual)
    _assert_no_shipping_fact(state)


@pytest.mark.parametrize(
    ("page_url", "frame_url"),
    (
        (
            TARGET_CHAT_URL.replace("offerId=999&", ""),
            TARGET_FRAME_URL.replace("offerId=999&", ""),
        ),
        (
            TARGET_CHAT_URL.replace("offerId=999", "offerId=not-a-number"),
            TARGET_FRAME_URL.replace("offerId=999", "offerId=not-a-number"),
        ),
    ),
    ids=("missing-offer-identity", "malformed-offer-identity"),
)
def test_task9_missing_or_malformed_url_identity_fails_closed(
    page_url: str,
    frame_url: str,
) -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-invalid-url-identity",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_url,
        frame_url=frame_url,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-invalid-url-identity",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_url,
        frame_url=frame_url,
    )

    observations, state = _canonical_state_from_reader([buyer, supplier])

    _assert_no_shipping_fact(state)
    contextual = [
        item for item in observations if item.source_kind == "browser_chat_reader"
    ]
    assert len(contextual) == 2
    assert all(item.source_snapshot_id is None for item in contextual)


@pytest.mark.parametrize(
    ("buyer_page", "buyer_frame", "supplier_page", "supplier_frame", "chat_url"),
    (
        (
            TARGET_CHAT_URL,
            TARGET_FRAME_URL + "&frameInstance=A",
            TARGET_CHAT_URL,
            TARGET_FRAME_URL + "&frameInstance=B",
            TARGET_CHAT_URL,
        ),
        (None, TARGET_FRAME_URL, TARGET_CHAT_URL, TARGET_FRAME_URL, TARGET_CHAT_URL),
        (TARGET_CHAT_URL, TARGET_FRAME_URL, None, TARGET_FRAME_URL, TARGET_CHAT_URL),
        (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999&touid=",
            TARGET_FRAME_URL,
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999&touid=",
            TARGET_FRAME_URL,
            TARGET_CHAT_URL,
        ),
        (
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999&touid=ForeignSeller",
            TARGET_FRAME_URL,
            "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=999&touid=ForeignSeller",
            TARGET_FRAME_URL,
            TARGET_CHAT_URL,
        ),
        (
            TARGET_CHAT_URL,
            "https://example.invalid/def_cbu_web_im_core/?offerId=999&touid=SupplierNine",
            TARGET_CHAT_URL,
            "https://example.invalid/def_cbu_web_im_core/?offerId=999&touid=SupplierNine",
            TARGET_CHAT_URL,
        ),
    ),
    ids=(
        "different-conversation-frames",
        "missing-buyer-page-provenance",
        "missing-supplier-page-provenance",
        "blank-conversation-identity",
        "page-not-tied-to-target-seller",
        "foreign-conversation-frame",
    ),
)
def test_task9_unproven_conversation_boundary_fails_closed(
    buyer_page: str | None,
    buyer_frame: str | None,
    supplier_page: str | None,
    supplier_frame: str | None,
    chat_url: str,
) -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-boundary",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=buyer_page,
        frame_url=buyer_frame,
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-boundary",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=supplier_page,
        frame_url=supplier_frame,
    )

    _observations, state = _canonical_state_from_reader(
        [buyer, supplier],
        chat_url=chat_url,
    )

    _assert_no_shipping_fact(state)


def test_task9_two_distinct_candidate_bearing_page_objects_fail_closed() -> None:
    page_a = LIVE_CHAT_URL + "&pageInstance=A"
    frame_a = LIVE_FRAME_URL + "&pageInstance=A"
    page_b = LIVE_CHAT_URL + "&pageInstance=B"
    frame_b = LIVE_FRAME_URL + "&pageInstance=B"
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-page-object-a",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
        page_url=page_a,
        frame_url=frame_a,
    )
    affirmative = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-page-object-a",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
        page_url=page_a,
        frame_url=frame_a,
    )
    second_page_supplier = _candidate(
        actor="supplier",
        text=TASK9_SUPPLIER_QUESTION,
        owner_message_id="supplier-page-object-b",
        dom_order=30,
        timestamp="2026-09-20T10:00:02Z",
        page_url=page_b,
        frame_url=frame_b,
    )

    _observations, state = _canonical_state_from_reader(
        [buyer, affirmative, second_page_supplier],
        chat_url=LIVE_CHAT_URL,
        pages_count=2,
    )

    _assert_no_shipping_fact(state)


def test_task9_adapter_keeps_repeated_equal_text_with_distinct_owners() -> None:
    first = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-first-physical-message",
        dom_order=10,
        timestamp="2026-09-20T10:00:00Z",
    )
    second = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-second-physical-message",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-after-repeated-buyers",
        dom_order=30,
        timestamp="2026-09-20T10:00:02Z",
    )

    observations, state = _canonical_state_from_reader([first, second, supplier])
    buyers = [
        item
        for item in observations
        if item.actor == "buyer" and item.source_kind == "browser_chat_reader"
    ]

    assert len(buyers) == 2
    assert len({item.observation_id for item in buyers}) == 2
    assert [item.order for item in buyers] == [1, 2]
    _assert_no_shipping_fact(state)


def test_task9_adapter_conflicting_timestamps_fail_closed() -> None:
    buyer = _candidate(
        actor="buyer",
        text=TASK9_BUYER_QUESTION,
        owner_message_id="buyer-late-timestamp",
        dom_order=10,
        timestamp="2026-09-20T10:00:02Z",
    )
    supplier = _candidate(
        actor="supplier",
        text=TASK9_AFFIRMATIVE,
        owner_message_id="supplier-early-timestamp",
        dom_order=20,
        timestamp="2026-09-20T10:00:01Z",
    )

    _observations, state = _canonical_state_from_reader([buyer, supplier])

    _assert_no_shipping_fact(state)


def test_task9_live_no_new_reply_reprojects_shipping_and_replaces_redundant_draft(
    monkeypatch,
) -> None:
    class ReadOnlyBrowser:
        def __init__(self, result: BrowserChatReadResult) -> None:
            self.result = result
            self.read_calls = 0
            self.send_calls = 0

        async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
            self.read_calls += 1
            return self.result

        async def send_message(self, **kwargs: Any) -> None:
            self.send_calls += 1
            raise AssertionError("reply check must never send")

    class Analyzer:
        async def rewrite_canonical_draft(self, **kwargs: Any) -> None:
            return None

    previous_state = _state(
        _observation(
            actor="buyer",
            text=TASK9_BUYER_QUESTION,
            order=1,
            snapshot_id="pre-recheck-snapshot",
            logical_message_key="pre-recheck-buyer-question",
        )
    )
    assert previous_state.pending_draft is not None
    old_redundant_draft = previous_state.pending_draft.chinese
    assert "哈萨克斯坦" in old_redundant_draft

    messages = [
        _candidate(
            actor="buyer",
            text=TASK9_BUYER_QUESTION,
            owner_message_id="no-new-live-buyer",
            dom_order=10,
            timestamp="2026-09-20T10:00:00Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_AFFIRMATIVE,
            owner_message_id="no-new-live-affirmative",
            dom_order=20,
            timestamp="2026-09-20T10:00:01Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
        _candidate(
            actor="supplier",
            text=TASK9_SUPPLIER_QUESTION,
            owner_message_id="no-new-live-question",
            dom_order=30,
            timestamp="2026-09-20T10:00:02Z",
            page_url=LIVE_CHAT_URL,
            frame_url=LIVE_FRAME_URL,
        ),
    ]
    read_result = _read_result(
        messages,
        chat_url=LIVE_CHAT_URL,
        pages_count=2,
    )
    previous_hash = check_reply_module._message_hash(TASK9_SUPPLIER_QUESTION)
    task = SimpleNamespace(
        task_id=9,
        telegram_user_id=42,
        product_url=f"https://detail.1688.com/offer/{LIVE_OFFER_ID}.html",
        supplier_url=f"https://detail.1688.com/offer/{LIVE_OFFER_ID}.html",
        supplier_chat_url=LIVE_CHAT_URL,
        sent_message_zh=TASK9_BUYER_QUESTION,
        sent_message_ru=None,
        conditions="direct shipment to Kazakhstan",
        negotiation_memory_json=previous_state.to_dict(),
        last_supplier_messages_json=None,
        last_check_result_json={"last_seen_supplier_message_hash": previous_hash},
        pending_suggested_reply_json={
            "task_id": 9,
            "suggested_reply_text": old_redundant_draft,
            "draft_revision": 1,
            "sent": False,
        },
    )
    browser = ReadOnlyBrowser(read_result)
    saved_memories: list[Any] = []
    saved_pending: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    sender_calls: list[dict[str, Any]] = []

    async def load_task(*, task_id: int) -> Any:
        assert task_id == 9
        return task

    async def save_memory(**kwargs: Any) -> Any:
        saved_memories.append(kwargs["memory"])
        return kwargs["memory"]

    async def save_context(**kwargs: Any) -> bool:
        return True

    async def save_pending(**kwargs: Any) -> dict[str, Any]:
        saved_pending.append(kwargs)
        return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

    async def forbidden_send(_self: Any, **kwargs: Any) -> None:
        sender_calls.append(kwargs)
        raise AssertionError("no-new reprojection reached sender")

    monkeypatch.setattr(check_reply_module, "get_negotiation_task", load_task)
    monkeypatch.setattr(
        send_reply_module.Send1688ReplyService,
        "send_latest_pending_reply",
        forbidden_send,
    )
    service = Check1688ReplyService(
        browser_controller=browser,
        analyzer=Analyzer(),
        check_context_saver=save_context,
        negotiation_memory_saver=save_memory,
        suggested_reply_saver=save_pending,
        audit_writer=audits.append,
    )

    outcome = asyncio.run(service.check_reply(task_id=9, telegram_user_id=42))

    assert outcome.final_result == "no_new_reply"
    assert outcome.canonical_state is not None
    assert _facts(outcome.canonical_state)["direct_kazakhstan_shipping"].normalized_value is True
    assert "direct_kazakhstan_shipping" not in outcome.missing_fields
    assert outcome.canonical_state.pending_draft is None or (
        old_redundant_draft != outcome.canonical_state.pending_draft.chinese
        and "哈萨克斯坦" not in outcome.canonical_state.pending_draft.chinese
    )
    assert not outcome.suggested_reply_zh or "哈萨克斯坦" not in outcome.suggested_reply_zh
    assert audits[-1]["canonical_semantic_changed"] is True
    assert audits[-1]["no_message_sent"] is True
    assert browser.send_calls == 0
    assert sender_calls == []
    assert saved_memories
    assert saved_pending or outcome.suggested_reply_zh is None


def test_task9_production_shape_check_never_calls_sender(monkeypatch) -> None:
    class ReadOnlyBrowser:
        def __init__(self, result: BrowserChatReadResult) -> None:
            self.result = result
            self.read_calls: list[dict[str, Any]] = []

        async def read_chat_messages(self, **kwargs: Any) -> BrowserChatReadResult:
            self.read_calls.append(kwargs)
            return self.result

        async def send_message(self, **kwargs: Any) -> None:
            raise AssertionError("reply check must never send")

        async def fill_message_draft(self, **kwargs: Any) -> None:
            raise AssertionError("reply check must never type")

    class Translation:
        def translate_supplier_message(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(translated_text="")

        async def translate_supplier_message_async(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(translated_text=f"RU: {text}")

    class Analyzer:
        async def rewrite_canonical_draft(self, **kwargs: Any) -> None:
            return None

    async def run() -> None:
        messages = [
            _candidate(
                actor="buyer",
                text=TASK9_BUYER_QUESTION,
                owner_message_id="buyer-no-send",
                dom_order=10,
                timestamp="2026-09-20T10:00:00Z",
            ),
            _candidate(
                actor="supplier",
                text=TASK9_AFFIRMATIVE,
                owner_message_id="supplier-no-send-affirmative",
                dom_order=20,
                timestamp="2026-09-20T10:00:01Z",
            ),
            _candidate(
                actor="supplier",
                text=TASK9_SUPPLIER_QUESTION,
                owner_message_id="supplier-no-send-question",
                dom_order=30,
                timestamp="2026-09-20T10:00:02Z",
            ),
        ]
        task = SimpleNamespace(
            task_id=9,
            telegram_user_id=42,
            product_url="https://detail.1688.com/offer/999.html",
            supplier_url="https://detail.1688.com/offer/999.html",
            supplier_chat_url=TARGET_CHAT_URL,
            sent_message_zh=TASK9_BUYER_QUESTION,
            sent_message_ru=None,
            conditions="shipment to Kazakhstan",
            negotiation_memory_json=None,
            last_supplier_messages_json=None,
            last_check_result_json=None,
            pending_suggested_reply_json=None,
        )
        browser = ReadOnlyBrowser(_read_result(messages))
        sender_calls: list[dict[str, Any]] = []
        saved_memories: list[Any] = []

        async def load_task(*, task_id: int) -> Any:
            assert task_id == 9
            return task

        async def forbidden_send(_self: Any, **kwargs: Any) -> None:
            sender_calls.append(kwargs)
            raise AssertionError("semantic check reached sender")

        async def save_context(**kwargs: Any) -> bool:
            return True

        async def save_memory(**kwargs: Any) -> Any:
            saved_memories.append(kwargs["memory"])
            return kwargs["memory"]

        async def save_pending(**kwargs: Any) -> dict[str, Any]:
            return {"suggested_reply_text": kwargs["suggested_reply_text"], "sent": False}

        async def load_pending(**kwargs: Any) -> None:
            return None

        monkeypatch.setattr(check_reply_module, "get_negotiation_task", load_task)
        monkeypatch.setattr(
            send_reply_module.Send1688ReplyService,
            "send_latest_pending_reply",
            forbidden_send,
        )
        service = Check1688ReplyService(
            browser_controller=browser,
            analyzer=Analyzer(),
            translation_service=Translation(),
            check_context_saver=save_context,
            negotiation_memory_saver=save_memory,
            suggested_reply_saver=save_pending,
            pending_suggested_reply_loader=load_pending,
            audit_writer=lambda payload: None,
        )

        outcome = await service.check_reply(task_id=9, telegram_user_id=42)

        assert outcome.final_result == "reply_found"
        assert sender_calls == []
        assert len(browser.read_calls) == 1
        assert saved_memories
        assert _facts(saved_memories[-1])["direct_kazakhstan_shipping"].normalized_value is True

    asyncio.run(run())
