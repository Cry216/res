from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import app.browser.controller_1688 as controller
import app.browser.hello_1688 as hello


SUPPLIER_REPLY = "您好，包装尺寸30×20×12cm，毛重0.8kg，每箱40双，今天发货。运费按实际下单时系统计算为准哦。"
TASK4_UI_CONTAMINATION_RU = (
    "Понимание требований: на основе Ваших предпочтений, предлагаем товары с высокой степенью соответствия. "
    "Передайте запрос одним нажатием и мгновенно получите информацию о наличии, спецификации и цене. "
    "Поддержка принятия решений: интеллектуальное сравнение, ясные различия, более взвешенные решения"
)
TIMESTAMP = "2026-07-04 17:10:50"
CENTRAL_PANEL = {
    "x": 300,
    "y": 80,
    "left": 300,
    "top": 80,
    "right": 1000,
    "bottom": 700,
    "width": 700,
    "height": 620,
}
COMPOSER = {
    "x": 300,
    "y": 710,
    "left": 300,
    "top": 710,
    "right": 1000,
    "bottom": 850,
    "width": 700,
    "height": 140,
}


def _rect(left: int, top: int, right: int, bottom: int) -> dict[str, int]:
    return {
        "x": left,
        "y": top,
        "left": left,
        "top": top,
        "right": right,
        "bottom": bottom,
        "width": right - left,
        "height": bottom - top,
    }


def _candidate_from_raw(
    *,
    text: str,
    bubble_rect: dict[str, int],
    candidate_zone: str = "central_chat",
    inside_central_panel: bool = True,
    class_name: str = "message-item-line",
    composer_rect: dict[str, int] | None = COMPOSER,
) -> controller.BrowserChatMessageCandidate:
    raw: dict[str, Any] = {
        "text": text,
        "raw_text": text,
        "sender_guess": "unknown",
        "candidate_zone": candidate_zone,
        "candidate_source": "central_row",
        "className": class_name,
        "owner_kind": "conversational_message",
        "owner_selector": "div.message-item-line.incoming",
        "owner_class": "message-item-line incoming",
        "message_type": "message",
        "bounding_box": bubble_rect,
        "bubble_rect": bubble_rect,
        "row_rect": _rect(310, bubble_rect["top"] - 4, 990, bubble_rect["bottom"] + 4),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": composer_rect,
        "inside_central_panel": inside_central_panel,
        "is_displayed": True,
    }
    candidate = controller._chat_message_candidate_from_raw(
        raw,
        frame_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html",
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
    )
    assert candidate is not None
    return candidate


def test_central_supplier_row_keeps_real_chinese_and_removes_timestamp() -> None:
    candidate = _candidate_from_raw(
        text=f"{TIMESTAMP}\n{SUPPLIER_REPLY}\n已读",
        bubble_rect=_rect(340, 300, 640, 390),
    )

    cleaned, ignored = controller.clean_chat_message_candidate_lines(candidate)
    accepted = [item for item in cleaned if controller._chat_reader_candidate_rejection_reason(item) is None]

    assert [item.text for item in accepted] == [SUPPLIER_REPLY]
    assert accepted[0].sender_guess == "supplier"
    assert {reason for _item, reason in ignored} == {"message_metadata"}


def test_clean_supplier_child_survives_system_footer_in_parent_row() -> None:
    candidate = _candidate_from_raw(
        text=f"{SUPPLIER_REPLY} \u667a\u80fd\u5ba2\u6237\u4e13\u5458",
        bubble_rect=_rect(340, 300, 640, 390),
        class_name="FastTextView incoming",
    )

    cleaned, ignored = controller.clean_chat_message_candidate_lines(candidate)
    decisions = [(item.text, controller._chat_reader_candidate_rejection_reason(item)) for item in cleaned]

    assert decisions == [(SUPPLIER_REPLY, None)]
    assert [(item.text, reason) for item, reason in ignored] == [
        ("\u667a\u80fd\u5ba2\u6237\u4e13\u5458", "system_footer")
    ]


def test_reader_script_harvests_visible_child_text_from_central_rows() -> None:
    script = controller.CHAT_READER_MESSAGE_SCAN_JS

    assert "function harvestCentralRows(panel, panelRect, composerRect)" in script
    assert "function messageBodyForRow(row, panelRect, composerRect)" in script
    assert "'.editBox'" in script
    assert "'.FastTextView'" in script
    assert "document.createTreeWalker(root, NodeFilter.SHOW_TEXT)" in script
    assert "const text = body ? body.text : visibleRowText(row, panelRect, composerRect);" in script
    assert "function messageOwner(el)" in script
    assert "owner_kind: owner.kind" in script


CORE_FRAME_URL = "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html"
ASSISTANT_FRAME_URL = "https://air.1688.com/kapp/1688-pc-front/ww-bulk-inquiry-modal/assistant"


