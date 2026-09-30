from __future__ import annotations

from src.automation.chat_input_candidates import (
    best_chat_input_candidate,
    rank_chat_input_candidates,
    score_chat_input_candidate,
)


def _candidate(**overrides):
    data = {
        "tagName": "textarea",
        "type": "",
        "role": "",
        "contenteditable": "",
        "placeholder": "请输入消息",
        "ariaLabel": "",
        "className": "chat-composer",
        "id": "composer",
        "name": "",
        "innerText": "",
        "textContent": "",
        "value": "",
        "rect": {
            "x": 120,
            "y": 650,
            "top": 650,
            "left": 120,
            "bottom": 750,
            "right": 920,
            "width": 800,
            "height": 100,
        },
        "viewport": {"width": 1200, "height": 900},
        "isVisible": True,
        "isEnabled": True,
        "isEditable": True,
        "is_iframe": False,
        "frame_url": None,
        "source": "mock_html",
        "stage": "after_panel_click",
        "selector": "textarea.chat-composer",
        "distToSend": 120,
    }
    data.update(overrides)
    return data


def test_scores_textarea_composer_from_mock_html() -> None:
    html = '<textarea class="chat-composer" placeholder="请输入消息"></textarea>'
    candidate = _candidate(mock_html=html)

    score = score_chat_input_candidate(candidate)

    assert score.accepted is True
    assert "textarea" in score.positive_reasons
    assert "bottom_40_percent" in score.positive_reasons


def test_scores_contenteditable_composer_from_mock_html() -> None:
    html = '<div class="ww-editor"><div contenteditable="true"></div></div>'
    candidate = _candidate(
        mock_html=html,
        tagName="div",
        contenteditable="true",
        className="ww-editor composer",
        selector="div.ww-editor>div",
    )

    score = score_chat_input_candidate(candidate)

    assert score.accepted is True
    assert "contenteditable" in score.positive_reasons
    assert "rich_editor_class" in score.positive_reasons


def test_scores_role_textbox_composer_from_mock_html() -> None:
    html = '<div role="textbox" class="message-input"></div>'
    candidate = _candidate(
        mock_html=html,
        tagName="div",
        role="textbox",
        className="message-input",
        selector="div[role='textbox']",
    )

    score = score_chat_input_candidate(candidate)

    assert score.accepted is True
    assert "role_textbox" in score.positive_reasons


def test_prefers_composer_inside_iframe_over_page_search_box() -> None:
    iframe_composer = _candidate(
        tagName="div",
        contenteditable="true",
        className="ql-editor",
        is_iframe=True,
        frame_url="https://im.1688.com/chat-frame",
        selector="div.ql-editor",
    )
    page_search = _candidate(
        tagName="input",
        type="text",
        placeholder="搜索联系人",
        className="contact-search",
        selector="input.contact-search",
        rect={"x": 20, "y": 20, "top": 20, "left": 20, "bottom": 52, "right": 280, "width": 260, "height": 32},
    )

    best = best_chat_input_candidate([page_search, iframe_composer])

    assert best is not None
    assert best["is_iframe"] is True
    assert best["frame_url"] == "https://im.1688.com/chat-frame"


def test_rejects_hidden_fake_input_from_mock_html() -> None:
    html = '<input type="text" class="chat-composer" style="display:none">'
    candidate = _candidate(
        mock_html=html,
        tagName="input",
        type="text",
        isVisible=False,
        selector="input.chat-composer",
    )

    score = score_chat_input_candidate(candidate)

    assert score.accepted is False
    assert "not_visible" in score.rejection_reasons


def test_rejects_search_box_from_mock_html() -> None:
    html = '<input type="text" class="global-search" placeholder="搜索">'
    candidate = _candidate(
        mock_html=html,
        tagName="input",
        type="text",
        placeholder="搜索",
        className="global-search",
        selector="input.global-search",
    )

    score = score_chat_input_candidate(candidate)

    assert score.accepted is False
    assert "search_field" in score.rejection_reasons


def test_ranking_keeps_rejected_candidates_for_diagnostics() -> None:
    ranked = rank_chat_input_candidates(
        [
            _candidate(selector="input.global-search", placeholder="search", className="global-search"),
            _candidate(selector="textarea.chat-composer"),
        ]
    )

    assert len(ranked) == 2
    assert ranked[0]["selector"] == "textarea.chat-composer"
    assert ranked[0]["isAccepted"] is True
    assert ranked[1]["isAccepted"] is False
