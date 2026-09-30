"""Regression tests for the Phase 1 brain-input reader fix (2026-09-29).

Fixture: frozen copy of data/diagnostics/1688_read_only_chat_candidates_task_1.json
(captured 2026-09-29 22:50 on the live chat with supplier 温州怡然鞋业) plus the
screenshot 1688_read_only_chat_screenshot_task_1.png as visual ground truth:
supplier bubbles on the left (Chinese), our own messages on the right, platform
system notices centered, offer-list/commerce-assistant panel on the right edge.

Before the fix the live reader accepted 0 of the scanned candidates, the
translation step instantly reported "unavailable", the deal brief embedded an
apology-inducing line as supplier content, and the bot sent garbage replies.

Candidate dicts in the fixture mirror the diagnostic harness payload, so each
row is rebuilt through the same reader entry points the harness uses.  The
"harness label" (candidate_source in the fixture) maps to the reader's
authoritative scan source: message_element -> message_dom.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import app.browser.controller_1688 as controller

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "1688_read_only_chat_candidates_task_1.json"

CORE_FRAME_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html"
)

OUR_SENT_GREETING_ZH = "您好，我对这个产品感兴趣。请问可以发货到哈萨克斯坦吗？谢谢。"
OUR_SENT_FOLLOWUP_ZH = "感谢您的回复。请问可以直接发货到哈萨克斯坦吗？谢谢。"
SUPPLIER_BUBBLE_TEXTS = {"您好，稍等", "下单就可以安排", "只发中国国内"}
FORBIDDEN_SUPPLIER_TEXTS = {
    # sender nick labels above bubbles / contact list
    "温州怡然鞋业",
    "广州市启林服饰有限公司",
    # platform system notice
    "商家长时间没有回复，平台已通知商家，请耐心等待",
    # template footer / feedback block / UI promo
    "智能客户专员",
    "期待您的真实反馈",
    "很满意",
    "开启智能找品询盘",
    # welcome template promo lines
    "热款推荐一：",
    "热款推荐二：",
    "头层牛皮小白鞋女秋冬新款厚底老爹鞋松糕跟运动真皮高帮休闲板鞋",
    # our own messages must never surface as supplier text
    OUR_SENT_GREETING_ZH,
    OUR_SENT_FOLLOWUP_ZH,
    # read receipts / metadata / contact ids
    "Прочитано",
    "16880372620090",
    "2026-09-29 04:53:21",
    # left sidebar previews of OTHER conversations
    "您咨询的订单要下单吗？",
    "我们只能发国内哦",
    "一般当天发货的",
    "[卡片消息]",
    "客服评价邀请",
    # product share card
    "春夏季新款松糕拖鞋厚底真皮夹脚头层牛皮人字拖女外穿夹趾凉拖鞋",
    "Отправить ссылку",
}


def _load_fixture() -> list[dict[str, Any]]:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert payload["candidates"], "fixture must contain candidates"
    return payload["candidates"]


def _rebuild_raw(row: dict[str, Any]) -> dict[str, Any]:
    """Mirror the diagnostic harness: fixture payload -> reader raw candidate."""

    candidate = controller._chat_message_candidate_from_raw(
        {
            "text": row.get("cleaned_text") or row.get("text") or "",
            "raw_text": row.get("raw_text") or row.get("text") or "",
            "sender_guess": row.get("sender_guess"),
            "selector": row.get("selector"),
            "css_path": row.get("path"),
            "bounding_box": row.get("rect") or {},
            "central_panel_rect": row.get("central_panel_rect") or {},
            "composer_rect": row.get("composer_rect") or {},
            "candidate_zone": row.get("candidate_zone"),
            "tagName": row.get("tag"),
            "className": row.get("class"),
            "owner_kind": row.get("owner_kind"),
            "owner_selector": row.get("owner_selector"),
            "owner_class": row.get("owner_class"),
        },
        frame_url=row.get("frame_url"),
        page_url=row.get("page_url"),
        dom_order_base=0,
    )
    return {
        "text": candidate.text if candidate else "",
        "raw_text": row.get("raw_text") or row.get("text") or "",
        "sender_guess": row.get("sender_guess"),
        "selector": row.get("selector"),
        "css_path": row.get("path"),
        "bounding_box": row.get("rect") or {},
        "central_panel_rect": row.get("central_panel_rect") or {},
        "composer_rect": row.get("composer_rect") or {},
        "candidate_zone": row.get("candidate_zone"),
        "tagName": row.get("tag"),
        "className": row.get("class"),
        "owner_kind": row.get("owner_kind"),
        "owner_selector": row.get("owner_selector"),
        "owner_class": row.get("owner_class"),
    }


def _consume_fixture_group(rows: list[dict[str, Any]], *, scan_source: str):
    """Consume fixture rows per frame, the way the live scan consumes frames."""

    frames: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        raw = _rebuild_raw(row)
        if raw["text"]:
            frames[row.get("frame_url")].append(raw)
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    for frame_url, raws in frames.items():
        frame_candidates: list[controller.BrowserChatMessageCandidate] = []
        controller._consume_raw_chat_candidates(
            raws,
            candidates=frame_candidates,
            rejected_candidates=rejected,
            frame_payload={"candidate_diagnostics": []},
            frame_url=str(frame_url),
            page_url="https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            dom_order_base=0,
            candidate_source=scan_source,
        )
        candidates.extend(frame_candidates)
    return candidates, rejected


def _consume_full_fixture():
    rows = _load_fixture()
    message_rows = [row for row in rows if row.get("candidate_source") == "message_element"]
    text_node_rows = [row for row in rows if row.get("candidate_source") == "text_node"]
    message_candidates, message_rejected = _consume_fixture_group(
        message_rows,
        scan_source="message_dom",
    )
    text_node_candidates, text_node_rejected = _consume_fixture_group(
        text_node_rows,
        scan_source="text_node",
    )
    return (
        message_candidates + text_node_candidates,
        message_rejected + text_node_rejected,
    )


def test_frozen_task1_supplier_bubbles_are_accepted() -> None:
    candidates, _rejected = _consume_full_fixture()
    accepted_supplier_texts = {
        candidate.text
        for candidate in candidates
        if candidate.message_type == "message" and candidate.sender_guess != "user"
    }
    missing = SUPPLIER_BUBBLE_TEXTS - accepted_supplier_texts
    assert not missing, f"supplier bubbles lost by the reader: {missing}"


def test_frozen_task1_noise_never_becomes_supplier_text() -> None:
    candidates, _rejected = _consume_full_fixture()
    deduped = controller._dedupe_chat_message_candidates(candidates)
    corrected = controller._correct_own_message_guesses(
        deduped,
        last_sent_message_zh=OUR_SENT_GREETING_ZH,
    )
    supplier_texts = {
        candidate.text
        for candidate in corrected
        if candidate.sender_guess == "supplier" and candidate.message_type == "message"
    }
    leaked = sorted(supplier_texts & FORBIDDEN_SUPPLIER_TEXTS)
    assert not leaked, f"noise accepted as supplier text: {leaked}"
    unexpected = sorted(
        text
        for text in supplier_texts
        if text not in SUPPLIER_BUBBLE_TEXTS
    )
    assert not unexpected, f"unexpected supplier texts accepted: {unexpected}"


def test_frozen_task1_own_messages_are_not_latest_supplier() -> None:
    candidates, _rejected = _consume_full_fixture()
    deduped = controller._dedupe_chat_message_candidates(candidates)
    corrected = controller._correct_own_message_guesses(
        deduped,
        last_sent_message_zh=OUR_SENT_GREETING_ZH,
    )
    latest = controller._latest_supplier_messages_after_own(
        corrected,
        last_sent_message_zh=OUR_SENT_GREETING_ZH,
    )
    latest_texts = [candidate.text for candidate in latest]
    for own_text in (OUR_SENT_GREETING_ZH, OUR_SENT_FOLLOWUP_ZH):
        assert own_text not in latest_texts
    assert latest_texts, "reader must still select the supplier reply"


def test_frozen_task1_commerce_and_metadata_rejections() -> None:
    rows = _load_fixture()
    commerce_rows = [
        controller._chat_message_candidate_from_raw(
            _rebuild_raw(row) | {"candidate_source": "message_dom"},
            frame_url=row.get("frame_url"),
            page_url=row.get("page_url"),
            dom_order_base=0,
            candidate_source="message_dom",
        )
        for row in rows
        if row.get("frame_role") == "commerce_assistant"
    ]
    commerce_rows = [candidate for candidate in commerce_rows if candidate is not None]
    assert commerce_rows, "fixture must contain commerce assistant rows"
    for candidate in commerce_rows:
        assert controller._chat_reader_candidate_rejection_reason(candidate) is not None


def test_nick_label_row_is_rejected_as_supplier_name_only() -> None:
    candidate = controller._chat_message_candidate_from_raw(
        {
            "text": "温州怡然鞋业",
            "raw_text": "温州怡然鞋业",
            "sender_guess": "supplier",
            "candidate_zone": "central_chat",
            "className": "nick",
            "owner_kind": "conversational_message",
            "owner_selector": "div.ww_content > div.ww_message",
            "bounding_box": {"x": 344, "y": 98, "width": 26, "height": 14},
            "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
        },
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert candidate is not None
    assert (
        controller._chat_reader_candidate_rejection_reason(candidate)
        == "supplier_name_only"
    )


def test_nick_line_above_timestamp_line_is_metadata() -> None:
    candidate = controller._chat_message_candidate_from_raw(
        {
            "text": "温州怡然鞋业\n2026-09-29 04:53:21",
            "raw_text": "温州怡然鞋业\n2026-09-29 04:53:21",
            "sender_guess": "supplier",
            "candidate_zone": "central_chat",
            "owner_kind": "conversational_message",
            "owner_selector": "div.ww_content > div.ww_message",
            "bounding_box": {"x": 344, "y": 689, "width": 136, "height": 28},
            "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
        },
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert candidate is not None
    cleaned, ignored = controller.clean_chat_message_candidate_lines(candidate)
    assert cleaned == []
    assert {reason for _item, reason in ignored} == {"message_metadata"}


def test_glued_name_timestamp_message_row_yields_bubble_text() -> None:
    candidate = controller._chat_message_candidate_from_raw(
        {
            "text": "温州怡然鞋业 2026-09-29 16:56:36 只发中国国内",
            "raw_text": "温州怡然鞋业 2026-09-29 16:56:36 只发中国国内",
            "sender_guess": "supplier",
            "candidate_zone": "central_chat",
            "className": "message-item-line",
            "owner_kind": "conversational_message",
            "owner_selector": "div.ww_content > div.ww_box > div.ww_message",
            "bounding_box": {"x": 296, "y": 999, "width": 1118, "height": 40},
            "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
        },
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert candidate is not None
    cleaned, ignored = controller.clean_chat_message_candidate_lines(candidate)
    assert [item.text for item in cleaned] == ["只发中国国内"]
    assert controller._chat_reader_candidate_rejection_reason(cleaned[0]) is None
    assert {reason for _item, reason in ignored} == {"message_metadata"}


def test_text_node_supplier_bubble_is_rescued_when_structural_scan_found_none() -> None:
    raw = {
        "text": "下单就可以安排",
        "raw_text": "下单就可以安排",
        "sender_guess": "supplier",
        "selector": (
            "div.message-item > div.item > div.content-row > div.content"
            " > div.biz-expression-editor.expression-parser > div.editBox > pre.edit"
        ),
        "candidate_zone": "central_chat",
        "className": "edit",
        "owner_kind": "conversational_message",
        "owner_selector": (
            "div.ww_content > div.ww_box > div.ww_message > div.message-list"
        ),
        "bounding_box": {"x": 352, "y": 721, "width": 36, "height": 22},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        [raw],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="text_node",
    )
    assert [candidate.text for candidate in candidates] == ["下单就可以安排"]
    assert candidates[0].sender_guess == "supplier"
    assert rejected == []


def test_text_node_translation_node_and_sidebar_rows_stay_rejected() -> None:
    translation_node = {
        "text": "Разместите заказ, и мы всё организуем.",
        "raw_text": "Разместите заказ, и мы всё организуем.",
        "sender_guess": "supplier",
        "selector": (
            "div.ww_content > div.ww_box > div.ww_message > div.message-list"
            " > div.trans"
        ),
        "candidate_zone": "central_chat",
        "className": "trans",
        "owner_kind": "conversational_message",
        "owner_selector": "div.ww_content > div.ww_box > div.ww_message",
        "bounding_box": {"x": 352, "y": 745, "width": 257, "height": 31},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    sidebar_preview = {
        "text": "您咨询的订单要下单吗？",
        "raw_text": "您咨询的订单要下单吗？",
        "sender_guess": "supplier",
        "selector": "div#contact-item > div.content > div.conversation-preview",
        "candidate_zone": "central_chat",
        "className": "desc",
        "owner_kind": "conversational_message",
        "owner_selector": "div#contact-item",
        "bounding_box": {"x": 75, "y": 655, "width": 189, "height": 19},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    own_text_node = {
        "text": OUR_SENT_FOLLOWUP_ZH,
        "raw_text": OUR_SENT_FOLLOWUP_ZH,
        "sender_guess": "user",
        "selector": "div.ww_message > div.message-list > pre.edit",
        "candidate_zone": "central_chat",
        "className": "edit",
        "owner_kind": "conversational_message",
        "owner_selector": "div.ww_content > div.ww_box > div.ww_message",
        "bounding_box": {"x": 1225, "y": 927, "width": 133, "height": 22},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        [translation_node, sidebar_preview, own_text_node],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="text_node",
    )
    assert candidates == []
    reasons = sorted(item["reject_reason"] for item in rejected)
    assert reasons == [
        "non_authoritative_text_node",
        "non_authoritative_text_node",
        "non_authoritative_text_node",
    ]


def test_inline_translation_tail_becomes_provenance_not_second_message() -> None:
    """Captured 2026-09-29 earlier chat state (1688 inline RU translation)."""

    original = "下单就可以安排"
    translation = "Разместите заказ, и мы всё организуем."
    owner_selector = "div.ww_content > div.ww_box:nth-of-type(2) > div.ww_message"
    parent = {
        "text": f"{original}\n{translation}",
        "raw_text": f"{original}\n{translation}",
        "sender_guess": "supplier",
        "selector": owner_selector + " > div.content",
        "candidate_zone": "central_chat",
        "className": "",
        "owner_kind": "conversational_message",
        "owner_selector": owner_selector,
        "bounding_box": {"x": 344, "y": 351, "width": 322, "height": 101},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    standalone = {
        "text": translation,
        "raw_text": translation,
        "sender_guess": "supplier",
        "selector": owner_selector + " > div.content > div.trans",
        "candidate_zone": "central_chat",
        "className": "trans",
        "owner_kind": "conversational_message",
        "owner_selector": owner_selector,
        "bounding_box": {"x": 352, "y": 381, "width": 257, "height": 31},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        [parent, standalone],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    # The Chinese row is authoritative and carries the inline RU translation.
    assert [candidate.text for candidate in candidates] == [original]
    assert candidates[0].translation_provenance == translation
    # The standalone RU row is a duplicate of the embedded translation, never
    # a second supplier message.
    assert [item["reject_reason"] for item in rejected].count(
        "browser_translation_duplicate"
    ) == 2


def test_unlinked_standalone_cyrillic_message_is_kept() -> None:
    """No owner proof -> the reader fails closed and keeps the message.

    Mirrors the established suppression contract: standalone translation
    suppression requires owner linkage (or the trans node marker).  A
    Cyrillic bubble without that proof is a genuine supplier message.
    """

    original = "只发中国国内"
    translation = "Отправляем только внутри Китая."
    chinese_row = {
        "text": f"{original}\n{translation}",
        "raw_text": f"{original}\n{translation}",
        "sender_guess": "supplier",
        "selector": "div.ww_message:nth-of-type(3) > div.content",
        "candidate_zone": "central_chat",
        "owner_kind": "conversational_message",
        "owner_selector": "div.ww_message:nth-of-type(3)",
        "bounding_box": {"x": 344, "y": 999, "width": 240, "height": 60},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    other_owner_cyrillic = {
        "text": translation,
        "raw_text": translation,
        "sender_guess": "unknown",
        "selector": "div.message-item:nth-of-type(9) > div.message-item > div.content",
        "candidate_zone": "central_chat",
        "owner_kind": "conversational_message",
        "owner_selector": "div.message-item:nth-of-type(9) > div.message-item",
        "bounding_box": {"x": 352, "y": 1029, "width": 220, "height": 24},
        "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
    }
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        [chinese_row, other_owner_cyrillic],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert [candidate.text for candidate in candidates] == [original, translation]
    assert candidates[0].translation_provenance == translation
    assert [item["reject_reason"] for item in rejected] == ["browser_translation_duplicate"]


def test_genuine_cyrillic_supplier_message_stays_eligible() -> None:
    text = "Здравствуйте, партия уже готова к отгрузке, подскажите по доставке."
    candidates: list[controller.BrowserChatMessageCandidate] = []
    rejected: list[dict[str, Any]] = []
    controller._consume_raw_chat_candidates(
        [
            {
                "text": text,
                "raw_text": text,
                "sender_guess": "supplier",
                "selector": "div.message-item-line > div.message-item > div.content",
                "candidate_zone": "central_chat",
                "className": "message-item-line",
                "owner_kind": "conversational_message",
                "bounding_box": {"x": 344, "y": 400, "width": 320, "height": 40},
                "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
            }
        ],
        candidates=candidates,
        rejected_candidates=rejected,
        frame_payload={"candidate_diagnostics": []},
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert [candidate.text for candidate in candidates] == [text]
    assert rejected == []


def test_platform_system_notice_is_rejected() -> None:
    candidate = controller._chat_message_candidate_from_raw(
        {
            "text": "商家长时间没有回复，平台已通知商家，请耐心等待",
            "raw_text": "商家长时间没有回复，平台已通知商家，请耐心等待",
            "sender_guess": "unknown",
            "candidate_zone": "central_chat",
            "owner_kind": "conversational_message",
            "owner_selector": "div.ww_content > div.ww_message",
            "bounding_box": {"x": 794, "y": 638, "width": 121, "height": 32},
            "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
        },
        frame_url=CORE_FRAME_URL,
        page_url="https://air.1688.com/chat",
        dom_order_base=0,
        candidate_source="message_dom",
    )
    assert candidate is not None
    assert controller._chat_reader_candidate_rejection_reason(candidate) == "system_message"


def test_rich_template_carve_out_accepts_short_bubble_blocks_promo() -> None:
    def _template_candidate(text: str) -> controller.BrowserChatMessageCandidate:
        candidate = controller._chat_message_candidate_from_raw(
            {
                "text": text,
                "raw_text": text,
                "sender_guess": "unknown",
                "candidate_zone": "central_chat",
                "className": "LinearLayout_14",
                "owner_kind": "rich_template",
                "owner_selector": (
                    "div.rc-scrollbars-view > div.message-item-line > div.message-item"
                ),
                "bounding_box": {"x": 344, "y": 552, "width": 270, "height": 30},
                "central_panel_rect": {"x": 296, "left": 296, "right": 1414, "width": 1118},
            },
            frame_url=CORE_FRAME_URL,
            page_url="https://air.1688.com/chat",
            dom_order_base=0,
            candidate_source="message_dom",
        )
        assert candidate is not None
        return candidate

    assert controller._chat_reader_candidate_rejection_reason(
        _template_candidate("您好，稍等")
    ) is None
    assert (
        controller._chat_reader_candidate_rejection_reason(
            _template_candidate("头层牛皮小白鞋女秋冬新款厚底老爹鞋松糕跟运动真皮高帮休闲板鞋 ¥ 185.00")
        )
        == "owner_rich_template"
    )
    assert (
        controller._chat_reader_candidate_rejection_reason(
            _template_candidate("欢迎光临温州怡然鞋业，本公司支持一件代发，无理由退换！")
        )
        == "owner_rich_template"
    )


def test_navigation_guard_state() -> None:
    assert controller._chat_read_navigation_guard_state(2, 0) == "non_conversation_frame"
    assert controller._chat_read_navigation_guard_state(2, 1) == "ok"
    assert controller._chat_read_navigation_guard_state(0, 0) == "ok"


def test_split_leading_message_metadata_prefix_helper() -> None:
    prefix, remainder = controller._split_leading_message_metadata_prefix(
        "温州怡然鞋业 2026-09-29 16:56:36 只发中国国内"
    )
    assert prefix == "温州怡然鞋业 2026-09-29 16:56:36"
    assert remainder == "只发中国国内"
    # timestamp-only line stays untouched
    assert controller._split_leading_message_metadata_prefix("2026-09-29 16:56:36") == (
        "2026-09-29 16:56:36",
        None,
    )
    # a sentence before the timestamp is not a nick header
    assert controller._split_leading_message_metadata_prefix(
        "您好。 2026-09-29 16:56:36 只发中国国内"
    ) == ("您好。 2026-09-29 16:56:36 只发中国国内", None)