def _task9_candidate_raw(
    text: str,
    *,
    class_name: str = "message-item-line incoming",
    owner_kind: str | None = "conversational_message",
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "text": text,
        "raw_text": text,
        "sender_guess": "supplier",
        "sender_reason": "test_supplier",
        "candidate_zone": "central_chat",
        "candidate_source": "message_dom",
        "className": class_name,
        "selector": f"div.message-list > div.{class_name.split()[0]}",
        "message_type": "message",
        "bounding_box": _rect(340, 300, 640, 360),
        "bubble_rect": _rect(340, 300, 640, 360),
        "row_rect": _rect(310, 290, 990, 370),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "inside_central_panel": True,
        "is_displayed": True,
    }
    if owner_kind is not None:
        raw["owner_kind"] = owner_kind
        raw["owner_selector"] = raw["selector"]
        raw["owner_class"] = class_name
    return raw


def _consume_task9_raw(
    raw_candidates: list[dict[str, Any]],
    *,
    frame_url: str = CORE_FRAME_URL,
) -> tuple[list[controller.BrowserChatMessageCandidate], list[dict[str, Any]]]:
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        raw_candidates,
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=frame_url,
        page_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    return candidates, rejected


def _browser_translation_parent_and_standalone_raws(
    *,
    original_text: str = "如果您采购20双，每双单价给您108元。",
    translation_text: str = "Если вы приобретете 20 пар, цена составит 108 юаней.",
    parent_owner_selector: str = "div.message-item-line:nth-of-type(6) > div.message-item",
    standalone_owner_selector: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    owner_selector = standalone_owner_selector or parent_owner_selector
    parent = _task9_candidate_raw(f"{original_text}\n{translation_text}")
    parent["selector"] = parent_owner_selector + " > div.content"
    parent["owner_selector"] = parent_owner_selector
    parent["dom_order"] = 32
    standalone = _task9_candidate_raw(translation_text)
    standalone["selector"] = (
        owner_selector
        + " > div.content > div.biz-expression-editor.biz-expression-editor-no-ui.expression-parser"
        " > div.editBox > div.trans:nth-of-type(2)"
    )
    standalone["owner_selector"] = owner_selector
    standalone["dom_order"] = 33
    return parent, standalone


def test_standalone_browser_translation_duplicate_same_owner_is_rejected() -> None:
    original = "如果您采购20双，每双单价给您108元。"
    translation = "Если вы приобретете 20 пар, цена составит 108 юаней."
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
    )

    candidates, rejected = _consume_task9_raw([parent, standalone])

    assert [candidate.text for candidate in candidates] == [original]
    assert not any(candidate.text == translation for candidate in candidates)
    assert [item["reject_reason"] for item in rejected].count("browser_translation_duplicate") == 2


def test_standalone_browser_translation_duplicate_same_owner_is_rejected_when_seen_first() -> None:
    original = "免运费到广东省或者浙江省"
    translation = "Бесплатная доставка в провинции Гуандун или Чжэцзян."
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
    )

    candidates, rejected = _consume_task9_raw([standalone, parent])

    assert [candidate.text for candidate in candidates] == [original]
    assert [item["reject_reason"] for item in rejected].count("browser_translation_duplicate") == 2


def test_same_translation_text_under_different_owner_is_not_suppressed() -> None:
    original = "您好"
    translation = "Здравствуйте"
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
        standalone_owner_selector="div.message-item-line:nth-of-type(7) > div.message-item",
    )

    candidates, rejected = _consume_task9_raw([parent, standalone])

    assert [candidate.text for candidate in candidates] == [original, translation]
    assert [item["reject_reason"] for item in rejected] == ["browser_translation_duplicate"]


def test_genuine_cyrillic_supplier_message_without_same_owner_proof_is_kept() -> None:
    translation = "Здравствуйте, партия уже готова к отгрузке."

    candidates, rejected = _consume_task9_raw([_task9_candidate_raw(translation)])

    assert rejected == []
    assert [candidate.text for candidate in candidates] == [translation]


def test_same_owner_different_text_is_not_suppressed() -> None:
    original = "您咨询的订单要下单吗？"
    translation = "Хотите ли вы разместить заказ?"
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
    )
    standalone["text"] = "Это другое настоящее сообщение поставщика."
    standalone["raw_text"] = standalone["text"]

    candidates, rejected = _consume_task9_raw([parent, standalone])

    assert [candidate.text for candidate in candidates] == [original, standalone["text"]]
    assert [item["reject_reason"] for item in rejected] == ["browser_translation_duplicate"]


