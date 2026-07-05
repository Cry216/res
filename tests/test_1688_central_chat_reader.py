from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import app.browser.controller_1688 as controller
import app.browser.hello_1688 as hello


SUPPLIER_REPLY = "您好，包装尺寸30×20×12cm，毛重0.8kg，每箱40双，今天发货。运费按实际下单时系统计算为准哦。"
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
        frame_url="https://air.1688.com/frame",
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
        frame_url="https://air.1688.com/frame",
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )

    assert [candidate.sender_guess for candidate in candidates] == ["user"]
    assert rejected[0]["reject_reason"] == "own_message"
    assert frame_payload["candidate_diagnostics"][0]["accepted"] is False
    assert frame_payload["candidate_diagnostics"][0]["rejection_reason"] == "own_message"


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
        frame_url="https://air.1688.com/frame",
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
    assert payload["direction"] == "user"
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
    monkeypatch.setattr(hello, "_safe_frame_location_href", lambda _driver: "https://air.1688.com/frame")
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
        lambda message, *, visible_debug: logged.append(message),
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
