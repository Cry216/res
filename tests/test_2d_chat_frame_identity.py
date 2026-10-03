"""Phase 2D: the reader stamps source_snapshot_id on live chat reads.

Battle: the task-7 chat frame is def_cbu_web_im/index.html (the 1688 webim
WITHOUT the _core suffix); the conversation-boundary guard demanded
def_cbu_web_im_core, so EVERY observation of this chat stayed
snapshot_id=None and the history-based requirement closing was unreachable
(发不了 never closed direct_kazakhstan_shipping).  The guard now accepts the
whole def_cbu_web_im frame family; the positions/snapshot chain — built from
per-message logical keys that fall back to selector+timestamp+message-hash
when the DOM provides no message id — stamps trusted observations on
authoritative reads."""

from __future__ import annotations

from app.browser.controller_1688 import (
    BrowserChatMessageCandidate,
    BrowserChatReadResult,
)
from app.services.check_1688_reply_service import (
    _trusted_candidate_conversation_boundary,
    _trusted_conversation_logical_positions,
)

CHAT_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/"
    "index.html?touid=cnalichn%E8%8B%A5%E4%BC%A6%E7%AE%B1%E5%8C%85%E5%B7%A5%E5%8E%82"
    "&siteid=cnalichn&offerId=1042153061037"
)
LIVE_FRAME_URL = CHAT_URL
CORE_FRAME_URL = CHAT_URL.replace("def_cbu_web_im/", "def_cbu_web_im_core/")
FOREIGN_FRAME_URL = (
    "https://air.1688.com/app/other-app/index.html?offerId=1042153061037"
)

SCOPE = "task:7:central_conversation"


def _candidate(**overrides):
    values = dict(
        text="发不了",
        sender_guess="supplier",
        sender_reason="central_geometry_left_bubble",
        timestamp="2026-10-02 14:41:29",
        frame_url=LIVE_FRAME_URL,
        page_url=CHAT_URL,
        selector="div.message-list > div.rc-scrollbars-view > div.message-item",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=4,
        candidate_source="central_row",
        raw_html='<div class="message-item"><pre class="edit">发不了</pre></div>',
        frame_role="conversation",
        owner_kind="conversational_message",
        owner_selector="div.ww_box > div.ww_message > div.message-list > div.rc-scrollbars-view",
        owner_class="message-item",
        owner_message_id=None,
    )
    values.update(overrides)
    return BrowserChatMessageCandidate(**values)


def _own_candidate(**overrides):
    values = dict(
        text="感谢您的回复。请问可以直接发货到哈萨克斯坦吗？请提供准确单价。谢谢。",
        sender_guess="user",
        sender_reason="central_geometry_right_bubble",
        timestamp="2026-10-02 14:38:55",
        frame_url=LIVE_FRAME_URL,
        page_url=CHAT_URL,
        selector="div.message-list > div.rc-scrollbars-view > div.message-item.self",
        candidate_zone="central_chat",
        message_type="message",
        dom_order=3,
        candidate_source="central_row",
        raw_html='<div class="message-item self"><pre class="edit">感谢您的回复。</pre></div>',
        frame_role="conversation",
        owner_kind="conversational_message",
        owner_selector="div.ww_box > div.ww_message > div.message-list > div.rc-scrollbars-view",
        owner_class="message-item self",
        owner_message_id=None,
    )
    values.update(overrides)
    return BrowserChatMessageCandidate(**values)


def test_boundary_accepts_live_webim_frame_without_core_suffix() -> None:
    boundary = _trusted_candidate_conversation_boundary(
        _candidate(), target_chat_url=CHAT_URL
    )
    assert boundary


def test_boundary_still_accepts_the_core_frame() -> None:
    boundary = _trusted_candidate_conversation_boundary(
        _candidate(frame_url=CORE_FRAME_URL), target_chat_url=CHAT_URL
    )
    assert boundary


def test_boundary_rejects_foreign_frames() -> None:
    boundary = _trusted_candidate_conversation_boundary(
        _candidate(frame_url=FOREIGN_FRAME_URL), target_chat_url=CHAT_URL
    )
    assert boundary is None


def _read_result(**overrides):
    messages = [
        _own_candidate(
            text="老板你好，我来领取询盘有礼券～",
            timestamp="2026-10-02 14:21:53",
            dom_order=1,
        ),
        _own_candidate(
            text="您好，我对这个产品感兴趣。请问如果订购20个，价格是多少？请问可以发货到哈萨克斯坦吗？谢谢。",
            timestamp="2026-10-02 14:22:05",
            dom_order=2,
        ),
        _candidate(text="你好", timestamp="2026-10-02 14:26:14", dom_order=4),
        _candidate(text="发不了", timestamp="2026-10-02 14:41:29", dom_order=5),
    ]
    values = dict(
        success=True,
        messages=messages,
        latest_supplier_messages=[messages[-1]],
        strict_chat_url_valid=True,
        conversation_present=True,
        current_contact_selected=True,
        chat_history_loaded=True,
        central_message_area_found=True,
        pages_count=1,
    )
    values.update(overrides)
    return BrowserChatReadResult(**values)


def test_positions_stamp_snapshot_id_on_the_live_frame_shape() -> None:
    positions = _trusted_conversation_logical_positions(
        read_result=_read_result(),
        source_scope=SCOPE,
        target_chat_url=CHAT_URL,
    )
    assert positions, "no logical positions were built for the live frame shape"
    assert all(position.snapshot_id for position in positions.values())


def test_positions_keys_are_deterministic_for_the_same_read() -> None:
    first = _trusted_conversation_logical_positions(
        read_result=_read_result(), source_scope=SCOPE, target_chat_url=CHAT_URL
    )
    second = _trusted_conversation_logical_positions(
        read_result=_read_result(), source_scope=SCOPE, target_chat_url=CHAT_URL
    )
    assert set(first) == set(second)
    assert first == second


def test_positions_fail_closed_on_untrusted_suppliers() -> None:
    positions = _trusted_conversation_logical_positions(
        read_result=_read_result(
            messages=[
                _own_candidate(dom_order=1),
                _candidate(frame_role="unapproved", dom_order=2),
            ],
            latest_supplier_messages=[],
        ),
        source_scope=SCOPE,
        target_chat_url=CHAT_URL,
    )
    assert positions == {}