def test_missing_owner_selector_fails_closed_without_standalone_suppression() -> None:
    original = "如果您采购20双，每双单价给您108元。"
    translation = "Если вы приобретете 20 пар, цена составит 108 юаней."
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
    )
    parent["owner_selector"] = ""
    standalone["owner_selector"] = ""

    candidates, rejected = _consume_task9_raw([parent, standalone])

    assert [candidate.text for candidate in candidates] == [original, translation]
    assert [item["reject_reason"] for item in rejected] == ["browser_translation_duplicate"]


def test_same_owner_text_node_candidate_is_outside_standalone_message_element_scope() -> None:
    # Phase 1 semantics (2026-09-29): the Chinese row stays the only message
    # and carries the inline translation as provenance; the text_node copy
    # fails the source-authority rescue (Cyrillic-only, never a bubble).
    original = "如果您采购20双，每双单价给您108元。"
    translation = "Если вы приобретете 20 пар, цена составит 108 юаней."
    parent, standalone = _browser_translation_parent_and_standalone_raws(
        original_text=original,
        translation_text=translation,
    )
    standalone["candidate_source"] = "text_node"

    candidates, rejected = _consume_task9_raw([parent, standalone])

    assert [candidate.text for candidate in candidates] == [original]
    assert candidates[0].translation_provenance == translation
    assert [item["reject_reason"] for item in rejected] == [
        "browser_translation_duplicate",
        "non_authoritative_text_node",
    ]


@pytest.mark.parametrize(
    "coupon_text",
    [
        "￥\n满169可用\n有效期 2026-08-31",
        "优惠券已自动领取，快去采购吧去逛逛",
    ],
)
def test_task9_rich_coupon_templates_are_not_supplier_messages(coupon_text: str) -> None:
    raw = _task9_candidate_raw(
        coupon_text,
        class_name="im-template-msg dx-msg-wrap",
        owner_kind=None,
    )
    raw["ancestor_class_names"] = ["div.message-item-line incoming", "div.message-list"]

    candidates, rejected = _consume_task9_raw([raw])

    assert candidates == []
    assert rejected[0]["reject_reason"] == "owner_rich_template"
    assert rejected[0]["sender_guess"] == "unknown"


def test_task9_bulk_inquiry_offer_moq_is_not_a_supplier_message() -> None:
    raw = _task9_candidate_raw(
        "1件起批",
        class_name="offerItem offerInfo subInfo otherText",
        owner_kind=None,
    )

    candidate = controller._chat_message_candidate_from_raw(
        raw,
        frame_url=ASSISTANT_FRAME_URL,
        page_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/?offerId=123",
        dom_order_base=0,
    )
    assert candidate is not None
    assert candidate.frame_role == "commerce_assistant"
    assert candidate.owner_kind == "product_card"
    assert candidate.sender_guess == "unknown"

    candidates, rejected = _consume_task9_raw([raw], frame_url=ASSISTANT_FRAME_URL)
    assert candidates == []
    assert rejected[0]["reject_reason"] == "non_conversation_frame"


@pytest.mark.parametrize(
    "supplier_text",
    [
        "1件起批，可以先拿样品。",
        "20件每件12元，优惠券可以一起使用。",
        "48小时",
        "一般当天发货的",
    ],
)
def test_real_supplier_bubble_keeps_moq_coupon_price_and_task8_wording(supplier_text: str) -> None:
    candidates, rejected = _consume_task9_raw([_task9_candidate_raw(supplier_text)])

    assert rejected == []
    assert [candidate.text for candidate in candidates] == [supplier_text]
    assert [candidate.sender_guess for candidate in candidates] == ["supplier"]
    assert [candidate.owner_kind for candidate in candidates] == ["conversational_message"]


def test_task9_mixed_ui_pollution_returns_only_real_supplier_reply() -> None:
    real_reply = "20件每件12元，优惠券可以一起使用，48小时内可以安排生产。"
    coupon = _task9_candidate_raw("满169可用", class_name="im-template-msg dx-msg-wrap", owner_kind=None)
    coupon["ancestor_class_names"] = ["div.message-item-line incoming"]
    real = _task9_candidate_raw(real_reply)

    candidates, rejected = _consume_task9_raw([coupon, real])
    latest = controller._latest_supplier_messages_after_own(candidates, last_sent_message_zh=None)

    assert [candidate.text for candidate in candidates] == [real_reply]
    assert [candidate.text for candidate in latest] == [real_reply]
    assert [item["reject_reason"] for item in rejected] == ["owner_rich_template"]


def test_task4_ai_recommendation_chrome_is_not_supplier_speech_but_real_acknowledgement_is() -> None:
    assistant_ui = _task9_candidate_raw(
        TASK4_UI_CONTAMINATION_RU,
        class_name="intelligent-recommendation assistant-panel",
        owner_kind=None,
    )
    assistant_ui["ancestor_class_names"] = [
        "div.message-item-line incoming",
        "div.message-list",
    ]
    assistant_ui["owner_message_id"] = "ui-recommendation-4"
    acknowledgement = _task9_candidate_raw("明白了")
    acknowledgement["owner_message_id"] = "supplier-message-4"
    acknowledgement["timestamp"] = "2026-09-13 10:14:00"

    candidates, rejected = _consume_task9_raw([assistant_ui, acknowledgement])
    latest = controller._latest_supplier_messages_after_own(
        candidates,
        last_sent_message_zh=None,
    )

    assert TASK4_UI_CONTAMINATION_RU not in controller.CHAT_READER_MESSAGE_SCAN_JS
    assert [candidate.text for candidate in candidates] == ["明白了"]
    assert [candidate.text for candidate in latest] == ["明白了"]
    assert candidates[0].owner_kind == "conversational_message"
    assert candidates[0].owner_message_id == "supplier-message-4"
    assert candidates[0].timestamp == "2026-09-13 10:14:00"
    assert rejected[0]["cleaned_text_sample"] == TASK4_UI_CONTAMINATION_RU
    assert rejected[0]["owner_kind"] == "assistant_ui"
    assert rejected[0]["reject_reason"] == "owner_assistant_ui"


def test_task4_real_supplier_reply_is_exactly_one_supplier_message() -> None:
    supplier_text = "亲 可以的"
    raw = _task9_candidate_raw(supplier_text)
    raw["owner_message_id"] = "data-message-id:supplier-task4-real"

    candidates, rejected = _consume_task9_raw([raw])
    latest = controller._latest_supplier_messages_after_own(
        candidates,
        last_sent_message_zh=None,
    )

    assert rejected == []
    assert [candidate.text for candidate in candidates] == [supplier_text]
    assert [candidate.text for candidate in latest] == [supplier_text]
    assert candidates[0].frame_role == "conversation"
    assert candidates[0].owner_kind == "conversational_message"
    assert candidates[0].sender_guess == "supplier"


@pytest.mark.parametrize(
    "ui_text",
    [
        TASK4_UI_CONTAMINATION_RU,
        "Понял",
    ],
)
def test_task4_unknown_owner_modal_or_guide_ui_is_not_supplier_message(ui_text: str) -> None:
    raw = _task9_candidate_raw(
        ui_text,
        class_name="guide-copy",
        owner_kind=None,
    )
    raw["selector"] = "div.guide-modal > div.guide-copy"
    raw["ancestor_class_names"] = [
        "div.guide-modal",
        "div.central-panel",
        "div.message-list",
    ]

    candidates, rejected = _consume_task9_raw([raw])

    assert candidates == []
    assert rejected
    assert rejected[0]["owner_kind"] == "unknown"


@pytest.mark.parametrize("translation_first", [False, True])
def test_task4_owner_linked_standalone_translation_is_not_second_supplier_original(
    translation_first: bool,
) -> None:
    original_text = "我们这边负责发到集运仓"
    translation_text = "Мы отвечаем за доставку до контейнерного склада"
    owner_selector = "div.message-item-line[data-message-id='supplier-task4-shipping']"
    owner_message_id = "data-message-id:supplier-task4-shipping"

    original = _task9_candidate_raw(original_text)
    original.update(
        {
            "selector": owner_selector + " > div.content > div.original",
            "owner_selector": owner_selector,
            "owner_message_id": owner_message_id,
            "dom_order": 42,
        }
    )
    translation = _task9_candidate_raw(translation_text)
    translation.update(
        {
            "selector": (
                owner_selector
                + " > div.content > div.biz-expression-editor.expression-parser"
                " > div.editBox > div.trans"
            ),
            "owner_selector": owner_selector,
            "owner_message_id": owner_message_id,
            "dom_order": 41 if translation_first else 43,
        }
    )
    raw_candidates = [translation, original] if translation_first else [original, translation]

    candidates, _rejected = _consume_task9_raw(raw_candidates)

    assert [candidate.text for candidate in candidates] == [original_text]


def test_task9_pollution_only_is_no_new_reply() -> None:
    coupon = _task9_candidate_raw("优惠券已自动领取，快去采购吧去逛逛", class_name="im-template-msg dx-msg-wrap", owner_kind=None)
    coupon["ancestor_class_names"] = ["div.message-item-line incoming"]
    product = _task9_candidate_raw("1件起批", class_name="offerItem offerInfo subInfo otherText", owner_kind=None)

    candidates, rejected = _consume_task9_raw([coupon])
    product_candidates, product_rejected = _consume_task9_raw([product], frame_url=ASSISTANT_FRAME_URL)
    latest = controller._latest_supplier_messages_after_own(candidates + product_candidates, last_sent_message_zh=None)

    assert candidates + product_candidates == []
    assert latest == []
    assert {item["reject_reason"] for item in rejected + product_rejected} == {
        "owner_rich_template",
        "non_conversation_frame",
    }


def test_central_right_side_bubble_is_buyer_not_supplier() -> None:
    candidate = _candidate_from_raw(
        text="请确认包装尺寸。",
        bubble_rect=_rect(720, 300, 960, 365),
    )

    assert candidate.sender_guess == "user"
    assert controller._latest_supplier_messages_after_own([candidate], last_sent_message_zh=None) == []


def test_self_message_is_rejected_for_supplier_diagnostics_but_kept_as_own_context() -> None:
    raw = {
        "text": "\u8bf7\u786e\u8ba4\u5305\u88c5\u5c3a\u5bf8\u3002",
        "raw_text": "\u8bf7\u786e\u8ba4\u5305\u88c5\u5c3a\u5bf8\u3002",
        "sender_guess": "supplier",
        "candidate_zone": "central_chat",
        "candidate_source": "central_row",
        "className": "content",
        "ancestor_class_names": ["div.message-item.self", "div.message-list"],
        "selector": "div.message-item.self > div.content",
        "message_type": "message",
        "bounding_box": _rect(720, 300, 960, 365),
        "bubble_rect": _rect(720, 300, 960, 365),
        "row_rect": _rect(310, 296, 990, 370),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "inside_central_panel": True,
        "is_displayed": True,
    }
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    frame_payload: dict[str, Any] = {"candidate_diagnostics": []}

    controller._consume_raw_chat_candidates(
        [raw],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload=frame_payload,
        frame_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html",
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )

    assert [candidate.sender_guess for candidate in candidates] == ["user"]
    assert rejected[0]["reject_reason"] == "own_message"
    assert frame_payload["candidate_diagnostics"][0]["accepted"] is False
    assert frame_payload["candidate_diagnostics"][0]["rejection_reason"] == "own_message"


def test_task4_outbound_buyer_message_never_appears_in_supplier_latest() -> None:
    outbound_text = "请确认运输方式和运费。"
    raw = _task9_candidate_raw(
        outbound_text,
        class_name="message-item-line outgoing self",
    )
    raw["sender_guess"] = "user"
    raw["sender_reason"] = "right_bubble"
    raw["owner_message_id"] = "data-message-id:buyer-task4-outbound"

    candidates, rejected = _consume_task9_raw([raw])
    latest = controller._latest_supplier_messages_after_own(
        candidates,
        last_sent_message_zh=outbound_text,
    )

    assert [candidate.sender_guess for candidate in candidates] == ["user"]
    assert rejected == []
    assert latest == []


def test_task4_supplier_selection_keeps_only_messages_after_proven_outbound_boundary() -> None:
    outbound_text = "请确认运输方式和运费。"
    old_supplier = replace(
        _candidate_from_raw(
            text="亲 可以的",
            bubble_rect=_rect(340, 180, 640, 235),
        ),
        dom_order=10,
        owner_message_id="data-message-id:supplier-task4-old",
    )
    outbound = replace(
        _candidate_from_raw(
            text=outbound_text,
            bubble_rect=_rect(720, 300, 960, 365),
        ),
        dom_order=20,
        owner_message_id="data-message-id:buyer-task4-boundary",
    )
    new_supplier = replace(
        _candidate_from_raw(
            text="我们这边负责发到集运仓",
            bubble_rect=_rect(340, 430, 670, 495),
        ),
        dom_order=30,
        owner_message_id="data-message-id:supplier-task4-new",
    )

    latest = controller._latest_supplier_messages_after_own(
        [old_supplier, outbound, new_supplier],
        last_sent_message_zh=outbound_text,
    )

    assert [candidate.text for candidate in latest] == [new_supplier.text]


def test_task4_unproven_outbound_boundary_fails_closed_instead_of_replaying_old_history() -> None:
    old_supplier = replace(
        _candidate_from_raw(
            text="亲 可以的",
            bubble_rect=_rect(340, 180, 640, 235),
        ),
        dom_order=10,
        owner_message_id="data-message-id:supplier-task4-old-only",
    )

    latest = controller._latest_supplier_messages_after_own(
        [old_supplier],
        last_sent_message_zh="请确认运输方式和运费。",
    )

    assert latest == []


def test_all_supported_self_containers_and_self_nick_are_own_messages() -> None:
    selectors = (
        "div.message-item.self > div.content",
        "div.item.self > div.content",
        "div.content-row.self > div.message-body",
        "div.content.self",
        "div.message-item.self > span.nick.self",
    )

    for selector in selectors:
        candidate = _candidate_from_raw(
            text="buyer text",
            bubble_rect=_rect(720, 300, 960, 365),
            class_name="message-body",
        )
        candidate = replace(
            candidate,
            selector=selector,
            css_path=selector,
            ancestor_class_names=[selector.split(" > ")[0]],
        )
        assert controller._chat_reader_candidate_rejection_reason(candidate) == "own_message"


def test_buyer_and_supplier_name_only_nodes_are_rejected() -> None:
    buyer_nick = _candidate_from_raw(
        text="16880372620090",
        bubble_rect=_rect(720, 260, 900, 290),
        class_name="sender-nick buyer",
    )
    supplier_nick = _candidate_from_raw(
        text="\u4e49\u4e4c\u5e02\u4e3d\u5f71\u978b\u884c:\u5c0f\u5c0f",
        bubble_rect=_rect(340, 260, 580, 290),
        class_name="sender-nick supplier",
    )

    assert controller._chat_reader_candidate_rejection_reason(buyer_nick) == "message_metadata"
    assert controller._chat_reader_candidate_rejection_reason(supplier_nick) == "supplier_name_only"


def test_timestamp_unread_and_system_footer_nodes_are_rejected() -> None:
    expected = {
        TIMESTAMP: "message_metadata",
        "\u041d\u0435\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043d\u043e\u0435": "unread_marker",
        "\u667a\u80fd\u5ba2\u6237\u4e13\u5458": "system_footer",
    }

    for text, reason in expected.items():
        candidate = _candidate_from_raw(
            text=text,
            bubble_rect=_rect(340, 260, 640, 290),
            class_name="message-item-line incoming",
        )
        assert controller._chat_reader_candidate_rejection_reason(candidate) == reason


def test_product_and_recommendation_ui_nodes_are_rejected() -> None:
    for text in ("7\u5929\u65e0\u7406\u7531", "06.05\u4e0a\u65b0", "06.13\u4e0a\u65b0", "\u5148\u91c7\u540e\u4ed8"):
        candidate = _candidate_from_raw(
            text=text,
            bubble_rect=_rect(1040, 240, 1240, 280),
            inside_central_panel=False,
            candidate_zone="unknown",
            class_name="ui-label",
        )
        assert controller._chat_reader_candidate_rejection_reason(candidate) == "ui_text_marker"

    recommendation = _candidate_from_raw(
        text="\u590f\u5b63\u65b0\u6b3e\u5973\u978b",
        bubble_rect=_rect(1040, 300, 1300, 360),
        inside_central_panel=False,
        candidate_zone="unknown",
        class_name="product-recommendation-card",
    )
    assert controller._chat_reader_candidate_rejection_reason(recommendation) == "product_recommendation_card"


def test_isolated_price_and_product_title_outside_message_body_are_rejected() -> None:
    isolated_price = _candidate_from_raw(
        text="\u00a512.00",
        bubble_rect=_rect(1040, 360, 1140, 400),
        inside_central_panel=False,
        candidate_zone="unknown",
        class_name="price-label",
    )
    product_title = _candidate_from_raw(
        text="\u590f\u5b63\u65b0\u6b3e\u900f\u6c14\u5973\u978b",
        bubble_rect=_rect(1040, 410, 1300, 460),
        inside_central_panel=False,
        candidate_zone="unknown",
        class_name="product-title",
    )

    assert controller._chat_reader_candidate_rejection_reason(isolated_price) == "ui_text_marker"
    assert controller._chat_reader_candidate_rejection_reason(product_title) == "product_panel"


def test_draft_text_is_composer_only_when_rect_overlaps_composer() -> None:
    old_outgoing = _candidate_from_raw(
        text="请确认包装尺寸。",
        bubble_rect=_rect(720, 560, 960, 620),
        candidate_zone="input_composer",
        class_name="message-item-line outgoing composer",
    )
    actual_composer = _candidate_from_raw(
        text="请确认包装尺寸。",
        bubble_rect=_rect(340, 730, 930, 800),
        candidate_zone="input_composer",
        inside_central_panel=False,
        class_name="composer editor",
    )

    assert old_outgoing.candidate_zone == "central_chat"
    assert old_outgoing.sender_guess == "user"
    assert controller._chat_reader_candidate_rejection_reason(old_outgoing) is None
    assert actual_composer.candidate_zone == "input_composer"
    assert controller._chat_reader_candidate_rejection_reason(actual_composer) == "input_composer"


def test_composer_counters_are_always_message_metadata() -> None:
    for text in ("0", "/ 500", "0 / 500", "0/500", "500"):
        candidate = _candidate_from_raw(
            text=text,
            bubble_rect=_rect(900, 680, 970, 705),
            class_name="maxLength-total",
        )

        assert controller._chat_reader_candidate_rejection_reason(candidate) == "message_metadata"


def test_maxlength_counter_classes_reject_non_numeric_text_as_metadata() -> None:
    for class_name in ("maxLength-current", "maxLength-total"):
        candidate = _candidate_from_raw(
            text="您好",
            bubble_rect=_rect(900, 680, 970, 705),
            class_name=class_name,
        )

        assert controller._chat_reader_candidate_rejection_reason(candidate) == "message_metadata"


def test_read_only_diagnostic_payload_records_counter_rejection_and_geometry() -> None:
    raw = {
        "text": "/ 500",
        "raw_text": "/ 500",
        "cleaned_text": "/ 500",
        "tagName": "span",
        "className": "maxLength-total",
        "selector": "div.composer > span.maxLength-total",
        "css_path": "div.composer > span.maxLength-total",
        "bounding_box": _rect(900, 680, 970, 705),
        "parent_rect": _rect(880, 660, 980, 710),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "nearest_message_like_ancestor_class": "composer maxLength",
        "candidate_zone": "central_chat",
        "inside_central_panel": True,
        "is_displayed": True,
    }

    payload = hello._read_only_chat_diagnostic_candidate_payload(
        raw,
        frame_path=(0,),
        frame_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html",
        page_url="https://air.1688.com/chat",
        candidate_source="text_node",
    )

    assert payload["text"] == "/ 500"
    assert payload["raw_text"] == "/ 500"
    assert payload["cleaned_text"] == "/ 500"
    assert payload["tag"] == "span"
    assert payload["class"] == "maxLength-total"
    assert payload["selector"] == "div.composer > span.maxLength-total"
    assert payload["source"] == "text_node"
    assert payload["direction"] == "unknown"
    assert payload["owner_kind"] == "unknown"
    assert payload["rect"] == raw["bounding_box"]
    assert payload["parent_rect"] == raw["parent_rect"]
    assert payload["nearest_message_like_ancestor_class"] == "composer maxLength"
    assert payload["accepted"] is False
    assert payload["rejection_reason"] == "message_metadata"


def test_read_only_diagnostics_save_task_scoped_candidates_and_screenshot(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    supplier_raw = {
        "text": SUPPLIER_REPLY,
        "raw_text": SUPPLIER_REPLY,
        "tagName": "div",
        "className": "message-item-line incoming",
        "selector": "div.message-list > div.message-item-line.incoming",
        "bounding_box": _rect(340, 300, 640, 390),
        "parent_rect": _rect(310, 290, 990, 400),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "nearest_message_like_ancestor_class": "message-item-line incoming",
        "candidate_zone": "central_chat",
        "inside_central_panel": True,
        "is_displayed": True,
    }
    counter_raw = {
        "text": "/ 500",
        "raw_text": "/ 500",
        "tagName": "span",
        "className": "maxLength-total",
        "selector": "div.composer > span.maxLength-total",
        "bounding_box": _rect(900, 680, 970, 705),
        "parent_rect": _rect(880, 660, 980, 710),
        "central_panel_rect": CENTRAL_PANEL,
        "composer_rect": COMPOSER,
        "candidate_zone": "central_chat",
        "inside_central_panel": True,
        "is_displayed": True,
    }

    class FakeDriver:
        def save_screenshot(self, path: str) -> bool:
            Path(path).write_bytes(b"png")
            return True

    monkeypatch.setattr(hello, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(hello, "_chat_readiness_frame_paths", lambda _driver: [()])
    monkeypatch.setattr(hello, "_switch_to_frame_path", lambda _driver, _path: True)
    monkeypatch.setattr(hello, "_switch_to_default_content", lambda _driver: None)
    monkeypatch.setattr(hello, "_safe_frame_location_href", lambda _driver: "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html")
    monkeypatch.setattr(hello, "_safe_driver_current_url", lambda _driver: "https://air.1688.com/chat")
    monkeypatch.setattr(
        hello,
        "_execute_saved_chat_reader_js",
        lambda _driver, script: [] if script == controller.CHAT_READER_MESSAGE_SCAN_JS else [supplier_raw, counter_raw],
    )
    logged: list[str] = []
    monkeypatch.setattr(
        hello,
        "_read_only_chat_diag_log",
        lambda message, *, visible_debug, level=logging.INFO: logged.append(message),
    )

    hello._save_read_only_chat_candidate_diagnostics(
        FakeDriver(),
        task_id=2,
        visible_debug=True,
    )

    json_path = tmp_path / "data" / "diagnostics" / "1688_read_only_chat_candidates_task_2.json"
    screenshot_path = tmp_path / "data" / "diagnostics" / "1688_read_only_chat_screenshot_task_2.png"
    payload = json.loads(json_path.read_text(encoding="utf-8"))

    assert screenshot_path.read_bytes() == b"png"
    assert payload["task_id"] == 2
    assert payload["screenshot_saved"] is True
    assert any(candidate["cleaned_text"] == SUPPLIER_REPLY for candidate in payload["candidates"])
    counter = next(candidate for candidate in payload["candidates"] if candidate["cleaned_text"] == "/ 500")
    assert counter["accepted"] is False
    assert counter["rejection_reason"] == "message_metadata"
    assert any("candidate_count=2" in line for line in logged)


def test_left_contact_preview_and_right_ai_panel_are_rejected() -> None:
    left_preview = _candidate_from_raw(
        text=SUPPLIER_REPLY,
        bubble_rect=_rect(20, 240, 280, 300),
        candidate_zone="left_contact_list",
        inside_central_panel=False,
        class_name="contact-list session-item",
    )
    right_panel = _candidate_from_raw(
        text=SUPPLIER_REPLY,
        bubble_rect=_rect(1040, 240, 1320, 340),
        candidate_zone="right_ai_panel",
        inside_central_panel=False,
        class_name="aibuy product-panel",
    )

    assert controller._chat_reader_candidate_rejection_reason(left_preview) == "left_sidebar"
    assert controller._chat_reader_candidate_rejection_reason(right_panel) == "right_ai"


def test_fake_russian_greeting_stays_rejected() -> None:
    candidate = _candidate_from_raw(
        text="Дорогой, сегодня тоже будь на высоте",
        bubble_rect=_rect(340, 300, 640, 360),
    )

    assert controller._chat_reader_candidate_rejection_reason(candidate) == "ui_text_marker"


def test_active_contact_does_not_accept_all_filter_tab() -> None:
    assert hello._sanitize_read_only_active_contact_text("всё всё всё") == ""
    assert hello._sanitize_read_only_active_contact_text("РІСЃС‘ РІСЃС‘ РІСЃС‘") == ""
    assert hello._sanitize_read_only_active_contact_text("义乌市丽影鞋行") == "义乌市丽影鞋行"


def test_stale_no_contact_and_reconnect_do_not_block_loaded_central_messages() -> None:
    readiness = hello.ChatReadinessResult(
        ready=True,
        reason="ready",
        loading_visible=True,
        reconnect_visible=True,
        no_contact_visible=True,
        conversation_present=True,
        current_contact_selected=False,
        chat_history_loaded=True,
        central_message_area_found=True,
    )
    counts = {"supplier": 1, "user": 1}

    assert hello._read_only_contact_block_reason(readiness, counts=counts) is None
    assert hello._read_only_conversation_is_usable(readiness, counts=counts) is True


def test_zero_supplier_diagnostics_include_each_central_row_decision(
    monkeypatch: Any,
) -> None:
    logged: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        controller,
        "_required_log",
        lambda message, *args: logged.append((message, args)),
    )
    frame_payloads = [
        {
            "central_message_candidates_count": 1,
            "candidate_diagnostics": [
                {
                    "text": "buyer outgoing",
                    "raw_inner_text_sample": "buyer outgoing",
                    "cleaned_text_sample": "buyer outgoing",
                    "direction": "user",
                    "message_type": "message",
                    "candidate_zone": "central_chat",
                    "row_rect": _rect(310, 500, 990, 570),
                    "bubble_rect": _rect(720, 505, 960, 565),
                    "selector": "div.message-row.outgoing",
                    "className": "message-row outgoing",
                    "candidate_source": "central_row",
                    "accepted": True,
                    "rejection_reason": None,
                },
                {
                    "text": SUPPLIER_REPLY,
                    "raw_inner_text_sample": SUPPLIER_REPLY,
                    "cleaned_text_sample": SUPPLIER_REPLY,
                    "direction": "supplier",
                    "message_type": "message",
                    "candidate_zone": "central_chat",
                    "row_rect": _rect(310, 580, 990, 660),
                    "bubble_rect": _rect(340, 585, 640, 655),
                    "selector": "div.message-row.incoming",
                    "className": "message-row incoming",
                    "candidate_source": "central_row",
                    "accepted": False,
                    "rejection_reason": "not_conversation_bubble",
                },
            ],
        }
    ]

    controller._log_zero_supplier_central_row_diagnostics(
        frame_payloads,
        supplier_count=0,
    )

    rendered = [message % args if args else message for message, args in logged]
    assert len([line for line in rendered if "central_row_diagnostic" in line]) == 2
    supplier_line = next(line for line in rendered if SUPPLIER_REPLY in line)
    assert '\"left\": 340' in supplier_line
    assert "direction=supplier" in supplier_line
    assert "selector=div.message-row.incoming" in supplier_line
    assert "class=message-row incoming" in supplier_line
    assert "source=central_row" in supplier_line
    assert "accepted=false" in supplier_line
    assert "rejection_reason=not_conversation_bubble" in supplier_line
    assert rendered[-1] == "[1688_CHAT_READ] selected_supplier_reply_text=none"
